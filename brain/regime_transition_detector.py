"""
Athena Regime Transition Detector
==================================
Background daemon that watches the active brain's state files and the
international regime evidence to detect early-warning signals that a
regime transition is FORMING -- before the classifier has confirmed it.

Unlike the regime_classifier and international_regime_tracker this module
does NOT connect to IB.  It reads two state files:
  - _vix_brain_state.json     (written every 30s by vix_mean_revert_brain.py)
  - intl_regime_profile.json  (written by international_regime_tracker.py)

It publishes a TransitionForecast on UDP port 25011 + JSON mirror
(regime_transition_forecast.json) which the brain consumes as a 4th
config layer, pre-staging its TradingProfile for the incoming regime.

Running:
    python -m brain.regime_transition_detector
    python -m brain.regime_transition_detector --dry-run   # synthetic walk
    python -m brain.regime_transition_detector --self-test # scenario tests

Env overrides:
    ATHENA_TRANS_UDP_HOST/_PORT    (defaults: 127.0.0.1:25011)
    ATHENA_TRANS_HEARTBEAT_SEC     (default: 60)
    ATHENA_TRANS_APPLY_THRESHOLD   (default: 0.65)
    ATHENA_TRANS_REFRESH_SEC       (default: 5)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import socket
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from regime_classifier import RegimeState
from intl_regime_profile import (
    IntlRegime,
    TradingProfile,
    default_profile_for,
    rank as intl_rank,
)
from regime_transition_profile import (
    APPLY_THRESHOLD,
    BROADCAST_THRESHOLD,
    TRANSITION_HEARTBEAT_SEC,
    TRANSITION_MIRROR_PATH,
    TRANSITION_UDP_HOST,
    TRANSITION_UDP_PORT,
    TransitionForecast,
    build_forecast_packet,
    read_forecast_mirror,
    write_forecast_mirror,
)

ET = ZoneInfo("America/New_York")

REFRESH_SEC   = float(os.getenv("ATHENA_TRANS_REFRESH_SEC", "5"))
HISTORY_LEN   = 20   # brain_state reads kept for velocity (~100s at 5s cadence)
INTL_HIST_LEN = 10   # intl evidence reads kept for cross-asset velocity (~50s)

_LOCAL_STRESS_RANK: dict[RegimeState, int] = {
    RegimeState.RISK_ON:       0,
    RegimeState.RISK_OFF:      1,
    RegimeState.STRESS:        2,
    RegimeState.BACKWARDATION: 3,
}


# ── State snapshot dataclasses ───────────────────────────────────────────────

@dataclass
class BrainSnap:
    ts:          float = 0.0
    vix:         float = 0.0
    vix_mean:    float = 0.0
    vvix:        float = 0.0
    contango:    float = 0.0
    slope:       float = 0.0   # vix_slope already computed by brain (1st derivative)
    vix_stdev:   float = 0.0
    z_score:     float = 0.0
    regime:      str   = "RISK_ON"
    intl_regime: str   = "UNKNOWN"
    buffer_fill: int   = 0


@dataclass
class IntlSnap:
    ts:         float = 0.0
    regime:     str   = "UNKNOWN"
    efa_ret:    float = 0.0
    eem_ret:    float = 0.0
    uup_ret:    float = 0.0
    uup_z:      float = 0.0
    fxy_ret:    float = 0.0
    tlt_ret:    float = 0.0
    hyg_ret:    float = 0.0
    emb_ret:    float = 0.0
    dispersion: float = 0.0


def _read_brain_state(root: Path) -> Optional[BrainSnap]:
    try:
        with open(root / "_vix_brain_state.json") as f:
            d = json.load(f)
        return BrainSnap(
            ts          = float(d.get("ts",         0)),
            vix         = float(d.get("vix",        0)),
            vix_mean    = float(d.get("vix_mean",   0)),
            vvix        = float(d.get("vvix",       0)),
            contango    = float(d.get("contango",   0)),
            slope       = float(d.get("slope",      0)),
            vix_stdev   = float(d.get("vix_stdev",  0)),
            z_score     = float(d.get("z_score",    0)),
            regime      = str(d.get("regime",       "RISK_ON")),
            intl_regime = str(d.get("intl_regime",  "UNKNOWN")),
            buffer_fill = int(d.get("buffer_fill",  0)),
        )
    except Exception:
        return None


def _read_intl_evidence(root: Path) -> Optional[IntlSnap]:
    try:
        with open(root / "intl_regime_profile.json") as f:
            d = json.load(f)
        ev = d.get("evidence", {})
        return IntlSnap(
            ts         = float(d.get("ts", 0)),
            regime     = str(d.get("regime", "UNKNOWN")),
            efa_ret    = float(ev.get("efa_ret_n", 0)),
            eem_ret    = float(ev.get("eem_ret_n", 0)),
            uup_ret    = float(ev.get("uup_ret_n", 0)),
            uup_z      = float(ev.get("uup_z",     0)),
            fxy_ret    = float(ev.get("fxy_ret_n", 0)),
            tlt_ret    = float(ev.get("tlt_ret_n", 0)),
            hyg_ret    = float(ev.get("hyg_ret_n", 0)),
            emb_ret    = float(ev.get("emb_ret_n", 0)),
            dispersion = float(ev.get("dispersion", 0)),
        )
    except Exception:
        return None


# ── Velocity computation ─────────────────────────────────────────────────────

@dataclass
class VelocityReading:
    # VIX complex
    vix_accel:           float = 0.0   # change in vix_slope over window (2nd derivative proxy)
    vvix_ratio_slope:    float = 0.0   # d(VVIX/VIX)/dt per sample
    contango_rate:       float = 0.0   # d(contango)/dt per sample
    vix_stdev_slope:     float = 0.0   # is local vol-of-vol increasing?

    # Cross-asset velocities
    credit_stress_slope: float = 0.0   # d(-HYG + TLT)/dt -- rising = FtQ forming
    usd_accel:           float = 0.0   # 2nd derivative of UUP return
    corr_surge:          float = 0.0   # equity return convergence metric

    # Data quality
    brain_age_sec: float = 999.0
    intl_age_sec:  float = 999.0
    confidence:    float = 0.0
    brain_fill:    int   = 0


class VelocityEngine:
    def __init__(self) -> None:
        self._brain_hist: deque[BrainSnap] = deque(maxlen=HISTORY_LEN)
        self._intl_hist:  deque[IntlSnap]  = deque(maxlen=INTL_HIST_LEN)

    def push(self, brain: Optional[BrainSnap], intl: Optional[IntlSnap]) -> None:
        if brain is not None:
            self._brain_hist.append(brain)
        if intl is not None:
            self._intl_hist.append(intl)

    def compute(self) -> VelocityReading:
        v = VelocityReading()
        now = time.time()

        if not self._brain_hist:
            return v

        latest = self._brain_hist[-1]
        v.brain_age_sec = now - latest.ts
        v.brain_fill    = latest.buffer_fill

        # VIX acceleration: change in pre-computed slope over 5 samples
        if len(self._brain_hist) >= 6:
            slopes = [s.slope for s in self._brain_hist]
            v.vix_accel = (slopes[-1] - slopes[-5]) / 5.0

        # VVIX/VIX ratio slope over 4 samples
        if len(self._brain_hist) >= 4:
            ratios = [
                (s.vvix / s.vix) if s.vix > 0 else 0.0
                for s in self._brain_hist
            ]
            v.vvix_ratio_slope = (ratios[-1] - ratios[-4]) / 4.0

        # Contango rate of change over 4 samples
        if len(self._brain_hist) >= 4:
            contangos = [s.contango for s in self._brain_hist]
            v.contango_rate = (contangos[-1] - contangos[-4]) / 4.0

        # VIX stdev slope (local vol-of-vol increasing?)
        if len(self._brain_hist) >= 4:
            stdevs = [s.vix_stdev for s in self._brain_hist]
            v.vix_stdev_slope = (stdevs[-1] - stdevs[-4]) / 4.0

        # Cross-asset: need intl history
        if self._intl_hist:
            v.intl_age_sec = now - self._intl_hist[-1].ts

        if len(self._intl_hist) >= 3:
            # Credit stress: -HYG + TLT rising = flight-to-quality forming
            credit = [(-s.hyg_ret + s.tlt_ret) for s in self._intl_hist]
            v.credit_stress_slope = (credit[-1] - credit[-3]) / 3.0

            # USD 2nd derivative
            usd = [s.uup_ret for s in self._intl_hist]
            usd_vel = [(usd[i] - usd[i-1]) for i in range(1, len(usd))]
            if len(usd_vel) >= 2:
                v.usd_accel = usd_vel[-1] - usd_vel[-2]

            # Equity correlation surge: dispersion shrinking while equities declining
            disps   = [s.dispersion for s in self._intl_hist]
            eq_rets = [min(s.efa_ret, s.eem_ret) for s in self._intl_hist]
            disp_rate = (disps[-1] - disps[-3]) / 3.0
            avg_eq    = sum(eq_rets) / len(eq_rets)
            if disp_rate < 0 and avg_eq < 0:
                v.corr_surge = abs(disp_rate) * abs(avg_eq) * 1000.0
            else:
                v.corr_surge = 0.0

        # Confidence: data freshness + buffer warmup
        conf = 0.0
        if   v.brain_age_sec < 60:  conf += 0.50
        elif v.brain_age_sec < 120: conf += 0.25
        if   v.intl_age_sec  < 180: conf += 0.25
        elif v.intl_age_sec  < 360: conf += 0.10
        if   v.brain_fill >= 20:    conf += 0.25
        elif v.brain_fill >= 10:    conf += 0.12
        v.confidence = min(conf, 1.0)

        return v


# ── Transition scorer ────────────────────────────────────────────────────────

class TransitionScorer:
    """Maps velocity signals to (candidate_local, candidate_intl, probability, eta)."""

    # Escalation thresholds
    VIX_ACCEL_MILD    = 0.015
    VIX_ACCEL_STRONG  = 0.045
    VVIX_RATIO_MILD   = 0.008
    VVIX_RATIO_STRONG = 0.020
    CONTANGO_SLOW     = -0.04
    CONTANGO_FAST     = -0.10
    CREDIT_MILD       = 0.0003
    CREDIT_STRONG     = 0.0008
    USD_ACCEL_MILD    = 0.00010
    USD_ACCEL_STRONG  = 0.00025
    CORR_SURGE_THRESH = 0.15
    DECEL_THRESHOLD   = -0.010

    def score(
        self,
        vel:            VelocityReading,
        current_local:  str,
        current_intl:   str,
        brain_snap:     BrainSnap,
    ) -> dict:
        try:
            cur_local = RegimeState(current_local)
        except ValueError:
            cur_local = RegimeState.RISK_ON
        try:
            cur_intl = IntlRegime(current_intl)
        except ValueError:
            cur_intl = IntlRegime.UNKNOWN

        now_et = datetime.now(ET)
        esc_mult, deesc_mult = self._session_prior(now_et)

        esc_prob,   esc_cand   = self._score_local_escalation(vel, cur_local)
        deesc_prob, deesc_cand = self._score_local_deescalation(vel, cur_local)

        esc_prob_adj   = min(esc_prob   * esc_mult,   1.0)
        deesc_prob_adj = min(deesc_prob * deesc_mult, 1.0)

        if esc_prob_adj >= deesc_prob_adj:
            probability    = esc_prob_adj
            candidate_local = esc_cand
            direction       = "up"
        else:
            probability    = deesc_prob_adj
            candidate_local = deesc_cand
            direction       = "down"

        if probability < 0.15:
            probability     = 0.0
            candidate_local = cur_local
            candidate_intl  = cur_intl
        else:
            candidate_intl = self._score_intl_transition(vel, cur_intl, esc_prob_adj)

        pre_profile = self._build_pre_profile(
            probability, candidate_local, candidate_intl, cur_intl
        )

        eta = self._estimate_eta(vel, cur_local, candidate_local, brain_snap)

        return {
            "candidate_local":      candidate_local.value,
            "candidate_intl":       candidate_intl.value,
            "probability":          round(probability, 4),
            "eta_minutes":          round(eta, 1),
            "leading_signals": {
                "vix_accel":          round(vel.vix_accel, 5),
                "vvix_ratio_slope":   round(vel.vvix_ratio_slope, 5),
                "contango_rate":      round(vel.contango_rate, 4),
                "vix_stdev_slope":    round(vel.vix_stdev_slope, 5),
                "credit_stress_slope": round(vel.credit_stress_slope, 6),
                "usd_accel":          round(vel.usd_accel, 7),
                "corr_surge":         round(vel.corr_surge, 5),
                "esc_score_raw":      round(esc_prob, 3),
                "deesc_score_raw":    round(deesc_prob, 3),
                "session_esc_mult":   round(esc_mult, 2),
                "direction":          direction,
            },
            "pre_adjusted_profile": pre_profile.to_dict(),
        }

    def _score_local_escalation(
        self, vel: VelocityReading, cur: RegimeState
    ) -> tuple[float, RegimeState]:
        cur_rank = _LOCAL_STRESS_RANK.get(cur, 0)
        if cur_rank >= 3:
            return 0.0, cur

        next_regime = next(
            r for r, rk in _LOCAL_STRESS_RANK.items() if rk == cur_rank + 1
        )
        score = 0.0

        if cur == RegimeState.RISK_ON:
            if vel.vix_accel > self.VIX_ACCEL_MILD:     score += 0.30
            if vel.vix_accel > self.VIX_ACCEL_STRONG:   score += 0.20
            if vel.vvix_ratio_slope > self.VVIX_RATIO_MILD:   score += 0.20
            if vel.vvix_ratio_slope > self.VVIX_RATIO_STRONG: score += 0.10
            if vel.contango_rate < self.CONTANGO_SLOW:   score += 0.20

        elif cur == RegimeState.RISK_OFF:
            if vel.vix_accel > self.VIX_ACCEL_STRONG:         score += 0.30
            if vel.vix_stdev_slope > 0.003:                    score += 0.15
            if vel.vvix_ratio_slope > self.VVIX_RATIO_STRONG:  score += 0.25
            if vel.contango_rate < self.CONTANGO_FAST:         score += 0.20
            if vel.credit_stress_slope > self.CREDIT_MILD:     score += 0.10

        elif cur == RegimeState.STRESS:
            if vel.contango_rate < self.CONTANGO_FAST:         score += 0.40
            if vel.vix_accel > self.VIX_ACCEL_STRONG:         score += 0.30
            if vel.credit_stress_slope > self.CREDIT_STRONG:   score += 0.20
            if vel.corr_surge > self.CORR_SURGE_THRESH:        score += 0.10

        return min(score, 1.0), next_regime

    def _score_local_deescalation(
        self, vel: VelocityReading, cur: RegimeState
    ) -> tuple[float, RegimeState]:
        cur_rank = _LOCAL_STRESS_RANK.get(cur, 0)
        if cur_rank <= 0:
            return 0.0, cur

        prev_regime = next(
            r for r, rk in _LOCAL_STRESS_RANK.items() if rk == cur_rank - 1
        )
        score = 0.0

        if cur in (RegimeState.BACKWARDATION, RegimeState.STRESS):
            if vel.vix_accel < self.DECEL_THRESHOLD:              score += 0.35
            if vel.contango_rate > abs(self.CONTANGO_SLOW):       score += 0.30
            if vel.vvix_ratio_slope < -self.VVIX_RATIO_MILD:      score += 0.20
            if vel.credit_stress_slope < -self.CREDIT_MILD:       score += 0.15

        elif cur == RegimeState.RISK_OFF:
            if vel.vix_accel < -0.008:                            score += 0.40
            if vel.contango_rate > 0.02:                          score += 0.35
            if vel.vvix_ratio_slope < -0.005:                     score += 0.25

        return min(score, 1.0), prev_regime

    def _score_intl_transition(
        self, vel: VelocityReading, cur_intl: IntlRegime, esc_score: float
    ) -> IntlRegime:
        if esc_score < 0.30:
            return cur_intl
        cur_rank = intl_rank(cur_intl)

        if vel.usd_accel > self.USD_ACCEL_STRONG:
            return IntlRegime.USD_STRESS
        if vel.credit_stress_slope > self.CREDIT_STRONG and cur_rank < 4:
            return IntlRegime.FLIGHT_TO_QUALITY
        if vel.corr_surge > self.CORR_SURGE_THRESH and vel.credit_stress_slope > self.CREDIT_MILD:
            return IntlRegime.GLOBAL_STRESS
        if esc_score > 0.60 and cur_rank < 2:
            return IntlRegime.US_LEADERSHIP

        return cur_intl

    def _build_pre_profile(
        self,
        probability:    float,
        cand_local:     RegimeState,
        cand_intl:      IntlRegime,
        cur_intl:       IntlRegime,
    ) -> TradingProfile:
        if probability < APPLY_THRESHOLD:
            return default_profile_for(cur_intl)

        # alpha: 0.0 at APPLY_THRESHOLD, 1.0 at full probability
        alpha     = min((probability - APPLY_THRESHOLD) / (1.0 - APPLY_THRESHOLD), 1.0)
        cur_prof  = default_profile_for(cur_intl)
        cand_prof = default_profile_for(cand_intl)
        local_stress = _LOCAL_STRESS_RANK.get(cand_local, 0)

        def lerp(a: float, b: float) -> float:
            return a + alpha * (b - a)

        return TradingProfile(
            bb_std_multiplier_scale = lerp(cur_prof.bb_std_multiplier_scale,
                                           cand_prof.bb_std_multiplier_scale),
            position_size_mult      = lerp(cur_prof.position_size_mult,
                                           cand_prof.position_size_mult),
            signal_threshold_z      = lerp(cur_prof.signal_threshold_z,
                                           cand_prof.signal_threshold_z),
            max_concurrent          = (min(cur_prof.max_concurrent, cand_prof.max_concurrent)
                                       if local_stress > 1 else cur_prof.max_concurrent),
            allowed_sides           = (cand_prof.allowed_sides if alpha > 0.85
                                       else cur_prof.allowed_sides),
            exit_band_tol           = lerp(cur_prof.exit_band_tol, cand_prof.exit_band_tol),
            cooldown_sec            = int(lerp(cur_prof.cooldown_sec, cand_prof.cooldown_sec)),
            trend_watch_min         = int(lerp(cur_prof.trend_watch_min,
                                               cand_prof.trend_watch_min)),
            # Hard kill switch: if candidate kills trading, propagate immediately
            enable_trading          = (cand_prof.enable_trading
                                       if not cand_prof.enable_trading
                                       else cur_prof.enable_trading),
            note = (f"[PRE-STAGE p={probability:.0%} a={alpha:.0%}]"
                    f" forming {cand_intl.value}"),
        )

    def _estimate_eta(
        self, vel: VelocityReading, cur: RegimeState,
        cand: RegimeState, snap: BrainSnap,
    ) -> float:
        if cur == cand:
            return 60.0
        cur_rank  = _LOCAL_STRESS_RANK.get(cur,  0)
        cand_rank = _LOCAL_STRESS_RANK.get(cand, 0)

        if cand_rank > cur_rank:  # escalation
            if vel.vix_accel > 0.001 and snap.vix > 0 and snap.vix_mean > 0:
                mult_targets = {
                    RegimeState.RISK_OFF:      1.05,
                    RegimeState.STRESS:        1.20,
                    RegimeState.BACKWARDATION: 1.35,
                }
                target = snap.vix_mean * mult_targets.get(cand, 1.10)
                distance = max(target - snap.vix, 0.0)
                samples  = distance / vel.vix_accel
                return round(samples * REFRESH_SEC / 60.0, 1)

        elif cand_rank < cur_rank:  # de-escalation
            decel = -vel.vix_accel
            if decel > 0.001 and snap.vix > 0 and snap.vix_mean > 0:
                target   = snap.vix_mean * 1.05
                distance = max(snap.vix - target, 0.0)
                samples  = distance / decel
                return round(samples * REFRESH_SEC / 60.0, 1)

        return 30.0

    def _session_prior(self, now_et: datetime) -> tuple[float, float]:
        tod = now_et.hour * 60 + now_et.minute
        if 9*60+30 <= tod < 10*60:
            return 1.30, 0.70   # Open: bias toward escalation
        elif 10*60 <= tod < 11*60+30:
            return 1.00, 1.00   # Mid-morning: neutral
        elif 11*60+30 <= tod < 13*60+30:
            return 0.75, 1.20   # Lunch: bias toward de-escalation
        elif 13*60+30 <= tod < 15*60:
            return 1.10, 0.90   # Afternoon: slight escalation bias
        elif 15*60 <= tod < 16*60+15:
            return 1.20, 0.80   # Close window: escalation more common
        else:
            return 0.80, 1.10   # Extended hours / overnight: quiet


# ── Main detector daemon ─────────────────────────────────────────────────────

class RegimeTransitionDetector:
    def __init__(self, *, dry_run: bool = False) -> None:
        self.dry_run = dry_run
        self.engine  = VelocityEngine()
        self.scorer  = TransitionScorer()
        self.seq     = self._resume_seq()

        self.current_forecast: Optional[TransitionForecast] = None
        self._last_broadcast_ts:  float = 0.0
        self._last_log_prob:      float = -1.0

        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.setblocking(False)

        self._root = Path(__file__).resolve().parent.parent

    def _resume_seq(self) -> int:
        d = read_forecast_mirror()
        if d and "seq" in d:
            try:
                return int(d["seq"]) + 1
            except (TypeError, ValueError):
                pass
        return 1

    def _synthetic_push(self) -> None:
        t     = time.time()
        phase = (t % 600) / 600.0  # 10-minute oscillation
        vix   = 18.0 + 8.0 * math.sin(phase * 2 * math.pi)
        vix_slope = 0.05 * math.cos(phase * 2 * math.pi)
        self.engine.push(
            BrainSnap(
                ts          = t,
                vix         = vix,
                vix_mean    = 18.0,
                vvix        = 80.0 + 20.0 * phase,
                contango    = 2.0 - 4.0 * phase,
                slope       = vix_slope,
                vix_stdev   = 1.5 + 0.5 * phase,
                z_score     = 1.2 * math.sin(phase * 2 * math.pi),
                regime      = "RISK_OFF" if vix > 20 else "RISK_ON",
                intl_regime = "US_LEADERSHIP",
                buffer_fill = 20,
            ),
            IntlSnap(
                ts         = t,
                regime     = "US_LEADERSHIP",
                efa_ret    = -0.003 * phase,
                eem_ret    = -0.005 * phase,
                uup_ret    =  0.003 * phase,
                uup_z      =  1.2  * phase,
                fxy_ret    = -0.002 * phase,
                tlt_ret    =  0.004 * phase,
                hyg_ret    = -0.002 * phase,
                emb_ret    = -0.003 * phase,
                dispersion = max(0.015 - 0.010 * phase, 0.0),
            ),
        )

    def _broadcast(self, forecast: TransitionForecast) -> None:
        pkt = build_forecast_packet(forecast)
        try:
            self.udp.sendto(pkt, (TRANSITION_UDP_HOST, TRANSITION_UDP_PORT))
        except OSError as e:
            logging.warning("[TRANS] UDP send failed: %s", e)
        try:
            write_forecast_mirror(pkt)
        except OSError as e:
            logging.warning("[TRANS] mirror write failed: %s", e)
        self._last_broadcast_ts = time.time()
        self.seq += 1
        self.current_forecast = forecast

    async def run(self) -> None:
        logging.info(
            "[TRANS] detector live -- refresh=%.1fs, UDP %s:%d, mirror=%s",
            REFRESH_SEC, TRANSITION_UDP_HOST, TRANSITION_UDP_PORT, TRANSITION_MIRROR_PATH,
        )
        try:
            while True:
                if self.dry_run:
                    self._synthetic_push()
                else:
                    brain = _read_brain_state(self._root)
                    intl  = _read_intl_evidence(self._root)
                    self.engine.push(brain, intl)

                vel = self.engine.compute()

                if vel.confidence < 0.25 or not self.engine._brain_hist:
                    await asyncio.sleep(REFRESH_SEC)
                    continue

                latest = self.engine._brain_hist[-1]
                scored = self.scorer.score(vel, latest.regime, latest.intl_regime, latest)
                probability = scored["probability"]

                now           = time.time()
                heartbeat_due = (now - self._last_broadcast_ts) >= TRANSITION_HEARTBEAT_SEC
                prev_cand     = (self.current_forecast.candidate_local
                                 if self.current_forecast else "")
                changed = (
                    self.current_forecast is None
                    or scored["candidate_local"] != prev_cand
                    or abs(probability - self.current_forecast.probability) > 0.08
                )

                should_broadcast = (
                    (probability >= BROADCAST_THRESHOLD or heartbeat_due)
                    and (changed or heartbeat_due)
                )

                if should_broadcast:
                    forecast = TransitionForecast(
                        current_local        = latest.regime,
                        current_intl         = latest.intl_regime,
                        candidate_local      = scored["candidate_local"],
                        candidate_intl       = scored["candidate_intl"],
                        probability          = probability,
                        confidence           = vel.confidence,
                        eta_minutes          = scored["eta_minutes"],
                        leading_signals      = scored["leading_signals"],
                        pre_adjusted_profile = scored["pre_adjusted_profile"],
                        seq                  = self.seq,
                        ts                   = now,
                    )
                    self._broadcast(forecast)

                    if abs(probability - self._last_log_prob) > 0.04 or probability >= APPLY_THRESHOLD:
                        direction = scored["leading_signals"].get("direction", "?")
                        arrow     = "UP" if direction == "up" else "DN"
                        apply_tag = " <-- BRAIN PRE-STAGES" if probability >= APPLY_THRESHOLD else ""
                        logging.info(
                            "[TRANS] %s-%s %.0f%% [conf=%.0f%%] eta=%.0fmin"
                            " -> %s | intl: %s%s",
                            latest.regime, arrow,
                            probability * 100, vel.confidence * 100,
                            scored["eta_minutes"],
                            scored["candidate_local"], scored["candidate_intl"],
                            apply_tag,
                        )
                        self._last_log_prob = probability

                await asyncio.sleep(REFRESH_SEC)
        finally:
            self.udp.close()


# ── Synthetic self-test ──────────────────────────────────────────────────────

def run_self_test() -> int:
    scorer = TransitionScorer()

    def _make_snaps(n: int, **overrides) -> list[BrainSnap]:
        snaps = []
        for i in range(n):
            s = BrainSnap(
                ts=time.time() - (n - i) * 5,
                vix=18.0, vix_mean=18.0, vvix=80.0,
                contango=2.0, slope=0.0,
                vix_stdev=1.0, z_score=0.0,
                regime="RISK_ON", intl_regime="GLOBAL_RISK_ON",
                buffer_fill=20,
            )
            for k, v in overrides.items():
                setattr(s, k, v(i) if callable(v) else v)
            snaps.append(s)
        return snaps

    scenarios = [
        ("Calm stable (no signal)",
         "RISK_ON", "GLOBAL_RISK_ON",
         _make_snaps(20),
         0.0),

        ("VIX accelerating toward RISK_OFF",
         "RISK_ON", "GLOBAL_RISK_ON",
         _make_snaps(20,
                     slope=lambda i: 0.002 * i,
                     vvix=lambda i: 80 + i * 1.5,
                     contango=lambda i: 2.0 - i * 0.08),
         0.30),

        ("VIX decelerating from STRESS",
         "STRESS", "GLOBAL_STRESS",
         _make_snaps(20,
                     vix=35.0, vix_mean=25.0,
                     slope=lambda i: 0.03 - 0.004 * i,
                     contango=lambda i: -3.0 + i * 0.12,
                     vvix=lambda i: 115 - i * 2),
         0.25),
    ]

    print("\nRegime Transition Detector -- self-test")
    print("=" * 75)
    all_ok = True
    for label, cur_l, cur_i, snaps, min_prob in scenarios:
        eng = VelocityEngine()
        for s in snaps:
            eng.push(s, None)
        vel    = eng.compute()
        result = scorer.score(vel, cur_l, cur_i, snaps[-1])
        prob   = result["probability"]
        passed = prob >= min_prob
        if not passed:
            all_ok = False
        tag = "OK  " if passed else "FAIL"
        print(f"  [{tag}] {label:<48}  p={prob:.2f} (need>={min_prob:.2f})"
              f"  -> {result['candidate_local']}")

    print("=" * 75)
    print("OK" if all_ok else "FAIL -- review thresholds")
    return 0 if all_ok else 1


# ── Entry point ──────────────────────────────────────────────────────────────

def _setup_logging() -> None:
    logging.basicConfig(
        level   = os.getenv("TRANS_LOG_LEVEL", "INFO"),
        format  = "%(asctime)s %(levelname)-7s %(message)s",
        datefmt = "%H:%M:%S",
    )


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Athena Regime Transition Detector")
    parser.add_argument("--dry-run",   action="store_true",
                        help="Synthetic price walk, no state files needed.")
    parser.add_argument("--self-test", action="store_true",
                        help="Run scenario tests and exit.")
    args = parser.parse_args(argv)
    _setup_logging()

    if args.self_test:
        return run_self_test()

    detector = RegimeTransitionDetector(dry_run=args.dry_run)
    try:
        asyncio.run(detector.run())
        return 0
    except KeyboardInterrupt:
        logging.info("[TRANS] interrupted -- exiting")
        return 0


if __name__ == "__main__":
    sys.exit(main())
