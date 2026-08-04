# Antigravity Scanner → Brain Integration (2026-07-03)

Plugged the Antigravity Scanner into the VIX day brain as an **alternative-play source**.
VIX mean-reversion (the proven ~60% edge) keeps absolute precedence; the scanner only
supplies a play when VIX is quiet, and the brain can now route that play to the sniper.

## Decision logic (what actually happens)

1. **VIX mean-reversion runs first, unchanged.** `signal_loop()` fires VIX option entries
   exactly as before. This is the priority strategy and is untouched.
2. **The scanner proposes ONE best alternative** in `_antigravity_state.json` → `plan`:
   it compares the best **equity mean-reversion** setup (long-only, oversold + stabilising)
   against a **VIX trend-following** setup and emits whichever has higher confidence, or
   `NONE` if neither clears `MIN_CONF` (0.45).
3. **The brain's new `scanner_alt_loop()` acts on the plan only when VIX yields:**
   - never opens while a VIX position is open, or while VIX is signalling (z ≥ threshold or
     price at a band). It **flattens any open equity the moment VIX wants the slot.**
   - shared cash-account cap of 1 position across VIX + equity.
   - honours the existing gates: daily-loss limit, cooldown, RTH-only for equities.
4. **`EQUITY_MEAN_REVERT`** → long equity routed to the sniper (which already maps short
   tickers to STK/SMART — no Rust recompile needed). Exits are driven by the scanner's live
   z-score: take-profit at `EQUITY_EXIT_Z` (−0.3), stop at `EQUITY_STOP_Z` (−3.0), time-stop
   `EQUITY_MAX_HOLD_MIN` (120m).
5. **`VIX_TREND`** → long VIX option in the trend direction (CALL up / PUT down), with its
   **own trend-exit engine** (separate from the MR exits): trailing stop on the underlying
   (arms after `TREND_ARM_PTS`, exits on `TREND_GIVEBACK_PTS` giveback), hard stop
   (`TREND_STOP_PTS` against), trend-break (scanner VIX slope flips past `TREND_SLOPE_FLIP`),
   regime-flip (scanner → `VIX_MEAN_REVERTING` hands the trade back to the MR brain), and a
   time-stop (`TREND_MAX_HOLD_MIN`). Routed as a VIX option (OSI → CBOE), one at a time.
   Gated behind `ATHENA_ENABLE_VIX_TREND` (default OFF).

## Fail-safe (scanner down / stale)

- Brain never blocks on the scanner. Missing/stale state → logs, stays **VIX-only**.
- After the state goes fresh again the brain waits `SCANNER_WARMUP_SEC` (180s) before trusting
  a freshly-restarted scanner — "give it a few minutes to gain confidence."
- The **watchdog** now supervises the scanner: it's in `PROCESS_REGISTRY`, `STATE_FILE_LIVENESS`
  (`_antigravity_state.json`, 150s), and `COLD_START_DAEMONS` — revived if the process dies.

## Switches / kill

- `ATHENA_ENABLE_TRADING=1` — master live-fire (currently **ON** in your `.env`; VIX routes live on paper 4002).
- `ATHENA_ENABLE_EQUITY=1` — **separate** switch for equity plays. **Default OFF** → equities log
  `WOULD ENTER-EQ` in watch mode until you flip it. Recommend observing agreement first.
- `ATHENA_ENABLE_VIX_TREND=1` — **separate** switch for VIX trend plays. **Default OFF** → logs
  `WOULD ENTER-VT` / `WOULD EXIT-VT` in watch mode until you flip it.
- `ATHENA_EQUITY_DOLLARS` — $ per equity entry (default 300).
- Kill switches unchanged: `_BRAIN_STOP` sentinel, `ATHENA_KILL_ALL.bat` (now also stops the
  scanner + UI).

## Process wiring

- `ATHENA_START_ALL.bat` — launches `antigravity_scanner.py` [3b] and the screener UI
  `api_screener.py` [3c] (http://127.0.0.1:8080).
- `ATHENA_KILL_ALL.bat` — terminates both.
- `api_screener.py` switched to `reload=False` so it's a single, guardable/killable process.

## Dashboards (real vs would-enter, separated by book)

Every position now carries a `book` (VIX-MR / EQUITY / VIX-TREND) and a `mode`:
**LIVE** = a real order was routed to the sniper; **WATCH** = would-enter only (logged,
no order). Because VIX-MR fires while equity/trend are still flag-gated, a book can be
LIVE while another is WATCH — the badges make that explicit.

- `_vix_brain_state.json` now includes `positions` (VIX-MR), `equity_positions`,
  `vix_trend_positions`, and a `books_mode` summary.
- **Terminal** (`brain_dashboard.py`): the positions view is split into three labeled
  sections, each with a `[LIVE]` / `[WATCH]` badge.
- **Web** (`screener_ui/index.html`): a "Positions & Signals" panel with the same three
  sections and colour-coded LIVE/WATCH badges, served by a new `/api/brain` endpoint and
  polled every 2s. (Also fixed the candidate table to the scanner's new `confidence` field.)

## School (learning loop for the new books)

The two scanner books now feed the learner (`athena_learn.py`), kept **separate** from the
VIX regime model so they can never corrupt the proven per-regime knobs.

- **Journal:** every equity / VIX-trend close is appended to `scanner_trades.json` (root),
  tagged `book`, `mode`, `entry_regime`, `pnl_pct` (return on capital, comparable across
  books), held time, confidence, exit reason. Written on close in the brain.
- **Grade:** `learn_now()` now also runs `learn_scanner_books()` — per-book win-rate /
  profit-factor / avg return, overall and by regime.
- **Tune (guardrailed):** it writes `learned_scanner.json` with, per book:
  `size_mult` (0.5–1.5) and `min_confidence` (0.45–0.85). Winning book → sizes up, bar stays
  low. Losing book → sizes down, bar goes **up** (only higher-conviction plans fire). Needs
  `MIN_TRADES_PER_BOOK` (6) before it moves anything; each cycle nudges 30% toward target.
- **Apply:** the brain reads it live — equity `$` size and VIX-trend qty scale by `size_mult`;
  a plan below the learned `min_confidence` for its book is skipped.
- **Advisory only:** `recommend_enable` surfaces "this book looks good enough to consider
  live," but it NEVER flips `ENABLE_EQUITY` / `ENABLE_VIX_TREND` — those stay yours.
- **Visible:** `_vix_brain_state.json` carries `books_learned`; the web panel shows a
  per-book "school: N trades · WR · PF · size · minConf · ✓ consider live" line.

Files: `athena_learn.py` (grading + tuning + `learned_book_*` readers), brain (journal +
apply + surface), `screener_ui/index.html` (school line). Verified end-to-end: winning book
→ size 1.15× / floor 0.45; losing book → size 0.85× / floor 0.57 / recommend=False.

## Files changed

- `brain/antigravity_scanner.py` — emits `plan`, `symbols` map, `updated_epoch`; atomic writes.
- `brain/vix_mean_revert_brain.py` — scanner reader, warmup/staleness gating, equity book +
  `scanner_alt_loop`, shared position cap.
- `brain/watchdog.py` — scanner supervision (3 registry entries).
- `brain/api_screener.py`, `ATHENA_START_ALL.bat`, `ATHENA_KILL_ALL.bat` — process wiring.

## Verified

- All four Python files compile clean (`py_compile`, real machine, `-X utf8`).
- Scanner plan-selection tested end-to-end: oversold+stabilising → EQUITY_MEAN_REVERT;
  falling knife → rejected; VIX ripping → VIX_TREND CALL; quiet → NONE; both qualify →
  higher-confidence wins.
- Brain gating tested: fresh+warmup → holds; fresh+warmed → serves plan; stale/missing → None.

## Recommended rollout

1. Run the stack; open the UI; confirm `plan` populates and matches conditions.
2. Leave `ATHENA_ENABLE_EQUITY=0` for a session — watch `WOULD ENTER-EQ` / exit logs for sanity.
3. Flip `ATHENA_ENABLE_EQUITY=1` only after the equity picks + scanner-driven exits look right.
4. Flip `ATHENA_ENABLE_VIX_TREND=1` only after the `WOULD ENTER-VT` / `WOULD EXIT-VT` logs
   show the trend entries + exits behaving sensibly against the tape.

## VIX trend exit tuning (defaults)

`TREND_STOP_PTS=1.5` (hard stop, VIX pts against), `TREND_ARM_PTS=1.0` (favourable run before
the trail arms), `TREND_GIVEBACK_PTS=0.75` (retrace from peak to exit), `TREND_SLOPE_FLIP=0.02`
(scanner slope reversal = trend broken), `TREND_MAX_HOLD_MIN=90` (time-stop). All in
`vix_mean_revert_brain.py` near the top.
