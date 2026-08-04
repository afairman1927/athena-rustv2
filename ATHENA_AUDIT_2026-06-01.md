# Athena Protocol — Folder Audit & Backtest Report
**Date:** 2026-06-01 (Monday) · **Scope:** full `athena_protocol/` folder · **Trigger:** "prime mean-reversion day, zero trades — call, put, nothing."

---

## TL;DR

Today's zero-trade outcome was **not overfitting and not a bad model.** The VIX brain generated **82 valid breakout setups during regular trading hours** (42 PUT, 41 CALL) and transmitted **none** of them. Two independent plumbing failures swallowed every signal, and a third (after-hours stale data) would have produced garbage if the first two were fixed naively.

The *strategy itself* is a different question. On **synthetic** data it looks great (+16.7%, profit factor 4.58×). On the project's own **real cached data** (before that cache was corrupted) it is roughly **break-even to slightly negative** with a sub-50% win rate. That gap — not today's silence — is the real fragility to worry about.

**Bottom line:** fix the plumbing first (it's blocking everything), then treat the strategy as unproven on live data, not as a validated edge.

---

## 1. Why today produced zero trades (root cause)

Three defects, in order of impact.

### A. The kill switch was stuck ON all day *(operative cause)*
The international-regime overlay broadcasts a `TradingProfile` to the brain. The `UNKNOWN` profile is a hard freeze: `allowed_sides = []`, `enable_trading = False`. The brain's entry gate (`vix_mean_revert_brain.py` ~line 1105) does `if "PUT" in allowed` / `if "CALL" in allowed` — with an empty set, **both branches are dead**, so every breakout is vetoed.

The overlay never left `UNKNOWN`. `_intl_daemon.err` is ~1 MB of one repeating line:
`degenerate evidence (all *_ret_n == 0.0) → forcing UNKNOWN; classifier said GLOBAL_RISK_ON`. The tracker *correctly* classified the world as `GLOBAL_RISK_ON`, then **overrode itself** because all its input ETF/FX/rates returns computed to exactly `0.0` (delayed/unsubscribed market data → `ret_n = 0`). The live log confirms: `Intl regime: UNKNOWN … sides=[]` for **1,602 of 1,602** status prints today.

### B. The entry path never actually transmits *(latent show-stopper)*
Even with a permissive profile, the entry branch calls `_open_hypo_position(...)`, which only **appends to `hypo_positions` and prints**. The only function that does `udp.sendto(...)` to the sniper is `_send_signal(...)`, and **nothing in the signal loop calls it.** The hook is literally:
```python
if ENABLE_TRADING and self.hypo_positions:
    pass  # TODO: real order placement
```
So in its current state the brain is wired to *log* hypothetical trades, not *send* real ones. The sniper log for today confirms it connected to IB Gateway and then received nothing: `Listening for Brain signals …` and silence.

### C. After-hours stale feed poisons the bands *(would corrupt signals if A/B fixed)*
`refresh()` reads price as `t.last or t.close or t.marketPrice()`. After the 4:15 PM close, `t.last` is empty, so it falls through to `t.close` — the frozen prior settlement (16.05). Every 30s it appends that same value. Once 20 identical samples fill the rolling window, `stdev → 0`, the Bollinger bands collapse (`upper == mean == lower == 16.05`), and `z` is pinned at `0.00`. That's the flatline you saw in the after-hours portion of the log (788 prints of 16.05). Harmless today because A/B already blocked trading — but if you fix A/B without gating on a fresh `t.last`, the brain will emit junk all night.

> Also seen: `Error 200, reqId 7: No security definition for Future(symbol='VX', exchange='CFE')`. The VX-futures contract lookup fails, so contango/term-structure context is dead and the brain falls back to spot VIX for option pricing. Not today's blocker, but it means the "prices off VX futures, not spot" thesis in the file header isn't actually being honored live.

**None of A/B/C is a model problem.** The model was firing setups; the rails dropped them.

---

## 2. Folder map — what's live, what's dead

The watchdog (`brain/watchdog.py`) supervises exactly **four** processes. Everything else is experiment/legacy.

**LIVE trading path (keep, this is the system):**
- `brain/vix_mean_revert_brain.py` — primary VIX mean-reversion brain (the process that ran today)
- `brain/regime_classifier.py` — local VIX regime → dynamic band multiplier
- `brain/intl_regime_profile.py` — `TradingProfile` schema + the kill-switch profiles
- `brain/international_regime_tracker.py` — the overlay daemon (the one stuck on UNKNOWN)
- `brain/microstructure_engine.py` — `LiveIBKRHandler` (SPY BBO feed) + entry-gate logic
- `brain/night_watcher.py` — overnight ES context / 8:30 econ-data dodge
- `sniper/` (Rust) — UDP→IB Gateway paper executor
- `api/athena_api.py` — supervised dashboard API

**BACKTEST path (keep, used for this report):**
- `backtest_driver.py` → `backtest_engine.py` → `backtest_config.py` + `data_loaders.py` + `position_tracker.py` + `athena_vol_signals.py`

**Orphaned / experimental (not imported by the live brain, not supervised):**
`vix_brain.py`, `cookie_monster_brain.py`, `vixy_breath_trader.py`, `vix_overnight_gap.py`, `sector_breath_trader.py`, `sector_breath_trader_claude.py`, `sector_breath_backtester.py`, `sector_volatility_screener.py`, `synthetic_vix_engine.py`, `darkpool_telemetry.py`, `premarket_scanner.py`, `portfolio_janitor.py`, `vix_spike_backtest.py`, `opra_backtester.py`, `athena_ib_brain.py`, `polars_engine.py`, `databento_adapter.py`, `build_parquet_data.py`, `inspect_parquet.py`. Several open their own UDP sockets and could collide if accidentally launched. Recommend moving these to an `experiments/` or `attic/` subfolder so the live surface is unambiguous.

---

## 3. Smoke test — PASS

Ran the real engine via `backtest_driver.py --mode single --synthetic` over the configured window. It executed cleanly end-to-end, generated 110 trades, priced every leg, and wrote a results JSON. No crashes, no exceptions, all five exit gates fired. The code path is healthy.

| Metric | Value |
|---|---|
| Total trades | 110 |
| Win rate | 44.55% |
| Total P&L | $1,889.36 |
| Profit factor | 4.58× (engine) / 3.68× (recomputed from ledger) |
| Avg hold | 641 s (~11 min) |

Exit mix: PEAK_GIVEBACK 66%, STOP_LOSS 20%, MEAN_REVERT 7%, rest EOD/Chandelier. The strategy is mostly exiting on profit-protection and stops, **not** on the mean-reversion thesis it's named for (only 7% of exits are actual mean-reversion completions) — a design smell worth noting.

---

## 4. Hallucination / data-integrity check — MOSTLY CLEAN, two real bugs

**Clean (good):**
- **P&L is computed, not invented.** Recomputing `(exit_premium − entry_premium) × 100 × qty` across all 110 trades sums to **exactly $1,889.36**, matching the reported total to the cent. Zero mismatches.
- **No lookahead.** Signals fire on 5-min bars; exits evaluate on *subsequent* 1-min bars using the current bar's VIX. No `shift(-1)`, no `iloc[i+1]`, no future peeking.
- **No fabricated returns.** No `random`, no hardcoded win rates, no magic P&L. Premiums come from Black-Scholes on the actual VIX value at each timestamp. Prior bugs were fixed with comments ("Bug 2 fix — replaces hardcoded expiry").

**Bug 1 — inflated headline return (real):** `summary.final_equity = $13,558.72 / return 35.59%`, but `metrics.final_equity = $11,669.36`. Start $10,000 + P&L $1,889 − commissions (110 × $2) = **$11,669** — so `metrics` is correct and **`summary` double-counts P&L.** True return is **16.69%, not 35.59%.** The summary block overstates by exactly one full P&L. Don't trust `summary.return_pct`.

**Bug 2 — `bb_period` is inert (real):** In a 3×3 sweep, `bb_period ∈ {15,20,25}` produced *byte-identical* results at every band width. The engine's rolling buffer appears hard-coded (`buffer_len=60`) and ignores the configured `bb_period`. Any past "optimization" that tuned `bb_period` was tuning a dead knob.

**Disclosed modeling assumptions (not hallucinations, but caveats):**
- Options priced off **spot VIX, not VX futures** (code admits "account not approved"). Real VIX options price off the future; in contango this makes backtested entries optimistic.
- **Black-Scholes on VIX** is an approximation — VIX isn't a tradeable lognormal asset, so absolute premium levels are rough.

---

## 5. Trade quality & quantity — the honest verdict

### Quantity is not the problem
- **Live, today:** 82 RTH breakout setups generated (42 PUT / 41 CALL) — a healthy cadence. All blocked by §1.
- **Synthetic backtest:** 52–213 trades depending on band width.
- **Historical real-data backtests:** median ~209 trades per run (range 0–402).

The strategy fires plenty. "Not one move" was a transmission failure, full stop.

### Quality is the problem — and it's where the *real* overfit signal lives
Two datasets, two very different pictures:

| | Win rate | Return | Verdict |
|---|---|---|---|
| **Synthetic** (this run) | 44.6% | +16.7% (true) | Looks like a strong edge |
| **Real cached data** (23 historical runs) | 31–53% (median 41%) | frequently **negative** (−6.4%, −2.2%, −1.7%, −1.5% …) | Break-even to losing |
| Weekend "baseline" run | 41.4% | final equity **$9,564** (< $10k) | Net loser after costs |

The synthetic generator produces a cleaner, more reliably mean-reverting VIX than the real tape, which is why the strategy shines there and struggles on real data. **That divergence is the fragility.** A robust edge performs similarly on synthetic and real; this one doesn't.

**On the plus side (against pure overfit):** the band-width sweep behaves monotonically and sensibly (tighter bands → more trades / lower win rate; wider → fewer / higher), and *every* configuration was profitable on synthetic. That's the opposite of a knife-edge fit. The concern is regime-dependence and the synthetic-vs-real gap, not a single lucky parameter.

---

## 6. Recommendations (priority order)

1. **Unfreeze the overlay's data, or change the failure mode.** Fix the intl tracker's all-zero returns (delayed-data subscription / `reqMarketDataType`), **or** make `_evidence_is_degenerate` fall back to the *classifier's* call (`GLOBAL_RISK_ON`) instead of the kill-switch `UNKNOWN`. A data outage shouldn't masquerade as a regime that disables trading forever.
2. **Wire the entry path to the sniper.** Replace the `pass  # TODO` with an actual `_send_signal(...)` call from the entry branch. Until then the brain cannot trade live regardless of anything else.
3. **Gate on a live tick.** In `refresh()`, only append to the buffer when `t.last` (or a fresh ticker timestamp) is present; never feed `t.close` into the rolling stats. Add an explicit "stale feed" state so the after-hours flatline is visible, not silent.
4. **Stop trusting `summary.return_pct`.** Fix the double-count so `summary.final_equity == metrics.final_equity`, or drop the summary block.
5. **Either fix or remove `bb_period`.** Right now it's a dead parameter that has misled past tuning.
6. **Re-validate on real data before any size.** Rebuild the corrupted parquet cache (see below) and judge the strategy on real ticks. The synthetic +16.7% is not evidence of a live edge.
7. **Quarantine the orphaned scripts** into `experiments/` so the live surface is just the supervised set.

---

## Appendix — Data cache is corrupt (blocking real-data rerun)
All six files in `data/backtest_data/*.parquet` are **truncated** — they start with the `PAR1` magic header but the footer/schema block is missing (writes interrupted mid-flush). Neither polars nor pyarrow can read them. The backtests in this report therefore ran on **synthetic** data and on the **historical result JSONs**; the underlying real bars are currently unrecoverable and must be re-downloaded from IB Gateway (the manifest covers 2026-03-26 → 2026-05-20 for VIX/SPX/VIX3M/VVIX).

*Sources: `_vix_brain.log`, `_intl_daemon.err`, `_athena_sniper.log`, `_night_watcher.log`; `brain/vix_mean_revert_brain.py`, `brain/intl_regime_profile.py`, `brain/international_regime_tracker.py`, `brain/backtest_engine.py`, `brain/position_tracker.py`, `brain/data_loaders.py`; `brain/backtest_results/*.json`; live synthetic backtest run 2026-06-02.*
