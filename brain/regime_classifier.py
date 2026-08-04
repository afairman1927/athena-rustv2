"""
Athena Regime Classifier
========================
Detects the global risk regime from live VIX complex data and returns a
dynamically adjusted BB_STD_MULTIPLIER.

Regime hierarchy (ascending stress):
  RISK_ON       — contango, VIX below 20-MA, VVIX calm.
                  Standard bands (2.0σ). Mean reversion is reliable.

  RISK_OFF      — VIX mildly elevated (5–20% above 20-MA), or mild
                  backwardation.  Widen slightly (2.3σ) to avoid fading
                  the first leg of a move that has room left.

  STRESS        — VIX sharply elevated (>20% above 20-MA) OR VVIX > 100
                  (vol-of-vol spiking). Widen to 2.7σ — spikes tend to
                  overshoot before the snap-back.

  BACKWARDATION — VX_front < VIX_spot by a meaningful margin (front-month
                  futures BELOW spot = market expects resolution of panic,
                  but premium is wide and fills are ugly). Use 3.0σ to
                  avoid any premature entry until the term structure
                  re-normalises.

Usage (live brain):
    from regime_classifier import RegimeClassifier, RegimeState
    classifier = RegimeClassifier()
    regime, multiplier = classifier.classify(snap)
    # snap is a VolSnapshot with .vix_spot, .vx_front, .vvix, .vix_mean

Usage (backtest engine):
    Same API — pass a VolSnapshot or a plain namespace with the four fields.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Optional, Protocol, runtime_checkable


# ── Regime enum ───────────────────────────────────────────────────────────────

class RegimeState(Enum):
    RISK_ON       = "RISK_ON"        # contango, calm VIX
    RISK_OFF      = "RISK_OFF"       # mild elevation or mild backwardation
    STRESS        = "STRESS"         # sharp spike or VVIX > 100
    BACKWARDATION = "BACKWARDATION"  # VX_front < VIX_spot — widest bands


# ── BB_STD_MULTIPLIER per regime ──────────────────────────────────────────────

# These are the default multipliers. Override via RegimeClassifier(multipliers=...).
_DEFAULT_MULTIPLIERS: dict[RegimeState, float] = {
    RegimeState.RISK_ON:       2.0,   # baseline — textbook Bollinger
    RegimeState.RISK_OFF:      2.3,   # mild cushion for extended moves
    RegimeState.STRESS:        2.7,   # spike overshoots before snap-back
    RegimeState.BACKWARDATION: 3.0,   # widest — term-structure stress
}

# Human-readable descriptions for logging
_REGIME_LABELS: dict[RegimeState, str] = {
    RegimeState.RISK_ON:       "contango/calm  (std bands)",
    RegimeState.RISK_OFF:      "mildly elevated (slight widening)",
    RegimeState.STRESS:        "VIX spike / VVIX hot (wide bands)",
    RegimeState.BACKWARDATION: "backwardation (widest — avoid premature entry)",
}


# ── Snapshot protocol (duck-typed — accepts both live and backtest VolSnapshot) ─

@runtime_checkable
class SnapLike(Protocol):
    vix_spot:  float
    vix3m:     float
    vvix:      float
    vix_mean:  float   # rolling 20-sample mean


# ── Thresholds (can be overridden at construction time) ──────────────────────

@dataclass
class RegimeThresholds:
    # VIX relative to 20-MA
    vix_vs_ma_risk_off:  float = 1.05   # 5% above MA → RISK_OFF
    vix_vs_ma_stress:    float = 1.20   # 20% above MA → STRESS

    # VVIX (vol-of-vol) absolute levels
    vvix_stress:         float = 100.0  # VVIX ≥ 100 → STRESS
    vvix_severe:         float = 125.0  # VVIX ≥ 125 → lock into BACKWARDATION bucket

    # Contango / backwardation (vix3m − vix_spot)
    backwardation_mild:  float = -0.5   # <-0.5 → RISK_OFF
    backwardation_deep:  float = -2.0   # <-2.0 → BACKWARDATION

    # Minimum VIX spot to trust VVIX-driven STRESS signal
    min_vix_for_stress:  float = 18.0


# ── Classifier ────────────────────────────────────────────────────────────────

class RegimeClassifier:
    """
    Stateless regime detector.  Call classify() on every tick.

    The classifier is intentionally conservative: it only escalates the regime
    when *multiple* signals confirm, which avoids whipsawing the BB multiplier
    on transient spikes.  Downgrade (toward RISK_ON) happens when conditions
    normalise.

    Args:
        thresholds: RegimeThresholds — override defaults for sensitivity tuning
        multipliers: dict[RegimeState, float] — override BB std per regime
    """

    def __init__(
        self,
        thresholds: Optional[RegimeThresholds] = None,
        multipliers: Optional[dict[RegimeState, float]] = None,
    ):
        self.thresholds   = thresholds or RegimeThresholds()
        self.multipliers  = multipliers or dict(_DEFAULT_MULTIPLIERS)

        # Internal state: track the last N regimes for hysteresis (avoids
        # whipsawing the multiplier on a single-bar anomaly).
        self._history:    list[RegimeState] = []
        self._history_len: int = 3           # require 3 consecutive reads to escalate

    # ── Public API ────────────────────────────────────────────────────────────

    def classify(self, snap: SnapLike) -> tuple[RegimeState, float]:
        """
        Classify the current market regime from a VolSnapshot.

        Args:
            snap: anything with .vix_spot, .vix3m, .vvix, .vix_mean

        Returns:
            (RegimeState, bb_std_multiplier)
        """
        raw = self._raw_classify(snap)
        stable = self._apply_hysteresis(raw)
        mult   = self.multipliers[stable]
        return stable, mult

    def multiplier_for(self, regime: RegimeState) -> float:
        """Look up the BB_STD_MULTIPLIER for a given regime."""
        return self.multipliers[regime]

    @staticmethod
    def describe(regime: RegimeState) -> str:
        """Human-readable label for logging."""
        return _REGIME_LABELS.get(regime, regime.value)

    # ── Internal logic ────────────────────────────────────────────────────────

    def _raw_classify(self, snap: SnapLike) -> RegimeState:
        """
        Classify a single snapshot without hysteresis.

        Priority order (highest stress wins):
          1. Deep backwardation → BACKWARDATION
          2. Severe VVIX (≥125) → BACKWARDATION
          3. VIX sharply elevated (≥120% of 20MA) OR VVIX ≥ 100 → STRESS
          4. Mild backwardation OR VIX mildly elevated (≥105% of 20MA) → RISK_OFF
          5. Otherwise → RISK_ON
        """
        t   = self.thresholds
        vix = snap.vix_spot
        vxf = snap.vix3m
        vvix = snap.vvix
        ma  = snap.vix_mean  # rolling 20-sample mean (≈ 20-bar Bollinger mean)

        # Guard: if we have no meaningful data, stay neutral
        if vix <= 0 or ma <= 0:
            return RegimeState.RISK_ON

        contango   = vxf - vix   # positive = contango, negative = backwardation
        vix_vs_ma  = vix / ma    # ratio: 1.0 = at MA, 1.20 = 20% above MA

        # ── 1. Deep backwardation ──────────────────────────────────────────────
        if contango < t.backwardation_deep:
            return RegimeState.BACKWARDATION

        # ── 2. Extreme VVIX (severe panic) ────────────────────────────────────
        if vvix >= t.vvix_severe and vix >= t.min_vix_for_stress:
            return RegimeState.BACKWARDATION

        # ── 3. Stress: sharp VIX elevation OR hot VVIX ────────────────────────
        stress_by_ma   = vix_vs_ma >= t.vix_vs_ma_stress
        stress_by_vvix = vvix >= t.vvix_stress and vix >= t.min_vix_for_stress
        if stress_by_ma or stress_by_vvix:
            return RegimeState.STRESS

        # ── 4. Risk-off: mild elevation or mild backwardation ─────────────────
        risk_off_by_ma       = vix_vs_ma >= t.vix_vs_ma_risk_off
        risk_off_by_contango = contango < t.backwardation_mild
        if risk_off_by_ma or risk_off_by_contango:
            return RegimeState.RISK_OFF

        # ── 5. Risk-on: calm, contango, VIX near or below MA ─────────────────
        return RegimeState.RISK_ON

    def _apply_hysteresis(self, raw: RegimeState) -> RegimeState:
        """
        Require N consecutive readings at a higher-stress level before
        escalating, but allow immediate downgrade when stress drops.

        Logic:
          - Escalation (RISK_ON→RISK_OFF→STRESS→BACKWARDATION): requires
            _history_len consecutive identically stressed readings.
          - De-escalation: immediate — if raw is LOWER stress than the
            last regime, adopt the lower regime right away.

        This prevents a single panicky bar from widening the bands and then
        snapping back the next bar.
        """
        self._history.append(raw)
        if len(self._history) > self._history_len * 2:
            self._history = self._history[-(self._history_len * 2):]

        stress_rank = {
            RegimeState.RISK_ON:       0,
            RegimeState.RISK_OFF:      1,
            RegimeState.STRESS:        2,
            RegimeState.BACKWARDATION: 3,
        }

        last_regime = self._history[-2] if len(self._history) >= 2 else raw
        raw_rank    = stress_rank[raw]
        last_rank   = stress_rank[last_regime]

        # De-escalation (calmer): require 2 consecutive calmer reads before dropping
        # regime.  A single quiet bar after a spike used to flip STRESS->RISK_ON->STRESS
        # in two ticks, which whipsawed the BB multiplier.  2 consecutive = half the
        # escalation barrier, fast enough to not lag the real calm-down.
        if raw_rank < last_rank:
            recent_calmer = [r for r in self._history[-2:] if stress_rank[r] <= raw_rank]
            if len(recent_calmer) >= 2:
                return raw
            return last_regime

        # Escalation requires N consecutive confirmations
        recent = self._history[-self._history_len:]
        if len(recent) == self._history_len and all(stress_rank[r] >= raw_rank for r in recent):
            return raw

        # Not enough confirmations yet — hold last regime
        return last_regime


# ── Convenience: regime-to-multiplier lookup (for backtest grid search) ───────

def default_multiplier_for_regime(regime: RegimeState) -> float:
    """Return the default BB_STD_MULTIPLIER for a given regime."""
    return _DEFAULT_MULTIPLIERS[regime]


def all_regimes() -> list[RegimeState]:
    """All regime states in ascending stress order."""
    return [
        RegimeState.RISK_ON,
        RegimeState.RISK_OFF,
        RegimeState.STRESS,
        RegimeState.BACKWARDATION,
    ]


# ── Self-test ─────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    from dataclasses import dataclass as dc

    @dc
    class FakeSnap:
        vix_spot: float
        vix3m: float
        vvix: float
        vix_mean: float

    clf = RegimeClassifier()

    cases = [
        # label,                 vix_spot, vix3m,    vvix,  vix_mean
        ("Calm contango",       FakeSnap(15.0, 16.5, 75.0,  15.0)),  # → RISK_ON
        ("Mild risk-off (MA)",  FakeSnap(17.5, 18.2, 85.0,  16.5)),  # → RISK_OFF (vix/ma=1.06)
        ("Mild backwardation",  FakeSnap(20.0, 19.0, 92.0,  17.0)),  # → RISK_OFF (contango=-1.0)
        ("Stress (no bkwd)",    FakeSnap(27.0, 28.5, 108.0, 22.0)),  # → STRESS (VIX 23%>MA, VX>spot)
        ("Deep backwardation",  FakeSnap(40.0, 36.0, 130.0, 25.0)),  # → BACKWARDATION
    ]

    print("\nRegime Classifier — Self-test")
    print("=" * 70)
    for label, snap in cases:
        # Feed the same snap 3 times to satisfy hysteresis before reading
        for _ in range(3):
            regime, mult = clf.classify(snap)
        print(f"  {label:<28} -> {regime.value:<16} BB_STD={mult:.1f}  [{clf.describe(regime)}]")
    print()
