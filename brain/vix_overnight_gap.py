"""
Athena Overnight Gap Brain
===========================
Exploits the structural VIX gap at 9:30 AM RTH open.

Strategy:
  - The VIX price when one session closes is almost never where it opens next session.
  - 61% of nights VIX moves >0.5 pts. Avg abs gap: 0.96 VIX pts = ~$57-77/contract.
  - When prior day VIX was FLAT, overnight gap reverses 79% of the time.
  - Best entry window: 4:00-5:30 AM ET (Asia just closed, Europe confirming).
  - Hard exit: 9:30 AM ET sharp ??? hit the open explosion, don't wait.

Entry Signal Hierarchy:
  1. VX front-month futures vs VIX spot (best predictor ??? trades 24/6)
  2. /ES (SPX futures) overnight direction ??? proxy for risk-on/off
  3. Bollinger band position of current VIX relative to overnight session
  4. Prior session trend direction (flat ??? strongest reversal edge)

ClientID: 129 (unique ??? does not conflict with intraday brain on 128)

Run modes:
  - Automatic: runs 3:30 PM ??? 10:00 AM ET continuously
  - Manual:    pass --enter-now to force immediate entry for testing

Usage:
    python vix_overnight_gap.py
    python vix_overnight_gap.py --enter-now --side PUT  # force entry for testing
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import statistics
import socket
import struct
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

# 2026-07-02: imports now come from ib_conn (prefers maintained ib_async,
# falls back to ib_insync). ResilientIB owns reconnect/resubscribe/escalation.
from ib_conn import IB, Index, Option, Future, util, ResilientIB, IB_LIB

# ?????? Logging ????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("GAP")
util.logToConsole(logging.WARNING)

# ?????? Constants ??????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
IB_HOST      = os.getenv("IB_HOST", "127.0.0.1")
IB_PORT      = int(os.getenv("IB_PORT", "4002"))  # 4002=paper, 4001=live

# 2026-06-11 fix, superseded 2026-07-02: clientId handling moved into
# ib_conn.ResilientIB, which draws a FRESH random id (500-9499) on every
# (re)connect attempt. That beats the old once-per-launch randomization —
# an in-process reconnect after a hard drop could still collide with the
# ghost slot of its own previous id (error 326 masked as 10141).
# GAP_BRAIN_CLIENT_ID env still wins if explicitly set.
_env_cid = os.getenv("GAP_BRAIN_CLIENT_ID")
IB_CLIENT_ID = int(_env_cid) if _env_cid else None   # None = randomize per attempt

# Buffer hygiene constants (ported from vix_mean_revert_brain.py 2026-06-11)
BB_SAMPLE_MIN_SEC     = 30    # min seconds between BB-buffer appends
BB_SAMPLE_MAX_AGE_SEC = 120   # tick older than this is considered stale
BB_DEDUP_EPS          = 1e-6  # identical-to-the-tick prints don't count

# 2026-07-02: feed-silence HEALING. Past this many seconds of VIX silence
# while quotes are expected (see _feed_expected_now), the brain forces a full
# disconnect->reconnect->resubscribe cycle instead of warning forever.
# This is the fix for the "VIX feed silent 100.1m" nights in _overnight_gap.err.
FORCE_RECONNECT_AFTER_SEC = 300

# 2026-06-04: paper-trading mode flag. True = send UDP to sniper -> IB Gateway.
# Set to False to run "watch mode" (logs to JSON only, no broker orders).
# Default ON so the brain actually places paper trades on IBKR.
ENABLE_TRADING = os.getenv("GAP_ENABLE_TRADING", "1") not in ("0", "false", "False")

UDP_IP        = os.getenv("ATHENA_UDP_IP", "127.0.0.1")
# 2026-07-02 CRITICAL FIX: this defaulted to 5007 (the RETIRED RUSTv1 engine
# port) AND sent JSON. The live Rust sniper listens on 25005 and parses CSV -
# so NO overnight signal ever reached the executor. Journal-only "trades".
UDP_RUST_PORT = int(os.getenv("UDP_RUST_PORT", "25005"))

ET = ZoneInfo("America/New_York")

# ?????? Entry/exit windows ???????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
# Corrected 2026-06-04 against actual IBKR VIX-options trading cycle:
#   08:00 PM ET      Pre-market order acceptance
#   08:15 PM ET      GTH session live (Asia + Europe)
#   09:25 AM ET      GTH closes (5-min halt before RTH)
#   09:30 AM-04:15PM RTH session (DAY brain owns this)
#   04:15-05:00 PM   Curb session (DAY brain owns this)
#   05:00-08:00 PM   HARD DARK - no trading possible
#
# Overnight brain owns 20:00 PM -> 09:25 AM the next morning.
# No overlap with the day brain, no overlap with the hard-dark gap.

# AM entry window: 4:00-5:30 AM ET (Asia just closed, Europe confirming)
ENTRY_START_HH, ENTRY_START_MM = 4, 0
ENTRY_END_HH,   ENTRY_END_MM   = 5, 30

# Evening entry window: 8:15 PM to 11:30 PM ET. 8:15 PM is the GTH open;
# we hold off entries past 11:30 PM so positions have time to develop
# before the 4:00 AM AM-window evaluation.
PM_ENTRY_START_HH, PM_ENTRY_START_MM = 20, 15
PM_ENTRY_END_HH,   PM_ENTRY_END_MM   = 23, 30

# Hard exit: 9:25 AM ET (start of the 5-min RTH halt). The day brain takes
# over at 09:30 AM and we must be flat before then.
EXIT_HH, EXIT_MM = 9, 25

# Safety backstop: if anything is still open at 9:28, dump it regardless.
# (Was 9:45; pulled in because we now exit before RTH halt instead of after open.)
BACKSTOP_HH, BACKSTOP_MM = 9, 28

# Self-shutdown trigger: when this hour:minute is reached AND no positions
# are open, the brain runs its in-process learn cycle and exits cleanly.
# Picked 9:35 ET so it never runs while RTH is open.
SELF_SHUTDOWN_HH, SELF_SHUTDOWN_MM = 9, 35

# ?????? Strategy parameters ????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
BB_PERIOD        = 20          # Bollinger band lookback (bars)
BB_STD_MULT      = 1.8         # Tighter than intraday - overnight gaps are more predictable
MIN_ZSCORE       = 1.5         # Min z-score for overnight entry (lower than intraday)

# 2026-06-04: Historical bootstrap override.
# Reads hist_overnight.json (written by historical_bootstrap.py --mode overnight)
# at module load. Overrides BB_STD_MULT, MIN_ZSCORE, COOLDOWN_SEC if fresh.
# Fails closed to coded defaults on any error.
def _apply_overnight_bootstrap():
    global BB_STD_MULT, MIN_ZSCORE
    try:
        import json as _json
        from datetime import datetime as _dt, timezone as _tz
        from pathlib import Path as _Path
        hist = _Path(__file__).resolve().parent.parent / "School" / "hist_overnight.json"
        if not hist.exists():
            return
        rec = _json.loads(hist.read_text())
        if not rec.get("ok"):
            return
        ts = rec.get("ts")
        if ts:
            try:
                age = _dt.now(_tz.utc) - _dt.fromisoformat(ts).astimezone(_tz.utc)
                if age.total_seconds() > 18 * 3600:  # 18h window (overnight refresh runs daily)
                    print(f"[HIST] overnight-bootstrap stale ({age}); keeping coded defaults")
                    return
            except Exception:
                pass
        sug = rec.get("suggested", {}) or {}
        new_bb  = sug.get("BB_STD_MULT")
        new_z   = sug.get("MIN_ZSCORE")
        if isinstance(new_bb, (int, float)) and 1.0 <= new_bb <= 3.0:
            print(f"[HIST] BB_STD_MULT: {BB_STD_MULT} -> {new_bb}")
            BB_STD_MULT = float(new_bb)
        if isinstance(new_z, (int, float)) and 0.5 <= new_z <= 3.0:
            print(f"[HIST] MIN_ZSCORE: {MIN_ZSCORE} -> {new_z}")
            MIN_ZSCORE = float(new_z)
        print(f"[HIST] Overnight bootstrapped from hist_overnight.json: {sug.get('_rationale','')}")
    except Exception as _e:
        print(f"[HIST] Bootstrap failed (keeping defaults): {_e}")

_apply_overnight_bootstrap()
VX_BIAS_THRESH   = 0.30        # VX_front - VIX_spot: > +0.30 = UP bias, < -0.30 = DOWN bias
ES_MOVE_THRESH   = 0.30        # SPX futures %chg from prev close to count as directional
COOLDOWN_SEC     = 900         # 15 min between entry attempts
MAX_HOLD_HOURS   = 18          # Safety: close position after 18h if not already closed

# ?????? V2TX / VSTOXX (Eurex) leg ???????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
# Gate: set VSTOXX_ENABLED=1 to enable. Default OFF — V2TX is Eurex (EUR) vol
# data that the account is not permissioned for; do not request it by default.
VSTOXX_ENABLED = os.getenv("VSTOXX_ENABLED", "0") not in ("0", "false", "False")

# ?????? Futures legs (VX / ES) ??????
# Gate: set ATHENA_GAP_FUTURES=1 to enable VX (CFE) and /ES (CME) futures data.
# Default OFF — the account is NOT permissioned to trade or receive data for
# futures, so we must not even ATTEMPT to resolve/subscribe them (avoids IB
# error spam and needless data-farm churn). With this off the gap strategy
# falls back to VIX spot only and skips the ES bias.
GAP_FUTURES_ENABLED = os.getenv("ATHENA_GAP_FUTURES", "0") not in ("0", "false", "False")

# V2TX Bollinger band params (same as VIX leg — symmetric mean-reversion)
V2TX_BB_PERIOD    = 20
V2TX_BB_STD_MULT  = 1.8
V2TX_MIN_ZSCORE   = 1.5
V2TX_COOLDOWN_SEC = 900        # 15 min between V2TX entry attempts

# Eurex V2TX options trade from ~03:00 ET (09:00 CET summer) to ~11:30 ET.
# Best entry: European morning open confirmation window 03:15-07:00 ET.
# Exit with the VIX leg at 09:25 ET so we're flat before US RTH distortion.
V2TX_ENTRY_START_HH, V2TX_ENTRY_START_MM = 3, 15
V2TX_ENTRY_END_HH,   V2TX_ENTRY_END_MM   = 7, 0

# ?????? Trade record ?????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
# 2026-06-04: RUSTv2 isolation ??? write to RUSTv2 root (one level up from brain/),
# NOT ../.. which would leak into the shared parent and mix with RUSTv1 history.
# Overridable via ATHENA_OVERNIGHT_TRADES_LOG env (mirrors ATHENA_TRADES_LOG).
TRADES_FILE = Path(os.getenv(
    "ATHENA_OVERNIGHT_TRADES_LOG",
    str(Path(__file__).parent.parent / "vix_overnight_trades.json"),
))


# ?????? Black-Scholes premium estimate ????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
def bs_premium(vix_spot: float, strike: float, tte_days: float, iv: float = 0.85, r: float = 0.045) -> float:
    T = tte_days / 365.0
    if T <= 0:
        return max(0.0, vix_spot - strike)
    d1 = (math.log(vix_spot / strike) + (r + 0.5 * iv ** 2) * T) / (iv * math.sqrt(T))
    d2 = d1 - iv * math.sqrt(T)
    def N(x):
        return 0.5 * (1 + math.erf(x / math.sqrt(2)))
    call = vix_spot * N(d1) - strike * math.exp(-r * T) * N(d2)
    put  = call - vix_spot + strike * math.exp(-r * T)
    return max(0.01, call if vix_spot >= strike else put)


# ?????? UDP signal sender ??????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
def send_udp(signal: dict):
    try:
        payload = json.dumps(signal).encode()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.sendto(payload, (UDP_IP, UDP_RUST_PORT))
    except Exception as e:
        log.warning(f"[UDP] Send failed: {e}")


def _osi_local_symbol(side: str, strike: float, expiry: str) -> str:
    """OCC local_symbol the sniper/IBKR expect: 'VIX   260709P00016000'."""
    right = "P" if side.upper().startswith("P") else "C"
    yymmdd = expiry[2:]                      # "20260709" -> "260709"
    return f"{'VIX':<6s}{yymmdd}{right}{int(round(strike * 1000)):08d}"


def send_sniper_signal(action: str, side: str, strike: float, expiry: str,
                       limit_price: float, confidence: float = 1.0, qty: int = 1):
    """Emit the CSV wire format the Rust sniper (UDP 25005) actually parses:
    ACTION,OSI_SYMBOL,LIMIT_PRICE,CONFIDENCE,TIMESTAMP,QTY  (same as day brain).
    Added 2026-07-02 - replaces the JSON-to-port-5007 sends that went nowhere."""
    msg = (f"{action},{_osi_local_symbol(side, strike, expiry)},"
           f"{limit_price:.2f},{confidence:.2f},{time.time()},{qty}")
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.sendto(msg.encode(), (UDP_IP, UDP_RUST_PORT))
        log.info(f"[SIGNAL] {msg}")
    except Exception as e:
        log.warning(f"[SIGNAL] send failed: {e} -- msg={msg}")


# ?????? Regime scoring ???????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
@dataclass
class OvernightSignal:
    vix_spot:     float = 0.0
    vx_front:     float = 0.0
    es_chg_pct:   float = 0.0    # SPX futures % change from prev close
    vix_mean:     float = 0.0    # rolling mean of overnight VIX bars
    vix_std:      float = 0.0
    zscore:       float = 0.0
    prior_trend:  str   = "flat" # "rising" | "falling" | "flat"
    vx_bias:      str   = "flat" # "up" | "down" | "flat"
    es_bias:      str   = "flat" # "up" | "down" | "flat"
    recommended:  str   = "none" # "PUT" | "CALL" | "none"
    confidence:   int   = 0      # 0-3 signals aligned
    strike:       float = 0.0
    expiry:       str   = ""


def score_signal(sig: OvernightSignal) -> OvernightSignal:
    """
    Combine VX bias, ES bias, and prior trend to produce a direction recommendation.

    Logic:
      - VX_front > VIX_spot by VX_BIAS_THRESH ??? market pricing VIX higher ??? PUT edge
      - VX_front < VIX_spot by VX_BIAS_THRESH ??? market pricing VIX lower  ??? CALL edge
      - /ES down ??? risk-off ??? VIX likely higher ??? PUT edge
      - /ES up   ??? risk-on  ??? VIX likely lower  ??? CALL edge
      - Prior day flat ??? strong reversal tendency (79%) ??? use Bollinger z-score to decide
      - Prior day falling ??? mean reversion UP expected overnight ??? PUT edge
      - Prior day rising  ??? mean reversion DOWN expected overnight ??? CALL edge

    Confidence = number of signals aligned (0-3).
    """
    put_score  = 0
    call_score = 0

    # VX futures bias
    contango = sig.vx_front - sig.vix_spot
    if contango > VX_BIAS_THRESH:
        sig.vx_bias = "up"
        put_score += 1
    elif contango < -VX_BIAS_THRESH:
        sig.vx_bias = "down"
        call_score += 1
    else:
        sig.vx_bias = "flat"

    # ES (SPX futures) bias
    if sig.es_chg_pct < -ES_MOVE_THRESH:
        sig.es_bias = "down"   # equities falling ??? risk-off ??? VIX UP
        put_score += 1
    elif sig.es_chg_pct > ES_MOVE_THRESH:
        sig.es_bias = "up"     # equities rising  ??? risk-on  ??? VIX DOWN
        call_score += 1
    else:
        sig.es_bias = "flat"

    # Prior trend (mean-reversion tendency)
    if sig.prior_trend == "falling":
        put_score += 1    # VIX fell yesterday ??? likely bounces overnight
    elif sig.prior_trend == "rising":
        call_score += 1   # VIX rose yesterday ??? likely compresses overnight

    # Bollinger z-score
    if sig.zscore > MIN_ZSCORE:
        put_score += 1    # VIX above band during overnight ??? fade the spike
    elif sig.zscore < -MIN_ZSCORE:
        call_score += 1   # VIX below band ??? fade the dip

    if put_score > call_score:
        sig.recommended = "PUT"
        sig.confidence = put_score
    elif call_score > put_score:
        sig.recommended = "CALL"
        sig.confidence = call_score
    else:
        sig.recommended = "none"
        sig.confidence = 0

    return sig


# ?????? Position dataclass ???????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
@dataclass
class OvernightPosition:
    side:              str
    strike:            float
    expiry:            str
    entry_vix:         float
    entry_premium_est: float
    entry_time:        str
    signal:            OvernightSignal
    peak_premium:      float = 0.0
    entry_zscore:      float = 0.0


# ?????? Main brain ???????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
class OvernightGapBrain:

    def __init__(self, force_entry_side: Optional[str] = None):
        # 2026-07-02: connection owned by ResilientIB — auto-reconnect with
        # backoff, resubscribe-on-reconnect, feed-silence healing, and
        # watchdog escalation (_gw_cycle_request.json) when the Gateway is
        # truly gone. self.ib stays valid: it's the manager's IB instance.
        self.conn             = ResilientIB("overnight_gap",
                                            client_id=IB_CLIENT_ID,
                                            market_data_type=1)
        self.ib               = self.conn.ib
        self.vix_buffer       = deque(maxlen=BB_PERIOD * 3)
        self.position: Optional[OvernightPosition] = None
        self.last_entry_time  = 0.0
        self.session_trades   = []
        self.force_entry_side = force_entry_side   # None = auto, "PUT"/"CALL" = manual

        # 2026-07-06: durable session-tape throttle (School/tape/*.jsonl).
        # State writes happen every 5s tick; tape samples every 30s is plenty
        # for the counterfactual learner and keeps a night under ~1 MB.
        self._last_tape_ts: float = 0.0

        # Buffer hygiene tracking (ported from vix_mean_revert_brain.py 2026-06-11)
        self.last_buffer_append_ts: float = 0.0
        self.last_buffer_value:     float = 0.0
        self.last_tick_ts:          float = 0.0
        # 2026-07-02: feed LIVENESS anchor - advances on any fresh print, even
        # byte-identical reprints (quiet tape != dead feed; see day brain fix).
        self.last_feed_ts:          float = 0.0
        self.stale_feed:            bool  = False
        self.regime_break:          bool  = False
        self.regime_break_reason:   str   = ""

        # Live market data
        self._vix_tick        = None
        self._vx_tick         = None
        self._es_tick         = None
        self._es_prev_close   = None

        # V2TX / VSTOXX (Eurex) leg
        self._v2tx_tick             = None
        self._v2tx_buffer           = deque(maxlen=V2TX_BB_PERIOD * 3)
        self._v2tx_position: Optional[OvernightPosition] = None
        self._v2tx_last_entry       = 0.0
        # V2TX buffer hygiene (mirrors VIX leg)
        self._v2tx_last_append_ts: float = 0.0
        self._v2tx_last_value:     float = 0.0

    # ?????? Connection ????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????

    async def connect(self):
        # 2026-07-02: single-shot connectAsync replaced by ResilientIB.start().
        # Registering subscribe_market_data means it re-runs after EVERY
        # reconnect — market-data subscriptions do NOT survive a Gateway
        # restart even when the process does. start() retries forever with
        # backoff, so a 20:00 launch against a dead Gateway just waits.
        self.conn.register("market_data", self.subscribe_market_data)
        self.conn.add_reconnect_callback(self._after_reconnect)
        log.info(f"[GAP] Connecting to IB Gateway {IB_HOST}:{IB_PORT} "
                 f"(resilient, lib={IB_LIB})...")
        await self.conn.start()
        log.info("[GAP] Connected.")

    def _after_reconnect(self):
        """Post-reconnect grace: reset feed anchors so the silence detector
        measures the NEW session instead of instantly re-kicking a connection
        that just came back."""
        self.last_tick_ts = time.time()
        self.last_feed_ts = time.time()
        self.stale_feed   = False
        log.info("[GAP] reconnect complete — feed anchors reset, warming up")

    def _feed_expected_now(self) -> bool:
        """True when VIX quotes should be flowing for THIS brain's session
        (GTH 20:15 -> 09:25 ET). Outside that — the 17:00-20:00 hard-dark,
        the 09:25 halt, warm-up edges — silence is normal: warn, don't kick."""
        t = datetime.now(ET).time()
        return t >= dtime(20, 25) or t <= dtime(9, 20)

    # ── Contract auto-roll ────────────────────────────────────────────────────
    async def _resolve_front_month(self, sym: str, exchange: str) -> Optional[Future]:
        """Ask IB for all contracts for `sym` and return the nearest unexpired one.
        Fixes Error 321 ("please enter a local symbol or expiry") when passing a
        bare Future() with no lastTradeDateOrContractMonth, and avoids the
        ambiguous-contract warning when multiple expiries are returned.
        Auto-rolls on every brain restart — no manual date edits ever needed.
        """
        try:
            details = await self.ib.reqContractDetailsAsync(
                Future(symbol=sym, exchange=exchange)
            )
            if not details:
                log.warning(f"[GAP] No contract details returned for {sym}/{exchange}")
                return None
            today = date.today().strftime("%Y%m%d")
            valid = [
                d.contract for d in details
                if d.contract.lastTradeDateOrContractMonth >= today
            ]
            if not valid:
                log.warning(f"[GAP] No live expiries for {sym} on or after {today}")
                return None
            valid.sort(key=lambda c: c.lastTradeDateOrContractMonth)
            front = valid[0]
            log.info(
                f"[GAP] {sym} front-month resolved: "
                f"{front.localSymbol or front.lastTradeDateOrContractMonth}"
                f"  (conId={front.conId})"
            )
            return front
        except Exception as e:
            log.warning(f"[GAP] Contract details lookup failed for {sym}/{exchange}: {e}")
            return None

    async def subscribe_market_data(self):
        # VIX spot (Index — no expiry needed)
        vix = Index("VIX", "CBOE")
        await self.ib.qualifyContractsAsync(vix)
        self._vix_tick = self.ib.reqMktData(vix, "", False, False)

        # VX (CFE) and /ES (CME) front-month futures — GATED OFF by default.
        # Account is not permissioned for futures data/trading, so we do not
        # even attempt to resolve or subscribe them (no IB error spam).
        if GAP_FUTURES_ENABLED:
            # VX front-month futures — auto-roll via reqContractDetails
            vxf = await self._resolve_front_month("VX", "CFE")
            if vxf is not None:
                try:
                    self._vx_tick = self.ib.reqMktData(vxf, "", False, False)
                    log.info(f"[GAP] Subscribed VX: {vxf.localSymbol}")
                except Exception as e:
                    log.warning(f"[GAP] VX market data subscribe failed: {e} — using VIX spot only")
            else:
                log.warning("[GAP] VX futures unavailable — term-structure will use VIX spot only")

            # /ES front-month futures — auto-roll via reqContractDetails
            esf = await self._resolve_front_month("ES", "CME")
            if esf is not None:
                try:
                    self._es_tick = self.ib.reqMktData(esf, "", False, False)
                    log.info(f"[GAP] Subscribed ES: {esf.localSymbol}")
                except Exception as e:
                    log.warning(f"[GAP] ES market data subscribe failed: {e} — skipping ES bias")
            else:
                log.warning("[GAP] /ES futures unavailable — ES bias will be skipped")
        else:
            self._vx_tick = None
            self._es_tick = None
            log.info("[GAP] ATHENA_GAP_FUTURES=0 — VX/ES futures skipped (no perms); "
                     "term-structure uses VIX spot only, ES bias off")

        # V2TX / VSTOXX index (Eurex) — optional; falls back to disabled on error
        if VSTOXX_ENABLED:
            try:
                v2tx_idx = Index("V2TX", "EUREX", "EUR")
                await self.ib.qualifyContractsAsync(v2tx_idx)
                self._v2tx_tick = self.ib.reqMktData(v2tx_idx, "", False, False)
                log.info("[GAP] Subscribed V2TX (VSTOXX — Eurex, EUR)")
            except Exception as e:
                log.warning(f"[GAP] V2TX subscription failed: {e} — VSTOXX leg disabled this session")
                self._v2tx_tick = None
        else:
            log.info("[GAP] VSTOXX_ENABLED=0 — V2TX leg skipped")

        log.info("[GAP] Market data subscribed. Warming up 5s...")
        await asyncio.sleep(5)

    # ?????? Market data helpers ?????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????

    def _vix_spot(self) -> float:
        # First try IBKR (works during US RTH)
        if self._vix_tick:
            for attr in ("last", "close", "bid"):
                v = getattr(self._vix_tick, attr, None)
                if v and not math.isnan(v) and v > 0:
                    return float(v)
        # Overnight fallback: Yahoo via regional fetcher
        try:
            if not hasattr(self, '_regional_fetcher') or self._regional_fetcher is None:
                from regional_vol_fetcher import RegionalVolFetcher
                self._regional_fetcher = RegionalVolFetcher()
            us = self._regional_fetcher.get_region("US")
            if us is not None and us.value is not None:
                return float(us.value)
        except Exception:
            pass
        return 0.0

    def _vx_front(self) -> float:
        # First try IBKR (rarely works - user has no CFE data)
        if self._vx_tick:
            for attr in ("last", "close", "bid"):
                v = getattr(self._vx_tick, attr, None)
                if v and not math.isnan(v) and v > 0:
                    return float(v)
        # Overnight fallback: Databento /VX continuous futures (GLBX.MDP3).
        # GATED OFF — account is not subscribed to the GLBX.MDP3 futures dataset,
        # so these requests only 422. Enable with ATHENA_GAP_FUTURES=1.
        if GAP_FUTURES_ENABLED:
            try:
                if not hasattr(self, '_dbn_fetcher') or self._dbn_fetcher is None:
                    from databento_fetcher import DatabentoFetcher
                    self._dbn_fetcher = DatabentoFetcher()
                close = self._dbn_fetcher.get_latest_close("VX.c.0")
                if close is not None and close > 0:
                    return float(close)
            except Exception:
                pass
        return self._vix_spot()  # final fallback to spot

    def _es_chg_pct(self) -> float:
        # First try IBKR
        if self._es_tick:
            last = getattr(self._es_tick, "last", None)
            prev = getattr(self._es_tick, "close", None)
            if last and prev and not math.isnan(last) and not math.isnan(prev) and prev > 0:
                return 100.0 * (last - prev) / prev
        # Overnight fallback: Databento /ES 6-hour change (GLBX.MDP3 futures).
        # GATED OFF — no GLBX.MDP3 subscription. Enable with ATHENA_GAP_FUTURES=1.
        if GAP_FUTURES_ENABLED:
            try:
                if not hasattr(self, '_dbn_fetcher') or self._dbn_fetcher is None:
                    from databento_fetcher import DatabentoFetcher
                    self._dbn_fetcher = DatabentoFetcher()
                chg = self._dbn_fetcher.get_session_change_pct("ES.c.0")
                if chg is not None:
                    return float(chg)
            except Exception:
                pass
        return 0.0

    # ?????? V2TX / VSTOXX data helpers ??????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????

    def _v2tx_spot(self) -> float:
        """Return current VSTOXX index level from IBKR market data tick."""
        if self._v2tx_tick:
            for attr in ("last", "close", "bid"):
                v = getattr(self._v2tx_tick, attr, None)
                if v and not math.isnan(v) and v > 0:
                    return float(v)
        return 0.0

    def _update_v2tx_buffer(self, v2tx: float):
        """Append V2TX to the rolling BB buffer with dedup + cadence gates."""
        if v2tx <= 0:
            return
        if not (self.ib is not None and self.ib.isConnected()):
            return
        now = time.time()
        changed   = abs(v2tx - self._v2tx_last_value) > BB_DEDUP_EPS
        cadence_ok = (now - self._v2tx_last_append_ts) >= BB_SAMPLE_MIN_SEC
        if changed and (cadence_ok or self._v2tx_last_append_ts == 0):
            self._v2tx_buffer.append(v2tx)
            self._v2tx_last_append_ts = now
            self._v2tx_last_value     = v2tx

    def _v2tx_bb(self):
        buf = list(self._v2tx_buffer)
        if len(buf) < 5:
            return None, None, None
        mean  = statistics.mean(buf)
        std   = statistics.stdev(buf) if len(buf) >= 2 else 0.001
        upper = mean + V2TX_BB_STD_MULT * std
        lower = mean - V2TX_BB_STD_MULT * std
        return mean, upper, lower

    def _v2tx_zscore(self, v2tx: float) -> float:
        buf = list(self._v2tx_buffer)
        if len(buf) < 5:
            return 0.0
        mean = statistics.mean(buf)
        std  = statistics.stdev(buf) if len(buf) >= 2 else 0.001
        return (v2tx - mean) / std if std > 0 else 0.0

    def _in_v2tx_entry_window(self) -> bool:
        """True during European market hours: 03:15-07:00 ET."""
        now = datetime.now(ET).time()
        return dtime(V2TX_ENTRY_START_HH, V2TX_ENTRY_START_MM) <= now <= dtime(V2TX_ENTRY_END_HH, V2TX_ENTRY_END_MM)

    def _regional_snapshot(self) -> dict:
        """Return current multi-region vol snapshot for state-file visibility
        and time-weighted decisions. Cached at the fetcher layer (60s TTL).
        """
        try:
            if not hasattr(self, '_regional_fetcher') or self._regional_fetcher is None:
                from regional_vol_fetcher import RegionalVolFetcher
                self._regional_fetcher = RegionalVolFetcher()
            snapshots = self._regional_fetcher.get_all()
            return {
                r: {"value": s.value, "z": s.zscore, "pct": s.pct_change}
                for r, s in snapshots.items() if s is not None and s.value is not None
            }
        except Exception:
            return {}

    # ?????? Bollinger band ????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????

    def _update_buffer(self, vix: float):
        """Append VIX to the rolling BB buffer with dedup + cadence + IB-connected
        gates. Ported from vix_mean_revert_brain.py - prevents the stale-feed
        collapse bug where identical reprints jammed the buffer flat.
        """
        if vix <= 0:
            return
        ib_live = self.ib is not None and self.ib.isConnected()
        if not ib_live:
            self.stale_feed = True
            return
        now = time.time()
        changed = abs(vix - self.last_buffer_value) > BB_DEDUP_EPS
        cadence_ok = (now - self.last_buffer_append_ts) >= BB_SAMPLE_MIN_SEC
        # 2026-07-02: liveness vs buffer hygiene are SEPARATE concerns. Judge
        # feed life by the IB ticker's own clock when available; a changed
        # print from any source (incl. Yahoo fallback) also proves life.
        _tt = getattr(self._vix_tick, "time", None) if self._vix_tick else None
        if _tt is not None:
            try:
                _age = now - _tt.timestamp()
                if _age <= 300:
                    self.last_feed_ts = max(self.last_feed_ts, now - _age)
                    self.stale_feed = False
            except Exception:
                pass
        if changed:
            self.last_feed_ts = now
        if changed and (cadence_ok or self.last_buffer_append_ts == 0):
            self.vix_buffer.append(vix)
            self.last_buffer_append_ts = now
            self.last_buffer_value     = vix
            self.last_tick_ts          = now
            self.stale_feed            = False
        # else: print is either too soon (cadence_ok=False) or a stale dupe -
        # do NOT append, do NOT pollute the rolling stats.

    def _check_regime_break(self):
        """Raise regime_break when the brain is blind (IB disconnect or long
        feed silence). Lighter-weight than the RTH version because the overnight
        gap brain doesn't subscribe to SPY for the price-vs-vol divergence check.
        """
        reasons = []
        if not (self.ib is not None and self.ib.isConnected()):
            reasons.append("IB not connected")
        SILENT_THRESHOLD = max(180, 6 * BB_SAMPLE_MIN_SEC)
        _last_alive = max(self.last_feed_ts, self.last_tick_ts)
        if _last_alive > 0 and (time.time() - _last_alive) > SILENT_THRESHOLD:
            silent_for = time.time() - _last_alive
            mins = silent_for / 60.0
            reasons.append(f"VIX feed silent {mins:.1f}m")
            # 2026-07-02: don't just warn — HEAL. A half-dead socket still
            # reports isConnected()=True, so only this detector knows the
            # feed is deaf. kick() is rate-limited inside ResilientIB, so
            # calling it from this 5s loop is safe.
            if silent_for > FORCE_RECONNECT_AFTER_SEC and self._feed_expected_now():
                self.conn.kick(f"VIX feed silent {mins:.1f}m")
        if reasons:
            new_reason = " | ".join(reasons)
            if not self.regime_break or new_reason != self.regime_break_reason:
                log.warning(f"[GAP_REGIME_BREAK] {new_reason}")
            self.regime_break = True
            self.regime_break_reason = new_reason
        else:
            if self.regime_break:
                log.info("[GAP_REGIME_BREAK] cleared")
            self.regime_break = False
            self.regime_break_reason = ""

    def _bb(self):
        buf = list(self.vix_buffer)
        if len(buf) < 5:
            return None, None, None
        mean = statistics.mean(buf)
        std  = statistics.stdev(buf) if len(buf) >= 2 else 0.001
        upper = mean + BB_STD_MULT * std
        lower = mean - BB_STD_MULT * std
        return mean, upper, lower

    def _zscore(self, vix: float) -> float:
        buf = list(self.vix_buffer)
        if len(buf) < 5:
            return 0.0
        mean = statistics.mean(buf)
        std  = statistics.stdev(buf) if len(buf) >= 2 else 0.001
        return (vix - mean) / std if std > 0 else 0.0

    # ?????? Prior day trend ?????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????

    def _prior_trend(self) -> str:
        """Read vix_trades.json to infer prior session trend."""
        trades_path = TRADES_FILE.parent.parent / "vix_trades.json"
        if not trades_path.exists():
            return "flat"
        try:
            raw = trades_path.read_text(errors="replace").strip()
            last = raw.rfind("}")
            if last == -1:
                return "flat"
            raw = raw[:last + 1]
            if not raw.endswith("]"):
                raw += "]"
            if not raw.startswith("["):
                raw = "[" + raw
            trades = json.loads(raw)
            if not trades:
                return "flat"
            trades.sort(key=lambda t: t.get("entry_timestamp", ""))
            today = datetime.now(ET).date().isoformat()
            yesterday_trades = [t for t in trades if t.get("entry_timestamp", "")[:10] < today]
            if not yesterday_trades:
                return "flat"
            last_day = yesterday_trades[-1]["entry_timestamp"][:10]
            day_trades = [t for t in yesterday_trades if t.get("entry_timestamp", "")[:10] == last_day]
            if not day_trades:
                return "flat"
            first_vix = day_trades[0].get("entry_vix", 0)
            last_vix  = day_trades[-1].get("entry_vix", 0)
            delta = last_vix - first_vix
            if delta > 0.3:
                return "rising"
            elif delta < -0.3:
                return "falling"
            return "flat"
        except Exception:
            return "flat"

    # ?????? Next expiry ?????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????

    def _next_friday_expiry(self) -> str:
        d = date.today()
        days_ahead = 4 - d.weekday()  # Friday = 4
        if days_ahead <= 0:
            days_ahead += 7
        # Make sure we have at least 1 day (don't hold to same-day expiry)
        if days_ahead < 2:
            days_ahead += 7
        friday = d + timedelta(days=days_ahead)
        return friday.strftime("%Y%m%d")

    # ?????? Option premium ????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????

    def _premium_est(self, vix: float, strike: float, expiry: str) -> float:
        try:
            exp_date = datetime.strptime(expiry, "%Y%m%d").date()
            tte = (exp_date - date.today()).days
            return bs_premium(vix, strike, tte)
        except Exception:
            return 1.0

    # ?????? Entry logic ?????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????

    def _in_entry_window(self) -> bool:
        now = datetime.now(ET).time()
        am_window = dtime(ENTRY_START_HH, ENTRY_START_MM) <= now <= dtime(ENTRY_END_HH, ENTRY_END_MM)
        pm_window = dtime(PM_ENTRY_START_HH, PM_ENTRY_START_MM) <= now <= dtime(PM_ENTRY_END_HH, PM_ENTRY_END_MM)
        return am_window or pm_window

    def _past_exit_time(self) -> bool:
        now = datetime.now(ET).time()
        return now >= dtime(EXIT_HH, EXIT_MM)

    def _past_backstop(self) -> bool:
        now = datetime.now(ET).time()
        return now >= dtime(BACKSTOP_HH, BACKSTOP_MM)

    async def try_enter(self):
        import time as _time
        if self.position is not None:
            return
        if _time.time() - self.last_entry_time < COOLDOWN_SEC:
            return

        vix  = self._vix_spot()
        vxf  = self._vx_front()
        es   = self._es_chg_pct()
        z    = self._zscore(vix)
        mean, upper, lower = self._bb()

        if not mean or vix <= 0:
            return

        sig = OvernightSignal(
            vix_spot    = vix,
            vx_front    = vxf,
            es_chg_pct  = es,
            vix_mean    = mean,
            vix_std     = (upper - mean) / BB_STD_MULT,
            zscore      = z,
            prior_trend = self._prior_trend(),
        )
        sig = score_signal(sig)

        # Override if manual
        if self.force_entry_side:
            sig.recommended = self.force_entry_side
            sig.confidence  = 3

        if sig.recommended == "none" and not self.force_entry_side:
            log.info(f"[GAP] No clear signal: VX_bias={sig.vx_bias} ES_bias={sig.es_bias} prior={sig.prior_trend} z={z:.2f}")
            return

        if sig.confidence < 2 and not self.force_entry_side:
            log.info(f"[GAP] Low confidence ({sig.confidence}/3 signals) ??? skipping")
            return

        # Strike selection: ATM rounded to nearest 0.5
        strike = round(vix * 2) / 2
        expiry = self._next_friday_expiry()
        premium = self._premium_est(vix, strike, expiry)

        sig.strike = strike
        sig.expiry = expiry

        self.position = OvernightPosition(
            side              = sig.recommended,
            strike            = strike,
            expiry            = expiry,
            entry_vix         = vix,
            entry_premium_est = premium,
            entry_time        = datetime.now(ET).isoformat(),
            signal            = sig,
            peak_premium      = premium,
            entry_zscore      = z,
        )

        self.last_entry_time = _time.time()

        # ?????? Log ENTRY to JSON FIRST (before any broker send). ????????????????????????????????????
        # This way, even if IBKR/UDP fails, we still have a record of every
        # attempted trade for the learner to score against.
        entry_record = {
            "type":        "ENTRY",
            "ts":          datetime.now(ET).isoformat(),
            "strategy":    "OVERNIGHT_GAP",
            "side":        sig.recommended,
            "strike":      strike,
            "expiry":      expiry,
            "vix":         round(vix, 3),
            "zscore":      round(z, 3),
            "confidence":  sig.confidence,
            "premium_est": round(premium, 4),
            "vx_bias":     sig.vx_bias,
            "es_bias":     sig.es_bias,
            "prior_trend": sig.prior_trend,
            "trading_enabled": ENABLE_TRADING,
            # 2026-07-06: learner context (School/08 + School/14).
            "intl_regime_at_entry": self._intl_regime_now(),
            # The overnight plan ALWAYS resolves at the next RTH open -- an
            # open position tonight is pending-by-design, not a loss. The
            # learners must not score this trade before resolve_by.
            "resolve_by": self._next_exit_iso(),
        }
        try:
            tf = TRADES_FILE
            existing = []
            if tf.exists():
                try:
                    existing = json.loads(tf.read_text(errors="replace"))
                except Exception:
                    existing = []
            existing.append(entry_record)
            tf.write_text(json.dumps(existing, indent=2))
        except Exception as e:
            log.warning(f"[GAP] Entry-log save failed (continuing): {e}")

        # ?????? UDP signal to executor (gated by ENABLE_TRADING) ???????????????????????????????????????
        if ENABLE_TRADING:
            send_sniper_signal("BUY", sig.recommended, strike, expiry,
                               limit_price=premium,
                               confidence=min(sig.confidence / 3.0, 1.0))
        else:
            log.info("[GAP] WATCH MODE - skipping UDP send (ENABLE_TRADING=False)")

        log.info(
            f"\n{'='*68}\n"
            f"  [GAP ENTRY] {sig.recommended} | VIX={vix:.2f}  z={z:+.2f}\n"
            f"  Strike: {strike}  Expiry: {expiry}  Premium est: {premium:.4f}\n"
            f"  VX_bias={sig.vx_bias}  ES_bias={sig.es_bias}  prior={sig.prior_trend}\n"
            f"  Confidence: {sig.confidence}/3 signals aligned\n"
            f"  Target exit: {EXIT_HH:02d}:{EXIT_MM:02d} ET (RTH open explosion)\n"
            f"{'='*68}"
        )

    # ?????? Exit logic ????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????

    async def exit_position(self, reason: str):
        if self.position is None:
            return

        vix  = self._vix_spot()
        pos  = self.position
        exit_premium = self._premium_est(vix, pos.strike, pos.expiry)
        pnl  = exit_premium - pos.entry_premium_est

        # Build trade record
        trade = {
            "strategy":        "OVERNIGHT_GAP",
            "entry_timestamp": pos.entry_time,
            "exit_timestamp":  datetime.now(ET).isoformat(),
            "side":            pos.side,
            "strike":          pos.strike,
            "expiry":          pos.expiry,
            "entry_vix":       pos.entry_vix,
            "exit_vix":        vix,
            "entry_zscore":    round(pos.entry_zscore, 4),
            "entry_premium":   round(pos.entry_premium_est, 5),
            "exit_premium":    round(exit_premium, 5),
            "premium_pnl":     round(pnl, 5),
            "held_min":        round((datetime.now(ET) - datetime.fromisoformat(pos.entry_time)).total_seconds() / 60, 2),
            "reason":          reason,
            "vx_bias":         pos.signal.vx_bias,
            "es_bias":         pos.signal.es_bias,
            "prior_trend":     pos.signal.prior_trend,
            "confidence":      pos.signal.confidence,
            # 2026-07-06: learner context (School/08 + School/14).
            "intl_regime_at_entry": self._intl_regime_now(),
        }
        self.session_trades.append(trade)

        # Append to trades file
        try:
            tf = TRADES_FILE
            existing = []
            if tf.exists():
                try:
                    existing = json.loads(tf.read_text(errors="replace"))
                except Exception:
                    existing = []
            existing.append(trade)
            tf.write_text(json.dumps(existing, indent=2))
        except Exception as e:
            log.warning(f"[GAP] Trade save failed: {e}")

        if ENABLE_TRADING:
            send_sniper_signal("SELL", pos.side, pos.strike, pos.expiry,
                               limit_price=exit_premium)

        pnl_str = f"+{pnl:.4f}" if pnl >= 0 else f"{pnl:.4f}"
        log.info(
            f"\n{'='*68}\n"
            f"  [GAP EXIT] {pos.side} @ VIX {pos.entry_vix:.2f} ??? {vix:.2f}\n"
            f"  Premium: {pos.entry_premium_est:.4f} ??? {exit_premium:.4f}  P&L: {pnl_str}\n"
            f"  Held: {trade['held_min']:.1f} min  Reason: {reason}\n"
            f"{'='*68}"
        )

        self.position = None

    # ?????? V2TX / VSTOXX entry / exit ????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????

    async def try_enter_v2tx(self):
        """Parallel to try_enter() — mean-reversion entry on VSTOXX Bollinger band."""
        import time as _time
        if self._v2tx_position is not None:
            return
        if not VSTOXX_ENABLED or self._v2tx_tick is None:
            return
        if _time.time() - self._v2tx_last_entry < V2TX_COOLDOWN_SEC:
            return

        v2tx = self._v2tx_spot()
        z    = self._v2tx_zscore(v2tx)
        mean, upper, lower = self._v2tx_bb()

        if not mean or v2tx <= 0:
            return

        # BB mean-reversion: above upper band → fade spike (PUT),
        # below lower band → buy the dip (CALL).
        if z > V2TX_MIN_ZSCORE:
            side = "PUT"
        elif z < -V2TX_MIN_ZSCORE:
            side = "CALL"
        else:
            log.info(f"[V2TX] No signal: z={z:.2f} (need |z| > {V2TX_MIN_ZSCORE})")
            return

        strike  = round(v2tx * 2) / 2            # ATM, nearest 0.5
        expiry  = self._next_friday_expiry()      # proxy; IB resolves actual Eurex expiry
        premium = self._premium_est(v2tx, strike, expiry)

        self._v2tx_position = OvernightPosition(
            side              = side,
            strike            = strike,
            expiry            = expiry,
            entry_vix         = v2tx,
            entry_premium_est = premium,
            entry_time        = datetime.now(ET).isoformat(),
            signal            = OvernightSignal(vix_spot=v2tx, zscore=z, recommended=side, confidence=2),
            peak_premium      = premium,
            entry_zscore      = z,
        )
        self._v2tx_last_entry = _time.time()

        # Log entry record
        entry_record = {
            "type":        "ENTRY",
            "ts":          datetime.now(ET).isoformat(),
            "strategy":    "OVERNIGHT_V2TX",
            "instrument":  "V2TX",
            "exchange":    "EUREX",
            "currency":    "EUR",
            "side":        side,
            "strike":      strike,
            "expiry":      expiry,
            "v2tx":        round(v2tx, 3),
            "zscore":      round(z, 3),
            "confidence":  2,
            "premium_est": round(premium, 4),
            "trading_enabled": ENABLE_TRADING,
        }
        try:
            tf = TRADES_FILE
            existing = []
            if tf.exists():
                try:
                    existing = json.loads(tf.read_text(errors="replace"))
                except Exception:
                    existing = []
            existing.append(entry_record)
            tf.write_text(json.dumps(existing, indent=2))
        except Exception as e:
            log.warning(f"[V2TX] Entry-log save failed (continuing): {e}")

        # UDP signal — includes instrument/exchange/currency so sniper routes to Eurex
        if ENABLE_TRADING:
            send_udp({
                "action":     "ENTER",
                "instrument": "V2TX",
                "exchange":   "EUREX",
                "currency":   "EUR",
                "side":       side,
                "strike":     strike,
                "expiry":     expiry,
                "strategy":   "OVERNIGHT_V2TX",
                "v2tx":       round(v2tx, 3),
                "zscore":     round(z, 3),
                "confidence": 2,
                "premium_est": round(premium, 4),
            })
        else:
            log.info("[V2TX] WATCH MODE — skipping UDP send")

        log.info(
            f"\n{'='*68}\n"
            f"  [V2TX ENTRY] {side} | VSTOXX={v2tx:.2f}  z={z:+.2f}\n"
            f"  Strike: {strike}  Expiry: {expiry}  Premium est: {premium:.4f}\n"
            f"  Exchange: EUREX  Currency: EUR\n"
            f"{'='*68}"
        )

    async def exit_v2tx_position(self, reason: str):
        """Close the open VSTOXX position and log the trade."""
        if self._v2tx_position is None:
            return

        v2tx = self._v2tx_spot()
        pos  = self._v2tx_position
        # If feed is dead, estimate using entry price (better than 0)
        exit_underlying = v2tx if v2tx > 0 else pos.entry_vix
        exit_premium    = self._premium_est(exit_underlying, pos.strike, pos.expiry)
        pnl             = exit_premium - pos.entry_premium_est

        trade = {
            "strategy":        "OVERNIGHT_V2TX",
            "instrument":      "V2TX",
            "exchange":        "EUREX",
            "currency":        "EUR",
            "entry_timestamp": pos.entry_time,
            "exit_timestamp":  datetime.now(ET).isoformat(),
            "side":            pos.side,
            "strike":          pos.strike,
            "expiry":          pos.expiry,
            "entry_v2tx":      pos.entry_vix,
            "exit_v2tx":       v2tx,
            "entry_zscore":    round(pos.entry_zscore, 4),
            "entry_premium":   round(pos.entry_premium_est, 5),
            "exit_premium":    round(exit_premium, 5),
            "premium_pnl":     round(pnl, 5),
            "held_min":        round((datetime.now(ET) - datetime.fromisoformat(pos.entry_time)).total_seconds() / 60, 2),
            "reason":          reason,
        }
        self.session_trades.append(trade)

        try:
            tf = TRADES_FILE
            existing = []
            if tf.exists():
                try:
                    existing = json.loads(tf.read_text(errors="replace"))
                except Exception:
                    existing = []
            existing.append(trade)
            tf.write_text(json.dumps(existing, indent=2))
        except Exception as e:
            log.warning(f"[V2TX] Trade save failed: {e}")

        if ENABLE_TRADING:
            send_udp({
                "action":     "EXIT",
                "instrument": "V2TX",
                "exchange":   "EUREX",
                "currency":   "EUR",
                "strategy":   "OVERNIGHT_V2TX",
                "side":       pos.side,
                "strike":     pos.strike,
                "expiry":     pos.expiry,
                "reason":     reason,
                "pnl_est":    round(pnl, 5),
            })

        pnl_str = f"+{pnl:.4f}" if pnl >= 0 else f"{pnl:.4f}"
        log.info(
            f"\n{'='*68}\n"
            f"  [V2TX EXIT] {pos.side} @ VSTOXX {pos.entry_vix:.2f} → {v2tx:.2f}\n"
            f"  Premium: {pos.entry_premium_est:.4f} → {exit_premium:.4f}  P&L: {pnl_str}\n"
            f"  Held: {trade['held_min']:.1f} min  Reason: {reason}\n"
            f"{'='*68}"
        )
        self._v2tx_position = None

    # ?????? Dashboard state writer ????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
    def _write_state_for_dashboard(self, vix: float):
        """Write a state JSON for the dashboard. Uses the SAME schema as the
        RTH brain so the TUI/HTML dashboard can read either brain transparently.
        Writes to _vix_overnight_state.json so it doesn't collide with the RTH
        brain's _vix_brain_state.json.
        """
        mean, upper, lower = self._bb()
        z = self._zscore(vix) if mean else 0.0
        std = 0.0
        if mean and upper:
            std = (upper - mean) / BB_STD_MULT

        positions = []
        if self.position:
            try:
                entry_dt = datetime.fromisoformat(self.position.entry_time)
                held_min = (datetime.now(ET) - entry_dt).total_seconds() / 60.0
            except Exception:
                held_min = 0.0
            positions.append({
                "side":          self.position.side,
                "expiry":        self.position.expiry,
                "strike":        self.position.strike,
                "entry_vix":     round(self.position.entry_vix, 2),
                "entry_zscore":  round(self.position.entry_zscore, 2),
                "held_min":      round(held_min, 1),
                "pnl_vix":       round(self.position.entry_vix - vix if self.position.side == "PUT" else vix - self.position.entry_vix, 2),
            })

        state = {
            "ts":              time.time(),
            "brain":           "overnight_gap",
            "connected":       self.ib.isConnected() if self.ib else False,
            # 2026-07-02: ResilientIB telemetry (conn_lib, conn_connected,
            # conn_reconnects_today, conn_consec_failures, ...) — read by
            # ATHENA STATUS for the per-module FEED/CONN column.
            **self.conn.status(),
            "trading_enabled": ENABLE_TRADING,
            "vix":             round(vix, 2),
            "vix_mean":        round(mean, 2)  if mean  else 0.0,
            "bb_upper":        round(upper, 2) if upper else 0.0,
            "bb_lower":        round(lower, 2) if lower else 0.0,
            "bb_std_mult":     BB_STD_MULT,
            "vix_stdev":       round(std, 4),
            "z_score":         round(z, 3),
            "vvix":            0.0,    # overnight brain doesn't subscribe to VVIX
            "vx_front":        round(self._vx_front(), 2),
            "spy":             0.0,    # overnight brain uses /ES not SPY
            "contango":        round(self._vx_front() - vix, 2),
            "slope":           0.0,
            "box_state":       "warming up" if not mean else ("above_upper" if vix > upper else ("below_lower" if vix < lower else "mid")),
            "regime":          "OVERNIGHT_GAP",
            "intl_regime":     "n/a",
            "buffer_fill":     len(self.vix_buffer),
            "buffer_cap":      BB_PERIOD * 3,
            "stale_feed":      bool(self.stale_feed),
            "regime_break":    bool(self.regime_break),
            "regime_break_reason": self.regime_break_reason,
            "last_tick_age_sec": round(time.time() - self.last_tick_ts, 1) if self.last_tick_ts else None,
            "target_expiry":   "",
            "positions":       positions,
            "session_trades":  len(self.session_trades),
            "session_wins":    sum(1 for t in self.session_trades if t.get("pnl", 0) > 0),
            "daily_pnl":       round(sum(t.get("pnl", 0) for t in self.session_trades), 2),
            # Multi-region vol snapshot - visible to dashboard
            "regional_vols":   self._regional_snapshot(),
            "params": {
                "bb_period": BB_PERIOD,
                "bb_std_multiplier": BB_STD_MULT,
            },
            # V2TX / VSTOXX leg
            "v2tx": self._v2tx_state_dict(),
        }
        # -- Durable session tape tee (learner input; best-effort) -----------
        # Throttled to 30s. Gives athena_learn_counterfactual a full-night
        # replay source; the state file below is overwritten every 5s and
        # therefore useless for that.
        try:
            now_ts = time.time()
            if vix > 0 and mean and (now_ts - self._last_tape_ts) >= 30.0:
                from session_tape import append_tape
                append_tape("overnight", {
                    "ts": now_ts,
                    "t": datetime.now(ET).strftime("%H:%M"),
                    "vix": round(vix, 2),
                    "upper": round(upper, 2) if upper else 0.0,
                    "lower": round(lower, 2) if lower else 0.0,
                    "mean": round(mean, 2),
                    "z": round(z, 3),
                    "vx_front": round(self._vx_front(), 2),
                    "contango": round(self._vx_front() - vix, 2),
                    "regime": self._intl_regime_now(),
                    "bb_period": BB_PERIOD,
                    "bb_std_mult": BB_STD_MULT,
                    "in_window": self._in_entry_window(),
                    "has_position": self.position is not None,
                })
                self._last_tape_ts = now_ts
        except Exception:
            pass
        try:
            from pathlib import Path as _P
            root = _P(__file__).resolve().parent.parent  # ../ from brain/
            with open(root / "_vix_overnight_state.json", "w") as f:
                import json as _json
                _json.dump(state, f)
        except Exception as e:
            pass

    def _next_exit_iso(self) -> str:
        """ISO timestamp of the NEXT scheduled gap-exit (RTH open).

        PM-window entries (evening) resolve tomorrow morning; AM-window
        entries (pre-open) resolve this morning. Written to entry records
        as `resolve_by` so the learners treat a still-open trade as
        pending-by-design until this moment has passed.
        """
        from datetime import timedelta as _td
        now = datetime.now(ET)
        exit_t = dtime(EXIT_HH, EXIT_MM)
        d = now.date() if now.time() < exit_t else (now + _td(days=1)).date()
        return f"{d.isoformat()}T{EXIT_HH:02d}:{EXIT_MM:02d}:00"

    def _intl_regime_now(self) -> str:
        """Current intl regime from the tracker's on-disk mirror.

        Best-effort: the overnight brain doesn't hold a UDP subscription to
        the tracker, but the mirror file is always there. Stamped onto tape
        samples and trade records so the learners can key results per regime
        (School/08). Returns 'UNKNOWN' when unreadable/stale.
        """
        try:
            from intl_regime_profile import read_mirror
            d = read_mirror()
            if d and (time.time() - float(d.get("ts", 0))) < 6 * 3600:
                return str(d.get("regime", "UNKNOWN"))
        except Exception:
            pass
        return "UNKNOWN"

    def _v2tx_state_dict(self) -> dict:
        """Serialise V2TX leg state for the dashboard JSON."""
        v2tx_spot            = self._v2tx_spot()
        mean, upper, lower   = self._v2tx_bb()
        z                    = self._v2tx_zscore(v2tx_spot) if mean else 0.0
        pos                  = self._v2tx_position
        return {
            "enabled":      VSTOXX_ENABLED and self._v2tx_tick is not None,
            "spot":         round(v2tx_spot, 2) if v2tx_spot else 0.0,
            "mean":         round(mean, 2)  if mean  else 0.0,
            "bb_upper":     round(upper, 2) if upper else 0.0,
            "bb_lower":     round(lower, 2) if lower else 0.0,
            "zscore":       round(z, 3),
            "buffer_fill":  len(self._v2tx_buffer),
            "in_window":    self._in_v2tx_entry_window(),
            "position":     {
                "side":        pos.side,
                "strike":      pos.strike,
                "expiry":      pos.expiry,
                "entry_v2tx":  round(pos.entry_vix, 2),
                "entry_zscore": round(pos.entry_zscore, 2),
            } if pos else None,
        }

    # ?????? Status display ????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????

    def _print_status(self):
        now  = datetime.now(ET)
        vix  = self._vix_spot()
        vxf  = self._vx_front()
        es   = self._es_chg_pct()
        mean, upper, lower = self._bb()
        z    = self._zscore(vix)

        et_str   = now.strftime("%H:%M:%S ET")
        buf_str  = f"{len(self.vix_buffer)}/{BB_PERIOD}"

        in_win   = self._in_entry_window()
        win_str  = "ENTRY WINDOW OPEN" if in_win else "waiting..."

        pos_str  = "none"
        if self.position:
            held = (now - datetime.fromisoformat(self.position.entry_time)).total_seconds() / 60
            pos_str = (f"{self.position.side} {self.position.expiry} @ {self.position.strike} | "
                      f"VIX entry={self.position.entry_vix:.2f} | held {held:.0f}m")

        # V2TX display
        v2tx       = self._v2tx_spot()
        v2tx_z     = self._v2tx_zscore(v2tx)
        v2tx_mean, v2tx_upper, v2tx_lower = self._v2tx_bb()
        v2tx_win   = " [EUR-WINDOW]" if self._in_v2tx_entry_window() else ""
        v2tx_pos_str = "none"
        if self._v2tx_position:
            held2 = (now - datetime.fromisoformat(self._v2tx_position.entry_time)).total_seconds() / 60
            v2tx_pos_str = (f"{self._v2tx_position.side} @ {self._v2tx_position.strike} | "
                           f"V2TX entry={self._v2tx_position.entry_vix:.2f} | held {held2:.0f}m")

        print(f"\n{'='*68}")
        print(f"  Athena Overnight Gap Brain ??? {et_str}")
        print(f"{'='*68}")
        print(f"  VIX spot:   {vix:.2f}    z={z:+.2f}")
        print(f"  VX front:   {vxf:.2f}    contango={vxf-vix:+.2f}")
        print(f"  /ES chg:    {es:+.2f}%")
        if mean:
            print(f"  BB({BB_PERIOD}):    {lower:.2f} ??? {mean:.2f} ??? {upper:.2f}")
        print(f"  Buffer:     {buf_str}  |  Prior trend: {self._prior_trend()}")
        print(f"  Window:     {win_str}")
        print(f"  Position:   {pos_str}")
        print(f"  ----  VSTOXX/Eurex leg  ----")
        if VSTOXX_ENABLED and self._v2tx_tick is not None:
            v2tx_buf_str = f"{len(self._v2tx_buffer)}/{V2TX_BB_PERIOD}"
            print(f"  V2TX spot:  {v2tx:.2f}    z={v2tx_z:+.2f}{v2tx_win}")
            if v2tx_mean:
                print(f"  V2TX BB:    {v2tx_lower:.2f} ??? {v2tx_mean:.2f} ??? {v2tx_upper:.2f}")
            print(f"  V2TX buf:   {v2tx_buf_str}")
            print(f"  V2TX pos:   {v2tx_pos_str}")
        else:
            print(f"  V2TX:       disabled (VSTOXX_ENABLED=0 or feed unavailable)")
        print(f"  Session:    {len(self.session_trades)} gap trades today")
        print(f"  Exit at:    {EXIT_HH:02d}:{EXIT_MM:02d} ET (RTH open)")
        print(f"{'='*68}")

    # ?????? Main loop ???????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????

    async def run(self):
        print()
        print("=" * 68)
        print("  ATHENA OVERNIGHT GAP BRAIN")
        print("  Strategy: Overnight VIX gap into 9:30 AM RTH open")
        print("  Entry windows: 4:00-5:30 AM ET  |  3:30-4:15 PM ET")
        print("  Exit: Hard exit at 9:30 AM ET (RTH open explosion)")
        print("  International signals: VX futures + /ES direction")
        cid_desc = f"env:{IB_CLIENT_ID}" if IB_CLIENT_ID else "randomized per connect"
        print(f"  ClientID: {cid_desc}  (lib={IB_LIB})")
        print("=" * 68)
        print()

        await self.connect()   # subscribe_market_data now runs via ResilientIB

        tick_count = 0
        while True:
            # 2026-07-02: backstop — if the disconnect event was ever missed,
            # this notices the dead socket and starts the reconnect loop.
            await self.conn.ensure_alive()

            # ── VIX leg ──────────────────────────────────────────────────────
            vix = self._vix_spot()
            self._update_buffer(vix)
            self._check_regime_break()

            # ── V2TX leg ─────────────────────────────────────────────────────
            v2tx = self._v2tx_spot()
            self._update_v2tx_buffer(v2tx)

            # Write a dashboard-visible state file every tick so the TUI/HTML
            # dashboards can see the GTH brain alongside the RTH brain.
            try:
                self._write_state_for_dashboard(vix)
            except Exception:
                pass

            # Hard exit at RTH open (now 9:25 ET, not 9:30 ??? see SELF_SHUTDOWN block).
            if self.position and self._past_exit_time():
                await self.exit_position("GTH close - gap exit at 9:25 AM")
            if self._v2tx_position and self._past_exit_time():
                await self.exit_v2tx_position("GTH close - V2TX exit at 9:25 AM")

            # Backstop exit
            if self.position and self._past_backstop():
                await self.exit_position("backstop exit - 9:28 AM safety net")
            if self._v2tx_position and self._past_backstop():
                await self.exit_v2tx_position("backstop exit - V2TX 9:28 AM safety net")

            # Self-shutdown: BOTH legs flat AND past 09:35 AM ET => run in-process
            # learn, then exit so the day brain owns the rest of the day cleanly.
            #
            # 2026-06-11 bug fix: original check was `now >= 09:35 AND now < 20:15`
            # which is TRUE at any evening time too. This caused the brain to
            # exit 8 seconds after a 20:00 ET launch. Add an upper bound to
            # restrict the shutdown zone to morning-only: 09:35 - 12:00 ET.
            # Afternoon (12:00-20:15) brain just idles waiting for evening entry.
            now_et = datetime.now(ET).time()
            past_shutdown  = now_et >= dtime(SELF_SHUTDOWN_HH, SELF_SHUTDOWN_MM)
            before_noon    = now_et < dtime(12, 0)
            before_evening = now_et < dtime(PM_ENTRY_START_HH, PM_ENTRY_START_MM)
            both_legs_flat = not self.position and not self._v2tx_position
            if past_shutdown and before_noon and before_evening and both_legs_flat:
                log.info("[GAP] Past 09:35 ET and all legs flat - running EOD learn then exiting.")
                try:
                    # In-process learn cycle. Import locally so a missing
                    # learner never blocks the trading loop from booting.
                    import sys as _sys
                    from pathlib import Path as _Path
                    _sys.path.insert(0, str(_Path(__file__).resolve().parent))
                    from athena_learn import LearningEngine
                    LearningEngine().learn_now()
                    log.info("[GAP] Learn cycle complete.")
                except Exception as e:
                    log.warning(f"[GAP] Learn cycle failed (non-fatal): {e}")
                log.info("[GAP] Self-shutdown. See you at 20:00 ET.")
                # 2026-07-02: deliberate shutdown MUST go through the manager,
                # otherwise the disconnect event would trigger auto-reconnect.
                self.conn.shutdown()
                return

            # ── VIX entry attempt in window ───────────────────────────────────
            if self._in_entry_window() and not self.position:
                await self.try_enter()

            # ── V2TX entry attempt in European morning window ─────────────────
            if self._in_v2tx_entry_window() and not self._v2tx_position and VSTOXX_ENABLED:
                await self.try_enter_v2tx()

            # Print status every 60 seconds
            tick_count += 1
            if tick_count % 12 == 0:
                self._print_status()

            await asyncio.sleep(5)


# ?????? Entry point ????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
async def main():
    parser = argparse.ArgumentParser(description="Athena Overnight Gap Brain")
    parser.add_argument("--enter-now", action="store_true",
                        help="Force entry immediately (bypass time window check)")
    parser.add_argument("--side", choices=["PUT", "CALL"],
                        help="Force entry side (use with --enter-now)")
    args = parser.parse_args()

    force_side = args.side if args.enter_now else None
    brain = OvernightGapBrain(force_entry_side=force_side)

    if args.enter_now:
        # Patch entry window to allow immediate entry
        brain._in_entry_window = lambda: True  # type: ignore

    try:
        await brain.run()
    except KeyboardInterrupt:
        log.info("[GAP] Shutting down...")
        if brain.position:
            await brain.exit_position("manual shutdown")
    finally:
        # 2026-07-02: manager-aware shutdown (suppresses auto-reconnect).
        brain.conn.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
