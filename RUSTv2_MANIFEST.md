# RUSTv2 — Clean Live-Runtime Build

Created 2026-06-03. This folder is a **clean, self-contained copy of only the
files the live Athena engine actually runs.** RUSTv1 (the parent directory) is
left fully intact as a fallback — nothing here was moved, only copied.

The point: RUSTv1 had accumulated dozens of old brain scripts, backtest
variants, and dead experiments that made it impossible to navigate by date.
RUSTv2 contains the runtime set and nothing else.

---

## What's here and why

### `brain/` — the live Python processes + their dependencies

| File | Role | Why it's here |
|------|------|---------------|
| `vix_mean_revert_brain.py` | **Primary VIX brain** | The main trading process |
| `regime_classifier.py` | local VIX regime classifier | imported by the brain |
| `intl_regime_profile.py` | shared profile schema | imported by brain **and** tracker |
| `microstructure_engine.py` | execution/microstructure | imported by the brain |
| `international_regime_tracker.py` | **Intl regime tracker** | cross-asset regime daemon (UDP→brain) |
| `night_watcher.py` | **Overnight watcher** | standalone overnight process |
| `watchdog.py` | **Process watchdog** | monitors the other daemons |
| `dashboard.py` | ASCII dashboard | operator view |
| `monitor.py` | rich-text monitor | operator view (paths fixed to be RUSTv2-relative) |
| `athena_learn.py` | **In-session learning layer** | telemetry + guardrailed tuning |
| `learned_params.json`, `premarket_candidates.json` | runtime state | seeded from RUSTv1 |
| `INTL_REGIME_README.md`, `INTL_REGIME_BOT_PATCH.md` | docs | explain the regime system |

### `sniper/` — the Rust execution engine (full build)

Complete crate including the compiled `target/debug/athena_sniper.exe`
(4.5 MB) so it is **immediately runnable** — no rebuild required. Source
(`Cargo.toml`, `Cargo.lock`, `src/main.rs`) is present, so `cargo build
--release` also works if you want an optimized binary.

### Root — config + launchers

- Runtime config: `operator_overrides.json`, `manual_watchlist.json`,
  `warroom.json`, `intl_regime_profile.json`, `requirements.txt`, `.gitignore`
- Launchers: all `START_*.bat` + `MONITOR.bat`. These self-locate via `%~dp0`
  (they set `PROJECT_ROOT=%cd%` from their own folder), so **they
  automatically target RUSTv2's `brain/` and `sniper/`** with zero edits.
- Docs: `MONDAY_RUNBOOK.md`, `PHASE2_README.md`, `ATHENA_AUDIT_2026-06-01.md`

---

## What was deliberately LEFT OUT (the clutter)

None of these are imported or launched by any live process (verified by tracing
every import chain and every `.bat`):

- Old/alternate traders: `vix_brain.py` (old), `cookie_monster_brain.py`,
  `sector_breath_trader*.py`, `vixy_breath_trader.py`, `athena_ib_brain.py`
- Backtest tooling: `backtest_*.py`, `opra_backtester.py`,
  `sector_breath_backtester.py`, `vix_spike_backtest.py`, `synthetic_vix_engine.py`
- Data/research: `build_parquet_data.py`, `inspect_parquet.py`,
  `polars_engine.py`, `databento_adapter.py`, `data_loaders.py`,
  `darkpool_telemetry.py`, `premarket_scanner.py`, `sector_volatility_screener.py`,
  `position_tracker.py`, `portfolio_janitor.py`, `live_ib_engine.py`,
  `athena_vol_signals.py`, `athena_launcher.py`, `sender.py`
- All `.bak` files, log files (`_*.log`, `_*.err`), `__pycache__`

If you later find a live process needs one of these, copy it over — but the
trace says none do.

---

## Verification done at build time

- All 10 `brain/*.py` compile cleanly.
- The regime self-test passes from the RUSTv2 copy (all 7 regimes correct).
- Intra-RUSTv2 imports resolve (brain finds its local deps inside RUSTv2).
  The only unresolved import in the sandbox was `ib_insync`, which is a
  third-party package in `requirements.txt` — present on your machine.
- Sniper binary byte-identical to source (4,512,256 bytes); full `target/`
  tree mirrored at file parity (1455/1455).

---

## Before going live from RUSTv2

1. `pip install -r requirements.txt` in this folder's environment if not already.
2. The regime-stability fixes from 2026-06-03 (noise-floor gate, min-dwell,
   epsilon degenerate guard, VX contract fix) are included in these copies.
3. Trade log: the brain writes `vix_trades.json` to the **repo root** (one level
   above RUSTv2, i.e. into `athena_protocol/`) via a relative path. If you want
   RUSTv2 to keep its own separate trade log, that path is in
   `vix_mean_revert_brain.py` `_log_trade_to_json()`.
4. Launch order (per the runbook): IB Gateway → intl tracker → VIX brain →
   sniper → watchdog/night watcher as needed.

---

## Data isolation (set up 2026-06-03)

RUSTv2 keeps its **own** trade log and regime mirror — paper runs from here do
NOT mix with RUSTv1's history. All three components agree on the same isolated
location, `RUSTv2/vix_trades.json`:

| Component | Reads/Writes | Path |
|-----------|--------------|------|
| `vix_mean_revert_brain.py` (writer) | writes trades | `RUSTv2/vix_trades.json` (was `../..` → shared root; changed to `..`) |
| `athena_learn.py` (reader) | reads trades | `RUSTv2/vix_trades.json` |
| `monitor.py` (reader) | reads trades | `RUSTv2/vix_trades.json` (was `parents[2]`; corrected to `parents[1]`) |
| intl tracker ↔ brain | regime mirror | `RUSTv2/intl_regime_profile.json` (already RUSTv2-local) |

- A fresh empty `vix_trades.json` (`[]`) is seeded so the first run starts clean.
- RUSTv1's own trade log (at the RUSTv1 root) is untouched and separate.
- **Override:** set the `ATHENA_TRADES_LOG` env var to point all components at a
  different log file if you ever want to (e.g. share with RUSTv1 deliberately).
