# Leveraged-ETF options: spread-capture book — DESIGN ONLY (2026-07-15)

Status: **spec, journaled-only, with order logic via MCP Server already set up for Public.com.**

## Why this is a new module, not an MR-screener extension

The MR screener's edge is statistical reversion (z-score vs 20d mean, hit
rate, half-life). What's described here is a different edge entirely:

> **Edge = (ask − bid) realized on entry+exit, captured because IV/spread
> widens exactly when everyone else is chasing a directional move** — not "did
> the price mean-revert." The underlying's long-term drift (TQQQ/QLD trend up
> over time) is a tailwind on the option's decay profile, not the thesis.

Bolting that onto `mean_reversion_screener.py` would blur two different P&L
drivers in one journal and make it impossible to attribute results correctly.
It gets its own file, own journal, same pattern as every other brain module
(read-only/paper by default, explicit opt-in to go live).

Working name: `spread_capture_book.py`.

## Account-permission split — single source of truth

Two brokers, two permission sets, currently kept apart only by convention and
by which MCP tools are visible in a given session. That's not durable. Fix:
one config file, every module reads from it, nothing hard-codes a broker
assumption inline.

```
# account_permissions.json (new, repo root)
{
  "ibkr": {
    "leveraged_inverse_etfs": false,
    "vix_options_max_level": 2,
    "notes": "existing is_leveraged_etf blacklist in mean_reversion_screener.py stays as belt-and-suspenders"
  },
  "public": {
    "leveraged_inverse_etfs": true,
    "vix_options_max_level": 2,
    "leveraged_universe": ["TQQQ", "QLD", "SQQQ", "SSO", "UPRO", "SPXU"],
    "notes": "spread_capture_book.py is Public-only; must refuse to run if ATHENA_ACCOUNT=ibkr"
  }
}
```

Env convention (matches `ATHENA_ENABLE_EQUITY` / `ATHENA_INTL_*` pattern
already in use):

```
ATHENA_ACCOUNT=public            # public | ibkr — which permission set applies
ATHENA_SPREAD_CAPTURE_ENABLED=0  # off by default, same as other new modules
```

Every module — old and new — should resolve its allowed-instrument list from
`account_permissions.json` keyed by `ATHENA_ACCOUNT`, rather than each file
carrying its own blacklist. The MR screener's existing `is_leveraged_etf`
filter doesn't need to change (IBKR stays blocked either way), but it should
eventually read from the same file so there's one place to update, not two.

## What "in action" would actually gate on

This is a liquidity-provision play, so it only makes sense inside a
volatility regime, not all the time. Proposed entry gate — all of:

- **IV-regime**: current IV percentile (or VIX itself, since TQQQ/QLD IV
  tracks broad-market vol) above a floor — e.g. VIX > 20th percentile of
  trailing 60d, or an explicit IV-rank threshold on the option chain itself.
- **Spread-width gate**: quoted bid/ask on the target contract wider than
  some multiple of its "normal" spread (needs a rolling baseline — same
  Corwin-Schultz-style estimate the MR screener already uses for `CS_EST`,
  reusable here).
- **Fill-quality target**: only log/consider a "capture" when the realized
  fill is within some tolerance of bid (buy) / ask (sell) — this becomes the
  actual performance metric, not directional P&L.
- **Optional directional lean**: MR screener's STRETCHED/TRIGGER tags on the
  underlying (QQQ) could bias strike/side selection, but this is a lean, not
  a signal the book depends on.

## Journal schema (additive, mirrors MR screener convention)

`spread_capture_journal.jsonl` — one line per fill pair (entry+exit or leg):

```
{
  "ts": "...", "account": "public", "symbol": "TQQQ", "structure": "straddle",
  "iv_rank_at_entry": 0.82, "quoted_spread_pct": 0.11,
  "fill_side": "bid", "fill_vs_mid_pct": -0.09,   # how close to bid/ask, not P&L
  "exit_fill_vs_mid_pct": 0.08,
  "gross_pnl": 0, "cost_pnl": 0, "net_pnl": 0
}
```

The `fill_vs_mid_pct` fields are the actual thing being tested — whether the
"filled near bid, sold near ask" intuition holds up quantitatively before any
sizing decision leans on it.

## What this doc deliberately does NOT do

- No order placement code, no `preflight_*` / `place_*` calls against the
  Public.com MCP tools.
- No claim about win rate or expected edge — that's an empirical question
  once the journal has real fills in it, paper or live-shadowed.
- No change to `mean_reversion_screener.py`'s existing IBKR leveraged-ETF
  blacklist.

## Suggested next step (not done here)

1. Stand up `account_permissions.json` and have the MR screener read its
   blacklist from it (mechanical refactor, no behavior change).
2. Write `spread_capture_book.py` as **read/journal-only**: pull TQQQ/QLD
   option chain + quotes via the Public.com MCP tools, compute IV-rank and
   spread-width, log candidate windows to `spread_capture_journal.jsonl` —
   no orders.
3. Run that shadow-journal for a few weeks across a few IV regimes before
   deciding whether "filled near bid, sold near ask" survives contact with
   real quotes, and only then talk about sizing/execution.

---

## Implementation status (2026-07-16)

Steps 1 and 2 are done; step 3 (weeks of shadow-journaling) is now the
gating activity before any sizing/execution discussion.

**Step 1 — `account_permissions.json`** stands at the repo root with the
exact ibkr/public blocks above, plus a shared top-level `leveraged_blacklist`
list (the MR screener's 48 symbols). `mean_reversion_screener.py` now builds
`LEVERAGED_BLACKLIST` as the **union** of its built-in set (kept verbatim as
the belt-and-suspenders floor) and the config list — the config can add
symbols but can never shrink the set, so a missing/broken file never widens
permissions. `--self-test` passes; no behavior change with the file present.

**Step 2 — `brain/spread_capture_book.py`** (journal-only, no order code):

- Does NOT talk to any broker API itself. A Claude session / scheduled task
  pulls chains + quotes via the Public.com MCP tools and feeds a snapshot
  JSON via `--snapshot file|-` (shape documented in the module docstring).
- Hard guards, all verified: refuses `ATHENA_ACCOUNT=ibkr` (exit 2), refuses
  a missing/unreadable permissions file (fail closed), skips symbols outside
  `public.leveraged_universe`.
- `ATHENA_SPREAD_CAPTURE_ENABLED=0` default = dry run: full analysis and
  console output, nothing journaled. `=1` or `--journal` opts in.
- Gates per the spec: IV-rank of ATM IV over a trailing 60d observation
  history (needs 10 obs) OR VIX percentile over trailing 60d (floor 0.20
  each), AND quoted spread ≥ 1.5× the rolling per-bucket baseline
  (symbol × DTE-bucket × moneyness-bucket, median of per-scan medians,
  needs 5 scans to arm — `INSUFFICIENT_BASELINE` until then).
- Baselines persist in `spread_capture_baseline.json` (durable, not `_*`);
  latest scan mirrors to `_spread_capture_state.json`.
- Fill quality: `--log-fill` journals paper/shadow fills with
  `fill_vs_mid_pct` and `fill_vs_spread` (−0.5 = at bid, +0.5 = at ask;
  `at_edge_within_tol` = within 0.15 of the intended side). Round-trip
  capture = exit `fill_vs_spread` − entry `fill_vs_spread` (1.0 = full
  quoted spread realized).
- `--self-test` (offline, no writes) covers spread math, bucketing,
  percentile/rank, fill scoring, both refusal paths, and an end-to-end
  synthetic-chain gate check. Passing as of 2026-07-16.

**Step 3 — how to run the shadow journal:** set
`ATHENA_SPREAD_CAPTURE_ENABLED=1`, then on whatever cadence the fetch
session runs:

```
python brain/spread_capture_book.py --snapshot <chain_snapshot.json>
python brain/spread_capture_book.py --status        # baseline coverage check
```

The spread gate stays silent for the first 5 scans per bucket and IV-rank
for the first 10 — by design. Expect the first ~2 weeks to mostly build
baselines.
