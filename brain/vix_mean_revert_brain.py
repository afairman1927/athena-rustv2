"""
Athena VIX Mean Reversion Brain - primary trading process
==========================================================
Replaces sector_breath_trader_LEGACY.py.

Strategy thesis: VIX has a strong mean-reverting tendency. Spikes high tend to
fade; compressions tend to expand. We trade VIX index options (cash-settled,
European-style, AM-settled on expiration Wednesday) to monetize the snap-back.

  VIX spikes high (z-score > +threshold) -> buy VIX PUTS  (vol reverts down)
  VIX compresses (z-score < -threshold)  -> buy VIX CALLS (vol reverts up)

CRITICAL: VIX OPTIONS PRICE OFF VX FUTURES, NOT SPOT VIX
---------------------------------------------------------
A VIX option expiring on date D is priced off the VX future expiring on the
same date D, NOT off the spot VIX index. Spot VIX = current 30d implied vol
of SPX. The VX future = the market's expectation of where VIX will be at
expiration. They diverge:
  - Contango (curve up):    VX_front > VIX_spot  -> calm market
  - Backwardation (inverted): VX_front < VIX_spot -> stress / spike unwinding

This brain subscribes to BOTH spot VIX (for the mean-reversion signal) AND
the front-month VX future (the actual underlying for VIX option pricing).
Always reference VX-front when reasoning about option fills.

STRATEGY: range-box mean reversion (Bollinger fade) on 0DTE-or-nearest VIX options
-----------------------------------------------------------------------------------
Box definition: rolling Bollinger band on spot VIX (period x std multiplier).
Entry rules (one direction at a time):
  - VIX breaks ABOVE upper band -> BUY VIX PUTS  (vol mean-reverts down)
  - VIX breaks BELOW lower band -> BUY VIX CALLS (vol mean-reverts up)
Exit rules (whichever fires first):
  - VIX returns to mid-band - EXIT_BAND_TOL (mean reversion completed)
  - EOD flatten at FLATTEN_HH:FLATTEN_MM ET (cash-settlement convention)
  - Premium loss exceeds STOP_LOSS_PCT (kill bad fades fast)

MODE: LIVE-to-PAPER (flipped 2026-05-30 with explicit operator signoff).
ENABLE_TRADING = False routes signals brain -> UDP 25005 -> sniper -> IB Gateway
paper account on port 4002. Real paper fills appear in IBKR.  The intl regime
profile.enable_trading remains an independent overlay kill switch (engages on
GLOBAL_STRESS / UNKNOWN).
"""

import asyncio
import json
import math
import os
import socket
import statistics
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, date, time as dtime
# 2026-07-02 fix: the _BRAIN_STOP sentinel check in signal_loop uses bare
# Path(), but this module only ever imported "Path as _Path" locally inside
# functions — so the 09:15 launch died at boot with NameError. Global import.
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from regime_classifier import RegimeClassifier, RegimeState
from intl_regime_profile import (
    IntlRegime,
    PROFILE_UDP_HOST,
    PROFILE_UDP_PORT,
    TradingProfile,
    default_profile_for,
    parse_packet,
    profile_from_payload,
    read_mirror,
    regime_from_payload,
)
from regime_transition_profile import (
    APPLY_THRESHOLD as TRANS_APPLY_THRESHOLD,
    TRANSITION_UDP_HOST,
    TRANSITION_UDP_PORT,
    TransitionForecast,
    forecast_from_payload,
    parse_forecast_packet,
    read_forecast_mirror,
)
from microstructure_engine import LiveIBKRHandler, MicrostructureParams, StrategyBrain

ET = ZoneInfo("America/New_York")

_loop = asyncio.new_event_loop()
asyncio.set_event_loop(_loop)

from dotenv import load_dotenv
# 2026-07-02: imports now come from ib_conn (prefers maintained ib_async,
# falls back to ib_insync). ResilientIB owns reconnect/resubscribe/escalation.
from ib_conn import IB, Index, Future, Stock, util, ResilientIB, IB_LIB

util.patchAsyncio()

# ?????? Python 3.14 asyncio.wait_for compatibility patch ??????
# In Python 3.14 asyncio.wait_for raises "Timeout should be used inside a task"
# when called outside a Task context. ib_insync's connectAsync hits this on
# every connect attempt. Same workaround the legacy sector_breath_trader uses.
_orig_wait_for = asyncio.wait_for
async def _safe_wait_for(fut, timeout):
    try:
        return await _orig_wait_for(fut, timeout)
    except RuntimeError as e:
        if "Timeout should be used inside a task" in str(e):
            return await fut
        raise
asyncio.wait_for = _safe_wait_for

load_dotenv()

# ?????? Connection ????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
IB_HOST      = os.getenv("IB_HOST", "127.0.0.1")
IB_PORT      = int(os.getenv("IB_PORT", "4002"))  # paper Gateway Socket port (verified in Gateway 2026-06-10)
# Distinct client_id from the legacy sector brain (which used 126).
# IB Gateway accepts up to 32 concurrent clients on one port.
#
# 2026-06-10 fix: IB Gateway holds stale clientId slots for 60-180s after a
# hard disconnect, and returns the MISLEADING "Paper trading disclaimer must
# first be accepted" text (error 10141) on the client side when the REAL
# server-side error is 326 ("client id already in use"). To bypass ghost
# collisions, default to a random clientId 500-9499 each launch. The env var
# VIX_BRAIN_CLIENT_ID still wins if explicitly set.
# 2026-07-02: clientId handling moved into ib_conn.ResilientIB, which draws a
# FRESH random id (500-9499) on every (re)connect attempt — beats the old
# once-per-launch randomization, whose reconnects could still hit the ghost
# slot of their own previous id. VIX_BRAIN_CLIENT_ID env still wins if set.
_env_cid = os.getenv("VIX_BRAIN_CLIENT_ID")
IB_CLIENT_ID = int(_env_cid) if _env_cid else None   # None = randomize per attempt
print(f"[BRAIN] IB clientId = {IB_CLIENT_ID if IB_CLIENT_ID else 'randomized per connect'}")

# ?????? UDP Signal Bus (compatible with existing executor) ????????????????????????????????????
UDP_IP        = os.getenv("ATHENA_UDP_IP", "127.0.0.1")
UDP_RUST_PORT = int(os.getenv("UDP_RUST_PORT", "25005"))

# ?????? Signal cadence ????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
VIX_BUFFER_LEN   = 60    # rolling buffer of VIX prints for stats (~last 30 min @ 30s refresh)
STATUS_LOOP_SEC  = 30    # heatmap print cadence
SIGNAL_LOOP_SEC  = 5     # entry/exit decision cadence

# Mean-reversion buffer hygiene (added 2026-06-10 after the "flat-mean-while-SPX-dumps" failure)
# refresh() runs every SIGNAL_LOOP_SEC, which would jam 60 identical prints into the
# buffer in 5 minutes if the IB feed freezes - collapsing mean=spot, upper=lower, z=0.
# Floor the BB append cadence at BB_SAMPLE_MIN_SEC and require the tick to actually
# differ (or the snapshot to be flagged fresh) before it counts toward the rolling stats.
BB_SAMPLE_MIN_SEC      = 30    # min seconds between BB-buffer appends (lowered 2026-06-11; 30s = full 60-sample buffer in 30 min)
BB_SAMPLE_MAX_AGE_SEC  = 120   # if ticker.time is older than this, treat the print as stale
BB_DEDUP_EPS           = 1e-6  # same-to-the-tick prints are treated as no-update

# ???????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
# STRATEGY RULES - Range-Box (Bollinger fade) on VIX
# ???????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
BB_PERIOD          = 20      # rolling samples for Bollinger mean+stdev
BB_STD_MULTIPLIER  = 1.5     # band width: mean +/- (BB_STD x std) - grid-search optimized 2026-05-18
EXIT_BAND_TOL      = 1.0     # exit when VIX is within this many std of the mean
                             # (i.e. exit at mean - 1std - "back inside the box")
STRIKE_OFFSET      = 0       # 0=ATM (rounded to VX-front); +N=N strikes OTM
POSITION_CONTRACTS = 1       # contracts per fill (cash account, conservative)
STOP_LOSS_PCT      = -0.99   # effectively disabled - PEAK_GIVE_BACK_FRAC is the exit
COOLDOWN_SEC       = 180     # min time between successive entries (3 min)

# 2026-08-03: Walk-forward freeze switch (see VALIDATION_REORDER doc).
# ATHENA_FREEZE_PARAMS=1 pins every tunable at its coded default for the
# whole session: bootstrap seeding, learned overrides, hot-patches, learner
# size mults, and scanner-book size/confidence knobs are LOGGED as proposals
# but never applied. Use while accumulating Stage-2/3 shadow evidence so the
# >=200-trade sample belongs to ONE frozen configuration -- a forward test is
# only out-of-sample if the parameters do not move underneath it.
#
# READ ONCE AT PROCESS START. Setting or clearing the env var while the brain
# is running has NO effect until you restart it -- do not export it mid-session
# and assume the day is frozen. The nightly learners read the env fresh per
# run, so a mid-day change produces a half-frozen day: brain unfrozen, learner
# frozen. Restart the brain after changing this.
# Default 0 = behavior byte-for-byte unchanged.
FREEZE_PARAMS = os.getenv("ATHENA_FREEZE_PARAMS", "0") == "1"


# 2026-06-04: Historical bootstrap override.
# If hist_day.json is present AND fresh (<6h old) AND ok=True, override
# BB_STD_MULTIPLIER and COOLDOWN_SEC with the bootstrapper's suggestions.
# Fails closed to the coded defaults above on any error.
def _apply_historical_bootstrap():
    global BB_STD_MULTIPLIER, COOLDOWN_SEC
    if FREEZE_PARAMS:
        print("[FREEZE] historical bootstrap NOT applied (ATHENA_FREEZE_PARAMS=1)")
        return
    try:
        import json as _json
        from datetime import datetime as _dt, timezone as _tz
        from pathlib import Path as _Path
        hist = _Path(__file__).resolve().parent.parent / "School" / "hist_day.json"
        if not hist.exists():
            return
        rec = _json.loads(hist.read_text())
        if not rec.get("ok"):
            return
        # Freshness: skip if older than 6 hours (defensive)
        ts = rec.get("ts")
        if ts:
            try:
                age = _dt.now(_tz.utc) - _dt.fromisoformat(ts).astimezone(_tz.utc)
                if age.total_seconds() > 6 * 3600:
                    print(f"[HIST] day-bootstrap stale ({age}); keeping coded defaults")
                    return
            except Exception:
                pass
        sug = rec.get("suggested", {}) or {}
        new_bb  = sug.get("BB_STD_MULT")
        new_cd  = sug.get("COOLDOWN_SEC")
        if isinstance(new_bb, (int, float)) and 1.0 <= new_bb <= 3.0:
            print(f"[HIST] BB_STD_MULTIPLIER: {BB_STD_MULTIPLIER} -> {new_bb}")
            BB_STD_MULTIPLIER = float(new_bb)
        if isinstance(new_cd, int) and 60 <= new_cd <= 1800:
            print(f"[HIST] COOLDOWN_SEC: {COOLDOWN_SEC} -> {new_cd}")
            COOLDOWN_SEC = int(new_cd)
        print(f"[HIST] Day-brain bootstrapped from hist_day.json: {sug.get('_rationale','')}")
    except Exception as _e:
        print(f"[HIST] Bootstrap failed (keeping defaults): {_e}")

_apply_historical_bootstrap()


def _apply_learned_params() -> None:
    """Apply learner bb_std_mult override from learned_overrides.json.

    Called AFTER _apply_historical_bootstrap() so the learner takes precedence
    over the bootstrap suggestion. Priority chain:
      hardcoded default (1.5)
        → hist_day.json suggestion if fresh   (_apply_historical_bootstrap)
        → learned_overrides.json value        (this function)       ← highest

    Fails closed: any error leaves BB_STD_MULTIPLIER at whatever the bootstrap
    set (or the hardcoded default). Never raises.
    """
    global BB_STD_MULTIPLIER
    if FREEZE_PARAMS:
        print("[FREEZE] learned bb_std_mult NOT applied (ATHENA_FREEZE_PARAMS=1)")
        return
    try:
        from brain.athena_learn import learned_bb_std_mult
        bb = learned_bb_std_mult()
        g_default = 1.5   # matches GUARDRAILS["bb_std_mult"]["default"]
        if abs(bb - g_default) > 1e-4:   # only log when it actually differs
            print(f"[LEARN] BB_STD_MULTIPLIER: {BB_STD_MULTIPLIER} -> {bb} (learned override)")
        BB_STD_MULTIPLIER = bb
    except Exception as _e:
        print(f"[LEARN] learned param apply skipped ({_e}); keeping {BB_STD_MULTIPLIER}")


_apply_learned_params()
MAX_CONCURRENT     = 1       # cap on open positions (cash account: 1)
DAILY_LOSS_LIMIT   = -300.0  # halt new entries for the day if realized P&L hits this

# ?????? Antigravity scanner integration ??????????????????????????????????????????????????????????????????????????????????????
# The scanner (brain/antigravity_scanner.py) writes _antigravity_state.json with
# the single best ALTERNATIVE play for when VIX mean-reversion is NOT in play.
# VIX mean-reversion (this brain's proven edge) ALWAYS takes precedence: the
# scanner path only acts on cycles where the VIX book is flat AND VIX is not
# itself signalling. If the state file is missing or stale, we fall back to
# VIX-only (never blocked) and let the watchdog revive the scanner.
SCANNER_STATE_FILE = Path(__file__).resolve().parent.parent / "_antigravity_state.json"
SCANNER_STALE_SEC  = 90      # state older than this = don't trust the plan

# Intl regime overlay staleness / mirror self-heal (added 2026-07-30).
# The UDP listener on 25010 can fail to bind (WinError 10048 when a previous
# brain process still holds the port through a restart race). The old code
# printed "using bootstrapped profile only" and then ran on the BOOT-TIME
# profile forever -- silently ignoring every regime change, including the
# GLOBAL_STRESS enable_trading=False kill switch. The tracker writes its JSON
# mirror on the same cadence it broadcasts, so the file is an always-available
# fallback that needs no socket. See _refresh_intl_from_mirror().
INTL_STALE_SEC       = 180   # no UDP packet for this long = treat as stale
INTL_MIRROR_POLL_SEC = 15    # rate-limit for the fallback disk read
SCANNER_WARMUP_SEC = 180     # after state first goes fresh, wait this long before trusting it
# Equity alternative firing is behind its OWN switch (independent of ENABLE_TRADING).
# Default OFF: equities need their own exit management (scanner-z driven) that is
# newer/less battle-tested than the VIX engine, so live equity fills stay opt-in.
ENABLE_EQUITY      = os.getenv("ATHENA_ENABLE_EQUITY", "0") == "1"
EQUITY_DOLLARS     = float(os.getenv("ATHENA_EQUITY_DOLLARS", "300"))  # $ per equity entry (cash acct)
EQUITY_EXIT_Z      = -0.3    # exit long MR when z reverts back up to ~mean
EQUITY_STOP_Z      = -3.0    # hard stop if it keeps falling past this z
EQUITY_MAX_HOLD_MIN = 120    # time-stop for an equity MR position
print(f"[BRAIN] ENABLE_EQUITY={ENABLE_EQUITY}  (set ATHENA_ENABLE_EQUITY=1 to route scanner equity plays)")
# VIX trend-following (directional VIX option in the trend direction) is the OTHER
# scanner alternative. It has its OWN switch + its OWN exit engine (trend exits,
# not the mean-reversion exits). Default OFF: observe in watch mode first.
ENABLE_VIX_TREND   = os.getenv("ATHENA_ENABLE_VIX_TREND", "0") == "1"
TREND_STOP_PTS     = 1.5     # hard stop: VIX moved this many pts AGAINST us -> exit
TREND_ARM_PTS      = 1.0     # favourable excursion needed before the trailing stop arms
TREND_GIVEBACK_PTS = 0.75    # once armed, exit if we retrace this many pts from peak
TREND_SLOPE_FLIP   = 0.02    # scanner VIX slope flips this far against us -> trend broken
TREND_MAX_HOLD_MIN = 90      # time-stop for a VIX trend position
print(f"[BRAIN] ENABLE_VIX_TREND={ENABLE_VIX_TREND}  (set ATHENA_ENABLE_VIX_TREND=1 to route scanner VIX trend plays)")
MIN_BAND_WIDTH     =  0.25   # upper-lower must span ???0.50 VIX pts ??? blocks warm-up noise
MIN_ENTRY_PREMIUM  =  0.10   # skip entry if option quote is below this ??? blocks zero/stale quotes
MAX_VVIX           = 120.0   # block entries when vol-of-vol > 120 (mean-reversion breaks down)
MIN_TERM_SLOPE     = -0.05   # block entries in deep backwardation (VIX3M - VIX) / VIX < -0.05
RTH_ONLY           = False   # allow extended hours trading (8:15 PM - 9:15 AM ET)
FLATTEN_HH         = 9       # force-close all positions at...
FLATTEN_MM         = 13      # ...9:13 AM ET (before extended hours close at 9:15 AM)

# ????????? Time-of-day zones ????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
# 9:30-9:35  explosive open: enter fast, exit fast (1 tick)
# 10:45-11:30  11am spike window: VIX spikes then has 3-4 contractions on the way
#              back down ??? hold through them (5 ticks)
# 11:30-14:00  midday: multiple contraction sequence, hold through band re-tests (4 ticks)
# default      everything else: 3 ticks to confirm
OPEN_EXPLOSIVE_END  = dtime(9,  35)
ELEVEN_SPIKE_START  = dtime(10, 45)
ELEVEN_SPIKE_END    = dtime(11, 30)
MIDDAY_END          = dtime(14,  0)
REVERT_TICKS_OPEN   = 1   # open explosion: fast reversal, exit quickly
REVERT_TICKS_ELEVEN = 5   # 11am spike: hold through 3-4 contractions
REVERT_TICKS_MIDDAY = 4   # midday: multiple band re-tests
REVERT_TICKS_DEFAULT= 4   # all other sessions (raised from 3 — allow more reversion time)

# ????????? Peak-profit give-back guard ???????????????????????????????????????????????????????????????????????????????????????????????????
# Once a trade peaks, don't let it give back more than this fraction
# before exiting ??? prevents a winner turning into a loser on re-tests
PEAK_GIVE_BACK_FRAC = 0.30   # exit if current pnl < peak * (1 - 0.30) — lock in gains faster

# Minimum hold time (minutes) before any profit-taking exit fires.
# Prevents exits before enough premium has developed to clear the bid-ask
# spread cost.  A 0.30 VIX-pt move at typical option delta ~0.15 = ~$0.045
# premium gain — roughly 1.5x the typical $0.028 spread on a $0.29 option.
# Stop-loss and EOD flatten are always exempt from this guard.
# Override via env: ATHENA_MIN_HOLD_MIN=0 to disable.
MIN_HOLD_MIN_BEFORE_EXIT = float(os.getenv("ATHENA_MIN_HOLD_MIN", "2.0"))

# ????????? Trend filter (wait-and-watch in trending conditions) ????????????????????????
# When VIX is trending (slope over recent buffer), delay entry by TREND_WATCH_MIN
# to avoid fading a strong directional move. Only enter when slope flattens.
TREND_SLOPE_LOOKBACK = 10   # samples for slope calculation (~5 min @ 30s refresh)
TREND_SLOPE_THRESHOLD = 0.03  # VIX points per sample; above this = trending
TREND_WATCH_MIN = 15        # minutes to sit and watch before entering in a trend
# ???????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
MAX_SPREAD_PCT  = 0.30  # skip option if bid/ask spread > 30% of ask (illiquid)
# 2026-06-15 patch: env-var-readable so we can flip without code edit.
# Set ATHENA_ENABLE_TRADING=1 in environment (or .env) to enable.
# Anything else (including unset) = WATCH MODE.
ENABLE_TRADING = os.getenv("ATHENA_ENABLE_TRADING", "0") == "1"
print(f"[BRAIN] ENABLE_TRADING={ENABLE_TRADING}  (set ATHENA_ENABLE_TRADING=1 to enable)")

# ????????? CBOE VIX-options sessions (verified 2026-06-03, all ET) ?????????????????????
# Source: cboe.com/about/hours/us-options + GTH insights.
#   GTH   : 8:15 PM ??? 9:25 AM (next day)   ??? overnight, Asia/Europe session
#   RTH   : 9:30 AM ??? 4:15 PM
#   Curb  : 4:15 PM ??? 5:00 PM               (post-RTH electronic, tradeable)
#   GAP   : 5:00 PM ??? 8:15 PM               ??? the ONLY true blackout
# So the market is open ~20h45m/day. Old code wrongly treated everything
# after 4:15 PM as closed and never traded GTH at all.
from datetime import time as _dt  # local alias for boundary literals
GTH_OPEN          = _dt(20, 15)   # 8:15 PM ET ??? GTH session opens
GTH_CLOSE         = _dt(9, 25)    # 9:25 AM ET ??? GTH session closes (next day)
RTH_OPEN          = _dt(9, 30)    # 9:30 AM ET
RTH_CLOSE         = _dt(16, 15)   # 4:15 PM ET
CURB_CLOSE        = _dt(17, 0)    # 5:00 PM ET ??? Curb/maintenance shutdown begins
# ????????? Flatten times ??? one per session close (flatten N min before close) ??????
GTH_FLATTEN       = _dt(9, 20)    # 9:20 AM - clear GTH positions before 9:25 close
# 2026-06-12 USER SPEC: VIX options trade until 4:15 PM ET (Cboe RTH for SPX/VIX
# is 9:30-16:15). Big money exploits the 3:30-4:15 reversal window. The old
# 15:58 flatten cut off the brain's best entry window - we forfeited the entire
# institutional close-of-day reversal trade. New: trade through 16:10, flatten
# at 16:10 (5 min buffer before 16:15 hard close).
RTH_FLATTEN       = _dt(16, 10)   # 4:10 PM - flatten before 4:15 RTH close
CURB_FLATTEN      = _dt(16, 55)   # 4:55 PM - clear Curb positions before 5:00 shutdown
                                  #           (safe default: flat through the 5-8:15 gap
                                  #            until GTH carry-through data is reviewed)
# Legacy aliases kept so any external reference still resolves.
FLATTEN_HH, FLATTEN_MM         = 9, 20
RTH_FLATTEN_HH, RTH_FLATTEN_MM = 16, 10
AFT_RTH_FLATTEN_HH, AFT_RTH_FLATTEN_MM = 16, 55

# ????????? Cross-gap CARRY (session-to-session reversion hold) ??????????????????????????????????????????????????????????????????
# OPT-IN feature: deliberately hold a SELECT position across a session-close so
# it can be exited in the NEXT session (the "buy late, hold the gap, close ITM
# or wait for reversion next open" play). DEFAULT OFF ??? the brain flattens
# before every close (incl. the 5:00 PM Curb close) until GTH-session data is
# reviewed. Flip ENABLE_CROSS_GAP_CARRY=1 (env) to arm it. Even when armed, only
# positions meeting ALL guardrails below are carried; everything else flattens.
ENABLE_CROSS_GAP_CARRY = os.getenv("ATHENA_ENABLE_CARRY", "0") == "1"
# Only carry a position that is currently ITM by at least this many VIX points
# (direction P&L). We never carry a losing position across a blackout.
CARRY_MIN_ITM_VIX      = float(os.getenv("ATHENA_CARRY_MIN_ITM", "0.50"))
# Never carry a contract that SETTLES the next morning ??? its last trade was the
# prior close (AM SOQ settlement). Require at least this many days to expiry.
CARRY_MIN_DTE          = int(os.getenv("ATHENA_CARRY_MIN_DTE", "1"))
# Hard cap: at most this many positions may be carried across any single gap.
CARRY_MAX_POSITIONS    = int(os.getenv("ATHENA_CARRY_MAX_POS", "1"))
# Which session-closes are eligible for carry. By default ONLY the RTH->GTH
# boundary (4:15 PM area) ??? NOT the 5 PM Curb->blackout (that holds through a
# real 3h15m dark gap and is riskier). Set to include "CURB" to also carry
# through the 5:00-8:15 PM maintenance gap once you trust it.
CARRY_SESSIONS         = set(os.getenv("ATHENA_CARRY_SESSIONS", "RTH").split(","))

# ???????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
# Black-Scholes Option Pricing (for tracking real premiums, not direction)
# ???????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
def _nd(x):
    """Cumulative normal distribution."""
    return (1.0 + math.erf(x / math.sqrt(2.0))) / 2.0

def black_scholes_call(S: float, K: float, T: float, r: float, sigma: float) -> float:
    """Call option value. S=spot, K=strike, T=time (years), r=rate, sigma=volatility."""
    if T <= 0:
        return max(S - K, 0)
    d1 = (math.log(S / K) + (r + 0.5 * sigma**2) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    return S * _nd(d1) - K * math.exp(-r * T) * _nd(d2)

def black_scholes_put(S: float, K: float, T: float, r: float, sigma: float) -> float:
    """Put option value."""
    if T <= 0:
        return max(K - S, 0)
    call_val = black_scholes_call(S, K, T, r, sigma)
    return call_val - S + K * math.exp(-r * T)

@dataclass
class VolSnapshot:
    """Live state of the VIX complex + signal stats."""
    vix_spot:   float = 0.0      # spot VIX (30d implied vol of SPX)
    vvix:       float = 0.0      # vol of VIX (movement intensity in VIX itself)
    vix3m:      float = 0.0      # CBOE 3-Month VIX Index (93d) — term-structure proxy
    spy:        float = 0.0      # context only
    last_update: float = 0.0     # epoch seconds of last refresh

    # Rolling buffer for mean-reversion signal computation.
    vix_buffer: deque = field(default_factory=lambda: deque(maxlen=VIX_BUFFER_LEN))

    # Buffer-hygiene tracking (see BB_SAMPLE_* constants above).
    last_buffer_append_ts: float = 0.0
    last_buffer_value:     float = 0.0
    last_tick_ts:          float = 0.0   # epoch of the most recent CHANGED VIX print
    # 2026-07-02 fix: feed LIVENESS is tracked separately from buffer appends.
    # last_feed_ts advances on every FRESH IB print (ticker.time recent), even
    # when the price is byte-identical. An unchanged price on a quiet tape is
    # NOT a dead feed - judging silence off last_tick_ts caused false
    # 'VIX feed silent' REGIME_BREAKs + needless forced reconnects during RTH.
    last_feed_ts:          float = 0.0   # epoch of the most recent FRESH IB print (changed or not)
    stale_feed:            bool  = False # set True when the IB tick stops moving

    # Regime-break alarm: VIX flat while SPY tanking (or vice-versa) means our
    # mean-reversion math has lost contact with reality.
    regime_break:          bool  = False
    regime_break_reason:   str   = ""
    spy_buffer: deque = field(default_factory=lambda: deque(maxlen=VIX_BUFFER_LEN))

    # Regime-aware BB multiplier ??? updated on every refresh() by the brain.
    # Starts at the static default; the RegimeClassifier may widen it.
    bb_std_multiplier: float = BB_STD_MULTIPLIER

    @property
    def vix_mean(self) -> float:
        return statistics.mean(self.vix_buffer) if len(self.vix_buffer) >= 5 else 0.0

    @property
    def vix_stdev(self) -> float:
        return statistics.stdev(self.vix_buffer) if len(self.vix_buffer) >= 5 else 0.0

    @property
    def vix_zscore(self) -> float:
        s = self.vix_stdev
        if s <= 0:
            return 0.0
        return (self.vix_spot - self.vix_mean) / s

    @property
    def contango(self) -> float:
        """VIX3M - VIX_spot (term-structure slope). Positive = upward slope / calm.
        Negative = inverted / stress. Replaces VX front-month futures differential."""
        if self.vix_spot <= 0 or self.vix3m <= 0:
            return 0.0
        return self.vix3m - self.vix_spot

    # ?????? Bollinger range-box (the "box method") ?????????????????????????????????????????????????????????????????????
    @property
    def bb_upper(self) -> float:
        """Upper Bollinger band ??? uses regime-aware multiplier. Touches/breaks here -> fade with PUTS."""
        if self.vix_stdev <= 0:
            return self.vix_mean
        return self.vix_mean + self.bb_std_multiplier * self.vix_stdev

    @property
    def bb_lower(self) -> float:
        """Lower Bollinger band ??? uses regime-aware multiplier. Touches/breaks here -> fade with CALLS."""
        if self.vix_stdev <= 0:
            return self.vix_mean
        return max(0.0, self.vix_mean - self.bb_std_multiplier * self.vix_stdev)

    @property
    def box_state(self) -> str:
        """Where in the box are we? Drives entry decisions.

        Returns one of:
          'no_data'      - buffer not yet warm
          'above_upper'  - fade with PUTS
          'upper_zone'   - between mean+1std and upper band; nothing yet
          'mid'          - within -1std of mean
          'lower_zone'   - between lower band and mean-1std; nothing yet
          'below_lower'  - fade with CALLS
        """
        if self.vix_stdev <= 0 or self.vix_spot <= 0:
            return 'no_data'
        if self.vix_spot > self.bb_upper:
            return 'above_upper'
        if self.vix_spot < self.bb_lower:
            return 'below_lower'
        if self.vix_spot >= self.vix_mean + self.vix_stdev:
            return 'upper_zone'
        if self.vix_spot <= self.vix_mean - self.vix_stdev:
            return 'lower_zone'
        return 'mid'

    @property
    def exit_zone_high(self) -> float:
        """Inside-the-box exit ceiling for an open PUT position."""
        return self.vix_mean + EXIT_BAND_TOL * self.vix_stdev

    @property
    def exit_zone_low(self) -> float:
        """Inside-the-box exit floor for an open CALL position."""
        return self.vix_mean - EXIT_BAND_TOL * self.vix_stdev

    @property
    def vix_slope(self) -> float:
        """Slope of VIX over recent samples (points per sample).
        Positive = VIX rising, negative = VIX falling, near-zero = choppy/flat."""
        n = min(TREND_SLOPE_LOOKBACK, len(self.vix_buffer))
        if n < 3:
            return 0.0
        recent = list(self.vix_buffer)[-n:]
        x_mean = (n - 1) / 2.0
        y_mean = sum(recent) / n
        num = sum((i - x_mean) * (recent[i] - y_mean) for i in range(n))
        den = sum((i - x_mean) ** 2 for i in range(n))
        return num / den if den > 0 else 0.0

    @property
    def is_trending(self) -> bool:
        """Is VIX in a strong directional trend?"""
        return abs(self.vix_slope) > TREND_SLOPE_THRESHOLD


@dataclass
class HypotheticalPosition:
    """Tracks a 'WOULD ENTER' signal so we can also fire 'WOULD EXIT' later.
    Used in WATCH MODE; replaced by a real PositionBook when ENABLE_TRADING flips."""
    side:           str         # "PUT" or "CALL"
    expiry:         str         # YYYYMMDD
    strike:         float
    entry_vix:      float
    entry_time:     float       # epoch seconds
    entry_zscore:   float
    reason:         str
    entry_premium:   float = 0.0  # What we paid (ask for calls/puts we buy)
    exit_premium:    float = 0.0  # What we sold for (bid when we close)
    inside_box_ticks: int = 0    # consecutive ticks spent inside the exit zone
    peak_pnl_vix:    float = 0.0 # highest direction P&L seen while in the trade
    entry_regime:    str = "UNKNOWN"  # intl regime in force when the trade opened


@dataclass
class VixTrendPosition:
    """A scanner-driven VIX trend-following option (long CALL in an up-trend, long
    PUT in a down-trend). Carries side/expiry/strike so _osi_symbol() works on it.
    Exits are TREND exits (trailing/hard stop on the underlying, trend-break via the
    scanner slope, regime flip to mean-reversion, time-stop) — NOT the MR exits."""
    side:           str       # "CALL" or "PUT"
    expiry:         str       # YYYYMMDD
    strike:         float
    entry_premium:  float
    entry_vix:      float
    entry_time:     float
    entry_slope:    float
    confidence:     float
    entry_regime:   str = "UNKNOWN"
    peak_favorable: float = 0.0   # best in-our-favour VIX excursion seen (pts)
    reason:         str = ""


@dataclass
class EquityPosition:
    """A scanner-driven LONG equity mean-reversion position. Exits are driven by
    the scanner's live per-symbol z-score (this brain does not subscribe to
    equities), plus a hard z-stop and a time-stop."""
    symbol:       str
    qty:          int
    entry_price:  float
    entry_time:   float       # epoch seconds
    entry_z:      float
    confidence:   float
    reason:       str
    entry_regime: str = "UNKNOWN"   # intl regime at entry (for the school)


class VixMeanRevertBrain:
    def __init__(self):
        # 2026-07-02: connection owned by ResilientIB — auto-reconnect with
        # backoff, resubscribe-on-reconnect, feed-silence healing, watchdog
        # escalation. self.ib stays valid: it's the manager's IB instance.
        self.conn = ResilientIB("vix_brain",
                                client_id=IB_CLIENT_ID,
                                market_data_type=1)
        self.ib = self.conn.ib
        self.snap = VolSnapshot()
        self.vix_ticker = None
        self.vvix_ticker = None
        self.vix3m_ticker = None   # CBOE VIX3M index — term-structure proxy (no futures sub needed)
        self.spy_ticker = None
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.last_signal_time: float = 0.0
        # Strategy state
        self.target_expiry: Optional[str] = None  # YYYYMMDD of nearest VIX option expiry
        self.vix_strikes: list = []               # available strikes for that expiry
        self.hypo_positions: list = []            # WATCH-MODE fake positions
        self.completed_hypo: list = []            # for end-of-session tally
        # ?????? Antigravity scanner state ??????????????????????????????????????????????????????????????????????????????????
        self.equity_positions: list = []          # open scanner-driven equity MR positions
        self.vix_trend_positions: list = []        # open scanner-driven VIX trend positions
        self._scanner_fresh_since: float = 0.0    # epoch the scanner state first went fresh (warmup)
        self._scanner_last_warn:   float = 0.0     # rate-limit stale-scanner logging
        self.trend_watch_start: float = 0.0       # epoch when trend watch began
        self.daily_pnl:         float = 0.0       # realized premium P&L today (ET date)
        self._daily_pnl_date:   str   = ""        # ET date string for daily_pnl reset
        # Regime classifier
        self.regime_classifier = RegimeClassifier()
        self.current_regime: RegimeState = RegimeState.RISK_ON

        # 2026-06-12 cross-region vol filter (lazy-initialized to avoid blocking startup
        # if Yahoo is unreachable). Lets the brain block US VIX fades when European
        # vol (VSTOXX) is ALSO stretched - prevents the June-9 failure mode where the
        # brain repeatedly sold PUTs into a real global fear move.
        self._regional_fetcher = None
        self._last_regional_check_ts: float = 0.0
        self._last_regional_decision: dict = {}

        # ?????? International regime overlay ????????????????????????????????????????????????????????????????????????????????????????????????
        # Bootstrap from the on-disk mirror so we have a usable profile
        # before the first UDP packet arrives (e.g. after a brain restart
        # while the tracker is already running).
        self.intl_regime:  IntlRegime     = IntlRegime.UNKNOWN
        self.intl_profile: TradingProfile = default_profile_for(IntlRegime.UNKNOWN)
        self._intl_last_seq: int   = -1
        self._intl_last_ts:  float = 0.0
        # Last time the stale-fallback re-read the on-disk mirror (rate-limit).
        self._intl_mirror_poll_ts: float = 0.0
        # True while running off the mirror because UDP has gone quiet.
        self._intl_on_mirror: bool = False
        _boot = read_mirror()
        if _boot is not None:
            self.intl_regime  = regime_from_payload(_boot)
            self.intl_profile = profile_from_payload(_boot)
            self._intl_last_seq = int(_boot.get("seq", -1))
            self._intl_last_ts  = float(_boot.get("ts", 0.0))
            print(f"[INTL] bootstrapped from mirror: {self.intl_regime.value} "
                  f"(seq={self._intl_last_seq})")

        # Transition forecast (4th config layer) -- pre-stages profile when a regime
        # change is FORMING but not yet confirmed by the classifier.
        self.transition_forecast: Optional[TransitionForecast] = None
        self._trans_last_seq: int   = -1
        self._trans_last_ts:  float = 0.0
        _trans_boot = read_forecast_mirror()
        if _trans_boot is not None:
            self.transition_forecast = forecast_from_payload(_trans_boot)
            self._trans_last_seq = int(_trans_boot.get("seq", -1))
            self._trans_last_ts  = float(_trans_boot.get("ts", 0.0))
            _tf = self.transition_forecast
            if _tf.probability >= TRANS_APPLY_THRESHOLD:
                print(f"[TRANS] bootstrapped: {_tf.current_local}->{_tf.candidate_local} "
                      f"p={_tf.probability:.0%} (PRE-STAGING ACTIVE)")

        # Microstructure engine (live mode ??? BBO + tape from SPY ticker)
        # Disabled by default; flip ms_params.enabled=True after calibration.
        self.ms_handler = LiveIBKRHandler(lookback_sec=60)
        self.ms_params  = MicrostructureParams(enabled=False)
        # Dashboard state files
        self._overrides_mtime: float = 0.0

    # ?????? Connection / subscription ????????????????????????????????????????????????????????????????????????????????????????????????????????????
    async def connect(self):
        # 2026-07-02: single-shot connectAsync replaced by ResilientIB.start().
        # Registering subscribe() means the full subscription set (VIX, VVIX,
        # VIX3M, SPY + expiry resolve) re-runs after EVERY reconnect —
        # subscriptions do NOT survive a Gateway restart.
        self.conn.register("market_data", self.subscribe)
        self.conn.add_reconnect_callback(self._after_reconnect)
        await self.conn.start()
        print(f"[BRAIN] Connected to IB Gateway {IB_HOST}:{IB_PORT} "
              f"(clientId={self.conn.client_id}, lib={IB_LIB})")

    def _after_reconnect(self):
        """Post-reconnect grace: reset feed anchors so the silence detector
        measures the NEW session instead of instantly re-kicking."""
        self.snap.last_tick_ts = time.time()
        self.snap.last_feed_ts = time.time()
        print("[BRAIN] reconnect complete — feed anchors reset, warming up")

    def _feed_expected_now(self) -> bool:
        """True when VIX quotes should be flowing for the DAY session
        (RTH 09:30 -> 16:15 ET, with warm-up/wind-down grace). Outside that,
        silence is normal — warn, don't force reconnect cycles."""
        now_et = datetime.now(ET)
        if now_et.weekday() >= 5:
            return False
        t = now_et.time()
        return dtime(9, 35) <= t <= dtime(16, 10)

    async def subscribe(self):
        # Spot VIX (the mean-reversion signal source)
        vix = Index("VIX", "CBOE", "USD")
        await self.ib.qualifyContractsAsync(vix)
        self.vix_ticker = self.ib.reqMktData(vix, "", False, False)
        print("[BRAIN] Subscribed: VIX (spot)")

        # VVIX - vol of vol. Optional; some accounts lack the index data subscription.
        try:
            vvix = Index("VVIX", "CBOE", "USD")
            qualified = await self.ib.qualifyContractsAsync(vvix)
            if not qualified:
                print("[BRAIN] VVIX contract not found on CBOE ??? check IB contract search")
            else:
                self.vvix_ticker = self.ib.reqMktData(vvix, "233", False, False)
                print(f"[BRAIN] Subscribed: VVIX (conId={vvix.conId})")
        except Exception as e:
            print(f"[BRAIN] VVIX unavailable ({e}) - continuing without")

        # VIX3M (CBOE 93-day Volatility Index) — term-structure proxy replacing VX futures
        try:
            vix3m = Index("VIX3M", "CBOE", "USD")
            qualified = await self.ib.qualifyContractsAsync(vix3m)
            if not qualified:
                print("[BRAIN] VIX3M not found on CBOE — contango signal inactive")
            else:
                self.vix3m_ticker = self.ib.reqMktData(vix3m, "", False, False)
                print(f"[BRAIN] Subscribed: VIX3M (conId={vix3m.conId})")
        except Exception as e:
            print(f"[BRAIN] VIX3M unavailable ({e}) — contango signal inactive")

        # SPY for context (inverse intuition: SPY down -> VIX up)
        spy = Stock("SPY", "SMART", "USD")
        await self.ib.qualifyContractsAsync(spy)
        self.spy_ticker = self.ib.reqMktData(spy, "", False, False)
        print("[BRAIN] Subscribed: SPY (context)")

        # Resolve target VIX option expiry (today preferred, else nearest)
        await self.resolve_vix_expiry()

        await asyncio.sleep(3.0)  # let initial quotes settle
        self.refresh()

    async def resolve_vix_expiry(self):
        """Find the nearest VIX weekly option expiry (0DTE or nearest weekly, no monthlies).
        Weeklies reduce noise compared to monthlies for mean-reversion signals."""
        vix = Index("VIX", "CBOE", "USD")
        try:
            await self.ib.qualifyContractsAsync(vix)
            chains = await self.ib.reqSecDefOptParamsAsync(
                underlyingSymbol=vix.symbol,
                futFopExchange="CBOE",
                underlyingSecType="IND",
                underlyingConId=vix.conId,
            )
        except Exception as e:
            print(f"[BRAIN] VIX option chain lookup failed: {e}")
            return
        if not chains:
            print("[BRAIN] No VIX option chain returned. Check 'CBOE Index Options' subscription.")
            return
        chain = next((c for c in chains if c.exchange == "CBOE"), chains[0])
        today_str = date.today().strftime("%Y%m%d")
        # Prefer nearest available weekly (typically 0-21 DTE). Skip far-out monthlies (30+ DTE).
        valid = sorted([e for e in chain.expirations if e >= today_str])

        if not valid:
            print("[BRAIN] No VIX expirations available. Check chain freshness.")
            return

        # Use earliest available (should be nearest weekly or 0DTE)
        self.target_expiry = valid[0]
        self.vix_strikes = sorted(chain.strikes)
        is_today = (self.target_expiry == today_str)
        days_out = "0DTE" if is_today else f"{(date(int(self.target_expiry[:4]), int(self.target_expiry[4:6]), int(self.target_expiry[6:8])) - date.today()).days}DTE"
        print(
            f"[BRAIN] Target VIX expiry: {self.target_expiry} ({days_out}) - "
            f"{len(self.vix_strikes)} strikes from {self.vix_strikes[0]:.1f} to {self.vix_strikes[-1]:.1f}"
        )

    def _estimate_option_premium(
        self,
        side: str,
        strike: float,
        dte: int,
        live_bid: float = 0.0,
        live_ask: float = 0.0,
    ) -> tuple:
        """Estimate option premium, preferring live bid/ask over Black-Scholes.

        For entries we pay the ASK (we are the buyer, always filled at ask).
        For exits we receive the BID (we are the seller, always filled at bid).
        Black-Scholes is used as a fallback when live quotes are unavailable
        (pre-market, illiquid strikes, or no market data subscription).

        Args:
            side:     "PUT" or "CALL"
            strike:   strike price
            dte:      days to expiration
            live_bid: live bid from IB ticker (0 = unavailable)
            live_ask: live ask from IB ticker (0 = unavailable)

        Returns:
            (entry_cost, exit_estimate, spread, source)
            - entry_cost    : price we'd pay to enter (ask when live, B-S otherwise)
            - exit_estimate : price we'd receive to exit (bid when live, B-S otherwise)
            - spread        : bid/ask spread (0 when using B-S fallback)
            - source        : "LIVE" or "BS_FALLBACK"
        """
        # Use live quotes when both are valid and spread is reasonable
        has_live = (
            live_bid > 0.01
            and live_ask > 0.01
            and live_ask >= live_bid
            and (live_ask - live_bid) / live_ask < MAX_SPREAD_PCT
        )

        if has_live:
            spread = live_ask - live_bid
            midpoint = (live_bid + live_ask) / 2.0
            return live_ask, live_bid, spread, "LIVE"

        # Black-Scholes fallback
        S = self.snap.vix3m if self.snap.vix3m > 0 else self.snap.vix_spot
        K = strike
        T = max(dte, 0.5) / 365.0  # floor at half-day so 0DTE options retain intraday time value
        r = 0.04
        sigma = self.snap.vvix / 100.0 if self.snap.vvix > 0 else 0.60

        if side == "CALL":
            bs_val = black_scholes_call(S, K, T, r, sigma)
        else:
            bs_val = black_scholes_put(S, K, T, r, sigma)

        # B-S gives fair value; assume ~10% synthetic spread for cost estimate
        spread_est = bs_val * 0.10
        return bs_val + spread_est * 0.5, bs_val - spread_est * 0.5, spread_est, "BS_FALLBACK"

    def pick_atm_strike(self, side: str) -> Optional[float]:
        """Choose the ATM strike for the trade direction, with STRIKE_OFFSET applied.
        Anchor is VIX3M (93-day term-structure proxy). Falls back to spot VIX if unavailable."""
        if not self.vix_strikes or self.snap.vix3m <= 0:
            return None
        anchor = self.snap.vix3m
        atm = min(self.vix_strikes, key=lambda s: abs(s - anchor))
        if STRIKE_OFFSET == 0:
            return atm
        idx = self.vix_strikes.index(atm)
        # OTM in the trade direction:
        #   PUT trade -> OTM is BELOW spot -> lower strike
        #   CALL trade -> OTM is ABOVE spot -> higher strike
        delta = -STRIKE_OFFSET if side == "PUT" else STRIKE_OFFSET
        target_idx = max(0, min(len(self.vix_strikes) - 1, idx + delta))
        return self.vix_strikes[target_idx]

    # ?????? Regime-break detector ?????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
    def _check_regime_break(self):
        """Catch the failure mode where the BB has collapsed onto stale spot
        while the broader tape (SPY) is actively moving. When this fires, the
        mean-reversion signal cannot be trusted and the operator needs to know.

        Triggers:
          (a) IB not connected.
          (b) Last VIX tick is older than 3x the BB sample cadence.
          (c) SPY rolling range >= 0.25% AND VIX rolling stdev <= 0.05.
              (price is moving, vol is flat - one of them is lying)
        """
        s = self.snap
        reasons = []

        if not (self.ib is not None and self.ib.isConnected()):
            reasons.append("IB not connected")

        # Feed-silent window: 6x cadence (with 30s cadence -> 3 min of silence before alarm)
        SILENT_THRESHOLD = max(180, 6 * BB_SAMPLE_MIN_SEC)
        # 2026-07-02: measure silence against the last FRESH print (last_feed_ts),
        # not the last CHANGED print (last_tick_ts). Quiet tape != dead feed.
        _last_alive = max(s.last_feed_ts, s.last_tick_ts)
        if _last_alive > 0 and (time.time() - _last_alive) > SILENT_THRESHOLD:
            silent_for = time.time() - _last_alive
            mins = silent_for / 60.0
            reasons.append(f"VIX feed silent {mins:.1f}m")
            # 2026-07-02: don't just warn — HEAL. A half-dead socket still
            # reports isConnected()=True; only this detector knows the feed
            # is deaf. Past 300s of silence during RTH, force a full
            # reconnect + resubscribe (rate-limited inside ResilientIB).
            if silent_for > 300 and self._feed_expected_now():
                self.conn.kick(f"VIX feed silent {mins:.1f}m")

        if len(s.spy_buffer) >= 10 and s.spy > 0:
            spy_hi = max(s.spy_buffer)
            spy_lo = min(s.spy_buffer)
            spy_range_pct = (spy_hi - spy_lo) / max(s.spy, 1e-9) * 100.0
            vix_std = s.vix_stdev
            if spy_range_pct >= 0.25 and vix_std <= 0.05 and len(s.vix_buffer) >= 5:
                reasons.append(
                    f"SPY ranged {spy_range_pct:.2f}% but VIX std={vix_std:.3f} (flat-mean trap)"
                )

        if reasons:
            new_reason = " | ".join(reasons)
            if not s.regime_break or new_reason != s.regime_break_reason:
                print(f"[REGIME_BREAK] {new_reason}")
            s.regime_break = True
            s.regime_break_reason = new_reason
        else:
            if s.regime_break:
                print("[REGIME_BREAK] cleared")
            s.regime_break = False
            s.regime_break_reason = ""

    # ?????? Snapshot maintenance ???????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
    def refresh(self):
        """Pull latest values from ib_insync tickers into the snapshot.
        If VX futures unavailable, use spot VIX as fallback for strike pricing.

        BB buffer hygiene (added 2026-06-10):
          * Drop ticks when IB is not connected.
          * Drop ticks whose ib_insync tick-time is older than BB_SAMPLE_MAX_AGE_SEC.
          * Drop ticks that are byte-identical to the prior buffered value (frozen feed).
          * Floor buffer-append cadence at BB_SAMPLE_MIN_SEC (3-min re-average band).
          * Raise stale_feed / regime_break when SPY is moving but VIX is not.
        """
        now = time.time()
        ib_live = self.ib is not None and self.ib.isConnected()

        def latest(t):
            if t is None:
                return None
            return t.last or t.close or t.marketPrice()

        def tick_age(t):
            """Seconds since the ticker last printed. Returns +inf if unknown."""
            if t is None:
                return float("inf")
            tt = getattr(t, "time", None)
            if tt is None:
                return float("inf")
            try:
                return now - tt.timestamp()
            except Exception:
                return float("inf")

        # -- Spot VIX --------------------------------------------------------
        v = latest(self.vix_ticker)
        age = tick_age(self.vix_ticker)
        feed_fresh = ib_live and age <= BB_SAMPLE_MAX_AGE_SEC
        if feed_fresh:
            # Ticker's own clock says the feed is alive - record it regardless
            # of whether the print differs from the buffered value.
            self.snap.last_feed_ts = now - age
            self.snap.stale_feed = False
        if v and v > 0:
            self.snap.vix_spot = float(v)
            # Only feed the BB buffer when the print is genuinely new.
            changed = abs(self.snap.vix_spot - self.snap.last_buffer_value) > BB_DEDUP_EPS
            cadence_ok = (now - self.snap.last_buffer_append_ts) >= BB_SAMPLE_MIN_SEC
            if feed_fresh and changed and (cadence_ok or self.snap.last_buffer_append_ts == 0):
                self.snap.vix_buffer.append(self.snap.vix_spot)
                self.snap.last_buffer_append_ts = now
                self.snap.last_buffer_value     = self.snap.vix_spot
                self.snap.last_tick_ts          = now
                self.snap.stale_feed            = False
            elif not feed_fresh:
                self.snap.stale_feed = True
        else:
            self.snap.stale_feed = self.snap.stale_feed or not ib_live

        v = latest(self.vvix_ticker)
        if v and v > 0:
            self.snap.vvix = float(v)

        v = latest(self.vix3m_ticker)
        if v and v > 0:
            self.snap.vix3m = float(v)
        elif self.snap.vix_spot > 0:
            # Fallback: mirror spot VIX when VIX3M feed is unavailable (contango → 0).
            self.snap.vix3m = self.snap.vix_spot

        v = latest(self.spy_ticker)
        spy_age = tick_age(self.spy_ticker)
        if v and v > 0:
            self.snap.spy = float(v)
            if ib_live and spy_age <= BB_SAMPLE_MAX_AGE_SEC:
                self.snap.spy_buffer.append(self.snap.spy)

        self.snap.last_update = now

        # -- Regime-break alarm ---------------------------------------------
        # If SPY has moved meaningfully (>0.25%) over the rolling window but the
        # VIX buffer's std is ~0, the BB has collapsed onto stale spot and we are
        # blind. Raise the alarm so the dashboard / monitor flags it instead of
        # silently riding a fake "calm" mean.
        self._check_regime_break()

        # ?????? Feed SPY BBO snapshot to the live microstructure handler ??????????????????????????????
        if self.spy_ticker is not None:
            spy_bid  = getattr(self.spy_ticker, "bid",  0) or 0
            spy_ask  = getattr(self.spy_ticker, "ask",  0) or 0
            spy_last = getattr(self.spy_ticker, "last", 0) or 0
            self.ms_handler.feed_observation(spy_last, spy_bid, spy_ask)

        # ?????? Regime classification ??? updates BB multiplier dynamically ???????????????????????????
        # Only classify once the buffer is warm enough for a meaningful mean.
        if len(self.snap.vix_buffer) >= 5:
            regime, multiplier = self.regime_classifier.classify(self.snap)
            if regime != self.current_regime:
                print(
                    f"[REGIME] {self.current_regime.value} ??? {regime.value}  "
                    f"BB_STD={multiplier:.1f}  "
                    f"[{self.regime_classifier.describe(regime)}]"
                )
                self.current_regime = regime
            # International regime widens (or tightens) the band on top of
            # the local VIX regime ??? scale, don't replace, the multiplier.
            self.snap.bb_std_multiplier = multiplier * self.intl_profile.bb_std_multiplier_scale

    # ?????? Display ?????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
    def _refresh_intl_from_mirror(self, now: Optional[float] = None) -> None:
        """Fall back to the on-disk intl mirror when the UDP feed goes quiet.

        Why this exists (2026-07-30): the intl UDP listener binds 25010 exactly
        once at boot, and on a bind failure the brain printed
            "[INTL] listener bind failed (WinError 10048) -- using bootstrapped
             profile only"
        and then ran on the BOOT-TIME profile for the rest of the session. That
        happened on 3 of 4 consecutive boots (a restart race: the previous brain
        process still held the port), so the tracker's 511 regime transitions --
        including 22 GLOBAL_STRESS events that set enable_trading=False --
        never reached the overlay. The status line showed "(STALE)" but the
        frozen profile was still being applied, so the failure was silent.

        The tracker writes intl_regime_profile.json on the same cadence it
        broadcasts, so the mirror is an always-available fallback that needs no
        socket. This is a no-op while UDP is healthy, and rate-limited to one
        disk read per INTL_MIRROR_POLL_SEC when it is not.
        """
        now = now if now is not None else time.time()
        if (now - self._intl_last_ts) <= INTL_STALE_SEC:
            self._intl_on_mirror = False      # UDP healthy -- nothing to do
            return
        if (now - self._intl_mirror_poll_ts) < INTL_MIRROR_POLL_SEC:
            return                            # rate-limit disk reads
        self._intl_mirror_poll_ts = now
        try:
            d = read_mirror()
        except Exception as e:
            print(f"[INTL] mirror re-read failed: {e}")
            return
        if not d:
            return
        try:
            seq = int(d.get("seq", -1))
        except (TypeError, ValueError):
            return
        if seq <= self._intl_last_seq:
            return                            # nothing newer on disk
        new_regime  = regime_from_payload(d)
        new_profile = profile_from_payload(d)
        udp_silent  = now - self._intl_last_ts
        if new_regime != self.intl_regime:
            print(f"[INTL] (mirror) {self.intl_regime.value} -> {new_regime.value}  "
                  f"sz x{new_profile.position_size_mult:.2f} "
                  f"z>={new_profile.signal_threshold_z:.2f} "
                  f"sides={new_profile.allowed_sides} "
                  f"trade={'ON' if new_profile.enable_trading else 'OFF'}  "
                  f"[UDP silent {udp_silent:.0f}s -- recovered from mirror]")
        elif not self._intl_on_mirror:
            print(f"[INTL] UDP silent {udp_silent:.0f}s -- overlay now tracking "
                  f"the on-disk mirror (seq={seq})")
        self.intl_regime    = new_regime
        self.intl_profile   = new_profile
        self._intl_last_seq = seq
        try:
            self._intl_last_ts = float(d.get("ts", now))
        except (TypeError, ValueError):
            self._intl_last_ts = now
        self._intl_on_mirror = True

    def print_status(self):
        s = self.snap
        z = s.vix_zscore
        c = s.contango
        state = s.box_state
        c_tag = "contango (calm)" if c > 0 else "backwardation (stress)" if c < 0 else "flat"
        state_tag = {
            'no_data':     'warming up',
            'above_upper': 'BREAK ABOVE - puts setup',
            'upper_zone':  'upper zone (between mean+1std and band)',
            'mid':         'inside box (no entry)',
            'lower_zone':  'lower zone (between band and mean-1std)',
            'below_lower': 'BREAK BELOW - calls setup',
        }.get(state, state)
        now_et = datetime.now(ET).strftime("%H:%M:%S ET")

        self._refresh_intl_from_mirror()

        regime_label = self.regime_classifier.describe(self.current_regime)
        print(f"\n{'='*78}")
        print(f"  VIX Range-Box Mean Reversion -- {now_et}")
        print(f"  Regime:      {self.current_regime.value:<16}  [{regime_label}]")
        intl_age = (time.time() - self._intl_last_ts) if self._intl_last_ts else float('inf')
        if intl_age > INTL_STALE_SEC:
            intl_stale_tag = " (STALE)"
        elif self._intl_on_mirror:
            # Fresh, but arriving via the disk mirror rather than UDP -- the
            # overlay is live, the socket is not. Surfaced so a silently
            # unbound listener is visible instead of looking perfectly healthy.
            intl_stale_tag = " (via mirror)"
        else:
            intl_stale_tag = ""
        print(f"  Intl regime: {self.intl_regime.value:<16}  "
              f"sz??{self.intl_profile.position_size_mult:.2f} "
              f"z???{self.intl_profile.signal_threshold_z:.2f} "
              f"sides={self.intl_profile.allowed_sides}{intl_stale_tag}")
        _tf = self.transition_forecast
        if _tf is not None and _tf.probability >= 0.30:
            _trans_age   = time.time() - self._trans_last_ts
            _stale_tag   = " (STALE)" if _trans_age > 300 else ""
            _apply_tag   = " <-- PRE-STAGING" if _tf.probability >= TRANS_APPLY_THRESHOLD else ""
            print(f"  Trans fcst:  {_tf.current_local}->{_tf.candidate_local:<14} "
                  f"p={_tf.probability:.0%} eta={_tf.eta_minutes:.0f}min"
                  f"{_apply_tag}{_stale_tag}")
        print(f"  BB_STD:      {s.bb_std_multiplier:.1f}??  (dynamic ??? regime-adjusted)")
        print(f"  VIX spot:    {s.vix_spot:7.2f}   z={z:+.2f}")
        print(f"  Box upper:   {s.bb_upper:7.2f}   ({s.bb_std_multiplier:.1f}?? above mean)")
        print(f"  Box mean:    {s.vix_mean:7.2f}   (rolling {BB_PERIOD}-sample)")
        print(f"  Box lower:   {s.bb_lower:7.2f}   ({s.bb_std_multiplier:.1f}?? below mean)")
        print(f"  State:       [{state_tag}]")
        print(f"  VVIX:        {s.vvix:7.2f}")
        print(f"  VIX3M:       {s.vix3m:7.2f}   contango={c:+.2f} [{c_tag}]")
        print(f"  SPY (ctx):   {s.spy:7.2f}")
        slope = s.vix_slope
        slope_tag = "TRENDING UP" if slope > TREND_SLOPE_THRESHOLD else "TRENDING DOWN" if slope < -TREND_SLOPE_THRESHOLD else "flat/choppy"
        print(f"  Slope:       {slope:+.4f}   [{slope_tag}]")
        if self.trend_watch_start > 0:
            waited = (time.time() - self.trend_watch_start) / 60.0
            print(f"  Trend watch: {waited:.1f}m / {TREND_WATCH_MIN}m (delaying entry)")
        print(f"  Buffer:      {len(s.vix_buffer)}/{VIX_BUFFER_LEN} samples")
        print(f"  Target exp:  {self.target_expiry or 'unresolved'}")
        if self.hypo_positions:
            print(f"  WATCH-MODE positions ({len(self.hypo_positions)} open):")
            for p in self.hypo_positions:
                age_min = (time.time() - p.entry_time) / 60.0
                print(f"    {p.side:4s} {p.expiry} @{p.strike:5.1f} | entered VIX {p.entry_vix:.2f} (z{p.entry_zscore:+.2f}) | held {age_min:.1f}m")
        if self.completed_hypo:
            n = len(self.completed_hypo)
            wins = sum(1 for p in self.completed_hypo if p.get('pnl_vix', 0) > 0)
            print(f"  WATCH-MODE session: {n} round-trips, {wins} would-have-won (VIX-direction basis)")
        print(f"  Trading:     {'ENABLED' if ENABLE_TRADING else 'DISABLED (WATCH MODE - observing signals only)'}")
        print(f"{'='*78}\n")

    # ?????? Signal placeholder ????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
    def _osi_symbol(self, pos: 'HypotheticalPosition') -> str:
        """Build OCC local_symbol for the Rust executor: VIX   YYMMDDP00020000"""
        right   = "P" if pos.side == "PUT" else "C"
        yymmdd  = pos.expiry[2:]                   # "20260521" ??? "260521"
        strike_int = int(round(pos.strike * 1000)) # 20.0 ??? 20000
        return f"{'VIX':<6s}{yymmdd}{right}{strike_int:08d}"

    def _sized_qty(self, regime: str) -> int:
        """Scale POSITION_CONTRACTS by intl-regime and learner mults.
        Fails closed to base size on any error; hard-capped at 4x base."""
        try:
            intl_mult = float(getattr(getattr(self, "intl_regime_profile", None),
                                      "position_size_mult", 1.0))
        except Exception:
            intl_mult = 1.0
        try:
            from athena_learn import learned_size_mult
            learn_mult = float(learned_size_mult(regime))
            if FREEZE_PARAMS:
                # compute it anyway so the transcript records what the learner
                # WOULD have sized, then discard it (freeze contract: logged,
                # never applied)
                self._log_frozen_proposal(f"size_mult[{regime}]", learn_mult, 1.0)
                learn_mult = 1.0
        except Exception:
            learn_mult = 1.0
        qty = max(1, round(POSITION_CONTRACTS * intl_mult * learn_mult))
        return min(qty, POSITION_CONTRACTS * 4)

    def _send_signal(self, action: str, pos: 'HypotheticalPosition', limit_price: float):
        """Emit UDP order signal to the Rust executor (main.rs, port 25005).

        Format: ACTION,OSI_SYMBOL,LIMIT_PRICE,CONFIDENCE,TIMESTAMP
        Only fires when ENABLE_TRADING is True.
        """
        if not ENABLE_TRADING:
            return
        osi = self._osi_symbol(pos)
        qty = self._sized_qty(getattr(pos, "entry_regime", "UNKNOWN"))
        msg = f"{action},{osi},{limit_price:.2f},1.0,{time.time()},{qty}"
        try:
            self.udp.sendto(msg.encode(), (UDP_IP, UDP_RUST_PORT))
            print(f"[SIGNAL] {msg}")
        except Exception as e:
            print(f"[SIGNAL ERROR] {e} ??? msg={msg}")

    # ?????? Antigravity scanner: read / gate / route ????????????????????????????????????????????????????????
    def _read_scanner_state(self):
        """Load _antigravity_state.json -> (state, fresh). fresh = updated_epoch
        within SCANNER_STALE_SEC. Never raises; a bad/missing file = (None|data, False)."""
        try:
            if not SCANNER_STATE_FILE.exists():
                return None, False
            data = json.loads(SCANNER_STATE_FILE.read_text(encoding="utf-8"))
            age = time.time() - float(data.get("updated_epoch", 0.0))
            return data, (age <= SCANNER_STALE_SEC)
        except Exception:
            return None, False

    def _scanner_plan(self):
        """The scanner's plan IFF fresh AND past its warmup window, else None.
        Maintains the warmup timer and logs staleness (rate-limited). This NEVER
        blocks VIX — a None simply means 'no alternative play considered'."""
        state, fresh = self._read_scanner_state()
        now = time.time()
        if not fresh:
            self._scanner_fresh_since = 0.0
            if now - self._scanner_last_warn > 60:
                self._scanner_last_warn = now
                print("[SCANNER] state missing/stale ??? VIX-only this cycle "
                      "(watchdog should revive antigravity_scanner.py).")
            return None
        if self._scanner_fresh_since == 0.0:
            self._scanner_fresh_since = now
            print(f"[SCANNER] state fresh ??? warming up {SCANNER_WARMUP_SEC}s "
                  "before trusting its plan.")
        if now - self._scanner_fresh_since < SCANNER_WARMUP_SEC:
            return None
        return state.get("plan")

    def _scanner_symbol(self, symbol):
        """Live per-symbol stats dict from the scanner (or None)."""
        state, _ = self._read_scanner_state()
        if not state:
            return None
        return (state.get("symbols") or {}).get(symbol)

    def _vix_is_signalling(self) -> bool:
        """True when the proven VIX edge wants this cycle (z beyond threshold or
        price at/над a band). When True the scanner alt stands down / yields."""
        try:
            thr = float(self.intl_profile.signal_threshold_z)
        except Exception:
            thr = 1.5
        try:
            if abs(self.snap.vix_zscore) >= thr:
                return True
            if self.snap.bb_upper > 0 and (
                self.snap.vix_spot >= self.snap.bb_upper or
                self.snap.vix_spot <= self.snap.bb_lower):
                return True
        except Exception:
            pass
        return False

    def _book_size_mult(self, book):
        """School-learned sizing multiplier for a scanner book (1.0 if none).

        FREEZE: learned_scanner.json is re-read from disk on every call, so
        under a frozen session this knob would not merely differ from the
        coded default -- it would MOVE mid-session whenever a learn run
        rewrites the file. Frozen sessions return the coded 1.0 and log the
        would-be value once per book."""
        try:
            from athena_learn import learned_book_size_mult
            val = float(learned_book_size_mult(book))
            if FREEZE_PARAMS:
                self._log_frozen_proposal(f"size_mult[{book}]", val, 1.0)
                return 1.0
            return val
        except Exception:
            return 1.0

    def _book_min_conf(self, book):
        """School-learned confidence floor for a scanner book (None if unset).

        FREEZE: same re-read-per-call hazard as _book_size_mult, and a
        learned floor silently changes WHICH shadow trades get journaled --
        which would contaminate the single-configuration sample the freeze
        exists to protect. Frozen sessions use the coded default (None)."""
        try:
            from athena_learn import learned_book_min_conf
            val = learned_book_min_conf(book)
            if FREEZE_PARAMS:
                self._log_frozen_proposal(f"min_conf[{book}]", val, None)
                return None
            return val
        except Exception:
            return None

    def _log_frozen_proposal(self, name: str, would_be, coded) -> None:
        """Log a learner proposal that the freeze suppressed -- once per
        distinct value, so the shadow transcript records what the learner
        WOULD have done without spamming every cycle."""
        try:
            seen = self._frozen_proposals
        except AttributeError:
            seen = self._frozen_proposals = {}
        if seen.get(name) == would_be:
            return
        seen[name] = would_be
        if would_be is not None and would_be != coded:
            print(f"[FREEZE] would apply {name}={would_be} "
                  f"(NOT applied; using {coded})")

    def _send_equity_signal(self, action, symbol, limit_price, confidence, qty):
        """UDP order to the sniper for an EQUITY. Short ticker -> the Rust router
        maps it to STK/SMART automatically. Gated by ENABLE_TRADING AND ENABLE_EQUITY."""
        if not (ENABLE_TRADING and ENABLE_EQUITY):
            return
        msg = f"{action},{symbol},{limit_price:.2f},{confidence:.2f},{time.time()},{qty}"
        try:
            self.udp.sendto(msg.encode(), (UDP_IP, UDP_RUST_PORT))
            print(f"[SIGNAL-EQ] {msg}")
        except Exception as e:
            print(f"[SIGNAL-EQ ERROR] {e} ??? msg={msg}")

    def _open_equity_position(self, plan):
        symbol = plan.get("symbol")
        price  = float(plan.get("entry_price") or 0.0)
        if not symbol or price <= 0:
            return
        if any(p.symbol == symbol for p in self.equity_positions):
            return  # don't stack the same name
        qty = max(1, int((EQUITY_DOLLARS * self._book_size_mult("EQUITY")) // price))
        stats = self._scanner_symbol(symbol) or {}
        z = float(stats.get("z") or 0.0)
        pos = EquityPosition(
            symbol=symbol, qty=qty, entry_price=price, entry_time=time.time(),
            entry_z=z, confidence=float(plan.get("confidence") or 0.0),
            reason=plan.get("reason", ""),
            entry_regime=(self.intl_regime.value if self.intl_regime else "UNKNOWN"),
        )
        self.equity_positions.append(pos)
        self.last_signal_time = time.time()
        self._send_equity_signal("BUY", symbol, price, pos.confidence, qty)
        tag = "ENTER-EQ" if (ENABLE_TRADING and ENABLE_EQUITY) else "WOULD ENTER-EQ"
        print(f"[{tag}] BUY {qty} {symbol} @ ${price:.2f} (z={z:+.2f} "
              f"conf={pos.confidence:.2f}) | {pos.reason}")

    def _close_equity_position(self, pos, reason):
        stats = self._scanner_symbol(pos.symbol) or {}
        price = float(stats.get("price") or pos.entry_price)
        self._send_equity_signal("SELL", pos.symbol, price, pos.confidence, pos.qty)
        pnl = (price - pos.entry_price) * pos.qty
        pnl_pct = ((price - pos.entry_price) / pos.entry_price) if pos.entry_price else 0.0
        tag = "EXIT-EQ" if (ENABLE_TRADING and ENABLE_EQUITY) else "WOULD EXIT-EQ"
        print(f"[{tag}] SELL {pos.qty} {pos.symbol} @ ${price:.2f} "
              f"(entry ${pos.entry_price:.2f} P&L ${pnl:+.2f}) | {reason}")
        self._log_scanner_trade({
            "book": "EQUITY",
            "mode": "LIVE" if (ENABLE_TRADING and ENABLE_EQUITY) else "WATCH",
            "symbol": pos.symbol, "side": "LONG",
            "entry_regime": getattr(pos, "entry_regime", "UNKNOWN"),
            "entry": round(pos.entry_price, 4), "exit": round(price, 4),
            "pnl": round(pnl, 2), "pnl_pct": round(pnl_pct, 5),
            "qty": pos.qty, "held_min": round((time.time() - pos.entry_time) / 60.0, 1),
            "confidence": round(pos.confidence, 3), "exit_reason": reason,
            "exit_ts": datetime.now(ET).isoformat(),
        })
        try:
            self.equity_positions.remove(pos)
        except ValueError:
            pass

    # ?????? VIX trend-following (directional VIX option) ????????????????????????????????????????????????????
    def _send_vix_trend_signal(self, action, pos, limit_price):
        """UDP order to the sniper for a VIX OPTION (OSI local_symbol -> CBOE OPT
        route). Gated by ENABLE_TRADING AND ENABLE_VIX_TREND."""
        if not (ENABLE_TRADING and ENABLE_VIX_TREND):
            return
        osi = self._osi_symbol(pos)
        qty = self._sized_qty(getattr(pos, "entry_regime", "UNKNOWN"))
        qty = max(1, int(round(qty * self._book_size_mult("VIX-TREND"))))
        msg = f"{action},{osi},{limit_price:.2f},{pos.confidence:.2f},{time.time()},{qty}"
        try:
            self.udp.sendto(msg.encode(), (UDP_IP, UDP_RUST_PORT))
            print(f"[SIGNAL-VT] {msg}")
        except Exception as e:
            print(f"[SIGNAL-VT ERROR] {e} ??? msg={msg}")

    def _open_vix_trend_position(self, plan):
        side = plan.get("side")
        if side not in ("CALL", "PUT"):
            return
        if self.vix_trend_positions:
            return  # one trend position at a time
        if not self.target_expiry:
            print("[VT] cannot open ??? target expiry not resolved.")
            return
        strike = self.pick_atm_strike(side)
        if strike is None:
            print("[VT] cannot open ??? no strike / VX-front unavailable.")
            return
        expiry_dt = datetime.strptime(self.target_expiry, "%Y%m%d").date()
        dte = (expiry_dt - datetime.now(ET).date()).days
        entry_cost, exit_est, spread, source = self._estimate_option_premium(side, strike, dte)
        if entry_cost < MIN_ENTRY_PREMIUM:
            print(f"[VT] blocked ??? premium ${entry_cost:.4f} < min ${MIN_ENTRY_PREMIUM:.2f} (stale quote).")
            return
        vstats = self._scanner_symbol("VIX") or {}
        pos = VixTrendPosition(
            side=side, expiry=self.target_expiry, strike=strike,
            entry_premium=entry_cost, entry_vix=self.snap.vix_spot,
            entry_time=time.time(), entry_slope=float(vstats.get("slope") or 0.0),
            confidence=float(plan.get("confidence") or 0.0),
            entry_regime=self.intl_regime.value, peak_favorable=0.0,
            reason=plan.get("reason", ""),
        )
        self.vix_trend_positions.append(pos)
        self.last_signal_time = time.time()
        self._send_vix_trend_signal("BUY", pos, entry_cost)
        tag = "ENTER-VT" if (ENABLE_TRADING and ENABLE_VIX_TREND) else "WOULD ENTER-VT"
        print(f"[{tag}] BUY {side} VIX {strike:.1f} {self.target_expiry} @ ${entry_cost:.2f} "
              f"[{source}] (VIX {self.snap.vix_spot:.2f} conf={pos.confidence:.2f}) | {pos.reason}")

    def _close_vix_trend_position(self, pos, reason):
        expiry_dt = datetime.strptime(pos.expiry, "%Y%m%d").date()
        dte = (expiry_dt - datetime.now(ET).date()).days
        _ec, exit_est, _sp, _src = self._estimate_option_premium(pos.side, pos.strike, dte)
        self._send_vix_trend_signal("SELL", pos, exit_est)   # limit = bid (what we receive)
        pnl = (exit_est - pos.entry_premium)
        pnl_pct = (pnl / pos.entry_premium) if pos.entry_premium else 0.0
        tag = "EXIT-VT" if (ENABLE_TRADING and ENABLE_VIX_TREND) else "WOULD EXIT-VT"
        print(f"[{tag}] SELL {pos.side} VIX {pos.strike:.1f} @ ${exit_est:.2f} "
              f"(entry ${pos.entry_premium:.2f} dPrem ${pnl:+.2f}) | {reason}")
        self._log_scanner_trade({
            "book": "VIX-TREND",
            "mode": "LIVE" if (ENABLE_TRADING and ENABLE_VIX_TREND) else "WATCH",
            "symbol": "VIX", "side": pos.side,
            "entry_regime": getattr(pos, "entry_regime", "UNKNOWN"),
            "entry": round(pos.entry_premium, 4), "exit": round(exit_est, 4),
            "pnl": round(pnl, 4), "pnl_pct": round(pnl_pct, 5),
            "strike": pos.strike, "held_min": round((time.time() - pos.entry_time) / 60.0, 1),
            "confidence": round(pos.confidence, 3), "exit_reason": reason,
            "exit_ts": datetime.now(ET).isoformat(),
        })
        try:
            self.vix_trend_positions.remove(pos)
        except ValueError:
            pass

    def _manage_vix_trend_exits(self, now):
        """Trend exits for open VIX trend positions. Uses live VIX (self.snap) for
        the move and the scanner's VIX slope / market_state for trend health."""
        if not self.vix_trend_positions:
            return
        state, _fresh = self._read_scanner_state()
        market_state = (state or {}).get("market_state", "")
        vstats = ((state or {}).get("symbols") or {}).get("VIX") or {}
        slope = vstats.get("slope")
        cur = self.snap.vix_spot if self.snap.vix_spot > 0 else float(vstats.get("price") or 0.0)
        for pos in list(self.vix_trend_positions):
            if cur <= 0:
                continue
            favorable = (cur - pos.entry_vix) if pos.side == "CALL" else (pos.entry_vix - cur)
            pos.peak_favorable = max(pos.peak_favorable, favorable)
            held_min = (now - pos.entry_time) / 60.0
            # 1) trend over: scanner says VIX is mean-reverting again -> hand back to MR
            if market_state == "VIX_MEAN_REVERTING":
                self._close_vix_trend_position(pos, "trend over (scanner -> VIX_MEAN_REVERTING)")
            # 2) hard stop: VIX moved against us
            elif favorable <= -TREND_STOP_PTS:
                self._close_vix_trend_position(pos, f"hard stop {favorable:+.2f} <= -{TREND_STOP_PTS} pts")
            # 3) trailing stop: armed after a real run, then gave back
            elif pos.peak_favorable >= TREND_ARM_PTS and favorable <= pos.peak_favorable - TREND_GIVEBACK_PTS:
                self._close_vix_trend_position(
                    pos, f"trail: gave back {pos.peak_favorable - favorable:.2f} from peak {pos.peak_favorable:.2f}")
            # 4) trend broke: scanner slope flipped against us
            elif slope is not None and (
                (pos.side == "CALL" and slope <= -TREND_SLOPE_FLIP) or
                (pos.side == "PUT"  and slope >=  TREND_SLOPE_FLIP)):
                self._close_vix_trend_position(pos, f"slope flip {slope:+.3f} against {pos.side}")
            # 5) time stop
            elif held_min >= TREND_MAX_HOLD_MIN:
                self._close_vix_trend_position(pos, f"time-stop {held_min:.0f}m")

    async def scanner_alt_loop(self):
        """Scanner-driven ALTERNATIVE book, independent of signal_loop. VIX ALWAYS
        wins: this never opens while a VIX position is open or while VIX is
        signalling, and it flattens any equity the moment VIX wants the slot.
        Equity exits run every cycle off the scanner's live z-score; VIX trend
        positions are managed by their own trend-exit engine. Both books fire only
        behind their own switches (ENABLE_EQUITY / ENABLE_VIX_TREND)."""
        _last_plan_log = 0.0
        while True:
            await asyncio.sleep(SIGNAL_LOOP_SEC)
            try:
                now = time.time()

                # ??? 1) Manage / yield open equity positions ??????????????????????????????????????????
                yield_to_vix = bool(self.hypo_positions) or self._vix_is_signalling()
                for pos in list(self.equity_positions):
                    if yield_to_vix:
                        self._close_equity_position(pos, "yielding slot to VIX")
                        continue
                    stats = self._scanner_symbol(pos.symbol) or {}
                    z = stats.get("z")
                    held_min = (now - pos.entry_time) / 60.0
                    if z is not None and z >= EQUITY_EXIT_Z:
                        self._close_equity_position(pos, f"reverted z={z:+.2f} >= {EQUITY_EXIT_Z}")
                    elif z is not None and z <= EQUITY_STOP_Z:
                        self._close_equity_position(pos, f"z-stop {z:+.2f} <= {EQUITY_STOP_Z}")
                    elif held_min >= EQUITY_MAX_HOLD_MIN:
                        self._close_equity_position(pos, f"time-stop {held_min:.0f}m")

                # ??? 1b) Manage open VIX trend positions (trend exits, not MR) ????????????????
                self._manage_vix_trend_exits(now)

                # ??? 2) Consider a NEW alternative entry ????????????????????????????????????????????????
                plan = self._scanner_plan()
                if not plan or not plan.get("tradeable"):
                    continue
                if now - _last_plan_log > 60:
                    _last_plan_log = now
                    _bk = "EQUITY" if plan.get("strategy") == "EQUITY_MEAN_REVERT" else "VIX-TREND"
                    _fl = self._book_min_conf(_bk)
                    print(f"[SCANNER] best alt: {plan.get('strategy')} {plan.get('symbol')} "
                          f"conf={plan.get('confidence')} ??? {plan.get('reason')} "
                          f"| school[{_bk}] size x{self._book_size_mult(_bk):.2f} "
                          f"minConf={_fl if _fl is not None else '-'}")

                # VIX precedence + shared cash-account risk gates
                if self.hypo_positions or self._vix_is_signalling():
                    continue
                if self.daily_pnl <= DAILY_LOSS_LIMIT:
                    continue
                if now - self.last_signal_time < COOLDOWN_SEC:
                    continue
                # shared cap across VIX-MR + equity + VIX-trend books (cash acct = 1)
                if (len(self.hypo_positions) + len(self.equity_positions)
                        + len(self.vix_trend_positions)) >= MAX_CONCURRENT:
                    continue

                strat = plan.get("strategy")
                conf  = float(plan.get("confidence") or 0.0)
                if strat == "EQUITY_MEAN_REVERT":
                    floor = self._book_min_conf("EQUITY")
                    if floor is not None and conf < floor:
                        continue  # school raised the bar on this book (losing streak)
                    if not self._is_rth():
                        continue  # equities trade RTH only
                    self._open_equity_position(plan)
                elif strat == "VIX_TREND":
                    floor = self._book_min_conf("VIX-TREND")
                    if floor is not None and conf < floor:
                        continue  # school raised the bar on this book
                    if not self._vix_options_open():
                        continue  # VIX options session gate (GTH / RTH / Curb)
                    self._open_vix_trend_position(plan)
            except Exception as e:
                print(f"[SCANNER] alt-loop error (non-fatal): {e}")

    # ?????? Loops ???????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
    def _is_rth(self) -> bool:
        """Is now within US regular trading hours (9:30-16:00 ET, Mon-Fri)?"""
        now = datetime.now(ET)
        if now.weekday() >= 5:
            return False
        return dtime(9, 30) <= now.time() < dtime(16, 0)

    def _current_session(self) -> str:
        """Which CBOE VIX-options session are we in right now (ET)?
        Returns one of: 'GTH', 'RTH', 'CURB', 'GAP', 'WEEKEND'.

        GTH wraps midnight (8:15 PM -> 9:25 AM next day), so it is the union of
        the evening tail (>= 20:15) and the early-morning head (< 9:25). Weekend
        handling: Friday 5 PM through Sunday 8:15 PM is closed; Sunday-evening
        GTH opens the new trading week.
        """
        now = datetime.now(ET)
        t   = now.time()
        wd  = now.weekday()  # Mon=0 .. Sun=6

        # Evening GTH tail (>=20:15) belongs to the NEXT trading day.
        in_gth_evening = t >= GTH_OPEN
        in_gth_morning = t < GTH_CLOSE
        # Weekday gating for each piece:
        #  - evening GTH valid Sun..Thu (it rolls into Mon..Fri mornings)
        #  - morning GTH valid Mon..Fri
        if in_gth_evening and wd in (6, 0, 1, 2, 3):      # Sun..Thu evening
            return "GTH"
        if in_gth_morning and wd in (0, 1, 2, 3, 4):      # Mon..Fri morning
            return "GTH"
        # Daytime sessions are weekdays only.
        if wd < 5:
            if RTH_OPEN <= t < RTH_CLOSE:
                return "RTH"
            if RTH_CLOSE <= t < CURB_CLOSE:
                return "CURB"
            if CURB_CLOSE <= t < GTH_OPEN:
                return "GAP"      # 5:00???8:15 PM maintenance blackout
            # Friday evening (>= 8:15 PM, no Fri-night GTH) rolls into the
            # weekend ??? label WEEKEND, not the weekday CLOSED.
            if wd == 4 and t >= GTH_OPEN:
                return "WEEKEND"
            # Otherwise a brief weekday inter-session handover (9:25???9:30 AM).
            return "CLOSED"
        return "WEEKEND"

    def _vix_options_open(self) -> bool:
        """True when VIX options are tradeable now ??? GTH, RTH, or Curb.
        Only False during the 5:00???8:15 PM maintenance gap and the weekend."""
        return self._current_session() in ("GTH", "RTH", "CURB")

    def _carry_eligible(self, pos: 'HypotheticalPosition', n_already_carried: int) -> bool:
        """Decide if a single position may be CARRIED across the current session
        close instead of being flattened. Returns False unless the carry feature
        is armed AND every guardrail passes. Conservative by construction ??? when
        in doubt, we flatten.

        Guardrails (all must hold):
          1. Feature armed (ENABLE_CROSS_GAP_CARRY).
          2. Current session is in the allowed CARRY_SESSIONS set.
          3. Position is ITM by >= CARRY_MIN_ITM_VIX (never carry a loser).
          4. Contract has >= CARRY_MIN_DTE days to expiry (never carry something
             that settles next morning ??? its last trade was the prior close).
          5. We have not already carried CARRY_MAX_POSITIONS this gap.
        """
        if not ENABLE_CROSS_GAP_CARRY:
            return False
        sess = self._current_session()
        if sess not in CARRY_SESSIONS:
            return False
        if n_already_carried >= CARRY_MAX_POSITIONS:
            return False
        # ITM check (direction P&L in VIX points)
        pnl_vix = (pos.entry_vix - self.snap.vix_spot) if pos.side == "PUT" \
                  else (self.snap.vix_spot - pos.entry_vix)
        if pnl_vix < CARRY_MIN_ITM_VIX:
            return False
        # Days-to-expiry check ??? never carry an about-to-settle contract.
        try:
            exp = datetime.strptime(pos.expiry, "%Y%m%d").date()
            dte = (exp - datetime.now(ET).date()).days
        except Exception:
            return False  # unparseable expiry ??? don't risk it
        if dte < CARRY_MIN_DTE:
            return False
        return True

    def _past_flatten_time(self) -> bool:
        """True when it's time to stop new entries and start closing open positions.

        Four distinct flatten windows:

          Morning ETH  (before 9:30)       ??? flatten at 9:13am before 9:15am ETH close.
          RTH          (9:30 - 16:00)      ??? flatten at 3:58pm before 4:00pm close.
          Post-close   (4:00pm - 4:15pm)   ??? flatten at 4:13pm; VIX options still live,
                                             uncertainty premium bleeds out fast post-close.
          After 4:15pm                     ??? always flatten, no VIX options available.

        The 9:13???9:30 gap is intentional: clear morning ETH positions, then let
        the buffer warm up before RTH entries begin at 9:30am.
        """
        now = datetime.now(ET)
        t   = now.time()
        sess = self._current_session()

        # GAP / CLOSED / WEEKEND: market closed ??? always "past flatten".
        if sess in ("GAP", "CLOSED", "WEEKEND"):
            return True

        # GTH (8:15 PM ??? 9:25 AM): flatten at 9:20 AM before the 9:25 close.
        # The evening portion (>=20:15) is well before the 9:20 morning flatten,
        # so only the morning head triggers the flatten.
        if sess == "GTH":
            # morning head only ??? evening tail is never "past flatten"
            return (t < GTH_CLOSE) and (t >= GTH_FLATTEN)

        # RTH: flatten at 3:58 PM before the 4:15 close window.
        if sess == "RTH":
            return t >= RTH_FLATTEN

        # CURB (4:15???5:00 PM): flatten at 4:55 PM before the 5:00 shutdown.
        # SAFE DEFAULT ??? keeps us flat through the 5???8:15 PM blackout until the
        # cross-gap carry feature is enabled after reviewing GTH data.
        if sess == "CURB":
            return t >= CURB_FLATTEN

        return True

    def _exit_ticks_required(self, pos: 'HypotheticalPosition') -> int:
        """How many consecutive inside-box ticks before we confirm the exit.

        Rules:
        - 0DTE: always exit on first tick (theta burns fast)
        - High DTE (>5): add +1 to every zone (time value is cheap, let it work)
        - Open explosion (9:30-9:35): 1 tick ??? moves are decisive
        - 11am spike window (10:45-11:30): 5 ticks ??? hold through multiple contractions
        - Midday (11:30-14:00): 4 ticks ??? contraction sequences common
        - Default: 3 ticks
        """
        t = datetime.now(ET).time()
        expiry_dt = datetime.strptime(pos.expiry, "%Y%m%d").date()
        dte = (expiry_dt - datetime.now(ET).date()).days

        if dte == 0:
            return 1  # 0DTE: theta is everything, don't hold when it reverts

        if t < OPEN_EXPLOSIVE_END:
            base = REVERT_TICKS_OPEN
        elif ELEVEN_SPIKE_START <= t < ELEVEN_SPIKE_END:
            base = REVERT_TICKS_ELEVEN
        elif t < MIDDAY_END:
            base = REVERT_TICKS_MIDDAY
        else:
            base = REVERT_TICKS_DEFAULT

        # High DTE: we can afford patience ??? add one extra confirmation tick
        if dte > 5:
            base += 1

        return base

    def _close_hypo_position(self, pos: 'HypotheticalPosition', reason: str):
        """Mark a WATCH-MODE position as closed, archive it, log with real option P&L."""
        exit_vix = self.snap.vix_spot

        # Calculate DTE remaining at exit
        expiry_dt = datetime.strptime(pos.expiry, "%Y%m%d").date()
        today = datetime.now(ET).date()
        dte = max((expiry_dt - today).days, 0)

        # Spread-aware exit: we receive the BID (not mid, not ask)
        # live_bid/ask unavailable at close time ??? B-S fallback gives conservative estimate
        _entry_cost, exit_bid_est, exit_spread, exit_source = self._estimate_option_premium(
            pos.side, pos.strike, dte
        )
        exit_premium = exit_bid_est   # we sell at the bid
        pos.exit_premium = exit_premium
        self._send_signal("SELL", pos, exit_bid_est)  # limit = bid (what we receive)

        # Real option P&L = what we sold it for - what we paid for it
        # For a long option: P&L = exit_premium - entry_premium
        premium_pnl = exit_premium - pos.entry_premium
        self.daily_pnl += premium_pnl

        # Also track VIX direction for analysis
        if pos.side == "PUT":
            pnl_vix = pos.entry_vix - exit_vix
        else:
            pnl_vix = exit_vix - pos.entry_vix

        held_min = (time.time() - pos.entry_time) / 60.0
        result = "WIN" if premium_pnl > 0 else "LOSS"

        print(
            f"[EXIT {pos.side}] VIX {exit_vix:.2f} | "
            f"Premium: {pos.entry_premium:.2f}->{exit_premium:.2f} ({result} ${premium_pnl:+.2f}) | "
            f"Direction dVIX={pnl_vix:+.2f} | held {held_min:.1f}m | reason: {reason}"
        )

        # ET-aware ISO timestamps (microsecond precision) for backtest replay
        entry_ts = datetime.fromtimestamp(pos.entry_time, ET).isoformat()
        exit_ts = datetime.now(ET).isoformat()
        # Determine session at entry time (RTH vs ETH) for post-session slicing
        entry_dt = datetime.fromtimestamp(pos.entry_time, ET)
        entry_session = "RTH" if (
            dtime(9, 30) <= entry_dt.time() < dtime(16, 0) and entry_dt.weekday() < 5
        ) else "ETH"

        trade_record = {
            "entry_timestamp": entry_ts,           # when position was opened (ET)
            "exit_timestamp": exit_ts,             # when position was closed (ET)
            "timestamp": exit_ts,                  # back-compat alias for exit
            "session": entry_session,              # "RTH" or "ETH" at entry time
            "side": pos.side, "strike": pos.strike, "expiry": pos.expiry,
            "entry_vix": pos.entry_vix, "exit_vix": exit_vix,
            "entry_zscore": pos.entry_zscore,
            "entry_premium": pos.entry_premium, "exit_premium": exit_premium,
            "exit_spread_est": exit_spread,        # spread cost at exit (B-S estimate)
            "premium_pnl": premium_pnl,            # REAL P&L (exit bid - entry ask)
            "pnl_vix": pnl_vix,                    # Direction P&L for reference
            "held_min": held_min, "reason": reason,
            "entry_reason": pos.reason,            # original entry trigger
            "entry_regime": getattr(pos, "entry_regime", "UNKNOWN"),  # intl regime at entry
        }
        self.completed_hypo.append(trade_record)
        self._log_trade_to_json(trade_record)
        self.hypo_positions.remove(pos)

    def _log_trade_to_json(self, trade_record):
        """Append trade to JSON log file for later analysis.

        Pinned to repo root (../.. from brain/) so the log persists
        in a known location regardless of where the brain is launched from.
        """
        # RUSTv2: isolated trade log ??? write to the RUSTv2 root (one level up
        # from brain/), NOT ../.. which would leak into the shared parent and
        # mix with RUSTv1's history. Overridable via ATHENA_TRADES_LOG env.
        log_file = os.environ.get("ATHENA_TRADES_LOG")
        if not log_file:
            log_file = os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                "..", "vix_trades.json"
            )
        log_file = os.path.normpath(log_file)
        trades = self._read_json_array_safe(log_file)
        trades.append(trade_record)
        self._atomic_write_json(log_file, trades)

    def _log_scanner_trade(self, record):
        """Append a completed scanner-book trade (equity MR / VIX trend) to
        scanner_trades.json at the repo root. Kept SEPARATE from vix_trades.json
        so the VIX regime learner is never polluted by other books' P&L.
        The school (athena_learn) reads this to grade + tune each book."""
        log_file = os.environ.get("ATHENA_SCANNER_TRADES_LOG") or self._root_path("scanner_trades.json")
        trades = self._read_json_array_safe(log_file)
        trades.append(record)
        self._atomic_write_json(log_file, trades)

    @staticmethod
    def _read_json_array_safe(log_file):
        """Read a JSON array, salvaging a truncated/unclosed file left by a kill
        mid-write. Returns [] if absent or unrecoverable. Never raises."""
        try:
            if not os.path.exists(log_file):
                return []
            with open(log_file, "r", encoding="utf-8") as f:
                raw = f.read().strip()
            if not raw:
                return []
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                s = raw.rstrip()
                if s.endswith(","):
                    s = s[:-1]
                if not s.endswith("]"):
                    s = s + "\n]"
                data = json.loads(s)
            return data if isinstance(data, list) else []
        except Exception as e:
            print(f"[WARN] could not read {log_file}: {e}")
            return []

    @staticmethod
    def _atomic_write_json(log_file, obj):
        """Write JSON to a temp file then os.replace() -- atomic on NTFS, so a
        kill mid-write can never leave a truncated/unclosed log. Never raises."""
        try:
            tmp = f"{log_file}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(obj, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, log_file)
            return True
        except Exception as e:
            print(f"[ERROR] atomic write failed ({log_file}): {e}")
            return False

    # ?????? Dashboard state writers ?????????????????????????????????????????????????????????????????????????????????????????????????????????????????????

    def _root_path(self, filename: str) -> str:
        """Absolute path to a file one level up from brain/ (RUSTv2/)."""
        return os.path.normpath(os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "..", filename
        ))

    def _write_brain_state(self):
        """Snapshot current brain state to _vix_brain_state.json for the dashboard."""
        s = self.snap
        # Per-book LIVE/WATCH: LIVE means a real order is routed to the sniper;
        # WATCH means the brain only logs "would enter" (order NOT sent).
        mode_vixmr = "LIVE" if ENABLE_TRADING else "WATCH"
        mode_eq    = "LIVE" if (ENABLE_TRADING and ENABLE_EQUITY) else "WATCH"
        mode_vt    = "LIVE" if (ENABLE_TRADING and ENABLE_VIX_TREND) else "WATCH"

        positions = []
        for p in self.hypo_positions:
            pnl = (p.entry_vix - s.vix_spot) if p.side == "PUT" else (s.vix_spot - p.entry_vix)
            positions.append({
                "book": "VIX-MR",
                "mode": mode_vixmr,
                "side": p.side,
                "expiry": p.expiry,
                "strike": p.strike,
                "entry_vix": round(p.entry_vix, 2),
                "entry_zscore": round(p.entry_zscore, 2),
                "entry_premium": round(p.entry_premium, 2),
                "held_min": round((time.time() - p.entry_time) / 60.0, 1),
                "pnl_vix": round(pnl, 2),
                "peak_pnl_vix": round(p.peak_pnl_vix, 2),
                "entry_regime": p.entry_regime,
            })

        # Scanner-driven EQUITY mean-reversion book.
        equity_positions = []
        for p in self.equity_positions:
            st = self._scanner_symbol(p.symbol) or {}
            cur = float(st.get("price") or p.entry_price)
            cz  = st.get("z")
            equity_positions.append({
                "book": "EQUITY",
                "mode": mode_eq,
                "symbol": p.symbol,
                "qty": p.qty,
                "entry_price": round(p.entry_price, 2),
                "cur_price": round(cur, 2),
                "entry_z": round(p.entry_z, 2),
                "cur_z": (round(cz, 2) if cz is not None else None),
                "held_min": round((time.time() - p.entry_time) / 60.0, 1),
                "pnl_usd": round((cur - p.entry_price) * p.qty, 2),
                "confidence": round(p.confidence, 2),
            })

        # Scanner-driven VIX TREND book.
        vix_trend_positions = []
        for p in self.vix_trend_positions:
            fav = (s.vix_spot - p.entry_vix) if p.side == "CALL" else (p.entry_vix - s.vix_spot)
            vix_trend_positions.append({
                "book": "VIX-TREND",
                "mode": mode_vt,
                "side": p.side,
                "strike": p.strike,
                "expiry": p.expiry,
                "entry_vix": round(p.entry_vix, 2),
                "cur_vix": round(s.vix_spot, 2),
                "favorable_pts": round(fav, 2),
                "peak_favorable": round(p.peak_favorable, 2),
                "entry_premium": round(p.entry_premium, 2),
                "held_min": round((time.time() - p.entry_time) / 60.0, 1),
                "confidence": round(p.confidence, 2),
            })

        session_wins = sum(1 for t in self.completed_hypo if t.get("pnl_vix", 0) > 0)

        # School verdicts per book (from learned_scanner.json) for the dashboards.
        books_learned = {}
        try:
            _ls = self._root_path("learned_scanner.json")
            if os.path.exists(_ls):
                with open(_ls, "r", encoding="utf-8") as f:
                    _lsdoc = json.load(f)
                for _bk, _bv in (_lsdoc.get("books", {}) or {}).items():
                    _ov = _bv.get("overall", {}) or {}
                    books_learned[_bk] = {
                        "size_mult": _bv.get("size_mult"),
                        "min_confidence": _bv.get("min_confidence"),
                        "recommend_enable": _bv.get("recommend_enable"),
                        "trades": _ov.get("trades"),
                        "win_rate": _ov.get("win_rate"),
                        "profit_factor": _ov.get("profit_factor"),
                    }
        except Exception:
            pass
        state = {
            "ts": time.time(),
            "connected": self.ib.isConnected(),
            # 2026-07-02: ResilientIB telemetry (conn_lib, conn_connected,
            # conn_reconnects_today, conn_consec_failures, ...) — read by
            # ATHENA STATUS for the per-module FEED/CONN column.
            **self.conn.status(),
            "last_tick_age_sec": round(time.time() - max(s.last_feed_ts, s.last_tick_ts), 1) if (s.last_feed_ts or s.last_tick_ts) else None,
            "bb_last_change_age_sec": round(time.time() - s.last_tick_ts, 1) if s.last_tick_ts else None,
            "trading_enabled": ENABLE_TRADING,
            "vix": round(s.vix_spot, 2),
            "vix_mean": round(s.vix_mean, 2),
            "bb_upper": round(s.bb_upper, 2),
            "bb_lower": round(s.bb_lower, 2),
            "bb_std_mult": round(s.bb_std_multiplier, 2),
            "z_score": round(s.vix_zscore, 3),
            "vvix": round(s.vvix, 2),
            "vix3m": round(s.vix3m, 2),
            "spy": round(s.spy, 2),
            "contango": round(s.contango, 2),
            "slope": round(s.vix_slope, 4),
            "box_state": s.box_state,
            "regime": self.current_regime.value if self.current_regime else "UNKNOWN",
            "intl_regime": self.intl_regime.value if self.intl_regime else "UNKNOWN",
            "buffer_fill": len(s.vix_buffer),
            "buffer_cap": VIX_BUFFER_LEN,
            "stale_feed": bool(s.stale_feed),
            "regime_break": bool(s.regime_break),
            "regime_break_reason": s.regime_break_reason,
            "vix_stdev": round(s.vix_stdev, 4),
            # Cross-region vol filter visibility for the dashboard
            "xreg_last_check_sec_ago": round(time.time() - self._last_regional_check_ts, 1) if self._last_regional_check_ts else None,
            "xreg_last_decision": self._last_regional_decision,
            "target_expiry": self.target_expiry or "",
            "positions": positions,                         # VIX-MR book (back-compat key)
            "equity_positions": equity_positions,           # scanner equity MR book
            "vix_trend_positions": vix_trend_positions,     # scanner VIX trend book
            "books_mode": {"VIX-MR": mode_vixmr, "EQUITY": mode_eq, "VIX-TREND": mode_vt},
            "books_learned": books_learned,
            "session_trades": len(self.completed_hypo),
            "session_wins": session_wins,
            "daily_pnl": round(self.daily_pnl, 2),
            "params": {
                "bb_period": BB_PERIOD,
                "bb_std_multiplier": BB_STD_MULTIPLIER,
                "exit_band_tol": EXIT_BAND_TOL,
                "cooldown_sec": COOLDOWN_SEC,
                "max_concurrent": MAX_CONCURRENT,
                "min_entry_premium": MIN_ENTRY_PREMIUM,
                "max_vvix": MAX_VVIX,
                "peak_give_back_frac": PEAK_GIVE_BACK_FRAC,
                "trend_slope_threshold": TREND_SLOPE_THRESHOLD,
                "trend_watch_min": TREND_WATCH_MIN,
                "daily_loss_limit": DAILY_LOSS_LIMIT,
            },
        }
        try:
            with open(self._root_path("_vix_brain_state.json"), "w") as f:
                json.dump(state, f)
        except Exception as e:
            print(f"[BRAIN] state write failed: {e}")

    def _append_vix_history(self):
        """Append current VIX+BB snapshot to rolling history (max 300 entries).

        2026-07-06: two fixes (School/14_overnight_analyzer_built.md):
          1. Rolling file now written ATOMICALLY (tmp + os.replace) -- the old
             bare open(...,'w') left _vix_bb_history.json truncated mid-write.
          2. Every sample is also teed to the durable per-session JSONL tape
             (School/tape/YYYY-MM-DD_day.jsonl) with intl-regime + live params
             context, so the counterfactual learner can replay the FULL day,
             not just the last ~2.5h. Tape failures never disturb trading.
        """
        s = self.snap
        if s.vix_spot <= 0:
            return
        entry = {
            "ts": time.time(),
            "t": datetime.now(ET).strftime("%H:%M"),
            "vix": round(s.vix_spot, 2),
            "upper": round(s.bb_upper, 2),
            "lower": round(s.bb_lower, 2),
            "mean": round(s.vix_mean, 2),
            "z": round(s.vix_zscore, 3),
        }
        # -- Durable tape tee (learner input; best-effort, never raises) ------
        try:
            from session_tape import append_tape
            tape_row = dict(entry)
            tape_row.update({
                "regime": getattr(self.intl_regime, "value", str(self.intl_regime)),
                "vvix": round(getattr(s, "vvix", 0.0) or 0.0, 2),
                "vx_front": round(getattr(s, "vx_front", 0.0) or 0.0, 2),
                "bb_period": BB_PERIOD,
                "bb_std_mult": round(getattr(s, "bb_std_multiplier", BB_STD_MULTIPLIER), 3),
                "cooldown_sec": COOLDOWN_SEC,
                "sig_z": round(getattr(self.intl_profile, "signal_threshold_z", 0.0), 3),
            })
            append_tape("day", tape_row)
        except Exception:
            pass
        # -- Rolling dashboard buffer (atomic now) ----------------------------
        hist_file = self._root_path("_vix_bb_history.json")
        try:
            hist = []
            if os.path.exists(hist_file):
                try:
                    with open(hist_file) as f:
                        hist = json.load(f)
                except (json.JSONDecodeError, OSError):
                    hist = []  # corrupt legacy buffer -- start fresh
            hist.append(entry)
            if len(hist) > 300:
                hist = hist[-300:]
            from session_tape import atomic_write_json
            atomic_write_json(hist_file, hist)
        except Exception as e:
            print(f"[BRAIN] history write failed: {e}")

    def _check_brain_overrides(self):
        """Hot-reload tunable params from brain_overrides.json if it changed."""
        override_file = self._root_path("brain_overrides.json")
        if not os.path.exists(override_file):
            return
        mtime = os.path.getmtime(override_file)
        if mtime <= self._overrides_mtime:
            return
        try:
            with open(override_file) as f:
                data = json.load(f)
            params = data.get("params", {})
            g = globals()
            changed = []
            for key, val in params.items():
                cname = key.upper()
                if cname in g and isinstance(g[cname], (int, float)):
                    if not FREEZE_PARAMS:
                        g[cname] = type(g[cname])(val)
                    changed.append(f"{cname}={val}")
            self._overrides_mtime = mtime
            if changed and FREEZE_PARAMS:
                print(f"[FREEZE] would hot-patch (NOT applied): {', '.join(changed)}")
            elif changed:
                print(f"[OVERRIDE] Hot-patched: {', '.join(changed)}")
        except Exception as e:
            print(f"[OVERRIDE] Failed to load overrides: {e}")

    def _session_tag(self) -> str:
        """Returns 'RTH' during regular trading hours, 'ETH' during extended."""
        return "RTH" if self._is_rth() else "ETH"

    def _open_hypo_position(
        self, side: str, reason: str,
        live_bid: float = 0.0, live_ask: float = 0.0
    ):
        """Record a WATCH-MODE 'WOULD ENTER' signal, including the strike we'd pick.

        live_bid / live_ask: pass from a pre-cached option ticker when available.
        Falls back to Black-Scholes when quotes are unavailable (0 = unavailable).
        """
        if not self.target_expiry:
            print(f"[BRAIN] Cannot fire {side} - target expiry not yet resolved.")
            return
        strike = self.pick_atm_strike(side)
        if strike is None:
            print(f"[BRAIN] Cannot fire {side} - no strikes loaded or VX-front unavailable.")
            return

        # ?????? Microstructure gate (live L2/tape) ????????????????????????????????????????????????????????????????????????????????????????????????
        # Bypassed when VVIX is in crisis territory ??? proxy signals invert.
        if self.ms_params.enabled and self.snap.vvix <= self.ms_params.crisis_vvix_threshold:
            fv = self.ms_handler.compute_features()
            ms_ok, ms_reason = StrategyBrain.check_entry(fv, side, self.ms_params)
            if not ms_ok:
                print(f"[MICRO] {side} blocked: {ms_reason}")
                return
        elif self.ms_params.enabled:
            print(f"[MICRO] crisis bypass (VVIX={self.snap.vvix:.1f} > {self.ms_params.crisis_vvix_threshold})")

        # Calculate DTE from expiry date
        expiry_dt = datetime.strptime(self.target_expiry, "%Y%m%d").date()
        today = datetime.now(ET).date()
        dte = (expiry_dt - today).days

        # Spread-aware premium: prefer live ask (what we pay), fall back to B-S
        entry_cost, exit_est, spread, source = self._estimate_option_premium(
            side, strike, dte, live_bid, live_ask
        )

        if entry_cost < MIN_ENTRY_PREMIUM:
            print(f"[BRAIN] {side} blocked ??? entry premium ${entry_cost:.4f} < min ${MIN_ENTRY_PREMIUM:.2f} (stale/zero quote)")
            return

        session = self._session_tag()
        pos = HypotheticalPosition(
            side=side,
            expiry=self.target_expiry,
            strike=strike,
            entry_vix=self.snap.vix_spot,
            entry_time=time.time(),
            entry_zscore=self.snap.vix_zscore,
            reason=reason,
            entry_premium=entry_cost,   # what we'd actually pay (ask price)
            entry_regime=self.intl_regime.value,  # live intl regime at entry
        )
        self.hypo_positions.append(pos)
        self.last_signal_time = time.time()

        # 2026-06-28: entry-stub logging removed. Open positions live in
        # _vix_brain_state.json; the learner ignores entry-only rows, so logging
        # them only bloated vix_trades.json and left orphans. Completed trades
        # are still logged on close in _close_hypo_position().

        self._send_signal("BUY", pos, entry_cost)   # limit = ask (what we pay)
        spread_info = f"bid={live_bid:.2f} ask={live_ask:.2f} spread={spread:.2f}" if source == "LIVE" else f"B-S={entry_cost:.2f} spread~{spread:.2f}"
        tag = "ENTER" if ENABLE_TRADING else "WOULD ENTER"
        print(
            f"[{tag} {side}] VIX {self.snap.vix_spot:.2f} (z{self.snap.vix_zscore:+.2f}) | "
            f"strike {strike:.1f} expiry {self.target_expiry} | {session} | "
            f"{spread_info} [{source}] | reason: {reason}"
        )

    # ?????? Cross-region vol filter ?????????????????????????????????????????????????????????????????????????????????????????????????
    def _cross_region_filter(self, side: str) -> tuple:
        """Block US VIX fades when foreign vol is ALSO stretched (= real global fear).

        Logic:
          We are about to fade US VIX based on US-only signal (z-score > 2).
          BEFORE entering, check VSTOXX z-score:
            VSTOXX z >= 1.5 -> Europe is ALSO scared -> this is GLOBAL fear, not US noise
                            -> BLOCK the fade (don't sell vol into a real event)
            VSTOXX z <  1.5 -> Europe is calm -> US move is US-specific noise
                            -> ALLOW the fade (high confidence)

        Returns (allow: bool, reason: str, signals: dict).
        Falls open (allow=True) if Yahoo is unreachable - never let a stale
        feed kill legitimate trades.
        """
        signals = {}
        try:
            if self._regional_fetcher is None:
                # Lazy import - keeps module load fast and tolerates missing yfinance
                from regional_vol_fetcher import RegionalVolFetcher
                self._regional_fetcher = RegionalVolFetcher()
            # 60s cache, but explicitly cap re-checks to once per signal cycle
            us  = self._regional_fetcher.get_region("US")
            eu  = self._regional_fetcher.get_region("EU")
            jp  = self._regional_fetcher.get_region("JP")
            for label, snap in (("US", us), ("EU", eu), ("JP", jp)):
                if snap is not None and snap.zscore is not None:
                    signals[label] = {"value": snap.value, "z": snap.zscore, "pct": snap.pct_change}
            self._last_regional_check_ts = time.time()
        except Exception as e:
            self._last_regional_decision = {"allow": True, "reason": f"fetcher_error:{type(e).__name__}", "signals": {}}
            return True, "fetcher_error_fall_open", signals

        # We only filter FADE entries (PUT when above upper, CALL when below lower).
        # On above_upper (selling vol via PUT), check if foreign vol is ALSO high.
        eu_z = signals.get("EU", {}).get("z")
        if side == "PUT" and eu_z is not None and eu_z >= 1.5:
            decision = {
                "allow": False,
                "reason": f"VSTOXX_z={eu_z:+.2f} >= 1.5 (Europe is also stretched - real global fear)",
                "signals": signals,
            }
            self._last_regional_decision = decision
            return False, decision["reason"], signals

        # On below_lower (buying vol via CALL), check if foreign vol is also collapsing.
        # If EU vol is also crashing, the rally in US VIX-vol is more reliable.
        if side == "CALL" and eu_z is not None and eu_z <= -1.5:
            decision = {
                "allow": False,
                "reason": f"VSTOXX_z={eu_z:+.2f} <= -1.5 (Europe also collapsed - real global vol crush)",
                "signals": signals,
            }
            self._last_regional_decision = decision
            return False, decision["reason"], signals

        decision = {"allow": True, "reason": "OK", "signals": signals}
        self._last_regional_decision = decision
        return True, "ok", signals

    async def signal_loop(self):
        """Range-box entry/exit decisions. WATCH MODE prints WOULD-ENTER/EXIT signals
        without firing real orders. Flip ENABLE_TRADING after observation."""
        _closed_logged = False
        _learn_ran_today = ""  # date string of last day we ran self-learn
        _STOP_FLAG = Path(__file__).resolve().parent.parent / "_BRAIN_STOP"
        while True:
            await asyncio.sleep(SIGNAL_LOOP_SEC)

            # 2026-07-02: backstop — if the disconnect event was ever missed,
            # this notices the dead socket and starts the reconnect loop.
            await self.conn.ensure_alive()

            # ?????? External stop-sentinel ?????????????????????????????????????????????????????????????????????
            # kill_day.ps1 and emergency procedures write _BRAIN_STOP in the
            # project root.  Checked every SIGNAL_LOOP_SEC seconds so the brain
            # exits cleanly without needing cross-session process termination.
            if _STOP_FLAG.exists():
                print(f"[BRAIN] Stop-sentinel detected ({_STOP_FLAG.name}). "
                      "Shutting down cleanly.")
                try:
                    _STOP_FLAG.unlink(missing_ok=True)
                except OSError:
                    pass
                # 2026-07-02: deliberate shutdown goes through the manager,
                # otherwise the disconnect event would trigger auto-reconnect.
                self.conn.shutdown()
                return  # exits signal_loop -> brain process exits

            # ?????? Self-shutdown at end of Curb session ????????????????????????????????????????????????????????????????????????
            # At 17:05 ET, after CURB_FLATTEN has cleared any positions,
            # run in-process learn cycle and exit so the overnight brain
            # owns 20:15 ET onward cleanly.
            _now = datetime.now(ET)
            _today_et = _now.strftime("%Y-%m-%d")
            # 2026-06-12 user spec: VIX options close at 4:15 PM ET. There's
            # nothing tradeable between 4:15 and 8:00 PM (GTH reopen). Shut down
            # at 16:20 so 'school' (athena_learn) can run from 16:20-18:00 and
            # the machine is idle for the 5-8 PM stretch. Day Killer at 17:30
            # provides a backstop if this path somehow doesn't trigger.
            if (_now.hour == 16 and _now.minute >= 20
                    and _today_et != _learn_ran_today
                    and not self.hypo_positions):
                print("[BRAIN] 17:05 ET reached, flat, running EOD learn cycle.")
                try:
                    import sys as _sys
                    from pathlib import Path as _Path
                    _sys.path.insert(0, str(_Path(__file__).resolve().parent))
                    from athena_learn import LearningEngine
                    # FREEZE: learn_now() persists learned_overrides.json AND
                    # the scanner-book knobs unconditionally. Left unguarded,
                    # a frozen multi-day shadow run would move the knobs on
                    # disk every evening -- the next frozen session reads them
                    # back, so the >=200-trade sample would span several
                    # configurations, and at unfreeze the brain would boot into
                    # parameters tuned on the frozen period. Analysis still
                    # runs and journals; only the write is suppressed. Mirrors
                    # athena_learn_overnight.py's forced dry-run.
                    if FREEZE_PARAMS:
                        print("[FREEZE] EOD learn cycle running DRY -- "
                              "no overrides will be written")
                    LearningEngine(dry_run=FREEZE_PARAMS).learn_now()
                    print("[BRAIN] Learn cycle complete.")
                except Exception as e:
                    print(f"[BRAIN] Learn cycle failed (non-fatal): {e}")
                _learn_ran_today = _today_et
                print("[BRAIN] Self-shutdown. See you at 09:15 ET tomorrow.")
                # 2026-07-02: manager-aware shutdown (suppresses auto-reconnect).
                self.conn.shutdown()
                return  # exits signal_loop -> brain process exits

            # ?????? Market calendar guard (intra-loop) ??????????????????????????????????????????????????????????????????????????????
            closed, reason = _is_market_closed()
            if closed:
                if not _closed_logged:
                    nxt = _next_trading_day(datetime.now(ET).date())
                    print(f"[CALENDAR] Market closed ({reason}). "
                          f"Signal loop paused. Next trading day: {nxt}. "
                          f"Sleeping in 5-min intervals - Ctrl+C to stop.")
                    _closed_logged = True
                await asyncio.sleep(300)  # 5-min nap, then re-check
                continue
            _closed_logged = False  # reset when market re-opens
            # ----------------------------------------------------------------

            self.refresh()

            # Reset daily P&L accumulator at the start of each new ET calendar day
            today_et = datetime.now(ET).strftime("%Y-%m-%d")
            if today_et != self._daily_pnl_date:
                if self._daily_pnl_date:
                    print(f"[RISK] New trading day ??? resetting daily P&L (was ${self.daily_pnl:+.2f})")
                self.daily_pnl = 0.0
                self._daily_pnl_date = today_et

            # Need a warm buffer before any signal can fire
            if len(self.snap.vix_buffer) < BB_PERIOD:
                continue
            if RTH_ONLY and not self._is_rth():
                continue

            now = time.time()
            state = self.snap.box_state

            # ?????? EOD flatten ??? also blocks new entries after flatten time ??????
            if self._past_flatten_time():
                if self.hypo_positions:
                    _carried = 0
                    for pos in list(self.hypo_positions):
                        # CROSS-GAP CARRY: if armed and this position qualifies,
                        # leave it open to be worked in the next session instead
                        # of flattening it now. Default OFF ??? never triggers.
                        if self._carry_eligible(pos, _carried):
                            _carried += 1
                            print(f"[CARRY] holding {pos.side} {pos.strike:.1f} "
                                  f"({pos.expiry}) across {self._current_session()} "
                                  f"close ??? into next session")
                            continue
                        pnl_vix = (pos.entry_vix - self.snap.vix_spot) if pos.side == "PUT" else (self.snap.vix_spot - pos.entry_vix)
                        if pnl_vix > 0:
                            print(f"[HOLD EXPIRY] {pos.side} is ITM (dVIX={pnl_vix:+.2f}) - letting expire")
                            self.hypo_positions.remove(pos)
                            entry_ts = datetime.fromtimestamp(pos.entry_time, ET).isoformat()
                            exit_ts = datetime.now(ET).isoformat()
                            held_to_expiry_record = {
                                "entry_timestamp": entry_ts,
                                "exit_timestamp": exit_ts,
                                "timestamp": exit_ts,
                                "side": pos.side, "strike": pos.strike, "expiry": pos.expiry,
                                "entry_vix": pos.entry_vix, "exit_vix": self.snap.vix_spot,
                                "entry_zscore": pos.entry_zscore,
                                "entry_premium": pos.entry_premium,
                                "pnl_vix": pnl_vix,
                                "held_min": (time.time() - pos.entry_time) / 60.0,
                                "reason": "held to expiration (ITM)",
                                "entry_reason": pos.reason,
                            }
                            self.completed_hypo.append(held_to_expiry_record)
                            self._log_trade_to_json(held_to_expiry_record)
                        else:
                            self._close_hypo_position(pos, reason="EOD flatten (OTM dump)")
                continue

            # ?????? Exit logic ????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
            for pos in list(self.hypo_positions):
                vix = self.snap.vix_spot

                # Track direction P&L and peak
                curr_pnl = (pos.entry_vix - vix) if pos.side == "PUT" else (vix - pos.entry_vix)
                if curr_pnl > pos.peak_pnl_vix:
                    pos.peak_pnl_vix = curr_pnl

                # Stop-loss: premium fell too far from entry
                entry_p = pos.entry_premium
                if entry_p > 0:
                    _ec, curr_p, _sp, _src = self._estimate_option_premium(
                        pos.side, pos.strike,
                        max((datetime.strptime(pos.expiry, "%Y%m%d").date() - datetime.now(ET).date()).days, 0)
                    )
                    if (curr_p - entry_p) / entry_p < STOP_LOSS_PCT:
                        self._close_hypo_position(pos, reason=f"stop-loss premium {curr_p:.2f} vs entry {entry_p:.2f}")
                        continue

                # Is VIX currently inside the exit zone?
                in_zone = (
                    (pos.side == "PUT"  and vix <= self.snap.exit_zone_high) or
                    (pos.side == "CALL" and vix >= self.snap.exit_zone_low)
                )

                if in_zone:
                    pos.inside_box_ticks += 1
                else:
                    # Band re-expanded back in our favour ??? reset counter and hold
                    if pos.inside_box_ticks > 0:
                        print(
                            f"[HOLD {pos.side}] band re-expanded after {pos.inside_box_ticks} tick(s) "
                            f"inside ??? resetting, waiting for confirmed reversion"
                        )
                    pos.inside_box_ticks = 0


                # Minimum-hold guard: skip all profit-taking exits until enough time
                # has elapsed for premium to develop past the bid-ask spread cost.
                # inside_box_ticks keeps counting so the exit fires on the first
                # tick AFTER the hold window clears (no extra delay).
                # Stop-loss (above) and EOD flatten are always exempt.
                held_min = (time.time() - pos.entry_time) / 60.0
                if held_min < MIN_HOLD_MIN_BEFORE_EXIT:
                    continue

                # Peak give-back guard: only engage after a meaningful move that
                # can actually clear spread costs.  0.02 VIX was below the typical
                # $0.028 spread on a $0.29 option; raised to 0.15 so we need a
                # real move before taking early profit.
                giving_back = (
                    pos.peak_pnl_vix > 0.15 and
                    curr_pnl < pos.peak_pnl_vix * (1.0 - PEAK_GIVE_BACK_FRAC)
                )
                if giving_back:
                    self._close_hypo_position(
                        pos,
                        reason="peak give-back dVIX peak={:.3f} now={:.3f}".format(pos.peak_pnl_vix, curr_pnl)
                    )
                    continue

                # Confirmed reversion: N consecutive ticks inside exit zone
                required = self._exit_ticks_required(pos)
                if pos.inside_box_ticks >= required:
                    self._close_hypo_position(
                        pos,
                        reason="confirmed reversion ({}/{} ticks)".format(pos.inside_box_ticks, required)
                    )

            # ?????? Entry logic: only on band breaks ??????????????????????????????????????????????????????????????????????????????
            # International regime overlay ??? kill switch + sizing/cooldown
            # 4th config layer: apply transition forecast when a regime is forming
            # Self-heal: if the UDP feed has gone quiet (listener never bound,
            # tracker restarted, packets dropped), fall back to the on-disk
            # mirror so a frozen boot-time profile can never persist. No-op
            # while UDP is healthy. See _refresh_intl_from_mirror().
            self._refresh_intl_from_mirror(now)

            _trans = self.transition_forecast
            _eff_profile = self.intl_profile
            if (
                _trans is not None
                and _trans.probability >= TRANS_APPLY_THRESHOLD
                and _trans.confidence  >= 0.50
                and (now - self._trans_last_ts) < 300
            ):
                _eff_profile = TradingProfile.from_dict(_trans.pre_adjusted_profile)

            if not _eff_profile.enable_trading:
                # Hard freeze from the tracker (e.g. GLOBAL_STRESS regime).
                continue
            intl_max_concurrent = min(MAX_CONCURRENT, _eff_profile.max_concurrent)
            intl_cooldown_sec   = max(COOLDOWN_SEC,   _eff_profile.cooldown_sec)

            # Shared cash-account cap: count VIX + scanner equity positions.
            # (scanner_alt_loop also flattens equities when VIX signals, so this
            # is the belt-and-suspenders guard against ever exceeding the cap.)
            if (len(self.hypo_positions) + len(self.equity_positions)
                    + len(self.vix_trend_positions)) >= intl_max_concurrent:
                continue
            if now - self.last_signal_time < intl_cooldown_sec:
                continue
            if self.daily_pnl <= DAILY_LOSS_LIMIT:
                print(f"[RISK] Daily loss limit hit (${self.daily_pnl:.2f} <= ${DAILY_LOSS_LIMIT:.2f}) ??? no new entries today")
                continue
            if not self._vix_options_open():
                continue  # midnight???3 AM and after 4:15 PM: VIX options closed
            band_width = self.snap.bb_upper - self.snap.bb_lower
            if band_width < MIN_BAND_WIDTH:
                continue  # bands too narrow ??? warm-up noise or VIX frozen, not a real signal
            if self.snap.vvix > 0 and self.snap.vvix > MAX_VVIX:
                continue  # explosive vol-of-vol regime ??? mean-reversion thesis breaks down
            if self.snap.vix3m > 0 and self.snap.vix_spot > 0:
                term_slope = (self.snap.vix3m - self.snap.vix_spot) / self.snap.vix_spot
                if term_slope < MIN_TERM_SLOPE:
                    continue  # deep backwardation ??? crisis regime, don't fade

            # Trend filter: wait TREND_WATCH_MIN before entering a trending move
            if self.snap.is_trending and state in ('above_upper', 'below_lower'):
                if self.trend_watch_start == 0:
                    self.trend_watch_start = now
                    slope_dir = "UP" if self.snap.vix_slope > 0 else "DOWN"
                    print("[TREND WATCH] VIX trending {} (slope={:+.4f}), waiting {}m before entering".format(
                        slope_dir, self.snap.vix_slope, TREND_WATCH_MIN))
                waited_min = (now - self.trend_watch_start) / 60.0
                if waited_min < TREND_WATCH_MIN:
                    continue
                print("[TREND WATCH] {:.1f}m elapsed ??? entering despite trend".format(waited_min))
            else:
                if self.trend_watch_start > 0:
                    print("[TREND WATCH] slope flattened, clearing watch timer")
                self.trend_watch_start = 0

            # Z-score gate from intl profile ??? require stronger signals in stress
            if abs(self.snap.vix_zscore) < _eff_profile.signal_threshold_z:
                continue
            allowed = set(_eff_profile.allowed_sides)

            if state == 'above_upper' and "PUT" in allowed:
                allow, why, signals = self._cross_region_filter("PUT")
                if not allow:
                    print(f"[CROSS-REGION BLOCK] PUT entry blocked: {why}")
                    continue
                self._open_hypo_position(
                    "PUT",
                    reason="VIX {:.2f} > upper band {:.2f} | xreg: {}".format(
                        self.snap.vix_spot, self.snap.bb_upper, why),
                )
            elif state == 'below_lower' and "CALL" in allowed:
                allow, why, signals = self._cross_region_filter("CALL")
                if not allow:
                    print(f"[CROSS-REGION BLOCK] CALL entry blocked: {why}")
                    continue
                self._open_hypo_position(
                    "CALL",
                    reason="VIX {:.2f} < lower band {:.2f} | xreg: {}".format(
                        self.snap.vix_spot, self.snap.bb_lower, why),
                )

            if ENABLE_TRADING and self.hypo_positions:
                pass  # TODO: real order placement

    async def intl_profile_listener(self):
        """Listen for TradingProfile broadcasts from international_regime_tracker.

        The tracker pushes a UDP datagram on every regime change and as a
        heartbeat every PROFILE_HEARTBEAT_SEC seconds.  We update
        self.intl_profile in place ??? the signal_loop() reads it on every
        iteration, so the next entry decision after a regime change uses
        the new profile."""
        loop = asyncio.get_event_loop()

        class _Protocol(asyncio.DatagramProtocol):
            def __init__(self, brain): self.brain = brain
            def datagram_received(self, data, addr):
                payload = parse_packet(data)
                if payload is None:
                    return
                seq = int(payload.get("seq", -1))
                if seq <= self.brain._intl_last_seq:
                    return  # duplicate / out-of-order
                new_regime  = regime_from_payload(payload)
                new_profile = profile_from_payload(payload)
                if new_regime != self.brain.intl_regime:
                    print(f"[INTL] {self.brain.intl_regime.value} ??? {new_regime.value}  "
                          f"sz??{new_profile.position_size_mult:.2f} "
                          f"z???{new_profile.signal_threshold_z:.2f} "
                          f"sides={new_profile.allowed_sides} "
                          f"trade={'ON' if new_profile.enable_trading else 'OFF'}  "
                          f"[{payload.get('regime_label','')}]")
                self.brain.intl_regime  = new_regime
                self.brain.intl_profile = new_profile
                self.brain._intl_last_seq = seq
                self.brain._intl_last_ts  = float(payload.get("ts", 0.0))

        try:
            await loop.create_datagram_endpoint(
                lambda: _Protocol(self),
                local_addr=(PROFILE_UDP_HOST, PROFILE_UDP_PORT),
                reuse_port=False,
            )
            print(f"[INTL] listener bound to {PROFILE_UDP_HOST}:{PROFILE_UDP_PORT}")
        except OSError as e:
            print(f"[INTL] listener bind failed ({e}) ??? using bootstrapped profile only")

        # Keep the coroutine alive so asyncio.gather doesn't return early.
        while True:
            await asyncio.sleep(3600)

    async def transition_forecast_listener(self):
        """Listen for TransitionForecast broadcasts from regime_transition_detector.

        The detector publishes on UDP 25011 every time the forecast changes or
        as a heartbeat every 60s.  When probability >= TRANS_APPLY_THRESHOLD the
        signal_loop substitutes the pre_adjusted_profile for self.intl_profile
        so the brain pre-stages for the incoming regime before the classifier
        confirms it."""
        loop = asyncio.get_event_loop()

        class _Protocol(asyncio.DatagramProtocol):
            def __init__(self, brain): self.brain = brain
            def datagram_received(self, data, addr):
                payload = parse_forecast_packet(data)
                if payload is None:
                    return
                seq = int(payload.get("seq", -1))
                if seq <= self.brain._trans_last_seq:
                    return
                fc      = forecast_from_payload(payload)
                prev_p  = (self.brain.transition_forecast.probability
                           if self.brain.transition_forecast else 0.0)
                if abs(fc.probability - prev_p) >= 0.05 or fc.probability >= TRANS_APPLY_THRESHOLD:
                    apply_tag = " <-- PRE-STAGING" if fc.probability >= TRANS_APPLY_THRESHOLD else ""
                    print(
                        f"[TRANS] {fc.current_local}->{fc.candidate_local} "
                        f"p={fc.probability:.0%} conf={fc.confidence:.0%} "
                        f"eta={fc.eta_minutes:.0f}min [{fc.candidate_intl}]{apply_tag}"
                    )
                self.brain.transition_forecast = fc
                self.brain._trans_last_seq     = seq
                self.brain._trans_last_ts      = float(payload.get("ts", 0.0))

        try:
            await loop.create_datagram_endpoint(
                lambda: _Protocol(self),
                local_addr=(TRANSITION_UDP_HOST, TRANSITION_UDP_PORT),
                reuse_port=False,
            )
            print(f"[TRANS] listener bound to {TRANSITION_UDP_HOST}:{TRANSITION_UDP_PORT}")
        except OSError as e:
            print(f"[TRANS] listener bind failed ({e}) -- running without transition forecast")

        while True:
            await asyncio.sleep(3600)

    async def status_loop(self):
        _closed_logged = False
        while True:
            await asyncio.sleep(STATUS_LOOP_SEC)

            # ?????? Market calendar guard (intra-loop) ??????????????????????????????????????????????????????????????????????????????
            closed, reason = _is_market_closed()
            if closed:
                if not _closed_logged:
                    print(f"[CALENDAR] Status loop paused ??? market closed ({reason}).")
                    _closed_logged = True
                await asyncio.sleep(300)
                continue
            _closed_logged = False
            # ????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????

            self.refresh()
            self.print_status()
            self._write_brain_state()
            self._append_vix_history()
            self._check_brain_overrides()

    async def run(self):
        print("\n" + "="*72)
        print("  ATHENA VIX MEAN REVERSION BRAIN")
        print("  Strategy: Bollinger fade on VIX index options")
        print("  Regime classifier : ACTIVE (dynamic BB_STD)")
        print("  Spread-aware entry: ACTIVE (ask=entry  bid=exit)")
        print("  Session tagging   : ACTIVE (RTH / ETH per trade)")
        print("  Trading           : {}".format("ENABLED" if ENABLE_TRADING else "DISABLED (watch mode)"))
        print("  Flatten windows   : ETH {}:{:02d}  RTH {}:{:02d}  POST-CLOSE {}:{:02d}".format(
            FLATTEN_HH, FLATTEN_MM, RTH_FLATTEN_HH, RTH_FLATTEN_MM,
            AFT_RTH_FLATTEN_HH, AFT_RTH_FLATTEN_MM))
        print("="*72 + "\n")

        await self.connect()   # subscribe() now runs via ResilientIB
        self.print_status()

        # 2026-07-02: signal_loop owns shutdown (stop-sentinel + 16:20 EOD),
        # but the old asyncio.gather() left the OTHER loops running after it
        # returned -- a ZOMBIE process: status_loop kept writing state, the
        # watchdog kept seeing a live process name, and the next morning's
        # relaunch never happened. Now: first loop to exit cancels the rest.
        tasks = [
            asyncio.create_task(self.status_loop(),                  name="status_loop"),
            asyncio.create_task(self.signal_loop(),                  name="signal_loop"),
            asyncio.create_task(self.scanner_alt_loop(),             name="scanner_alt_loop"),
            asyncio.create_task(self.intl_profile_listener(),        name="intl_listener"),
            asyncio.create_task(self.transition_forecast_listener(), name="trans_listener"),
        ]
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        # Real crashes must still crash loudly (logs + watchdog notice them).
        for t in done:
            exc = t.exception()
            if exc is not None:
                raise exc
        print("[BRAIN] All loops stopped -- process exiting cleanly.")


# ???????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????
# Market Calendar Guard
# Blocks the brain from running on weekends and US market holidays.
# If launched on a closed day it sleeps until 4:00 AM ET on the next trading
# day, then starts normally.  This prevents the brain from spinning against
# stale IB data all weekend and generating spurious signals.
# ???????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????????

# NYSE/CBOE holiday schedule ??? update each year
_US_MARKET_HOLIDAYS: set[date] = {
    # 2025
    date(2025,  1,  1),  # New Year's Day
    date(2025,  1, 20),  # MLK Day
    date(2025,  2, 17),  # Presidents' Day
    date(2025,  4, 18),  # Good Friday
    date(2025,  5, 26),  # Memorial Day
    date(2025,  7,  4),  # Independence Day
    date(2025,  9,  1),  # Labor Day
    date(2025, 11, 27),  # Thanksgiving
    date(2025, 12, 25),  # Christmas
    # 2026
    date(2026,  1,  1),  # New Year's Day
    date(2026,  1, 19),  # MLK Day
    date(2026,  2, 16),  # Presidents' Day
    date(2026,  4,  3),  # Good Friday
    date(2026,  5, 25),  # Memorial Day
    date(2026,  7,  3),  # Independence Day (observed)
    date(2026,  9,  7),  # Labor Day
    date(2026, 11, 26),  # Thanksgiving
    date(2026, 12, 25),  # Christmas
}

def _next_trading_day(from_date: date) -> date:
    """Return the next calendar day that is a weekday and not a market holiday."""
    import datetime as _dt
    d = from_date + _dt.timedelta(days=1)
    while d.weekday() >= 5 or d in _US_MARKET_HOLIDAYS:
        d += _dt.timedelta(days=1)
    return d

def _is_market_closed() -> tuple[bool, str]:
    """Return (True, reason) if markets are closed right now, else (False, '')."""
    today = datetime.now(ET).date()
    if today.weekday() >= 5:
        return True, "weekend"
    if today in _US_MARKET_HOLIDAYS:
        return True, "market holiday"
    return False, ""

def _wait_for_market():
    """Sleep until 04:00 ET on the next trading day if launched on a closed day."""
    while True:
        now_et = datetime.now(ET)
        today  = now_et.date()
        is_weekend = today.weekday() >= 5
        is_holiday = today in _US_MARKET_HOLIDAYS
        if not (is_weekend or is_holiday):
            return
        nxt = _next_trading_day(today)
        try:
            wake = ET.localize(datetime(nxt.year, nxt.month, nxt.day, 4, 0, 0))
        except AttributeError:
            wake = datetime(nxt.year, nxt.month, nxt.day, 4, 0, 0, tzinfo=ET)
        delta = (wake - now_et).total_seconds()
        if delta <= 0:
            return
        reason = "weekend" if is_weekend else "market holiday"
        print(f"[CALENDAR] {reason} - sleeping {delta/3600.0:.1f}h until {wake.strftime('%Y-%m-%d %H:%M %Z')}")
        chunk = 300
        while delta > 0:
            time.sleep(min(chunk, delta))
            delta -= chunk


def _acquire_singleton_lock() -> bool:
    """Prevent two brain instances from running simultaneously.

    Uses a PID-file lock at _vix_brain.pid in the project root.
    Returns True if this process should continue (we're the only one).
    Returns False if another brain with the same script is already alive.

    This is the root fix for duplicate trade execution caused by the
    Athena Day Brain scheduled task AND Athena Watchdog v2 both launching
    vix_mean_revert_brain.py in the same RTH session (see watchdog race
    condition documented in nightly_briefing_2026-06-30.md).
    """
    import atexit
    import sys as _sys
    from pathlib import Path as _Path

    lock_path = _Path(__file__).resolve().parent.parent / "_vix_brain.pid"
    try:
        if lock_path.exists():
            try:
                existing_pid = int(lock_path.read_text().strip())
                # Check if that PID is alive and is actually the brain
                import psutil as _psutil
                if _psutil.pid_exists(existing_pid):
                    try:
                        p = _psutil.Process(existing_pid)
                        cmd = " ".join(p.cmdline() or [])
                        if "vix_mean_revert_brain" in cmd:
                            print(
                                f"[BRAIN] Duplicate instance detected — "
                                f"PID {existing_pid} is already running. "
                                f"Exiting to prevent double-execution."
                            )
                            return False
                    except (_psutil.NoSuchProcess, _psutil.AccessDenied):
                        pass  # Process gone between pid_exists and Process() — we win
            except (ValueError, OSError):
                pass  # Stale / unreadable lock — overwrite it

        lock_path.write_text(str(os.getpid()))

        def _remove_lock():
            try:
                lock_path.unlink(missing_ok=True)
            except Exception:
                pass

        atexit.register(_remove_lock)
        return True

    except Exception as _e:
        # Fail open — don't block the brain if the lock system breaks
        print(f"[BRAIN] Singleton lock check failed ({_e}); proceeding anyway.")
        return True


def main():
    """Entry point. Honors the market calendar, then runs the brain."""
    import sys as _sys
    if not _acquire_singleton_lock():
        _sys.exit(0)

    _wait_for_market()
    brain = VixMeanRevertBrain()
    try:
        asyncio.run(brain.run())
    except KeyboardInterrupt:
        print("\n[BRAIN] KeyboardInterrupt - shutting down.")
    except Exception as e:
        print(f"[BRAIN] fatal: {type(e).__name__}: {e}")
        raise
    finally:
        try:
            # 2026-07-02: manager-aware shutdown (suppresses auto-reconnect).
            brain.conn.shutdown()
        except Exception:
            pass


if __name__ == "__main__":
    main()
