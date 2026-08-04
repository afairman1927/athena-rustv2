#!/usr/bin/env python3
"""
ATHENA LIVE — single-screen CLI dashboard.

Pure read-only observability over:
  - intl_regime_profile.json   (regime, evidence, profile knobs, seq, ts)
  - _vix_brain.log             (most recent status block: VIX, BB, buffer, state, slope)
  - _watchdog_state.json       (last_seen / miss_counts for monitored processes)
  - Live process table         (psutil snapshot — Brain, Tracker, Sniper, Watchdog,
                                NightWatcher, athena_api)

Imports nothing from brain/tracker/sniper modules — cannot affect them.
Refresh cadence mirrors the brain's _vix_options_open() window:
  ACTIVE (weekday, 03:00–09:15 ET or 09:30–16:15 ET) -> 30s
  IDLE                                                 -> 180s

Run:    python -X utf8 -u brain/dashboard.py
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, time as dtime, timezone
from pathlib import Path

# ─── Optional deps ──────────────────────────────────────────────────────────
try:
    from zoneinfo import ZoneInfo  # py3.9+
    ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    ET = timezone.utc  # last-resort fallback

try:
    import colorama
    colorama.init()
except Exception:
    pass  # ANSI still mostly works in modern Windows terminals

try:
    import psutil
except Exception:
    psutil = None

# ─── Paths ─────────────────────────────────────────────────────────────────
ROOT = Path(__file__).resolve().parent.parent  # athena_protocol/
REGIME_FILE   = ROOT / "intl_regime_profile.json"
BRAIN_LOG     = ROOT / "_vix_brain.log"
WATCHDOG_FILE = ROOT / "_watchdog_state.json"

# ─── ANSI ──────────────────────────────────────────────────────────────────
RESET   = "\033[0m"
BOLD    = "\033[1m"
DIM     = "\033[2m"
CLEAR   = "\033[2J\033[H"

C_RED     = "\033[31m"
C_GREEN   = "\033[32m"
C_YELLOW  = "\033[33m"
C_BLUE    = "\033[34m"
C_MAGENTA = "\033[35m"
C_CYAN    = "\033[36m"
C_WHITE   = "\033[37m"

def paint(s: str, *codes: str) -> str:
    return "".join(codes) + str(s) + RESET

# ─── Process matchers ──────────────────────────────────────────────────────
# Order matters for display.
PROC_DEFS = [
    ("Brain",     ["vix_mean_revert_brain.py"]),
    ("Tracker",   ["international_regime_tracker.py", "intl_regime_tracker.py"]),
    ("Sniper",    ["athena_sniper.exe", "intraday_breath_sniper.py",
                   "sector_breath_trader.py", "sector_breath_trader_claude.py",
                   "vixy_breath_trader.py"]),
    ("Watchdog",  ["watchdog.py"]),
    ("NightW",    ["night_watcher.py"]),
    ("API",       ["athena_api.py", "athena_api"]),
]

# Maps display name -> watchdog key (for miss_counts lookup)
WATCHDOG_KEY = {
    "Brain":    "vix_brain",
    "Tracker":  "intl_regime_tracker",
    "NightW":   "night_watcher",
    "API":      "athena_api",
}

# ─── Helpers ───────────────────────────────────────────────────────────────
def now_et() -> datetime:
    return datetime.now(tz=ET)

def vix_options_open(now: datetime | None = None) -> bool:
    """Mirror of brain._vix_options_open() — weekday, 03:00–09:15 OR 09:30–16:15 ET."""
    now = now or now_et()
    if now.weekday() >= 5:
        return False
    t = now.time()
    return dtime(3, 0) <= t < dtime(9, 15) or dtime(9, 30) <= t < dtime(16, 15)

def window_label(now: datetime | None = None) -> str:
    now = now or now_et()
    if now.weekday() >= 5:
        return "CLOSED (weekend)"
    t = now.time()
    if dtime(3, 0) <= t < dtime(9, 15):
        return "PREMKT-ETH"
    if dtime(9, 30) <= t < dtime(16, 15):
        return "RTH"
    return "CLOSED"

def safe_read_json(p: Path) -> dict | None:
    try:
        if not p.exists():
            return None
        return json.loads(p.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None

def safe_tail(p: Path, n: int = 30) -> list[str]:
    """Tail last n lines from path. Returns [] on failure.

    Robust to: NUL-padded sparse regions (writer holds preallocated space),
    ANSI escape sequences, CR-rewritten status blocks.
    """
    try:
        if not p.exists():
            return []
        size = p.stat().st_size
        # Walk back in chunks, skipping NUL-only blocks, until we find content.
        chunk = 65536
        max_walk = 4_194_304  # 4 MB safety cap
        with open(p, "rb") as f:
            collected = b""
            pos = size
            walked = 0
            while pos > 0 and walked < max_walk:
                step = min(chunk, pos)
                pos -= step
                f.seek(pos)
                buf = f.read(step)
                walked += step
                # Strip NULs — preallocated empty regions.
                buf_nonzero = buf.replace(b"\x00", b"")
                if not buf_nonzero and not collected:
                    continue  # skip pure-NUL trailing region
                collected = buf_nonzero + collected
                # Stop once we have enough textual content
                if len(collected) > 96_000:
                    break
        text = collected.decode("utf-8", errors="replace")
        # Strip ANSI escape sequences from terminal-rewriting status lines.
        text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)
        text = text.replace("\r", "\n")
        lines = [ln for ln in text.split("\n") if ln.strip()]
        return lines[-n:] if n else lines
    except Exception:
        return []

# ─── Brain log parser ──────────────────────────────────────────────────────
# We work over a window of recent lines and pull out the latest status block.
BLOCK_RE = re.compile(r"VIX Range-Box Mean Reversion")

def parse_brain_status(lines: list[str]) -> dict:
    """Walk the recent lines, find the most recent status block, parse fields."""
    if not lines:
        return {}
    # Index of last block header
    last_idx = -1
    for i in range(len(lines) - 1, -1, -1):
        if BLOCK_RE.search(lines[i]):
            last_idx = i
            break
    if last_idx < 0:
        # Fall back to last event line
        return {"last_event": _last_event(lines)}
    # Grab block (header + ~18 following lines should easily cover it)
    block = lines[last_idx: last_idx + 22]
    text = "\n".join(block)

    def g(pat, cast=str, default=None):
        m = re.search(pat, text)
        if not m:
            return default
        try:
            return cast(m.group(1))
        except Exception:
            return default

    out = {
        "tick":      g(r"VIX Range-Box Mean Reversion\s*--\s*(\S+ ET)"),
        "regime":    g(r"Regime:\s+(\S+)"),
        "intl":      g(r"Intl regime:\s+(\S+)"),
        "bb_std":    g(r"BB_STD:\s+([\d.]+)"),
        "vix":       g(r"VIX spot:\s+([\d.]+)", cast=float),
        "z":         g(r"VIX spot:.*?z=([+-]?[\d.]+)", cast=float),
        "upper":     g(r"Box upper:\s+([\d.]+)", cast=float),
        "mean":      g(r"Box mean:\s+([\d.]+)", cast=float),
        "lower":     g(r"Box lower:\s+([\d.]+)", cast=float),
        "state":     g(r"State:\s+\[(.+?)\]"),
        "vvix":      g(r"VVIX:\s+([\d.]+)", cast=float),
        "vx_front":  g(r"VX front:\s+([\d.]+)", cast=float),
        "spy":       g(r"SPY \(ctx\):\s+([\d.]+)", cast=float),
        "slope":     g(r"Slope:\s+([+-]?[\d.]+)", cast=float),
        "slope_lbl": g(r"Slope:\s+[+-]?[\d.]+\s+\[(.+?)\]"),
        "buf_cur":   g(r"Buffer:\s+(\d+)", cast=int),
        "buf_max":   g(r"Buffer:\s+\d+/(\d+)", cast=int),
        "trading":   g(r"Trading:\s+(\S+)"),
        "last_event": _last_event(lines),
    }
    return out

_EVENT_RE = re.compile(r"\[(SIGNAL|ENTER|EXIT|INTL|FLATTEN|SKIP|ALERT)\]")

def _last_event(lines: list[str]) -> str | None:
    for ln in reversed(lines):
        if _EVENT_RE.search(ln):
            return ln.strip()[:240]
    return None

# ─── Process snapshot ──────────────────────────────────────────────────────
def list_procs() -> dict:
    """Return {display_name: {pid, cmd_short}} for running processes we care about.
    Falls back to {} if psutil unavailable."""
    out: dict[str, dict] = {}
    if psutil is None:
        return out
    try:
        for p in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                cmd = p.info.get("cmdline") or []
                if not cmd:
                    continue
                joined = " ".join(cmd).lower()
                for display, needles in PROC_DEFS:
                    if display in out:
                        continue
                    for n in needles:
                        if n.lower() in joined:
                            out[display] = {"pid": p.info["pid"]}
                            break
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
    except Exception:
        pass
    return out

# ─── Rendering ─────────────────────────────────────────────────────────────
WIDTH = 78

def hr() -> str:
    return "=" * WIDTH

def sec(title: str) -> str:
    return paint(title, BOLD, C_CYAN)

def render(now: datetime, active: bool, refresh_sec: int,
           regime: dict | None, brain: dict, watch: dict | None,
           procs: dict) -> str:
    lines: list[str] = []

    # ── Header
    lines.append(hr())
    status = paint("ACTIVE", BOLD, C_GREEN) if active else paint("IDLE", BOLD, C_YELLOW)
    head = f"ATHENA LIVE — {now.strftime('%Y-%m-%d %H:%M:%S')} ET"
    pad = max(1, WIDTH - len(head) - 6 - 4)  # 6 for status visible len-ish
    lines.append(paint(head, BOLD, C_CYAN) + " " * pad + status)
    lines.append(hr())

    # ── Processes
    lines.append(sec("PROCESSES"))
    proc_cells = []
    any_down = False
    for display, _ in PROC_DEFS:
        info = procs.get(display)
        if info:
            proc_cells.append(paint(f"{display} {info['pid']}", C_GREEN))
        else:
            any_down = True
            proc_cells.append(paint(f"{display} DOWN", BOLD, C_RED))
    lines.append("  " + "  ".join(proc_cells))
    if watch and isinstance(watch.get("miss_counts"), dict):
        misses = watch["miss_counts"]
        stale = [(k, v) for k, v in misses.items() if isinstance(v, int) and v > 0]
        if stale:
            stale_strs = []
            for k, v in stale:
                col = C_RED if v >= 3 else C_YELLOW
                stale_strs.append(paint(f"{k} miss={v}", col))
            lines.append("  " + paint("STALE: ", BOLD, C_YELLOW) + ", ".join(stale_strs))
        elif not any_down:
            lines.append("  " + paint("ALL OK", C_GREEN))
        else:
            lines.append("  " + paint("Some processes missing from snapshot", C_YELLOW))
    else:
        lines.append("  " + paint("[watchdog state N/A]", C_YELLOW))
    lines.append("")

    # ── Regime
    lines.append(sec("REGIME"))
    if not regime:
        lines.append("  " + paint("[regime profile N/A]", C_YELLOW))
    else:
        rname = regime.get("regime", "?")
        prof = regime.get("profile") or {}
        ev = regime.get("evidence") or {}
        enable = prof.get("enable_trading", False)
        sides = prof.get("allowed_sides", [])
        seq = regime.get("seq", "?")
        ts = regime.get("ts")
        # mirror age
        mirror_age = "?"
        if isinstance(ts, (int, float)):
            mirror_age = f"{max(0, time.time() - ts):.0f}s"
        # color regime
        if rname == "UNKNOWN":
            rcol = C_YELLOW
        elif rname in ("RISK_ON", "RISK_OFF", "NEUTRAL", "FLIGHT_TO_QUALITY"):
            rcol = C_GREEN
        else:
            rcol = C_WHITE
        ecol = C_GREEN if enable else C_RED
        scol = C_GREEN if sides else C_YELLOW
        lines.append(
            f"  regime: {paint(rname, BOLD, rcol)}    "
            f"enable_trading: {paint(str(enable).lower(), BOLD, ecol)}    "
            f"sides: {paint(str(sides), scol)}"
        )
        # Evidence summary — show the ones brain consumes
        def _fmt(k):
            v = ev.get(k)
            if isinstance(v, (int, float)):
                return f"{k}={v:+.3f}"
            return f"{k}=?"
        ev_line = "  evidence: " + "  ".join(
            _fmt(k) for k in ("efa_ret_n", "eem_ret_n", "uup_ret_n", "tlt_ret_n", "hyg_ret_n")
        )
        if ev.get("degenerate"):
            ev_line += "   " + paint("DEGENERATE", BOLD, C_RED)
        lines.append(ev_line)
        lines.append(
            f"  seq: {seq}    mirror age: {mirror_age}    "
            f"note: {paint(prof.get('note', ''), DIM)}"
        )
    lines.append("")

    # ── Brain
    lines.append(sec("BRAIN"))
    if not brain:
        lines.append("  " + paint("[brain log N/A]", C_YELLOW))
    else:
        vix = brain.get("vix")
        z = brain.get("z")
        upper = brain.get("upper"); mean = brain.get("mean"); lower = brain.get("lower")
        state = brain.get("state") or "?"
        buf_c = brain.get("buf_cur"); buf_m = brain.get("buf_max")
        slope = brain.get("slope"); slope_lbl = brain.get("slope_lbl") or "?"
        trading = brain.get("trading") or "?"

        # color logic
        z_col = C_GREEN
        if z is not None and abs(z) >= 2:
            z_col = C_RED
        elif z is not None and abs(z) >= 1:
            z_col = C_YELLOW
        buf_col = C_GREEN if (buf_c and buf_m and buf_c >= buf_m) else C_YELLOW
        state_col = C_YELLOW if "warming" in state else (
            C_RED if ("break" in state.lower() or "trend" in state.lower()) else C_GREEN
        )

        def f(v, dec=2):
            try:
                return f"{v:.{dec}f}"
            except Exception:
                return "?"

        lines.append(
            f"  VIX {paint(f(vix), BOLD, C_CYAN)}   "
            f"z={paint(f(z) if z is not None else '?', z_col)}   "
            f"buf {paint(f'{buf_c}/{buf_m}', buf_col)}   "
            f"state: {paint(state, state_col)}"
        )
        lines.append(
            f"  BB upper {f(upper)}   mean {f(mean)}   lower {f(lower)}   "
            f"slope {f(slope, 4)} [{slope_lbl}]"
        )
        lines.append(
            f"  VVIX {f(brain.get('vvix'))}   "
            f"VX-front {f(brain.get('vx_front'))}   "
            f"SPY {f(brain.get('spy'))}"
        )
        # Trading vs active-window check
        trading_enabled = trading.upper() == "ENABLED"
        if active and not trading_enabled:
            t_str = paint("Trading: DISABLED", BOLD, C_RED) + paint(" (active window!)", C_RED)
        elif trading_enabled:
            t_str = paint("Trading: ENABLED", BOLD, C_GREEN)
        else:
            t_str = paint("Trading: DISABLED", C_YELLOW)
        win_str = paint(f"Window: {window_label(now)}",
                        C_GREEN if active else C_YELLOW)
        lines.append(f"  {t_str}        {win_str}")
    lines.append("")

    # ── Last event
    lines.append(sec("LAST EVENT"))
    le = brain.get("last_event") if brain else None
    if le:
        lines.append("  " + paint(le, C_WHITE))
    else:
        lines.append("  " + paint("(no recent SIGNAL/ENTER/EXIT/INTL line)", DIM))
    lines.append("")

    # ── Footer
    mode_str = paint(f"ACTIVE 30s", BOLD, C_GREEN) if active else paint(f"IDLE 3min", BOLD, C_YELLOW)
    lines.append(paint(f"Next refresh in {refresh_sec}s    Mode: {mode_str}", DIM))
    lines.append(paint("Ctrl+C to exit.", DIM))
    return "\n".join(lines)

# ─── Main loop ─────────────────────────────────────────────────────────────
def main() -> int:
    try:
        while True:
            now = now_et()
            active = vix_options_open(now)
            refresh_sec = 30 if active else 180

            regime = safe_read_json(REGIME_FILE)
            watch  = safe_read_json(WATCHDOG_FILE)
            lines  = safe_tail(BRAIN_LOG, 60)
            brain  = parse_brain_status(lines)
            procs  = list_procs()

            try:
                screen = render(now, active, refresh_sec, regime, brain, watch, procs)
            except Exception as e:
                screen = paint(f"[render error] {e}", C_RED)

            # Clear and paint
            sys.stdout.write(CLEAR)
            sys.stdout.write(screen + "\n")
            sys.stdout.flush()

            # Sleep in 1s slices so Ctrl+C is responsive
            slept = 0
            while slept < refresh_sec:
                time.sleep(1)
                slept += 1
    except KeyboardInterrupt:
        print("\n[DASHBOARD] Exiting.")
        return 0
    except Exception as e:
        print(f"\n[DASHBOARD] Fatal error: {e}")
        return 1

if __name__ == "__main__":
    sys.exit(main())
# --- end of dashboard.py ---
