#!/usr/bin/env python3
"""
Athena Counterfactual Learner  (School/04 + School/14)
======================================================
Replays the PREVIOUS day and overnight sessions against the real tape and
answers: "what indicator settings would have worked better -- and which
would have been worse -- had we known earlier?" Then it proposes per-regime
profile changes, applied only through a DOUBLE GATE (see below).

Data sources (in priority order -- operator directive: minimize paid data)
--------------------------------------------------------------------------
1. School/tape/YYYY-MM-DD_{day,overnight}.jsonl  -- the tick-by-tick tape
   the brains actually saw last session (free, primary).
2. Salvaged _vix_bb_history.json                 -- legacy rolling buffer,
   fallback for the day session only (partial coverage).
3. Databento historical bars                     -- OPT-IN ONLY via
   ATHENA_CF_ALLOW_DATABENTO=1, and only when 1 and 2 are both empty.
   Reserved for gap backfill / historical-analog studies; never called
   by default so no surprise costs.

The sweep
---------
Grid over the brain's four signal knobs:
    bb_period    in {15, 20, 25}
    bb_std_mult  in {1.6, 1.8, 2.0, 2.2}
    min_zscore   in {1.2, 1.5, 1.8}
    cooldown_sec in {180, 300, 600}
= 108 combos, each replayed through the same mean-reversion shape the live
brain trades (fade |z| >= min_z beyond the band, exit on reversion to mean
or timeout/session end, cooldown between entries). P&L is measured in
direction-adjusted VIX points -- an intentionally premium-free proxy that
ranks combos fairly on identical tape.

Fitness (same family as athena_learn):  PF x sqrt(n) x win_rate x (1 + ret)

Results are keyed by (session, intl regime at entry) so each regime's
profile learns from its own hours of tape.

Pending-trade quarantine (operator directive 2026-07-06)
--------------------------------------------------------
Real trades that are planned to resolve in a LATER session (overnight holds,
later expiries -- see brain/trade_resolution.py) are listed in the report as
PENDING and are excluded from every comparison. A plan that hasn't reached
its horizon is never counted against a regime.

THE DOUBLE GATE (why this can't wreck a profile)
------------------------------------------------
A counterfactual proposal alone NEVER moves a live knob. It is applied only
when the realized-trade learner (athena_learn) most recently pushed the same
knob in the SAME DIRECTION. Otherwise it is recorded as CONFIRM-WAIT or
VETO in learned_counterfactual.json and nothing changes. On top of that:
LEARN_RATE 0.10 damping, hard clamps shared with athena_learn's guardrails,
and max ONE grid-step per knob per night.

Outputs
-------
* learned_counterfactual.json  -- full ranked results, proposals, gate
  decisions, pending-trade list. Audit trail with history.
* stdout report (appended to School/learn_history.log by the bats).
* Gated applies go into brain/learned_overrides.json exactly like
  athena_learn's own writes (same schema, rationale marked CF+REALIZED).

Usage
-----
    python -m brain.athena_learn_counterfactual                # both sessions, propose-only
    python -m brain.athena_learn_counterfactual --apply        # apply through double gate
    python -m brain.athena_learn_counterfactual --session day  # one session
    python -m brain.athena_learn_counterfactual --date 2026-07-03
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from session_tape import (  # noqa: E402
    ET, read_tape, latest_tape_date, salvage_legacy_history, prune_old_tapes,
)
from trade_resolution import split_trades, describe_pending  # noqa: E402

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
REPO_ROOT = _HERE.parent
OUT_FILE = Path(os.getenv(
    "ATHENA_CF_OUT", str(_HERE / "learned_counterfactual.json")))
OVERRIDES_FILE = Path(os.getenv(
    "ATHENA_LEARNED_OVERRIDES", str(_HERE / "learned_overrides.json")))
DAY_TRADES_FILE = Path(os.getenv(
    "ATHENA_TRADES_LOG", str(REPO_ROOT / "vix_trades.json")))
OVERNIGHT_TRADES_FILE = Path(os.getenv(
    "ATHENA_OVERNIGHT_TRADES_LOG", str(REPO_ROOT / "vix_overnight_trades.json")))

# Gentler than the realized learner (School/04): counterfactual is
# hypothetical, so it nudges, never yanks.
CF_LEARN_RATE = float(os.getenv("ATHENA_CF_LEARN_RATE", "0.10"))

# Minimum simulated trades for a combo's stats to count at all.
MIN_SIM_TRADES = int(os.getenv("ATHENA_CF_MIN_SIM_TRADES", "3"))

# Minimum tape samples per (session, regime) bucket to bother sweeping.
MIN_TAPE_SAMPLES = int(os.getenv("ATHENA_CF_MIN_TAPE_SAMPLES", "60"))

ALLOW_DATABENTO = os.getenv("ATHENA_CF_ALLOW_DATABENTO", "0") == "1"

GRID = {
    "bb_period":    [15, 20, 25],
    "bb_std_mult":  [1.6, 1.8, 2.0, 2.2],
    "min_zscore":   [1.2, 1.5, 1.8],
    "cooldown_sec": [180, 300, 600],
}

# Hard clamps -- keep in lockstep with athena_learn.GUARDRAILS where the
# knobs overlap; the rest mirror the intl-profile sane ranges.
CLAMPS = {
    "bb_std_mult":  {"min": 1.4, "max": 2.6},
    "min_zscore":   {"min": 1.0, "max": 2.2},
    "cooldown_sec": {"min": 120, "max": 900},
    "bb_period":    {"min": 10,  "max": 30},
}

# Simulated exit timeout (minutes) per session -- day exits are quick
# mean-reversion scalps; overnight rides toward the RTH-open gap exit.
SIM_TIMEOUT_MIN = {"day": 90, "overnight": 480}

# Which knobs are actually WIRED into a live consumer today.
#   bb_std_mult -> brain reads learned_bb_std_mult() from learned_overrides.
#   the rest    -> proposals only, recorded for the profile layer.
WIRED_KNOBS = {"bb_std_mult"}


def _log(msg: str) -> None:
    print(f"{datetime.now(ET).strftime('%Y-%m-%d %H:%M:%S')}  {msg}")


# ---------------------------------------------------------------------------
# Tape loading
# ---------------------------------------------------------------------------
def load_session_tape(session: str, date_key: Optional[str]) -> tuple[str, list[dict]]:
    """Return (date_key_used, samples). Applies the source priority order."""
    key = date_key or latest_tape_date(session)
    rows: list[dict] = []
    if key:
        rows = read_tape(session, key)
    if rows:
        return key, rows

    if session == "day":
        legacy = salvage_legacy_history()
        if legacy:
            key = key or datetime.fromtimestamp(
                legacy[-1]["ts"], ET).strftime("%Y-%m-%d")
            _log(f"[CF] {session}: no JSONL tape -- salvaged "
                 f"{len(legacy)} samples from legacy rolling buffer (partial day).")
            return key, legacy

    if ALLOW_DATABENTO:
        _log(f"[CF] {session}: no local tape for {key or 'latest'}; "
             f"ATHENA_CF_ALLOW_DATABENTO=1 set but the paid backfill hook is "
             f"intentionally not wired yet -- local tape accumulates for free "
             f"from tonight onward.")
    return key or "", []


def dominant_params(rows: list[dict]) -> dict[str, float]:
    """The params the brain actually ran with (mode over the tape)."""
    from collections import Counter

    def mode(k, default):
        vals = [r.get(k) for r in rows if r.get(k) is not None]
        return Counter(vals).most_common(1)[0][0] if vals else default

    return {
        "bb_period":    int(mode("bb_period", 20)),
        "bb_std_mult":  float(mode("bb_std_mult", 2.0)),
        "min_zscore":   float(mode("sig_z", 1.5) or 1.5),
        "cooldown_sec": int(mode("cooldown_sec", 300)),
    }


def split_by_regime(rows: list[dict]) -> dict[str, list[dict]]:
    from collections import defaultdict
    buckets: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        buckets[str(r.get("regime") or "UNKNOWN")].append(r)
    return dict(buckets)


# ---------------------------------------------------------------------------
# Replay engine
# ---------------------------------------------------------------------------
def replay(rows: list[dict], params: dict, session: str) -> dict[str, Any]:
    """Replay one parameter combo over one tape. Returns outcome stats.

    Mirrors the live brain's shape: fade a |z| >= min_zscore excursion
    beyond the band, exit on reversion to the rolling mean, timeout, or
    end of tape. Cooldown between entries. P&L in direction-adjusted VIX
    points (premium-free proxy; identical across combos so ranking is fair).
    """
    period = int(params["bb_period"])
    std_mult = float(params["bb_std_mult"])
    min_z = float(params["min_zscore"])
    cooldown = float(params["cooldown_sec"])
    timeout_sec = SIM_TIMEOUT_MIN[session] * 60.0

    window: list[float] = []
    pos: Optional[dict] = None
    last_exit_ts = 0.0
    trades: list[dict] = []

    for r in rows:
        vix = r.get("vix")
        ts = r.get("ts")
        if not isinstance(vix, (int, float)) or not isinstance(ts, (int, float)):
            continue
        window.append(float(vix))
        if len(window) > period:
            window.pop(0)
        if len(window) < period:
            continue
        mean = sum(window) / period
        var = sum((x - mean) ** 2 for x in window) / period
        std = math.sqrt(var)
        if std <= 1e-9:
            continue
        z = (vix - mean) / std

        if pos is not None:
            direction = pos["dir"]
            reverted = (vix <= mean) if direction < 0 else (vix >= mean)
            timed_out = (ts - pos["ts"]) >= timeout_sec
            if reverted or timed_out:
                # dir=-1 faded an up-spike (profit when VIX falls);
                # dir=+1 faded a down-spike (profit when VIX rises).
                pnl = (pos["vix"] - vix) if direction < 0 else (vix - pos["vix"])
                trades.append({
                    "entry_ts": pos["ts"], "exit_ts": ts,
                    "dir": direction, "pnl": round(pnl, 4),
                    "held_min": round((ts - pos["ts"]) / 60.0, 1),
                    "reason": "reversion" if reverted else "timeout",
                })
                pos = None
                last_exit_ts = ts
            continue

        beyond_band = abs(vix - mean) >= std_mult * std
        if abs(z) >= min_z and beyond_band and (ts - last_exit_ts) >= cooldown:
            pos = {"ts": ts, "vix": float(vix), "dir": -1 if z > 0 else +1}

    # Force-close at end of tape (session over = plan horizon reached in-sim).
    if pos is not None and rows:
        last = next((r for r in reversed(rows)
                     if isinstance(r.get("vix"), (int, float))), None)
        if last:
            vix = float(last["vix"])
            pnl = (pos["vix"] - vix) if pos["dir"] < 0 else (vix - pos["vix"])
            trades.append({
                "entry_ts": pos["ts"], "exit_ts": last.get("ts"),
                "dir": pos["dir"], "pnl": round(pnl, 4),
                "held_min": round(((last.get("ts") or pos["ts"]) - pos["ts"]) / 60.0, 1),
                "reason": "session_end",
            })

    pnls = [t["pnl"] for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_w, gross_l = sum(wins), abs(sum(losses))
    pf = (gross_w / gross_l) if gross_l > 0 else (999.0 if gross_w > 0 else 0.0)
    n = len(trades)
    win_rate = (len(wins) / n) if n else 0.0
    total = sum(pnls)
    fitness = 0.0
    if n >= MIN_SIM_TRADES:
        fitness = min(pf, 10.0) * math.sqrt(n) * win_rate * (1.0 + max(total, -0.99))
    return {
        "params": {k: params[k] for k in GRID},
        "trades": n, "win_rate": round(win_rate * 100, 1),
        "total_vixpts": round(total, 3),
        "profit_factor": round(min(pf, 999.0), 2),
        "fitness": round(fitness, 4),
    }


def sweep(rows: list[dict], session: str) -> list[dict]:
    """All grid combos, ranked best-first by fitness (ties: total pts)."""
    results = []
    for bp in GRID["bb_period"]:
        for bs in GRID["bb_std_mult"]:
            for mz in GRID["min_zscore"]:
                for cd in GRID["cooldown_sec"]:
                    results.append(replay(rows, {
                        "bb_period": bp, "bb_std_mult": bs,
                        "min_zscore": mz, "cooldown_sec": cd,
                    }, session))
    results.sort(key=lambda r: (r["fitness"], r["total_vixpts"]), reverse=True)
    return results


# ---------------------------------------------------------------------------
# Proposals + double gate
# ---------------------------------------------------------------------------
def _one_grid_step(knob: str, current: float, toward: float) -> float:
    """Never move more than one grid step per night (School/04)."""
    grid = sorted(GRID[knob])
    steps = [abs(grid[i + 1] - grid[i]) for i in range(len(grid) - 1)]
    max_step = min(steps) if steps else abs(toward - current)
    delta = toward - current
    if abs(delta) > max_step:
        delta = math.copysign(max_step, delta)
    return current + delta


def _clamp(knob: str, v: float) -> float:
    c = CLAMPS[knob]
    return max(c["min"], min(c["max"], v))


def realized_direction(knob: str) -> Optional[int]:
    """Sign of the realized learner's most recent move on this knob.

    +1 / -1 from the last learned_overrides.json history entry touching the
    knob (within 5 calendar days, so a stale month-old move can't gate
    today's proposal). None = realized learner has no current opinion.
    """
    try:
        ov = json.loads(OVERRIDES_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    cutoff = (datetime.now(ET) - timedelta(days=5)).isoformat()
    for entry in reversed(ov.get("history", [])):
        if str(entry.get("ts", "")) < cutoff:
            break
        for ch in entry.get("changes", []):
            k = ch.get("knob", "")
            if k == knob or (knob == "bb_std_mult" and k == "bb_std_mult"):
                try:
                    d = float(ch["to"]) - float(ch["from"])
                except (KeyError, TypeError, ValueError):
                    continue
                if abs(d) > 1e-9:
                    return 1 if d > 0 else -1
    return None


def build_proposals(baseline: dict, best: dict) -> list[dict]:
    """Per-knob: current -> best-combo target, damped, stepped, clamped, gated."""
    proposals = []
    for knob in ("bb_std_mult", "min_zscore", "cooldown_sec", "bb_period"):
        current = float(baseline[knob])
        target = float(best["params"][knob])
        if abs(target - current) < 1e-9:
            continue
        nudged = current + CF_LEARN_RATE * (target - current)
        nudged = _one_grid_step(knob, current, nudged) if abs(nudged - current) > 0 else nudged
        nudged = _clamp(knob, nudged)
        if knob in ("bb_period", "cooldown_sec"):
            nudged = round(nudged)
        else:
            nudged = round(nudged, 3)
        if abs(nudged - current) < 1e-9:
            continue
        cf_dir = 1 if nudged > current else -1
        r_dir = realized_direction(knob)
        if knob not in WIRED_KNOBS:
            gate = "NOT_WIRED (recorded for profile layer)"
        elif r_dir is None:
            gate = "CONFIRM-WAIT (realized learner has no recent move on this knob)"
        elif r_dir == cf_dir:
            gate = "APPLY (agrees with realized learner)"
        else:
            gate = "VETO (contradicts realized learner)"
        proposals.append({
            "knob": knob, "current": current, "sweep_target": target,
            "proposed": nudged, "direction": cf_dir,
            "realized_direction": r_dir, "gate": gate,
        })
    return proposals


def apply_gated(proposals: list[dict], regime: str, session: str,
                evidence: dict, dry_run: bool) -> list[str]:
    """Write APPLY-gated, wired knobs into learned_overrides.json.

    Same schema/history convention as athena_learn so the audit trail stays
    in one place. Currently only global bb_std_mult is wired.
    """
    applied = []
    to_apply = [p for p in proposals
                if p["gate"].startswith("APPLY") and p["knob"] in WIRED_KNOBS]
    if not to_apply or dry_run:
        return [f"(dry-run) would apply {p['knob']} "
                f"{p['current']} -> {p['proposed']}" for p in to_apply]
    try:
        ov = json.loads(OVERRIDES_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        ov = {"version": 2, "regimes": {}, "history": [], "global": {}}
    ov.setdefault("global", {})
    ov.setdefault("history", [])
    changes = []
    for p in to_apply:
        knob = p["knob"]
        rationale = (f"CF+REALIZED agree ({session}/{regime}): sweep best "
                     f"{p['sweep_target']} vs used {p['current']} -> "
                     f"nudge to {p['proposed']}")
        ov["global"][knob] = {
            "value": p["proposed"],
            "updated": datetime.now(ET).astimezone().isoformat(),
            "rationale": rationale,
            "evidence": evidence,
        }
        changes.append({
            "regime": "GLOBAL", "knob": knob,
            "from": p["current"], "to": p["proposed"],
            "rationale": rationale, "evidence": evidence,
            "source": "counterfactual",
        })
        applied.append(f"{knob} {p['current']} -> {p['proposed']}")
    if changes:
        ov["history"].append({
            "ts": datetime.now(ET).astimezone().isoformat(),
            "changes": changes,
        })
        from session_tape import atomic_write_json
        atomic_write_json(OVERRIDES_FILE, ov)
    return applied


# ---------------------------------------------------------------------------
# Real-trade overlay (pending quarantine)
# ---------------------------------------------------------------------------
def load_real_trades(session: str) -> list[dict]:
    path = DAY_TRADES_FILE if session == "day" else OVERNIGHT_TRADES_FILE
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, list) else data.get("trades", [])
    except (json.JSONDecodeError, OSError):
        return []


# ---------------------------------------------------------------------------
# Main cycle
# ---------------------------------------------------------------------------
def run_session(session: str, date_key: Optional[str], dry_run: bool) -> Optional[dict]:
    key, rows = load_session_tape(session, date_key)
    if len(rows) < MIN_TAPE_SAMPLES:
        _log(f"[CF] {session} {key or '(no date)'}: only {len(rows)} tape "
             f"samples (< {MIN_TAPE_SAMPLES}) -- skipping sweep. Tape "
             f"accumulates automatically from the patched brains.")
        return None

    baseline = dominant_params(rows)
    _log(f"[CF] {session} {key}: {len(rows)} samples | baseline "
         f"bb={baseline['bb_period']}/{baseline['bb_std_mult']} "
         f"z>={baseline['min_zscore']} cd={baseline['cooldown_sec']}s")

    # Pending-trade quarantine on the REAL trade log for this session.
    real = load_real_trades(session)
    scoreable, pending, expired = split_trades(real)
    for line in describe_pending(pending):
        _log(f"[CF] {session}: {line}")
    if expired:
        _log(f"[CF] {session}: {len(expired)} expired-unresolved trade(s) "
             f"noted (reported only, not auto-scored).")

    session_result: dict[str, Any] = {
        "session": session, "date": key, "samples": len(rows),
        "baseline_params": baseline,
        "pending_trades": len(pending),
        "pending_detail": describe_pending(pending),
        "expired_unresolved": len(expired),
        "regimes": {},
    }

    for regime, sub in sorted(split_by_regime(rows).items()):
        if len(sub) < MIN_TAPE_SAMPLES:
            _log(f"[CF] {session}/{regime}: {len(sub)} samples < "
                 f"{MIN_TAPE_SAMPLES} -- skipped.")
            continue
        ranked = sweep(sub, session)
        viable = [r for r in ranked if r["trades"] >= MIN_SIM_TRADES]
        baseline_run = replay(sub, baseline, session)
        best = viable[0] if viable else None
        worst = [r for r in ranked if r["trades"] >= MIN_SIM_TRADES][-3:] if viable else []

        reg_out: dict[str, Any] = {
            "samples": len(sub),
            "baseline_result": baseline_run,
            "top3": viable[:3],
            "bottom3": worst,
            "proposals": [],
            "applied": [],
        }

        if best and best["fitness"] > baseline_run["fitness"]:
            proposals = build_proposals(baseline, best)
            evidence = {
                "session": session, "date": key, "regime": regime,
                "sim_trades_best": best["trades"],
                "best_fitness": best["fitness"],
                "baseline_fitness": baseline_run["fitness"],
                "best_total_vixpts": best["total_vixpts"],
                "baseline_total_vixpts": baseline_run["total_vixpts"],
            }
            applied = apply_gated(proposals, regime, session, evidence, dry_run)
            reg_out["proposals"] = proposals
            reg_out["applied"] = applied
            _log(f"[CF] {session}/{regime}: best combo {best['params']} "
                 f"fitness {best['fitness']} vs baseline "
                 f"{baseline_run['fitness']} ({best['trades']} sim trades)")
            for p in proposals:
                _log(f"[CF]   {p['knob']:>13}: {p['current']} -> "
                     f"{p['proposed']} (sweep says {p['sweep_target']})  "
                     f"[{p['gate']}]")
            for a in applied:
                _log(f"[CF]   APPLIED: {a}")
            if worst:
                w = worst[-1]
                _log(f"[CF]   worst combo (avoid): {w['params']} "
                     f"fitness {w['fitness']} pts {w['total_vixpts']}")
        else:
            _log(f"[CF] {session}/{regime}: baseline already at/near the top "
                 f"of the sweep -- no proposal. (baseline fitness "
                 f"{baseline_run['fitness']}, best "
                 f"{best['fitness'] if best else 0})")

        session_result["regimes"][regime] = reg_out

    return session_result


def save_results(results: list[dict], dry_run: bool) -> None:
    try:
        existing = json.loads(OUT_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        existing = {"version": 1, "runs": []}
    existing.setdefault("runs", [])
    existing["runs"].append({
        "ts": datetime.now(ET).astimezone().isoformat(),
        "dry_run": dry_run,
        "sessions": results,
    })
    existing["runs"] = existing["runs"][-60:]  # ~3 months of runs
    from session_tape import atomic_write_json
    atomic_write_json(OUT_FILE, existing)
    _log(f"[CF] results written to {OUT_FILE.name} "
         f"({len(existing['runs'])} runs retained)")


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Athena counterfactual learner")
    ap.add_argument("--session", choices=["day", "overnight", "both"],
                    default="both")
    ap.add_argument("--date", default=None,
                    help="YYYY-MM-DD session key (default: latest tape)")
    ap.add_argument("--apply", action="store_true",
                    help="apply double-gated proposals to learned_overrides")
    args = ap.parse_args(argv)

    dry_run = not args.apply
    _log(f"[CF] === counterfactual cycle start "
         f"(mode={'APPLY-GATED' if args.apply else 'DRY-RUN'}) ===")
    prune_old_tapes()

    sessions = ["day", "overnight"] if args.session == "both" else [args.session]
    results = []
    for s in sessions:
        r = run_session(s, args.date, dry_run)
        if r:
            results.append(r)
    if results:
        save_results(results, dry_run)
    else:
        _log("[CF] no session had enough tape -- nothing written. "
             "This is expected on the first night; tape builds from now on.")
    _log("[CF] === counterfactual cycle end ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
