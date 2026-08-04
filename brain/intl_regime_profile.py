"""
Athena International Regime Profile
===================================
Shared schema between `international_regime_tracker.py` (writer/broadcaster)
and the active brain (consumer).  Both sides import from this file so the
JSON / UDP wire format never drifts.

Wire format
-----------
The tracker pushes one of these payloads on every regime change (and as a
heartbeat every PROFILE_HEARTBEAT_SEC seconds) over UDP to PROFILE_UDP_PORT,
and *also* writes the same JSON to PROFILE_MIRROR_PATH atomically.

Packet layout (UTF-8 JSON, single datagram, < 1400 bytes):

    {
      "v":   1,                       # schema version
      "seq": 42,                      # monotonic sequence number
      "ts":  1716737420.918,          # tracker epoch seconds
      "regime": "GLOBAL_RISK_ON",
      "regime_label": "Synchronized global bid, USD soft, credit tight",
      "evidence": {                   # raw cross-asset reads, for audit
          "efa_ret_5d":  0.012,
          "eem_ret_5d":  0.018,
          "uup_ret_5d": -0.004,
          "gld_ret_5d":  0.001,
          "hyg_ret_5d":  0.003,
          "tlt_ret_5d": -0.002,
          "z_score_dispersion": 0.41
      },
      "profile": { ...TradingProfile fields... }
    }

The brain is free to ignore any field it doesn't recognise — every consumer
should defensively pull keys with .get() and fall back to its hard-coded
defaults if a key is missing.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field, asdict
from enum import Enum
from pathlib import Path
from typing import Any, Optional


# ── Wire constants (override via env vars in production) ─────────────────────

# UDP port the tracker pushes to / the brain listens on.
# Chosen to be above the brain's outgoing port (25005 → Rust executor) and
# unlikely to collide with anything else on the same host.
PROFILE_UDP_HOST = os.getenv("ATHENA_INTL_UDP_HOST", "127.0.0.1")
PROFILE_UDP_PORT = int(os.getenv("ATHENA_INTL_UDP_PORT", "25010"))

# Heartbeat cadence — the tracker re-sends the current profile every N seconds
# even when nothing has changed, so the brain can detect a dead tracker (stale
# `ts`) and so a freshly-started brain learns the current regime within N sec.
PROFILE_HEARTBEAT_SEC = float(os.getenv("ATHENA_INTL_HEARTBEAT_SEC", "60"))

# JSON state-of-record on disk — written atomically on every change.  The
# brain reads this once at boot to recover the last-known regime before any
# UDP packets have arrived; the tracker also reads it on its own restart to
# resume sequence numbers.
PROFILE_MIRROR_PATH = Path(
    os.getenv(
        "ATHENA_INTL_PROFILE_PATH",
        str(Path(__file__).resolve().parent.parent / "intl_regime_profile.json"),
    )
)

# Schema version — bump on breaking changes.
PROFILE_SCHEMA_VERSION = 1


# ── International Regime taxonomy ────────────────────────────────────────────
#
# Layered on top of the local VIX-only RegimeClassifier.  These describe the
# *global cross-asset* tone — not just SPX volatility.  The brain combines
# both: VIX regime sets the BB band width, INTL regime gates the trade.
#
# Stress ordering (lowest → highest) is preserved in the rank() helper below.

class IntlRegime(Enum):
    GLOBAL_RISK_ON        = "GLOBAL_RISK_ON"        # synchronized bid, USD soft, credit tight
    US_LEADERSHIP         = "US_LEADERSHIP"         # SPX strong, intl lagging, DXY firm
    GLOBAL_DECOUPLE       = "GLOBAL_DECOUPLE"       # regional dispersion — one side stressed
    RECOVERY_RALLY        = "RECOVERY_RALLY"        # bouncing off a stress event
    USD_STRESS            = "USD_STRESS"            # DXY surging, EM bleeding, gold mixed
    FLIGHT_TO_QUALITY     = "FLIGHT_TO_QUALITY"     # bonds bid, equities offered, JPY/CHF up
    CORRELATION_BREAK     = "CORRELATION_BREAK"     # USD & equities positively correlated — dollar stops hedging
    GLOBAL_STRESS         = "GLOBAL_STRESS"         # synchronous selloff, V2X/VNKY spike
    UNKNOWN               = "UNKNOWN"               # not enough data yet


_STRESS_RANK: dict[IntlRegime, int] = {
    IntlRegime.UNKNOWN:           -1,
    IntlRegime.GLOBAL_RISK_ON:     0,
    IntlRegime.US_LEADERSHIP:      1,
    IntlRegime.RECOVERY_RALLY:     1,
    IntlRegime.GLOBAL_DECOUPLE:    2,
    IntlRegime.USD_STRESS:         3,
    IntlRegime.FLIGHT_TO_QUALITY:  4,
    IntlRegime.CORRELATION_BREAK:  4,
    IntlRegime.GLOBAL_STRESS:      5,
}


def rank(r: IntlRegime) -> int:
    """Stress ranking — higher = more stress.  Useful for hysteresis."""
    return _STRESS_RANK.get(r, -1)


_REGIME_LABELS: dict[IntlRegime, str] = {
    IntlRegime.GLOBAL_RISK_ON:    "Synchronized global bid, USD soft, credit tight",
    IntlRegime.US_LEADERSHIP:     "US outperforming, intl lagging, DXY firm",
    IntlRegime.GLOBAL_DECOUPLE:   "Regional dispersion — selectively stressed",
    IntlRegime.RECOVERY_RALLY:    "Bouncing off stress — credit tightening, EM firming",
    IntlRegime.USD_STRESS:        "DXY surging, EM bleeding, intl FX weak",
    IntlRegime.FLIGHT_TO_QUALITY: "Bonds bid, equities offered, JPY/CHF up, gold up",
    IntlRegime.CORRELATION_BREAK: "USD & equities correlating positively — dollar no longer hedging",
    IntlRegime.GLOBAL_STRESS:     "Synchronous global selloff, vol of vol spiking",
    IntlRegime.UNKNOWN:           "Warming up — insufficient data",
}


def describe(r: IntlRegime) -> str:
    return _REGIME_LABELS.get(r, r.value)


# ── Trading Profile dataclass ────────────────────────────────────────────────
#
# Every field is an explicit knob the brain consumes.  When the brain receives
# a new profile it should overlay these *on top of* its hard-coded defaults —
# i.e. the brain still ships sane fallbacks, the profile just nudges them.

@dataclass
class TradingProfile:
    # Band geometry — multiplies BB_STD_MULTIPLIER set by the local VIX
    # RegimeClassifier.  1.0 = leave the local classifier's choice alone.
    bb_std_multiplier_scale: float = 1.0

    # Position sizing.  Multiplies POSITION_CONTRACTS in the brain.  Floor at 0.
    position_size_mult: float = 1.0

    # Minimum |z-score| of VIX vs its rolling mean to trigger an entry.
    # Higher in stress, lower in calm.
    signal_threshold_z: float = 1.5

    # Cap on concurrently-open positions.
    max_concurrent: int = 1

    # Which sides are *allowed* to fire from the brain.  Empty list = trading
    # is gated off (kill switch combined with `enable_trading`).
    # Use ["CALL", "PUT"] (default), ["PUT"], ["CALL"], or [].
    allowed_sides: list[str] = field(default_factory=lambda: ["CALL", "PUT"])

    # Exit-band tolerance — exit when VIX returns to mean ± (this × stdev).
    # Tighter (smaller) in stress so we lock gains before the next leg.
    exit_band_tol: float = 1.0

    # Seconds between consecutive entries (cooldown).  Bigger in stress.
    cooldown_sec: int = 180

    # Minimum minutes the trend filter must observe before letting an entry
    # fire in a trending regime.
    trend_watch_min: int = 15

    # Hard kill switch — if False the brain MUST NOT submit live orders,
    # regardless of its own ENABLE_TRADING flag.  This is the international
    # tracker's veto channel.
    enable_trading: bool = True

    # Free-form notes the tracker can attach to the profile for the operator.
    note: str = ""

    # ── Serialization ─────────────────────────────────────────────────────
    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "TradingProfile":
        # Defensive — pull every key with a default so a forward-compatible
        # newer tracker never crashes an older brain.
        base = cls()
        return cls(
            bb_std_multiplier_scale = float(d.get("bb_std_multiplier_scale", base.bb_std_multiplier_scale)),
            position_size_mult      = float(d.get("position_size_mult",      base.position_size_mult)),
            signal_threshold_z      = float(d.get("signal_threshold_z",      base.signal_threshold_z)),
            max_concurrent          = int(  d.get("max_concurrent",          base.max_concurrent)),
            allowed_sides           = list( d.get("allowed_sides",           base.allowed_sides)),
            exit_band_tol           = float(d.get("exit_band_tol",           base.exit_band_tol)),
            cooldown_sec            = int(  d.get("cooldown_sec",            base.cooldown_sec)),
            trend_watch_min         = int(  d.get("trend_watch_min",         base.trend_watch_min)),
            enable_trading          = bool( d.get("enable_trading",          base.enable_trading)),
            note                    = str(  d.get("note",                    base.note)),
        )


# ── Default profile per regime ────────────────────────────────────────────────
#
# Tuned to be conservative on the stress side — when the international tape
# turns ugly, the brain should slow down, demand bigger z-scores, and shrink
# size before it gets caught in a trend.

DEFAULT_PROFILES: dict[IntlRegime, TradingProfile] = {
    IntlRegime.GLOBAL_RISK_ON: TradingProfile(
        bb_std_multiplier_scale = 1.00,
        position_size_mult      = 1.00,
        signal_threshold_z      = 1.30,
        max_concurrent          = 1,
        allowed_sides           = ["CALL", "PUT"],
        exit_band_tol           = 1.00,
        cooldown_sec            = 180,
        trend_watch_min         = 15,
        enable_trading          = True,
        note                    = "Mean-reversion most reliable — standard geometry.",
    ),
    IntlRegime.US_LEADERSHIP: TradingProfile(
        bb_std_multiplier_scale = 1.05,
        position_size_mult      = 0.85,
        signal_threshold_z      = 1.50,
        max_concurrent          = 1,
        allowed_sides           = ["CALL", "PUT"],
        exit_band_tol           = 0.90,
        cooldown_sec            = 240,
        trend_watch_min         = 20,
        enable_trading          = True,
        note                    = "US-only bull — intl divergence can shock; tighter exits.",
    ),
    IntlRegime.GLOBAL_DECOUPLE: TradingProfile(
        bb_std_multiplier_scale = 1.10,
        position_size_mult      = 0.75,
        signal_threshold_z      = 1.60,
        max_concurrent          = 1,
        allowed_sides           = ["CALL", "PUT"],
        exit_band_tol           = 0.85,
        cooldown_sec            = 300,
        trend_watch_min         = 25,
        enable_trading          = True,
        note                    = "Regional dispersion — fewer, higher-conviction entries.",
    ),
    IntlRegime.RECOVERY_RALLY: TradingProfile(
        bb_std_multiplier_scale = 1.00,
        position_size_mult      = 0.90,
        signal_threshold_z      = 1.40,
        max_concurrent          = 1,
        allowed_sides           = ["PUT"],          # fade VIX up-spikes, don't chase calls
        exit_band_tol           = 0.95,
        cooldown_sec            = 240,
        trend_watch_min         = 20,
        enable_trading          = True,
        note                    = "Recovering from stress — fade residual VIX spikes only.",
    ),
    IntlRegime.USD_STRESS: TradingProfile(
        bb_std_multiplier_scale = 1.15,
        position_size_mult      = 0.50,
        signal_threshold_z      = 1.80,
        max_concurrent          = 1,
        allowed_sides           = ["PUT"],          # USD spike usually = VIX up legs
        exit_band_tol           = 0.75,
        cooldown_sec            = 360,
        trend_watch_min         = 30,
        enable_trading          = True,
        note                    = "USD shock — keep size light, fade upside only.",
    ),
    IntlRegime.FLIGHT_TO_QUALITY: TradingProfile(
        bb_std_multiplier_scale = 1.25,
        position_size_mult      = 0.40,
        signal_threshold_z      = 2.00,
        max_concurrent          = 1,
        allowed_sides           = ["PUT"],
        exit_band_tol           = 0.65,
        cooldown_sec            = 480,
        trend_watch_min         = 35,
        enable_trading          = True,
        note                    = "Bonds bid / equities offered — trend persists; wait longer.",
    ),
    IntlRegime.CORRELATION_BREAK: TradingProfile(
        bb_std_multiplier_scale = 1.30,
        position_size_mult      = 0.00,
        signal_threshold_z      = 2.20,
        max_concurrent          = 1,
        allowed_sides           = [],               # freeze — the dollar hedge has failed
        exit_band_tol           = 0.60,
        cooldown_sec            = 600,
        trend_watch_min         = 40,
        enable_trading          = False,            # KILL SWITCH — USD/equity correlation flipped positive
        note                    = "USD & equities positively correlated — hedge failed, trading frozen.",
    ),
    IntlRegime.GLOBAL_STRESS: TradingProfile(
        bb_std_multiplier_scale = 1.40,
        position_size_mult      = 0.25,
        signal_threshold_z      = 2.30,
        max_concurrent          = 1,
        allowed_sides           = [],               # hard freeze — wait for term structure
        exit_band_tol           = 0.55,
        cooldown_sec            = 600,
        trend_watch_min         = 45,
        enable_trading          = False,            # KILL SWITCH ENGAGED
        note                    = "Synchronous global selloff — KILL SWITCH engaged.",
    ),
    IntlRegime.UNKNOWN: TradingProfile(
        # Safest possible default until data arrives.
        bb_std_multiplier_scale = 1.10,
        position_size_mult      = 0.50,
        signal_threshold_z      = 1.80,
        max_concurrent          = 1,
        allowed_sides           = [],
        exit_band_tol           = 0.80,
        cooldown_sec            = 300,
        trend_watch_min         = 25,
        enable_trading          = False,
        note                    = "Warming up — trading paused until tracker has data.",
    ),
}


def default_profile_for(regime: IntlRegime) -> TradingProfile:
    """Return a *copy* of the default profile for a given regime."""
    return TradingProfile.from_dict(DEFAULT_PROFILES[regime].to_dict())


# ── Packet builders / parsers ────────────────────────────────────────────────

def build_packet(
    *,
    regime: IntlRegime,
    profile: TradingProfile,
    evidence: dict[str, Any],
    seq: int,
    ts: float,
) -> bytes:
    payload = {
        "v":            PROFILE_SCHEMA_VERSION,
        "seq":          int(seq),
        "ts":           float(ts),
        "regime":       regime.value,
        "regime_label": describe(regime),
        "evidence":     evidence,
        "profile":      profile.to_dict(),
    }
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def parse_packet(buf: bytes) -> Optional[dict[str, Any]]:
    """Defensive — returns None if the buffer is malformed or wrong version."""
    try:
        d = json.loads(buf.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(d, dict):
        return None
    if int(d.get("v", 0)) != PROFILE_SCHEMA_VERSION:
        return None
    return d


def regime_from_payload(d: dict[str, Any]) -> IntlRegime:
    try:
        return IntlRegime(d.get("regime", "UNKNOWN"))
    except ValueError:
        return IntlRegime.UNKNOWN


def profile_from_payload(d: dict[str, Any]) -> TradingProfile:
    return TradingProfile.from_dict(d.get("profile", {}))


# ── JSON mirror — atomic read / write ────────────────────────────────────────

def write_mirror(payload_bytes: bytes, path: Path = PROFILE_MIRROR_PATH) -> None:
    """Atomic write — tmp file + rename — so a partial write can never be seen."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # tempfile in same dir → guaranteed same filesystem, so os.replace is atomic
    fd, tmp = tempfile.mkstemp(
        prefix=".intl_regime_", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload_bytes)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_mirror(path: Path = PROFILE_MIRROR_PATH) -> Optional[dict[str, Any]]:
    """Read the on-disk mirror.  Returns None if missing or malformed."""
    try:
        with open(path, "rb") as f:
            return parse_packet(f.read())
    except FileNotFoundError:
        return None
    except OSError:
        return None


# ── Self-test ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    # Round-trip every default profile through the wire format
    print("intl_regime_profile self-test")
    print("=" * 70)
    for reg, prof in DEFAULT_PROFILES.items():
        pkt = build_packet(
            regime=reg, profile=prof, evidence={"synthetic": True},
            seq=1, ts=0.0,
        )
        d = parse_packet(pkt)
        assert d is not None, f"parse failed for {reg}"
        assert regime_from_payload(d) == reg
        round_tripped = profile_from_payload(d)
        assert round_tripped.to_dict() == prof.to_dict(), f"round-trip mismatch on {reg}"
        sides = ",".join(prof.allowed_sides) or "—"
        enabled = "ON " if prof.enable_trading else "OFF"
        print(
            f"  {reg.value:<20} bb×{prof.bb_std_multiplier_scale:.2f} "
            f"sz×{prof.position_size_mult:.2f} z≥{prof.signal_threshold_z:.2f} "
            f"sides=[{sides:<9}] trade={enabled} | {prof.note}"
        )
    print("=" * 70)
    print(f"UDP target: {PROFILE_UDP_HOST}:{PROFILE_UDP_PORT}")
    print(f"Mirror:     {PROFILE_MIRROR_PATH}")
    print("OK")
