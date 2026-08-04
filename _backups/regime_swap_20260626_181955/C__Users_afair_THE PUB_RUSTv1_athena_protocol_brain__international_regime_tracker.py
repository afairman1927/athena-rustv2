"""
Athena International Markets Regime Tracker
===========================================
Background daemon that watches global cross-asset tape and publishes a
TradingProfile to the active brain.  Runs as its own asyncio process with its
own IB Gateway clientId so it never contends with the brain for ticks.

Architecture
------------
   ┌────────────────────────────────────────────────────────────────────┐
   │  international_regime_tracker (this file, clientId=142)            │
   │                                                                    │
   │  IB Gateway ─► ETF / FX / rates / credit / commodity tickers       │
   │            ─► rolling return + z-score buffers                     │
   │            ─► IntlRegimeClassifier (cross-asset rules + hysteresis)│
   │            ─► default_profile_for(regime)                          │
   │            ─► UDP broadcast to brain (port 25010)                  │
   │            ─► JSON mirror to /athena_protocol/intl_regime_profile  │
   └────────────────────────────────────────────────────────────────────┘
                                  │
                                  ▼  UDP (low-latency) + JSON (durable)
   ┌────────────────────────────────────────────────────────────────────┐
   │  vix_mean_revert_brain.py (clientId=128) — see INTL_REGIME_BOT_PATCH │
   │  Applies profile overlay before every entry decision.               │
   └────────────────────────────────────────────────────────────────────┘

Instruments tracked (all US-listed ETF proxies — single IBKR market-data line,
no extra subscriptions needed):

  Equity-global:  EFA (developed ex-US), EEM (EM), VEU (all-world ex-US)
  Equity-region:  EWG (Germany), EWU (UK), EWJ (Japan), FXI (China),
                  INDA (India), EWZ (Brazil)
  FX:             UUP (USD long), FXE (EUR), FXY (JPY)
  Rates:          TLT (UST 20+y), IEF (UST 7-10y)
  Credit:         HYG (US HY), EMB (EM USD-denom sov)
  Commodities:    GLD (gold), USO (oil), CPER (copper)

ETFs reprice global news fast enough during US RTH for a regime-level signal,
and overnight they sit on close — which is fine because the brain doesn't
trade overnight either.

Running
-------
    python -m brain.international_regime_tracker
        # production — connects to IB on port 4002, clientId 142

    python -m brain.international_regime_tracker --dry-run
        # synthetic-data mode for offline classifier verification

    python -m brain.international_regime_tracker --self-test
        # synthetic regime walkthrough, no IB, no UDP

Env overrides
-------------
    IB_HOST, IB_PORT                        (defaults: 127.0.0.1:4002)
    INTL_TRACKER_CLIENT_ID                  (default: 142)
    ATHENA_INTL_UDP_HOST/_PORT              (defaults: 127.0.0.1:25010)
    ATHENA_INTL_HEARTBEAT_SEC               (default: 60)
    ATHENA_INTL_PROFILE_PATH                (default: ../intl_regime_profile.json)
    ATHENA_INTL_REFRESH_SEC                 (default: 10)
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import os
import random
import socket
import statistics
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


def _is_nan(x) -> bool:
    """True iff x is a float NaN.  ib_insync returns nan (not None) for
    unpopulated ticker fields on delayed-data subscriptions, so we have to
    screen both before doing math."""
    try:
        return math.isnan(float(x))
    except (TypeError, ValueError):
        return False

# Local import — sits next to this file in /brain/
from intl_regime_profile import (
    DEFAULT_PROFILES,
    IntlRegime,
    PROFILE_HEARTBEAT_SEC,
    PROFILE_MIRROR_PATH,
    PROFILE_UDP_HOST,
    PROFILE_UDP_PORT,
    TradingProfile,
    build_packet,
    default_profile_for,
    describe,
    rank,
    read_mirror,
    write_mirror,
)


# ── Config ───────────────────────────────────────────────────────────────────

IB_HOST          = os.getenv("IB_HOST", "127.0.0.1")
IB_PORT          = int(os.getenv("IB_PORT", "4002"))
# Distinct from vix_mean_revert_brain (128) and any sector brain (126).
# Stays inside IB Gateway's 32-client cap.
CLIENT_ID        = int(os.getenv("INTL_TRACKER_CLIENT_ID", "142"))
REFRESH_SEC      = float(os.getenv("ATHENA_INTL_REFRESH_SEC", "10"))
RETURN_LOOKBACK  = 60     # number of refresh samples for rolling return / z-score
                          # ~10 min @ 10s refresh — short enough to catch regime
                          # shifts, long enough to wash out single-tick noise

# ── Stability guards (added 2026-06-03) ─────────────────────────────────────
# NOISE_FLOOR: if the largest absolute core return is below this, the tape is
# flat and any regime call is noise. We HOLD the last stable regime rather than
# classify on quantisation noise. Raise to be stickier, lower to react sooner.
NOISE_FLOOR      = float(os.getenv("ATHENA_INTL_NOISE_FLOOR", "0.0008"))
# Epsilon for the degenerate-evidence test — |v| < EPS counts as effectively
# zero so a fully dead feed is caught, not just bit-exact 0.0.
DEGENERATE_EPS   = float(os.getenv("ATHENA_INTL_DEGENERATE_EPS", "1e-9"))
# MIN_DWELL_SEC: a newly-classified regime must persist at least this long
# (wall clock) before it can be published in EITHER direction. Hard anti-thrash
# backstop — the regime physically cannot change faster than this.
MIN_DWELL_SEC    = float(os.getenv("ATHENA_INTL_MIN_DWELL_SEC", "90"))

# Universe ----------------------------------------------------------------
# (symbol, exchange, role) — exchange "SMART" routes through IBKR's smart-router.
UNIVERSE: list[tuple[str, str, str]] = [
    # Global / regional equity
    ("EFA",  "SMART", "equity_dev_exus"),
    ("EEM",  "SMART", "equity_em"),
    ("VEU",  "SMART", "equity_world_exus"),
    ("EWG",  "SMART", "equity_germany"),
    ("EWU",  "SMART", "equity_uk"),
    ("EWJ",  "SMART", "equity_japan"),
    ("FXI",  "SMART", "equity_china"),
    ("INDA", "SMART", "equity_india"),
    ("EWZ",  "SMART", "equity_brazil"),
    # FX
    ("UUP",  "SMART", "fx_usd"),
    ("FXE",  "SMART", "fx_eur"),
    ("FXY",  "SMART", "fx_jpy"),
    # Rates
    ("TLT",  "SMART", "rates_long"),
    ("IEF",  "SMART", "rates_mid"),
    # Credit
    ("HYG",  "SMART", "credit_hy_us"),
    ("EMB",  "SMART", "credit_em_sov"),
    # Commodities
    ("GLD",  "SMART", "comm_gold"),
    ("USO",  "SMART", "comm_oil"),
    ("CPER", "SMART", "comm_copper"),
]

# Symbols that MUST have data for a meaningful classification.  If any of these
# is still NaN after warm-up we stay in UNKNOWN and the brain stays gated off.
REQUIRED_ROLES = {"equity_dev_exus", "equity_em", "fx_usd", "rates_long", "credit_hy_us"}

# Fields in the evidence dict that should be non-zero in a healthy live session.
# If every one of these is exactly 0.0 it means _pull_prices fed nothing through
# the rolling buffer despite the classifier thinking it had data — almost
# certainly a tick-drought / dead-subscription failure mode.  In that state we
# fail closed (override to UNKNOWN, brain is gated off) instead of letting the
# fallthrough classifier serve up GLOBAL_RISK_ON.
_EVIDENCE_RETURN_FIELDS = (
    "efa_ret_n", "eem_ret_n", "veu_ret_n", "uup_ret_n",
    "fxy_ret_n", "tlt_ret_n", "ief_ret_n",
    "hyg_ret_n", "emb_ret_n", "gld_ret_n",
)


def _evidence_is_degenerate(evidence: dict) -> bool:
    """True iff every return-style field in evidence is exactly 0.0.
    Warming-up evidence carries a {"warming_up": True} sentinel and is exempt.
    """
    if evidence.get("warming_up"):
        return False
    vals = [evidence.get(k, 0.0) for k in _EVIDENCE_RETURN_FIELDS]
    if not vals:
        return False
    # |v| < EPS rather than == 0.0 so a feed rounding to ~0 (but not bit-exact)
    # is still recognised as degenerate.
    return all(abs(v) < DEGENERATE_EPS for v in vals)

# Seconds without a non-None tick across the whole universe before we
# conclude the subscriptions are dead and need to be re-issued.
TICK_DROUGHT_SEC = 5.0 * REFRESH_SEC


# ── Per-symbol rolling state ─────────────────────────────────────────────────

@dataclass
class SymbolState:
    symbol:   str
    role:     str
    prices:   deque[float] = field(default_factory=lambda: deque(maxlen=RETURN_LOOKBACK))
    last_px:  float = 0.0

    def update(self, px: float) -> None:
        if px is None or px <= 0:
            return
        self.last_px = float(px)
        self.prices.append(float(px))

    @property
    def ret_n(self) -> float:
        """Return from oldest to newest sample in the buffer (proxies a few hours)."""
        if len(self.prices) < 5:
            return 0.0
        old = self.prices[0]
        new = self.prices[-1]
        return (new / old) - 1.0 if old > 0 else 0.0

    @property
    def zscore(self) -> float:
        """Z-score of latest price against the buffer."""
        if len(self.prices) < 10:
            return 0.0
        mu = statistics.fmean(self.prices)
        sd = statistics.pstdev(self.prices)
        if sd <= 0:
            return 0.0
        return (self.prices[-1] - mu) / sd

    @property
    def has_data(self) -> bool:
        return len(self.prices) >= 10 and self.last_px > 0


# ── Classifier ───────────────────────────────────────────────────────────────

class IntlRegimeClassifier:
    """Cross-asset classifier.  Stateful (keeps hysteresis history).

    Decision tree (highest-stress wins):

      1. **GLOBAL_STRESS** — EFA + EEM both deep red AND credit (HYG, EMB)
         deep red AND TLT bid.  Synchronized risk-off.
      2. **FLIGHT_TO_QUALITY** — TLT firm bid (positive return, big +z) AND
         equities (EFA, EEM) red AND JPY (FXY) firm.  Bonds-up + stocks-down
         signature; not yet to the point of credit blowing out.
      3. **USD_STRESS** — UUP up sharply (+z >= UUP_STRESS_Z) AND EM equity
         (EEM) red AND EM credit (EMB) red.  Dollar-shock signature.
      4. **GLOBAL_DECOUPLE** — Regional dispersion is large: max(returns) −
         min(returns) across EWG/EWU/EWJ/FXI/INDA/EWZ > DISPERSION_THRESH.
      5. **RECOVERY_RALLY** — HYG positive, EEM positive, UUP red, but the
         5-day-ish return on EFA is still below the 0-line (i.e. we've been
         lower; this is a bounce, not a new bull).
      6. **US_LEADERSHIP** — UUP firm AND EFA flat-to-down AND EEM flat-to-down
         (intl lagging) — without the USD_STRESS signature.
      7. **GLOBAL_RISK_ON** — fallthrough when nothing stressed.
    """

    # Thresholds — calibrated for the 10s × 60-sample buffer above.
    # Tune via env override if you change REFRESH_SEC.
    EQ_RED          = -0.005     # -0.5% → "deep red" on a single equity proxy
    EQ_DEEP_RED     = -0.010
    CREDIT_RED      = -0.003
    CREDIT_DEEP_RED = -0.006
    TLT_BID         =  0.003
    TLT_FIRM_BID    =  0.005
    UUP_FIRM        =  0.003
    UUP_STRESS_Z    =  1.50      # z-score, not return
    DISPERSION_THRESH = 0.012    # 1.2% spread between best/worst region
    DEFAULT_HYSTERESIS_LEN = 3

    def __init__(self, hysteresis_len: int = DEFAULT_HYSTERESIS_LEN,
                 noise_floor: float = NOISE_FLOOR):
        self.hysteresis_len  = hysteresis_len
        self.noise_floor     = noise_floor
        self._history: list[IntlRegime] = []
        # Last regime classified while the tape was NOT in the noise floor.
        # Flat tape holds this instead of flip-flopping on quantisation noise.
        self._last_stable: IntlRegime = IntlRegime.UNKNOWN

    # ── Public API ──────────────────────────────────────────────────────────

    def classify(self, syms: dict[str, SymbolState]) -> tuple[IntlRegime, dict]:
        """Return (regime, evidence dict).  Evidence is attached to the UDP packet."""
        raw, ev = self._raw_classify(syms)

        # Noise-floor gate: if the tape is flat (largest |core return| below the
        # floor) the raw call is noise sitting on a regime boundary. Hold the
        # last stable regime. Warm-up (UNKNOWN) is exempt so we can leave it.
        flat = (not ev.get("warming_up")) and \
               (self._max_abs_core_return(ev) < self.noise_floor)
        if flat and self._last_stable is not IntlRegime.UNKNOWN:
            ev = dict(ev)
            ev["noise_floor_hold"] = True
            return self._apply_hysteresis(self._last_stable), ev

        stable = self._apply_hysteresis(raw)
        if not flat and raw is not IntlRegime.UNKNOWN:
            self._last_stable = stable
        return stable, ev

    @staticmethod
    def _max_abs_core_return(ev: dict) -> float:
        """Largest absolute return across the core evidence fields."""
        vals = [abs(ev.get(k, 0.0)) for k in _EVIDENCE_RETURN_FIELDS]
        return max(vals) if vals else 0.0

    # ── Raw rules ───────────────────────────────────────────────────────────

    def _raw_classify(self, syms: dict[str, SymbolState]) -> tuple[IntlRegime, dict]:
        def ret(role: str) -> float:
            for s in syms.values():
                if s.role == role:
                    return s.ret_n
            return 0.0

        def z(role: str) -> float:
            for s in syms.values():
                if s.role == role:
                    return s.zscore
            return 0.0

        # Warm-up guard — until the required core has data, return UNKNOWN.
        present_roles = {s.role for s in syms.values() if s.has_data}
        if not REQUIRED_ROLES.issubset(present_roles):
            return IntlRegime.UNKNOWN, {
                "warming_up": True,
                "missing_roles": sorted(REQUIRED_ROLES - present_roles),
            }

        efa = ret("equity_dev_exus")
        eem = ret("equity_em")
        veu = ret("equity_world_exus")
        uup = ret("fx_usd")
        fxy = ret("fx_jpy")
        tlt = ret("rates_long")
        ief = ret("rates_mid")
        hyg = ret("credit_hy_us")
        emb = ret("credit_em_sov")
        gld = ret("comm_gold")

        uup_z = z("fx_usd")

        # Dispersion across regional equity ETFs
        region_returns: list[float] = []
        for role in ("equity_germany", "equity_uk", "equity_japan",
                      "equity_china",   "equity_india", "equity_brazil"):
            for s in syms.values():
                if s.role == role and s.has_data:
                    region_returns.append(s.ret_n)
                    break
        dispersion = (max(region_returns) - min(region_returns)) if len(region_returns) >= 3 else 0.0

        evidence = {
            "efa_ret_n":    round(efa, 5),
            "eem_ret_n":    round(eem, 5),
            "veu_ret_n":    round(veu, 5),
            "uup_ret_n":    round(uup, 5),
            "uup_z":        round(uup_z, 3),
            "fxy_ret_n":    round(fxy, 5),
            "tlt_ret_n":    round(tlt, 5),
            "ief_ret_n":    round(ief, 5),
            "hyg_ret_n":    round(hyg, 5),
            "emb_ret_n":    round(emb, 5),
            "gld_ret_n":    round(gld, 5),
            "dispersion":   round(dispersion, 5),
        }

        # 1. GLOBAL_STRESS — synchronized selloff
        if (efa <= self.EQ_DEEP_RED and eem <= self.EQ_DEEP_RED
                and hyg <= self.CREDIT_DEEP_RED and emb <= self.CREDIT_DEEP_RED
                and tlt >= self.TLT_BID):
            return IntlRegime.GLOBAL_STRESS, evidence

        # 2. FLIGHT_TO_QUALITY — bonds bid + equities offered
        if (tlt >= self.TLT_FIRM_BID and efa <= self.EQ_RED
                and eem <= self.EQ_RED and fxy >= 0.0):
            return IntlRegime.FLIGHT_TO_QUALITY, evidence

        # 3. USD_STRESS — dollar shock
        if (uup_z >= self.UUP_STRESS_Z and uup >= self.UUP_FIRM
                and eem <= self.EQ_RED and emb <= self.CREDIT_RED):
            return IntlRegime.USD_STRESS, evidence

        # 4. GLOBAL_DECOUPLE — regional dispersion
        if dispersion >= self.DISPERSION_THRESH:
            return IntlRegime.GLOBAL_DECOUPLE, evidence

        # 5. RECOVERY_RALLY — credit + EM bid while USD soft, but EFA still
        #    underwater on the buffer (i.e. bouncing off a stress event)
        if (hyg > 0.0 and eem > 0.0 and uup < 0.0
                and -0.02 < efa < 0.0):
            return IntlRegime.RECOVERY_RALLY, evidence

        # 6. US_LEADERSHIP — USD firm + intl lagging, without USD_STRESS
        if uup >= self.UUP_FIRM and efa <= 0.0 and eem <= 0.0:
            return IntlRegime.US_LEADERSHIP, evidence

        # 7. Fallthrough
        return IntlRegime.GLOBAL_RISK_ON, evidence

    # ── Hysteresis ──────────────────────────────────────────────────────────

    def _apply_hysteresis(self, raw: IntlRegime) -> IntlRegime:
        """Same logic as the local VIX RegimeClassifier:
        - Immediate de-escalation (lower stress wins right away)
        - Escalation requires N consecutive consistent reads (no whipsaw on a
          single spike)
        """
        self._history.append(raw)
        if len(self._history) > self.hysteresis_len * 2:
            self._history = self._history[-(self.hysteresis_len * 2):]

        last = self._history[-2] if len(self._history) >= 2 else raw
        raw_rank  = rank(raw)
        last_rank = rank(last)

        # Special case: leaving UNKNOWN takes one read (we're just warming up)
        if last == IntlRegime.UNKNOWN:
            return raw

        # Immediate de-escalation
        if raw_rank < last_rank:
            return raw

        # Escalation requires N consecutive readings
        recent = self._history[-self.hysteresis_len:]
        if len(recent) == self.hysteresis_len and all(rank(r) >= raw_rank for r in recent):
            return raw

        return last


# ── Tracker daemon ───────────────────────────────────────────────────────────

class IntlRegimeTracker:
    def __init__(self, *, dry_run: bool = False):
        self.dry_run = dry_run
        self.symbols: dict[str, SymbolState] = {
            sym: SymbolState(symbol=sym, role=role)
            for sym, _exch, role in UNIVERSE
        }
        self.classifier = IntlRegimeClassifier()
        self.current_regime: IntlRegime = IntlRegime.UNKNOWN
        self.current_profile: TradingProfile = default_profile_for(IntlRegime.UNKNOWN)

        # UDP publisher socket — non-blocking, fire-and-forget
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.setblocking(False)

        # Sequence number — resumed from disk mirror if present so the brain
        # can detect rollover after a tracker restart.
        self.seq = self._resume_seq()

        # Lazy IB import — keeps --self-test runnable without the dep.
        self.ib = None
        self.tickers: dict[str, object] = {}

        # Last broadcast timestamp — used for heartbeat re-broadcast cadence
        self._last_broadcast_ts: float = 0.0

        # Wall-clock time the CURRENT regime was committed. A new regime cannot
        # publish until the current one has held MIN_DWELL_SEC. Seeded to 0 so
        # the first real regime publishes immediately on boot.
        self._regime_committed_ts: float = 0.0
        # Candidate regime waiting on dwell, so we log the deferral once.
        self._pending_regime: Optional[IntlRegime] = None
        # Throttle for the degenerate-feed warning — once per minute, not every
        # refresh (the prior 3.8MB err-log flood).
        self._last_degenerate_warn_ts: float = 0.0

        # Last time _pull_prices saw a non-None tick for any symbol.  Used by
        # the self-heal logic to detect a tick drought (dead subscriptions).
        self._last_nonnull_tick_ts: float = 0.0
        # Last time we issued a resubscribe — rate-limit to avoid hammering
        # IB Gateway if the drought is genuinely persistent (gateway down etc).
        self._last_resub_ts: float = 0.0

    # ── Boot ────────────────────────────────────────────────────────────────

    def _resume_seq(self) -> int:
        d = read_mirror()
        if d and "seq" in d:
            try:
                return int(d["seq"]) + 1
            except (TypeError, ValueError):
                pass
        return 1

    async def connect_ib(self) -> None:
        if self.dry_run:
            logging.info("[INTL] dry-run mode — skipping IB connection")
            return
        from ib_insync import IB  # local import
        self.ib = IB()
        await self.ib.connectAsync(IB_HOST, IB_PORT, clientId=CLIENT_ID)
        # Force DELAYED-or-LIVE (type 3): when the account has live entitlement
        # for a symbol the gateway still serves live ticks, but for symbols
        # without entitlement (international ETFs, indices, etc. on a paper
        # account) we get 15-minute delayed ticks instead of silently nothing.
        # That ~15-min lag is irrelevant for cross-asset regime classification.
        # Previously we left the data type at the gateway default, which on a
        # paper account meant LIVE-only — and unentitled symbols never produced
        # last/bid/ask, only the stale prior-day `close`.  That poisoned the
        # rolling buffer with a constant and pinned every *_ret_n at 0.0.
        try:
            self.ib.reqMarketDataType(3)
        except Exception as e:
            logging.warning("[INTL] reqMarketDataType(3) failed: %s", e)
        logging.info(
            "[INTL] connected to IB Gateway %s:%s (clientId=%s, mktDataType=3 delayed-or-live)",
            IB_HOST, IB_PORT, CLIENT_ID,
        )

    async def subscribe(self) -> None:
        if self.dry_run:
            return
        from ib_insync import Stock
        for sym, exch, role in UNIVERSE:
            contract = Stock(sym, exch, "USD")
            try:
                await self.ib.qualifyContractsAsync(contract)
                ticker = self.ib.reqMktData(contract, "", False, False)
                self.tickers[sym] = ticker
                logging.info("[INTL] subscribed: %-5s (%s)", sym, role)
            except Exception as e:
                logging.warning("[INTL] subscribe failed for %s (%s): %s", sym, role, e)

    # ── Pull tick → state ───────────────────────────────────────────────────

    def _pull_prices(self) -> None:
        if self.dry_run:
            # Synthetic walk — for offline classifier behaviour testing only.
            for s in self.symbols.values():
                base = s.last_px or 100.0
                drift = random.uniform(-0.0015, 0.0015)
                s.update(base * (1.0 + drift))
            self._last_nonnull_tick_ts = time.time()
            return

        got_any = False
        for sym, ticker in self.tickers.items():
            # Pull the freshest tradeable price we can find.  Order:
            #   1. midpoint()           — live (bid+ask)/2 when book is two-sided
            #   2. last                 — last live trade print
            #   3. delayedLast          — last delayed trade print (15-min lag)
            #   4. (delayedBid+delayedAsk)/2 — delayed mid when last is stale
            #
            # We deliberately do NOT fall through to `ticker.close` (prior-day
            # close).  `close` is constant for the entire trading day, so
            # appending it to the rolling buffer every 10s produces zero-
            # variance data — every ret_n collapses to 0.0 and the fail-closed
            # guard fires forever.  Worse, treating `close` as a valid tick
            # also resets the drought-self-heal timer, so subscriptions never
            # get re-issued even though no real ticks are arriving.  Better to
            # see NO price (drought heal will resubscribe) than a frozen one.
            px = None
            try:
                mid = ticker.midpoint()
                if mid and mid > 0 and not _is_nan(mid):
                    px = float(mid)
            except Exception:
                pass
            if px is None:
                last = getattr(ticker, "last", None)
                if last and last > 0 and not _is_nan(last):
                    px = float(last)
            if px is None:
                dlast = getattr(ticker, "delayedLast", None)
                if dlast and dlast > 0 and not _is_nan(dlast):
                    px = float(dlast)
            if px is None:
                dbid = getattr(ticker, "delayedBid", None)
                dask = getattr(ticker, "delayedAsk", None)
                if (dbid and dask and dbid > 0 and dask > 0
                        and not _is_nan(dbid) and not _is_nan(dask)):
                    px = float(dbid + dask) / 2.0
            if px is not None:
                self.symbols[sym].update(px)
                got_any = True
        if got_any:
            self._last_nonnull_tick_ts = time.time()

    async def _resubscribe_if_drought(self) -> None:
        """Self-heal: if no symbol has produced a non-None tick for more than
        TICK_DROUGHT_SEC AND we haven't already resubscribed recently, cancel
        and re-issue reqMktData for every symbol.  No-op in dry-run.
        """
        if self.dry_run or self.ib is None:
            return
        now = time.time()
        # During initial warm-up _last_nonnull_tick_ts is 0.0; the daemon has
        # just booted so don't treat that as a drought yet.  Subscribe() already
        # ran; allow up to TICK_DROUGHT_SEC after boot before alarming.
        if self._last_nonnull_tick_ts == 0.0:
            # use connect-anchor: time since instance creation is implicit in
            # the asyncio sleep cadence; first pull happens immediately so if
            # we still see 0.0 after multiple iterations we treat it as a real
            # drought.  Seed with current time on first call so a slow warm-up
            # doesn't trigger immediate resubscribe.
            self._last_nonnull_tick_ts = now
            return
        if (now - self._last_nonnull_tick_ts) < TICK_DROUGHT_SEC:
            return
        # Rate-limit resubscribe attempts — at most one every TICK_DROUGHT_SEC.
        if (now - self._last_resub_ts) < TICK_DROUGHT_SEC:
            return
        self._last_resub_ts = now

        logging.warning(
            "[INTL] tick drought (%.0fs since last non-None tick) — "
            "cancelling and re-issuing reqMktData for %d symbols",
            now - self._last_nonnull_tick_ts, len(self.tickers),
        )
        from ib_insync import Stock
        new_tickers: dict[str, object] = {}
        for sym, exch, role in UNIVERSE:
            old = self.tickers.get(sym)
            contract = Stock(sym, exch, "USD")
            try:
                if old is not None:
                    try:
                        self.ib.cancelMktData(getattr(old, "contract", contract))
                    except Exception:
                        pass
                await self.ib.qualifyContractsAsync(contract)
                ticker = self.ib.reqMktData(contract, "", False, False)
                new_tickers[sym] = ticker
            except Exception as e:
                logging.warning("[INTL] resubscribe failed for %s: %s", sym, e)
        if new_tickers:
            self.tickers = new_tickers
            logging.info("[INTL] resubscribe complete — %d active tickers", len(new_tickers))

    # ── Broadcast ───────────────────────────────────────────────────────────

    def _broadcast(self, regime: IntlRegime, evidence: dict, profile: TradingProfile) -> None:
        pkt = build_packet(
            regime=regime, profile=profile, evidence=evidence,
            seq=self.seq, ts=time.time(),
        )
        # 1. UDP push (low-latency, lossy)
        try:
            self.udp.sendto(pkt, (PROFILE_UDP_HOST, PROFILE_UDP_PORT))
        except OSError as e:
            logging.warning("[INTL] UDP send failed: %s", e)
        # 2. JSON mirror (durable, recoverable across restarts)
        try:
            write_mirror(pkt)
        except OSError as e:
            logging.warning("[INTL] JSON mirror write failed: %s", e)

        self._last_broadcast_ts = time.time()
        self.seq += 1

    # ── Main loop ───────────────────────────────────────────────────────────

    async def run(self) -> None:
        await self.connect_ib()
        await self.subscribe()

        # In dry-run, the synthetic walk needs an initial seed:
        if self.dry_run:
            for s in self.symbols.values():
                s.update(100.0)

        logging.info(
            "[INTL] tracker live — refresh=%.1fs, UDP %s:%d, mirror=%s",
            REFRESH_SEC, PROFILE_UDP_HOST, PROFILE_UDP_PORT, PROFILE_MIRROR_PATH,
        )

        try:
            while True:
                # Allow ib_insync's background event loop to process the tick.
                if not self.dry_run and self.ib is not None:
                    await asyncio.sleep(0)  # yield to the IB event loop
                # Self-heal: re-issue reqMktData if we've been in a tick drought.
                await self._resubscribe_if_drought()
                self._pull_prices()

                regime, evidence = self.classifier.classify(self.symbols)

                # Fail-closed guard — if every return field in evidence is
                # exactly 0.0 the daemon is publishing degenerate data despite
                # the classifier thinking it had enough samples.  Override to
                # UNKNOWN so the brain gates trading off instead of consuming
                # a fallthrough GLOBAL_RISK_ON profile.
                if _evidence_is_degenerate(evidence):
                    if regime is not IntlRegime.UNKNOWN:
                        _wnow = time.time()
                        if (_wnow - self._last_degenerate_warn_ts) >= 60.0:
                            logging.warning(
                                "[INTL] degenerate evidence (feed effectively "
                                "dead) — forcing UNKNOWN; classifier said %s "
                                "(throttled to 1/min)",
                                regime.value,
                            )
                            self._last_degenerate_warn_ts = _wnow
                    regime = IntlRegime.UNKNOWN
                    evidence = dict(evidence)
                    evidence["degenerate"] = True

                profile = default_profile_for(regime)

                now = time.time()
                heartbeat_due = (now - self._last_broadcast_ts) >= PROFILE_HEARTBEAT_SEC

                # ── Minimum-dwell gate ───────────────────────────────────────
                # A regime change only commits once the CURRENT regime has held
                # MIN_DWELL_SEC. Hard anti-thrash backstop: the published regime
                # physically cannot change faster than dwell.
                # Exception: a drop to UNKNOWN (fail-closed / dead feed) bypasses
                # dwell — when data dies we gate trading off immediately rather
                # than holding a now-stale tradeable regime for 90 more seconds.
                regime_changed = (regime != self.current_regime)
                fail_closed    = (regime is IntlRegime.UNKNOWN)
                dwell_ok = (now - self._regime_committed_ts) >= MIN_DWELL_SEC

                if regime_changed and (dwell_ok or fail_closed):
                    note = "  (fail-closed, dwell bypassed)" if (fail_closed and not dwell_ok) else ""
                    logging.info(
                        "[INTL] REGIME %s → %s  [%s]%s",
                        self.current_regime.value, regime.value, describe(regime), note,
                    )
                    self.current_regime = regime
                    self.current_profile = profile
                    self._regime_committed_ts = now
                    self._pending_regime = None
                    self._broadcast(regime, evidence, profile)
                elif regime_changed and not dwell_ok:
                    # Wants to change but current regime hasn't dwelled long
                    # enough. Log the candidate once, keep publishing the held
                    # regime on heartbeat so the brain stays steady.
                    if self._pending_regime != regime:
                        held = MIN_DWELL_SEC - (now - self._regime_committed_ts)
                        logging.info(
                            "[INTL] regime change %s → %s deferred %.0fs (dwell)",
                            self.current_regime.value, regime.value, max(0.0, held),
                        )
                        self._pending_regime = regime
                    if heartbeat_due:
                        self._broadcast(self.current_regime, evidence, self.current_profile)
                elif heartbeat_due:
                    # No change — periodic heartbeat keeps the brain's
                    # stale-tracker detector quiet and lets late joiners catch up.
                    self._pending_regime = None
                    self._broadcast(regime, evidence, profile)

                await asyncio.sleep(REFRESH_SEC)
        finally:
            try:
                if self.ib is not None:
                    self.ib.disconnect()
            except Exception:
                pass


# ── Synthetic self-test ──────────────────────────────────────────────────────

def _build_scenario(label: str, returns_by_role: dict[str, float]) -> dict[str, SymbolState]:
    """Build a symbols dict whose .ret_n yields the requested per-role returns.

    Trick: fill the buffer with a flat price, then push a final tick that
    creates exactly the requested ret_n = (new/old - 1).
    """
    syms: dict[str, SymbolState] = {}
    for sym, _exch, role in UNIVERSE:
        s = SymbolState(symbol=sym, role=role)
        old = 100.0
        # Seed enough samples so zscore/has_data are satisfied
        for _ in range(20):
            s.update(old)
        ret = returns_by_role.get(role, 0.0)
        s.update(old * (1.0 + ret))
        syms[sym] = s
    return syms


def run_self_test() -> int:
    """Walk through each archetypal scenario, classify it, print the profile.
    Exit 0 if every scenario classifies to its expected regime.
    """
    scenarios: list[tuple[str, IntlRegime, dict[str, float]]] = [
        ("Calm contango world", IntlRegime.GLOBAL_RISK_ON, {
            "equity_dev_exus": 0.004, "equity_em": 0.006, "fx_usd": -0.001,
            "rates_long": -0.001, "credit_hy_us": 0.002, "credit_em_sov": 0.001,
        }),
        ("Narrow US bull, intl lags", IntlRegime.US_LEADERSHIP, {
            "equity_dev_exus": -0.003, "equity_em": -0.004, "fx_usd": 0.004,
            "rates_long": -0.001, "credit_hy_us": 0.0005, "credit_em_sov": -0.001,
        }),
        ("Regional decouple", IntlRegime.GLOBAL_DECOUPLE, {
            "equity_germany": 0.008, "equity_uk": 0.003, "equity_japan": -0.006,
            "equity_china": -0.011, "equity_india": 0.004, "equity_brazil": -0.002,
            "equity_dev_exus": -0.001, "equity_em": -0.002, "fx_usd": 0.001,
            "rates_long": 0.001, "credit_hy_us": 0.0,
        }),
        ("Recovery rally off lows", IntlRegime.RECOVERY_RALLY, {
            "equity_dev_exus": -0.005, "equity_em": 0.006, "fx_usd": -0.003,
            "credit_hy_us": 0.004, "credit_em_sov": 0.003,
            "rates_long": -0.001,
        }),
        ("USD shock — EM bleeds", IntlRegime.USD_STRESS, {
            "equity_dev_exus": -0.004, "equity_em": -0.010, "fx_usd": 0.012,
            "rates_long": 0.001, "credit_hy_us": -0.002, "credit_em_sov": -0.008,
        }),
        ("Flight to quality", IntlRegime.FLIGHT_TO_QUALITY, {
            "equity_dev_exus": -0.008, "equity_em": -0.009, "fx_jpy": 0.005,
            "rates_long": 0.008, "credit_hy_us": -0.002, "credit_em_sov": -0.003,
            "fx_usd": 0.002, "comm_gold": 0.006,
        }),
        ("Global stress / synchronized selloff", IntlRegime.GLOBAL_STRESS, {
            "equity_dev_exus": -0.015, "equity_em": -0.018, "fx_usd": 0.004,
            "rates_long": 0.006, "credit_hy_us": -0.008, "credit_em_sov": -0.012,
            "fx_jpy": 0.003, "comm_gold": 0.004,
        }),
    ]

    print("\nIntl Regime Tracker — synthetic self-test")
    print("=" * 90)
    print(f"{'Scenario':<42} {'Expected':<22} {'Got':<22} {'Profile':<20}")
    print("-" * 90)

    all_ok = True
    for label, expected, ret_map in scenarios:
        # Fresh classifier per scenario so hysteresis doesn't carry over
        clf = IntlRegimeClassifier(hysteresis_len=1)
        syms = _build_scenario(label, ret_map)

        # First call lifts us out of UNKNOWN, second locks in the result.
        for _ in range(2):
            regime, _ev = clf.classify(syms)

        prof = default_profile_for(regime)
        sides = ",".join(prof.allowed_sides) or "—"
        trade_tag = "trade=ON " if prof.enable_trading else "trade=OFF"
        print(
            f"  {label:<40} {expected.value:<22} {regime.value:<22} "
            f"sz×{prof.position_size_mult:.2f} [{sides}] {trade_tag}"
        )
        if regime != expected:
            all_ok = False

    print("=" * 90)
    print("OK" if all_ok else "MISMATCH — review thresholds")
    return 0 if all_ok else 1


# ── Entry point ──────────────────────────────────────────────────────────────

def _setup_logging() -> None:
    logging.basicConfig(
        level=os.getenv("INTL_TRACKER_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Athena International Markets Regime Tracker")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Use synthetic price walk instead of connecting to IB.",
    )
    parser.add_argument(
        "--self-test", action="store_true",
        help="Run the synthetic scenario walkthrough and exit.",
    )
    args = parser.parse_args(argv)

    _setup_logging()

    if args.self_test:
        return run_self_test()

    tracker = IntlRegimeTracker(dry_run=args.dry_run)
    try:
        asyncio.run(tracker.run())
        return 0
    except KeyboardInterrupt:
        logging.info("[INTL] interrupted — exiting")
        return 0


if __name__ == "__main__":
    sys.exit(main())
