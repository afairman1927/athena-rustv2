# International Markets Regime Tracker — Runbook

A background daemon that watches global cross-asset tape and pushes a
`TradingProfile` to the active brain. Layered **on top of** the existing
local `RegimeClassifier` (which reads VIX / VVIX / VX-front), so the two
work together: the local classifier sets the BB band width from US vol,
the international tracker scales it (and overrides sizing, allowed sides,
cooldowns, kill-switch) based on the global tape.

## Files

| File                                                | Role |
| --------------------------------------------------- | ---- |
| `brain/intl_regime_profile.py`                      | Schema — `IntlRegime` enum, `TradingProfile` dataclass, default profile per regime, UDP pack/unpack, atomic JSON mirror. Imported by both sides. |
| `brain/international_regime_tracker.py`             | Daemon — IBKR subscriber, rolling buffers, cross-asset classifier with hysteresis, UDP broadcaster + JSON mirror writer. |
| `brain/INTL_REGIME_BOT_PATCH.md`                    | Reviewable patch to wire `vix_mean_revert_brain.py` to receive profiles. |
| `START_INTL_REGIME.bat`                             | Windows launcher — runs the self-test, then the live tracker. |
| `intl_regime_profile.json` (auto-created at runtime)| State-of-record on disk. Brain reads this at boot to recover the last-known regime before any UDP packets arrive. |

## Instruments tracked

All US-listed ETF proxies — one IBKR market-data line, no special
exchange subscriptions required. ETFs reprice global news fast enough
during US RTH for a regime-level signal.

| Role                | Symbol  |
| ------------------- | ------- |
| Developed ex-US     | `EFA`   |
| Emerging markets    | `EEM`   |
| World ex-US         | `VEU`   |
| Germany             | `EWG`   |
| United Kingdom      | `EWU`   |
| Japan               | `EWJ`   |
| China               | `FXI`   |
| India               | `INDA`  |
| Brazil              | `EWZ`   |
| USD                 | `UUP`   |
| Euro                | `FXE`   |
| Yen                 | `FXY`   |
| US Treasury (long)  | `TLT`   |
| US Treasury (mid)   | `IEF`   |
| US High Yield       | `HYG`   |
| EM Sovereign Credit | `EMB`   |
| Gold                | `GLD`   |
| Oil                 | `USO`   |
| Copper              | `CPER`  |

## Regime taxonomy

Higher number = more stress (matches the `rank()` function in
`intl_regime_profile.py`).

| # | Regime              | Signature                                            |
|---| ------------------- | ----------------------------------------------------- |
| 0 | `GLOBAL_RISK_ON`    | Synchronized bid, USD soft, credit tight              |
| 1 | `US_LEADERSHIP`     | SPX strong, intl lagging, DXY firm                    |
| 1 | `RECOVERY_RALLY`    | Bounce off a stress event — HYG/EM bid, USD soft      |
| 2 | `GLOBAL_DECOUPLE`   | Regional dispersion — one side under pressure         |
| 3 | `USD_STRESS`        | DXY surging, EM bleeding, EM credit wider             |
| 4 | `FLIGHT_TO_QUALITY` | Bonds bid, equities offered, JPY/CHF up, gold up      |
| 5 | `GLOBAL_STRESS`     | Synchronous selloff, vol of vol spiking — KILL SWITCH |

Hysteresis: stress *de*-escalation is immediate; stress *escalation*
requires 3 consecutive consistent reads, so a single panicky bar can't
flip the regime.

## Trading profile per regime

Defaults in `intl_regime_profile.py → DEFAULT_PROFILES`. Tune any of them
by editing that dict — it's a single source of truth.

| Regime               | bb scale | size | z thresh | sides       | cooldown | trade |
| -------------------- | -------- | ---- | -------- | ----------- | -------- | ----- |
| `GLOBAL_RISK_ON`     | 1.00     | 1.00 | 1.30     | CALL,PUT    | 180 s    | ON    |
| `US_LEADERSHIP`      | 1.05     | 0.85 | 1.50     | CALL,PUT    | 240 s    | ON    |
| `GLOBAL_DECOUPLE`    | 1.10     | 0.75 | 1.60     | CALL,PUT    | 300 s    | ON    |
| `RECOVERY_RALLY`     | 1.00     | 0.90 | 1.40     | PUT only    | 240 s    | ON    |
| `USD_STRESS`         | 1.15     | 0.50 | 1.80     | PUT only    | 360 s    | ON    |
| `FLIGHT_TO_QUALITY`  | 1.25     | 0.40 | 2.00     | PUT only    | 480 s    | ON    |
| `GLOBAL_STRESS`      | 1.40     | 0.25 | 2.30     | (none)      | 600 s    | OFF   |
| `UNKNOWN` (warming up)| 1.10    | 0.50 | 1.80     | (none)      | 300 s    | OFF   |

`bb scale` multiplies the BB_STD_MULTIPLIER chosen by the *local* VIX
regime classifier. `size` multiplies the brain's POSITION_CONTRACTS.
`sides=()` together with `trade=OFF` is the international kill switch.

## Wire protocol

The tracker pushes a single UDP datagram (UTF-8 JSON, < 1400 bytes) on
every regime change AND every 60 s as a heartbeat. The brain rejects any
packet whose sequence number is ≤ the last one it saw, so duplicate /
out-of-order datagrams are harmless.

```
{
  "v": 1,
  "seq": 17,
  "ts": 1716737420.918,
  "regime": "USD_STRESS",
  "regime_label": "DXY surging, EM bleeding, intl FX weak",
  "evidence": { "efa_ret_n": -0.004, "uup_z": 1.85, ... },
  "profile": { "bb_std_multiplier_scale": 1.15, "position_size_mult": 0.50, ... }
}
```

The same payload is written atomically to `intl_regime_profile.json` so a
freshly-restarted brain reads its last-known profile instead of starting
from `UNKNOWN`.

## Ports

| Port  | Direction         | Purpose                                |
| ----- | ----------------- | -------------------------------------- |
| 4002  | Tracker → IB      | IB Gateway (existing)                  |
| 25005 | Brain → Rust exec | Outgoing order signals (existing)      |
| 25010 | Tracker → Brain   | **New** — TradingProfile broadcast     |

## Environment overrides

| Variable                    | Default        | Effect                                  |
| --------------------------- | -------------- | --------------------------------------- |
| `IB_HOST` / `IB_PORT`       | 127.0.0.1:4002 | IB Gateway endpoint                     |
| `INTL_TRACKER_CLIENT_ID`    | 142            | IB clientId (≠ brain's 128)             |
| `ATHENA_INTL_UDP_HOST/PORT` | 127.0.0.1:25010| Where the tracker publishes profiles    |
| `ATHENA_INTL_HEARTBEAT_SEC` | 60             | Re-broadcast cadence even if unchanged  |
| `ATHENA_INTL_REFRESH_SEC`   | 10             | Tick-pull / re-classify cadence         |
| `ATHENA_INTL_PROFILE_PATH`  | ../intl_regime_profile.json | JSON mirror location       |
| `INTL_TRACKER_LOG_LEVEL`    | INFO           | Python logging level                    |

## Running

```bat
:: Production — connects to IB Gateway
START_INTL_REGIME.bat

:: Or directly:
cd brain
python international_regime_tracker.py

:: Offline dev — synthetic price walk, no IB needed
python international_regime_tracker.py --dry-run

:: Pure classifier sanity check
python international_regime_tracker.py --self-test
```

Order of operations on a normal trading day:
1. Start IB Gateway, log in.
2. `START_INTL_REGIME.bat` — tracker comes up, warms its buffers for
   ~5 minutes, then publishes `GLOBAL_RISK_ON` (or whatever).
3. `START_ATHENA.bat` (and your brain) — brain bootstraps from the JSON
   mirror, binds the UDP listener, sees `[INTL]` log lines on every
   subsequent regime change.

The brain works fine with the tracker offline — it falls back to its
hard-coded constants. The tracker works fine with the brain offline —
its writes to UDP go nowhere but the JSON mirror is still updated, so
whenever the brain starts it'll pick up the current state.

## Troubleshooting

**Brain logs `[INTL] listener bind failed (errno 98 / 10048)`**
Another process is bound to `:25010`. Likely a stale brain. `netstat -ano
| findstr 25010` to find the PID, then taskkill it.

**Tracker stuck in `UNKNOWN` after 10 minutes**
The classifier needs prices for at least these roles before it leaves
`UNKNOWN`: `equity_dev_exus`, `equity_em`, `fx_usd`, `rates_long`,
`credit_hy_us`. Check the IB Gateway → Settings → API → Market Data type
matches your account subscription. If you don't have EFA/EEM live data,
delayed data (type 3) still classifies correctly, just lagged 15-20m.

**Brain status line shows `(STALE)` next to the intl regime**
Tracker hasn't broadcast in > 180 s. Either the tracker process died,
or the IB connection dropped. Restart `START_INTL_REGIME.bat`.

**Regime keeps flipping every few minutes**
Bump `hysteresis_len` in `IntlRegimeClassifier.__init__` (default 3) or
lengthen `RETURN_LOOKBACK` (default 60 samples ≈ 10 min). Both filter
out higher-frequency noise.

**Want to force a specific regime for a backtest**
Easiest: skip the tracker entirely, hand-write `intl_regime_profile.json`
in the project root with the regime / profile you want, and start the
brain. The brain bootstraps from the mirror on every restart.
