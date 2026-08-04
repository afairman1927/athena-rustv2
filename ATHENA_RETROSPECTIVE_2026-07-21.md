# Athena — Development Retrospective (2026-07-21)

Reconstructed from `School/` design docs, module timestamps, journals, and the
registered scheduled tasks. There is **no git history** in this repo, so this is
built from the documentary trail, not commits.

## The arc in one line

Months of genuinely skilled engineering built a complete, self-running VIX
options bot — and then fanned out into a half-dozen new edge ideas — while the
core question the **June-1 audit already raised** ("is any edge actually
profitable on real data?") has had the **same answer the entire time:
unproven / net-negative.** The building has circled that gap rather than closed it.

## Timeline

| When | What happened |
|---|---|
| pre-Jun | RUSTv1 accumulated "dozens of dead experiments"; **RUSTv2 created 2026-06-03** as a clean runtime copy (per `RUSTv2_MANIFEST.md`). This cleanup is itself lap 1 of the pattern. |
| **Jun 1** | `ATHENA_AUDIT` verdict: plumbing broken (zero trades on a prime day) **and** the strategy is "break-even to slightly negative… sub-50% win rate on real data. Treat as unproven, not a validated edge." |
| Jun (118 files) | The core build: day brain, overnight gap brain, intl regime tracker, snapshot store, counterfactual + overnight learners, forecaster, historical bootstrap, autopilot scheduling, watchdog. **Installed** (School docs 01–14, "the final answer"). |
| Jul 2–3 | IB resilience upgrade; antigravity scanner (ticker layer); rollout curriculum. |
| Jul 8–9 | `vix_regime_forecaster` (**diagnostic only, no brain consumes it**); sector-flow scanner; **`EQUITY_BOOK_REDESIGN`**: 89 shadow trades, gross +\$30.59, modeled cost −\$225, **net −\$194; 1 of 89 trades (1.1%) beat its own cost.** |
| Jul 13–16 | MR screener (runs live in **paper/WATCH** only). |
| Jul 15 | Leveraged-ETF spread-capture book — **DESIGN ONLY, nothing talks to a broker.** |
| **Jul 21** | Public.com execution leg (built, **dry-run**); MR outcome + horizon + thesis validators — **re-confirmed the equity edge isn't there** (0–6% target hit vs 68% estimate; ~breakeven at best). |

## Threads and where each actually stands

| Thread | Built | Live? | Edge status |
|---|---|---|---|
| VIX day brain | ✅ | **LIVE** (RTH) | Unproven on real data (audit). The only positive P&L in the journals is VIX — but 12 trades / 25% win: a few fat tails, not a robust edge. |
| VIX overnight gap brain | ✅ | **LIVE** (20:00–09:35) | Unproven; same strategy family. |
| Intl regime tracker | ✅ | **LIVE** | Infrastructure (a trade gate), not an edge. |
| Learners (EOD / counterfactual / overnight) | ✅ | **LIVE** | Tuning parameters of a strategy that was never validated profitable. |
| Antigravity scanner | ✅ | **LIVE** (paper) | Signal feed; no validated edge. |
| Sector-flow scanner | ✅ | EOD | Selection layer; **failed its gate today** (found 2 tickers, needed 3). |
| VIX regime forecaster | ✅ | manual | **Diagnostic only — no brain consumes it.** |
| Equity MR book / screener | ✅ | **paper/WATCH** | **Net −\$194; 1/89 beat cost (Jul 9). Re-confirmed net-negative today (Jul 21).** |
| Spread-capture (lev ETF) | spec | ❌ | **Design only, no order logic.** |
| Public.com leg | ✅ (today) | dry-run | Executor only; no validated signal to feed it. |

## The money reality (from your own journals)

- **Nothing in the real trade logs is green.** (Correction, 2026-07-21 pressure test: the +513% figure is the *antigravity scanner's paper VIX-TREND shadow book*, 12 sim trades — NOT the live brain.) The **actual VIX day brain** (`vix_trades.json`, 142 trades, Jun 9–Jul 21) is **−$855 modeled / ~−$1,700 after costs, 8% win rate, negative in all 7 weeks.** VIX directional win rate is **51% — a coin flip** — and even when right, only 7% of trades beat spread+theta (median move 0.08 VIX pts).
- **Equity book: net −\$194**, and exactly **1 of 89 trades** produced a gross move bigger than its own transaction cost.
- Everything else is paper, diagnostic, or design.

## The meta-pattern (the honest part)

1. **The bottleneck was never plumbing or a missing brain.** Those got built, and built well — the engineering is real and competent.
2. The bottleneck is that **no edge has been shown profitable on real money**, and the response each time has been to **build another brain or another validator** instead of resolving that one question.
3. The equity verdict was **written on Jul 9** (`EQUITY_BOOK_REDESIGN`) and **re-derived on Jul 21** with new tooling. Same answer, two-plus weeks apart. The June-1 audit foreshadowed all of it.
4. RUSTv2 exists because RUSTv1 filled with dead experiments. **This is at least the second lap of build-many → clean-up.**

## The real fork (a decision, not more building)

1. **Consolidate on the one thing with any pulse (VIX)** and pressure-test whether even *that* is real — out-of-sample, with honest costs — before adding anything else.
2. **Pre-register a single test with a kill threshold** (one hypothesis, fixed sample, go/no-go decided in advance) and stop re-slicing.
3. **Freeze new-edge building** until one edge clears a pre-committed bar on real data.

None of this erases the work — the tooling that *proved* these edges weak is itself valuable and reusable. But the map says the next move is to **close the edge question, not open another thread.**
