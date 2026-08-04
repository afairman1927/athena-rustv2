"""
Microstructure Engine — Polymorphic Data Architecture
=====================================================

Bridges the backtest ↔ live gap with a shared "FeatureVector" interface.
The StrategyBrain checks the same three signals regardless of data source.

                        ┌─────────────────────┐
                        │    StrategyBrain     │
                        │  check_entry(fv)     │
                        └──────────┬──────────┘
                                   │ FeatureVector
              ┌────────────────────┴────────────────────┐
              │                                         │
    ┌─────────▼──────────┐                   ┌──────────▼────────┐
    │   BacktestHandler   │                   │  LiveIBKRHandler  │
    │  OHLCV SPX proxies  │                   │  BBO + tape obs.  │
    └─────────────────────┘                   └───────────────────┘

Why SPX as the underlying signal source?
  VIX moves INVERSELY with SPX. For a PUT entry (fade high VIX, expect VIX
  to fall), SPX must be recovering — buy aggression in SPX confirms the thesis.
  For a CALL entry (fade low VIX, expect VIX to rise), SPX must be weakening
  — sell aggression in SPX confirms the thesis. This lets the same aggressor_ratio
  threshold work for both the proxy (OHLCV) and the live (real L2) handler.

Proxy formulas (backtest):
  aggressor_ratio  = volume-weighted fraction of bars where close > open
  imbalance_score  = mean wick asymmetry: (lower_wick - upper_wick) / bar_range
  stability_score  = coefficient of variation of SPX close prices (std / mean)

Real metrics (live):
  aggressor_ratio  = fraction of BBO snapshots where last_price >= ask (lifted offer)
  imbalance_score  = (top-5 bid_size - ask_size) / total, from reqMktDepth if available
  stability_score  = CV of mid-price over rolling observation window
"""

from __future__ import annotations

import statistics
import time as _time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional, Tuple

try:
    import polars as pl
    _HAS_POLARS = True
except ImportError:
    _HAS_POLARS = False


# ─────────────────────────────────────────────────────────────────────────────
# Core Types
# ─────────────────────────────────────────────────────────────────────────────


class ExecutionMode(Enum):
    BACKTEST = "BACKTEST"
    LIVE     = "LIVE"


@dataclass
class FeatureVector:
    """
    Standardized microstructure snapshot consumed by StrategyBrain.

    The Brain never sees raw OHLCV or L2 data — only these three signals.
    This is the contract between data handlers and strategy logic.
    """

    timestamp: datetime

    aggressor_ratio: float
    """[0, 1]. Fraction of recent volume/observations driven by buyers.
    >0.5 = buy-side pressure, <0.5 = sell-side pressure, 0.5 = neutral."""

    imbalance_score: float
    """[-1, 1]. Order-book or wick-based directional pressure.
    >0 = buy imbalance (more bids/lower wicks), <0 = sell imbalance."""

    stability_score: float
    """[0, ∞). Coefficient of variation of recent prices.
    Lower = more stable. 0 = perfectly flat. >0.008 is typically chaotic."""

    mode: ExecutionMode

    confidence: float = 1.0
    """Observation count backing this vector. Low confidence → data is thin."""

    def __str__(self) -> str:
        return (
            f"FV[{self.mode.value}] "
            f"aggr={self.aggressor_ratio:.2f}  "
            f"imb={self.imbalance_score:+.2f}  "
            f"stab={self.stability_score:.5f}  "
            f"n={self.confidence:.0f}"
        )


@dataclass
class MicrostructureParams:
    """
    Thresholds used by StrategyBrain.check_entry(). Start with enabled=False;
    flip to True after you've confirmed the proxy calibrates against real data.
    """

    enabled: bool = False
    """Activate microstructure filtering. Default: False (pass-through)."""

    lookback_bars: int = 5
    """Backtest: recent 5-min bars. Live: lookback_sec = lookback_bars × 5."""

    # ── PUT entry gate (expect SPX recovery → VIX fall) ──────────────────────
    put_min_aggressor_ratio: float = 0.40
    """Block PUT if aggressor_ratio < this. Buyers must be at least present;
    don't fade VIX while SPX is in pure free-fall. Default: 0.40."""

    # ── CALL entry gate (expect SPX weakness → VIX rise) ─────────────────────
    call_max_aggressor_ratio: float = 0.60
    """Block CALL if aggressor_ratio > this. Sellers must have a presence;
    don't buy VIX calls while buyers dominate SPX. Default: 0.60."""

    # ── Shared gates ──────────────────────────────────────────────────────────
    max_stability_score: float = 0.008
    """Block any entry if stability_score > this (market too chaotic to fade).
    0.008 ≈ 0.8% price range over the lookback window. Default: 0.008."""

    min_confidence: float = 2.0
    """Minimum observation count to trust the FeatureVector. Guards against
    pre-market thin data or freshly-started live sessions. Default: 2."""

    crisis_vvix_threshold: float = 115.0
    """VVIX above this bypasses the microstructure gate entirely. In crisis
    regimes (VVIX > 115) SPX microstructure signals are inverted — VIX reverts
    from exhaustion, not SPX recovery, so the proxy has no predictive value.
    Set 999 to always apply the gate. Default: 115."""


# ─────────────────────────────────────────────────────────────────────────────
# Strategy Brain — pure entry-condition checker
# ─────────────────────────────────────────────────────────────────────────────


class StrategyBrain:
    """
    Stateless entry-condition checker. Accepts a FeatureVector and params,
    returns (allow: bool, reason: str). The Brain doesn't know or care
    whether the vector came from OHLCV proxies or real L2 tape.
    """

    @staticmethod
    def check_entry(
        fv: FeatureVector,
        side: str,
        params: MicrostructureParams,
    ) -> Tuple[bool, str]:
        """
        Evaluate microstructure conditions for a proposed entry.

        Args:
            fv:     FeatureVector from BacktestHandler or LiveIBKRHandler
            side:   "PUT" or "CALL"
            params: MicrostructureParams thresholds

        Returns:
            (allow, reason): allow=True if entry is permitted
        """
        if not params.enabled:
            return True, "microstructure gate disabled"

        # Thin data: not enough observations to trust the vector
        if fv.confidence < params.min_confidence:
            return True, f"low confidence ({fv.confidence:.0f} obs) — passing through"

        # Stability gate: both directions blocked in chaotic conditions
        if fv.stability_score > params.max_stability_score:
            return False, (
                f"too volatile: stability={fv.stability_score:.5f} "
                f"> threshold={params.max_stability_score} [{fv.mode.value}]"
            )

        if side == "PUT":
            # Fade high VIX → need SPX buyers present (recovery underway)
            if fv.aggressor_ratio < params.put_min_aggressor_ratio:
                return False, (
                    f"PUT blocked: aggr={fv.aggressor_ratio:.2f} "
                    f"< min={params.put_min_aggressor_ratio} "
                    f"(sellers dominating SPX) [{fv.mode.value}]"
                )

        elif side == "CALL":
            # Fade low VIX → need SPX sellers present (weakness underway)
            if fv.aggressor_ratio > params.call_max_aggressor_ratio:
                return False, (
                    f"CALL blocked: aggr={fv.aggressor_ratio:.2f} "
                    f"> max={params.call_max_aggressor_ratio} "
                    f"(buyers dominating SPX) [{fv.mode.value}]"
                )

        return True, f"ok  {fv}"


# ─────────────────────────────────────────────────────────────────────────────
# Backtest Handler — OHLCV proxy metrics
# ─────────────────────────────────────────────────────────────────────────────


class BacktestHandler:
    """
    Derives proxy microstructure signals from SPX 5-min OHLCV bars.

    Proxy formulas:
      aggressor_ratio  — volume-weighted up-close fraction
      imbalance_score  — mean wick asymmetry ((lower_wick - upper_wick) / range)
      stability_score  — coefficient of variation of close prices
    """

    def __init__(self) -> None:
        self.mode = ExecutionMode.BACKTEST

    def compute_features(self, recent_bars, lookback: int = 5) -> FeatureVector:
        """
        Compute FeatureVector from recent SPX OHLCV bars.

        Args:
            recent_bars: Polars DataFrame or list of dicts with OHLC(V) columns.
                         Pass the last N rows from spx_5min up to and including
                         the current bar.
            lookback:    Number of bars to use (trailing window).

        Returns:
            FeatureVector with proxy metrics.
        """
        ts = datetime.now()
        bars = self._extract_bars(recent_bars, lookback)

        if len(bars) < 2:
            return FeatureVector(
                timestamp=ts,
                aggressor_ratio=0.5,
                imbalance_score=0.0,
                stability_score=0.0,
                mode=self.mode,
                confidence=float(len(bars)),
            )

        buy_vol  = 0.0
        sell_vol = 0.0
        imbalances: list[float] = []
        closes: list[float] = []

        for b in bars:
            o, h, l, c = b["open"], b["high"], b["low"], b["close"]
            v = b.get("volume", 1.0) or 1.0
            closes.append(c)

            # Aggressor proxy: bar closed above open → buyers dominated
            if c > o:
                buy_vol += v
            elif c < o:
                sell_vol += v

            # Wick asymmetry: lower_wick = bulls defended the low;
            #                  upper_wick = bears pushed down from high
            bar_range = h - l
            if bar_range > 1e-6:
                lower_wick = min(o, c) - l
                upper_wick = h - max(o, c)
                imbalances.append((lower_wick - upper_wick) / bar_range)

        total_vol       = buy_vol + sell_vol + 1e-9
        aggressor_ratio = buy_vol / total_vol

        imbalance_score = statistics.mean(imbalances) if imbalances else 0.0

        mean_c = statistics.mean(closes) if closes else 1.0
        stability_score = (
            statistics.stdev(closes) / mean_c
            if len(closes) >= 2 and mean_c > 0
            else 0.0
        )

        return FeatureVector(
            timestamp=ts,
            aggressor_ratio=aggressor_ratio,
            imbalance_score=imbalance_score,
            stability_score=stability_score,
            mode=self.mode,
            confidence=float(len(bars)),
        )

    def _extract_bars(self, recent_bars, lookback: int) -> list:
        """Convert Polars DataFrame or list of dicts to a plain Python list."""
        if _HAS_POLARS and isinstance(recent_bars, pl.DataFrame):
            tail = recent_bars.tail(lookback)
            return [
                {
                    "open":   float(tail[j, "open"]),
                    "high":   float(tail[j, "high"]),
                    "low":    float(tail[j, "low"]),
                    "close":  float(tail[j, "close"]),
                    "volume": float(tail[j, "volume"]) if "volume" in tail.columns else 1.0,
                }
                for j in range(len(tail))
            ]
        # Already a list
        return list(recent_bars)[-lookback:]


# ─────────────────────────────────────────────────────────────────────────────
# Live IBKR Handler — BBO + tape observations
# ─────────────────────────────────────────────────────────────────────────────


class LiveIBKRHandler:
    """
    Computes REAL microstructure signals from SPY BBO + last-trade observations.

    No extra IB subscriptions required — uses the SPY ticker already subscribed
    in VixMeanRevertBrain. Call feed_observation() inside every refresh() cycle.
    When reqMktDepth is available, wire it in via set_depth_ticker() for real L2
    imbalance; otherwise imbalance_score falls back to 0 (neutral).

    Aggressor classification per observation (Lee-Ready midpoint rule):
      last >= (bid + ask) / 2  → BUY  pressure (trade at or above mid)
      last <  (bid + ask) / 2  → SELL pressure (trade below mid)
    This avoids the "ambiguous" dead zone that strict bid/ask equality creates
    in practice — most real prints land inside the spread.
    """

    _MAX_BUFFER = 500  # rolling observation limit

    def __init__(self, lookback_sec: int = 60) -> None:
        self.mode        = ExecutionMode.LIVE
        self.lookback_sec = lookback_sec

        # Each entry: (epoch_seconds, last_price, bid, ask)
        self._obs_buffer: deque = deque(maxlen=self._MAX_BUFFER)

        # Optional: wire in a reqMktDepth ticker for real L2 imbalance
        self._depth_ticker = None

    def set_depth_ticker(self, ticker) -> None:
        """Optionally wire in a reqMktDepth ticker for L2 order-book imbalance."""
        self._depth_ticker = ticker

    def feed_observation(self, last: float, bid: float, ask: float) -> None:
        """
        Record one BBO + last-trade snapshot. Call from every refresh() cycle.

        Args:
            last: most recent trade price (ticker.last)
            bid:  current best bid      (ticker.bid)
            ask:  current best ask      (ticker.ask)
        """
        if last > 0 and bid > 0 and ask > 0 and bid <= ask:
            self._obs_buffer.append((_time.time(), last, bid, ask))

    def compute_features(self, lookback_sec: Optional[int] = None) -> FeatureVector:
        """
        Compute FeatureVector from accumulated BBO observations.

        Args:
            lookback_sec: Override the window. Defaults to self.lookback_sec.

        Returns:
            FeatureVector with real (or best-available) metrics.
        """
        window = lookback_sec if lookback_sec is not None else self.lookback_sec
        now    = _time.time()
        ts     = datetime.now()

        recent = [obs for obs in self._obs_buffer if now - obs[0] <= window]

        if len(recent) < 2:
            return FeatureVector(
                timestamp=ts,
                aggressor_ratio=0.5,
                imbalance_score=0.0,
                stability_score=0.0,
                mode=self.mode,
                confidence=float(len(recent)),
            )

        buy_count  = 0
        sell_count = 0
        mid_prices: list[float] = []

        for (_, last, bid, ask) in recent:
            mid = (bid + ask) / 2.0
            mid_prices.append(mid)

            # Lee-Ready midpoint rule: compare trade to mid rather than strict
            # bid/ask equality — most real prints land inside the spread.
            if last >= mid:
                buy_count  += 1   # at or above mid → buy-side pressure
            else:
                sell_count += 1   # below mid       → sell-side pressure

        total = buy_count + sell_count + 1e-9
        aggressor_ratio = buy_count / total

        imbalance_score = self._compute_l2_imbalance()

        mean_m = statistics.mean(mid_prices) if mid_prices else 1.0
        stability_score = (
            statistics.stdev(mid_prices) / mean_m
            if len(mid_prices) >= 2 and mean_m > 0
            else 0.0
        )

        return FeatureVector(
            timestamp=ts,
            aggressor_ratio=aggressor_ratio,
            imbalance_score=imbalance_score,
            stability_score=stability_score,
            mode=self.mode,
            confidence=float(len(recent)),
        )

    def _compute_l2_imbalance(self) -> float:
        """L2 order-book imbalance from reqMktDepth ticker (if wired in)."""
        if self._depth_ticker is None:
            return 0.0
        try:
            bids = getattr(self._depth_ticker, "domBids", None) or []
            asks = getattr(self._depth_ticker, "domAsks", None) or []
            if not bids or not asks:
                return 0.0
            bid_sz = sum(getattr(lvl, "size", 0) for lvl in bids[:5])
            ask_sz = sum(getattr(lvl, "size", 0) for lvl in asks[:5])
            total  = bid_sz + ask_sz
            return (bid_sz - ask_sz) / total if total > 0 else 0.0
        except Exception:
            return 0.0
