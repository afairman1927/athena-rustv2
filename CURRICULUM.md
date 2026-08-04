# ATHENA Rollout Curriculum (2026-07-03)

Builds on the Antigravity Scanner integration (`ANTIGRAVITY_INTEGRATION_2026-07-03.md`) —
that work already got the precedence rules, kill switches, and a "watch it for a session"
rollout note right. This document adds one thing to it: an explicit, research-grounded
*order* in which to trust each new component, with evidence gates instead of calendar
time, so nobody has to eyeball logs and guess whether a switch is safe to flip.

## Why "curriculum," not "rollout"

Three components now sit behind kill switches, each newer/less proven than the last:

1. **VIX mean-reversion** (`vix_mean_revert_brain.py`) — proven, ~60% real win rate. Easy case.
2. **EQUITY_MEAN_REVERT** (`ATHENA_ENABLE_EQUITY`) — new, long-only, oversold-tech scanner play.
3. **VIX_TREND** (`ATHENA_ENABLE_VIX_TREND`) — new, directional VIX options with its own exit engine.

Bengio et al. formalized the idea that a learner (human, animal, or model) does better when
exposed to easy cases before hard ones, in a deliberately ordered sequence, rather than a
random or all-at-once mix — [*Curriculum Learning*, ICML 2009](https://dblp.org/rec/conf/icml/BengioLCW09.html).
Narvekar et al. extended this specifically to sequential decision-making agents (i.e. a
trading policy, not a one-shot classifier) — [*Curriculum Learning for Reinforcement
Learning Domains: A Framework and Survey*, JMLR 2020](https://jmlr.org/papers/v21/20-212.html).
Applied here: **graduate each component on evidence of difficulty-appropriate exposure,
not on "ran for a session."**

## The regime axis

`international_regime_tracker.py` classifies the tape into 9 states
(`brain/intl_regime_profile.py:87-95`): `GLOBAL_RISK_ON`, `US_LEADERSHIP`,
`GLOBAL_DECOUPLE`, `RECOVERY_RALLY`, `USD_STRESS`, `FLIGHT_TO_QUALITY`,
`CORRELATION_BREAK`, `GLOBAL_STRESS`, `UNKNOWN`. This isn't cosmetic — regime-dependent
market dynamics are the reason a strategy validated in one regime doesn't transfer to
another:

- Hamilton, *A New Approach to the Economic Analysis of Nonstationary Time Series and the
  Business Cycle*, Econometrica 1989 — the foundational result that market dynamics are
  regime-dependent, not stationary.
- Ang & Bekaert, *International Asset Allocation With Regime Shifts*, Review of Financial
  Studies 2002 — cross-asset correlations spike specifically in stress regimes (the
  academic version of `CORRELATION_BREAK`).
- Guidolin & Timmermann, *Asset Allocation Under Multivariate Regime Switching*, Journal of
  Economic Dynamics and Control 2007 — multivariate regime-switching allocation, structurally
  what the 9-state classifier is doing.

Every stage below is gated on regime *coverage*, not wall-clock duration.

## Statistical discipline between stages

Before any `ATHENA_ENABLE_*` switch flips, the shadow-mode evidence needs to clear a bar
higher than "looked right." Small-sample, single-pass evaluation systematically overstates
an edge:

- White, *A Reality Check for Data Snooping*, Econometrica 2000.
- Bailey, Borwein, López de Prado & Zhu, *The Probability of Backtest Overfitting*, Journal
  of Computational Finance 2015 ([SSRN](https://ssrn.com/abstract=2326253)).

## Stages

### Stage 0 — Regime classifier validity (blocking gate)

Nothing downstream means anything until the classifier is actually classifying.
`REQUIRED_ROLES` (`international_regime_tracker.py:221`) — `equity_dev_exus` (EFA),
`equity_em` (EEM), `fx_usd` (UUP), `rates_long` (TLT), `credit_hy_us` (HYG) — must all have
≥10 real ticks or the tracker stays `UNKNOWN`/`warming_up` and the brain stays gated off.

**Status as of this session: found broken, root-caused, fixed.** `_intl_tracker.err` showed
6,348 occurrences of IBKR Error 10197 ("No market data during competing live session")
across every symbol in the universe, recurring in an endless ~5-minute cycle: connect
succeeds → subscribe succeeds → ticks never arrive → tick-drought detected → full
reconnect (`conn.kick()`, fresh clientId) → succeeds again → still no ticks → repeat. A
`kick()` rebuilds the socket against the *same* Gateway session, so it can cure a dead
subscription but not a server-side "competing live session" hold — that only clears on a
Gateway re-login. Because `connectAsync` kept succeeding, the existing escalation path
(`ib_conn.py`'s `_escalate`, fired only by consecutive *connect* failures) never fired, so
`_gw_cycle_request.json` was never written and the watchdog's already-working Gateway-cycle
repair (`watchdog.py` `MODREQ_*`, confirmed `modreq_count: 0` all day) never got invoked for
this failure mode — an infinite loop with no escalation.

Fixed by adding a second escalation path: `ResilientIB.escalate_gateway_cycle()`
(`brain/ib_conn.py`) is a public hook onto the same `_escalate()` the watchdog already
honors. `IntlRegimeTracker` now tracks kicks issued since the last real tick
(`_kicks_since_tick`); the *second* kick that fails to cure the drought escalates straight
to a Gateway cycle request instead of kicking forever (`international_regime_tracker.py`,
`_resubscribe_if_drought`). The counter only resets when a real tick actually arrives.

Both files compile clean (`py_compile`). This is an escalation-path fix, not a data-feed
fix — it makes the tracker ask for the one remedy (Gateway re-login) that's actually known
to work, instead of retrying a remedy that can't.

### Stage 1 — VIX mean-reversion

Already proven. This is the curriculum's "easy examples." No gate — it's done.

### Stage 2 — EQUITY_MEAN_REVERT, shadow mode, gated by regime coverage

Run with `ATHENA_ENABLE_EQUITY=0` (current default) and read `WOULD ENTER-EQ` /
`WOULD EXIT-EQ` logs. Advance only once the shadow log shows clean signals across at least
one full `GLOBAL_RISK_ON` (trending, easy) episode — per Bengio's ordering, exposure should
be ordered by regime difficulty, not by elapsed session count.

### Stage 3 — Statistical gate before `ATHENA_ENABLE_EQUITY=1`

The scanner's `confidence` score (`stretch + turn`, `antigravity_scanner.py:207-210`) is a
hand-tuned heuristic, not a calibrated probability. Per White/Bailey, "it looked right for a
session" is the textbook data-snooping trap. Require a minimum shadow sample size (not a
single session) before flipping the switch.

### Stage 4 — VIX_TREND, same shadow + statistical gate, only after Stage 3 passes

Harder curriculum item: a brand-new exit engine (trailing arm/giveback/hard-stop) with zero
live track record. Gate identically to Stage 2/3, and only start it after equity has cleared
its own gate — don't stack two unproven components at once.

### Stage 5 — Rare/hard regimes rehearsed offline first

`CORRELATION_BREAK`, `GLOBAL_STRESS`, `USD_STRESS` are rare by construction — that scarcity
is *why* Stage 0 was starved of data in the first place. Per Bengio/Narvekar, the system's
first exposure to its hardest cases shouldn't be with live capital. `historical_bootstrap.py`
already pulls historical VIX bars; extend that pattern to replay known crisis windows (2018
Volmageddon, 2020 COVID crash, 2022 USD surge) through the classifier + brain offline,
confirming both correct regime labeling and correct profile suppression
(`enable_trading: false`, reduced `position_size_mult`) before ever trusting it live.

## Enforcement

`watchdog.py` already tracks per-daemon liveness and now (via Stage 0's fix) owns the
Gateway-cycle escalation contract end-to-end. The natural next step, if wanted, is encoding
Stages 2-4's evidence gates as code there too — so a switch literally cannot flip until its
stage's evidence exists, rather than relying on an operator's judgment call.

## References

- Bengio, Y., Louradour, J., Collobert, R., Weston, J. (2009). *Curriculum Learning*. ICML.
- Narvekar, S., Peng, B., Leonetti, M., Sinapov, J., Taylor, M. E., Stone, P. (2020).
  *Curriculum Learning for Reinforcement Learning Domains: A Framework and Survey*. JMLR 21(181).
- Hamilton, J. D. (1989). *A New Approach to the Economic Analysis of Nonstationary Time
  Series and the Business Cycle*. Econometrica 57(2), 357-384.
- Ang, A., Bekaert, G. (2002). *International Asset Allocation With Regime Shifts*. Review of
  Financial Studies 15(4), 1137-1187.
- Guidolin, M., Timmermann, A. (2007). *Asset Allocation Under Multivariate Regime
  Switching*. Journal of Economic Dynamics and Control 31(11), 3503-3544.
- White, H. (2000). *A Reality Check for Data Snooping*. Econometrica 68(5), 1097-1126.
- Bailey, D. H., Borwein, J. M., López de Prado, M., Zhu, Q. J. (2015). *The Probability of
  Backtest Overfitting*. Journal of Computational Finance ([SSRN 2326253](https://ssrn.com/abstract=2326253)).
