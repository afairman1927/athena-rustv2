"""
brain/day_snapshot.py -- Athena EOD Session Snapshot Writer
===========================================================
Runs at EOD (4:30 PM ET, before athena_learn) via run_eod_learn.bat.

Writes School/snapshots/today.json -- a complete picture of the session:
  - Today-only trades (sliced from vix_trades.json by date)
  - Params the brain actually ran with  (_vix_brain_state.json)
  - Params the historical bootstrap suggested (hist_day.json)
  - Delta between the two
  - Per-session P&L, win rate, trade count
  - Full per-trade detail for the counterfactual replayer

Rotation: if today.json exists from a PREVIOUS date it is renamed to
yesterday.json before the new file is written. Same-day re-runs overwrite.

Usage
-----
  python -m brain.day_snapshot                      # write today.json
  python -m brain.day_snapshot --dry-run            # print, write nothing
  python -m brain.day_snapshot --report             # summary only
  python -m brain.day_snapshot --date 2026-06-25    # back-fill
  python -m brain.day_snapshot --no-rotate          # skip rotation
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Optional

# Paths
_HERE   = Path(__file__).resolve().parent
_REPO   = _HERE.parent
_SCHOOL = _REPO / "School"

TRADES_LOG    = Path(os.getenv("ATHENA_TRADES_LOG",    str(_REPO / "vix_trades.json")))
BRAIN_STATE   = Path(os.getenv("ATHENA_BRAIN_STATE",   str(_REPO / "_vix_brain_state.json")))
HIST_DAY      = Path(os.getenv("ATHENA_HIST_DAY",      str(_SCHOOL / "hist_day.json")))
INTL_PROFILE  = Path(os.getenv("ATHENA_INTL_PROFILE",  str(_REPO / "intl_regime_profile.json")))
SNAPSHOTS_DIR = Path(os.getenv("ATHENA_SNAPSHOTS_DIR", str(_SCHOOL / "snapshots")))

TODAY_JSON     = SNAPSHOTS_DIR / "today.json"
YESTERDAY_JSON = SNAPSHOTS_DIR / "yesterday.json"

SNAPSHOT_VERSION = 1


def _load(path: Path) -> Optional[Any]:
    """Load JSON; return None on missing file or parse error -- never raises."""
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


_COMPLETED_TRADE_KEYS = frozenset(["entry_timestamp", "exit_timestamp", "premium_pnl"])

def _is_completed(t: Any) -> bool:
    if not isinstance(t, dict):
        return False
    return _COMPLETED_TRADE_KEYS.issubset(t.keys())

def _trade_date(t: dict) -> str:
    ts = t.get("entry_timestamp", "")
    return ts[:10] if isinstance(ts, str) and len(ts) >= 10 else ""

_TRADE_FIELDS = [
    "entry_timestamp", "exit_timestamp", "session",
    "side", "strike", "expiry",
    "entry_vix", "exit_vix", "entry_zscore",
    "entry_premium", "exit_premium", "exit_spread_est",
    "premium_pnl", "held_min", "reason", "entry_reason", "entry_regime",
]

def _normalise_trade(t: dict) -> dict:
    return {k: t.get(k) for k in _TRADE_FIELDS}

def _load_todays_trades(target_date: str) -> list[dict]:
    raw = _load(TRADES_LOG)
    if not isinstance(raw, list):
        return []
    return [_normalise_trade(t) for t in raw
            if _is_completed(t) and _trade_date(t) == target_date]


def _session_stats(trades: list[dict]) -> dict:
    if not trades:
        return {
            "trades": 0, "wins": 0, "losses": 0, "win_rate_pct": 0.0,
            "session_pnl": 0.0, "avg_pnl": 0.0, "avg_hold_min": 0.0,
            "gross_win": 0.0, "gross_loss": 0.0, "profit_factor": 0.0,
        }
    pnls  = [float(t.get("premium_pnl") or 0.0) for t in trades]
    holds = [float(t.get("held_min")    or 0.0) for t in trades]
    wins   = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_win  = sum(wins)
    gross_loss = abs(sum(losses))
    pf = round(gross_win / gross_loss, 3) if gross_loss > 0 else (999.0 if gross_win > 0 else 0.0)
    n = len(trades)
    return {
        "trades": n, "wins": len(wins), "losses": len(losses),
        "win_rate_pct": round(len(wins) / n * 100.0, 1),
        "session_pnl":  round(sum(pnls), 4),
        "avg_pnl":      round(sum(pnls) / n, 4),
        "avg_hold_min": round(sum(holds) / len(holds), 1) if holds else 0.0,
        "gross_win":    round(gross_win,  4),
        "gross_loss":   round(gross_loss, 4),
        "profit_factor": pf,
    }

def _dominant_regime(trades: list[dict]) -> Optional[str]:
    if not trades:
        return None
    from collections import Counter
    regimes = [t.get("entry_regime") for t in trades if t.get("entry_regime")]
    return Counter(regimes).most_common(1)[0][0] if regimes else None


def _params_used() -> dict:
    state = _load(BRAIN_STATE)
    if not isinstance(state, dict):
        return {}
    return state.get("params") or {}

def _intl_profile_params() -> dict:
    prof = _load(INTL_PROFILE)
    if not isinstance(prof, dict):
        return {}
    p = prof.get("profile") or {}
    return {
        "intl_regime":        prof.get("regime"),
        "signal_threshold_z": p.get("signal_threshold_z"),
        "position_size_mult": p.get("position_size_mult"),
        "bb_std_mult_scale":  p.get("bb_std_multiplier_scale"),
        "enable_trading":     p.get("enable_trading"),
    }

def _is_stale(ts_str: Optional[str], max_hours: float = 6.0) -> bool:
    if not ts_str:
        return True
    try:
        age = (datetime.now(timezone.utc)
               - datetime.fromisoformat(ts_str).astimezone(timezone.utc))
        return age.total_seconds() > max_hours * 3600
    except Exception:
        return True

def _params_suggested() -> tuple[dict, bool]:
    """(suggested_dict, is_stale) from hist_day.json.
    Uses 12h window (brain uses 6h; hist writes at 09:14, EOD at 16:30 = 7h16m gap).
    """
    hist = _load(HIST_DAY)
    if not isinstance(hist, dict):
        return {}, True
    stale = _is_stale(hist.get("ts"), max_hours=12.0)
    return (hist.get("suggested") or {}), stale

def _vix_context() -> dict:
    hist = _load(HIST_DAY)
    if not isinstance(hist, dict):
        return {}
    s = hist.get("stats") or {}
    return {
        "hist_ts":         hist.get("ts"),
        "hist_stale":      _is_stale(hist.get("ts"), max_hours=12.0),
        "mean_30d":        s.get("mean_close"),
        "stdev_30d":       s.get("stdev_close"),
        "avg_daily_range": s.get("avg_daily_range"),
        "z_p10":           s.get("z_score_p10"),
        "z_p50":           s.get("z_score_p50"),
        "z_p90":           s.get("z_score_p90"),
        "upper_break_rate":s.get("upper_break_rate"),
    }

_PARAM_MAP = {
    "BB_STD_MULT":  ("bb_std_multiplier", True),
    "COOLDOWN_SEC": ("cooldown_sec",       True),
    "MIN_ZSCORE":   ("signal_threshold_z", False),
}

def _params_delta(used: dict, suggested: dict, intl: dict) -> dict:
    """Highlight mismatches between what ran and what was suggested."""
    delta: dict[str, Any] = {}
    effective = dict(used)
    if intl.get("signal_threshold_z") is not None:
        effective["signal_threshold_z"] = intl["signal_threshold_z"]
    for sug_key, (brain_key, wired) in _PARAM_MAP.items():
        sug_val  = suggested.get(sug_key)
        used_val = effective.get(brain_key)
        if sug_val is None:
            continue
        entry: dict[str, Any] = {"suggested": sug_val, "wired": wired}
        if used_val is not None:
            diff = round(float(sug_val) - float(used_val), 6)
            entry["used"] = used_val
            entry["diff"] = diff
            entry["aligned"] = abs(diff) < 1e-4
        else:
            entry["used"] = None
            entry["diff"] = None
            entry["aligned"] = False
        delta[brain_key] = entry
    return delta


def _state_at_eod() -> dict:
    """Last-known market snapshot from _vix_brain_state.json."""
    state = _load(BRAIN_STATE)
    if not isinstance(state, dict):
        return {}
    return {k: state.get(k) for k in (
        "vix", "vvix", "vix3m", "spy", "contango",
        "regime", "intl_regime",
        "stale_feed", "connected", "last_tick_age_sec",
    )}


def _rotate(dry_run: bool = False) -> str:
    """Promote today.json -> yesterday.json when it belongs to a previous date.

    Returns: 'rotated' | 'overwrite' | 'nothing_to_rotate'
    """
    if not TODAY_JSON.exists():
        return "nothing_to_rotate"
    prev = _load(TODAY_JSON)
    if isinstance(prev, dict) and prev.get("date") == date.today().isoformat():
        return "overwrite"
    if not dry_run:
        shutil.copy2(TODAY_JSON, YESTERDAY_JSON)
    return "rotated"


def build_snapshot(target_date: Optional[str] = None) -> dict:
    """Build the full snapshot dict for target_date (default: today)."""
    today = target_date or date.today().isoformat()
    trades              = _load_todays_trades(today)
    used                = _params_used()
    suggested, stale    = _params_suggested()
    intl                = _intl_profile_params()
    return {
        "version":    SNAPSHOT_VERSION,
        "date":       today,
        "ts_written": datetime.now(timezone.utc).astimezone().isoformat(),
        "session_summary":        _session_stats(trades),
        "dominant_regime":        _dominant_regime(trades),
        "params_used":            used,
        "params_intl":            intl,
        "params_suggested":       suggested,
        "params_suggested_stale": stale,
        "params_delta":           _params_delta(used, suggested, intl),
        "vix_context":            _vix_context(),
        "state_at_eod":           _state_at_eod(),
        "trades":                 trades,
    }


def write_snapshot(snap: dict, dry_run: bool = False) -> Path:
    """Atomically write today.json. Creates snapshots/ dir if needed."""
    if dry_run:
        print(json.dumps(snap, indent=2, default=str))
        return TODAY_JSON
    SNAPSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = TODAY_JSON.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(snap, indent=2, default=str), encoding="utf-8")
    os.replace(tmp, TODAY_JSON)
    return TODAY_JSON


def print_report(snap: dict) -> None:
    s = snap.get("session_summary", {})
    d = snap.get("params_delta",    {})
    c = snap.get("vix_context",     {})
    sep = "=" * 64

    print()
    dt = snap.get("date", "?")
    print(f"  Athena session snapshot  {dt}")
    print(f"  {sep}")
    n_tr = s.get("trades", 0)
    n_wi = s.get("wins",   0)
    wr   = s.get("win_rate_pct", 0)
    pf   = s.get("profit_factor", 0)
    print(f"  Trades : {n_tr:3d}   Wins: {n_wi:3d}   Win% : {wr:5.1f}%   PF: {pf:.2f}")
    sp   = s.get("session_pnl", 0)
    ap   = s.get("avg_pnl", 0)
    ah   = s.get("avg_hold_min", 0)
    print(f"  P&L    : ${sp:+.4f}   Avg: ${ap:+.4f}   Avg hold: {ah:.1f}m")
    regime = snap.get("dominant_regime") or "none"
    print(f"  Regime : {regime}")

    stale_tag = ""
    if snap.get("params_suggested_stale"):
        stale_tag = "  [STALE -- bootstrap did not apply]"
    print(f"\n  Param delta (suggested vs used){stale_tag}")
    if d:
        for key, v in d.items():
            wired  = "wired" if v.get("wired") else "NOT WIRED"
            if v.get("aligned"):
                status = "OK"
            elif v.get("diff") is None:
                status = "no used-value"
            else:
                diff_v = v["diff"]
                status = f"diff={diff_v:+.4f}"
            u_val = v.get("used", "?")
            s_val = v.get("suggested", "?")
            print(f"    {key:25s}: used={u_val!s:>6}  sug={s_val!s:>6}  {status}  [{wired}]")
    else:
        print("    (no delta data)")

    m30   = c.get("mean_30d", "?")
    std30 = c.get("stdev_30d", "?")
    rng   = c.get("avg_daily_range", "?")
    zp90  = c.get("z_p90", "?")
    ctx   = f"mean={m30}  stdev={std30}  range={rng}  z_p90={zp90}"
    stale = "  [stale]" if c.get("hist_stale") else ""
    print(f"\n  VIX 30d: {ctx}{stale}")
    print(f"  {sep}\n")


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Athena EOD session snapshot writer")
    ap.add_argument("--dry-run",   action="store_true", help="print, write nothing")
    ap.add_argument("--report",    action="store_true", help="summary only, no write")
    ap.add_argument("--no-rotate", action="store_true", help="skip today->yesterday rotation")
    ap.add_argument("--date",      default=None, metavar="YYYY-MM-DD",
                    help="override date (default: today)")
    args = ap.parse_args(argv)

    snap = build_snapshot(target_date=args.date)

    if args.report:
        print_report(snap)
        return 0

    rotation = _rotate(dry_run=args.dry_run) if not args.no_rotate else "skipped (--no-rotate)"
    out = write_snapshot(snap, dry_run=args.dry_run)

    tag = "DRY-RUN" if args.dry_run else str(out)
    print(f"[SNAP] {tag}  rotation={rotation}")
    print_report(snap)
    return 0


if __name__ == "__main__":
    sys.exit(main())
