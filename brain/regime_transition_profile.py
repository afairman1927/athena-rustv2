"""
Athena Regime Transition Profile
=================================
Shared schema between regime_transition_detector.py (writer) and the active
brain (consumer).  Same wire-format pattern as intl_regime_profile.py.

UDP port 25011 / JSON mirror: regime_transition_forecast.json

Packet layout (UTF-8 JSON, single datagram, < 1400 bytes):

    {
      "v": 1,
      "seq": 17,
      "ts": 1718000000.0,
      "current_local": "RISK_OFF",
      "current_intl":  "US_LEADERSHIP",
      "candidate_local": "STRESS",
      "candidate_intl":  "USD_STRESS",
      "probability":  0.72,
      "confidence":   0.88,
      "eta_minutes":  12.5,
      "leading_signals": {
          "vix_accel":          0.063,
          "vvix_ratio_slope":   0.018,
          "contango_rate":     -0.082,
          "credit_stress_slope": -0.00031,
          "usd_accel":          0.00042,
          "corr_surge":         0.0,
          "direction":          "up"
      },
      "pre_adjusted_profile": { ...TradingProfile fields... }
    }

The brain applies pre_adjusted_profile when probability >= APPLY_THRESHOLD.
Below that threshold the packet is informational only (logged, not acted on).
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from intl_regime_profile import TradingProfile

# ── Wire constants (override via env vars in production) ─────────────────────

TRANSITION_UDP_HOST = os.getenv("ATHENA_TRANS_UDP_HOST", "127.0.0.1")
TRANSITION_UDP_PORT = int(os.getenv("ATHENA_TRANS_UDP_PORT", "25011"))

TRANSITION_HEARTBEAT_SEC = float(os.getenv("ATHENA_TRANS_HEARTBEAT_SEC", "60"))

TRANSITION_MIRROR_PATH = Path(
    os.getenv(
        "ATHENA_TRANS_PROFILE_PATH",
        str(Path(__file__).resolve().parent.parent / "regime_transition_forecast.json"),
    )
)

SCHEMA_VERSION = 1

# Minimum probability to broadcast at all — below this the tape is quiet.
BROADCAST_THRESHOLD = 0.35

# Minimum probability for the brain to pre-stage its effective profile.
# 0.65 = "strong signal, act on it now, not after confirmation."
APPLY_THRESHOLD = float(os.getenv("ATHENA_TRANS_APPLY_THRESHOLD", "0.65"))


# ── TransitionForecast ────────────────────────────────────────────────────────

@dataclass
class TransitionForecast:
    current_local:       str    # RegimeState value, e.g. "RISK_OFF"
    current_intl:        str    # IntlRegime value, e.g. "US_LEADERSHIP"
    candidate_local:     str    # most likely next local regime, e.g. "STRESS"
    candidate_intl:      str    # most likely next intl regime
    probability:         float  # composite confidence [0, 1]
    confidence:          float  # data freshness/quality [0, 1]
    eta_minutes:         float  # estimated minutes until transition
    leading_signals:     dict   # per-signal breakdown
    pre_adjusted_profile: dict  # TradingProfile.to_dict() pre-staged for candidate
    seq: int
    ts:  float

    def to_dict(self) -> dict[str, Any]:
        return {
            "v":                    SCHEMA_VERSION,
            "seq":                  self.seq,
            "ts":                   self.ts,
            "current_local":        self.current_local,
            "current_intl":         self.current_intl,
            "candidate_local":      self.candidate_local,
            "candidate_intl":       self.candidate_intl,
            "probability":          round(self.probability, 4),
            "confidence":           round(self.confidence, 4),
            "eta_minutes":          round(self.eta_minutes, 1),
            "leading_signals":      {k: (round(v, 6) if isinstance(v, float) else v)
                                     for k, v in self.leading_signals.items()},
            "pre_adjusted_profile": self.pre_adjusted_profile,
        }


def build_forecast_packet(forecast: TransitionForecast) -> bytes:
    return json.dumps(forecast.to_dict(), separators=(",", ":")).encode("utf-8")


def parse_forecast_packet(buf: bytes) -> Optional[dict[str, Any]]:
    try:
        d = json.loads(buf.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(d, dict):
        return None
    if int(d.get("v", 0)) != SCHEMA_VERSION:
        return None
    return d


def forecast_from_payload(d: dict[str, Any]) -> TransitionForecast:
    return TransitionForecast(
        current_local        = str(d.get("current_local",        "RISK_ON")),
        current_intl         = str(d.get("current_intl",         "UNKNOWN")),
        candidate_local      = str(d.get("candidate_local",      "RISK_ON")),
        candidate_intl       = str(d.get("candidate_intl",       "UNKNOWN")),
        probability          = float(d.get("probability",  0.0)),
        confidence           = float(d.get("confidence",   0.0)),
        eta_minutes          = float(d.get("eta_minutes",  60.0)),
        leading_signals      = dict(d.get("leading_signals",      {})),
        pre_adjusted_profile = dict(d.get("pre_adjusted_profile", {})),
        seq                  = int(d.get("seq", -1)),
        ts                   = float(d.get("ts", 0.0)),
    )


# ── Atomic mirror read/write (same pattern as intl_regime_profile) ────────────

def write_forecast_mirror(pkt: bytes, path: Path = TRANSITION_MIRROR_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        prefix=".regime_trans_", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(pkt)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_forecast_mirror(path: Path = TRANSITION_MIRROR_PATH) -> Optional[dict[str, Any]]:
    try:
        with open(path, "rb") as f:
            return parse_forecast_packet(f.read())
    except (FileNotFoundError, OSError):
        return None


# ── Self-test ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    from intl_regime_profile import TradingProfile, default_profile_for, IntlRegime

    print("regime_transition_profile self-test")
    print("=" * 60)
    prof = default_profile_for(IntlRegime.USD_STRESS)
    fc = TransitionForecast(
        current_local="RISK_OFF",  current_intl="US_LEADERSHIP",
        candidate_local="STRESS",  candidate_intl="USD_STRESS",
        probability=0.72, confidence=0.88, eta_minutes=12.5,
        leading_signals={"vix_accel": 0.063, "direction": "up"},
        pre_adjusted_profile=prof.to_dict(),
        seq=1, ts=0.0,
    )
    pkt = build_forecast_packet(fc)
    d   = parse_forecast_packet(pkt)
    assert d is not None
    fc2 = forecast_from_payload(d)
    assert fc2.probability == fc.probability
    assert fc2.candidate_local == fc.candidate_local
    print(f"  Round-trip OK  candidate={fc2.candidate_local}  p={fc2.probability:.0%}")
    print(f"  UDP target: {TRANSITION_UDP_HOST}:{TRANSITION_UDP_PORT}")
    print(f"  Mirror:     {TRANSITION_MIRROR_PATH}")
    print("  APPLY_THRESHOLD:", APPLY_THRESHOLD)
    print("OK")
