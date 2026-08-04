#!/usr/bin/env python3
"""
Athena VIX Brain — Terminal Monitor
Reads brain.log + vix_trades.json and displays a live dashboard.
"""
import json, re, time
from datetime import datetime
from pathlib import Path

from rich.console import Console
from rich.table import Table
from rich.panel import Panel
from rich.columns import Columns
from rich.text import Text
from rich.live import Live
from rich.layout import Layout
from rich import box

BRAIN_LOG  = Path(__file__).resolve().parent / "brain.log"  # RUSTv2: relative to this file
TRADES_LOG = Path(__file__).resolve().parents[1] / "vix_trades.json"  # RUSTv2: RUSTv2 root (isolated from RUSTv1)
REFRESH    = 3
TODAY      = datetime.now().strftime("%Y-%m-%d")

# ─── Parsers ──────────────────────────────────────────────────────────────────

def parse_log():
    try:
        text = BRAIN_LOG.read_text(encoding="utf-8")
    except Exception:
        return {}
    # Split on separator lines, grab last meaningful block
    blocks = re.split(r"={60,}", text)
    last = next((b for b in reversed(blocks) if "VIX spot" in b), "")
    if not last:
        return {}

    def g(pat, grp=1, cast=str):
        m = re.search(pat, last)
        return cast(m.group(grp)) if m else None

    return {
        "time":        g(r"VIX Range-Box Mean Reversion -- (\S+)"),
        "regime":      g(r"Regime:\s+(\S+)"),
        "bb_std":      g(r"BB_STD:\s+([\d.]+)"),
        "vix":         g(r"VIX spot:\s+([\d.]+)", cast=float),
        "zscore":      g(r"VIX spot:.*?z=([+-][\d.]+)", cast=float),
        "upper":       g(r"Box upper:\s+([\d.]+)", cast=float),
        "mean":        g(r"Box mean:\s+([\d.]+)", cast=float),
        "lower":       g(r"Box lower:\s+([\d.]+)", cast=float),
        "state":       g(r"State:\s+\[(.+?)\]"),
        "vvix":        g(r"VVIX:\s+([\d.]+)", cast=float),
        "slope":       g(r"Slope:\s+([+-][\d.]+)", cast=float),
        "slope_lbl":   g(r"Slope:\s+[+-][\d.]+\s+\[(.+?)\]"),
        "buf_cur":     g(r"Buffer:\s+(\d+)", cast=int),
        "buf_max":     g(r"Buffer:\s+\d+/(\d+)", cast=int),
        "rt_total":    g(r"WATCH-MODE session: (\d+) round-trips", cast=int),
        "rt_wins":     g(r"round-trips, (\d+) would-have-won", cast=int),
        "open_pos":    re.findall(r"(PUT|CALL)\s+\S+\s+@\s+[\d.]+[^\n]+", last),
        "trend_watch": g(r"Trend watch:\s+([\d.]+m / \d+m.*)"),
    }

def load_trades():
    try:
        trades = json.loads(TRADES_LOG.read_text())
        return [t for t in trades if t.get("entry_timestamp", "").startswith(TODAY)]
    except Exception:
        return []

# ─── Rendering ────────────────────────────────────────────────────────────────

def band_bar(vix, lower, mean, upper, w=38):
    if upper == lower:
        return Text("?" * w, style="dim")
    span = upper - lower
    bar = ["-"] * w
    mi = max(0, min(w - 1, int((mean  - lower) / span * (w - 1))))
    vi = max(0, min(w - 1, int((vix   - lower) / span * (w - 1))))
    bar[mi] = "│"
    marker_style = "bold red" if abs((vix - mean) / (upper - lower) * 2) >= 2 else "bold yellow"
    bar[vi] = "●"
    txt = Text()
    txt.append(f"{lower:.2f} [", style="dim")
    for i, ch in enumerate(bar):
        if i == vi:
            txt.append(ch, style=marker_style)
        elif i == mi:
            txt.append(ch, style="dim white")
        else:
            txt.append(ch, style="dim")
    txt.append(f"] {upper:.2f}", style="dim")
    return txt

def state_style(state):
    if state is None: return "dim"
    if "BREAK" in state: return "bold yellow"
    if "TRENDING" in state.upper(): return "bold red"
    if "zone" in state: return "cyan"
    if "warming" in state: return "dim"
    return "green"

def build_display(d, trades):
    # ── Header / VIX state panel ─────────────────────────────────────────────
    vix    = d.get("vix") or 0
    z      = d.get("zscore") or 0
    upper  = d.get("upper") or 0
    mean   = d.get("mean")  or 0
    lower  = d.get("lower") or 0
    state  = d.get("state") or "unknown"
    regime = d.get("regime") or "?"
    bb_std = d.get("bb_std") or "?"
    vvix   = d.get("vvix")   or 0
    s_lbl  = d.get("slope_lbl") or "?"
    buf_c  = d.get("buf_cur") or 0
    buf_m  = d.get("buf_max") or 60
    tick   = d.get("time")   or "–"
    trend_w = d.get("trend_watch")

    z_style = "bold red" if abs(z) >= 2.0 else "yellow" if abs(z) >= 1.0 else "green"
    slope_style = "bold red" if "TREND" in s_lbl.upper() else "green"
    buf_style = "green" if buf_c >= buf_m else "yellow"

    vix_text = Text()
    vix_text.append(f"  VIX  ", style="bold white")
    vix_text.append(f"{vix:.2f}", style="bold cyan")
    vix_text.append(f"   z = ", style="dim")
    vix_text.append(f"{z:+.2f}", style=z_style)
    vix_text.append(f"   Regime: ", style="dim")
    vix_text.append(f"{regime}", style="bold magenta")
    vix_text.append(f"   BB: {bb_std}σ\n", style="dim")

    bar_line = Text("  ")
    bar_line.append_text(band_bar(vix, lower, mean, upper))
    bar_line.append("\n")

    state_line = Text()
    state_line.append(f"  State:  ", style="dim")
    state_line.append(f"{state}\n", style=state_style(state))

    if trend_w:
        state_line.append(f"  ⏳ Trend watch: {trend_w}\n", style="yellow")

    meta_line = Text()
    meta_line.append(f"  VVIX: ", style="dim")
    meta_line.append(f"{vvix:.1f}", style="white")
    meta_line.append(f"   Slope: ", style="dim")
    meta_line.append(f"{s_lbl}", style=slope_style)
    meta_line.append(f"   Buffer: ", style="dim")
    meta_line.append(f"{buf_c}/{buf_m}", style=buf_style)
    meta_line.append("  ✓ LIVE" if buf_c >= buf_m else "  warming", style=buf_style)
    meta_line.append(f"   Tick: {tick}\n", style="dim")

    body = Text()
    body.append_text(vix_text)
    body.append_text(bar_line)
    body.append_text(state_line)
    body.append_text(meta_line)

    # Open positions
    open_pos = d.get("open_pos") or []
    if open_pos:
        body.append("\n  OPEN POSITION\n", style="bold yellow")
        for p in open_pos:
            body.append(f"  {p}\n", style="yellow")

    vix_panel = Panel(body, title="[bold cyan]ATHENA VIX BRAIN — WATCH MODE[/]",
                      border_style="cyan", box=box.DOUBLE_EDGE)

    # ── Session stats ────────────────────────────────────────────────────────
    total   = d.get("rt_total") or len(trades)
    wins    = d.get("rt_wins")  or sum(1 for t in trades if t.get("premium_pnl", 0) > 0)
    losses  = sum(1 for t in trades if t.get("premium_pnl", 0) < 0)
    total_pnl = sum(t.get("premium_pnl", 0) for t in trades)
    wr = (wins / total * 100) if total else 0

    stats = Text()
    stats.append(f"  Trades: ", style="dim"); stats.append(f"{total}   ", style="bold white")
    stats.append(f"Wins: ", style="dim");    stats.append(f"{wins}  ", style="bold green")
    stats.append(f"Losses: ", style="dim");  stats.append(f"{losses}   ", style="bold red")
    stats.append(f"Win Rate: ", style="dim"); stats.append(f"{wr:.0f}%   ", style="bold green" if wr >= 50 else "bold red")
    stats.append(f"Session P&L: ", style="dim")
    stats.append(f"${total_pnl:+.2f}", style="bold green" if total_pnl >= 0 else "bold red")
    stats.append("\n")

    stats_panel = Panel(stats, title="[bold white]SESSION[/]",
                        border_style="white", box=box.SIMPLE_HEAVY)

    # ── Trade log ────────────────────────────────────────────────────────────
    tbl = Table(box=box.SIMPLE_HEAVY, show_header=True, header_style="bold white",
                expand=True, padding=(0, 1))
    tbl.add_column("Time",   style="dim",         width=6)
    tbl.add_column("Side",                         width=5)
    tbl.add_column("Strike",                       width=7)
    tbl.add_column("Entry VIX", style="dim",       width=10)
    tbl.add_column("Exit VIX",  style="dim",       width=9)
    tbl.add_column("Entry $",   style="dim",       width=8)
    tbl.add_column("Exit $",    style="dim",       width=7)
    tbl.add_column("P&L",                          width=8)
    tbl.add_column("Held",      style="dim",       width=6)
    tbl.add_column("Result",                       width=4)

    for tr in trades[-10:]:
        ts   = tr.get("entry_timestamp", "")
        t_str = ts[11:16] if len(ts) > 15 else "?"
        side  = tr.get("side", "?")
        strike= str(tr.get("strike", "?"))
        ev    = tr.get("entry_vix", 0)
        xv    = tr.get("exit_vix", ev)
        ep    = tr.get("entry_premium", 0)
        xp    = tr.get("exit_premium", ep)
        pnl   = tr.get("premium_pnl", 0)
        held  = tr.get("held_min", 0)
        win   = pnl > 0
        pnl_s = "bold green" if pnl > 0 else ("bold red" if pnl < 0 else "dim")
        side_s = "red" if side == "PUT" else "green"
        result = "[green]WIN[/]" if win else ("[red]LOSS[/]" if pnl < 0 else "[dim]EVEN[/]")
        tbl.add_row(
            t_str,
            f"[{side_s}]{side}[/{side_s}]",
            strike,
            f"{ev:.2f}",
            f"{xv:.2f}",
            f"${ep:.2f}",
            f"${xp:.2f}",
            f"[{pnl_s}]${pnl:+.2f}[/{pnl_s}]",
            f"{held:.1f}m",
            result,
        )

    trade_panel = Panel(tbl, title="[bold white]TRADES TODAY[/]",
                        border_style="white", box=box.SIMPLE_HEAVY)

    # ── Footer ────────────────────────────────────────────────────────────────
    now = datetime.now().strftime("%H:%M:%S")
    footer = Text(f"  Refreshing every {REFRESH}s   |   Last log tick: {tick}   |   Wall clock: {now}   |   Ctrl+C to exit",
                  style="dim")

    from rich.console import Group
    return Group(vix_panel, stats_panel, trade_panel, footer)

# ─── Main ─────────────────────────────────────────────────────────────────────

def main():
    console = Console()
    console.clear()
    with Live(console=console, refresh_per_second=1, screen=True) as live:
        try:
            while True:
                d = parse_log()
                trades = load_trades()
                live.update(build_display(d, trades))
                time.sleep(REFRESH)
        except KeyboardInterrupt:
            pass
    console.print("\n[dim]Monitor stopped.[/dim]")

if __name__ == "__main__":
    main()
