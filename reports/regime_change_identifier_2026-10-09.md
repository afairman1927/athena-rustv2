# Regime Change Identifier: Pre-Open Read, 2026-10-09 (Fri)

**Run time:** ~04:09–04:30 ET. The open in question is **today, 09:30 ET**.

**Catalysts today:**
- UMich prelim sentiment at 10:00 ET.
- Delta and BlackRock earnings (pre-market).
- **This is a weekend-gap Friday.** Hormuz tanker attacks, the US naval blockade of Iranian ports and Hurricane Isaias are all still live going into Saturday and Sunday.

**Dated risks inside the option windows:**
- **10/21 expiry (12 DTE):** expires before the Oct 27–28 FOMC. **The pre-midterm strike risk has been publicly taken off the table.** Trump said the US will not attack Iran before Nov 3.
- **11/18 expiry:** holds the FOMC, the Nov 3 midterms, **and the post-midterm window.** Reports say plans exist for three days of strikes on Iranian military and energy targets.

**Status:** EXPLORATORY / OBSERVATIONAL. This is not a gated or validated signal. **No trades placed, no orders cancelled, no journal written, no live state or config modified.**

**Data note:**
- Public.com was not used.
- The IBKR MCP VIX snapshot returned `{}` (empty). The IBKR account endpoints (positions, orders, trades) all returned server errors.
- VIX spot comes from the brain (15.26, tick age 2s) and CBOE (current 15.26). They agree.
- **CBOE's chain URL now 307-redirects** to `cdn-api.cboe.com`. A `curl -L` fetch worked. No code in either brain references that URL, so this is a note only.

## TL;DR

- **The transition warning did not confirm, and it's being unwound overnight.**
  - Thursday was the stress test the report asked for. Brent hit **$105+**, the 10Y touched **5.35%**, the Nasdaq fell **−1.25%** on an OpenAI-revenue scare, and Iran stepped up attacks on tankers in Hormuz.
  - **The VIX opened at 15.45, spiked to 16.46, and closed at 15.41.** This is the **fourth straight day the VIX market sold the pop.**
- **Overnight: de-escalation on three fronts.**
  - **Iran.** Trump says there are "productive discussions" and no strike before the midterms. The 10/21 strike risk is gone.
  - **Rates.** The 30Y auction was strong (2.54 bid-to-cover), and the 10Y is back to **5.24%**.
  - **AI.** OpenAI is reported to expect a $70B+ run-rate, which reverses Thursday's scare.
  - **Market reaction.** Brent is −1.2% at **~$103.0**. Euro Stoxx futures are **+0.7%** and US futures are rebounding. The Nikkei is flat (it recovered from −1% intraday) and the Sensex is +1.2%.
  - **VIX GTH is 15.26 (−0.15).**
- **Stress tells: 0 of 3** (from 2 of 3).
  - ❌ 10Y ≥ 5.25%: it's at 5.24%, marginal.
  - ❌ Europe red: futures are green.
  - ❌ VIX > 17.
- **Flip-to-long-vol checklist: 0–1 of 3.**
  - Brent is sitting right on the $103 line.
  - 10Y ≥ 5.35% with SPX red: ❌.
  - VIX close ≥ 17: ❌.
- **Invalidation is half met.** The 10Y is below 5.25% ✅, but Brent is still above $100 ❌.
- **Regime call: CALM DRIFT, with an armed tail. The warning is downgraded to WATCH.**
  - **Follow the VIX trend, which is down and sell-the-pop.**
  - The surprise risk has moved out of the 10/21 window and into **11/18 plus the weekend gap.**
- **Trade now? No.** GTH quotes are stale (S001).
  - **Primary (the "lucky reversion" entry):** the **11/18 20/25 call spread at ≤ 0.52** on a relief open (VIX 14.8–15.1). The close mid was 0.56. That would be the cheapest Nov wing of the week, with the post-midterm Iran window inside it.
  - **Trend-follow ticket (conditional):** the **10/21 17/16 put spread at ≤ 0.40**, bought only *into* a VIX pop. Detail is in §4.

## 1. What changed since Thursday's pre-open report

| Channel | Thu pre-open (10/8 report) | Now (Fri ~04:15 ET) | Read |
|---|---|---|---|
| VIX spot | GTH 15.60 | Thu **O 15.45 / H 16.46 / L 15.15 / C 15.41**. **GTH 15.26 (−0.15)** | Spike sold again (fourth day) |
| VIX Oct fwd (10/21) | ~17.70 | **~17.34** (parity across 15–18) | **−0.36.** The front event premium is coming out |
| VIX Nov fwd (11/18) | ~17.88 | **~17.86** | Flat. Nov keeps its premium |
| Contango over spot (vs close) | +2.6 / +2.8 | **+1.9 (Oct) / +2.5 (Nov)** | Front flattening toward spot |
| VVIX (brain) | 83.2 | **87.7** | Up despite the fade. Wings still bid |
| VIX iv30 (CBOE) | 92.6 | **76.1 (shown −2.46)** | CBOE's field is internally inconsistent (see Data conflicts) |
| US 10Y | 5.335% | Thu intraday **5.35%** → **5.24%** now | Strong 30Y auction capped it |
| 30Y auction | Pending | **5.618% high yield, 2.54 bid-to-cover** (avg ~2.41) | Demand was there. Rates trigger defused for now |
| Fed | ~78% Dec hike | ~81% Dec hike. Waller: more hikes likely, "flexibility" on pace | Hawkish, but priced |
| US cash Thu | — | **SPX −0.47%, Nasdaq −1.25%, Dow +0.10%**. MU −4.8%, AVGO −4.6%, ORCL −5.8%, NVDA −2.9% | Tech-led drop with a calm VIX. AI-specific, not systemic |
| US futures Fri | Unverified | Rebounding on OpenAI's $70B+ run-rate report (TE). **Not verified from a live quote** | Risk-on open likely |
| Oil | Brent ~$103.9 | Thu peak **>$105**, then faded on Trump's comments. **Now ~$103.0 (−1.2%)**. WTI settled $91.49 | Still elevated. The tanker war continues |
| Iran / Gulf | Strike options before the midterms | **"Productive discussions." No attack before Nov 3. Blockade stays.** Plans reportedly drawn up for 3-day strikes. **Iran hit 9 tankers in a week**, and Hormuz flow is ~30% below normal | **Pre-midterm risk is off. Post-midterm risk is on.** The tanker war is the weekend wildcard |
| Asia Fri | Nikkei −1.42% | **Nikkei ~flat** (69.0k, recovered from −1%). **Sensex +1.21%**, Shanghai +0.1%. JPY 158.3 | Stabilised |
| Europe | STOXX 50 −1.2% (pre-open) | Thu close **STOXX 50 −0.8%, STOXX 600 −0.7%** (periphery yields, banks −3%). **Fri futures +0.7%** | Relief open expected |
| Brain intl label | GLOBAL_DECOUPLE | **GLOBAL_RISK_ON**, p(transition) 0.0, vol_ratio 1.62 | Matches the overnight tone |
| India VIX (brain) | z 2.07 | z 1.57, −4.8% | Easing |

## 2. Regime call

**CALM DRIFT, with an armed tail.**

- **The trend held through a real stress test.** On Thursday, oil was +5% intraday, the 10Y hit a 24-year high, the Nasdaq fell 1.25%, and Iran attacked tankers in Hormuz. The VIX still couldn't hold 16.5.
  - This week the US vol market has sold every pop: Mon, Tue, Wed and Thu.
  - **The trend is "VIX down / mean-revert to ~15."** Follow it.
- **What changed versus yesterday:**
  1. **The dated catalyst moved.** Trump publicly ruled out a pre-midterm strike, so the 10/21 window lost its event. That's why the Oct forward fell 0.36 while the Nov forward stayed flat.
  2. **The rates trigger was defused**, at least for this week. The 30Y auction cleared at the screen with strong cover.
  3. **The AI wobble was reversed** overnight by the $70B run-rate report.
- **What did *not* change (why the tail is still armed):**
  - **The tanker war in Hormuz.** It's kinetic and ongoing, and it can produce a weekend headline.
  - **The blockade** stays in place.
  - **Brent is still ~$103,** a 64% year-on-year gain.
  - **The 11/18 window** still holds the FOMC, the midterms and the reported post-midterm strike plans.
  - **VVIX rose to 87.7** while spot fell. Someone is still paying for wings.
- **The likely surprise, ranked:**
  1. **Relief grind (most likely).** Green open, VIX 14.8–15.2, and a quiet Friday. Then the weekend decides.
  2. **Weekend tanker or kinetic headline.** Monday opens with a gap. This matters most for anyone short vol into the weekend, and it's the best argument for holding a *small* Nov wing over a front short-vol position.
  3. **Rates re-break.** Hot UMich inflation expectations at 10:00 push the 10Y back above 5.3%. Less likely after the auction.
- **The "catch markets by surprise" angle.**
  - **The crowd is positioned for calm in the front.** The 10/21 16P has **271k OI** (another 58k traded Thursday) and the 17P has 237k.
  - **The crowd is buying the Nov wing:**
    - The 11/18 25C OI went **231k → 269k (+38k)**, on 38.5k volume.
    - The 20C went 289k → 306k, and the 16C traded 10k.
  - **That's a split book: calm through 10/21, then tail risk in November.**
  - The surprise *against* that book would be an event **before 10/21**, like a tanker or Hormuz escalation. The front is now priced for that *not* to happen. Hold that thought, but there's no trade in it at a $2k account size.
- **What would re-arm the transition warning:** Brent > $106 *or* a VIX close ≥ 16.5, *or* any confirmed US–Iran exchange of fire.
- **What would confirm calm drift (the full invalidation):** Brent < $100 with the 10Y < 5.25%. Then retire the long-vol lean entirely.

## 3. Premiums: CBOE delayed chain, Thu 10/8 close

**Caveat (S001):** quotes are stamped at Thursday's close (spot 15.41). GTH is 15.26, so calls should be slightly offered and puts slightly bid at the open. IVs and deltas come from CBOE's model.

### 10/21 monthly (12 DTE). F ≈ 17.34

| Strike | Call bid/ask | Δ | OI | Thu vol | Put bid/ask | Put OI / vol |
|---|---|---|---|---|---|---|
| 15 | 2.32 / 2.44 | 0.94 | 12k | 0.5k | 0.02 / 0.05 | 45k / 0.7k |
| 16 | 1.47 / 1.59 | 0.80 | 16k | 1.5k | **0.16 / 0.23** | **271k / 58.0k** |
| 17 | 0.93 / 1.03 | 0.59 | 46k | 1.6k | 0.59 / 0.68 | 237k / **24.9k** |
| 18 | 0.67 / 0.76 | 0.42 | 91k | 4.7k | 1.31 / 1.42 | 180k / 7.1k |
| 19 | 0.51 / 0.59 | 0.31 | 212k | **16.1k** | 2.15 / 2.17 | 104k |
| 20 | 0.38 / 0.45 | 0.24 | **348k** | 5.8k | 3.00 / 3.15 | 93k |
| 22 | 0.21 / 0.27 | 0.15 | 162k | 4.8k | 4.80 / 4.95 | 16k |
| 25 | 0.12 / 0.17 | 0.08 | 212k | 10.0k | — | — |
| 30 | 0.07 / 0.11 | 0.05 | 230k | 5.7k | — | — |

### 11/18 monthly (FOMC, midterms, post-midterm Iran window). F ≈ 17.86

| Strike | Call bid/ask | Δ | OI | Thu vol | Put bid/ask | Put OI / vol |
|---|---|---|---|---|---|---|
| 15 | 3.00 / 3.15 | 0.85 | 8k | 3.5k | 0.21 / 0.27 | 129k / 5.0k |
| 16 | 2.39 / 2.51 | 0.73 | 11k | **10.1k** | 0.58 / 0.66 | 119k / **10.7k** |
| 17 | 1.99 / 2.09 | 0.62 | 8k | 0.7k | 1.16 / 1.25 | 142k |
| 18 | 1.72 / 1.81 | 0.54 | 52k (from 47k) | 9.0k | 1.88 / 1.98 | 59k / 8.7k |
| **20** | **1.37 / 1.45** | 0.41 | **306k (from 289k)** | **15.6k** | 3.50 / 3.55 | 70k |
| 22 | 1.10 / 1.18 | 0.33 | 168k | 0.5k | 5.20 / 5.35 | 66k |
| **25** | **0.81 / 0.89** | 0.25 | **269k (from 231k)** | **38.5k** | 7.90 / 8.05 | 7k |
| 30 | 0.54 / 0.61 | 0.17 | 378k | 12.6k | — | — |

### Reference structures (Thursday-close mids, not tradeable prices)

| Structure | **Thu mid** | Wed | Tue | Mon | Max payoff | Breakeven at expiry |
|---|---|---|---|---|---|---|
| 10/21 18/16 put spread | **~1.17** | 1.03 | 1.23 | 1.29 | 2.00 | 16.83 |
| **10/21 17/16 put spread** | **~0.44** | 0.35 | 0.49 | 0.54 | 1.00 | 16.56 |
| 10/21 18/22 call spread | **~0.48** | 0.54 | 0.44 | 0.46 | 4.00 | 18.48 |
| 10/21 20/25 call spread | **~0.27** | 0.31 | 0.27 | 0.31 | 5.00 | 20.27 |
| **11/18 20/25 call spread** | **~0.56** | 0.54 | 0.52 | 0.55 | 5.00 | 20.56 |
| 11/18 18/25 call spread | **~0.92** | 0.92 | 0.89 | 1.02 | 7.00 | 19.92 |
| 11/18 20/22 call spread | **~0.27** | 0.30 | 0.26 | — | 2.00 | 20.27 |
| 11/18 25/30 call spread | **~0.28** | 0.26 | — | — | 5.00 | 25.28 |

**Read:**

- **The Nov 20/25 has been pinned at 0.52–0.56 all week.** Spot moved 15.0 → 15.6 → 15.4, and the Nov forward has barely moved off ~17.8–17.9.
  - The Nov wing is *not* cheapening with the calm, because real money keeps adding (+38k at 25C).
  - **So the "better entrance" for the Nov wing is a relief-rally morning like today's,** not a later day. The post-midterm risk is a known, dated event, and it won't decay out of the price early.
- **The front event premium is draining.** The 10/21 call spreads fell (18/22 went 0.54 → 0.48, and 20/25 went 0.31 → 0.27) as the Oct forward dropped 0.36.
- **The front put spreads are slowly getting dearer.** The 17/16 went 0.35 → 0.44, and it will rise further at the open with GTH lower.
  - This is the structure that "follows the trend down." It pays the full 1.00 if VIX settles ≤ 16 on 10/21.
  - The front forward at 17.34 against spot ~15.3 is ~2 vol points of roll-down, if the trend holds 12 more days.

## 4. Entry plan for today

| When | Condition | What it means |
|---|---|---|
| **Now → 09:30** | GTH 15.26, Europe and US futures green, Brent −1.2%, stale quotes | **No trades.** At 08:00, check for any overnight Hormuz or tanker headline and confirm ES is green. |
| **Base case: relief open.** VIX opens 14.8–15.2 | — | **Primary: 11/18 20/25 call spread ≤ 0.52** (hard max 0.56), 09:45–11:00. This is the "lucky reversion" entry: cheapest Nov wing of the week, with the post-midterm window, FOMC and tanker war inside it. Small, defined-risk size. Tail-only alternative: **11/18 25/30 ≤ 0.25.** |
| **If already holding the 11/18 20/25** | — | Hold. Don't add above 0.60. Don't sell on a weekend-calm Friday. The thesis is dated to Nov, not today. |
| **Trend-follow ticket (follows the VIX down)** | **Only if VIX pops to ≥ 15.8 intraday and then fails**, the same pattern as Mon–Thu. Brent must be < $104 | **10/21 17/16 put spread ≤ 0.40.** Max 1.00, breakeven ~16.6. You're buying the calm-trend payoff *on the spike*. That spike is the "better entrance," and it has shown up every day this week. **Skip it if the spike comes from a Hormuz or kinetic headline:** that's the scenario that breaks it. |
| **Front event call spreads (10/21 18/22, 20/25)** | — | **Dropped.** The pre-midterm strike is publicly off, and the Oct forward is deflating. Don't pay for an event that was explicitly ruled out. |
| **Short-front 18/16 put spread** | — | **Still shelved.** It's wider and pricier (1.17), and the 17/16 expresses the same view at less than half the debit. |
| **Re-arm** | Brent > $106, or VIX ≥ 16.5 into the close, or a confirmed US–Iran exchange | Back to TRANSITION WARNING. **Don't buy put spreads.** Nov wing entry max goes to 0.65. |
| **Stand aside** | VIX 15.3–15.8 chop, no oil direction | Normal for a pre-weekend Friday. Do nothing. |
| **Weekend sizing** | — | Anything short vol at the close (including the put spread) carries the Hormuz gap risk into Monday. **Keep it to one small, defined-risk unit.** |

**Why the bias moved back:** yesterday's "TRANSITION WARNING" needed the VIX market's own confirmation, which was a close ≥ 17 or > 16.5 into the close. **It got 16.46 intraday and a 15.41 close.** The macro shocks were real, and the VIX still sold them. Then all three overnight catalysts de-escalated. The honest read is that the flip didn't happen. The trend is still calm drift, and the remaining event risk is dated to November.

**Honesty note:**
- None of this is a validated edge. VIX-MR failed its first honest walk-forward (2026-08-03) and is research-KILLed (S003).
- These thresholds are ad hoc from this report series, not pre-registered.
- **Check on yesterday's heuristics.**
  - The 11/18 20/25 ≤ 0.58 entry was available: the close mid was 0.56, and the 15.15 low gave the dip.
  - The "Brent holds > $103 into 10:30" front-ticket condition triggered (Brent > $105). **That ticket would now be marked down about 0.04** (10/21 20/25 went 0.31 → 0.27).
  - **The "rates break → vol pop" thesis failed again.** That's twice now that a 10Y print at or above 5.35% didn't lift VIX spot.
  - The put-spread shelving cost little (0.35 → 0.44 is a missed gain only if it had been bought, and the 16.46 spike would have scared anyone out).
  - It's n=4 and still not evidence.

## 5. System state and operator items

1. **🔴 The sniper routed 7 live orders on Thursday for a "VIX 261009" expiry that CBOE does not list.**
   - **What the log shows.** `School/autopilot_sniper.log` shows Orders #1–#7 "placed" (BUY/SELL on 261009 C18, P18, P18.5 and C18.5 at $0.18–$0.37), with the last one at ~14:15 ET Thursday (`BUY VIX 261009C00018500 @ $0.26`).
   - **Why it's a problem.** CBOE's chain lists VIXW 10/14 and 10/28 and the 10/21 monthly, with **no 10/09 expiry.** This is the brain's `target_expiry 20261009` (flagged since 10/6) reaching the order path.
   - **What I couldn't verify.** The IBKR MCP positions, orders and trades endpoints all errored, so **I can't tell whether these were rejected, resolved to some other contract, or filled.** The brain shows `positions: []` and `session_trades: 0`, which **conflicts** with 7 "placed" orders.
   - **Before 09:30:** check Gateway or Account Management for fills and working orders from 10/8. The pause recommendation for VIX-MR stands (`books_mode VIX-MR: LIVE`). Nothing was changed by me.
2. **🟡 Overnight brain:** reconnected (client 987, tick age 5s), but with **36 reconnects today** (last at 03:13). VIX is no longer frozen. Watch Gateway stability.
3. **🟡 `vix3m == spot (15.26)` and `contango 0.0` in both brains are the missing-feed fallback**, not a flat curve. The real curve is +1.9 / +2.5 (§1).
4. **🟡 The IBKR MCP VIX snapshot returned empty** (it worked yesterday), and the account endpoints errored. Possibly a pre-dawn maintenance window. Recheck after 06:00.
5. **🟢 The intl label `GLOBAL_RISK_ON`** (p = 0.0) now agrees with the overnight tape. Yesterday's under-read resolved in the "risk-on" direction.
6. **🟢 CBOE chain endpoint** moved behind a redirect (`cdn-api.cboe.com`). No repo code depends on it. Ad-hoc fetches need `curl -L`.

## Data conflicts noted

- **Thursday's VIX close.** CBOE gives 15.41 (O 15.45, H 16.46, L 15.15). A Yahoo live blog showed 15.28 (−0.84%), probably an intraday print. I used CBOE.
- **CBOE iv30.** 76.05 with `iv30_change −2.46` is inconsistent with yesterday's 92.6 reading. The field definition may have changed, or yesterday's was wrong. **Don't rely on iv30 day-over-day.** VVIX (87.7, up) is the better vol-of-vol read today.
- **Nikkei close.** Snapshots range from −0.07% (68,994) to +0.36%. Call it flat.
- **Hurricane shut-ins.** TE summaries say ~500k b/d (25% of Gulf offshore) or 1.3M b/d. Unresolved.
- **US futures:** described as "rebounding" (TE) but not verified from a live quote. **Check at 08:00.**
- **Iran.** "No strike before the midterms" and "plans for 3-day strikes" are both reported. They're consistent if the plans are post-midterm, but single-sourced.

## Sources

- [Tradingeconomics: US stock market (Oct 8 close, Oct 9 futures)](https://tradingeconomics.com/united-states/stock-market)
- [Tradingeconomics: US 10Y yield](https://tradingeconomics.com/united-states/government-bond-yield)
- [Tradingeconomics: Brent crude](https://tradingeconomics.com/commodity/brent-crude-oil)
- [Tradingeconomics: Japan stock market (Oct 9)](https://tradingeconomics.com/japan/stock-market) / [Euro area stock market (Oct 8–9)](https://tradingeconomics.com/euro-area/stock-market)
- [Yahoo Finance: Stock Market Today, Oct. 8](https://finance.yahoo.com/markets/stocks/articles/stock-market-today-oct-8-212502041.html)
- [Yahoo Finance live: S&P 500, Nasdaq fall for second day as AI trade takes a hit](https://finance.yahoo.com/markets/live/stock-market-today-thursday-october-8-dow-sp-500-nasdaq-080537884.html)
- [TheStreet: Stock Market Today, Oct. 8 2026](https://www.thestreet.com/stock-market-today/stock-market-today-dow-jones-sp-500-nasdaq-updates-oct-08-2026)
- [BabyPips: Market recap 2026-10-08](https://www.babypips.com/news/financial-forex-market-recap-2026-10-08)
- [Euronews: Brent tops $105 as Trump weighs resuming major combat operations in Iran](https://euronews.com/2026/10/08/oil-prices-are-climbing-on-concerns-about-an-escalating-iran-war)
- CBOE delayed quotes, `_VIX` option chain via `cdn-api.cboe.com` (feed timestamp 2026-10-09 08:12 UTC; quotes at Thu close; current_price 15.26)
- IBKR MCP: `get_price_snapshot` VIX (13455763) returned empty; account endpoints errored (~04:15 ET)
- Local:
  - `_vix_brain_state.json` / `_vix_overnight_state.json` (Fri 04:09 ET)
  - `intl_regime_profile.json` / `regime_transition_forecast.json` (Fri 04:12–04:13 ET)
  - `School/autopilot_sniper.log` (last write Thu 14:14 ET)
  - `reports/regime_change_identifier_2026-10-08.md`
