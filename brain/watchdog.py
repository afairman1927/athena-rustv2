"""
ATHENA WATCHDOG
===============
Standalone process monitor. Sends Telegram alerts when expected processes die,
on recovery, and once per day as a positive heartbeat.

Design constraints:
 - DUMB: imports nothing from other brain modules. Can never crash the brain.
 - SINGLETON: lockfile prevents two instances.
 - QUIET: only alerts on state transitions + one daily heartbeat.
 - SAFE: any internal exception is caught + logged, never propagated.

Process registry: a process is considered DOWN if no python.exe (or pythonw.exe)
in the system has a CommandLine containing the registered substring for >=
DOWN_CONFIRM_CHECKS consecutive scans (~3 minutes by default).
"""

from __future__ import annotations

import os
import sys
import time
import json
import atexit
import socket
import subprocess
from datetime import datetime, time as dtime
from pathlib import Path

import psutil
import requests
from dotenv import load_dotenv
import pytz

# ----------------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------------
HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent                  # ...\RUSTv2  (self-contained runtime)
RUST_ROOT = PROJECT_ROOT.parent             # ...\athena_protocol

# .env search (2026-06-28 fix): the real credentials live in RUSTv2\.env (with a
# copy in RUSTv1\.env). The old single path RUST_ROOT/.env resolved to
# athena_protocol\.env, which does NOT exist in this nested layout — so the
# watchdog silently ran with NO Telegram creds (alerts + heartbeat went
# nowhere). Try the self-contained RUSTv2 .env first, then the RUSTv1 copy.
_ENV_CANDIDATES = [
    PROJECT_ROOT / ".env",                  # ...\RUSTv2\.env  (primary)
    PROJECT_ROOT.parent.parent / ".env",    # ...\RUSTv1\.env  (fallback)
]
ENV_PATH = next((c for c in _ENV_CANDIDATES if c.exists()), PROJECT_ROOT / ".env")
load_dotenv(ENV_PATH)

TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN", "")
TG_CHAT_ID = os.getenv("TG_CHAT_ID") or os.getenv("TELEGRAM_CHAT_ID", "")

EST = pytz.timezone("US/Eastern")

# Process registry: friendly name -> substring matched against cmdline.
# Substring must be specific enough that no other process matches it.
#
# 2026-06-04: removed night_watcher (ES/MES futures — no-futures policy)
#             added vix_overnight_gap (VIX-options overnight gap fader)
PROCESS_REGISTRY = {
    "intl_regime_tracker":   "international_regime_tracker.py",
    "vix_brain":             "vix_mean_revert_brain.py",
    "vix_overnight_gap":     "vix_overnight_gap.py",
    "athena_sniper":         "athena_sniper",           # Rust binary (matched by proc NAME, see BINARY_PROCS)
    "regime_trans_detector": "regime_transition_detector.py",
    "session_reporter":      "session_reporter.py",
    "antigravity_scanner":   "antigravity_scanner.py",   # 2026-07-03: regime-aware ticker scanner feeding the brain
    # 2026-06-28: athena_api (live_api:app) RETIRED — it was never started by
    # any launcher or scheduled task, so monitoring it only produced a
    # perpetual false-DOWN. Re-add this line if the live API is brought back.
}

# Registry entries that are NATIVE binaries (not python). These are matched
# against the process NAME (and cmdline) instead of being filtered out by the
# python-only gate in scan_processes(). Fixes athena_sniper.exe never matching.
BINARY_PROCS = {"athena_sniper"}


# ----------------------------------------------------------------------------
# Brain schedule windows (added 2026-07-02)
# ----------------------------------------------------------------------------
# The window-gated brains are OFF by design outside their sessions, but the
# watchdog used to treat them as always-expected-up — so every evening it
# telegrammed "vix_brain DOWN" (17:05 self-exit) and every mid-morning
# "vix_overnight_gap DOWN" (09:35 self-exit). Pure schedule noise, flagged as
# the known residual in AUTOPILOT_STACK_2026-06-28.md. A brain asleep on
# schedule now has its miss counter held at zero and never alerts.
def _brain_scheduled_off(name: str, now_et: datetime) -> bool:
    """True if `name` is a window-gated brain currently OUTSIDE its scheduled
    run window (asleep BY DESIGN — absence is not a fault).

    Expected-alive windows (ET), with grace at the edges so task-scheduler
    jitter never alerts:
      vix_brain          Mon-Fri 09:15 -> 17:05 self-exit (killer 17:30)
                         => expected 09:20 - 17:00
      vix_overnight_gap  Sun-Thu 20:00 -> next morning 09:35 (killer 09:45)
                         => expected evenings >= 20:05 and weekday mornings <= 09:30
    """
    wd, t = now_et.weekday(), now_et.time()
    if name == "vix_brain":
        expected = (wd <= 4) and (dtime(9, 20) <= t <= dtime(17, 0))
        return not expected
    if name == "vix_overnight_gap":
        evening = (wd in (6, 0, 1, 2, 3)) and (t >= dtime(20, 5))   # Sun-Thu eve
        morning = (wd <= 4) and (t <= dtime(9, 30))                 # Mon-Fri AM
        return not (evening or morning)
    return False

CHECK_INTERVAL_SEC = 60
DOWN_CONFIRM_CHECKS = 3                # ~3 min before declaring DOWN
DAILY_HEARTBEAT_TIME = dtime(8, 0)     # 08:00 ET
HEARTBEAT_WINDOW_SEC = 90              # fire if we land within +/- this window

# Semantic trade-gate watcher: detect "trading blocked even though brain is
# alive" — e.g. intl regime stuck in UNKNOWN for the whole RTH session.
INTL_MIRROR_PATH = PROJECT_ROOT / "intl_regime_profile.json"
GATE_CLOSED_ALERT_AFTER_SEC = 10 * 60          # 10 min of enable_trading=false
GATE_ACTIVE_WINDOWS_ET = (                     # (start, end) ET windows where we expect trading
    (dtime(3, 0),  dtime(4, 0)),               # premarket VIX-options open band
    (dtime(4, 0),  dtime(5, 30)),              # overnight gap AM entry window
    (dtime(9, 30), dtime(16, 15)),             # RTH + post-close grace (VIX options trade to 16:15)
    (dtime(15, 30),dtime(16, 15)),             # overnight gap PM entry window
)

LOCK_PATH = PROJECT_ROOT / "_watchdog.pid"
STATE_PATH = PROJECT_ROOT / "_watchdog_state.json"

# ----------------------------------------------------------------------------
# Self-heal: auto-restart a STRANDED intl regime tracker (added 2026-06-26)
# ----------------------------------------------------------------------------
# Failure mode this fixes: IB Gateway does its daily re-login. The tracker
# PROCESS stays alive (so the process-existence watcher never fires) but its
# feed is dead, so it reports regime=UNKNOWN / enable_trading=false forever.
# Previously this required a manual RESTART_INTL_TRACKER.bat every morning.
#
# Remediation is deliberately narrow + safe:
#   - only when the Gateway API IS up (4002 reachable) — if 4002 is down the
#     tracker can't reconnect anyway; that stays an alert-only case.
#   - only inside an active window (incl. a pre-open warm-up band).
#   - only after the gate has been observed closed for >= REMEDIATION_AFTER_SEC.
#   - cooldown between attempts + a hard attempt cap per outage, then it gives
#     up and falls back to the existing Telegram alert (no thrash loop).
INTL_TRACKER_SCRIPT = HERE / "international_regime_tracker.py"
INTL_TRACKER_LOG = PROJECT_ROOT / "_intl_tracker.log"
INTL_TRACKER_ERR = PROJECT_ROOT / "_intl_tracker.err"


def _resolve_pythonw() -> str:
    """Interpreter to relaunch the tracker with.

    Use the SAME interpreter the watchdog is running under (sys.executable),
    preferring its windowless pythonw.exe sibling. This is critical on this box:
    bare 'pythonw' on PATH can resolve to a different Python that lacks the
    stack's packages (ib_insync etc.), especially under elevation. Tying the
    relaunch to sys.executable guarantees the tracker gets the same env.
    """
    exe = sys.executable or "pythonw"
    try:
        cand = os.path.join(os.path.dirname(exe), "pythonw.exe")
        if os.path.exists(cand):
            return cand
    except Exception:
        pass
    return exe


PYTHONW = _resolve_pythonw()
IB_HOST = os.getenv("IB_HOST", "127.0.0.1")
IB_PORT = int(os.getenv("IB_PORT", "4002") or "4002")

SELF_HEAL_ENABLED = True
# 2026-07-02: raised 180 -> 900. The tracker needs ~10 min of samples to
# classify a regime after any restart, so a 3-min fuse kept killing it
# mid-warmup (restart loop, never classified). In-process reconnect
# (ib_conn.ResilientIB) is the primary healer now; this path is a backstop
# for a tracker that is truly wedged, and 15 min is soon enough for that.
REMEDIATION_AFTER_SEC = 900          # gate closed >=15 min before first restart
REMEDIATION_COOLDOWN_SEC = 300       # >=5 min between restart attempts (warm-up room)
MAX_REMEDIATION_ATTEMPTS = 3         # per outage, then alert-only
CLIENTID_RELEASE_WAIT_SEC = 6        # let IB Gateway release clientId 142
REMEDIATION_WINDOWS_ET = (           # wider front edge than GATE windows: heal before RTH open
    (dtime(3, 0),  dtime(5, 30)),    # overnight / premarket bands
    (dtime(9, 10), dtime(16, 15)),   # pre-open warm-up + RTH + post-close grace
)

# ----------------------------------------------------------------------------
# Stack-wide reconnect: relaunch ALL stranded IB daemons after a Gateway bounce
# (added 2026-06-27)
# ----------------------------------------------------------------------------
# Failure mode: when IB Gateway restarts (nightly AutoRestartTime, or any
# bounce), every daemon's API socket drops and they do NOT reconnect on their
# own — they sit alive-but-"Not connected" forever. Symptom: Gateway is UP
# (4002 reachable) yet ZERO clients are established on 4002 while the daemon
# processes are still alive. That unambiguous signature triggers a one-shot
# relaunch of the IB daemons so they reconnect. Re-warm (~1-3 min) is harmless
# overnight before the open. Elevation-free: counts connections via psutil.
RECONNECT_ENABLED = True
RECONNECT_GRACE_SEC = 90        # require stranded for this long (avoid acting mid-reconnect)
RECONNECT_COOLDOWN_SEC = 240    # min seconds between reconnect sweeps
MAX_RECONNECT_ATTEMPTS = 3      # per outage, then alert-only
# IB-connected python daemons to relaunch: (registry_name, script, log_base)
IB_PY_DAEMONS = (
    ("intl_regime_tracker", "international_regime_tracker.py", "_intl_tracker"),
    ("vix_brain",           "vix_mean_revert_brain.py",        "_vix_brain"),
    ("vix_overnight_gap",   "vix_overnight_gap.py",            "_overnight_gap"),
    ("antigravity_scanner", "antigravity_scanner.py",          "_antigravity"),
)
SNIPER_PATHS = (
    PROJECT_ROOT / "sniper" / "target" / "release" / "athena_sniper.exe",
    PROJECT_ROOT / "sniper" / "target" / "debug" / "athena_sniper.exe",
)

# ----------------------------------------------------------------------------
# Cold-start dead always-on daemons (added 2026-06-28)
# ----------------------------------------------------------------------------
# The reconnect/self-heal paths above only revive daemons that are ALIVE but
# stranded. This path revives a daemon whose PROCESS is fully GONE. Scope is the
# always-on set ONLY — never the window-gated brains (vix_brain runs
# 09:15-17:05, vix_overnight_gap 20:00-09:35; their scheduled tasks + killers
# own them). IB-dependent daemons are only cold-started when Gateway (4002) is
# reachable. Capped + cooled-down per daemon so one that can't stay up never
# thrashes — after the cap it falls back to the existing process-DOWN alert.
COLD_START_ENABLED = True
COLD_START_COOLDOWN_SEC = 300        # >= 5 min between attempts for a given daemon
MAX_COLD_START_ATTEMPTS = 5          # per outage, then alert-only
# (registry_name, script | None for the native binary, log_base, needs_ib)
COLD_START_DAEMONS = (
    ("intl_regime_tracker",   "international_regime_tracker.py", "_intl_tracker",     True),
    ("athena_sniper",         None,                             "_sniper",           True),
    ("session_reporter",      "session_reporter.py",            "_session_reporter", False),
    ("regime_trans_detector", "regime_transition_detector.py",  "_regime_trans",     False),
    ("antigravity_scanner",   "antigravity_scanner.py",         "_antigravity",      True),
)

# ----------------------------------------------------------------------------
# Gateway guardian (added 2026-06-29)
# ----------------------------------------------------------------------------
# The nightly IBC/Gateway restart (~23:45) can leave the Gateway fully DOWN —
# 4002 not listening, no ibgateway/IBC process to self-restart — and NOTHING
# else relaunches it outside RTH (the reconnect/self-heal paths all require
# 4002 to already be UP, and the PowerShell watchdog v2 only recovers during
# RTH). This guardian runs 24/7 in the always-on watchdog: if 4002 is not
# reachable, it relaunches IBC+Gateway via the existing cycle script. Capped +
# cooldown + Telegram so it never thrashes.
GATEWAY_GUARDIAN_ENABLED = True
GATEWAY_CYCLE_BAT = r"C:\IBC\athena_gateway_cycle.bat"
GW_DOWN_CONFIRM_SEC = 120        # 4002 down >= this before acting (ride out a normal restart)
GW_CYCLE_COOLDOWN_SEC = 300      # >= 5 min between cycle attempts (login takes ~1-2 min)
MAX_GW_CYCLE_ATTEMPTS = 4        # per outage, then alert-only

# ----------------------------------------------------------------------------
# Module-requested Gateway cycles (added 2026-07-02)
# ----------------------------------------------------------------------------
# The brains now run in-process ResilientIB managers (brain/ib_conn.py) that
# reconnect on their own. When a module's reconnect attempts keep failing it
# atomically writes _gw_cycle_request.json and keeps retrying. This is the
# OTHER half of the guardian: maybe_guard_gateway fires when 4002 is DOWN;
# this fires when 4002 looks UP but a module proved the API session is rotten
# (half-dead socket — invisible to every port/connection-count check).
# Module requests, watchdog executes: one authority, caps + cooldowns live here.
MODREQ_ENABLED = True
MODREQ_PATH = PROJECT_ROOT / "_gw_cycle_request.json"
MODREQ_FRESH_SEC = 900           # ignore (and clean up) requests older than this
MODREQ_COOLDOWN_SEC = 900        # min between honored module-requested cycles
MODREQ_MAX_PER_DAY = 3           # then alert-only until the ET date rolls

# ----------------------------------------------------------------------------
# State-file liveness (added 2026-06-29)
# ----------------------------------------------------------------------------
# Daemons launched by the S4U scheduled tasks run in a session whose command
# line the in-session watchdog cannot read, so psutil reports them ABSENT even
# while they are alive and working. That caused false "DOWN" alerts AND made
# cold-start spawn doomed duplicate trackers that collide on clientId 142
# (apiStart TimeoutError). The fix: treat a daemon as ALIVE when its own output
# file is fresh — session-independent proof the process is running. A fresh
# intl_regime_profile.json means the tracker is alive regardless of visibility.
STATE_FILE_LIVENESS = {
    "intl_regime_tracker": (PROJECT_ROOT / "intl_regime_profile.json", 150),
    "vix_brain":           (PROJECT_ROOT / "_vix_brain_state.json",     150),
    "vix_overnight_gap":   (PROJECT_ROOT / "_vix_overnight_state.json", 150),
    "antigravity_scanner": (PROJECT_ROOT / "_antigravity_state.json",   150),
}


def _statefile_fresh(name: str) -> bool:
    """True if the daemon's output/state file exists and is fresh. Never raises."""
    try:
        spec = STATE_FILE_LIVENESS.get(name)
        if not spec:
            return False
        path, max_age = spec
        if not path.exists():
            return False
        return (time.time() - path.stat().st_mtime) <= max_age
    except Exception:
        return False


# ----------------------------------------------------------------------------
# Singleton lock
# ----------------------------------------------------------------------------
def acquire_lock() -> bool:
    """Returns True if lock acquired; False if another watchdog appears alive."""
    if LOCK_PATH.exists():
        try:
            existing_pid = int(LOCK_PATH.read_text().strip())
            if psutil.pid_exists(existing_pid):
                # Confirm the process is actually a python running watchdog
                try:
                    p = psutil.Process(existing_pid)
                    cmd = " ".join(p.cmdline() or [])
                    if "watchdog.py" in cmd:
                        print(f"[WATCHDOG] Another instance already running (pid {existing_pid}). Exiting.")
                        return False
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
        except Exception:
            pass
    try:
        LOCK_PATH.write_text(str(os.getpid()))
        atexit.register(_release_lock)
        return True
    except Exception as e:
        print(f"[WATCHDOG] Could not write lockfile: {e}")
        return False


def _release_lock():
    try:
        if LOCK_PATH.exists():
            LOCK_PATH.unlink()
    except Exception:
        pass


# ----------------------------------------------------------------------------
# Telegram
# ----------------------------------------------------------------------------
def send_telegram(text: str) -> bool:
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print(f"[WATCHDOG] Telegram creds missing — would have sent: {text}")
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT_ID, "text": text},
            timeout=8,
        )
        if r.status_code == 200:
            return True
        print(f"[WATCHDOG] Telegram HTTP {r.status_code}: {r.text[:200]}")
        return False
    except Exception as e:
        print(f"[WATCHDOG] Telegram dispatch failed: {e}")
        return False


# ----------------------------------------------------------------------------
# Process scan
# ----------------------------------------------------------------------------
def scan_processes() -> dict:
    """Returns {friendly_name: (pid|None, cmdline|None)}."""
    found = {name: (None, None) for name in PROCESS_REGISTRY}
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            nm = (proc.info.get("name") or "").lower()
            cmd = " ".join(proc.info.get("cmdline") or [])
            # Accept any python-like exe: python.exe, pythonw.exe, python3.13.exe, etc.
            is_python = nm.startswith("python") and (nm.endswith(".exe") or nm in ("python", "python3"))
            for fname, needle in PROCESS_REGISTRY.items():
                if found[fname][0] is not None:
                    continue
                if fname in BINARY_PROCS:
                    # Native binary (e.g. Rust athena_sniper.exe): match the
                    # process name or cmdline regardless of the python gate.
                    if needle in nm or needle in cmd:
                        found[fname] = (proc.info["pid"], cmd or nm)
                elif is_python and needle in cmd:
                    found[fname] = (proc.info["pid"], cmd)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return found


# ----------------------------------------------------------------------------
# Persistent state
# ----------------------------------------------------------------------------
def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text())
        except Exception:
            pass
    return {
        "miss_counts": {name: 0 for name in PROCESS_REGISTRY},
        "down_alerted": {name: False for name in PROCESS_REGISTRY},
        "last_seen": {name: None for name in PROCESS_REGISTRY},
        "last_heartbeat_date": None,
        # Semantic trade-gate state (added 2026-06-03)
        "gate_last_enabled_iso": None,    # ISO ts of most recent enable_trading=True
        "gate_alerted": False,            # have we sent a CLOSED alert for current outage?
        # Self-heal state (added 2026-06-26)
        "intl_restart_attempts": 0,       # restart attempts in the CURRENT outage
        "intl_last_restart_iso": None,    # ISO ts of most recent auto-restart
        "intl_heal_failed_alerted": False,# sent the "gave up after N attempts" alert?
        # Stack-wide reconnect state (added 2026-06-27)
        "stranded_since": None,           # ISO ts when 4002-up-but-0-clients began
        "reconnect_attempts": 0,          # relaunch sweeps in the CURRENT outage
        "reconnect_last_iso": None,       # ISO ts of most recent sweep
        "reconnect_failed_alerted": False,# sent the "gave up" alert?
        # Cold-start state (added 2026-06-28) — per-daemon attempt counters
        "coldstart_attempts": {},         # {daemon_name: attempts_this_outage}
        "coldstart_last_iso": {},         # {daemon_name: ISO ts of last attempt}
        # Gateway guardian state (added 2026-06-29)
        "gw_down_since": None,             # ISO ts when 4002 first seen down
        "gw_cycle_attempts": 0,            # IBC cycle attempts in the current outage
        "gw_cycle_last_iso": None,         # ISO ts of most recent cycle attempt
        "gw_cycle_failed_alerted": False,  # sent the "gave up" alert?
    }


def save_state(state: dict) -> None:
    try:
        STATE_PATH.write_text(json.dumps(state, indent=2, default=str))
    except Exception as e:
        print(f"[WATCHDOG] Could not save state: {e}")


# ----------------------------------------------------------------------------
# Main loop
# ----------------------------------------------------------------------------
def maybe_daily_heartbeat(state: dict, found: dict) -> None:
    now_et = datetime.now(EST)
    today_str = now_et.strftime("%Y-%m-%d")
    if state.get("last_heartbeat_date") == today_str:
        return
    target = now_et.replace(
        hour=DAILY_HEARTBEAT_TIME.hour,
        minute=DAILY_HEARTBEAT_TIME.minute,
        second=0,
        microsecond=0,
    )
    delta = abs((now_et - target).total_seconds())
    if delta > HEARTBEAT_WINDOW_SEC:
        # Only fire within window; if window already passed for today, mark
        # heartbeat consumed so we don't fire late and don't fire next minute.
        if now_et > target and delta > HEARTBEAT_WINDOW_SEC:
            # Window already past — still mark so we don't spam later
            state["last_heartbeat_date"] = today_str
        return
    alive = [n for n, (pid, _) in found.items() if pid]
    dead = [n for n, (pid, _) in found.items() if pid is None]
    msg = (
        f"[ATHENA] Daily heartbeat {now_et.strftime('%Y-%m-%d %H:%M ET')}\n"
        f"  alive ({len(alive)}/{len(PROCESS_REGISTRY)}): {', '.join(alive) or 'none'}\n"
        f"  down: {', '.join(dead) or 'none'}"
    )
    send_telegram(msg)
    state["last_heartbeat_date"] = today_str


def fmt_duration(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h {(seconds % 3600) // 60}m"
    return f"{seconds // 86400}d {(seconds % 86400) // 3600}h"


def _in_gate_active_window(now_et: datetime) -> bool:
    """True if current ET time is inside any window where we expect trading enabled."""
    # Skip weekends (Sat=5, Sun=6)
    if now_et.weekday() >= 5:
        return False
    t = now_et.time()
    for start, end in GATE_ACTIVE_WINDOWS_ET:
        if start <= t <= end:
            return True
    return False


def _read_intl_mirror() -> dict | None:
    """Return parsed mirror JSON or None on any failure (never raises)."""
    try:
        if not INTL_MIRROR_PATH.exists():
            return None
        return json.loads(INTL_MIRROR_PATH.read_text())
    except Exception:
        return None


def check_trade_gate(state: dict, now_et: datetime) -> None:
    """Semantic alert: trade gate stuck CLOSED during an active window.

    Reads intl_regime_profile.json and tracks how long enable_trading has been
    False. Fires a Telegram alert once per outage if gating exceeds
    GATE_CLOSED_ALERT_AFTER_SEC during an active window. Sends a paired REOPENED
    alert on the recovery transition.
    """
    mirror = _read_intl_mirror()
    if mirror is None:
        return  # missing/unparseable — process watcher will handle tracker death

    try:
        enable_trading = bool(mirror.get("profile", {}).get("enable_trading", False))
        regime = mirror.get("regime", "?")
        sides = mirror.get("profile", {}).get("allowed_sides", []) or []
        degenerate = bool(mirror.get("evidence", {}).get("degenerate", False))
        warming_up = "warming" in str(mirror.get("regime_label", "")).lower()
        mirror_mtime = INTL_MIRROR_PATH.stat().st_mtime
        mirror_age_s = max(0.0, time.time() - mirror_mtime)
    except Exception:
        return

    if enable_trading:
        # Gate is open. Record time, send REOPENED alert if we previously alerted CLOSED.
        state["gate_last_enabled_iso"] = now_et.isoformat()
        if state.get("gate_alerted"):
            send_telegram(
                f"[ATHENA] Trade gate REOPENED — regime={regime}, "
                f"sides={sides}."
            )
            state["gate_alerted"] = False
        # Outage over — reset self-heal counters for the next one.
        state["intl_restart_attempts"] = 0
        state["intl_heal_failed_alerted"] = False
        return

    # Gate is closed. Only consider alerting during an active window.
    if not _in_gate_active_window(now_et):
        return

    last_enabled_iso = state.get("gate_last_enabled_iso")
    if not last_enabled_iso:
        # Never seen it open since watchdog started — anchor "now" so we don't
        # alert instantly on watchdog boot; we want >=10 min of OBSERVED closure.
        state["gate_last_enabled_iso"] = now_et.isoformat()
        return

    try:
        last_dt = datetime.fromisoformat(last_enabled_iso)
    except Exception:
        state["gate_last_enabled_iso"] = now_et.isoformat()
        return

    closed_for = (now_et - last_dt).total_seconds()
    if closed_for < GATE_CLOSED_ALERT_AFTER_SEC:
        return
    if state.get("gate_alerted"):
        return  # already alerted for this outage

    send_telegram(
        f"[ATHENA] Trade gate CLOSED during RTH — "
        f"regime={regime}, degenerate={degenerate}, warming_up={warming_up}, "
        f"mirror_age={int(mirror_age_s)}s. "
        f"Brain has been blocked for {fmt_duration(closed_for)}."
    )
    state["gate_alerted"] = True


def _tcp_open(host: str, port: int, timeout: float = 2.0) -> bool:
    """True if a TCP connect to host:port succeeds within timeout. Never raises."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def _in_remediation_window(now_et: datetime) -> bool:
    """True if now is inside a window where we should auto-heal the tracker."""
    if now_et.weekday() >= 5:   # weekends: no equity feed expected
        return False
    t = now_et.time()
    for start, end in REMEDIATION_WINDOWS_ET:
        if start <= t <= end:
            return True
    return False


def _count_established_4002() -> int:
    """Count ESTABLISHED loopback connections to IB_PORT. -1 on failure (unknown).

    Elevation-free: own-user connections are visible to psutil non-elevated.
    """
    try:
        n = 0
        for c in psutil.net_connections(kind="inet"):
            try:
                if (c.status == psutil.CONN_ESTABLISHED and c.raddr
                        and c.raddr.port == IB_PORT
                        and c.raddr.ip in ("127.0.0.1", "::1")):
                    n += 1
            except Exception:
                continue
        return n
    except Exception:
        return -1


def _relaunch_py(script: str, log_base: str) -> bool:
    """Kill any python daemon matching `script` (by cmdline) and relaunch it
    hidden with the watchdog's own interpreter. Logs appended. Never raises."""
    try:
        for proc in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                nm = (proc.info.get("name") or "").lower()
                if not nm.startswith("python"):
                    continue
                cmd = " ".join(proc.info.get("cmdline") or [])
                if script in cmd:
                    proc.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
        time.sleep(CLIENTID_RELEASE_WAIT_SEC)  # let IB release the clientId
        creationflags = 0x08000000  # CREATE_NO_WINDOW
        out = open(PROJECT_ROOT / f"{log_base}.log", "ab")
        err = open(PROJECT_ROOT / f"{log_base}.err", "ab")
        subprocess.Popen(
            [PYTHONW, "-X", "utf8", str(HERE / script)],
            cwd=str(PROJECT_ROOT),
            stdout=out, stderr=err,
            creationflags=creationflags, close_fds=True,
        )
        return True
    except Exception as e:
        print(f"[WATCHDOG] relaunch failed for {script}: {e}")
        return False


def _cold_start_py(script: str, log_base: str) -> bool:
    """Spawn a python daemon that is currently DOWN (no kill step). Never raises."""
    try:
        creationflags = 0x08000000  # CREATE_NO_WINDOW
        out = open(PROJECT_ROOT / f"{log_base}.log", "ab")
        err = open(PROJECT_ROOT / f"{log_base}.err", "ab")
        subprocess.Popen(
            [PYTHONW, "-X", "utf8", str(HERE / script)],
            cwd=str(PROJECT_ROOT),
            stdout=out, stderr=err,
            creationflags=creationflags, close_fds=True,
        )
        return True
    except Exception as e:
        print(f"[WATCHDOG] cold-start failed for {script}: {e}")
        return False


def _relaunch_sniper() -> bool:
    """Kill the Rust sniper (by name) and relaunch the first existing binary.
    Returns True if a binary was spawned, False if none found. Never raises."""
    try:
        binary = next((p for p in SNIPER_PATHS if p.exists()), None)
        if binary is None:
            return False
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                if "athena_sniper" in (proc.info.get("name") or "").lower():
                    proc.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
        time.sleep(1)
        creationflags = 0x08000000
        out = open(PROJECT_ROOT / "_sniper.log", "ab")
        err = open(PROJECT_ROOT / "_sniper.err", "ab")
        subprocess.Popen(
            [str(binary)], cwd=str(PROJECT_ROOT),
            stdout=out, stderr=err, creationflags=creationflags, close_fds=True,
        )
        return True
    except Exception as e:
        print(f"[WATCHDOG] sniper relaunch failed: {e}")
        return False


def _restart_intl_tracker() -> bool:
    """Backwards-compatible wrapper used by the intl self-heal path."""
    return _relaunch_py("international_regime_tracker.py", "_intl_tracker")


def maybe_self_heal_intl_tracker(state: dict, now_et: datetime) -> None:
    """Auto-restart the intl tracker when it is STRANDED (alive but dead feed).

    Conditions (all required) before a restart:
      - self-heal enabled
      - inside a remediation window
      - IB Gateway API reachable on 4002 (else restarting can't help -> alert-only)
      - mirror says enable_trading=false AND (regime==UNKNOWN or evidence degenerate)
      - gate observed closed for >= REMEDIATION_AFTER_SEC
      - cooldown since last attempt elapsed
      - under the per-outage attempt cap (else fall back to alert)
    Never raises.
    """
    if not SELF_HEAL_ENABLED:
        return
    if not _in_remediation_window(now_et):
        return

    mirror = _read_intl_mirror()
    if mirror is None:
        return  # missing/unparseable -> process watcher handles a dead tracker

    try:
        enable_trading = bool(mirror.get("profile", {}).get("enable_trading", False))
        regime = mirror.get("regime", "?")
        degenerate = bool(mirror.get("evidence", {}).get("degenerate", False))
    except Exception:
        return

    if enable_trading:
        return  # healthy; check_trade_gate handles the reset of heal counters

    # Only the stranded-feed signature is auto-healable.
    if not (str(regime).upper() == "UNKNOWN" or degenerate):
        return

    # If the Gateway API itself is down, restarting the tracker won't help.
    # Leave it to the existing alert path (and the operator / Gateway login).
    if not _tcp_open(IB_HOST, IB_PORT):
        return

    # Require sustained, observed closure (also avoids acting on watchdog boot).
    last_enabled_iso = state.get("gate_last_enabled_iso")
    if not last_enabled_iso:
        return  # check_trade_gate anchors this; wait one cycle
    try:
        closed_for = (now_et - datetime.fromisoformat(last_enabled_iso)).total_seconds()
    except Exception:
        return
    if closed_for < REMEDIATION_AFTER_SEC:
        return

    attempts = int(state.get("intl_restart_attempts", 0) or 0)

    # Attempt cap reached -> give up, alert once, let the human take over.
    if attempts >= MAX_REMEDIATION_ATTEMPTS:
        if not state.get("intl_heal_failed_alerted"):
            send_telegram(
                f"[ATHENA] Auto-heal GAVE UP — intl tracker still stranded "
                f"(regime={regime}) after {attempts} restart attempts over "
                f"{fmt_duration(closed_for)}. 4002 is up, so this needs a manual "
                f"look (RESTART_INTL_TRACKER.bat / check IB Gateway / logs)."
            )
            state["intl_heal_failed_alerted"] = True
        return

    # Respect cooldown between attempts.
    last_restart_iso = state.get("intl_last_restart_iso")
    if last_restart_iso:
        try:
            since = (now_et - datetime.fromisoformat(last_restart_iso)).total_seconds()
            if since < REMEDIATION_COOLDOWN_SEC:
                return
        except Exception:
            pass

    # Do the restart.
    attempt_no = attempts + 1
    ok = _restart_intl_tracker()
    state["intl_restart_attempts"] = attempt_no
    state["intl_last_restart_iso"] = now_et.isoformat()
    if ok:
        send_telegram(
            f"[ATHENA] Auto-heal: intl tracker stranded (regime={regime}, "
            f"gate closed {fmt_duration(closed_for)}, 4002 up). Restarted tracker "
            f"(attempt {attempt_no}/{MAX_REMEDIATION_ATTEMPTS}); feed should warm up "
            f"in ~1-3 min."
        )
    else:
        send_telegram(
            f"[ATHENA] Auto-heal attempt {attempt_no}/{MAX_REMEDIATION_ATTEMPTS} "
            f"FAILED to spawn intl tracker — see _watchdog.err."
        )


def maybe_reconnect_stranded(state: dict, now_et: datetime, found: dict) -> None:
    """Relaunch ALL IB daemons after a Gateway bounce stranded them.

    Trigger signature (unambiguous): Gateway API is UP (4002 reachable) AND zero
    ESTABLISHED clients on 4002, while at least one IB daemon process is alive.
    That only happens when the Gateway restarted and the daemons (which do not
    reconnect their own socket) are sitting "Not connected".

    Guards: sustained for RECONNECT_GRACE_SEC (so we don't act during a normal
    brief reconnect), cooldown between sweeps, hard attempt cap then alert-only.
    Resets the moment any client is established again. Never raises.
    """
    if not RECONNECT_ENABLED:
        return
    try:
        # Gateway must be UP — if it's down, reconnecting can't help (handled elsewhere).
        if not _tcp_open(IB_HOST, IB_PORT):
            state["stranded_since"] = None
            return

        est = _count_established_4002()
        if est < 0:
            return  # couldn't read connections this cycle; try again later

        alive_ib = [name for (name, _s, _l) in IB_PY_DAEMONS
                    if found.get(name, (None,))[0] is not None]

        healthy = est > 0
        stranded = (est == 0 and len(alive_ib) >= 1)

        if healthy or not stranded:
            # Recovered (or nothing to do) — clear outage state.
            state["stranded_since"] = None
            state["reconnect_attempts"] = 0
            state["reconnect_failed_alerted"] = False
            return

        # Stranded. Require it to persist for the grace period.
        if not state.get("stranded_since"):
            state["stranded_since"] = now_et.isoformat()
            return
        try:
            stranded_for = (now_et - datetime.fromisoformat(state["stranded_since"])).total_seconds()
        except Exception:
            state["stranded_since"] = now_et.isoformat()
            return
        if stranded_for < RECONNECT_GRACE_SEC:
            return

        attempts = int(state.get("reconnect_attempts", 0) or 0)
        if attempts >= MAX_RECONNECT_ATTEMPTS:
            if not state.get("reconnect_failed_alerted"):
                send_telegram(
                    f"[ATHENA] Stack reconnect GAVE UP — 4002 up but 0 clients after "
                    f"{attempts} relaunch sweeps ({fmt_duration(stranded_for)}). "
                    f"Daemons alive: {', '.join(alive_ib)}. Needs a manual look."
                )
                state["reconnect_failed_alerted"] = True
            return

        # Respect cooldown between sweeps.
        last_iso = state.get("reconnect_last_iso")
        if last_iso:
            try:
                if (now_et - datetime.fromisoformat(last_iso)).total_seconds() < RECONNECT_COOLDOWN_SEC:
                    return
            except Exception:
                pass

        # Do the sweep: relaunch every alive IB python daemon + the sniper.
        attempt_no = attempts + 1
        relaunched = []
        for (name, script, log_base) in IB_PY_DAEMONS:
            if found.get(name, (None,))[0] is not None:
                if _relaunch_py(script, log_base):
                    relaunched.append(name)
        if _relaunch_sniper():
            relaunched.append("athena_sniper")

        state["reconnect_attempts"] = attempt_no
        state["reconnect_last_iso"] = now_et.isoformat()
        send_telegram(
            f"[ATHENA] Gateway bounce detected (4002 up, 0 clients). Relaunched "
            f"{', '.join(relaunched) or 'nothing'} to reconnect "
            f"(sweep {attempt_no}/{MAX_RECONNECT_ATTEMPTS}); feeds warm up ~1-3 min."
        )
    except Exception as e:
        print(f"[WATCHDOG] reconnect sweep error: {e}")


def maybe_cold_start_dead(state: dict, now_et: datetime, found: dict) -> None:
    """Relaunch any always-on daemon whose process is fully GONE. Never raises.

    Distinct from maybe_reconnect_stranded (alive-but-no-feed) and
    maybe_self_heal_intl_tracker (tracker stranded). Window-gated brains are
    deliberately excluded — their schedule owns start/stop. Per-daemon cooldown
    + attempt cap prevent thrash; after the cap the existing DOWN alert stands.
    """
    if not COLD_START_ENABLED:
        return
    try:
        cs_attempts = state.setdefault("coldstart_attempts", {})
        cs_last = state.setdefault("coldstart_last_iso", {})
        gateway_up = None  # probed lazily, only if an IB daemon is actually down

        for (name, script, log_base, needs_ib) in COLD_START_DAEMONS:
            pid = found.get(name, (None, None))[0]
            if pid is not None:
                cs_attempts[name] = 0          # alive -> reset outage counter
                continue

            # Same confirmation the DOWN alert uses (~3 min): don't fight a
            # daemon another path (reconnect/self-heal/scheduler) is restarting.
            if state["miss_counts"].get(name, 0) < DOWN_CONFIRM_CHECKS:
                continue

            if needs_ib:
                if gateway_up is None:
                    gateway_up = _tcp_open(IB_HOST, IB_PORT)
                if not gateway_up:
                    continue               # can't help while Gateway is down

            attempts = int(cs_attempts.get(name, 0) or 0)
            if attempts >= MAX_COLD_START_ATTEMPTS:
                continue                   # gave up; rely on the DOWN alert

            last_iso = cs_last.get(name)
            if last_iso:
                try:
                    if (now_et - datetime.fromisoformat(last_iso)).total_seconds() < COLD_START_COOLDOWN_SEC:
                        continue
                except Exception:
                    pass

            ok = _relaunch_sniper() if name == "athena_sniper" else _cold_start_py(script, log_base)
            cs_attempts[name] = attempts + 1
            cs_last[name] = now_et.isoformat()
            if ok:
                send_telegram(
                    f"[ATHENA] Cold-start: {name} was DOWN — relaunched "
                    f"(attempt {attempts + 1}/{MAX_COLD_START_ATTEMPTS})."
                )
    except Exception as e:
        print(f"[WATCHDOG] cold-start sweep error: {e}")


def _cycle_gateway() -> bool:
    """Relaunch IBC+Gateway via the existing cycle script. Never raises."""
    try:
        if not os.path.exists(GATEWAY_CYCLE_BAT):
            print(f"[WATCHDOG] gateway cycle bat not found: {GATEWAY_CYCLE_BAT}")
            return False
        subprocess.Popen(
            ["cmd", "/c", GATEWAY_CYCLE_BAT],
            creationflags=0x08000000,  # CREATE_NO_WINDOW
            close_fds=True,
        )
        return True
    except Exception as e:
        print(f"[WATCHDOG] gateway cycle failed: {e}")
        return False


def maybe_guard_gateway(state: dict, now_et: datetime) -> None:
    """Relaunch IBC+Gateway whenever 4002 is not reachable. Runs 24/7. Never raises.

    This is the piece that was missing: reconnect/self-heal only help once the
    Gateway is UP. If the Gateway itself is down (e.g. the nightly IBC restart
    left it dead), this brings it back at any hour. Capped + cooled-down.
    """
    if not GATEWAY_GUARDIAN_ENABLED:
        return
    try:
        if _tcp_open(IB_HOST, IB_PORT):
            # Gateway up — clear any outage state.
            if state.get("gw_down_since"):
                send_telegram("[ATHENA] Gateway back UP (4002 reachable).")
            state["gw_down_since"] = None
            state["gw_cycle_attempts"] = 0
            state["gw_cycle_failed_alerted"] = False
            return

        # Gateway down.
        if not state.get("gw_down_since"):
            state["gw_down_since"] = now_et.isoformat()
            return
        try:
            down_for = (now_et - datetime.fromisoformat(state["gw_down_since"])).total_seconds()
        except Exception:
            state["gw_down_since"] = now_et.isoformat()
            return
        if down_for < GW_DOWN_CONFIRM_SEC:
            return  # ride out a normal brief restart

        attempts = int(state.get("gw_cycle_attempts", 0) or 0)
        if attempts >= MAX_GW_CYCLE_ATTEMPTS:
            if not state.get("gw_cycle_failed_alerted"):
                send_telegram(
                    f"[ATHENA] Gateway DOWN (4002) — auto-cycle GAVE UP after "
                    f"{attempts} attempts over {fmt_duration(down_for)}. IBC needs a manual look."
                )
                state["gw_cycle_failed_alerted"] = True
            return

        last_iso = state.get("gw_cycle_last_iso")
        if last_iso:
            try:
                if (now_et - datetime.fromisoformat(last_iso)).total_seconds() < GW_CYCLE_COOLDOWN_SEC:
                    return
            except Exception:
                pass

        ok = _cycle_gateway()
        state["gw_cycle_attempts"] = attempts + 1
        state["gw_cycle_last_iso"] = now_et.isoformat()
        if ok:
            send_telegram(
                f"[ATHENA] Gateway DOWN — 4002 unreachable for {fmt_duration(down_for)}. "
                f"Relaunching IBC+Gateway via cycle script "
                f"(attempt {attempts + 1}/{MAX_GW_CYCLE_ATTEMPTS}); ~1-2 min to login."
            )
        else:
            send_telegram(
                f"[ATHENA] Gateway DOWN — failed to launch the IBC cycle script "
                f"(attempt {attempts + 1}). See _watchdog.err."
            )
    except Exception as e:
        print(f"[WATCHDOG] gateway guardian error: {e}")


def maybe_module_cycle_request(state: dict, now_et: datetime) -> None:
    """Honor a Gateway-cycle request raised by a brain's ResilientIB. Never raises.

    Only a module can detect its own rotten session (isConnected()=True, feed
    dead, reconnects failing); only the watchdog gets to bounce the Gateway.
    Guards: freshness, per-request dedupe (by ts), cooldown between honored
    cycles, and a hard daily cap with a single alert when it's spent.
    """
    if not MODREQ_ENABLED:
        return
    try:
        # Daily counter roll (ET date).
        today = now_et.strftime("%Y-%m-%d")
        if state.get("modreq_count_date") != today:
            state["modreq_count_date"] = today
            state["modreq_count"] = 0
            state["modreq_cap_alerted"] = False

        if not MODREQ_PATH.exists():
            return
        try:
            req = json.loads(MODREQ_PATH.read_text())
        except Exception:
            MODREQ_PATH.unlink(missing_ok=True)   # unparseable — discard
            return

        req_ts = float(req.get("ts", 0) or 0)
        module = str(req.get("module", "?"))
        reason = str(req.get("reason", "?"))[:200]

        # If 4002 is fully DOWN this is maybe_guard_gateway's case — let it
        # own the cycle (two paths launching the cycle script within seconds
        # would kill each other's login). Leave the flag: if the module is
        # still stuck once the Gateway is back up, we honor it then; if the
        # module recovered, the flag goes stale and gets cleaned below.
        if not _tcp_open(IB_HOST, IB_PORT):
            return

        # Stale request (module may have recovered long ago) — clean up.
        if (time.time() - req_ts) > MODREQ_FRESH_SEC:
            MODREQ_PATH.unlink(missing_ok=True)
            return

        # Already handled this exact request (same ts) — clean up.
        if state.get("modreq_last_handled_ts") == req_ts:
            MODREQ_PATH.unlink(missing_ok=True)
            return

        # Cooldown between honored cycles — leave the flag in place; if the
        # module is still stuck once the cooldown passes, it gets honored then.
        last_iso = state.get("modreq_last_cycle_iso")
        if last_iso:
            try:
                since = (now_et - datetime.fromisoformat(last_iso)).total_seconds()
                if since < MODREQ_COOLDOWN_SEC:
                    return
            except Exception:
                pass

        # Daily cap: repeated rotten sessions mean something deeper is wrong
        # (Gateway JVM memory pressure, IBC login trouble) — stop thrashing.
        if int(state.get("modreq_count", 0) or 0) >= MODREQ_MAX_PER_DAY:
            if not state.get("modreq_cap_alerted"):
                send_telegram(
                    f"[ATHENA] {module} requested a Gateway cycle ({reason}) but "
                    f"the daily cap ({MODREQ_MAX_PER_DAY}) is spent — something "
                    f"deeper is wrong (Gateway memory? IBC login?). Manual look."
                )
                state["modreq_cap_alerted"] = True
            state["modreq_last_handled_ts"] = req_ts
            MODREQ_PATH.unlink(missing_ok=True)
            return

        # Honor it.
        ok = _cycle_gateway()
        state["modreq_last_handled_ts"] = req_ts
        state["modreq_last_cycle_iso"] = now_et.isoformat()
        state["modreq_count"] = int(state.get("modreq_count", 0) or 0) + 1
        MODREQ_PATH.unlink(missing_ok=True)
        if ok:
            send_telegram(
                f"[ATHENA] {module} reported a rotten API session ({reason}). "
                f"Cycling IBC+Gateway on its behalf "
                f"({state['modreq_count']}/{MODREQ_MAX_PER_DAY} today); "
                f"~1-2 min to login, daemons reconnect in-process."
            )
        else:
            send_telegram(
                f"[ATHENA] {module} requested a Gateway cycle ({reason}) but the "
                f"cycle script failed to launch — see _watchdog.err."
            )
    except Exception as e:
        print(f"[WATCHDOG] module cycle request error: {e}")


def main_loop() -> None:
    state = load_state()
    print(f"[WATCHDOG] Online. Monitoring {len(PROCESS_REGISTRY)} processes: "
          f"{', '.join(PROCESS_REGISTRY.keys())}")
    send_telegram(
        f"[ATHENA] Watchdog online — monitoring {len(PROCESS_REGISTRY)} processes "
        f"({', '.join(PROCESS_REGISTRY.keys())}). PID {os.getpid()}."
    )

    while True:
        try:
            now_et = datetime.now(EST)
            found = scan_processes()

            # State-file liveness override: a daemon with a fresh output file is
            # alive even if its process is invisible to us (S4U/cross-session).
            # Sentinel pid -1 = "alive, pid unknown". Stops false DOWN alerts and
            # prevents cold-start from spawning doomed duplicates (clientId 142).
            for _nm in STATE_FILE_LIVENESS:
                if found.get(_nm, (None, None))[0] is None and _statefile_fresh(_nm):
                    found[_nm] = (-1, "alive:state-file-fresh")

            for name in PROCESS_REGISTRY:
                pid, _cmd = found[name]
                if pid is not None:
                    # Alive
                    state["last_seen"][name] = now_et.isoformat()
                    if state["down_alerted"].get(name):
                        send_telegram(
                            f"[ATHENA] {name} is back online — pid {pid}."
                        )
                        state["down_alerted"][name] = False
                    state["miss_counts"][name] = 0
                else:
                    # Missing this scan.
                    # 2026-07-02: a window-gated brain asleep on schedule is
                    # NOT down — hold the miss counter at zero, no alert.
                    # (Kills the nightly "vix_brain DOWN" Telegram noise.)
                    if _brain_scheduled_off(name, now_et):
                        state["miss_counts"][name] = 0
                        continue
                    state["miss_counts"][name] = state["miss_counts"].get(name, 0) + 1
                    if (
                        state["miss_counts"][name] >= DOWN_CONFIRM_CHECKS
                        and not state["down_alerted"].get(name)
                    ):
                        last_seen = state["last_seen"].get(name)
                        if last_seen:
                            try:
                                last_dt = datetime.fromisoformat(last_seen)
                                lost = fmt_duration((now_et - last_dt).total_seconds())
                                ls_str = last_dt.strftime("%Y-%m-%d %H:%M ET")
                            except Exception:
                                lost = "?"
                                ls_str = last_seen
                        else:
                            lost = "n/a"
                            ls_str = "never seen by watchdog"
                        send_telegram(
                            f"[ATHENA] {name} appears to be DOWN — "
                            f"last seen {ls_str}, lost {lost} ago."
                        )
                        state["down_alerted"][name] = True

            maybe_guard_gateway(state, now_et)
            maybe_module_cycle_request(state, now_et)
            check_trade_gate(state, now_et)
            maybe_reconnect_stranded(state, now_et, found)
            maybe_self_heal_intl_tracker(state, now_et)
            maybe_cold_start_dead(state, now_et, found)
            maybe_daily_heartbeat(state, found)
            save_state(state)

        except Exception as e:
            print(f"[WATCHDOG] loop error: {e}")

        time.sleep(CHECK_INTERVAL_SEC)


if __name__ == "__main__":
    if not acquire_lock():
        sys.exit(0)
    try:
        main_loop()
    except KeyboardInterrupt:
        print("[WATCHDOG] interrupted, exiting cleanly.")
