"""
Antigravity Scanner - Regime-Aware Ticker Screener
==================================================
Monitors live IBKR data and the international regime to dynamically find
mean-reverting setups on VIX options or trend-following setups on affordable tech stocks.

Outputs its state to _antigravity_state.json for the FastAPI dashboard.
"""

import asyncio
import json
import statistics
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from ib_conn import IB, Index, Stock, ResilientIB, util

util.patchAsyncio()
load_dotenv()

ET = ZoneInfo("America/New_York")
HERE = Path(__file__).resolve().parent
REPO = HERE.parent
REGIME_FILE = REPO / "intl_regime_profile.json"
STATE_FILE = REPO / "_antigravity_state.json"

IB_CLIENT_ID = 9500  # Unique ID for the scanner

# Affordable, liquid tech universe -- FALLBACK ONLY
# 2026-07-09: universe is now selected dynamically by sector_flow_scanner.py
# which writes _dynamic_universe.json. If that file is missing, unparseable,
# older than 6h, or empty, we fall back to this hardcoded tech list so the
# scanner never comes up with zero symbols to watch.
TECH_UNIVERSE_FALLBACK = ["SNAP", "SOFI", "PLTR", "HOOD", "RIVN", "PLUG", "CHPT", "RIOT", "MARA", "INTC"]
DYNAMIC_UNIVERSE_FILE = REPO / "_dynamic_universe.json"
DYNAMIC_UNIVERSE_MAX_AGE_HOURS = 6.0


def _load_universe() -> list:
    """Return dynamic universe from _dynamic_universe.json if fresh + valid,
    otherwise fall back to hardcoded TECH_UNIVERSE_FALLBACK.
    Failure-modes are all soft: log, fall back, keep running."""
    if not DYNAMIC_UNIVERSE_FILE.exists():
        print(f"[UNIVERSE] _dynamic_universe.json not present; using fallback ({len(TECH_UNIVERSE_FALLBACK)} tickers)")
        return list(TECH_UNIVERSE_FALLBACK)
    try:
        payload = json.loads(DYNAMIC_UNIVERSE_FILE.read_text(encoding="utf-8"))
        ts_str = payload.get("timestamp", "")
        try:
            ts = datetime.fromisoformat(ts_str)
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=ET)
            age_hours = (datetime.now(ET) - ts).total_seconds() / 3600.0
        except Exception:
            age_hours = 999.0
        if age_hours > DYNAMIC_UNIVERSE_MAX_AGE_HOURS:
            print(f"[UNIVERSE] _dynamic_universe.json is {age_hours:.1f}h old (> {DYNAMIC_UNIVERSE_MAX_AGE_HOURS}h); using fallback")
            return list(TECH_UNIVERSE_FALLBACK)
        universe = payload.get("universe", [])
        if not isinstance(universe, list) or len(universe) == 0:
            print("[UNIVERSE] _dynamic_universe.json has no valid non-empty 'universe' key; using fallback")
            return list(TECH_UNIVERSE_FALLBACK)
        clean = [s for s in universe if isinstance(s, str) and s.isalpha() and 1 <= len(s) <= 6]
        if len(clean) < len(universe):
            print(f"[UNIVERSE] dropped {len(universe) - len(clean)} non-ticker entries from _dynamic_universe.json")
        if not clean:
            print("[UNIVERSE] _dynamic_universe.json had no valid ticker strings; using fallback")
            return list(TECH_UNIVERSE_FALLBACK)
        print(f"[UNIVERSE] loaded {len(clean)} tickers from _dynamic_universe.json (age {age_hours:.1f}h)")
        return clean
    except Exception as e:
        print(f"[UNIVERSE] error loading _dynamic_universe.json ({e}); using fallback")
        return list(TECH_UNIVERSE_FALLBACK)


# Universe is loaded ONCE at module import. Scanner restart (nightly EOD)
# picks up any updated _dynamic_universe.json. To force a mid-session refresh
# without a full restart, call _load_universe() again from scan_loop.
TECH_UNIVERSE = _load_universe()
BUFFER_LEN = 60
SAMPLE_INTERVAL_SEC = 10

# ── Plan-selection tuning ────────────────────────────────────────────────────
# The scanner picks ONE best "alternative" play for the brain to consider when
# VIX mean-reversion (the proven, precedence-taking edge) is NOT in play. It
# compares the best EQUITY mean-reversion setup against a VIX trend-following
# setup and emits whichever scores higher — or nothing if neither clears MIN_CONF.
MIN_SAMPLES        = 20      # buffer fill before a symbol's z-score is trusted
EQUITY_ENTRY_Z     = -1.5    # long mean-revert entry: price this many σ BELOW mean
# Falling-knife guard: reject if the recent slope is steeper DOWN than this many
# σ per sample. Scale-aware so it works across a $6 and a $30 name. This lets a
# stretched-but-stabilising name fire while a still-accelerating drop is skipped.
EQUITY_KNIFE_SLOPE = 0.15    # max downward slope (fraction of stdev/sample) allowed
VIX_TREND_SLOPE    = 0.03    # |VIX slope| above this counts as a real directional move
MIN_CONF           = 0.45    # below this the scanner recommends NO trade
# NOTE: equity mean-reversion is LONG-ONLY by design — a sub-$2k cash account
# should not be shorting. VIX trend plays are long options (defined risk).

class TickerBuffer:
    def __init__(self, symbol):
        self.symbol = symbol
        self.prices = deque(maxlen=BUFFER_LEN)
        self.times = deque(maxlen=BUFFER_LEN)
        self.ticker = None

    def add(self, price, ts):
        if price > 0 and (not self.times or ts - self.times[-1] >= SAMPLE_INTERVAL_SEC):
            self.prices.append(price)
            self.times.append(ts)

    @property
    def mean(self):
        return statistics.mean(self.prices) if len(self.prices) >= 5 else 0.0

    @property
    def stdev(self):
        return statistics.stdev(self.prices) if len(self.prices) >= 5 else 0.0

    @property
    def current(self):
        if self.ticker and self.ticker.marketPrice() > 0:
            return self.ticker.marketPrice()
        return self.prices[-1] if self.prices else 0.0

    @property
    def z_score(self):
        s = self.stdev
        if s <= 0 or not self.current:
            return 0.0
        return (self.current - self.mean) / s

    @property
    def bb_width(self):
        return 4.0 * self.stdev if self.stdev > 0 else 0.0 # Upper - Lower = 4 std dev

    @property
    def slope(self):
        if len(self.prices) < 5: return 0.0
        n = min(10, len(self.prices))
        recent = list(self.prices)[-n:]
        x_mean = (n - 1) / 2.0
        y_mean = sum(recent) / n
        num = sum((i - x_mean) * (recent[i] - y_mean) for i in range(n))
        den = sum((i - x_mean) ** 2 for i in range(n))
        return num / den if den > 0 else 0.0

class AntigravityScanner:
    def __init__(self):
        self.conn = ResilientIB("antigravity_scanner", client_id=IB_CLIENT_ID, market_data_type=1)
        self.ib = self.conn.ib
        self.buffers = {sym: TickerBuffer(sym) for sym in ["VIX", "VVIX", "VIX3M"] + TECH_UNIVERSE}
        self.last_write = 0.0
        
    async def connect(self):
        self.conn.register("market_data", self.subscribe)
        await self.conn.start()
        print(f"[SCANNER] Connected to IB Gateway.")

    async def subscribe(self):
        vix = Index("VIX", "CBOE", "USD")
        await self.ib.qualifyContractsAsync(vix)
        self.buffers["VIX"].ticker = self.ib.reqMktData(vix, "", False, False)

        try:
            vvix = Index("VVIX", "CBOE", "USD")
            if await self.ib.qualifyContractsAsync(vvix):
                self.buffers["VVIX"].ticker = self.ib.reqMktData(vvix, "233", False, False)
        except Exception:
            pass
            
        try:
            vix3m = Index("VIX3M", "CBOE", "USD")
            if await self.ib.qualifyContractsAsync(vix3m):
                self.buffers["VIX3M"].ticker = self.ib.reqMktData(vix3m, "", False, False)
        except Exception:
            pass

        for sym in TECH_UNIVERSE:
            stock = Stock(sym, "SMART", "USD")
            try:
                await self.ib.qualifyContractsAsync(stock)
                self.buffers[sym].ticker = self.ib.reqMktData(stock, "", False, False)
            except Exception as e:
                print(f"[SCANNER] Failed to subscribe to {sym}: {e}")

        print("[SCANNER] Subscriptions complete.")

    def read_regime(self):
        if not REGIME_FILE.exists():
            return "UNKNOWN", {}
        try:
            data = json.loads(REGIME_FILE.read_text(encoding="utf-8"))
            return data.get("regime", "UNKNOWN"), data.get("profile", {})
        except Exception:
            return "UNKNOWN", {}

    async def scan_loop(self):
        while True:
            now = time.time()
            
            # Update buffers
            for sym, buf in self.buffers.items():
                if buf.ticker and buf.ticker.marketPrice() > 0:
                    buf.add(buf.ticker.marketPrice(), now)
            
            if now - self.last_write > 2.0:
                self.evaluate_and_write(now)
                self.last_write = now
                
            await asyncio.sleep(1.0)

    def _symbol_stats(self):
        """Snapshot of every tracked symbol's live stats. The brain reads this
        map to manage equity exits (it never subscribes to equities itself)."""
        out = {}
        for sym, buf in self.buffers.items():
            out[sym] = {
                "price": round(buf.current, 4),
                "z": round(buf.z_score, 4),
                "slope": round(buf.slope, 5),
                "bb_width": round(buf.bb_width, 4),
                "stdev": round(buf.stdev, 4),
                "n": len(buf.prices),
            }
        return out

    def _best_equity_meanrevert(self):
        """Best LONG mean-reversion candidate: deeply oversold (z <= EQUITY_ENTRY_Z)
        AND showing a bounce (slope >= EQUITY_STAB_SLOPE), so we fade the drop, not
        catch a falling knife. Confidence scales with how stretched + how stable."""
        best = None
        ranking = []
        for sym in TECH_UNIVERSE:
            buf = self.buffers[sym]
            if buf.current <= 0 or len(buf.prices) < MIN_SAMPLES:
                continue
            z = buf.z_score
            slope = buf.slope
            # Stretch is measured over the full window (z); stabilisation over just
            # the last few samples (has it stopped falling RIGHT NOW?). This is the
            # MR entry: deeply oversold AND no longer in free-fall.
            recent = list(buf.prices)[-5:]
            if len(recent) >= 3:
                m = len(recent); xm = (m - 1) / 2.0; ym = sum(recent) / m
                num = sum((i - xm) * (recent[i] - ym) for i in range(m))
                den = sum((i - xm) ** 2 for i in range(m))
                short_slope = num / den if den > 0 else 0.0
            else:
                short_slope = slope
            knife_floor = -EQUITY_KNIFE_SLOPE * (buf.stdev if buf.stdev > 0 else 1.0)
            if z <= EQUITY_ENTRY_Z and short_slope >= knife_floor:
                stretch = min(1.0, (abs(z) - abs(EQUITY_ENTRY_Z)) / 2.0 + 0.25)
                # small bonus for an actively-turning-up recent slope
                turn = min(0.25, max(0.0, short_slope / (buf.stdev + 1e-9)))
                conf = round(min(1.0, stretch + turn), 4)
                cand = {
                    "symbol": sym, "price": round(buf.current, 4),
                    "z_score": round(z, 4), "slope": round(slope, 5),
                    "bb_width": round(buf.bb_width, 4), "confidence": conf,
                }
                ranking.append(cand)
        ranking.sort(key=lambda c: c["confidence"], reverse=True)
        if ranking:
            best = ranking[0]
        return best, ranking

    def _vix_trend_play(self, vix, vix3m, vx_slope):
        """VIX directional (trend-following) alternative. When VIX is NOT mean-
        reverting, a persistent slope + backwardation (spot > 3M) is the tradeable
        trend. Long options only: CALL if rising, PUT if falling."""
        slope = vix.slope
        if len(vix.prices) < MIN_SAMPLES or abs(slope) < VIX_TREND_SLOPE:
            return None
        side = "CALL" if slope > 0 else "PUT"
        # backwardation (vx_slope>0, spot above 3M) confirms an up-vol trend;
        # steep contango confirms a down-vol drift.
        term_confirm = 0.2 if (slope > 0 and vx_slope > 0) or (slope < 0 and vx_slope < 0) else 0.0
        mag = min(0.7, abs(slope) / (vix.stdev + 1e-9))
        conf = round(min(1.0, 0.3 + mag + term_confirm), 4)
        return {
            "symbol": "VIX", "side": side, "price": round(vix.current, 4),
            "slope": round(slope, 5), "confidence": conf,
        }

    def evaluate_and_write(self, now):
        vix = self.buffers["VIX"]
        vvix = self.buffers["VVIX"]
        vix3m = self.buffers["VIX3M"]

        vix_z = vix.z_score
        vvix_z = vvix.z_score
        # Approximation of VX_front - VX_next using spot vs 3M
        vx_slope = vix.current - vix3m.current if vix3m.current > 0 else 0.0

        is_mean_reverting = abs(vix_z) < 1.3 and vvix_z < 1.5 and vx_slope < 0
        market_state = "VIX_MEAN_REVERTING" if is_mean_reverting else "DIRECTIONAL"

        regime, profile = self.read_regime()

        # ── Build the single best ALTERNATIVE plan ───────────────────────────
        # The brain owns VIX mean-reversion and it takes precedence over anything
        # here. The scanner's job is: when VIX is quiet/uncooperative, what is the
        # best OTHER play? Compare best equity mean-reversion vs a VIX trend play.
        eq_best, eq_ranking = self._best_equity_meanrevert()
        vix_trend = self._vix_trend_play(vix, vix3m, vx_slope)

        eq_conf = eq_best["confidence"] if eq_best else 0.0
        vt_conf = vix_trend["confidence"] if vix_trend else 0.0

        plan = {"tradeable": False, "strategy": "NONE", "symbol": None,
                "action": None, "side": None, "entry_price": 0.0,
                "confidence": 0.0, "reason": "no qualifying setup"}

        if max(eq_conf, vt_conf) >= MIN_CONF:
            if eq_conf >= vt_conf and eq_best:
                plan = {
                    "tradeable": True, "strategy": "EQUITY_MEAN_REVERT",
                    "symbol": eq_best["symbol"], "action": "BUY", "side": None,
                    "entry_price": eq_best["price"], "confidence": eq_conf,
                    "reason": (f"{eq_best['symbol']} oversold z={eq_best['z_score']:.2f} "
                               f"slope={eq_best['slope']:.3f} — long mean-revert"),
                }
            elif vix_trend:
                plan = {
                    "tradeable": True, "strategy": "VIX_TREND",
                    "symbol": "VIX", "action": "BUY", "side": vix_trend["side"],
                    "entry_price": vix_trend["price"], "confidence": vt_conf,
                    "reason": (f"VIX trending {vix_trend['side']} slope={vix_trend['slope']:.3f} "
                               f"vx_slope={vx_slope:.2f}"),
                }

        # ── Back-compat target/ranking for the existing web UI ───────────────
        if is_mean_reverting:
            target = {
                "symbol": "VIX", "price": round(vix.current, 4), "z_score": round(vix_z, 4),
                "bb_width": round(vix.bb_width, 4),
                "reason": f"VIX calm (z={vix_z:.2f}, vvix_z={vvix_z:.2f}, slope={vx_slope:.2f}) — brain owns this",
            }
        elif plan["tradeable"]:
            target = {
                "symbol": plan["symbol"], "price": plan["entry_price"],
                "z_score": eq_best["z_score"] if plan["strategy"] == "EQUITY_MEAN_REVERT" else round(vix_z, 4),
                "bb_width": 0.0, "reason": plan["reason"],
            }
        else:
            target = None

        state_doc = {
            "timestamp": datetime.now(ET).isoformat(),
            "updated_epoch": now,                 # brain uses this for staleness
            "market_state": market_state,
            "regime": regime,
            "vix_z": vix_z,
            "vvix_z": vvix_z,
            "vx_slope": vx_slope,
            "plan": plan,                         # ← the decision-ready signal
            "target": target,                     # back-compat (UI)
            "ranking": eq_ranking,                # equity MR ladder
            "symbols": self._symbol_stats(),      # per-symbol live stats (exit mgmt)
        }

        tmp = STATE_FILE.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state_doc, f, indent=2)
        # --- FIX 2026-07-07: retry atomic swap for WinError 5 (transient locks from OneDrive/Defender/readers) ---
        for _attempt in range(10):
            try:
                tmp.replace(STATE_FILE)  # atomic swap - brain never reads a half-written file
                break
            except PermissionError:
                time.sleep(0.1 * (_attempt + 1))  # 100ms .. 1s backoff
        else:
            # All 10 retries failed; skip this cycle rather than crashing the scanner
            pass

async def main():
    scanner = AntigravityScanner()
    await scanner.connect()
    await scanner.scan_loop()

if __name__ == "__main__":
    asyncio.run(main())
