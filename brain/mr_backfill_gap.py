"""
MR Screener Gap Backfill
========================
Retroactively rebuild trigger events for a time window when the live
mean_reversion_screener.py was dead.

Design:
  * Read-only. No orders. No interference with live screener.
  * Uses a unique clientId (9960) so it does not collide with the fleet.
  * Reuses the SAME z-score + status logic the live screener uses so the
    backfill triggers are directly comparable / mergeable with the real ones.
  * Writes triggers to a separate file (mean_reversion_triggers_backfill.jsonl)
    with each line tagged {"backfill": true, "gap_start": ..., "gap_end": ...}
    so downstream shadow-scoring can distinguish or merge as desired.

Usage:
  # Explicit window (ET times):
  python -m brain.mr_backfill_gap --start 2026-07-14T04:06 --end 2026-07-14T06:27

  # Autodetect the most recent gap from the watchdog log:
  python -m brain.mr_backfill_gap --auto

  # Custom universe (defaults to reading _mean_reversion_live_state.json for symbols):
  python -m brain.mr_backfill_gap --start ... --end ... --symbols SPY,QQQ,XLE

Caveats we accept:
  * No live bid/ask during the gap -> cost_round_trip_pct estimated via
    Corwin-Schultz from OHLC. Same fallback the live screener uses when the
    book is empty (its "CS_EST" spread source), so this is consistent.
  * State-transition detection depends on prior-state.  We seed from the
    last live poll captured in _mean_reversion_live_state.json.
  * IBKR delayed data may be up to 15 min stale on unsubscribed symbols;
    for symbols where the last completed bar in the gap window is missing,
    we skip.

Exit codes:
  0 = ran cleanly, output file written
  1 = infra error
  2 = window has zero valid trigger transitions (nothing to write)
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import numpy as np

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
ET = ZoneInfo("America/New_York")

# Sys.path shim for python -m form (matches vix_regime_forecaster / sector_flow_scanner)
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

LIVE_STATE_FILE   = REPO / "_mean_reversion_live_state.json"
OUTPUT_FILE       = REPO / "mean_reversion_triggers_backfill.jsonl"
LOG_FILE          = REPO / "School" / "mr_backfill_gap.log"
WATCHDOG_LOG      = REPO / "School" / "mr_screener_watchdog.log"

BAND_PERIOD           = 20
BAND_STD_MULT         = 2.0
Z_ENTRY_THRESHOLD     = 2.0     # matches live screener default --z-entry
PULLBACK_FRACTION     = 0.25    # matches live screener trigger criterion
BACKFILL_TICK_MIN     = 5       # replay poll cadence in minutes

IB_HOST = "127.0.0.1"
IB_PORT = 4002
IB_CLIENT_ID = 9960             # unique -- avoids fleet collision


# ---- Logging helpers -------------------------------------------------------

def _log(level: str, msg: str) -> None:
    ts = datetime.now(ET).isoformat()
    line = f"{ts} [{level}] {msg}"
    print(line)
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


# ---- Autodetection of the gap window from watchdog log ---------------------

def autodetect_gap() -> tuple[Optional[datetime], Optional[datetime]]:
    """Look for the most recent 'process_alive=False' watchdog tick as the gap
    start, and the following 'relaunch OK' as the gap end. Returns tz-aware ET
    datetimes or (None, None) if not found."""
    if not WATCHDOG_LOG.exists():
        return None, None
    lines = WATCHDOG_LOG.read_text(encoding="utf-8", errors="ignore").splitlines()
    ts_pat = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
    gap_end   = None  # last relaunch OK ts (walking backwards)
    gap_start = None  # matching process_alive=False ts before that
    for line in reversed(lines):
        if gap_end is None and "relaunch OK" in line:
            m = ts_pat.match(line)
            if m:
                gap_end = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=ET)
        elif gap_end is not None and "process_alive=False" in line:
            m = ts_pat.match(line)
            if m:
                gap_start = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=ET)
                break
    return gap_start, gap_end


# ---- IBKR ------------------------------------------------------------------

def load_bars(ib_stock, ib, end_dt: datetime, duration: str, bar_size: str, use_rth: bool = False):
    """Wrapper around reqHistoricalData that returns a list of bar objects, or []."""
    end_str = end_dt.astimezone(timezone.utc).strftime("%Y%m%d-%H:%M:%S") + " UTC"
    try:
        bars = ib.reqHistoricalData(
            ib_stock,
            endDateTime=end_str,
            durationStr=duration,
            barSizeSetting=bar_size,
            whatToShow="TRADES",
            useRTH=use_rth,
            formatDate=2,   # UTC epoch seconds -- deterministic
        )
        return list(bars) if bars else []
    except Exception as e:
        _log("WARN", f"reqHistoricalData failed: {e}")
        return []


# ---- Band computation & classification -------------------------------------

def rolling_band(closes: np.ndarray, period: int = BAND_PERIOD, std_mult: float = BAND_STD_MULT):
    """Returns (mid, std) at the LAST index of closes, or (None, None) if not enough obs."""
    if len(closes) < period:
        return None, None
    window = closes[-period:]
    mid = float(np.mean(window))
    std = float(np.std(window, ddof=0))
    return mid, std


def zscore(price: float, mid: float, std: float) -> float:
    if std <= 0:
        return 0.0
    return (price - mid) / std


def classify(z_now: float, z_extreme: float,
             z_entry: float = Z_ENTRY_THRESHOLD,
             pullback: float = PULLBACK_FRACTION) -> str:
    """Same taxonomy as the live screener:
       NEUTRAL  = |z| < z_entry
       STRETCHED = |z| >= z_entry and hasn't pulled back yet
       TRIGGER   = STRETCHED AND price has pulled back toward mean by >= pullback * (extreme distance)
    """
    if abs(z_now) < z_entry:
        return "NEUTRAL"
    # STRETCHED vs TRIGGER: pulled back from the extreme by pullback*sigma
    if z_extreme == 0:
        return "STRETCHED"
    same_side = (z_now * z_extreme) > 0
    if not same_side:
        return "NEUTRAL"
    # z has moved back toward zero by at least pullback (in sigma units)
    if abs(z_extreme) - abs(z_now) >= pullback:
        return "TRIGGER"
    return "STRETCHED"


# ---- Corwin-Schultz spread estimator ---------------------------------------

def corwin_schultz_spread(highs: np.ndarray, lows: np.ndarray) -> float:
    """Same fallback estimator the live screener uses when the book is empty.
       Returns proportional spread (e.g. 0.001 = 10 bps)."""
    if len(highs) < 2 or len(lows) < 2:
        return 0.0
    beta = np.mean(
        [np.log(highs[i] / lows[i]) ** 2 + np.log(highs[i + 1] / lows[i + 1]) ** 2
         for i in range(len(highs) - 1)]
    )
    gamma = np.log(np.max([highs[-2], highs[-1]]) / np.min([lows[-2], lows[-1]])) ** 2
    denom = 3.0 - 2.0 * math.sqrt(2.0)
    if denom == 0:
        return 0.0
    alpha = (math.sqrt(2.0 * beta) - math.sqrt(beta)) / denom - math.sqrt(gamma / denom)
    spread = 2.0 * (math.exp(alpha) - 1.0) / (1.0 + math.exp(alpha))
    return max(0.0, spread)


# ---- Watchlist ------------------------------------------------------------

def load_watchlist_from_live_state() -> list[str]:
    """Read the last live-poll state file and extract the symbols list."""
    if not LIVE_STATE_FILE.exists():
        return []
    try:
        data = json.loads(LIVE_STATE_FILE.read_text(encoding="utf-8"))
        syms = data.get("symbols", [])
        return sorted({s.get("symbol") for s in syms if s.get("symbol")})
    except Exception as e:
        _log("WARN", f"could not parse live state file: {e}")
        return []


def load_prior_status_from_live_state() -> dict[str, str]:
    """Map symbol -> last-known status from the live state file. Used to
       seed backfill state so we correctly detect transitions across the gap."""
    if not LIVE_STATE_FILE.exists():
        return {}
    try:
        data = json.loads(LIVE_STATE_FILE.read_text(encoding="utf-8"))
        return {s.get("symbol"): (s.get("status") or "NEUTRAL")
                for s in data.get("symbols", []) if s.get("symbol")}
    except Exception:
        return {}


# ---- Main ------------------------------------------------------------------

def replay_symbol(ib, ib_stock, sym: str, minute_bars: list, daily_closes: np.ndarray,
                  gap_start: datetime, gap_end: datetime,
                  seed_status: str, regime: str) -> list[dict]:
    """Walk the minute bars at BACKFILL_TICK_MIN cadence and emit any state
       transitions. Returns list of trigger dict records."""
    if not len(minute_bars) or daily_closes is None or len(daily_closes) < BAND_PERIOD:
        return []

    # Build a lookup from (5-min-aligned unix-ts) -> close price
    price_at = {}
    highs = []
    lows = []
    for b in minute_bars:
        try:
            # ib_async minute bar has .date (datetime) + .close/.high/.low
            bar_dt = b.date if hasattr(b.date, "tzinfo") else b.date
            price_at[int(bar_dt.timestamp())] = float(b.close)
            highs.append(float(b.high))
            lows.append(float(b.low))
        except Exception:
            continue

    if not price_at:
        return []

    highs_arr = np.array(highs, dtype=float)
    lows_arr = np.array(lows, dtype=float)
    spread_est = corwin_schultz_spread(highs_arr, lows_arr)

    mid, std = rolling_band(daily_closes)
    if mid is None or std is None or std <= 0:
        return []

    prev_status = seed_status or "NEUTRAL"
    extreme_z = 0.0  # tracks the peak deviation seen this stretched-episode
    out = []

    t = gap_start.replace(second=0, microsecond=0)
    step = timedelta(minutes=BACKFILL_TICK_MIN)
    while t <= gap_end:
        ts_key = int(t.timestamp())
        # find nearest bar at or just before t
        price = None
        for cand in range(ts_key, ts_key - 300, -60):
            if cand in price_at:
                price = price_at[cand]
                break
        if price is None:
            t += step
            continue

        z = zscore(price, mid, std)
        if abs(z) > abs(extreme_z):
            extreme_z = z
        status = classify(z, extreme_z)

        if status != prev_status:
            # Compute a rough cost model matching the live screener's schema
            cost_round_trip_pct = spread_est + 0.0002  # small commission buffer
            expected_move_pct = abs(z * std / mid)
            net_expected_pct = expected_move_pct - cost_round_trip_pct
            no_go = net_expected_pct <= 0
            side = "PUT" if z > 0 else "CALL"  # long-vol side of the reversion
            target_price = mid  # revert to mean

            record = {
                "ts": datetime.fromtimestamp(ts_key, tz=timezone.utc).isoformat(),
                "symbol": sym,
                "from": prev_status,
                "to": status,
                "side": side,
                "z": round(z, 4),
                "price": round(price, 4),
                "target": round(target_price, 4),
                "expected_move_pct": round(expected_move_pct, 4),
                "net_expected_move_pct": round(net_expected_pct, 4),
                "cost_round_trip_pct": round(cost_round_trip_pct, 5),
                "spread_source": "CS_EST",
                "spread_pct": round(spread_est, 5),
                "expected_revert_bars": 15,   # placeholder; live screener computes from HL
                "half_life_bars": None,
                "hit_rate": None,             # backfill can't compute forward-looking hit rate
                "no_go": no_go,
                "regime": regime,
                "backfill": True,
                "gap_start": gap_start.isoformat(),
                "gap_end": gap_end.isoformat(),
            }
            out.append(record)
            prev_status = status
            if status == "NEUTRAL":
                extreme_z = 0.0

        t += step

    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--start", type=str, default=None,
                    help="ISO datetime of gap start in ET (e.g. 2026-07-14T04:06)")
    ap.add_argument("--end",   type=str, default=None,
                    help="ISO datetime of gap end in ET")
    ap.add_argument("--auto",  action="store_true",
                    help="Autodetect gap window from watchdog log")
    ap.add_argument("--symbols", type=str, default=None,
                    help="Comma-separated symbols (overrides live-state watchlist)")
    ap.add_argument("--dry-run", action="store_true",
                    help="Fetch + replay but do NOT write output file")
    args = ap.parse_args()

    # ---- Resolve the gap window ----
    if args.auto:
        gap_start, gap_end = autodetect_gap()
        if gap_start is None or gap_end is None:
            _log("ERROR", "could not autodetect gap from watchdog log")
            return 1
    else:
        if not args.start or not args.end:
            _log("ERROR", "must provide --start and --end OR --auto")
            return 1
        gap_start = datetime.fromisoformat(args.start).replace(tzinfo=ET) if len(args.start) <= 16 else datetime.fromisoformat(args.start)
        gap_end   = datetime.fromisoformat(args.end).replace(tzinfo=ET)   if len(args.end)   <= 16 else datetime.fromisoformat(args.end)

    _log("INFO", f"gap window: {gap_start.isoformat()} -> {gap_end.isoformat()}")

    # ---- Resolve the watchlist ----
    if args.symbols:
        watchlist = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    else:
        watchlist = load_watchlist_from_live_state()

    if not watchlist:
        _log("ERROR", "empty watchlist -- provide --symbols or ensure _mean_reversion_live_state.json exists")
        return 1
    _log("INFO", f"watchlist size: {len(watchlist)}")

    # Seed prior status per symbol
    prior_status = load_prior_status_from_live_state()

    # ---- Connect to IBKR ----
    try:
        from ib_conn import IB, Stock
    except Exception as e:
        _log("ERROR", f"cannot import ib_conn: {e}")
        return 1

    ib = IB()
    try:
        ib.connect(IB_HOST, IB_PORT, clientId=IB_CLIENT_ID, timeout=15)
        _log("INFO", f"connected to IBKR clientId={IB_CLIENT_ID}")
    except Exception as e:
        _log("ERROR", f"IBKR connect failed: {e}")
        return 1

    # ---- Read regime tag from what would have been current then ----
    regime_file = REPO / "intl_regime_profile.json"
    regime = "UNKNOWN"
    if regime_file.exists():
        try:
            regime = json.loads(regime_file.read_text()).get("regime", "UNKNOWN")
        except Exception:
            pass

    # ---- Replay per symbol ----
    all_triggers = []
    minute_dur = f"{max(int((gap_end - gap_start).total_seconds() / 60) + 60, 120)} S"
    # ib historical needs "S" for seconds. Round up to include buffer minutes both sides.
    minute_dur_str = f"{max(int((gap_end - gap_start).total_seconds()) + 3600, 7200)} S"

    for sym in watchlist:
        try:
            stk = Stock(sym, "SMART", "USD")
            ib.qualifyContracts(stk)

            # Daily bars for band
            end_daily = gap_end.astimezone(ET).replace(hour=16, minute=0, second=0, microsecond=0)
            daily_bars = load_bars(stk, ib, end_daily, "60 D", "1 day", use_rth=True)
            daily_closes = np.array([b.close for b in daily_bars if b.close > 0], dtype=float)

            if len(daily_closes) < BAND_PERIOD:
                _log("WARN", f"{sym}: only {len(daily_closes)} daily bars, skip")
                continue

            # Minute bars covering the gap (fetched slightly wider than the window)
            minute_bars = load_bars(stk, ib, gap_end + timedelta(minutes=30), minute_dur_str, "1 min", use_rth=False)
            if not minute_bars:
                _log("WARN", f"{sym}: no minute bars in window, skip")
                continue

            recs = replay_symbol(
                ib, stk, sym, minute_bars, daily_closes,
                gap_start, gap_end,
                seed_status=prior_status.get(sym, "NEUTRAL"),
                regime=regime,
            )
            if recs:
                _log("INFO", f"{sym}: {len(recs)} transition(s)")
                all_triggers.extend(recs)
        except Exception as e:
            _log("WARN", f"{sym}: skipped ({type(e).__name__}: {e})")
            continue

    try:
        ib.disconnect()
    except Exception:
        pass

    _log("INFO", f"total backfill triggers: {len(all_triggers)}")

    if len(all_triggers) == 0:
        _log("WARN", "no transitions detected in window -- nothing to write")
        return 2

    if args.dry_run:
        _log("INFO", "--dry-run set, not writing output file")
        for r in all_triggers[:10]:
            print(json.dumps(r))
        return 0

    with open(OUTPUT_FILE, "a", encoding="utf-8") as f:
        for r in all_triggers:
            f.write(json.dumps(r) + "\n")

    _log("INFO", f"wrote {len(all_triggers)} triggers to {OUTPUT_FILE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
