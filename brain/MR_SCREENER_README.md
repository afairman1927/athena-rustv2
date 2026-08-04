# Mean-Reversion Screener (read-only, IBKR data)

Ranks sector ETFs + liquid mid-caps by **how often they mean-revert** and
**whether the move survives transaction costs**. Built on top of the existing
scanner stack — it changes nothing else and journals *in addition to* what the
system already journals.

```
python mean_reversion_screener.py                 # one-shot ranked scan
python mean_reversion_screener.py --watch         # live trigger loop (5-min polls)
python mean_reversion_screener.py --json          # machine-readable
python mean_reversion_screener.py --self-test     # offline validation, no IB needed
START_MR_SCREENER_ASCII.bat                       # self-test + watch mode

python -X utf8 brain\mr_dashboard.py              # pretty live viewer (separate window)
START_MR_DASHBOARD_ASCII.bat                      # same, no IB connection of its own
```

## Guarantees

- **ALL data from IBKR.** Historical daily bars via `reqHistoricalData`
  (ADJUSTED_LAST, split/dividend adjusted); live prices AND live bid/ask via
  snapshot tickers. Requires IB Gateway on `IB_HOST:IB_PORT`
  (default 127.0.0.1:4002). Market data type 3 (live where subscribed,
  delayed elsewhere — same as the intl regime tracker). ClientId is
  randomized 500–9499 per the ghost-collision convention;
  `MR_SCREENER_CLIENT_ID` env var wins if set.
- **Read-only.** Market-data requests only — no orders, no UDP to the sniper.
- **No leveraged products.** Hard blacklist + `is_leveraged_etf` filtering on
  scanner merges (account permission constraint).
- **Additive journaling.** Never touches `vix_trades.json` or existing
  reports. Its own outputs:
  - `mean_reversion_journal.jsonl` — one line per scan run
  - `mean_reversion_triggers.jsonl` — one line per live state transition
  - `reports/SCREENER/{YYYY-MM}/{W##}/{date}_SCREENER.json` — full snapshots
    (same path convention as `session_reporter.py`)
  - `_mean_reversion_state.json` — latest full-scan mirror (gitignored)
  - `_mean_reversion_live_state.json` — latest per-poll status, written every
    watch tick (not just on transitions); this is what the dashboard reads
    for near-real-time numbers between full rescans

## Universe

11 SPDR sector ETFs + MDY/IJH benchmarks + ~65 curated liquid mid-caps by
mega-sector. Extend with:

- `--universe file.json` — `["SYM", ...]` or `{"SYM": "sector"}`
- `--from-scanner file.json` — merges symbols from the existing scanners'
  output (`premarket_candidates.json` or `sector_volatility_screener --json`),
  leveraged products dropped hard
- `--symbols XLE,CHRD` — ad-hoc subset

## What it measures (per symbol, 2y daily bars)

| Column | Meaning |
|---|---|
| FRQ/YR | reversion events per year: \|z20\| crosses beyond 2.0 (entry) |
| HIT% | fraction that crossed back through the 20d mean within 15 bars |
| MED-D | median bars from stretch to mean-touch — **the WHEN** |
| HL | AR(1)/OU half-life of the deviation from the 20d SMA (bars) |
| HURST | < 0.5 = mean-reverting, > 0.5 = trending (disqualifier) |
| GROSS% | mean signed move per event, wins *and* fails included |
| COST% | round trip: spread + IBKR commissions + slippage buffer |
| SRC | `IB_LIVE` = real bid/ask from the snapshot quote; `CS_EST` = Corwin-Schultz high/low estimate (closed session / empty book / quote wider than 5%) |
| NET/EV% | GROSS − COST — **the VIX lesson: this is the only edge** |
| NET/YR% | NET/EV × frequency — the ranking key |

Off-hours the live book is often wider than the RTH spread, so weekend/evening
scans overstate costs. That bias is deliberate — better to understate the edge
than repeat the VIX lesson.

`tradeable` requires: liquid (≥$20M/day), ≥6 events, hit ≥55%,
net edge > 0, half-life ≤ 12 bars.

## Catching reversions AS they happen

Every scan tags live status from the current price vs yesterday's closed
bands:

- `STRETCHED` — \|z\| ≥ 2.0, no confirmation yet (early warning)
- `TRIGGER` — stretched **and** price has pulled back toward the mean by
  ≥ 0.25σ off the extreme (reversal is starting *now*)

Each non-neutral name carries a forecast block:

- **WHERE**: target = 20d SMA, expected move % to target
- **WHEN**: expected bars to revert (median historical + half-life)
- **WHETHER**: net-after-cost expected move; `NO-GO` flag when cost ≥ edge

`--watch` keeps the IB connection open (auto-reconnects if the Gateway
drops), re-fetches daily history every 6h, then polls snapshot quotes
(default every 5 min) for tradeable + currently-stretched names and journals
every `NEUTRAL → STRETCHED → TRIGGER` transition with the full forecast and
the brain's current regime tag (read from `_vix_brain_state.json` if the VIX
brain is running — purely a read).

## Knobs

`--z-entry 2.0` `--timeout 15` `--min-dollar-vol 20e6` `--interval 300`
`--top 30` `--no-journal`

Cost model constants (`COMMISSION_PS`, `SLIPPAGE_BPS`) live at the top of the
module.

## Dashboard (`mr_dashboard.py`)

Pretty terminal viewer, separate process, **no IB connection of its own** —
it only reads the screener's own output files above. Safe to run in a second
window alongside `--watch`, and safe to run even before the screener has
started (shows "no data yet" instead of crashing).

```
python -X utf8 brain\mr_dashboard.py              # live view, refreshes every 5s
python -X utf8 brain\mr_dashboard.py --interval 10 --top 20
python -X utf8 brain\mr_dashboard.py --once       # one frame, for piping/logging
```

The `-X utf8` flag matters on Windows — without it, Python's default console
codepage can't encode the box-drawing / star glyphs and the dashboard crashes
on launch. `START_MR_DASHBOARD_ASCII.bat` sets this up for you.

Panels: header (regime, VIX, session clock, data freshness with a STALE
warning if the screener has stopped feeding it), live signals table (every
STRETCHED/TRIGGER name right now), the full ranked table (live status
overlaid on the last full scan), and a recent-transitions log.
