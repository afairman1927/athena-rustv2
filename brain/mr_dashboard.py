"""
Mean-Reversion Screener Dashboard -- pretty terminal viewer, READ-ONLY.
========================================================================
Renders the screener's own output files as a live-refreshing Rich terminal
UI. Imports nothing from the screener module, opens no IB connection --
it only reads local JSON/JSONL files that mean_reversion_screener.py
already writes:

    _mean_reversion_state.json         full ranked snapshot (last full scan)
    _mean_reversion_live_state.json    per-poll live status (every watch tick)
    mean_reversion_triggers.jsonl      state-transition feed
    _vix_brain_state.json              regime / VIX header (if the brain runs)

Safe to run in a second terminal window alongside `--watch`; safe to run
even if the screener isn't running (shows "no data yet" instead of crashing).

Usage:
    python mr_dashboard.py                 # live view, refreshes every 5s
    python mr_dashboard.py --interval 10    # slower refresh
    python mr_dashboard.py --top 20         # more rows in the ranked table
    python mr_dashboard.py --once           # render one frame and exit
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
import zoneinfo

from rich.align import Align
from rich.box import ROUNDED, SIMPLE_HEAVY
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

ET = zoneinfo.ZoneInfo("America/New_York")

_HERE     = Path(__file__).resolve().parent
RUST_ROOT = _HERE.parent

SNAPSHOT_FILE = RUST_ROOT / "_mean_reversion_state.json"
LIVE_PULSE_FILE = RUST_ROOT / "_mean_reversion_live_state.json"
TRIGGER_FILE = RUST_ROOT / "mean_reversion_triggers.jsonl"
BRAIN_STATE  = RUST_ROOT / "_vix_brain_state.json"

STALE_AFTER_SEC = 15 * 60   # flag data as stale if untouched this long

# ---------------------------------------------------------------------------
# Session clock (mirrors session_reporter.py's session table, display-only)
# ---------------------------------------------------------------------------
SESSIONS = [
    ("TOKYO",     (19, 0),  (2, 30),  True),
    ("ABU_DHABI", (1, 0),   (5, 30),  False),
    ("LONDON",    (3, 0),   (12, 0),  False),
    ("NYC",       (9, 30),  (16, 15), False),
    ("LA",        (16, 15), (20, 15), False),
]

def current_sessions(now_et: datetime) -> list[str]:
    t = now_et.time()
    open_now = []
    for name, open_hm, close_hm, crosses in SESSIONS:
        o = open_hm
        c = close_hm
        if crosses:
            if t >= _tm(*o) or t < _tm(*c):
                open_now.append(name)
        else:
            if _tm(*o) <= t < _tm(*c):
                open_now.append(name)
    return open_now

def _tm(h, m):
    from datetime import time as dtime
    return dtime(h, m)


# ---------------------------------------------------------------------------
# Data loading (defensive -- dashboard must never crash on stale/missing data)
# ---------------------------------------------------------------------------
def load_json(path: Path) -> Optional[dict]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def load_recent_triggers(path: Path, n: int = 8) -> list[dict]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except Exception:
        return []
    out = []
    for line in reversed(lines):
        if len(out) >= n:
            break
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    return out


def age_str(iso_ts: Optional[str]) -> str:
    if not iso_ts:
        return "never"
    try:
        ts = datetime.fromisoformat(iso_ts)
    except Exception:
        return "?"
    delta = (datetime.now(timezone.utc) - ts).total_seconds()
    if delta < 0:
        delta = 0
    if delta < 60:
        return f"{int(delta)}s ago"
    if delta < 3600:
        return f"{int(delta // 60)}m ago"
    return f"{delta / 3600:.1f}h ago"


def is_stale(iso_ts: Optional[str]) -> bool:
    if not iso_ts:
        return True
    try:
        ts = datetime.fromisoformat(iso_ts)
    except Exception:
        return True
    return (datetime.now(timezone.utc) - ts).total_seconds() > STALE_AFTER_SEC


# ---------------------------------------------------------------------------
# Color helpers
# ---------------------------------------------------------------------------
def status_style(status: str) -> str:
    return {"TRIGGER": "bold black on bright_yellow",
            "STRETCHED": "bold yellow",
            "NEUTRAL": "dim"}.get(status, "white")

def side_style(side: str) -> str:
    return {"LONG": "bold green", "SHORT": "bold red"}.get(side, "white")

def net_style(v: float) -> str:
    if v > 0:
        return "bold green"
    if v < 0:
        return "red"
    return "dim"

def regime_style(regime: Optional[str]) -> str:
    if not regime:
        return "dim"
    r = regime.upper()
    if "RISK_ON" in r:
        return "bold green"
    if "RISK_OFF" in r or "CRISIS" in r or "BREAK" in r:
        return "bold red"
    return "yellow"


# ---------------------------------------------------------------------------
# Renderers
# ---------------------------------------------------------------------------
def render_header(snapshot: Optional[dict], pulse: Optional[dict], regime: dict) -> Panel:
    now_et = datetime.now(ET)
    sessions = current_sessions(now_et)
    session_str = ", ".join(sessions) if sessions else "closed"

    line1 = Text()
    line1.append(now_et.strftime("%Y-%m-%d %H:%M:%S ET"), style="bold cyan")
    line1.append("   Session: ")
    line1.append(session_str, style="bold magenta")
    line1.append("   Regime: ")
    reg = regime.get("regime") or "?"
    line1.append(str(reg), style=regime_style(reg))
    vix = regime.get("vix")
    if vix is not None:
        line1.append(f"   VIX {vix:.2f}", style="cyan")

    line2 = Text()
    if snapshot:
        universe = snapshot.get("symbol_count", 0)
        tradeable = sum(1 for s in snapshot.get("rankings", []) if s.get("tradeable"))
        scan_ts = snapshot.get("generated_at")
        line2.append(f"Universe: {universe}   Tradeable: {tradeable}   ")
        line2.append(f"Last full scan: {age_str(scan_ts)}",
                     style="dim" if not is_stale(scan_ts) else "red")
    else:
        line2.append("No scan snapshot yet -- waiting on first --watch cycle...",
                     style="yellow")

    if pulse:
        pulse_ts = pulse.get("ts")
        style = "dim" if not is_stale(pulse_ts) else "bold red"
        line2.append(f"   Live pulse: {age_str(pulse_ts)}", style=style)
        if is_stale(pulse_ts):
            line2.append("  [STALE -- is the screener still running?]", style="bold red")

    body = Group(Align.center(line1), Align.center(line2))
    return Panel(body, title="[bold]ATHENA · MEAN-REVERSION SCREENER[/bold]",
                title_align="center", border_style="cyan", box=ROUNDED)


def render_signals(pulse: Optional[dict]) -> Panel:
    symbols = (pulse or {}).get("symbols", [])
    live = [s for s in symbols if s.get("status") != "NEUTRAL"]
    if not live:
        body: object = Align.center(Text("No live stretches right now — market inside the bands.",
                                         style="dim italic"))
        return Panel(body, title="LIVE SIGNALS", border_style="dim", box=ROUNDED)

    live.sort(key=lambda s: abs(s.get("z_now", 0)), reverse=True)
    t = Table(box=SIMPLE_HEAVY, expand=True, show_edge=False, pad_edge=False)
    for col, justify in [("SYM", "left"), ("STATUS", "center"), ("SIDE", "center"),
                         ("Z", "right"), ("PRICE", "right"), ("TARGET", "right"),
                         ("MOVE%", "right"), ("NET%", "right"), ("BARS", "right"),
                         ("SRC", "center"), ("GO", "center")]:
        t.add_column(col, justify=justify, header_style="bold", no_wrap=True,
                    overflow="ellipsis")

    for s in live:
        no_go = s.get("no_go")
        go_text = Text("NO-GO", style="bold red") if no_go else Text("OK", style="bold green")
        t.add_row(
            Text(s["symbol"], style="bold"),
            Text(s["status"], style=status_style(s["status"])),
            Text(s.get("side", ""), style=side_style(s.get("side", ""))),
            f"{s.get('z_now', 0):+.2f}",
            f"{s.get('last_price', 0):.2f}",
            f"{s.get('target_price', 0):.2f}",
            f"{s.get('expected_move_pct', 0):+.2f}%",
            Text(f"{s.get('net_expected_move_pct', 0):+.2f}%",
                style=net_style(s.get('net_expected_move_pct', 0))),
            f"{s.get('expected_revert_bars', 0):.0f}",
            s.get("spread_source", ""),
            go_text,
        )
    return Panel(t, title=f"LIVE SIGNALS ({len(live)})", border_style="bright_yellow", box=ROUNDED)


def render_ranked_table(snapshot: Optional[dict], pulse: Optional[dict], top: int) -> Panel:
    if not snapshot:
        return Panel(Align.center(Text("No ranked data yet.", style="dim")),
                    title="RANKED UNIVERSE", border_style="dim", box=ROUNDED)

    rankings = [s for s in snapshot.get("rankings", []) if not s.get("error")]
    rankings.sort(key=lambda s: s.get("net_edge_per_year_pct", -999), reverse=True)

    live_by_sym = {s["symbol"]: s for s in (pulse or {}).get("symbols", [])}

    t = Table(box=SIMPLE_HEAVY, expand=True, show_edge=False, pad_edge=False,
             row_styles=["", "on grey11"])
    t.add_column("#", justify="right", no_wrap=True, width=3)
    t.add_column("SYM", justify="left", no_wrap=True, overflow="ellipsis", min_width=7)
    t.add_column("SECTOR", justify="left", no_wrap=True, overflow="ellipsis", max_width=16)
    for col, justify in [("FRQ/YR", "right"), ("HIT%", "right"), ("HL", "right"),
                         ("HURST", "right"), ("GROSS%", "right"), ("COST%", "right"),
                         ("SRC", "center"), ("NET/EV%", "right"), ("NET/YR%", "right"),
                         ("Z-NOW", "right"), ("STATUS", "center")]:
        t.add_column(col, justify=justify, header_style="bold cyan", no_wrap=True,
                    overflow="ellipsis")

    for i, s in enumerate(rankings[:top], 1):
        live = live_by_sym.get(s["symbol"])
        status = (live or s).get("status", "NEUTRAL")
        z_now = (live or s).get("z_now", 0.0)
        hl = s.get("half_life_bars", -1)
        hl_str = f"{hl:.1f}" if hl and hl > 0 else "-"
        trade_mark = "★ " if s.get("tradeable") else "  "
        t.add_row(
            str(i),
            Text(trade_mark + s["symbol"], style="bold" if s.get("tradeable") else ""),
            s.get("sector", ""),
            f"{s.get('freq_per_year', 0):.1f}",
            f"{s.get('hit_rate', 0) * 100:.0f}",
            hl_str,
            f"{s.get('hurst', 0):.2f}",
            f"{s.get('avg_gross_move_pct', 0):.2f}",
            f"{s.get('cost_round_trip_pct', 0):.3f}",
            s.get("spread_source", ""),
            Text(f"{s.get('net_edge_per_event_pct', 0):.2f}",
                style=net_style(s.get('net_edge_per_event_pct', 0))),
            Text(f"{s.get('net_edge_per_year_pct', 0):.1f}",
                style=net_style(s.get('net_edge_per_year_pct', 0))),
            f"{z_now:+.2f}",
            Text(status, style=status_style(status)),
        )
    subtitle = "★ = tradeable (liquid, ≥6 events, hit≥55%, net edge>0, half-life≤12d)"
    return Panel(Group(t, Align.center(Text(subtitle, style="dim italic"))),
                title=f"RANKED UNIVERSE  (top {min(top, len(rankings))} of {len(rankings)} by net $/yr)",
                border_style="cyan", box=ROUNDED)


def render_trigger_log(triggers: list[dict]) -> Panel:
    if not triggers:
        body: object = Align.center(Text("No transitions journaled yet.", style="dim"))
        return Panel(body, title="RECENT TRANSITIONS", border_style="dim", box=ROUNDED)
    t = Table(box=None, expand=True, show_header=False, pad_edge=False)
    t.add_column("age", justify="right", width=9)
    t.add_column("event", justify="left")
    for tr in triggers:
        age = age_str(tr.get("ts"))
        arrow = Text(f"{tr.get('symbol','?'):>5} ", style="bold")
        arrow.append(f"{tr.get('from','?')} → ", style="dim")
        arrow.append(f"{tr.get('to','?')} ", style=status_style(tr.get("to", "")))
        arrow.append(f"{tr.get('side','')} ", style=side_style(tr.get("side", "")))
        arrow.append(f"z={tr.get('z', 0):+.2f} net={tr.get('net_expected_move_pct', 0):+.2f}%",
                    style="dim")
        t.add_row(Text(age, style="dim"), arrow)
    return Panel(t, title="RECENT TRANSITIONS", border_style="dim cyan", box=ROUNDED)


def build_frame(top: int) -> Group:
    snapshot = load_json(SNAPSHOT_FILE)
    pulse = load_json(LIVE_PULSE_FILE)
    regime = (pulse or snapshot or {}).get("regime") or load_json(BRAIN_STATE) or {}
    triggers = load_recent_triggers(TRIGGER_FILE, 8)

    return Group(
        render_header(snapshot, pulse, regime),
        render_signals(pulse),
        render_ranked_table(snapshot, pulse, top),
        render_trigger_log(triggers),
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args():
    p = argparse.ArgumentParser(description="Read-only live viewer for the "
                                "mean-reversion screener's output files.")
    p.add_argument("--interval", type=float, default=5.0,
                   help="local re-read interval, seconds (default 5)")
    p.add_argument("--top", type=int, default=20)
    p.add_argument("--once", action="store_true", help="render one frame and exit")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    console = Console()

    if args.once:
        console.print(build_frame(args.top))
        return 0

    try:
        with Live(build_frame(args.top), console=console, refresh_per_second=2,
                 screen=True) as live:
            while True:
                time.sleep(max(args.interval, 1.0))
                live.update(build_frame(args.top))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
