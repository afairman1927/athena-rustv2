"""
Regional volatility fetcher for Athena.
========================================
Polls Yahoo Finance for VIX-equivalent indices around the world:
  - US:    ^VIX     (CBOE Volatility Index)
  - EU:    ^V2TX    (VSTOXX - Euro Stoxx 50 vol)
  - JP:    ^VNKY    (Nikkei 225 Volatility Index)
  - HK:    ^HSIVI   (Hang Seng Volatility Index)
  - UK:    ^VFTSE   (FTSE 100 Volatility Index - sometimes missing)
  - IN:    ^INDIAVIX (India NIFTY VIX - sometimes missing)

For each region we compute:
  - current value
  - 30-day rolling mean + stdev
  - z-score (how stretched current is vs rolling history)
  - % change since prior session close

Used by:
  - Cross-region RTH filter (block US fade entries when EU vol is also stretched)
  - Multi-region GTH brain (weighted prediction of US open gap)
  - Dispersion trade detector (VSTOXX/VIX ratio extremes)

Free, no API key. Yahoo can be rate-limited if you hammer it; the cache
layer keeps us polite.
"""
from __future__ import annotations

import logging
import statistics
import time
from dataclasses import dataclass, field
from typing import Dict, Optional

log = logging.getLogger("REGVOL")

# Cache TTL - Yahoo data updates every minute or so during the regional session,
# we don't need anything tighter than 60 seconds.
CACHE_TTL_SEC = 60

# Yahoo ticker symbols for each region's VIX-equivalent.
# Some symbols are unreliable; the fetcher silently skips ones that fail.
REGIONAL_TICKERS = {
    "US":  "^VIX",
    "EU":  "V2TX.DE",   # VSTOXX on Deutsche Borse - the ^V2TX index was delisted from Yahoo 2026
    "JP":  "1552.T",    # Nikkei VI ETF on Tokyo - ^VNKY no longer on Yahoo
    "HK":  "^HSIVI",    # Hang Seng VIX - may need alt source, currently fails silently
    "UK":  "^VFTSE",
    "IN":  "^INDIAVIX",
}

# Each region's session (approximate, in ET) - used by callers to weight signals.
# Tuples are (open_hour, close_hour) in ET, with overnight sessions crossing midnight.
REGIONAL_SESSIONS_ET = {
    "JP": (19, 26),
    "HK": (21, 28),
    "EU": (3, 11),
    "UK": (3, 11),
    "US": (9, 16),
    "IN": (23, 30),
}


@dataclass
class RegionalVol:
    """Snapshot of one region's volatility index."""
    region:       str
    ticker:       str
    value:        Optional[float] = None
    mean_30d:     Optional[float] = None
    std_30d:      Optional[float] = None
    zscore:       Optional[float] = None
    pct_change:   Optional[float] = None
    ts:           float = 0.0
    fresh:        bool = False


class RegionalVolFetcher:
    """Polls Yahoo Finance for regional VIX equivalents with smart caching."""

    def __init__(self):
        self._cache: Dict[str, RegionalVol] = {}
        self._yf = None

    @property
    def yf(self):
        if self._yf is None:
            try:
                import yfinance
                self._yf = yfinance
            except ImportError as e:
                raise RuntimeError(
                    "yfinance package not installed. Run: pip install yfinance"
                ) from e
        return self._yf

    def _is_fresh(self, region: str) -> bool:
        snap = self._cache.get(region)
        if snap is None:
            return False
        return (time.time() - snap.ts) < CACHE_TTL_SEC

    def _fetch_one(self, region: str, ticker: str) -> RegionalVol:
        """Pull via Yahoo Finance chart endpoint directly. yfinance.Ticker.history()
        often fails on non-US symbols (Japan ETFs, EU indices) due to its session
        management quirks. Hitting the chart endpoint with plain requests is more
        reliable across the international ticker zoo.
        """
        snap = RegionalVol(region=region, ticker=ticker, ts=time.time())
        try:
            import requests
            from urllib.parse import quote
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(ticker)}?interval=1d&range=35d"
            r = requests.get(url, timeout=5, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code != 200:
                log.debug(f"[REGVOL] {region} ({ticker}): HTTP {r.status_code}")
                return snap
            j = r.json()
            result = j.get("chart", {}).get("result")
            if not result:
                log.debug(f"[REGVOL] {region} ({ticker}): no chart result")
                return snap
            meta = result[0].get("meta", {})
            indicators = result[0].get("indicators", {}).get("quote", [{}])[0]
            closes = [c for c in (indicators.get("close") or []) if c is not None and c > 0]

            # Use the live regularMarketPrice from meta if present, else last close
            live_price = meta.get("regularMarketPrice")
            if live_price is not None and live_price > 0:
                snap.value = float(live_price)
            elif closes:
                snap.value = float(closes[-1])
            else:
                return snap

            if len(closes) < 5:
                snap.fresh = True
                return snap

            window = closes[-30:]
            snap.mean_30d = float(statistics.mean(window))
            snap.std_30d  = float(statistics.stdev(window)) if len(window) >= 2 else 0.0
            if snap.std_30d > 1e-6:
                snap.zscore = (snap.value - snap.mean_30d) / snap.std_30d
            else:
                snap.zscore = 0.0
            if len(closes) >= 2 and closes[-2] > 0:
                snap.pct_change = 100.0 * (snap.value - closes[-2]) / closes[-2]
            snap.fresh = True
        except Exception as e:
            log.warning(f"[REGVOL] {region} ({ticker}) fetch failed: {type(e).__name__}: {str(e)[:120]}")
        return snap

    def get_region(self, region: str) -> Optional[RegionalVol]:
        if self._is_fresh(region):
            return self._cache[region]
        ticker = REGIONAL_TICKERS.get(region)
        if ticker is None:
            return None
        snap = self._fetch_one(region, ticker)
        self._cache[region] = snap
        return snap

    def get_all(self) -> Dict[str, RegionalVol]:
        result = {}
        for region in REGIONAL_TICKERS:
            snap = self.get_region(region)
            if snap is not None:
                result[region] = snap
        return result

    def get_dispersion(self, ref: str = "US", peer: str = "EU") -> Optional[float]:
        """Spread between two regions' z-scores.
          dispersion ~  0  -> regions agree (global)
          dispersion >> 0  -> ref uniquely stretched (region-specific noise)
          dispersion << 0  -> peer uniquely stretched (foreign-led move)
        """
        ref_snap  = self.get_region(ref)
        peer_snap = self.get_region(peer)
        if ref_snap is None or peer_snap is None:
            return None
        if ref_snap.zscore is None or peer_snap.zscore is None:
            return None
        return ref_snap.zscore - peer_snap.zscore


_default: Optional[RegionalVolFetcher] = None


def default_fetcher() -> RegionalVolFetcher:
    global _default
    if _default is None:
        _default = RegionalVolFetcher()
    return _default


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    print("=== Regional vol fetcher smoke test ===\n")
    f = RegionalVolFetcher()
    snapshots = f.get_all()
    print(f"{'Region':<6} {'Ticker':<12} {'Value':>8} {'Mean30':>8} {'Std30':>7} {'Z':>7} {'%Chg':>8}")
    print("-" * 60)
    for region, snap in snapshots.items():
        v = "  n/a  " if snap.value is None else f"{snap.value:8.2f}"
        m = "  n/a  " if snap.mean_30d is None else f"{snap.mean_30d:8.2f}"
        s = " n/a  " if snap.std_30d is None else f"{snap.std_30d:7.3f}"
        z = " n/a  " if snap.zscore is None else f"{snap.zscore:+7.2f}"
        c = "  n/a  " if snap.pct_change is None else f"{snap.pct_change:+7.2f}%"
        print(f"{region:<6} {snap.ticker:<12} {v} {m} {s} {z} {c}")
    print()
    disp = f.get_dispersion("US", "EU")
    print(f"US-EU dispersion (z spread): {disp:+.2f}" if disp is not None else "US-EU dispersion: n/a")
