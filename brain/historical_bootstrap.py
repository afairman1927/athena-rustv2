"""
Athena Historical Bootstrap Learner
====================================
Pulls 30 days of VIX historical bars from IBKR before each session, computes
Bollinger / z-score / regime statistics scoped to the upcoming session's
trading window, and writes parameter suggestions to a JSON file the brain
reads at boot.

Solves the cold-start problem: without this, every brain restart begins with
zero context about current vol texture and has to wait minutes (intraday) or
hours (overnight) before BB stats stabilize.

Usage:
    python -m brain.historical_bootstrap --mode day        # writes hist_day.json
    python -m brain.historical_bootstrap --mode overnight  # writes hist_overnight.json

Schedule:
    09:14 ET Mon-Fri  -> --mode day      (1 min before day brain boots)
    19:59 ET Sun-Thu  -> --mode overnight (1 min before overnight brain boots)

Both files are OVERWRITTEN every refresh. No archive. Stale data == bad data.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

# IBKR
from ib_insync import IB, Index, util

ET = ZoneInfo("America/New_York")

# ── Config ────────────────────────────────────────────────────────────────────
IB_HOST      = os.getenv("IB_HOST", "127.0.0.1")
IB_PORT      = int(os.getenv("IB_PORT", "4002"))  # 4002=paper, 4001=live
IB_CLIENT_ID = int(os.getenv("HIST_BOOTSTRAP_CLIENT_ID", "199"))

# 30 calendar days back, per the spec.
LOOKBACK_DAYS = int(os.getenv("HIST_LOOKBACK_DAYS", "30"))

# Output paths - both files live in School/ next to the other artifacts.
_HERE = Path(__file__).resolve().parent
_RUSTV2 = _HERE.parent
SCHOOL_DIR = _RUSTV2 / "School"
HIST_DAY_FILE       = SCHOOL_DIR / "hist_day.json"
HIST_OVERNIGHT_FILE = SCHOOL_DIR / "hist_overnight.json"


def _now_et_iso() -> str:
    return datetime.now(ET).isoformat()


def _filter_bars_to_window(bars, mode: str) -> list:
    """Keep only bars inside the relevant trading window.

    day:       09:30 - 16:15 ET  (RTH + 15 min post-cash-close)
    overnight: 20:15 - 09:25 ET  (GTH session, wraps midnight)
    """
    if mode == "day":
        start = dtime(9, 30)
        end   = dtime(16, 15)
        def keep(t: dtime) -> bool:
            return start <= t <= end
    else:  # overnight
        gth_start = dtime(20, 15)
        gth_end   = dtime(9, 25)
        def keep(t: dtime) -> bool:
            # Wraps midnight -> "in" if >= 20:15 OR <= 09:25
            return t >= gth_start or t <= gth_end

    out = []
    for b in bars:
        try:
            # ib_insync gives datetime in UTC or naive depending on settings.
            # Coerce to ET for window filtering.
            ts = b.date if hasattr(b, "date") else None
            if ts is None:
                continue
            if isinstance(ts, datetime):
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=ZoneInfo("UTC"))
                ts_et = ts.astimezone(ET).time()
            else:
                # Date-only bar (daily) - no time filter possible, keep all.
                ts_et = dtime(12, 0)
            if keep(ts_et):
                out.append(b)
        except Exception:
            # Defensive: never let one bad bar kill the whole pull.
            continue
    return out


def _compute_bb_stats(closes: list[float], period: int = 20) -> dict:
    """Rolling Bollinger band stats. Returns averages over the lookback window."""
    if len(closes) < period:
        return {}
    upper_breaks = 0
    lower_breaks = 0
    z_scores = []
    daily_ranges = []
    for i in range(period, len(closes)):
        window = closes[i - period:i]
        mean = statistics.fmean(window)
        try:
            std = statistics.stdev(window)
        except statistics.StatisticsError:
            continue
        if std <= 0:
            continue
        z = (closes[i] - mean) / std
        z_scores.append(z)
        if z > 2.0:
            upper_breaks += 1
        elif z < -2.0:
            lower_breaks += 1
        daily_ranges.append(max(window) - min(window))

    if not z_scores:
        return {}

    return {
        "bb_period_used":   period,
        "mean_close":       round(statistics.fmean(closes), 3),
        "median_close":     round(statistics.median(closes), 3),
        "stdev_close":      round(statistics.stdev(closes) if len(closes) > 1 else 0, 3),
        "min_close":        round(min(closes), 3),
        "max_close":        round(max(closes), 3),
        "z_score_p10":      round(_pctile(z_scores, 10), 3),
        "z_score_p50":      round(_pctile(z_scores, 50), 3),
        "z_score_p90":      round(_pctile(z_scores, 90), 3),
        "z_score_max_abs":  round(max(abs(z) for z in z_scores), 3),
        "upper_break_rate": round(upper_breaks / len(z_scores), 4),
        "lower_break_rate": round(lower_breaks / len(z_scores), 4),
        "avg_daily_range":  round(statistics.fmean(daily_ranges), 3) if daily_ranges else 0.0,
    }


def _pctile(xs: list[float], p: float) -> float:
    """Simple percentile - no numpy dep needed for this small dataset."""
    if not xs:
        return 0.0
    s = sorted(xs)
    k = (len(s) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(s) - 1)
    if f == c:
        return s[f]
    return s[f] + (s[c] - s[f]) * (k - f)


def _suggest_params(stats: dict, mode: str) -> dict:
    """Translate the 30-day distribution into suggested parameter ranges.

    The brain reads these at boot and uses them as a STARTING POINT - clamped
    to its own coded defaults. The learner can then nudge them based on
    realized trades.
    """
    if not stats:
        return {}

    z_p90 = stats.get("z_score_p90", 1.5)
    z_p10 = stats.get("z_score_p10", -1.5)

    # MIN_ZSCORE: the threshold at which the brain considers an entry.
    # If 30-day p90 is far above 1.5, the vol regime is wild - tighten the
    # threshold so we don't take noise. If p90 is below 1.5, loosen.
    suggested_min_zscore = max(1.0, min(2.5, max(abs(z_p90), abs(z_p10)) * 0.85))

    # BB_STD_MULT: how wide the bands are. In high-vol regimes use a wider
    # band so we are not constantly tripping breakouts.
    avg_range = stats.get("avg_daily_range", 1.0)
    if avg_range > 2.5:
        suggested_bb_std = 2.2
    elif avg_range > 1.5:
        suggested_bb_std = 2.0
    elif avg_range > 0.8:
        suggested_bb_std = 1.8
    else:
        suggested_bb_std = 1.6

    # COOLDOWN_SEC: spread entries further apart when the regime is jittery.
    upper_rate = stats.get("upper_break_rate", 0.0)
    if upper_rate > 0.15:
        suggested_cooldown = 600  # 10 min
    elif upper_rate > 0.08:
        suggested_cooldown = 300  # 5 min
    else:
        suggested_cooldown = 180  # 3 min

    return {
        "MIN_ZSCORE":   round(suggested_min_zscore, 2),
        "BB_STD_MULT":  suggested_bb_std,
        "COOLDOWN_SEC": suggested_cooldown,
        "_rationale": (
            f"30-day p90 z={z_p90}, p10 z={z_p10}, avg_range={avg_range}, "
            f"upper-break rate={upper_rate:.1%}. Mode={mode}."
        ),
    }


def pull_and_write(mode: str) -> int:
    """Connect to IBKR, pull bars, compute, write, exit cleanly.

    Returns shell exit code: 0=ok, non-zero=failed-but-don't-block-trading.
    """
    out_file = HIST_DAY_FILE if mode == "day" else HIST_OVERNIGHT_FILE
    out_file.parent.mkdir(parents=True, exist_ok=True)

    # Skeleton record written even on failure so the brain knows the refresh
    # was ATTEMPTED. Brain only trusts a record if "ok": True.
    result = {
        "mode":          mode,
        "ts":            _now_et_iso(),
        "lookback_days": LOOKBACK_DAYS,
        "ok":            False,
        "bar_count":     0,
        "stats":         {},
        "suggested":     {},
        "error":         None,
    }

    ib = IB()
    try:
        print(f"[HIST] Connecting to IB Gateway {IB_HOST}:{IB_PORT} clientId={IB_CLIENT_ID}")
        ib.connect(IB_HOST, IB_PORT, clientId=IB_CLIENT_ID, timeout=15)
        ib.reqMarketDataType(1)  # live data type

        vix = Index("VIX", "CBOE")
        ib.qualifyContracts(vix)

        # 5-min bars over the full lookback. useRTH=False for overnight mode.
        use_rth = (mode == "day")
        bar_size = "5 mins"
        duration = f"{LOOKBACK_DAYS} D"

        print(f"[HIST] Requesting {duration} of {bar_size} VIX bars (useRTH={use_rth})...")
        bars = ib.reqHistoricalData(
            vix,
            endDateTime="",
            durationStr=duration,
            barSizeSetting=bar_size,
            whatToShow="TRADES",
            useRTH=use_rth,
            formatDate=1,
            keepUpToDate=False,
        )
        if not bars:
            raise RuntimeError("IB returned no bars")

        # Filter to the actual session window (RTH or GTH).
        filtered = _filter_bars_to_window(bars, mode)
        print(f"[HIST] Got {len(bars)} bars, {len(filtered)} inside {mode} window")
        if len(filtered) < 100:
            raise RuntimeError(f"too few bars in window ({len(filtered)})")

        closes = [float(b.close) for b in filtered if b.close is not None and b.close > 0]
        stats = _compute_bb_stats(closes, period=20)
        suggested = _suggest_params(stats, mode)

        result.update({
            "ok": True,
            "bar_count": len(filtered),
            "stats": stats,
            "suggested": suggested,
        })

    except Exception as e:
        result["error"] = repr(e)
        print(f"[HIST] FAILED: {e}")
    finally:
        try:
            if ib.isConnected():
                ib.disconnect()
        except Exception:
            pass

    # OVERWRITE the file (no append, no history sprawl).
    try:
        out_file.write_text(json.dumps(result, indent=2))
        print(f"[HIST] Wrote {out_file}  ok={result['ok']}  bars={result['bar_count']}")
    except Exception as e:
        print(f"[HIST] Could not write {out_file}: {e}")
        return 2

    return 0 if result["ok"] else 1


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Athena historical bootstrap learner")
    p.add_argument("--mode", choices=["day", "overnight"], required=True,
                   help="Which session to bootstrap")
    args = p.parse_args(argv)
    return pull_and_write(args.mode)


if __name__ == "__main__":
    sys.exit(main())
