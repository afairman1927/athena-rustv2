# Athena Autopilot — Hands-Off Wiring (2026-06-28)

Goal: zero manual steps. The correct daemons start and stop on the correct
schedule by themselves; anything that dies is alerted and/or auto-restarted.

## What runs, and when (all ET, machine is on US/Eastern)

| Component | Starts | Stops | Owned by |
|---|---|---|---|
| IB Gateway (paper, 4002) | IBC at boot/login, auto-login (no 2FA) | self-restarts 23:55 nightly | IBC `config.ini` `AutoRestartTime` |
| Intl regime tracker | logon + boot | runs 24/5 | **Athena Stack** task |
| Rust sniper | logon + boot | runs 24/5 | **Athena Stack** task |
| Watchdog (python) | logon + boot | runs 24/7 | **Athena Stack** task |
| Session reporter | logon + boot | runs 24/5 | **Athena Stack** task (NEW) |
| Regime transition detector | logon + boot | runs 24/5 | **Athena Stack** task (NEW) |
| Day hist refresh | 09:14 Mon–Fri | one-shot | Athena Day Hist Refresh |
| Day brain | 09:15 Mon–Fri | self-shut 17:05 (killer 17:30) | Athena Day Brain / Day Killer |
| Night hist refresh | 19:59 Sun–Thu | one-shot | Athena Night Hist Refresh |
| Overnight brain | 20:00 Sun–Thu | self-shut 09:35 (killer 09:45) | Athena Overnight Brain / Overnight Killer |
| EOD learn | 16:30 Mon–Fri + brain's own 17:05 | one-shot | Athena EOD Learn (+ brain) |

The day/overnight brains keep their own precise timed tasks — the Stack task
deliberately does NOT start them, so they only run inside their windows.

## Changes made 2026-06-28

1. **watchdog.py**
   - Retired `athena_api` from monitoring (it was never started by anything →
     perpetual false "DOWN").
   - Added **cold-start**: any always-on daemon found fully dead
     (intl tracker, sniper, session_reporter, regime_transition_detector) is
     relaunched — capped (5/outage) + 5-min cooldown; IB-dependent ones only
     when Gateway 4002 is reachable. Brains are excluded (their schedule owns
     them).
   - Fixed the **.env path**: it was resolving to `athena_protocol\.env` (which
     does not exist), so Telegram alerts/heartbeat silently went nowhere. Now
     loads `RUSTv2\.env` (fallback `RUSTv1\.env`). Telegram works again.

2. **School/autopilot_stack.bat** (new) — guarded, no-pause launcher for the 5
   always-on daemons. Skips anything already running; safe to re-run.

3. **One Athena Stack scheduled task** (logon + boot) replaces the three
   separate Intl Tracker / Sniper / Watchdog tasks. Registered by
   `School/RUN_STACK_SETUP_ADMIN.bat` (self-elevates; admin is required to edit
   Task Scheduler — this is the only manual click).

## The single admin step

Double-click **School\RUN_STACK_SETUP_ADMIN.bat** and approve the UAC prompt
(or it is triggered for you). It registers "Athena Stack" and retires the three
superseded tasks. Re-runnable any time; idempotent.

## Verify / revert

- Verify tasks: `Get-ScheduledTask | ? TaskName -like 'Athena*'`
- Verify daemons: 6 monitored — intl_regime_tracker, vix_brain,
  vix_overnight_gap, athena_sniper, regime_trans_detector, session_reporter.
- Watchdog heartbeat: a daily 08:00 ET Telegram lists alive/down.
- Revert task change: re-run the original `School\install_full_autopilot.ps1`
  (admin), or `Get-ScheduledTask 'Athena Stack' | Unregister-ScheduledTask`.
- Revert watchdog.py: `git diff` / restore from `brain\watchdog.py.bak_*`.

## Known residual (optional, not done)

- The watchdog still treats the window-gated brains as "always expected up", so
  it will Telegram "vix_brain DOWN" after 17:05 and "vix_overnight_gap DOWN"
  after 09:35 each day (normal schedule, not a fault). Making brain monitoring
  schedule-aware would silence that noise. Say the word.
- EOD learn still runs twice (16:30 task + brain 17:05) per your choice.
