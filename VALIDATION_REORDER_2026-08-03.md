# Validation Reorder — walk-forward gauntlet (2026-08-03)

Source: AI Pathways, "Claude Tested Over 9,000 Trading Strategies" —
transcript archived at `School/_video_nLQhKkjkuWI_transcript.txt`.
Component-by-component mapping of Athena against it was produced by a
9-agent codebase audit (line-cited); this doc is the distilled result plus
what was implemented today.

## The video's methodology in one paragraph

9,120 backtests = strategy families × 30 assets × parameter ranges, daily
bars 2010–2025. Order of validation: **walk-forward first** (tune on old,
judge only on unseen new), then a six-filter accept/reject funnel applied
to OOS results only (Sharpe > 0.5 → max DD ≤ 35% → IS≫OOS degradation cut
→ min trades → multiple-testing correction → realistic costs), then a
500× **bootstrap trade-reshuffle** on survivors (P5 worst-case drawdown →
SOLID/FRAGILE), then **double transaction costs**. Result: 524/9,120
survive; mean reversion is the only family positive on average OOS and is
64% of the ≥10y survivors. Build order after validation: naked signal →
risk/sizing → uncorrelated combination → regime gating **on top**.

## Where Athena was already right ("right on the nose")

1. **The edge itself**: both books are mean reversion — the one family
   that survives the video's gauntlet. The bet was the right horse.
2. **Net-of-cost doctrine**: the MR screener gates *tradeable* on net
   edge after a real cost model ("net edge is the only edge"), and
   EQUITY_BOOK_REDESIGN's pnl_truth flipped +$30.59 gross into −$194 net
   — the video's cost filter, discovered independently.
3. **A 2×-cost gate already specified** for the equity book
   (EQUITY_BOOK_REDESIGN.md:95).
4. **Staged, evidence-gated enablement** with minimum trade counts
   (CURRICULUM Stages 0–5, ≥200-trade Stage-3 gate) — and it even cites
   White (2000) and Bailey's PBO, the exact right literature.
5. **Shadow mode is genuine OOS by construction** (WOULD-ENTER journaling
   before capital, ENABLE_TRADING off by default, paper port first).
6. **Regime-as-gate is the documented intent** (09_unified_picture.md:
   signal regime-independent, regime wraps it) — matching the video's
   layer 4.
7. **Fail-closed risk posture + learner guardrails** (never size up when
   broken, clamps, damping, sample floors).

## Where it was out of order ("the knee confused with the nose")

| # | Violation | Severity |
|---|-----------|----------|
| 1 | Grid search fits AND scores ~105k combos on ONE shared ~55-day window; winners hardcoded into the live brain (BB=1.5 "grid-search optimized"). Walk-forward inverted into pure in-sample optimization. | HIGH |
| 2 | No accept/reject filters anywhere in the search — rank-only, top-10, zero-trade configs can score (`max(1,trades)`). | HIGH |
| 3 | ~105k configs + nightly 108-combo CF sweep + screener top-10, all with **zero** multiple-testing correction (despite CURRICULUM citing the correction literature). | HIGH |
| 4 | Learning stack tunes AFTER live deployment on the data just traded, applied at next boot with clamp-on-read only — tuning sits where validation should. | HIGH |
| 5 | CF learner "validates" fit-vs-baseline on the SAME tape, with a cost-blind replay objective — while the realized learner's own freeze logic says spread cost is the dominant loss driver. | HIGH |
| 6 | Regime is entangled INSIDE the signal (classifier rescales the BB multiplier that generates entries) — inverts the video's build order AND Athena's own doctrine. | HIGH |
| 7 | Stage-3 shadow evidence accumulates while nightly learners re-tune the same book — the forward test is not under frozen parameters. | HIGH |
| 8 | Screener stats (events, hit rate, net edge/yr) computed and judged on the same 2-year window; trigger forecasts journaled but never scored. | HIGH |
| 9 | Sharpe and max drawdown were **never computed anywhere** — filters (a)/(b) were inexpressible. | MED |
| 10 | Backtest costs: B-S model-mid fills, no slippage, gross-P&L comparisons; regime gate thresholds swept inside the same in-sample grid. | MED |
| 11 | `historical_bootstrap` = apply-half of walk-forward with no validate-half; brain_overrides hot-patches ANY numeric global with no bounds. | MED |
| 12 | Flagship VIX-MR book grandfathered past every gate ("No gate — it's done"); the $0.30 equity gate derived from the sample used to justify it. | MED |

Missing entirely: walk-forward split, OOS Sharpe/DD filters, degradation
check, multiple-testing correction, trade-reshuffle bootstrap, double-cost
stress on the VIX path, forecast-vs-realized calibration, naked-signal
baseline, and **history** (the whole evaluable window is ~55 days of
intraday — the 15-year test is structurally impossible until an archive
accumulates).

## Implemented today (all additive; live behavior unchanged by default)

New modules in `athena_protocol/brain/`, each with a passing offline
`--self-test`, chained end-to-end on synthetic data:

1. **`backtest_metrics.py`** — Sharpe (daily + per-trade), max drawdown,
   equity paths, skew/kurtosis, and the Bailey/López-de-Prado deflated-
   Sharpe machinery (expected max SR of N noise trials).
2. **`walk_forward.py`** — wraps `backtest_engine.run_backtest` unchanged.
   Rolling/anchored folds; grid runs on TRAIN only; single winner frozen
   and scored on TEST; pooled-OOS headline; IS kept per fold for the
   degradation filter; IS/OOS disjointness asserted at runtime; records
   `configs_tried_total` + cross-config SR variance for the DSR stage.
   Closes the min-trade scoring hole.
3. **`validation_funnel.py`** — the six filters in the video's order, on
   the pooled OOS record only, plus the separate 2×-cost stress verdict.
   Slippage is a post-hoc premium overlay (engine untouched) — noted in
   the module header as conservative; wire into the engine before
   trusting near-the-line parameter choices. Exit code gates future
   automation (watchdog integration = step 10, not yet wired).
4. **`trade_reshuffle.py`** — the statistics kind of bootstrap (500×
   order-reshuffle, P95 worst-case DD, ROBUST/FRAGILE verdict + a
   path-luck percentile). Reads walk-forward reports, backtest results,
   or live trade journals.

Plumbing verification on synthetic data: the funnel correctly **FAILED**
the synthetic strategy at stage (e) (16 selections inflate the best
score) and stage (f) (dies under 1-tick slippage) while (a)–(d) passed —
the gauntlet is hostile in exactly the intended way.

Live-brain changes (`RUSTv2/brain/`) — **default OFF, zero behavior
change until enabled**:

- **`ATHENA_FREEZE_PARAMS=1`** pins every tunable at its coded default:
  historical-bootstrap seeding, learned bb_std_mult, brain_overrides
  hot-patches, and learner size mults are logged as proposals but never
  applied; the overnight learner is forced to --dry-run. Set this for the
  entire Stage-2/3 shadow-evidence window so the ≥200-trade sample
  belongs to ONE frozen configuration.

Known live-brain bug found by the audit and deliberately NOT silently
fixed (it changes live sizing): `_sized_qty` reads
`self.intl_regime_profile` but the attribute is `self.intl_profile`, so
the intl size multiplier is permanently inert (always 1.0). Fix it
consciously, with the freeze on.

## FULL 216-COMBO SWEEP (2026-08-03) — the headline result

1,080 walk-forward selections (216 configs × 5 folds) over the stitched
archive, run in ~10 min on 16 workers. **A fold-boundary contamination bug
was found and fixed first** — the engine treats `data_end_date` as INCLUSIVE
(`backtest_engine.py:357-359`), so the earlier `test_start = train_end`
put one full trading day in BOTH the selection set and the OOS set. Test
windows now start the day after training ends; the self-test assertion was
also rewritten (it used a half-open bound and structurally could not catch
this).

| | 4-config run | **full 216** |
|---|---|---|
| OOS trades | 799 | **187** |
| OOS net (pre-slippage) | −$1,181 | **−$61.18** |
| OOS daily Sharpe | −10.33 | **−1.37** |
| mean IS Sharpe | negative | **+1.96** |
| win rate / PF | 13.6% / 0.28 | **26.2% / 0.79** |
| max drawdown | 11.8% | **1.33%** |
| with 1-tick slippage | −$9,022 | **−$1,902** |

**Funnel verdict: FAIL** — (a) Sharpe −1.37 < 0.5; (c) degradation:
mean IS **+1.96** → OOS **−1.37**; (e) deflated Sharpe 0.0 vs a benchmark
E[max SR] of **0.73** across 1,080 trials; (f) negative expectancy under
slippage. Passes only (b) drawdown and (d) trade count. 2× costs: FAILS_2X.
Reshuffle: ROBUST — but only because the losses are small and *consistent*;
a reliably-losing curve has a shallow drawdown. Not a positive signal.

Two things the full grid revealed that the 4-config probe could not:

1. **The clean overfit signature.** With the whole grid available, the
   selector finds configs that look genuinely good in-sample (mean IS
   Sharpe +1.96) and they invert out-of-sample (−1.37). That is exactly
   filter (c)'s purpose, and it is the single most diagnostic number in
   this document. The strategy is not obviously broken — it is *selected*.
2. **The winners do not persist.** `stop_loss_pct` flips −0.20/−0.60 across
   folds, `max_vvix` 120/100, `min_entry_premium` 0.10/0.00. If a parameter
   were capturing something real it would be stable fold to fold. This is
   the fingerprint of fitting noise, and it is why hardcoding one grid
   winner into the live brain was never safe.

What this licenses: the VIX-MR configuration space, as currently
parameterized and costed, does not clear an honest walk-forward on 128 days
of real archive. It does NOT prove the underlying mean-reversion idea is
dead — fills are still Black-Scholes model-mid (reality is worse), the
archive is 4 months not 15 years, and the signal has never been run naked
(regime is still entangled in the band width). Next: the naked-signal
baseline (step 8) and real quote-based fills, not another parameter hunt.

## FIRST OOS PROBE (4 configs) — superseded by the sweep above

`archive_loader.py` stitched every cached parquet (filenames are wrong; it
reads actual timestamps) and found **128 usable days of 1-min history in two
segments** — 2026-03-20..05-29 and 2026-06-04..07-30 — not the 55 the driver
assumes. 5-min signal bars reach back to 2025-11-10.

First walk-forward over that archive, 5 folds, **BB_STD_MULTIPLIER = 1.5 —
the exact value hardcoded live** (`vix_mean_revert_brain.py:154`):

| | |
|---|---|
| pooled OOS trades | 799 |
| pooled OOS net | **−$1,181** (before slippage) |
| OOS daily Sharpe | **−10.3** |
| win rate | 13.6%  (PF 0.28) |
| every fold | negative IS **and** negative OOS |
| funnel | **FAIL** — (a) Sharpe, (e) deflated Sharpe, (f) costs |
| with 1-tick slippage | −$9,022 |
| 2× cost stress | FAILS_2X |
| reshuffle | ROBUST (consistently bad, not unlucky) |

Honest caveats, both directions:
- Only **4 configs** were swept, and `combos[:4]` takes the head of an
  itertools product, so all four share bb=1.5 / stop=−0.20 / peak_gb=0.30
  and differ only in `min_entry_premium`. This is a test of ONE
  configuration, not of the strategy family. Run the full 216 before
  concluding anything about VIX-MR as a whole.
- Fills are Black-Scholes model-mid with no spread. Reality is **worse**
  than these numbers, not better.
- The proxy-VVIX warning does not contaminate these folds: real VVIX
  coverage starts 2026-03-12, before the first fold.
- Reshuffle says ROBUST only because the losses are *consistent* — a
  reliably losing curve has a shallow drawdown. Not a positive signal.

What this does and does not license: it does NOT prove VIX-MR has no edge.
It DOES mean the live-hardcoded parameter has now been evaluated on data it
was never fit to, for the first time, and lost money across 799 trades in
two independent market segments. Next step is the full 216-combo sweep, not
a conclusion.

## Runbook

```bat
:: 1) walk-forward on real cached IB data (trimmed 216 grid)
python brain\walk_forward.py --train-days 30 --test-days 10 --step-days 10

:: 2) six-filter funnel on the OOS record
python brain\validation_funnel.py

:: 3) bootstrap reshuffle on the OOS trades
python brain\trade_reshuffle.py

:: 4) reshuffle the LIVE book's realized trades (monthly)
python brain\trade_reshuffle.py --trades ..\RUSTv2\vix_trades.json

:: freeze live tunables while shadow evidence accumulates
set ATHENA_FREEZE_PARAMS=1
```

Expectation management: with ~55 days of 1-min history this yields 2–3
short folds — enough to stop selecting pure noise, not enough to declare
a durable edge. Every week of data archiving grows the folds.

## Book priority doctrine (operator, 2026-08-03)

Permissions are UNCHANGED: IBKR = no leveraged, no special, no futures
options. Priority each session:

1. **Spread-capture (Public.com, leveraged ETF options)** — but ONLY when
   fills land on our side of the book. That condition is exactly what
   `spread_capture_journal.jsonl`'s `fill_vs_spread` measures (−0.5 = at
   bid, +0.5 = at ask). Until the shadow journal shows it happening in
   real quotes, this book stays journal-only. "Otherwise, nevermind."
2. **VIX mean reversion (IBKR)** — the flagship, now expected to run the
   same gauntlet as everything else (no grandfathering).
3. **Cheap IBKR equity mean reversion all day** — MR screener names,
   still gated by net-of-cost tradeable + CURRICULUM stages.

## Remaining steps (from the 11-step reorder plan, not yet done)

- Bar archiver to break the 55-day ceiling (every week banked = more folds).
- Learner proposals → next-session OOS check → apply (attribution loop);
  give the CF replay the same cost model as the funnel.
- Naked-signal baseline runs (regime pinned, seeding off, overrides off),
  then re-admit layers one at a time, regime as GATE before band-scaling.
- Screener `--walk-forward` (18m fit / 6m verify) + trigger resolver to
  close the forecast loop; FDR correction across symbols.
- Watchdog refuses live ports/enables without fresh PASS artifacts
  (funnel + reshuffle + frozen-parameter shadow sample) — CURRICULUM's
  gates become code, VIX-MR included.
- Notion mirror of the three report JSONs (needs one-time connector
  authorization), per `account_permissions.json → reporting.notion`.
