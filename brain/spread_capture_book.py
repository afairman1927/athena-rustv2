"""
Spread-Capture Book -- leveraged-ETF options, Public.com account, JOURNAL-ONLY.
===============================================================================
A DIFFERENT edge from the MR screener, so it gets its own module + journal:

    Edge = (ask - bid) realized on entry+exit, captured because IV/spread
    widens exactly when everyone else is chasing a directional move -- NOT
    "did the price mean-revert". The underlying's long-term drift (TQQQ/QLD
    trend up) is a tailwind on the decay profile, not the thesis.

Design doc: RUSTv2/SPREAD_CAPTURE_DESIGN_2026-07-15.md

STRICTLY read/journal-only:
  - NO order placement, NO preflight_*/place_* calls, NO UDP to the sniper.
  - only writes its own files (journal, baseline, _state mirror); everything
    else in the repo is untouched (additive, same as the MR screener).

Account permissions (single source of truth: RUSTv2/account_permissions.json):
  - Public-only book. REFUSES to run unless ATHENA_ACCOUNT resolves to
    "public" AND account_permissions.json grants leveraged_inverse_etfs.
  - symbols outside public.leveraged_universe are skipped, loudly.
  - a missing/unreadable permissions file is a refusal (fail closed).

Enable switch (matches ATHENA_ENABLE_EQUITY convention -- off by default):
  - ATHENA_SPREAD_CAPTURE_ENABLED=0 (default): full analysis + console
    output, but NOTHING is journaled (dry run). Baselines still accumulate
    (they are market stats, not trade records -- the spread gate needs them).
  - ATHENA_SPREAD_CAPTURE_ENABLED=1 or --journal: journal lines are written.

Data flow -- this module does NOT talk to any broker API itself:
  a Claude session / scheduled task pulls TQQQ/QLD... option chains + quotes
  via the Public.com MCP tools and feeds them here as a snapshot JSON
  (--snapshot file, or "-" for stdin). Snapshot shape (tolerant parse):

    {
      "ts": "2026-07-16T14:30:00Z",            // optional, default now
      "vix": 17.2,                              // optional (else brain peek)
      "underlyings": [
        { "symbol": "TQQQ", "spot": 84.31,
          "contracts": [
            { "osi": "TQQQ  260821C00085000",   // optional
              "right": "C", "strike": 85.0, "expiry": "2026-08-21",
              "bid": 3.10, "ask": 3.45, "iv": 0.61,
              "volume": 1234, "open_interest": 5678 } ] } ]
    }

Entry gates -- ORDER MATTERS (the layer cake, bottom-up). ALL must pass:

  1. MEAN-REVERSION BASE SIGNAL (the edge). The underlying must be
     STRETCHED: |z-score| of spot vs its own trailing mean >= MR_Z_ENTRY.
     Spread capture is an EXECUTION edge, not a directional one -- filling
     at the bid is worth ~a few % of premium, while an underlying that
     keeps running against the position costs multiples of that. Capture
     only rides on top of a directional edge that already survived
     validation; mean reversion is the family that does (see
     VALIDATION_REORDER_2026-08-03.md). No stretch -> no candidates, no
     matter how wide the book is.
     Side follows the reversion, not the trend: spot stretched HIGH means
     the expected move is DOWN, so PUT-side capture; stretched LOW -> CALL.
     Contracts on the wrong side of the expected reversion are rejected
     even when their spread is gorgeous (MR_SIDE_MISMATCH).
  2. IV-regime: IV-rank of the underlying's ATM IV over its trailing 60d
     observation history >= IV_RANK_FLOOR, OR VIX percentile over trailing
     60d of stored VIX observations >= VIX_PCTL_FLOOR. (Liquidity provision
     only makes sense inside a vol regime, not all the time.)
  3. Spread-width: quoted (ask-bid)/mid wider than SPREAD_MULT_GATE x the
     rolling baseline for that (symbol, DTE-bucket, moneyness-bucket).
     Baseline = median of prior per-scan medians; needs BASELINE_MIN_OBS
     scans before the gate can arm (INSUFFICIENT_BASELINE until then).

Z-source for gate 1, in priority order:
  a. snapshot underlying's "price_history": list of DAILY closes (oldest
     first) -- what the fetch session should supply (get_price_history).
     A daily-bar z-score is the same statistic the MR screener uses.
  b. fallback: the book's own accumulated per-scan spot series. Needs
     MR_MIN_OBS observations and is coarser (3 scans/day), so it is
     tagged z_source="scan_history" in the journal -- treat those
     candidates as weaker evidence.

Fill-quality metric (the thing actually being tested, NOT directional P&L):
  - fill_vs_spread = (fill - mid) / (ask - bid): -0.5 = at bid, +0.5 = at ask
  - a capture "counts" when the fill lands within FILL_TOL_SPREAD_FRAC of
    the intended side (bid for buys, ask for sells).
  - round-trip capture = exit fill_vs_spread - entry fill_vs_spread
    (1.0 = full quoted spread realized).

Outputs (all additive):
  - RUSTv2/spread_capture_journal.jsonl     "scan" / "candidate" / "fill" lines
  - RUSTv2/spread_capture_baseline.json     rolling spread/IV/VIX baselines
                                            (durable -- weeks of history)
  - RUSTv2/_spread_capture_state.json       latest-scan mirror (_* ephemeral)

Usage:
    python spread_capture_book.py --snapshot chain_snapshot.json
    python spread_capture_book.py --snapshot -            # stdin
    python spread_capture_book.py --log-fill fill.json    # record a paper/shadow fill
    python spread_capture_book.py --status
    python spread_capture_book.py --self-test             # offline validation
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from typing import Dict, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# Paths (same conventions as mean_reversion_screener.py)
# ---------------------------------------------------------------------------
_HERE            = Path(__file__).resolve().parent
RUST_ROOT        = _HERE.parent                              # .../RUSTv2/
PERMISSIONS_FILE = RUST_ROOT / "account_permissions.json"
JOURNAL_FILE     = RUST_ROOT / "spread_capture_journal.jsonl"
BASELINE_FILE    = RUST_ROOT / "spread_capture_baseline.json"   # durable, NOT _*
STATE_FILE       = RUST_ROOT / "_spread_capture_state.json"     # ephemeral mirror
BRAIN_STATE      = RUST_ROOT / "_vix_brain_state.json"          # read-only VIX peek

SCHEMA = "athena_spread_capture_v1"

# ---------------------------------------------------------------------------
# Account + enable switches (env conventions from the design doc)
# ---------------------------------------------------------------------------
ATHENA_ACCOUNT = os.getenv("ATHENA_ACCOUNT", "public").strip().lower()
ENABLED        = os.getenv("ATHENA_SPREAD_CAPTURE_ENABLED", "0") == "1"

# ---------------------------------------------------------------------------
# Gate parameters (defaults; env/CLI overridable)
# ---------------------------------------------------------------------------
MR_Z_ENTRY           = float(os.getenv("ATHENA_SC_MR_Z_ENTRY", "1.5"))
MR_Z_WINDOW          = int(os.getenv("ATHENA_SC_MR_Z_WINDOW", "20"))
MR_MIN_OBS           = int(os.getenv("ATHENA_SC_MR_MIN_OBS", "20"))
IV_RANK_FLOOR        = float(os.getenv("ATHENA_SC_IV_RANK_FLOOR", "0.20"))
VIX_PCTL_FLOOR       = float(os.getenv("ATHENA_SC_VIX_PCTL_FLOOR", "0.20"))
SPREAD_MULT_GATE     = float(os.getenv("ATHENA_SC_SPREAD_MULT", "1.5"))
BASELINE_MIN_OBS     = int(os.getenv("ATHENA_SC_BASELINE_MIN_OBS", "5"))
IV_RANK_MIN_OBS      = int(os.getenv("ATHENA_SC_IV_RANK_MIN_OBS", "10"))
FILL_TOL_SPREAD_FRAC = float(os.getenv("ATHENA_SC_FILL_TOL", "0.15"))

HISTORY_WINDOW_DAYS  = 60     # trailing window for IV-rank / VIX percentile
HISTORY_CAP          = 400    # stored observations per series (> window)
MIN_BID              = 0.01   # dead-book floor
MAX_SPREAD_PCT       = 200.0  # absurd-book ceiling (busted quote)


class Refusal(RuntimeError):
    """Raised when account permissions forbid running at all."""


# ---------------------------------------------------------------------------
# Small IO helpers (journal style identical to the MR screener)
# ---------------------------------------------------------------------------
def _load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _save_json(path: Path, obj) -> None:
    try:
        path.write_text(json.dumps(obj, indent=2, default=str), encoding="utf-8")
    except Exception as e:
        print(f"[SPREAD-CAPTURE] write failed ({path.name}): {e}", file=sys.stderr)


def _append_jsonl(path: Path, obj: dict) -> None:
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, default=str) + "\n")
    except Exception as e:
        print(f"[SPREAD-CAPTURE] journal write failed ({path.name}): {e}",
              file=sys.stderr)


def read_regime() -> dict:
    """Read-only peek at the live brain's state mirror (VIX fallback)."""
    try:
        st = json.loads(BRAIN_STATE.read_text(encoding="utf-8"))
        return {"regime": st.get("regime"), "vix": st.get("vix")}
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# Permissions (fail closed -- no file, no run)
# ---------------------------------------------------------------------------
def require_public_perms(perms_path: Path = PERMISSIONS_FILE,
                         account: str = ATHENA_ACCOUNT) -> dict:
    """Return the public-account permission block or raise Refusal."""
    if account != "public":
        raise Refusal(f"spread_capture_book is Public-only; "
                      f"ATHENA_ACCOUNT={account!r} -- refusing to run.")
    cfg = _load_json(perms_path, None)
    if not isinstance(cfg, dict):
        raise Refusal(f"{perms_path.name} missing/unreadable -- failing closed.")
    block = cfg.get("public")
    if not isinstance(block, dict) or block.get("leveraged_inverse_etfs") is not True:
        raise Refusal("public account block does not grant leveraged_inverse_etfs "
                      "-- refusing to run.")
    universe = [str(s).upper().strip()
                for s in block.get("leveraged_universe", []) if s]
    if not universe:
        raise Refusal("public.leveraged_universe is empty -- nothing is permitted.")
    block = dict(block)
    block["leveraged_universe"] = universe
    return block


# ---------------------------------------------------------------------------
# Buckets + series math (pure; unit-tested in --self-test)
# ---------------------------------------------------------------------------
def dte_bucket(dte: Optional[int]) -> str:
    if dte is None:
        return "unknown"
    if dte <= 7:
        return "0-7d"
    if dte <= 21:
        return "8-21d"
    if dte <= 45:
        return "22-45d"
    return "46d+"


def money_bucket(strike: float, spot: float) -> str:
    """Moneyness bucket by strike/spot: low (<0.95), atm (0.95-1.05), high."""
    if spot <= 0:
        return "unknown"
    m = strike / spot
    if m < 0.95:
        return "low"
    if m <= 1.05:
        return "atm"
    return "high"


def quoted_spread_pct(bid: float, ask: float) -> Optional[float]:
    """(ask - bid) / mid, in % of mid. None when the book is unusable."""
    if bid is None or ask is None or bid < MIN_BID or ask <= bid:
        return None
    mid = (bid + ask) / 2.0
    pct = (ask - bid) / mid * 100.0
    return pct if 0.0 < pct <= MAX_SPREAD_PCT else None


def percentile_of(history: List[float], value: float) -> Optional[float]:
    """Fraction of history observations <= value (inclusive rank)."""
    if not history:
        return None
    return sum(1 for h in history if h <= value) / len(history)


def rank_of(history: List[float], value: float) -> Optional[float]:
    """Classic min/max rank: 0 at the window low, 1 at the window high."""
    if not history:
        return None
    lo, hi = min(history), max(history)
    if hi <= lo:
        return 0.5
    return max(0.0, min(1.0, (value - lo) / (hi - lo)))


def _parse_ts(s: Optional[str]) -> datetime:
    if s:
        try:
            return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        except ValueError:
            pass
    return datetime.now(timezone.utc)


def _parse_expiry(s) -> Optional[datetime]:
    txt = str(s or "").strip()
    for fmt in ("%Y-%m-%d", "%y%m%d", "%Y%m%d"):
        try:
            return datetime.strptime(txt, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _window_values(series: List[list], now: datetime,
                   days: int = HISTORY_WINDOW_DAYS) -> List[float]:
    """series is [[iso_ts, value], ...] -- return values inside the window."""
    out = []
    for item in series:
        try:
            ts, val = _parse_ts(item[0]), float(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if (now - ts).days <= days:
            out.append(val)
    return out


def _push(series: List[list], now: datetime, value: float,
          cap: int = HISTORY_CAP) -> None:
    series.append([now.isoformat(), float(value)])
    del series[:-cap]


# ---------------------------------------------------------------------------
# Gate 1: mean-reversion base signal on the underlying
# ---------------------------------------------------------------------------
def zscore(values: Sequence[float], window: int = MR_Z_WINDOW) -> Optional[float]:
    """z of the LAST value vs the mean/stdev of the trailing `window` values
    (the same statistic mean_reversion_screener.py gates on). None when the
    sample is too small or degenerate (flat series -> no meaningful stretch)."""
    if len(values) < 2:
        return None
    tail = list(values[-window:])
    n = len(tail)
    mean = sum(tail) / n
    var = sum((v - mean) ** 2 for v in tail) / (n - 1)
    if var <= 0:
        return None
    return (tail[-1] - mean) / math.sqrt(var)


def mr_signal(spot: float, price_history: Optional[Sequence[float]],
              scan_series: List[list], now: datetime) -> dict:
    """The base-signal gate. Returns the stretch verdict for one underlying.

    favored_side: the side that PROFITS FROM THE REVERSION --
      spot stretched HIGH (z >= +entry) -> expected move DOWN -> "P"
      spot stretched LOW  (z <= -entry) -> expected move UP   -> "C"
    """
    if price_history and len(price_history) >= 2:
        series = [float(p) for p in price_history]
        # the live spot is the most recent observation for z purposes
        if spot > 0 and not math.isclose(series[-1], spot, rel_tol=1e-9):
            series.append(float(spot))
        source, obs = "daily_history", len(series)
    else:
        series = _window_values(scan_series, now, days=HISTORY_WINDOW_DAYS)
        if spot > 0:
            series = series + [float(spot)]
        source, obs = "scan_history", len(series)

    min_obs = 2 if source == "daily_history" else MR_MIN_OBS
    if obs < min_obs:
        return {"z": None, "z_source": source, "z_obs": obs,
                "stretched": None, "favored_side": None,
                "reason": f"INSUFFICIENT_HISTORY ({obs}/{min_obs} obs)"}

    z = zscore(series)
    if z is None:
        return {"z": None, "z_source": source, "z_obs": obs,
                "stretched": None, "favored_side": None,
                "reason": "DEGENERATE_SERIES (zero variance)"}

    stretched = abs(z) >= MR_Z_ENTRY
    favored = None
    if stretched:
        favored = "P" if z > 0 else "C"
    return {"z": round(z, 3), "z_source": source, "z_obs": obs,
            "stretched": stretched, "favored_side": favored,
            "reason": ("STRETCHED" if stretched
                       else f"NOT_STRETCHED (|z|={abs(z):.2f} < {MR_Z_ENTRY})")}


# ---------------------------------------------------------------------------
# Fill-quality math (the actual performance metric of this book)
# ---------------------------------------------------------------------------
def fill_metrics(fill: float, bid: float, ask: float,
                 fill_side: str) -> Optional[dict]:
    """fill_vs_spread: -0.5 = at bid, +0.5 = at ask. at_edge_within_tol is
    True when the fill landed within FILL_TOL_SPREAD_FRAC of the intended
    side -- 'filled near bid, sold near ask' made quantitative."""
    if bid is None or ask is None or ask <= bid or bid <= 0:
        return None
    mid = (bid + ask) / 2.0
    spread = ask - bid
    vs_spread = (fill - mid) / spread
    edge = -0.5 if fill_side == "bid" else 0.5
    return {
        "mid": round(mid, 6),
        "quoted_spread_pct": round(spread / mid * 100.0, 4),
        "fill_vs_mid_pct": round((fill - mid) / mid * 100.0, 4),
        "fill_vs_spread": round(vs_spread, 4),
        "at_edge_within_tol": abs(vs_spread - edge) <= FILL_TOL_SPREAD_FRAC,
    }


# ---------------------------------------------------------------------------
# Snapshot normalization (tolerant of MCP tool output variations)
# ---------------------------------------------------------------------------
_RIGHT_MAP = {"c": "C", "call": "C", "p": "P", "put": "P"}


def _norm_contract(c: dict) -> Optional[dict]:
    try:
        bid = float(c.get("bid")) if c.get("bid") is not None else None
        ask = float(c.get("ask")) if c.get("ask") is not None else None
    except (TypeError, ValueError):
        return None
    right = _RIGHT_MAP.get(str(c.get("right") or c.get("type") or "").lower())
    strike = c.get("strike")
    iv = None
    for k in ("iv", "implied_volatility", "impliedVolatility"):
        if c.get(k) is not None:
            try:
                iv = float(c[k])
            except (TypeError, ValueError):
                iv = None
            break
    try:
        strike = float(strike) if strike is not None else None
    except (TypeError, ValueError):
        strike = None
    return {"osi": c.get("osi") or c.get("symbol"), "right": right,
            "strike": strike, "expiry": c.get("expiry") or c.get("expiration"),
            "bid": bid, "ask": ask, "iv": iv,
            "volume": c.get("volume"), "open_interest": c.get("open_interest")}


def normalize_snapshot(raw: dict) -> dict:
    """Accepts {'underlyings': [...]} or a single {'symbol','spot','contracts'}."""
    if "underlyings" in raw:
        unders = raw["underlyings"]
    else:
        unders = [raw]
    out = []
    for u in unders:
        contracts = [n for n in (_norm_contract(c)
                     for c in (u.get("contracts") or u.get("chain") or []))
                     if n is not None]
        sym = str(u.get("symbol", "")).upper().strip()
        try:
            spot = float(u.get("spot") or u.get("last") or 0.0)
        except (TypeError, ValueError):
            spot = 0.0
        # daily closes for the mean-reversion gate (oldest first). Accepts a
        # bare list of numbers or a list of {"close": x} / {"c": x} bars.
        hist: List[float] = []
        for row in (u.get("price_history") or u.get("closes") or []):
            try:
                hist.append(float(row if isinstance(row, (int, float))
                                  else (row.get("close", row.get("c")))))
            except (TypeError, ValueError, AttributeError):
                continue
        if sym:
            out.append({"symbol": sym, "spot": spot, "contracts": contracts,
                        "price_history": hist})
    vix = raw.get("vix")
    try:
        vix = float(vix) if vix is not None else None
    except (TypeError, ValueError):
        vix = None
    return {"ts": _parse_ts(raw.get("ts")), "vix": vix, "underlyings": out}


# ---------------------------------------------------------------------------
# Core evaluation (pure w.r.t. filesystem: mutates the passed baselines dict)
# ---------------------------------------------------------------------------
def evaluate_snapshot(snap: dict, baselines: dict, perms: dict) -> dict:
    """Apply IV-regime + spread-width gates to every usable contract.
    Returns {'scan': summary, 'candidates': [...]}. Baselines are updated
    in place AFTER gating (current scan never gates against itself)."""
    now: datetime = snap["ts"]
    universe = set(perms["leveraged_universe"])
    spreads_hist: dict = baselines.setdefault("spreads", {})
    iv_hist: dict = baselines.setdefault("iv", {})
    vix_hist: List[list] = baselines.setdefault("vix", [])

    vix = snap.get("vix")
    if vix is None:
        try:
            vix = float(read_regime().get("vix"))
        except (TypeError, ValueError):
            vix = None
    vix_pctl = (percentile_of(_window_values(vix_hist, now), float(vix))
                if vix is not None else None)

    candidates: List[dict] = []
    summaries: List[dict] = []
    skipped_out_of_universe: List[str] = []

    spot_hist: dict = baselines.setdefault("spot", {})

    for under in snap["underlyings"]:
        sym, spot = under["symbol"], under["spot"]
        if sym not in universe:
            skipped_out_of_universe.append(sym)
            continue

        # ---- GATE 1: mean-reversion base signal (before anything else) ----
        sym_spot_hist = spot_hist.setdefault(sym, [])
        mr = mr_signal(spot, under.get("price_history"), sym_spot_hist, now)

        usable, bucket_scan = [], {}
        for c in under["contracts"]:
            pct = quoted_spread_pct(c["bid"], c["ask"])
            if pct is None:
                continue
            exp = _parse_expiry(c["expiry"])
            dte = (exp - now).days if exp else None
            bucket = f"{dte_bucket(dte)}|{money_bucket(c['strike'] or 0.0, spot)}"
            usable.append((c, pct, dte, bucket))
            bucket_scan.setdefault(bucket, []).append(pct)

        # ATM IV for the underlying (median of usable ATM-bucket contracts)
        atm_ivs = [c["iv"] for c, _, _, b in usable
                   if c["iv"] and b.endswith("|atm")]
        atm_iv = median(atm_ivs) if atm_ivs else None
        sym_iv_hist = iv_hist.setdefault(sym, [])
        iv_window = _window_values(sym_iv_hist, now)
        iv_rank = (rank_of(iv_window, float(atm_iv))
                   if atm_iv is not None and len(iv_window) >= IV_RANK_MIN_OBS
                   else None)

        # IV-regime gate: either signal clears its floor; both-missing = None
        iv_gate: Optional[bool] = None
        checks = [g for g in ((iv_rank >= IV_RANK_FLOOR if iv_rank is not None else None),
                              (vix_pctl >= VIX_PCTL_FLOOR if vix_pctl is not None else None))
                  if g is not None]
        if checks:
            iv_gate = any(checks)

        n_cand = 0
        n_side_rejected = 0
        for c, pct, dte, bucket in usable:
            key = f"{sym}|{bucket}"
            base_series = spreads_hist.get(key, [])
            base_window = _window_values(base_series, now)
            if len(base_window) >= BASELINE_MIN_OBS:
                baseline = median(base_window)
                mult = (pct / baseline) if baseline > 0 else None
                spread_gate = (mult is not None and mult >= SPREAD_MULT_GATE)
            else:
                baseline, mult, spread_gate = None, None, None  # not armed yet

            # gate 1 applies per-contract too: only the side that profits
            # from the expected reversion is eligible. A wide book on the
            # wrong side is a trap, not an opportunity.
            side_ok = (mr["stretched"] is True
                       and c["right"] == mr["favored_side"])
            if (mr["stretched"] is True and not side_ok
                    and spread_gate is True and iv_gate is True):
                n_side_rejected += 1

            if side_ok and spread_gate is True and iv_gate is True:
                n_cand += 1
                mid = (c["bid"] + c["ask"]) / 2.0
                candidates.append({
                    "ts": now.isoformat(), "schema": SCHEMA, "kind": "candidate",
                    "account": "public", "symbol": sym,
                    "osi": c["osi"], "structure": "single",
                    "right": c["right"], "strike": c["strike"],
                    "expiry": str(c["expiry"]), "dte": dte, "bucket": bucket,
                    "spot": spot, "bid": c["bid"], "ask": c["ask"],
                    "mid": round(mid, 6),
                    "quoted_spread_pct": round(pct, 4),
                    "baseline_spread_pct": round(baseline, 4),
                    "spread_mult": round(mult, 3),
                    "iv": c["iv"], "atm_iv": atm_iv, "iv_rank": iv_rank,
                    "vix": vix, "vix_pctl_60d": vix_pctl,
                    # gate 1 provenance -- the directional edge under the capture
                    "mr_z": mr["z"], "mr_z_source": mr["z_source"],
                    "mr_z_obs": mr["z_obs"], "mr_favored_side": mr["favored_side"],
                })

        summaries.append({
            "symbol": sym, "spot": spot,
            "contracts": len(under["contracts"]), "usable": len(usable),
            "mr_z": mr["z"], "mr_z_source": mr["z_source"],
            "mr_stretched": mr["stretched"], "mr_favored_side": mr["favored_side"],
            "mr_reason": mr["reason"],
            "atm_iv": atm_iv, "iv_rank": iv_rank, "iv_gate": iv_gate,
            "side_rejected": n_side_rejected,
            "candidates": n_cand,
        })

        # ---- update baselines AFTER gating ----
        for bucket, pcts in bucket_scan.items():
            _push(spreads_hist.setdefault(f"{sym}|{bucket}", []), now, median(pcts))
        if atm_iv is not None:
            _push(sym_iv_hist, now, atm_iv)
        if spot > 0:
            _push(sym_spot_hist, now, spot)

    if vix is not None:
        _push(vix_hist, now, float(vix))

    return {
        "scan": {
            "ts": now.isoformat(), "schema": SCHEMA, "kind": "scan",
            "account": "public", "vix": vix, "vix_pctl_60d": vix_pctl,
            "underlyings": summaries,
            "skipped_out_of_universe": sorted(set(skipped_out_of_universe)),
            "candidates": len(candidates),
            "gate_order": ["mean_reversion", "iv_regime", "spread_width"],
            "gates": {"mr_z_entry": MR_Z_ENTRY,
                      "mr_z_window": MR_Z_WINDOW,
                      "iv_rank_floor": IV_RANK_FLOOR,
                      "vix_pctl_floor": VIX_PCTL_FLOOR,
                      "spread_mult": SPREAD_MULT_GATE,
                      "baseline_min_obs": BASELINE_MIN_OBS},
        },
        "candidates": candidates,
    }


# ---------------------------------------------------------------------------
# Fill logging (paper/shadow fills recorded by hand or by the fetch session)
# ---------------------------------------------------------------------------
def build_fill_line(fill: dict) -> dict:
    """Journal line for one realized (paper/shadow) fill. Required fields:
    symbol, fill_side ('bid'|'ask'), fill, bid, ask. Journal schema follows
    the design doc; PnL fields stay 0 until an analysis pass pairs legs."""
    for k in ("symbol", "fill_side", "fill", "bid", "ask"):
        if fill.get(k) is None:
            raise ValueError(f"--log-fill JSON missing required field {k!r}")
    side = str(fill["fill_side"]).lower()
    if side not in ("bid", "ask"):
        raise ValueError("fill_side must be 'bid' or 'ask'")
    m = fill_metrics(float(fill["fill"]), float(fill["bid"]),
                     float(fill["ask"]), side)
    if m is None:
        raise ValueError("unusable quote on fill (need ask > bid > 0)")
    return {
        "ts": _parse_ts(fill.get("ts")).isoformat(), "schema": SCHEMA,
        "kind": "fill", "account": "public",
        "symbol": str(fill["symbol"]).upper().strip(),
        "osi": fill.get("osi"),
        "structure": fill.get("structure", "single"),
        "leg": fill.get("leg", "entry"),          # entry | exit
        "pair_id": fill.get("pair_id"),
        "iv_rank_at_entry": fill.get("iv_rank_at_entry"),
        "quoted_spread_pct": m["quoted_spread_pct"],
        "fill_side": side, "fill": float(fill["fill"]),
        "bid": float(fill["bid"]), "ask": float(fill["ask"]),
        "fill_vs_mid_pct": m["fill_vs_mid_pct"],
        "fill_vs_spread": m["fill_vs_spread"],
        "at_edge_within_tol": m["at_edge_within_tol"],
        "gross_pnl": fill.get("gross_pnl", 0),
        "cost_pnl": fill.get("cost_pnl", 0),
        "net_pnl": fill.get("net_pnl", 0),
    }


# ---------------------------------------------------------------------------
# Console report
# ---------------------------------------------------------------------------
def print_scan(result: dict, journaling: bool) -> None:
    scan = result["scan"]
    mode = "ON" if journaling else "OFF (dry run -- set ATHENA_SPREAD_CAPTURE_ENABLED=1)"
    print(f"[SPREAD-CAPTURE] account=public  journaling={mode}")
    vp = scan["vix_pctl_60d"]
    print(f"[SPREAD-CAPTURE] VIX={scan['vix']}  "
          f"pctl60d={vp if vp is None else round(vp, 2)}")
    for s in scan["underlyings"]:
        ir = s["iv_rank"] if s["iv_rank"] is None else round(s["iv_rank"], 2)
        gate = {True: "PASS", False: "fail", None: "n/a (insufficient history)"}[s["iv_gate"]]
        mr_gate = {True: "PASS", False: "fail", None: "n/a"}[s["mr_stretched"]]
        print(f"  {s['symbol']:<5} spot={s['spot']:<8} usable={s['usable']}/{s['contracts']}")
        print(f"        (1) mean-reversion: z={s['mr_z']} [{s['mr_z_source']}]"
              f"  {mr_gate} -- {s['mr_reason']}"
              + (f"  favors {s['mr_favored_side']}-side" if s['mr_favored_side'] else ""))
        print(f"        (2) IV regime: ATM-IV={s['atm_iv']} rank={ir}  {gate}")
        print(f"        (3) spread width -> candidates={s['candidates']}"
              + (f"  ({s['side_rejected']} rejected: wrong side of the reversion)"
                 if s['side_rejected'] else ""))
    if scan["skipped_out_of_universe"]:
        print(f"  skipped (outside public.leveraged_universe): "
              f"{', '.join(scan['skipped_out_of_universe'])}")
    for c in result["candidates"]:
        print(f"    CANDIDATE {c['symbol']} {c['expiry']} {c['right']}{c['strike']}"
              f"  bid={c['bid']} ask={c['ask']}"
              f"  spread={c['quoted_spread_pct']}%"
              f"  baseline={c['baseline_spread_pct']}%  x{c['spread_mult']}")


# ---------------------------------------------------------------------------
# Self-test (offline, no permissions file, no writes)
# ---------------------------------------------------------------------------
def self_test() -> int:
    failures: List[str] = []
    now = datetime(2026, 7, 16, 14, 30, tzinfo=timezone.utc)

    # spread math
    pct = quoted_spread_pct(1.00, 1.10)
    if pct is None or not math.isclose(pct, 100.0 * 0.10 / 1.05, rel_tol=1e-6):
        failures.append(f"quoted_spread_pct wrong: {pct}")
    if quoted_spread_pct(0.0, 0.05) is not None:
        failures.append("dead book (bid<MIN_BID) not rejected")
    if quoted_spread_pct(1.10, 1.00) is not None:
        failures.append("crossed book not rejected")

    # buckets
    if (dte_bucket(5), dte_bucket(30), dte_bucket(90)) != ("0-7d", "22-45d", "46d+"):
        failures.append("dte buckets wrong")
    if (money_bucket(90, 100), money_bucket(100, 100), money_bucket(111, 100)) \
            != ("low", "atm", "high"):
        failures.append("moneyness buckets wrong")

    # percentile / rank
    hist = [float(x) for x in range(10, 20)]
    if percentile_of(hist, 19.0) != 1.0 or percentile_of(hist, 10.0) != 0.1:
        failures.append("percentile_of wrong")
    if rank_of(hist, 10.0) != 0.0 or rank_of(hist, 19.0) != 1.0:
        failures.append("rank_of wrong")

    # fill metrics: at bid / at mid
    m = fill_metrics(1.00, 1.00, 1.10, "bid")
    if m is None or not math.isclose(m["fill_vs_spread"], -0.5, abs_tol=1e-9) \
            or not m["at_edge_within_tol"]:
        failures.append(f"fill at bid mis-scored: {m}")
    m = fill_metrics(1.05, 1.00, 1.10, "bid")
    if m is None or m["at_edge_within_tol"]:
        failures.append("fill at mid wrongly counted as at-bid")
    m = fill_metrics(1.10, 1.00, 1.10, "ask")
    if m is None or not m["at_edge_within_tol"]:
        failures.append("fill at ask mis-scored")

    # permissions guard: ibkr refused, missing file refused
    try:
        require_public_perms(account="ibkr")
        failures.append("ATHENA_ACCOUNT=ibkr was NOT refused")
    except Refusal:
        pass
    try:
        require_public_perms(perms_path=Path("__no_such_file__.json"),
                             account="public")
        failures.append("missing permissions file was NOT refused (fail open!)")
    except Refusal:
        pass

    # end-to-end gate check on a synthetic chain with seeded baselines
    perms = {"leveraged_universe": ["TQQQ", "QLD"]}
    baselines: dict = {"spreads": {}, "iv": {}, "vix": []}
    for d in range(12):                      # seed 12 days of history
        ts = datetime(2026, 7, 1 + d, 14, 30, tzinfo=timezone.utc)
        _push(baselines["spreads"].setdefault("TQQQ|22-45d|atm", []), ts, 2.0)
        _push(baselines["iv"].setdefault("TQQQ", []), ts, 0.40 + 0.01 * d)
        _push(baselines["vix"], ts, 14.0 + 0.2 * d)
    snap = normalize_snapshot({
        "ts": now.isoformat(), "vix": 22.0,
        "underlyings": [
            {"symbol": "TQQQ", "spot": 100.0, "contracts": [
                # ATM call, spread 4.9% vs 2.0% baseline -> x2.45, should pass
                {"right": "C", "strike": 100, "expiry": "2026-08-21",
                 "bid": 4.00, "ask": 4.20, "iv": 0.65},
                # ATM put, spread ~1.2% -> below gate, should NOT pass
                {"right": "P", "strike": 100, "expiry": "2026-08-21",
                 "bid": 4.10, "ask": 4.15, "iv": 0.60},
                # no baseline bucket yet (0-7d) -> INSUFFICIENT, not candidate
                {"right": "C", "strike": 100, "expiry": "2026-07-18",
                 "bid": 1.00, "ask": 1.30, "iv": 0.70},
            ]},
            {"symbol": "SOXL", "spot": 30.0, "contracts": [
                {"right": "C", "strike": 30, "expiry": "2026-08-21",
                 "bid": 2.00, "ask": 2.50, "iv": 0.9}]},   # outside universe
        ]})
    res = evaluate_snapshot(snap, baselines, perms)
    cands = res["candidates"]
    if len(cands) != 1 or cands[0]["strike"] != 100 or cands[0]["right"] != "C" \
            or cands[0]["dte"] != 35:
        failures.append(f"expected exactly the wide ATM call as candidate, got "
                        f"{[(c['right'], c['strike'], c['dte']) for c in cands]}")
    else:
        c = cands[0]
        if not (c["spread_mult"] and 2.3 < c["spread_mult"] < 2.6):
            failures.append(f"spread_mult off: {c['spread_mult']}")
        if c["iv_rank"] is None or c["iv_rank"] != 1.0:
            failures.append(f"iv_rank should be 1.0 at window max, got {c['iv_rank']}")
        if c["vix_pctl_60d"] != 1.0:
            failures.append(f"vix pctl should be 1.0 at window max, got {c['vix_pctl_60d']}")
    if res["scan"]["skipped_out_of_universe"] != ["SOXL"]:
        failures.append("out-of-universe symbol was not skipped")
    # baseline must have accumulated AFTER gating (3 buckets * 1 obs + seeds)
    if len(baselines["spreads"]["TQQQ|22-45d|atm"]) != 13:
        failures.append("baseline not updated post-gating")
    # same snapshot again: candidate's bucket baseline barely moves (median)
    res2 = evaluate_snapshot(snap, baselines, perms)
    if len(res2["candidates"]) < 1:
        failures.append("second pass lost the candidate (baseline poisoned?)")

    if failures:
        for f in failures:
            print(f"[SELF-TEST] FAIL: {f}")
        return 1
    print("[SELF-TEST] PASS: spread math, buckets, percentile/rank, fill "
          "metrics (bid/mid/ask), ibkr+missing-file refusals, e2e gates "
          "(1 candidate, SOXL skipped, insufficient-baseline held back), "
          "baseline update ordering")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args():
    p = argparse.ArgumentParser(
        description="Leveraged-ETF options spread-capture book "
                    "(Public.com; journal-only; NO orders).")
    p.add_argument("--snapshot", help="chain snapshot JSON file, or '-' for stdin")
    p.add_argument("--log-fill", help="fill JSON file, or inline JSON string")
    p.add_argument("--status", action="store_true",
                   help="print baseline coverage + last scan state")
    p.add_argument("--journal", action="store_true",
                   help="force journaling ON for this run (overrides env)")
    p.add_argument("--no-journal", action="store_true",
                   help="force journaling OFF for this run")
    p.add_argument("--self-test", action="store_true")
    return p.parse_args()


def _read_payload(arg: str) -> dict:
    if arg == "-":
        return json.loads(sys.stdin.read())
    path = Path(arg)
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return json.loads(arg)      # inline JSON (used by --log-fill)


def main() -> int:
    args = parse_args()
    if args.self_test:
        return self_test()

    journaling = (ENABLED or args.journal) and not args.no_journal

    try:
        perms = require_public_perms()
    except Refusal as e:
        print(f"[SPREAD-CAPTURE] REFUSED: {e}", file=sys.stderr)
        return 2

    if args.log_fill:
        try:
            line = build_fill_line(_read_payload(args.log_fill))
        except (ValueError, json.JSONDecodeError) as e:
            print(f"[SPREAD-CAPTURE] bad fill payload: {e}", file=sys.stderr)
            return 1
        print(json.dumps(line, indent=2))
        if journaling:
            _append_jsonl(JOURNAL_FILE, line)
            print(f"[SPREAD-CAPTURE] fill journaled -> {JOURNAL_FILE.name}")
        else:
            print("[SPREAD-CAPTURE] dry run -- fill NOT journaled.")
        return 0

    if args.status:
        baselines = _load_json(BASELINE_FILE, {})
        spreads = baselines.get("spreads", {})
        print(f"[SPREAD-CAPTURE] baseline buckets: {len(spreads)}  "
              f"vix obs: {len(baselines.get('vix', []))}")
        for key in sorted(spreads):
            print(f"  {key:<28} obs={len(spreads[key])}")
        state = _load_json(STATE_FILE, None)
        if state:
            print(f"  last scan: {state.get('scan', {}).get('ts')}  "
                  f"candidates={state.get('scan', {}).get('candidates')}")
        return 0

    if not args.snapshot:
        print("[SPREAD-CAPTURE] nothing to do: pass --snapshot, --log-fill, "
              "--status, or --self-test", file=sys.stderr)
        return 1

    try:
        snap = normalize_snapshot(_read_payload(args.snapshot))
    except (json.JSONDecodeError, OSError) as e:
        print(f"[SPREAD-CAPTURE] snapshot load failed: {e}", file=sys.stderr)
        return 1
    if not snap["underlyings"]:
        print("[SPREAD-CAPTURE] snapshot contains no underlyings", file=sys.stderr)
        return 1

    baselines = _load_json(BASELINE_FILE, {})
    result = evaluate_snapshot(snap, baselines, perms)
    print_scan(result, journaling)

    _save_json(BASELINE_FILE, baselines)            # market stats: always kept
    _save_json(STATE_FILE, result)                  # latest-scan mirror
    if journaling:
        _append_jsonl(JOURNAL_FILE, result["scan"])
        for c in result["candidates"]:
            _append_jsonl(JOURNAL_FILE, c)
        print(f"[SPREAD-CAPTURE] journaled 1 scan + {len(result['candidates'])} "
              f"candidate line(s) -> {JOURNAL_FILE.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
