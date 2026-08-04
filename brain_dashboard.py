"""
Athena VIX Brain - Terminal Dashboard
=====================================
Single-window, color-coded live view of the brain state.

Reads:  _vix_brain_state.json    (header card, alarms)
        _vix_bb_history.json     (BB chart)

Refresh: 2 seconds. Ctrl-C to quit.

Color-coded ANSI output, ASCII Bollinger chart, loud red banners for any
regime_break / stale_feed / disconnect / stale-state-file condition.

Usage:  python brain_dashboard.py
        or double-click START_DASHBOARD_TUI.bat
"""
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

# ANSI color codes -----------------------------------------------------------
RESET   = "\x1b[0m"
BOLD    = "\x1b[1m"
DIM     = "\x1b[2m"
INVERT  = "\x1b[7m"
RED     = "\x1b[31m"
GREEN   = "\x1b[32m"
YELLOW  = "\x1b[33m"
BLUE    = "\x1b[34m"
MAGENTA = "\x1b[35m"
CYAN    = "\x1b[36m"
WHITE   = "\x1b[37m"
BRIGHT_RED    = "\x1b[91m"
BRIGHT_GREEN  = "\x1b[92m"
BRIGHT_YELLOW = "\x1b[93m"
BRIGHT_CYAN   = "\x1b[96m"
BG_RED    = "\x1b[41m"
BG_YELLOW = "\x1b[43m"
BG_GREEN  = "\x1b[42m"

CLEAR   = "\x1b[2J\x1b[H"
HIDE_C  = "\x1b[?25l"
SHOW_C  = "\x1b[?25h"

# --- ANSI-aware sizing helpers ---------------------------------------------
# Color codes make len(line) lie about how wide a line actually is on screen.
# These let the fit logic count *visible* width so nothing wraps or overflows.
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")


def visible_len(s):
    """Length of a string ignoring ANSI color/escape codes."""
    return len(_ANSI_RE.sub("", s))


def clip_visible(s, width):
    """Truncate a possibly ANSI-colored string to `width` VISIBLE characters.

    Guarantees the returned line occupies at most `width` columns, so a single
    logical line never wraps into two terminal rows (which would break the
    vertical fit math). Color codes are preserved and a RESET is appended.
    """
    if width <= 0:
        return RESET
    if visible_len(s) <= width:
        return s
    out = []
    count = 0
    i = 0
    n = len(s)
    while i < n and count < width:
        m = _ANSI_RE.match(s, i)
        if m:
            out.append(m.group())
            i = m.end()
        else:
            out.append(s[i])
            count += 1
            i += 1
    out.append(RESET)
    return "".join(out)


def enable_ansi_on_windows():
    """Make Windows 10+ cmd / Terminal handle ANSI escapes."""
    if os.name != "nt":
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        # ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
        for handle_id in (-11, -12):  # STDOUT, STDERR
            h = kernel32.GetStdHandle(handle_id)
            mode = ctypes.c_uint32()
            if kernel32.GetConsoleMode(h, ctypes.byref(mode)):
                kernel32.SetConsoleMode(h, mode.value | 0x0004)
    except Exception:
        pass


def load_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f), None
    except FileNotFoundError:
        return None, "missing"
    except Exception as e:
        return None, str(e)


def get_terminal_size():
    try:
        s = os.get_terminal_size()
        return s.columns, s.lines
    except Exception:
        return 120, 36


def color_for_z(z):
    """Color a z-score based on magnitude."""
    if z is None:
        return DIM
    a = abs(z)
    if a >= 2.0:
        return BRIGHT_RED + BOLD
    if a >= 1.5:
        return BRIGHT_YELLOW + BOLD
    if a >= 0.5:
        return YELLOW
    return GREEN


def fmt_age(seconds):
    if seconds is None:
        return "  -  "
    if seconds < 60:
        return f"{seconds:4.0f}s"
    if seconds < 3600:
        return f"{seconds/60:4.1f}m"
    return f"{seconds/3600:4.1f}h"


def current_session():
    """Return (session_name, is_trading_session_active).

    RTH = Regular Trading Hours, 9:30 AM - 4:00 PM ET, Mon-Fri (US markets)
    GTH = Global/Extended Trading Hours: 4:00 PM - 9:30 AM ET on trading-day nights
          PLUS Sunday evening through Friday close.
    OFF = Weekend overnight (Fri 4 PM ET -> Sun 6 PM ET) or US market holiday.

    Returns one of: ("RTH", True), ("GTH", True), ("CLOSED", False).
    """
    try:
        from zoneinfo import ZoneInfo
        ET = ZoneInfo("America/New_York")
    except Exception:
        ET = None
    now = datetime.now(ET) if ET else datetime.now()
    wd = now.weekday()  # Mon=0 Sun=6
    hm = now.hour * 60 + now.minute

    RTH_OPEN  = 9 * 60 + 30   # 9:30
    RTH_CLOSE = 16 * 60       # 16:00
    GTH_RESUME_SUN = 18 * 60  # Sunday 18:00 ET = futures open

    # Weekend OFF window: Friday 16:00 -> Sunday 18:00
    if wd == 5:  # Saturday - always closed
        return ("CLOSED", False)
    if wd == 6:  # Sunday
        return ("GTH", True) if hm >= GTH_RESUME_SUN else ("CLOSED", False)
    if wd == 4 and hm >= RTH_CLOSE:  # Friday after 4 PM = closed for the weekend
        return ("CLOSED", False)

    # Mon-Fri (or Sunday eve) trading day
    if RTH_OPEN <= hm < RTH_CLOSE:
        return ("RTH", True)
    return ("GTH", True)


def alarm_banner(state, state_file_age, term_width):
    """Return a banner string for the most severe condition, or empty if OK.

    Session-aware: when no trading session is active (weekend / US holiday),
    'process down' conditions are downgraded to INFO instead of CRITICAL.
    A brain doesn't NEED to be running at 2 AM Sunday.
    """
    session_name, session_active = current_session()
    alarms = []

    # Promotion rule: process/connection issues = CRIT during a session,
    # downgraded to INFO when no session is active.
    process_severity = "CRIT" if session_active else "INFO"

    if state is None:
        alarms.append((process_severity, f"Brain state file MISSING (session={session_name})"))
    else:
        # State file age - brain heartbeat
        if state_file_age is not None and state_file_age > 300:
            alarms.append((process_severity, f"State file {fmt_age(state_file_age).strip()} stale - brain may be dead (session={session_name})"))

        if state.get("connected") is False:
            alarms.append((process_severity, f"IB Gateway DISCONNECTED (session={session_name})"))

        # REGIME_BREAK is always serious - tape says something is wrong
        if state.get("regime_break"):
            reason = state.get("regime_break_reason", "unknown")
            alarms.append(("CRIT", f"REGIME_BREAK: {reason}"))

        # Stale feed - only meaningful during trading
        if state.get("stale_feed") and session_active:
            alarms.append(("WARN", f"Stale VIX feed - ticker not moving (session={session_name})"))

        age = state.get("last_tick_age_sec")
        if age and age > 600 and session_active:
            alarms.append(("WARN", f"Last VIX tick {fmt_age(age).strip()} ago (session={session_name})"))

    if not alarms:
        if session_active:
            msg = f"  ALL CLEAR - {session_name} session, brain healthy, feed live  "
        else:
            msg = f"  IDLE - no active trading session ({session_name})  "
        pad = " " * max(0, (term_width - len(msg)) // 2)
        bg = BG_GREEN if session_active else BG_YELLOW
        return bg + BOLD + WHITE + pad + msg + pad + RESET

    lines = []
    for severity, msg in alarms:
        if severity == "CRIT":
            bg = BG_RED
            prefix = "  !! CRIT !!  "
        elif severity == "WARN":
            bg = BG_YELLOW
            prefix = "  !! WARN !!  "
        else:  # INFO - downgraded condition (e.g., brain down outside session)
            bg = ""  # no background
            prefix = "  [info]  "
        if bg:
            line = bg + BOLD + WHITE + prefix + msg + "  " + RESET
            lines.append(line.ljust(term_width + len(bg) + len(BOLD) + len(WHITE) + len(RESET)))
        else:
            lines.append(DIM + prefix + msg + RESET)
    return "\n".join(lines)


def draw_bb_chart(history, state, width, height):
    """Render an ASCII Bollinger band chart.
    Plots VIX line, upper band, lower band, mean over the recent history window.
    Bands draw as soon as any sample has mean>0. Each VIX dot is color-coded
    by its instantaneous z-score so entry-zone proximity is visually obvious.
    """
    if not history or len(history) < 2:
        return [DIM + "  (waiting for BB history - need at least 2 samples)" + RESET]

    # Take the last `width-12` samples (leave room for y-axis labels)
    plot_width = max(20, width - 14)
    pts = history[-plot_width:]
    n = len(pts)

    vix    = [p.get("vix", 0)   for p in pts]
    upper  = [p.get("upper", 0) for p in pts]
    lower  = [p.get("lower", 0) for p in pts]
    mean   = [p.get("mean", 0)  for p in pts]
    # Per-sample z (vix - mean) / ((upper-mean) / std_mult)  --- but std_mult isn't
    # in history. Simpler: compute z directly from the snapshot stdev when present
    # in state, else fall back to (vix - mean) / max(0.01, (upper-mean)).
    zs = []
    for p in pts:
        v = p.get("vix", 0)
        m = p.get("mean", 0)
        u = p.get("upper", 0)
        if m <= 0 or u <= m:
            zs.append(None); continue
        # band width above mean = std_mult * stdev. So std = (u-m)/std_mult.
        # We don't have std_mult per sample. Approximate z = (v-m)/((u-m)/2)
        # because at the band edge |z| = std_mult, and a 2.0 default is sensible.
        half_band = (u - m) / 2.0
        if half_band <= 0:
            zs.append(None)
        else:
            zs.append((v - m) / half_band)

    # Determine y-range from all non-zero series
    all_vals = []
    for series in (vix, upper, lower, mean):
        all_vals += [v for v in series if v and v > 0]
    if not all_vals:
        return [DIM + "  (no valid data yet)" + RESET]

    lo = min(all_vals) - 0.15
    hi = max(all_vals) + 0.15
    if hi - lo < 0.1:
        hi = lo + 0.1
    span = hi - lo

    plot_height = max(8, height - 2)

    # Build a 2D char grid initialized to blanks
    # Each cell stores (char, color)
    grid = [[(" ", "") for _ in range(plot_width)] for _ in range(plot_height)]

    def y_for(v):
        if not v or v <= 0:
            return None
        norm = (v - lo) / span
        row = int((1.0 - norm) * (plot_height - 1))
        return max(0, min(plot_height - 1, row))

    # Plot mean (dim grey, dotted line .)
    for x, v in enumerate(mean):
        y = y_for(v)
        if y is not None:
            grid[y][x] = (".", DIM)

    # Plot upper band (red dash)
    for x, v in enumerate(upper):
        y = y_for(v)
        if y is not None:
            grid[y][x] = ("-", BRIGHT_RED)

    # Plot lower band (cyan dash)
    for x, v in enumerate(lower):
        y = y_for(v)
        if y is not None:
            grid[y][x] = ("-", BRIGHT_CYAN)

    # Plot VIX with per-sample z-colored dot - drawn last so on top
    for x, v in enumerate(vix):
        y = y_for(v)
        if y is not None:
            z = zs[x]
            if z is None:
                color = BRIGHT_GREEN + BOLD
                ch = "*"
            else:
                a = abs(z)
                if a >= 2.0:
                    color = BRIGHT_RED + BOLD
                    ch = "X"   # entry trigger zone
                elif a >= 1.5:
                    color = BRIGHT_YELLOW + BOLD
                    ch = "o"
                elif a >= 0.5:
                    color = YELLOW
                    ch = "*"
                else:
                    color = BRIGHT_GREEN + BOLD
                    ch = "*"
            grid[y][x] = (ch, color)

    # Render rows with y-axis labels
    lines = []
    for ri, row in enumerate(grid):
        # Show price label only on first, middle, last row
        if ri == 0:
            label = f"{hi:7.2f}"
        elif ri == plot_height - 1:
            label = f"{lo:7.2f}"
        elif ri == plot_height // 2:
            label = f"{(lo+hi)/2:7.2f}"
        else:
            label = "       "
        line = DIM + label + " |" + RESET
        for ch, color in row:
            if color:
                line += color + ch + RESET
            else:
                line += ch
        lines.append(line)

    # Bottom axis
    axis = DIM + "        +" + "-" * plot_width + RESET
    lines.append(axis)
    legend = (
        DIM + "         "
        + BRIGHT_GREEN + BOLD + "* " + RESET + DIM + "calm  " + RESET
        + YELLOW + "* " + RESET + DIM + "warm  " + RESET
        + BRIGHT_YELLOW + BOLD + "o " + RESET + DIM + "hot  " + RESET
        + BRIGHT_RED + BOLD + "X " + RESET + DIM + "TRIGGER  " + RESET
        + BRIGHT_RED + "- upper  " + RESET
        + BRIGHT_CYAN + "- lower  " + RESET
        + DIM + ". mean  " + RESET
        + DIM + f"  ({n} samples, oldest left)" + RESET
    )
    lines.append(legend)
    return lines


def draw_header(state, state_file_age, history_count, term_width):
    """Top card: VIX, SPY, VVIX, z-score, BB, regime, buffer, etc."""
    if state is None:
        return DIM + "  (waiting for brain to write state file...)" + RESET

    vix = state.get("vix")
    mean = state.get("vix_mean")
    upper = state.get("bb_upper")
    lower = state.get("bb_lower")
    z = state.get("z_score")
    std = state.get("vix_stdev")
    spy = state.get("spy")
    vvix = state.get("vvix")
    vx_front = state.get("vx_front")
    regime = state.get("regime", "?")
    intl = state.get("intl_regime", "?")
    box_state = state.get("box_state", "?")
    buffer_fill = state.get("buffer_fill", 0)
    buffer_cap = state.get("buffer_cap", 60)
    connected = state.get("connected", False)
    trading = state.get("trading_enabled", False)
    daily_pnl = state.get("daily_pnl", 0.0)
    session_trades = state.get("session_trades", 0)
    session_wins = state.get("session_wins", 0)
    last_tick_age = state.get("last_tick_age_sec")

    z_col = color_for_z(z)
    conn_col = BRIGHT_GREEN + BOLD if connected else BRIGHT_RED + BOLD
    conn_txt = "CONNECTED" if connected else "DISCONNECTED"
    trade_col = BRIGHT_RED + BOLD if trading else DIM
    trade_txt = "LIVE TRADING" if trading else "WATCH MODE"
    pnl_col = BRIGHT_GREEN if daily_pnl > 0 else (BRIGHT_RED if daily_pnl < 0 else DIM)

    box_col = {
        "above_upper": BRIGHT_RED + BOLD,
        "upper_zone":  YELLOW,
        "mid":         DIM,
        "lower_zone":  CYAN,
        "below_lower": BRIGHT_CYAN + BOLD,
        "no_data":     DIM,
        "warming up":  DIM,
    }.get(box_state, "")

    bar_filled = int(buffer_fill / max(buffer_cap, 1) * 30)
    bar = (BRIGHT_GREEN + "#" * bar_filled + RESET + DIM + "-" * (30 - bar_filled) + RESET)

    def fmt(v, w=7, d=2):
        return "  -  ".ljust(w) if v is None else f"{v:{w}.{d}f}"

    lines = []
    lines.append(
        BOLD + "ATHENA VIX BRAIN" + RESET + "   "
        + conn_col + conn_txt + RESET + "  "
        + trade_col + trade_txt + RESET + "   "
        + DIM + datetime.now().strftime("%H:%M:%S") + RESET
        + "   " + DIM + f"state {fmt_age(state_file_age)}" + RESET
        + "   " + DIM + f"tick {fmt_age(last_tick_age)}" + RESET
    )
    lines.append(DIM + "-" * term_width + RESET)
    lines.append(
        "  " + BOLD + "VIX  " + RESET + BRIGHT_GREEN + BOLD + fmt(vix) + RESET
        + "   " + DIM + "mean " + RESET + fmt(mean)
        + "   " + DIM + "std  " + RESET + fmt(std, 6, 3)
        + "   " + BOLD + "z  " + RESET + z_col + (f"{z:+6.2f}" if z is not None else "  -   ") + RESET
        + "   " + DIM + "box " + RESET + box_col + f"{box_state:12s}" + RESET
    )
    lines.append(
        "  " + DIM + "upper" + RESET + " " + BRIGHT_RED + fmt(upper) + RESET
        + "   " + DIM + "lower" + RESET + " " + BRIGHT_CYAN + fmt(lower) + RESET
        + "      " + DIM + "VVIX " + RESET + fmt(vvix)
        + "   " + DIM + "VX1  " + RESET + fmt(vx_front)
        + "   " + DIM + "SPY  " + RESET + fmt(spy)
    )
    lines.append(
        "  " + DIM + "regime " + RESET + BOLD + f"{regime:15s}" + RESET
        + DIM + "intl " + RESET + f"{intl:18s}"
        + DIM + "buffer " + RESET + bar + DIM + f" {buffer_fill}/{buffer_cap}" + RESET
        + f"  ({history_count} hist)"
    )
    lines.append(
        "  " + DIM + "session: " + RESET
        + f"{session_trades} trades  {session_wins} wins   "
        + DIM + "P&L $" + RESET + pnl_col + f"{daily_pnl:+7.2f}" + RESET
    )
    return "\n".join(lines)


def _mode_badge(mode):
    """LIVE = real orders routed to sniper (loud). WATCH = would-enter only."""
    if mode == "LIVE":
        return BRIGHT_RED + BOLD + "[LIVE]" + RESET
    return BRIGHT_YELLOW + "[WATCH]" + RESET


def draw_positions(state):
    """Three separated books, each tagged LIVE or WATCH:
       VIX Mean-Reversion  |  Equity Mean-Reversion  |  VIX Trend-Following."""
    state = state or {}
    bm = state.get("books_mode", {})
    default_mode = "LIVE" if state.get("trading_enabled") else "WATCH"
    out = []

    # ── VIX Mean-Reversion (the proven book) ──────────────────────────────────
    vm = state.get("positions", [])
    out.append(BOLD + CYAN + "  VIX Mean-Reversion  " + RESET + _mode_badge(bm.get("VIX-MR", default_mode)))
    if not vm:
        out.append(DIM + "    (no open positions)" + RESET)
    else:
        out.append(DIM + "    Side  Strike  Expiry    EntryVIX  EntryZ  HeldMin  PnL_VIX" + RESET)
        for p in vm:
            pnl = p.get("pnl_vix", 0)
            c = BRIGHT_GREEN if pnl > 0 else (BRIGHT_RED if pnl < 0 else "")
            out.append(
                f"    {p.get('side','?'):4s}  {p.get('strike',0):6.1f}  {p.get('expiry','-'):8s}  "
                f"{p.get('entry_vix',0):7.2f}   {p.get('entry_zscore',0):+5.2f}  {p.get('held_min',0):6.1f}  "
                + c + f"{pnl:+6.2f}" + RESET)

    # ── Equity Mean-Reversion (scanner) ───────────────────────────────────────
    eq = state.get("equity_positions", [])
    out.append("")
    out.append(BOLD + CYAN + "  Equity Mean-Reversion  " + RESET + _mode_badge(bm.get("EQUITY", "WATCH")))
    if not eq:
        out.append(DIM + "    (no open positions)" + RESET)
    else:
        out.append(DIM + "    Symbol  Qty  Entry   Cur     EntryZ  CurZ    HeldMin  PnL$" + RESET)
        for p in eq:
            pnl = p.get("pnl_usd", 0)
            c = BRIGHT_GREEN if pnl > 0 else (BRIGHT_RED if pnl < 0 else "")
            cz = p.get("cur_z")
            czs = f"{cz:+5.2f}" if cz is not None else "  -- "
            out.append(
                f"    {p.get('symbol','?'):6s}  {p.get('qty',0):3d}  {p.get('entry_price',0):6.2f}  "
                f"{p.get('cur_price',0):6.2f}  {p.get('entry_z',0):+5.2f}  {czs}  {p.get('held_min',0):6.1f}  "
                + c + f"{pnl:+7.2f}" + RESET)

    # ── VIX Trend-Following (scanner) ─────────────────────────────────────────
    vt = state.get("vix_trend_positions", [])
    out.append("")
    out.append(BOLD + CYAN + "  VIX Trend-Following  " + RESET + _mode_badge(bm.get("VIX-TREND", "WATCH")))
    if not vt:
        out.append(DIM + "    (no open positions)" + RESET)
    else:
        out.append(DIM + "    Side  Strike  Expiry    EntryVIX  CurVIX  FavPts  PeakFav  HeldMin" + RESET)
        for p in vt:
            fav = p.get("favorable_pts", 0)
            c = BRIGHT_GREEN if fav > 0 else (BRIGHT_RED if fav < 0 else "")
            out.append(
                f"    {p.get('side','?'):4s}  {p.get('strike',0):6.1f}  {p.get('expiry','-'):8s}  "
                f"{p.get('entry_vix',0):7.2f}   {p.get('cur_vix',0):6.2f}  "
                + c + f"{fav:+6.2f}" + RESET
                + f"  {p.get('peak_favorable',0):6.2f}  {p.get('held_min',0):6.1f}")
    return out


def pick_state_file(here):
    """Choose RTH or GTH state file based on current session + file freshness.
    Returns (state_path, history_path, source_label).
    """
    rth_state = here / "_vix_brain_state.json"
    gth_state = here / "_vix_overnight_state.json"
    history   = here / "_vix_bb_history.json"

    session_name, _ = current_session()
    rth_age = (time.time() - rth_state.stat().st_mtime) if rth_state.exists() else float("inf")
    gth_age = (time.time() - gth_state.stat().st_mtime) if gth_state.exists() else float("inf")

    # Prefer the brain that matches the current session AND has a fresh
    # state file (< 5 min). Fall back to whichever is freshest.
    if session_name == "RTH" and rth_age < 300:
        return rth_state, history, "RTH brain"
    if session_name == "GTH" and gth_age < 300:
        return gth_state, history, "GTH brain"
    # CLOSED / off-hours: show whichever is freshest
    if rth_age <= gth_age:
        return rth_state, history, "RTH brain (most recent)"
    return gth_state, history, "GTH brain (most recent)"


def load_journal(here, max_trades=20):
    """Load recent trades from vix_trades.json."""
    path = here / "vix_trades.json"
    trades, err = load_json(path)
    if not trades or not isinstance(trades, list):
        return [], err
    return trades[-max_trades:], None


def draw_journal(trades, term_width):
    """Compact trade journal: recent trades table + summary."""
    from datetime import date as _date
    today_str = _date.today().isoformat()

    if not trades:
        return [DIM + "  (no trades in journal yet)" + RESET]

    out = []
    col_w = min(term_width - 4, 108)

    # Column header
    out.append(
        DIM + BOLD
        + f"  {'Time':5s}  {'Side':4s}  {'Strk':5s}  "
        + f"{'EntVIX':6s}  {'ExVIX':5s}  {'  Z':5s}  "
        + f"{'Held':5s}  {'PnL':>6s}  {'Regime':14s}  Reason"
        + RESET
    )
    out.append(DIM + "  " + "─" * col_w + RESET)

    today_trades = [t for t in trades if t.get("timestamp", "").startswith(today_str)]
    all_wins  = sum(1 for t in trades if t.get("pnl_vix", 0) > 0)
    total_pnl = sum(t.get("pnl_vix", 0) for t in trades)
    today_pnl = sum(t.get("pnl_vix", 0) for t in today_trades)

    for t in reversed(trades):  # newest first
        ts       = t.get("timestamp", "")
        is_today = ts.startswith(today_str)
        time_part = ts[11:16] if len(ts) >= 16 else "??:??"

        side   = t.get("side", "?")
        strike = t.get("strike", 0)
        ev     = t.get("entry_vix", 0)
        xv     = t.get("exit_vix", 0)
        z      = t.get("entry_zscore", 0)
        held   = t.get("held_min", 0)
        pnl    = t.get("pnl_vix", 0)
        regime = (t.get("entry_regime") or "?")[:14]
        reason = (t.get("reason") or "")[:32]

        side_col = BRIGHT_RED + BOLD if side == "PUT" else BRIGHT_CYAN + BOLD
        pnl_col  = BRIGHT_GREEN if pnl > 0 else (BRIGHT_RED if pnl < 0 else DIM)
        row_dim  = "" if is_today else DIM
        marker   = BRIGHT_YELLOW + BOLD + ">" + RESET if is_today else " "

        row = (
            f"  {marker}"
            + row_dim + f"{time_part:5s}  " + RESET
            + side_col + f"{side:4s}" + RESET
            + row_dim + f"  {strike:5.1f}  {ev:6.2f}  {xv:5.2f}  {z:+5.2f}  {held:5.1f}  " + RESET
            + pnl_col + f"{pnl:+6.2f}" + RESET
            + DIM + f"  {regime:14s}  {reason}" + RESET
        )
        out.append(row)

    # Summary footer
    n        = len(trades)
    win_rate = all_wins / n * 100 if n > 0 else 0
    p_col    = BRIGHT_GREEN if total_pnl > 0 else (BRIGHT_RED if total_pnl < 0 else DIM)
    t_col    = BRIGHT_GREEN if today_pnl > 0 else (BRIGHT_RED if today_pnl < 0 else DIM)
    out.append(DIM + "  " + "─" * col_w + RESET)
    out.append(
        f"  {BOLD}Journal{RESET} last {n}  "
        + f"win {win_rate:.0f}%  "
        + f"total " + p_col + f"{total_pnl:+.2f}" + RESET
        + f"  today " + t_col + f"{today_pnl:+.2f}" + RESET
        + DIM + f"  ({len(today_trades)} trades today)" + RESET
    )
    return out


def compose_frame(state, history, trades, state_file_age, source_label,
                  state_name, history_name, tw, chart_height):
    """Assemble the ENTIRE dashboard as one list of lines (top -> bottom).

    Returns lines in priority order: the banner + header (what the operator
    actually watches) come first and are never dropped. The chart height is
    passed in so the caller can size it to fill whatever space is left.
    """
    lines = []

    # 1) Alarms first (most important)
    lines += alarm_banner(state, state_file_age, tw).split("\n")
    lines.append("")

    # 2) Brain source indicator
    lines.append(DIM + "  watching: " + RESET + BOLD + source_label + RESET
                 + DIM + "   (" + str(state_name) + ")" + RESET)
    lines.append("")

    # 3) Header card
    lines += draw_header(state, state_file_age,
                         len(history) if history else 0, tw).split("\n")
    lines.append("")

    # 4) BB chart (flexible height)
    lines += draw_bb_chart(history, state, tw, chart_height)
    lines.append("")

    # 5) Positions
    lines.append(BOLD + "  OPEN POSITIONS" + RESET)
    lines += draw_positions(state)

    # 6) Trade journal
    lines.append("")
    lines.append(BOLD + "  TRADE JOURNAL" + RESET
                 + DIM + f"  (last {len(trades)}, newest first, > = today)" + RESET)
    lines += draw_journal(trades, tw)

    # 7) Footer
    lines.append("")
    lines.append(DIM + "  refresh: 2s | files: " + str(state_name)
                 + " + " + str(history_name) + " | Ctrl-C to quit" + RESET)
    return lines


def fit_frame(state, history, state_file_age, source_label,
              state_name, history_name, tw, th, here):
    """Build a frame guaranteed to fit in `th` rows, keeping the TOP visible.

    Strategy:
      1. Shrink the trade journal (fewest rows) until even a minimum-height
         chart fits inside the height budget.
      2. Grow the chart to fill whatever vertical space is left over.
      3. Clip every line to the terminal width so nothing wraps, then hard-cap
         the row count from the BOTTOM as a last resort (top stays pinned).
    """
    budget = max(14, th - 1)          # leave 1 row so the shell doesn't scroll
    MIN_JOURNAL = 4
    MIN_CHART = 8

    # 1) Shrink journal until the frame fits with a minimum chart.
    journal_n = 20
    while True:
        trades, _ = load_journal(here, journal_n)
        frame_min = compose_frame(state, history, trades, state_file_age,
                                  source_label, state_name, history_name,
                                  tw, MIN_CHART)
        if len(frame_min) <= budget or journal_n <= MIN_JOURNAL:
            break
        journal_n = max(MIN_JOURNAL, journal_n - 4)

    # 2) Grow the chart to fill the leftover space.
    chart_lines_min = len(draw_bb_chart(history, state, tw, MIN_CHART))
    non_chart = len(frame_min) - chart_lines_min
    avail = budget - non_chart
    chart_height = max(MIN_CHART, avail)
    frame = compose_frame(state, history, trades, state_file_age,
                          source_label, state_name, history_name,
                          tw, chart_height)

    # 3) No-wrap width clip + hard bottom cap (top is never dropped).
    frame = [clip_visible(ln, tw) for ln in frame]
    if len(frame) > budget:
        frame = frame[:budget]
    return frame


def main():
    enable_ansi_on_windows()
    here = Path(__file__).parent

    sys.stdout.write(HIDE_C)
    try:
        while True:
            tw, th = get_terminal_size()
            state_path, history_path, source_label = pick_state_file(here)
            state, state_err = load_json(state_path)
            history, _ = load_json(history_path)

            state_file_age = None
            if state_path.exists():
                state_file_age = time.time() - state_path.stat().st_mtime

            frame = fit_frame(state, history, state_file_age, source_label,
                              state_path.name, history_path.name, tw, th, here)

            # Draw the whole frame in one write (no trailing newline -> no scroll)
            sys.stdout.write(CLEAR + "\n".join(frame))
            sys.stdout.flush()
            time.sleep(2)
    except KeyboardInterrupt:
        pass
    finally:
        sys.stdout.write(SHOW_C + RESET + "\n")


if __name__ == "__main__":
    main()
