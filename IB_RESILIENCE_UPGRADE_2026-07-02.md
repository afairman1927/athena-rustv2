# IB Resilience Upgrade — 2026-07-02

Goal: no manual touch, ever, to keep IBC/Gateway/API sessions alive. The brains
now heal their own connections; the watchdog executes Gateway cycles on request;
ATHENA STATUS shows all of it.

## The failure chain this kills

1. Nightly IBC restart (~23:55) or a heavy-traffic drop kills the API socket
   or just the market-data subscriptions.
2. Old behavior: brains connected ONCE at boot, never reconnected. A half-dead
   socket still reports `isConnected()=True`, so the brain sat alive-but-deaf
   logging `VIX feed silent 100.1m` (see _overnight_gap.err) until its window
   ended. The watchdog's "4002 up + 0 clients" sweep can't see this case.
3. Root cause of the heavy-traffic drops themselves: Gateway ran a 2 GB JVM
   heap. GC pauses under load = disconnects. **Now 4 GB** (box has 32 GB).

## What changed

| File | Change |
|---|---|
| `brain/ib_conn.py` (NEW) | `ResilientIB`: reconnect w/ backoff forever, fresh random clientId per attempt, resubscribe-on-reconnect, `kick()` on feed silence, escalation flag for the watchdog, telemetry for ATHENA STATUS. Prefers **ib_async 2.1.0** (installed 2026-07-02 into the WindowsApps Python the stack uses), falls back to ib_insync. |
| `brain/vix_overnight_gap.py` | Uses ResilientIB. Feed silent > 5 min while quotes expected (GTH 20:25–09:20) → forced reconnect cycle. Conn telemetry in `_vix_overnight_state.json`. |
| `brain/vix_mean_revert_brain.py` | Same, RTH window (09:35–16:10). Telemetry + `last_tick_age_sec` in `_vix_brain_state.json`. |
| `brain/international_regime_tracker.py` | Uses ResilientIB (mktDataType=3 re-applied on every reconnect). Tick-drought resubscribe kept; after 2 failed sweeps → full socket cycle. Fixed clientId 142 retired (random per attempt; env still wins). |
| `brain/watchdog.py` | (a) Honors `_gw_cycle_request.json` from modules — capped 3/day, 15-min cooldown, Telegram, and only when 4002 is UP (down = existing guardian's case). (b) Schedule-aware: window-gated brains asleep on schedule no longer count misses or fire "vix_brain DOWN" Telegram noise. |
| `athena_status_monitor.py` | SLEEP rows for BOTH brains (no more red vix_brain at 3 AM), new FEED column (`feed 4s` / `quiet 3m` / `DEAF 8m` / `recon #4` / `stale 9m`), session-aware footer Brain field (Day vs Ovnt — fixes the stale "DISCONNECTED" mystery), new Heal line (reconnects today, gw cycles, pending requests). |
| `C:\Jts\ibgateway\1045\ibgateway.vmoptions` | `-Xmx2048m` → `-Xmx4096m` (backup: `.bak_20260702`). Takes effect at tonight's 23:55 restart. |
| `requirements.txt` / `INSTALL_IB_ASYNC.bat` | ib_async pinned + installer targeting the stack's interpreter (already run successfully). |

## How the layers stack now

```
tick silence          -> module resubscribes (intl) / kicks its own socket (all)
socket drop           -> ResilientIB reconnects w/ backoff, resubscribes, fresh clientId
reconnects keep failing -> module writes _gw_cycle_request.json
4002 UP + rotten session -> watchdog honors request: cycles IBC+Gateway (capped)
4002 DOWN             -> existing gateway guardian cycles IBC+Gateway (unchanged)
process fully dead    -> existing cold-start / scheduled tasks (unchanged)
```

Brains adopt ib_async automatically at their next scheduled launch (overnight
gap 20:00, day brain 09:15, intl tracker on next watchdog/schedule restart —
or run `RESTART_INTL_TRACKER.bat` / `RESTART_WATCHDOG.bat` to adopt sooner).
Nothing needs to be restarted by hand for correctness; the fallback keeps
current processes running as-is until then.

## Verify after tonight

- `_overnight_gap.err`: on the 23:55 Gateway restart expect
  `[CONN:overnight_gap] disconnected event — starting reconnect` then
  `RECONNECTED ... resubscribed: market_data` within ~1–3 min. No more
  endless `feed silent` climbs.
- ATHENA STATUS: FEED column green across IB rows; Heal line counts the
  reconnect; vix_brain row shows yellow SLEEP overnight, not red DOWN.
- Telegram: the nightly "vix_brain DOWN"/"back online" noise stops.

## Rollback

- Code: every touched file is in git — `git diff` / `git checkout -- <file>`.
- Library: shim auto-falls-back if you `pip uninstall ib_async`.
- Gateway heap: restore `C:\Jts\ibgateway\1045\ibgateway.vmoptions.bak_20260702`.
- Kill switches: `MODREQ_ENABLED=False` in watchdog.py disables module-requested
  cycles; brains ignore nothing else new.
