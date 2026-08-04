"""
Databento data fetcher for Athena.
==================================
Provides cached, polite access to /VX (VIX futures) and /ES (S&P futures)
via the user's Databento subscription. The sub is HISTORICAL with a ~1h
delay - perfectly fine for an overnight gap strategy that operates on
multi-hour setups.

Usage:
    from brain.databento_fetcher import DatabentoFetcher

    fetcher = DatabentoFetcher()
    es_close = fetcher.get_latest_close('ES.c.0')   # E-mini S&P front-month
    vx_close = fetcher.get_latest_close('VX.c.0')   # VIX futures front-month

    # Or get the last N bars for technical analysis:
    bars = fetcher.get_recent_bars('ES.c.0', minutes=60)

Pulls are cached for CACHE_TTL_SEC to avoid burning API credits on
duplicate calls within a tight loop.
"""
from __future__ import annotations

import os
import time
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, List, Dict, Any

# Auto-load .env from project root so API key is always picked up
try:
    from dotenv import load_dotenv
    _env_path = Path(__file__).resolve().parent.parent / ".env"
    if _env_path.exists():
        load_dotenv(_env_path)
except ImportError:
    pass

log = logging.getLogger("DBN")

# How fresh data must be in cache before we re-poll Databento
CACHE_TTL_SEC = 60

# Databento sub is historical - data lags real-time by some amount.
# We pull windows that end `LAG_SEC` seconds before "now" to stay safely
# inside the available-data envelope. The actual lag the user observed
# during sub testing was ~1 hour; we use 90 min for safety.
LAG_SEC = 90 * 60


class DatabentoFetcher:
    """Thin caching wrapper around databento.Historical."""

    def __init__(self, api_key: Optional[str] = None, dataset: str = "GLBX.MDP3"):
        self.dataset = dataset
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._client = None
        self._api_key = api_key or os.getenv("DATABENTO_API_KEY")
        if not self._api_key:
            raise RuntimeError("DATABENTO_API_KEY not set in environment or .env")

    @property
    def client(self):
        """Lazy-init the Databento client (avoids import cost if unused)."""
        if self._client is None:
            try:
                import databento as db
            except ImportError as e:
                raise RuntimeError(
                    "databento package not installed. Run: pip install databento"
                ) from e
            self._client = db.Historical(key=self._api_key)
        return self._client

    def _cache_key(self, symbol: str, schema: str, minutes: int) -> str:
        return f"{symbol}:{schema}:{minutes}"

    def _is_fresh(self, key: str) -> bool:
        entry = self._cache.get(key)
        if entry is None:
            return False
        return (time.time() - entry["ts"]) < CACHE_TTL_SEC

    def get_recent_bars(
        self,
        symbol: str,
        minutes: int = 30,
        schema: str = "ohlcv-1m",
        stype_in: str = "continuous",
    ) -> Optional["pandas.DataFrame"]:
        """Return the most recent `minutes` of bars for `symbol` as a DataFrame.

        Caches the result for CACHE_TTL_SEC. Returns None on any error
        (Databento sub gap, network blip, symbol unknown).
        """
        key = self._cache_key(symbol, schema, minutes)
        if self._is_fresh(key):
            return self._cache[key]["df"]

        end_ts = datetime.now(timezone.utc) - timedelta(seconds=LAG_SEC)
        start_ts = end_ts - timedelta(minutes=minutes)

        try:
            data = self.client.timeseries.get_range(
                dataset=self.dataset,
                symbols=[symbol],
                schema=schema,
                start=start_ts.isoformat(),
                end=end_ts.isoformat(),
                stype_in=stype_in,
            )
            df = data.to_df()
            self._cache[key] = {"ts": time.time(), "df": df}
            log.debug(f"[DBN] {symbol}: {len(df)} bars")
            return df
        except Exception as e:
            # Cache the failure briefly so we don't hammer the API
            self._cache[key] = {"ts": time.time(), "df": None}
            log.warning(f"[DBN] fetch failed for {symbol}: {type(e).__name__}: {str(e)[:120]}")
            return None

    def get_latest_close(self, symbol: str) -> Optional[float]:
        """Return the most recent close price for `symbol`, or None if unavailable."""
        df = self.get_recent_bars(symbol, minutes=5)
        if df is None or len(df) == 0:
            return None
        try:
            return float(df["close"].iloc[-1])
        except Exception:
            return None

    def get_latest_volume(self, symbol: str) -> Optional[int]:
        """Return the most recent 1-min volume for `symbol`, or None."""
        df = self.get_recent_bars(symbol, minutes=5)
        if df is None or len(df) == 0:
            return None
        try:
            return int(df["volume"].iloc[-1])
        except Exception:
            return None

    def get_session_change_pct(self, symbol: str) -> Optional[float]:
        """% change between the first and last bar of the last 6h of data.
        Used by the overnight brain to gauge directional bias."""
        df = self.get_recent_bars(symbol, minutes=360)
        if df is None or len(df) < 2:
            return None
        try:
            first = float(df["close"].iloc[0])
            last = float(df["close"].iloc[-1])
            if first <= 0:
                return None
            return 100.0 * (last - first) / first
        except Exception:
            return None


# Convenience singleton - most callers want one shared instance
_default: Optional[DatabentoFetcher] = None


def default_fetcher() -> DatabentoFetcher:
    global _default
    if _default is None:
        _default = DatabentoFetcher()
    return _default


# Smoke test when run directly
if __name__ == "__main__":
    import sys
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    print("=== Databento fetcher smoke test ===\n")
    f = DatabentoFetcher()
    for sym in ("ES.c.0", "VX.c.0", "NQ.c.0"):
        close = f.get_latest_close(sym)
        vol = f.get_latest_volume(sym)
        chg = f.get_session_change_pct(sym)
        print(f"  {sym:8s}  close={close}  vol={vol}  6h_chg={chg:+.2f}%" if chg is not None
              else f"  {sym:8s}  close={close}  vol={vol}  6h_chg=N/A")
    print("\nCache hit test (should be instant, no API calls):")
    t0 = time.time()
    for _ in range(10):
        f.get_latest_close("ES.c.0")
    print(f"  10 cached fetches: {(time.time()-t0)*1000:.1f}ms")
