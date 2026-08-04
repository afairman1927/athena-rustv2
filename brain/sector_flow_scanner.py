"""
Sector Flow Scanner
===================
Sector layer of the 3-layer architecture (Macro -> Sector -> Ticker).

Purpose:
  1. Score 11 sector ETFs on relative-strength + volume-anomaly + momentum
  2. Rank sectors; pick the top N with strongest inflow signal
  3. Within top sectors, filter a curated constituent list by affordability
     (price band) and demand (volume vs 20-day average)
  4. Publish _dynamic_universe.json for antigravity_scanner to consume

Reads:
  - IBKR historical daily bars for 11 sector ETFs + SPY (relative-strength benchmark)
  - IBKR historical daily bars per candidate ticker (for today-vs-20d volume ratio)
  - intl_regime_profile.json (informational only, embedded in output)

Writes:
  - _dynamic_universe.json  (top MIN_TICKERS..MAX_TICKERS with metadata)
  - _dynamic_universe.err   (append-only gate failure log)

Gate philosophy (mirrors vix_regime_forecaster.py):
  Refuse to WRITE if ANY of four gates trips:
    1. DATA:      ETF bars must be finite, positive, in reasonable price range;
                  each ETF must have >= MIN_BARS_PER_ETF observations.
    2. SCORE:     computed scores must all be finite AND not all identical.
    3. UNIVERSE:  final list must have between MIN_TICKERS and MAX_TICKERS.
    4. TURNOVER:  >TURNOVER_MAX universe change vs yesterday's file = suspicious
                  (skipped if prior file is older than PRIOR_FRESH_HOURS).
  On any failure: append reason to _dynamic_universe.err, preserve prior
  _dynamic_universe.json unchanged, exit with distinct code 2.

Deliberately deferred to v2:
  - Sector-options-flow leading signal (weights currently sum to 1.0 without it)
  - Regime-conditional weight tuning
  - Intraday refresh (v1: EOD refresh only, universe is static during RTH)
  - Live market-cap filter (v1: uses hardcoded curated list assumed vetted)
  - Automatic ticker-map maintenance (v1: refresh SECTOR_TICKERS quarterly by hand)

Exit codes:
  0 = universe written cleanly
  1 = infrastructure error (traceback -- IBKR down, import failed)
  2 = gate failure (data suspicious -- universe NOT written)
"""

from __future__ import annotations
import argparse
import json
import math
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
ET = ZoneInfo("America/New_York")

# Support both `python -m brain.sector_flow_scanner` (cwd=REPO) AND
# `python sector_flow_scanner.py` (cwd=brain/). The former does NOT add
# brain/ to sys.path, which breaks bare `from ib_conn import ...` since
# ib_conn.py lives inside brain/. Prepending HERE makes both work.
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

UNIVERSE_FILE = REPO / "_dynamic_universe.json"
ERROR_FILE    = REPO / "_dynamic_universe.err"

# ---- Sanity thresholds -------------------------------------------------------
ETF_PRICE_MIN         = 10.0    # 10 catches decimal-slip (SPY 748 -> 74.8)
ETF_PRICE_MAX         = 1500.0  # SPY was ~$500 in 2024, ~$750 in 2026; 1500 gives runway
                                # and still catches decimal-shift-up (SPY 748 -> 7480)
MIN_BARS_PER_ETF      = 15      # need at least this many daily obs to score

TICKER_PRICE_MIN      = 2.0     # floor: filters most penny-stocks
TICKER_PRICE_MAX      = 500.0   # ceiling: filters mega-caps that dominate the buffer;
                                # was $50 (shares-affordability), raised because the
                                # actual trader consumes options where underlying share
                                # price is largely irrelevant
TICKER_VOL_MULT_MIN   = 1.5     # today's volume must be >=1.5x its own 20d avg

MIN_TICKERS           = 3       # anything less = something is broken
MAX_TICKERS           = 20      # keep the antigravity buffer manageable
TURNOVER_MAX          = 0.70    # >70% churn vs yesterday = suspicious
PRIOR_FRESH_HOURS     = 48.0    # skip turnover gate if prior >48h old (weekends)

# ---- Score weights -----------------------------------------------------------
# 3 components, weights sum to 1.0. Options-flow leading signal deferred.
W_REL_STRENGTH   = 0.40
W_VOLUME_Z       = 0.35
W_MOMENTUM       = 0.25

SECTOR_ETFS = ["XLK", "XLF", "XLE", "XLV", "XLI", "XLB",
               "XLU", "XLP", "XLY", "XLC", "XLRE"]
TOP_N_SECTORS_DEFAULT = 3

# ---- Sector -> curated constituent tickers ----------------------------------
# v1: ~10 mid/small-cap names per sector, chosen to sit in the affordable
# price band ($2-$50). Duplicates across sectors (e.g. F in XLI + XLY) are
# fine; dedup happens at pick time -- first sector wins. Refresh quarterly.
SECTOR_TICKERS = {
    "XLK":  ["INTC", "AMD", "CSCO", "MU", "HPQ", "DELL", "PLTR", "SNAP", "PATH", "HOOD"],
    "XLF":  ["SOFI", "SCHW", "COF", "USB", "TFC", "PNC", "ALLY", "SYF", "FITB", "KEY"],
    "XLE":  ["APA", "DVN", "MPC", "PSX", "VLO", "HAL", "OXY", "BKR", "TRGP", "EQT"],
    "XLV":  ["PFE", "BMY", "GILD", "HUM", "VTRS", "OGN", "TEVA", "BAX", "SNY", "HOLX"],
    "XLI":  ["GE",   "F",   "GM",  "DAL", "AAL", "UAL", "LUV", "CSX", "PCAR", "WAB"],
    "XLB":  ["CF",   "MOS", "FCX", "NUE", "STLD", "CLF", "AA",  "DOW", "IP",   "WLK"],
    "XLU":  ["EIX",  "PPL", "PCG", "AEE", "CMS", "CNP", "ES",  "ETR", "NRG",  "AES"],
    "XLP":  ["KHC",  "K",   "SJM", "TSN", "GIS", "HSY", "STZ", "MDLZ", "MO",  "PM"],
    "XLY":  ["F",    "GM",  "TPR", "GPS", "M",   "ROST", "TJX", "ULTA", "AN", "DHI"],
    "XLC":  ["T",    "VZ",  "TMUS", "PARA", "WBD", "MTCH", "IPG", "OMC", "LYV", "FOXA"],
    "XLRE": ["KIM",  "REG", "IRM", "HST", "VTR", "MAA", "ESS", "SLG", "DOC", "BXP"],
}


class GateFailure(Exception):
    """Raised when any sanity gate rejects. Distinct from infra errors."""


# ---- Data loaders -----------------------------------------------------------

def load_etf_bars(days: int = 20) -> dict:
    """Return {symbol: {"closes": np.array, "volumes": np.array}} for all
    SECTOR_ETFS + SPY. Uses unique clientId 9956."""
    from ib_conn import IB, Stock
    ib = IB()
    ib.connect("127.0.0.1", 4002, clientId=9956, timeout=10)
    try:
        result = {}
        symbols = SECTOR_ETFS + ["SPY"]
        contracts = [Stock(s, "SMART", "USD") for s in symbols]
        ib.qualifyContracts(*contracts)
        for c, sym in zip(contracts, symbols):
            bars = ib.reqHistoricalData(
                c, endDateTime="", durationStr=f"{days} D",
                barSizeSetting="1 day", whatToShow="TRADES",
                useRTH=True, formatDate=1,
            )
            closes  = np.array([b.close  for b in bars], dtype=float)
            volumes = np.array([b.volume for b in bars], dtype=float)
            result[sym] = {"closes": closes, "volumes": volumes}
        return result
    finally:
        try: ib.disconnect()
        except Exception: pass


def load_ticker_quotes(tickers: list) -> dict:
    """Return {ticker: {price, today_vol, avg_vol_20d, vol_ratio}} for each
    ticker. Uses unique clientId 9957 (does not collide with load_etf_bars).
    A ticker missing from the return dict = qualify or fetch failed."""
    from ib_conn import IB, Stock
    ib = IB()
    ib.connect("127.0.0.1", 4002, clientId=9957, timeout=10)
    try:
        contracts = [Stock(t, "SMART", "USD") for t in tickers]
        # ib_async's qualifyContracts returns None for tickers it can't resolve
        # (delisted, merged, exchange-mismatch). Filter those out before the loop
        # or else c.symbol / c.conId access will AttributeError.
        qualified_raw = ib.qualifyContracts(*contracts) or []
        qualified = [c for c in qualified_raw if c is not None and getattr(c, "conId", 0)]
        skipped = len(qualified_raw) - len(qualified)
        if skipped > 0:
            print(f"[QUOTES] {skipped}/{len(tickers)} tickers could not be qualified (delisted/merged) -- skipping")
        result = {}
        for c in qualified:
            sym = getattr(c, "symbol", "?")
            try:
                hbars = ib.reqHistoricalData(
                    c, endDateTime="", durationStr="20 D",
                    barSizeSetting="1 day", whatToShow="TRADES",
                    useRTH=True, formatDate=1,
                )
                if not hbars:
                    continue
                vols = np.array([b.volume for b in hbars], dtype=float)
                if len(vols) < 5:
                    continue
                # Volume-ratio pick: if the run happens BEFORE market close,
                # today's bar (vols[-1]) is a PARTIAL day and comparing it to
                # full-day historical averages produces the "everything is
                # 0.3-0.6x" bug. Use the last COMPLETE session in that case.
                now_et = datetime.now(ET)
                mkt_close = now_et.replace(hour=16, minute=0, second=0, microsecond=0)
                if now_et >= mkt_close:
                    today_vol = float(vols[-1])
                    hist_slice = vols[:-1]
                else:
                    if len(vols) < 6:
                        continue  # need at least 5 complete days after dropping partial
                    today_vol = float(vols[-2])
                    hist_slice = vols[:-2]
                avg_vol = float(np.mean(hist_slice)) if len(hist_slice) > 0 else 0.0
                last_close = float(hbars[-1].close)
                if not (math.isfinite(avg_vol) and math.isfinite(today_vol) and math.isfinite(last_close)):
                    continue
                if last_close <= 0 or avg_vol <= 0:
                    continue
                result[sym] = {
                    "price":       last_close,
                    "today_vol":   today_vol,
                    "avg_vol_20d": avg_vol,
                    "vol_ratio":   today_vol / avg_vol,
                }
            except Exception as e:
                print(f"[QUOTES] {sym}: skipped ({e})")
                continue
        return result
    finally:
        try: ib.disconnect()
        except Exception: pass


# ---- Gates -------------------------------------------------------------------

def sanitize_etf_bars(bars_dict: dict) -> dict:
    """Verify every ETF (+SPY) has >=MIN_BARS with sane finite price range."""
    problems = []
    for sym in SECTOR_ETFS + ["SPY"]:
        if sym not in bars_dict:
            problems.append(f"{sym} missing"); continue
        closes = bars_dict[sym]["closes"]
        if len(closes) < MIN_BARS_PER_ETF:
            problems.append(f"{sym} has {len(closes)} bars (< {MIN_BARS_PER_ETF})"); continue
        if not np.isfinite(closes).all():
            problems.append(f"{sym} has non-finite closes"); continue
        if (closes < ETF_PRICE_MIN).any() or (closes > ETF_PRICE_MAX).any():
            problems.append(f"{sym} closes outside [{ETF_PRICE_MIN}, {ETF_PRICE_MAX}]"); continue
    if problems:
        raise GateFailure("ETF bars sanity: " + "; ".join(problems[:5]))
    return bars_dict


def sanitize_scores(scores: dict) -> None:
    if not scores:
        raise GateFailure("no sector scores computed")
    values = list(scores.values())
    if not all(math.isfinite(v) for v in values):
        raise GateFailure(f"non-finite score(s): {scores}")
    if (max(values) - min(values)) < 1e-6:
        raise GateFailure("all sector scores identical (score variance zero)")


def sanitize_universe(universe: list) -> None:
    if len(universe) < MIN_TICKERS:
        raise GateFailure(f"universe size {len(universe)} < {MIN_TICKERS}")
    if len(universe) > MAX_TICKERS:
        raise GateFailure(f"universe size {len(universe)} > {MAX_TICKERS}")


def check_universe_turnover(new_universe: list) -> None:
    """Refuse if universe differs from yesterday's by more than TURNOVER_MAX,
    unless prior file is >PRIOR_FRESH_HOURS old (weekend/outage bypass)."""
    if not UNIVERSE_FILE.exists():
        print("[GATE-TURNOVER] no prior universe; first run -- skipping")
        return
    try:
        prev = json.loads(UNIVERSE_FILE.read_text())
        try:
            prev_ts = datetime.fromisoformat(prev.get("timestamp", ""))
            if prev_ts.tzinfo is None:
                prev_ts = prev_ts.replace(tzinfo=ET)
            age_hours = (datetime.now(ET) - prev_ts).total_seconds() / 3600.0
        except Exception:
            age_hours = 999.0
        if age_hours > PRIOR_FRESH_HOURS:
            print(f"[GATE-TURNOVER] prior universe is {age_hours:.1f}h old (> {PRIOR_FRESH_HOURS}h); skipping")
            return
        prev_universe = set(prev.get("universe", []))
        if not prev_universe:
            return
        new_set = set(new_universe)
        overlap = len(prev_universe & new_set)
        denom = max(len(prev_universe), len(new_set))
        turnover = 1.0 - (overlap / denom) if denom > 0 else 0.0
        if turnover > TURNOVER_MAX:
            raise GateFailure(f"universe turnover {turnover:.1%} > {TURNOVER_MAX:.0%}")
        print(f"[GATE-TURNOVER] turnover {turnover:.1%} <= {TURNOVER_MAX:.0%} (OK)")
    except GateFailure:
        raise
    except Exception as e:
        print(f"[GATE-TURNOVER] prior universe unreadable ({e}); skipping")


def emit_error(reason: str, context: dict = None) -> None:
    entry = {
        "timestamp": datetime.now(ET).isoformat(),
        "reason": reason,
        "context": context or {},
    }
    try:
        with open(ERROR_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception as e:
        print(f"[GATE-FAIL] cannot write error file: {e}")
    print(f"[GATE-FAIL] {reason} -- universe NOT written; previous universe preserved")


# ---- Scoring -----------------------------------------------------------------

def compute_sector_scores(bars_dict: dict) -> dict:
    """Score each sector on rel_strength + volume_z + momentum. Returns {sym: score}."""
    spy_closes = bars_dict["SPY"]["closes"]
    if len(spy_closes) >= 6:
        spy_ret_5d = (spy_closes[-1] - spy_closes[-6]) / spy_closes[-6]
    else:
        spy_ret_5d = 0.0

    scores = {}
    for sym in SECTOR_ETFS:
        closes  = bars_dict[sym]["closes"]
        volumes = bars_dict[sym]["volumes"]
        if len(closes) < 6:
            continue

        ret_5d = (closes[-1] - closes[-6]) / closes[-6]
        log_rets = np.diff(np.log(closes))
        vol_20d = float(np.std(log_rets)) if len(log_rets) >= 2 else 1e-6
        rel_strength = (ret_5d - spy_ret_5d) / max(vol_20d, 1e-6)

        if len(volumes) >= 2:
            hist_v = volumes[:-1]
            mean_v = float(np.mean(hist_v))
            std_v  = float(np.std(hist_v))
            volume_z = (float(volumes[-1]) - mean_v) / max(std_v, 1e-6)
        else:
            volume_z = 0.0

        momentum = (closes[-1] - closes[-2]) / closes[-2]

        # tanh compresses volume z to [-1,1]; momentum scaled to match rel_strength magnitude
        score = (W_REL_STRENGTH * rel_strength
                 + W_VOLUME_Z    * float(np.tanh(volume_z))
                 + W_MOMENTUM    * momentum * 10.0)
        scores[sym] = float(score)
    return scores


# ---- Helpers -----------------------------------------------------------------

def _read_regime() -> str:
    f = REPO / "intl_regime_profile.json"
    if not f.exists():
        return "UNKNOWN"
    try:
        return json.loads(f.read_text()).get("regime", "UNKNOWN")
    except Exception:
        return "UNKNOWN"


# ---- Main --------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--days",    type=int, default=20)
    ap.add_argument("--top-n",   type=int, default=TOP_N_SECTORS_DEFAULT)
    ap.add_argument("--dry-run", action="store_true",
                    help="Compute + all gates but DO NOT WRITE the universe file")
    args = ap.parse_args()

    try:
        print(f"[SECTOR] fetching {args.days}d bars for {len(SECTOR_ETFS)} ETFs + SPY...")
        bars = load_etf_bars(args.days)
        bars = sanitize_etf_bars(bars)

        scores = compute_sector_scores(bars)
        sanitize_scores(scores)

        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        top_sectors = ranked[:args.top_n]
        top_symbols = {sym for sym, _ in top_sectors}

        print("[SECTOR] sector rankings:")
        for sym, s in ranked:
            marker = "  *" if sym in top_symbols else "   "
            print(f"{marker} {sym:6s}  score={s:+.4f}")

        # Candidate tickers from top sectors, deduped (first sector wins)
        candidates = []
        candidate_sector_map = {}
        for sym, _ in top_sectors:
            for t in SECTOR_TICKERS.get(sym, []):
                if t not in candidate_sector_map:
                    candidate_sector_map[t] = sym
                    candidates.append(t)
        print(f"[SECTOR] {len(candidates)} candidate tickers from top {args.top_n} sectors")

        print("[SECTOR] fetching quote+volume data (may take 20-40s)...")
        quotes = load_ticker_quotes(candidates)
        print(f"[SECTOR] got quotes for {len(quotes)}/{len(candidates)}")

        # Filter: price band + volume ratio, with per-ticker diagnostics.
        # In dry-run this makes it easy to see WHY too few tickers passed;
        # in a real run it's still useful as a paper trail.
        selected = []
        rej_price_hi = []
        rej_price_lo = []
        rej_vol = []
        no_quote = []
        for t in candidates:
            if t not in quotes:
                no_quote.append(t)
                continue
            q = quotes[t]
            if q["price"] > TICKER_PRICE_MAX:
                rej_price_hi.append((t, q["price"], q["vol_ratio"]))
                continue
            if q["price"] < TICKER_PRICE_MIN:
                rej_price_lo.append((t, q["price"], q["vol_ratio"]))
                continue
            if q["vol_ratio"] < TICKER_VOL_MULT_MIN:
                rej_vol.append((t, q["price"], q["vol_ratio"]))
                continue
            selected.append((t, q["vol_ratio"], q))

        # Diagnostic summary
        print(f"[FILTER] passed: {len(selected)}")
        print(f"[FILTER] rej price>{TICKER_PRICE_MAX}: {len(rej_price_hi)}"
              + (f"  e.g. {rej_price_hi[:5]}" if rej_price_hi else ""))
        print(f"[FILTER] rej price<{TICKER_PRICE_MIN}: {len(rej_price_lo)}"
              + (f"  e.g. {rej_price_lo[:5]}" if rej_price_lo else ""))
        print(f"[FILTER] rej vol_ratio<{TICKER_VOL_MULT_MIN}: {len(rej_vol)}"
              + (f"  e.g. {rej_vol[:5]}" if rej_vol else ""))
        if no_quote:
            print(f"[FILTER] no quote returned: {len(no_quote)}  {no_quote[:8]}")

        selected.sort(key=lambda x: x[1], reverse=True)
        selected = selected[:MAX_TICKERS]
        universe = [t for t, _, _ in selected]

        sanitize_universe(universe)
        check_universe_turnover(universe)

        out = {
            "timestamp": datetime.now(ET).isoformat(),
            "regime": _read_regime(),
            "top_sectors": [
                {"symbol": sym, "score": float(scores[sym])} for sym, _ in top_sectors
            ],
            "sector_rankings": [
                {"symbol": sym, "score": float(s)} for sym, s in ranked
            ],
            "universe": universe,
            "universe_meta": {
                t: {
                    "sector":      candidate_sector_map[t],
                    "price":       q["price"],
                    "vol_ratio":   q["vol_ratio"],
                    "today_vol":   q["today_vol"],
                    "avg_vol_20d": q["avg_vol_20d"],
                }
                for t, _, q in selected
            },
            "weights_used": {
                "rel_strength": W_REL_STRENGTH,
                "volume_z":     W_VOLUME_Z,
                "momentum":     W_MOMENTUM,
            },
            "gates_passed": ["data", "score", "universe", "turnover"],
            "caveats": [
                "no leading options-flow signal yet (weights sum to 1.0 without it)",
                "hardcoded SECTOR_TICKERS map - refresh quarterly",
                "no live market-cap filter yet - relies on curated list",
                "single-timeframe (5d rel_strength); no intraday refresh in v1",
                "consumed by antigravity_scanner.py at its next spawn",
            ],
        }

        if args.dry_run:
            print("[SECTOR] --dry-run set; would write:")
            print(json.dumps(out, indent=2))
            return 0

        UNIVERSE_FILE.write_text(json.dumps(out, indent=2))
        print(f"[SECTOR] OK -- wrote {len(universe)} tickers to {UNIVERSE_FILE}")
        return 0

    except GateFailure as gf:
        emit_error(str(gf), context={"argv": sys.argv[1:]})
        return 2

    except Exception as e:
        import traceback
        print(f"[SECTOR] INFRA ERROR: {e}")
        traceback.print_exc()
        emit_error(f"infra: {e.__class__.__name__}: {e}", context={"argv": sys.argv[1:]})
        return 1


if __name__ == "__main__":
    sys.exit(main())
