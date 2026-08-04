"""
session_reporter.py — Athena RUSTv2 per-session trade report generator.

Runs as a background process alongside the brain. Monitors vix_trades.json and
_vix_brain_state.json and writes one JSON report at the close of each global
trading session. Reports land at:
  reports/{SESSION}/{YYYY-MM}/{W##}/{YYYY-MM-DD}_{SESSION}.json

Sessions (all times Eastern):
  TOKYO      19:00 – 02:30
  ABU_DHABI  01:00 – 05:30
  LONDON     03:00 – 12:00
  NYC        09:30 – 16:15
  LA         16:15 – 20:15
"""

import json
import os
import time
from datetime import datetime, date, timezone
from pathlib import Path
from typing import Optional
import zoneinfo

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
_HERE       = Path(__file__).resolve().parent
RUST_ROOT   = _HERE.parent                        # .../RUSTv2/
REPORTS_DIR = RUST_ROOT / "reports"
TRADES_FILE = RUST_ROOT / "vix_trades.json"
STATE_FILE  = RUST_ROOT / "_vix_brain_state.json"

# ---------------------------------------------------------------------------
# Session definitions  (all times as (hour, minute) in US/Eastern)
# ---------------------------------------------------------------------------
ET = zoneinfo.ZoneInfo("America/New_York")

# Each entry: name, open (h,m), close (h,m), crosses_midnight
# "crosses_midnight" means open > close (session spans 00:00 ET)
SESSIONS = [
    {"name": "TOKYO",     "open": (19,  0), "close": ( 2, 30), "crosses": True},
    {"name": "ABU_DHABI", "open": ( 1,  0), "close": ( 5, 30), "crosses": False},
    {"name": "LONDON",    "open": ( 3,  0), "close": (12,  0), "crosses": False},
    {"name": "NYC",       "open": ( 9, 30), "close": (16, 15), "crosses": False},
    {"name": "LA",        "open": (16, 15), "close": (20, 15), "crosses": False},
]


def _session_close_et(session: dict, ref_date: date) -> datetime:
    """Return the session's closing datetime (ET) for a given reference date."""
    h, m = session["close"]
    # For overnight sessions (TOKYO), the close is the *next* calendar day
    if session["crosses"]:
        from datetime import timedelta
        ref_date = ref_date + timedelta(days=1)
    return datetime(ref_date.year, ref_date.month, ref_date.day, h, m, tzinfo=ET)


def _week_label(dt: date) -> str:
    """Return 'W01' … 'W53' based on ISO week number."""
    return f"W{dt.isocalendar().week:02d}"


def _report_path(session_name: str, report_dt: date) -> Path:
    month_str = report_dt.strftime("%Y-%m")
    week_str  = _week_label(report_dt)
    date_str  = report_dt.strftime("%Y-%m-%d")
    return (
        REPORTS_DIR
        / session_name
        / month_str
        / week_str
        / f"{date_str}_{session_name}.json"
    )


def _load_json(path: Path) -> Optional[dict | list]:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _trades_for_session(all_trades: list, session: dict, close_et: datetime) -> list:
    """Return trades whose exit_timestamp falls within this session window."""
    open_h, open_m = session["open"]

    if session["crosses"]:
        from datetime import timedelta
        # Session opened the prior day
        open_dt = datetime(
            close_et.year, close_et.month, close_et.day,
            open_h, open_m, tzinfo=ET
        ) - timedelta(days=1)
    else:
        open_dt = datetime(
            close_et.year, close_et.month, close_et.day,
            open_h, open_m, tzinfo=ET
        )

    matched = []
    for t in all_trades:
        # Use exit_timestamp if present, else entry_timestamp
        ts_key = "exit_timestamp" if "exit_timestamp" in t else "entry_timestamp"
        ts = t.get(ts_key)
        if ts is None:
            continue
        try:
            trade_dt = datetime.fromtimestamp(float(ts), tz=ET)
        except Exception:
            continue
        if open_dt <= trade_dt <= close_et:
            matched.append(t)
    return matched


def _build_report(session_name: str, session_trades: list, state: dict, close_et: datetime) -> dict:
    """Compose the machine-readable JSON report for one session."""
    pnl_list = [t.get("premium_pnl", 0.0) for t in session_trades]
    total_pnl = round(sum(pnl_list), 4)
    wins  = sum(1 for p in pnl_list if p > 0)
    losses= sum(1 for p in pnl_list if p < 0)

    return {
        "schema":        "athena_session_report_v1",
        "session":       session_name,
        "report_date":   close_et.date().isoformat(),
        "session_close": close_et.isoformat(),
        "generated_at":  datetime.now(timezone.utc).isoformat(),
        "trade_count":   len(session_trades),
        "wins":          wins,
        "losses":        losses,
        "total_pnl":     total_pnl,
        "brain_state": {
            "vix":         state.get("vix"),
            "vix3m":       state.get("vix3m"),
            "vvix":        state.get("vvix"),
            "contango":    state.get("contango"),
            "regime":      state.get("regime"),
            "intl_regime": state.get("intl_regime"),
            "z_score":     state.get("z_score"),
            "daily_pnl":   state.get("daily_pnl"),
        },
        "trades": session_trades,
    }


def _write_report(report: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, default=str)
    print(f"[REPORTER] Wrote {path}")


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------
def main():
    print("[REPORTER] Session reporter started.")
    fired: set[str] = set()   # keys: "{session_name}_{YYYY-MM-DD}"

    while True:
        now_et = datetime.now(ET)
        today  = now_et.date()

        for session in SESSIONS:
            close_et = _session_close_et(session, today)
            fire_key = f"{session['name']}_{close_et.date().isoformat()}"

            if fire_key in fired:
                continue

            # Trigger within 3 minutes AFTER the session close
            delta_sec = (now_et - close_et).total_seconds()
            if 0 <= delta_sec <= 180:
                all_trades = _load_json(TRADES_FILE) or []
                state      = _load_json(STATE_FILE)  or {}

                session_trades = _trades_for_session(all_trades, session, close_et)
                report = _build_report(session["name"], session_trades, state, close_et)
                path   = _report_path(session["name"], close_et.date())
                _write_report(report, path)
                fired.add(fire_key)

        time.sleep(30)


if __name__ == "__main__":
    main()
