"""
ATHENA STATUS MONITOR
One window. Shows what's alive and when. Not the how — that's Claude's job.

2026-07-02 upgrade (IB resilience stack):
  * Schedule-aware SLEEP rows for BOTH window-gated brains (vix_brain used to
    glow red DOWN all night even though 17:05->09:15 sleep is by design).
  * New FEED column — per-module connection + tick-freshness health, read from
    each brain's state JSON (ResilientIB telemetry from brain/ib_conn.py).
    "DEAF 96m" is the half-dead-socket signature that used to be invisible.
  * Footer Brain field is now session-aware: shows the brain that OWNS the
    current session (Day = vix_brain, Ovnt = overnight gap) instead of always
    reading the day brain's stale file at 3 AM ("Brain: DISCONNECTED" mystery).
  * New Heal line — in-process reconnects today, watchdog gateway cycles,
    pending module cycle-requests (_gw_cycle_request.json).

Run:  python athena_status_monitor.py
Stop: Q  (or close window)
"""
import os, sys, json, time, socket, ctypes
from pathlib import Path
from datetime import datetime, timezone, time as dtime

try:
    import psutil
    HAS_PSUTIL = True
except ImportError:
    HAS_PSUTIL = False

ROOT = Path(__file__).parent

# ── ANSI colours (work in Windows Terminal / conhost w/ VT enabled) ──────────
ESC = "\033["
def _c(code): return f"{ESC}{code}m"
RESET  = _c(0);   BOLD = _c(1)
GREEN  = _c(92);  YELLOW = _c(93);  RED = _c(91);  CYAN = _c(96)
GREY   = _c(90);  WHITE  = _c(97);  DIM = _c(2)


# ── Process table: (display_name, watchdog_key, cmdline_fragment) ─────────────
PROCS = [
    ("watchdog",            "watchdog",            "watchdog.py"),
    ("intl_regime_tracker", "intl_regime_tracker", "international_regime_tracker.py"),
    ("vix_brain",           "vix_brain",           "vix_mean_revert_brain.py"),
    ("vix_overnight_gap",   "vix_overnight_gap",   "vix_overnight_gap.py"),
    ("athena_sniper",       "athena_sniper",       "athena_sniper"),
    ("regime_trans_detect", "regime_trans_detector","regime_transition_detector.py"),
    ("session_reporter",    "session_reporter",    "session_reporter.py"),
]

# ── Brain schedule windows (2026-07-02, mirrors brain/watchdog.py) ────────────
# A window-gated brain that is OFF outside its session is asleep BY DESIGN.
#   vix_brain          Mon-Fri 09:15 -> 17:05 self-exit (killer 17:30)
#   vix_overnight_gap  Sun-Thu 20:00 -> next morning 09:35 (killer 09:45)
def brain_sleep_label(wd_key, now_dt):
    """Return a sleep-note string if this brain is off-schedule by design
    right now (weekday-aware), else None."""
    wd, t = now_dt.weekday(), now_dt.time()
    if wd_key == "vix_brain":
        expected = (wd <= 4) and (dtime(9, 20) <= t <= dtime(17, 0))
        return None if expected else "17:05 self-exit · resumes 09:15"
    if wd_key == "vix_overnight_gap":
        evening = (wd in (6, 0, 1, 2, 3)) and (t >= dtime(20, 5))   # Sun-Thu eve
        morning = (wd <= 4) and (t <= dtime(9, 30))                 # Mon-Fri AM
        return None if (evening or morning) else "09:35 self-exit · resumes 20:00"
    return None

# ── Helpers ───────────────────────────────────────────────────────────────────
def read_json(path):
    try:
        with open(ROOT / path) as f:
            return json.load(f)
    except Exception:
        return {}

# 2026-07-02: bare TCP probes show up in the Gateway log as
# "Client disconnected before version was sent / API client version is
# missing" — one ERROR+WARN pair per probe. At the 5s refresh cadence that
# floods the log and buries real errors. Cache the probe result for 30s so
# the display still refreshes every 5s but the Gateway only sees ~2 probes
# a minute (the watchdog adds one more at its 60s cycle).
_GW_PROBE_CACHE = {"ts": 0.0, "up": False}
GW_PROBE_MIN_SEC = 30.0

def check_port(host="127.0.0.1", port=4002, timeout=1.5):
    now = time.monotonic()
    if (now - _GW_PROBE_CACHE["ts"]) < GW_PROBE_MIN_SEC:
        return _GW_PROBE_CACHE["up"]
    try:
        with socket.create_connection((host, port), timeout=timeout):
            up = True
    except OSError:
        up = False
    _GW_PROBE_CACHE["ts"] = now
    _GW_PROBE_CACHE["up"] = up
    return up

def find_pid(cmdline_frag):
    """Return (pid, start_time_dt) or (None, None). Skips protected processes."""
    if not HAS_PSUTIL:
        return None, None
    for p in psutil.process_iter(["pid", "create_time"]):
        try:
            cl = " ".join(p.cmdline() or [])
            if cmdline_frag in cl:
                st = datetime.fromtimestamp(p.info["create_time"])
                return p.info["pid"], st
        except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
            continue
    return None, None


def uptime_str(start_dt):
    if start_dt is None:
        return "—"
    secs = int((datetime.now() - start_dt).total_seconds())
    if secs < 60:   return f"{secs}s"
    if secs < 3600: return f"{secs//60}m"
    h, m = divmod(secs // 60, 60)
    return f"{h}h {m:02d}m"

def fmt_last_seen(iso_str):
    if not iso_str:
        return "never"
    try:
        dt = datetime.fromisoformat(iso_str)
        return dt.strftime("%I:%M %p").lstrip("0")
    except Exception:
        return iso_str[:16]

def _fmt_age(secs):
    secs = int(secs)
    if secs < 60:   return f"{secs}s"
    if secs < 3600: return f"{secs//60}m"
    return f"{secs//3600}h{(secs%3600)//60:02d}m"


# ── FEED column (2026-07-02) ──────────────────────────────────────────────────
FEED_W = 12

def _cell(color, txt):
    return f"{color}{txt:<{FEED_W}}{RESET}"

def feed_cell(wd_key, vix_state, ovn_state, sleeping):
    """Per-module connection/feed health cell.

    Sources: the brain state JSONs (written every ~5s, carrying ResilientIB
    telemetry) or, for the intl tracker, the mirror file's mtime.
      green  'feed 4s'    connected + ticks flowing
      green  'mirror 12s' intl mirror fresh
      yellow 'quiet 3m'   connected, ticks slowing
      red    'DEAF 8m'    connected socket but no ticks — half-dead session
      red    'recon #4'   ResilientIB mid-reconnect (4 consecutive failures)
      red    'stale 9m'   state file itself old — process gone or hung
    """
    if sleeping:
        return _cell(GREY, "—")

    if wd_key == "intl_regime_tracker":
        try:
            age = time.time() - (ROOT / "intl_regime_profile.json").stat().st_mtime
        except OSError:
            return _cell(GREY, "—")
        if age <= 150:
            return _cell(GREEN, f"mirror {_fmt_age(age)}")
        return _cell(RED, f"stale {_fmt_age(age)}")

    if wd_key == "vix_brain":
        st = vix_state
    elif wd_key == "vix_overnight_gap":
        st = ovn_state
    else:
        return _cell(GREY, "—")

    if not st:
        return _cell(GREY, "—")
    ts = st.get("ts") or 0
    if not ts:
        return _cell(GREY, "—")
    state_age = time.time() - ts
    if state_age > 120:
        return _cell(RED, f"stale {_fmt_age(state_age)}")

    connected = bool(st.get("conn_connected", st.get("connected", False)))
    if not connected:
        n = st.get("conn_consec_failures") or 0
        return _cell(RED, f"recon #{n}" if n else "no conn")

    tick_age = st.get("last_tick_age_sec")
    if tick_age is None:
        return _cell(GREEN, "conn")
    if tick_age > 300:
        return _cell(RED, f"DEAF {_fmt_age(tick_age)}")
    if tick_age > 120:
        return _cell(YELLOW, f"quiet {_fmt_age(tick_age)}")
    return _cell(GREEN, f"feed {_fmt_age(tick_age)}")


# ── Render ────────────────────────────────────────────────────────────────────
def render():
    now_dt    = datetime.now()   # machine is ET (same assumption as before)
    now_str   = now_dt.strftime("%I:%M:%S %p")
    wd        = read_json("_watchdog_state.json")
    vix_state = read_json("_vix_brain_state.json")
    ovn_state = read_json("_vix_overnight_state.json")
    regime_p  = read_json("intl_regime_profile.json")

    last_seen  = wd.get("last_seen", {})
    miss       = wd.get("miss_counts", {})
    down_alert = wd.get("down_alerted", {})

    gw_up     = check_port()
    gate_open = regime_p.get("profile", {}).get("enable_trading", False)
    intl_reg  = regime_p.get("regime", "—")

    lines = []
    W = 94
    BAR = "─" * W

    lines.append(f"{BOLD}{CYAN}  ATHENA STATUS{RESET}  {GREY}{now_str}{RESET}  {DIM}(auto-refresh 5s  ·  Q=quit){RESET}")
    lines.append(f"{GREY}  {BAR}{RESET}")
    lines.append(f"  {GREY}{'PROCESS':<22} {'STATUS':<10} {'PID':<7} {'STARTED':<9} {'FEED':<{FEED_W}} LAST SEEN{RESET}")
    lines.append(f"{GREY}  {BAR}{RESET}")

    now_ts = time.time()

    for disp, wd_key, cmdline_frag in PROCS:
        pid, start_dt  = find_pid(cmdline_frag)
        psutil_alive   = pid is not None
        ls_iso         = last_seen.get(wd_key)
        ls             = fmt_last_seen(ls_iso)
        misses         = miss.get(wd_key, 999)

        # Watchdog-based liveness:
        #   - watchdog has NOT flagged it as down (down_alerted=False)
        #   - miss_count is low (< 5)
        #   - last_seen within 10 minutes (generous buffer for slow watchdog cycles)
        # The watchdog's own judgment is authoritative — trust it over raw timestamps.
        wd_alive = False
        if ls_iso and not down_alert.get(wd_key, True):
            try:
                age = now_ts - datetime.fromisoformat(ls_iso).timestamp()
                wd_alive = (age < 600) and (misses < 5)
            except Exception:
                pass

        alive  = psutil_alive or wd_alive
        pid_s  = str(pid) if psutil_alive else "—"
        up_s   = uptime_str(start_dt) if psutil_alive else ("watchdog" if wd_alive else "—")

        # Schedule-aware sleep (2026-07-02): BOTH window-gated brains now show
        # SLEEP instead of a scary red DOWN when off-schedule by design.
        sleep_note = brain_sleep_label(wd_key, now_dt)
        sleeping   = (not alive) and (sleep_note is not None)
        feed       = feed_cell(wd_key, vix_state, ovn_state, sleeping)

        if sleeping:
            status_str = f"{YELLOW}SLEEP{RESET}"
            ls = sleep_note
            pid_s = "—"; up_s = "—"
        elif alive:
            status_str = f"{GREEN}ALIVE{RESET}"
        else:
            status_str = f"{RED} DOWN{RESET}"

        lines.append(
            f"  {WHITE}{disp:<22}{RESET} {status_str:<10}  "
            f"{GREY}{pid_s:<7}{RESET} {GREY}{up_s:<9}{RESET} {feed} {DIM}{ls}{RESET}"
        )

    lines.append(f"{GREY}  {BAR}{RESET}")

    # ── Footer: session-aware brain + gateway + gate (2026-07-02) ─────────────
    # The old footer always read the DAY brain's state file, so at 3 AM it
    # showed the 17:05 leftovers: "Brain: DISCONNECTED" — the classic mystery.
    t = now_dt.time()
    day_session = (now_dt.weekday() <= 4) and (dtime(9, 15) <= t < dtime(17, 5))
    own_key   = "vix_brain" if day_session else "vix_overnight_gap"
    own_state = vix_state if day_session else ovn_state
    own_label = "Day" if day_session else "Ovnt"

    own_ts    = own_state.get("ts") or 0
    own_fresh = bool(own_ts) and (now_ts - own_ts) < 120
    own_conn  = bool(own_state.get("conn_connected", own_state.get("connected", False))) and own_fresh
    own_sleeping = brain_sleep_label(own_key, now_dt) is not None

    if own_conn:
        brain_str = f"{GREEN}{own_label} connected{RESET}"
    elif own_sleeping:
        brain_str = f"{GREY}{own_label} asleep (sched){RESET}"
    else:
        brain_str = f"{RED}{own_label} DISCONNECTED{RESET}"

    # VIX + regime from the freshest brain state available.
    vix_val, regime = None, "—"
    for stx in (own_state, vix_state, ovn_state):
        ts_x = stx.get("ts") or 0
        if ts_x and (now_ts - ts_x) < 300 and stx.get("vix"):
            vix_val = stx.get("vix")
            regime  = stx.get("regime", "—")
            break

    gw_col = GREEN if gw_up else RED
    gw_lbl = "UP  " if gw_up else "DOWN"
    gate_col  = GREEN if gate_open else YELLOW
    gate_lbl  = "OPEN" if gate_open else "CLOSED"
    vix_s = f"{vix_val:.2f}" if vix_val else "—"

    lines.append(
        f"  Gateway 4002: {gw_col}{BOLD}{gw_lbl}{RESET}  "
        f"Brain: {brain_str}  "
        f"VIX: {CYAN}{vix_s}{RESET}  "
        f"Gate: {gate_col}{gate_lbl}{RESET}"
    )
    lines.append(
        f"  Regime: {CYAN}{regime:<18}{RESET}  "
        f"Intl: {CYAN}{intl_reg}{RESET}"
    )

    # ── Heal line (2026-07-02): the self-healing machinery at a glance ────────
    recon_n  = (vix_state.get("conn_reconnects_today") or 0) + \
               (ovn_state.get("conn_reconnects_today") or 0)
    mreq_n   = wd.get("modreq_count", 0) or 0
    gwc_n    = wd.get("gw_cycle_attempts", 0) or 0
    last_cyc = wd.get("modreq_last_cycle_iso") or wd.get("gw_cycle_last_iso")
    req_pending = (ROOT / "_gw_cycle_request.json").exists()

    heal = (f"  {GREY}Heal: brain reconnects {recon_n} today  ·  "
            f"gw cycles: {mreq_n} req / {gwc_n} outage  ·  "
            f"last cycle {fmt_last_seen(last_cyc)}{RESET}")
    if req_pending:
        heal += f"  {YELLOW}{BOLD}CYCLE REQ PENDING{RESET}"
    lines.append(heal)

    lines.append(f"{GREY}  {BAR}{RESET}")
    if not HAS_PSUTIL:
        lines.append(f"  {YELLOW}[psutil not installed — PID/uptime unavailable]{RESET}")

    return "\n".join(lines)


# ── Main loop ─────────────────────────────────────────────────────────────────
def enable_ansi():
    """Enable VT100 on Windows conhost if needed."""
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.SetConsoleMode(kernel32.GetStdHandle(-11), 7)
    except Exception:
        pass

def set_window_size(cols=100, rows=24):
    try:
        os.system(f"mode con: cols={cols} lines={rows}")
    except Exception:
        pass

def main():
    enable_ansi()
    set_window_size(100, 24)
    os.system("title ATHENA STATUS")

    import msvcrt
    REFRESH = 5.0

    while True:
        os.system("cls")
        try:
            print(render())
        except Exception as e:
            print(f"  {RED}render error: {e}{RESET}")

        # Wait REFRESH seconds, but break early on 'q'/'Q'
        deadline = time.monotonic() + REFRESH
        while time.monotonic() < deadline:
            if msvcrt.kbhit():
                ch = msvcrt.getwch().lower()
                if ch == "q":
                    os.system("cls")
                    print(f"\n  {GREY}Status monitor closed.{RESET}\n")
                    return
            time.sleep(0.1)

if __name__ == "__main__":
    main()
