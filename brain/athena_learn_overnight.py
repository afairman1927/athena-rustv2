#!/usr/bin/env python3
"""
Athena Overnight Learner  (School/08 + School/14)
=================================================
Scores REALIZED overnight gap trades (vix_overnight_trades.json) on the
overnight brain's own axis -- not the intraday learner's. Separate module,
separate trade log, separate overrides file, so the two learners can never
contaminate each other (School/08).

Three knobs it can move (all bounded, all damped):
    1. forecaster_confidence_floor  [0.50, 0.80]   -- raise when only
       high-confidence signals are winning.
    2. vix_spot_entry_ceiling       [14.0, 18.0]   -- tighten when
       high-VIX entries lose while low-VIX entries win.
    3. overnight_size_mult per SIDE [0.40, 1.50]   -- PUT vs CALL, because
       overnight P&L is bimodal per side, not per intl regime. A per-intl-
       regime scoreboard is still reported so regime effects stay visible.

Guards (stricter than intraday, School/08):
    * MIN_TRADES_PER_KNOB = 12 -- overnight trades happen at most once a
      night; 12 = ~2.5 weeks of evidence. Below that, no knob moves.
    * Calibration failsafe -- if the signal's high-confidence trades are
      NOT outperforming its low-confidence trades (>= 15pp inversion), the
      learner refuses to size anything UP and only permits size-downs until
      calibration recovers.
    * Pending-trade quarantine (operator directive 2026-07-06) -- entries
      whose plan resolves at a later session (resolve_by / expiry in the
      future) are reported as PENDING and never scored. A plan that hasn't
      reached its horizon is not a loss.

Writes: brain/learned_overrides_overnight.json  (own file, own history).
Consumer wiring: vix_overnight_gap.py reads this at boot/entry when the
read-side wire is added; until then the file is a reviewed proposal ledger.

Usage
-----
    python -m brain.athena_learn_overnight            # learn + apply (guarded)
    python -m brain.athena_learn_overnight --dry-run  # propose only
    python -m brain.athena_learn_overnight --report   # scoreboard only
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from trade_resolution import split_trades, describe_pending  # noqa: E402
from session_tape import atomic_write_json  # noqa: E402

ET = ZoneInfo("America/New_York")
REPO_ROOT = _HERE.parent

TRADES_FILE = Path(os.getenv(
    "ATHENA_OVERNIGHT_TRADES_LOG", str(REPO_ROOT / "vix_overnight_trades.json")))
OVERRIDES_FILE = Path(os.getenv(
    "ATHENA_OVERNIGHT_OVERRIDES",
    str(_HERE / "learned_overrides_overnight.json")))

MIN_TRADES_PER_KNOB = int(os.getenv("ATHENA_ON_LEARN_MIN_TRADES", "12"))
LEARN_RATE = float(os.getenv("ATHENA_ON_LEARN_RATE", "0.20"))
CALIBRATION_GAP_PP = 15.0  # high-conf must not trail low-conf by more than this

GUARDRAILS = {
    "forecaster_confidence_floor": {"min": 0.50, "max": 0.80, "default": 0.55},
    "vix_spot_entry_ceiling":      {"min": 14.0, "max": 18.0, "default": 15.50},
    "overnight_size_mult":         {"min": 0.40, "max": 1.50, "default": 1.00},
}


def _log(msg: str) -> None:
    print(f"{datetime.now(ET).strftime('%Y-%m-%d %H:%M:%S')}  {msg}")


def _clamp(knob: str, v: float) -> float:
    g = GUARDRAILS[knob]
    return max(g["min"], min(g["max"], v))


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------
def load_closed_trades() -> tuple[list[dict], list[dict], list[dict]]:
    """-> (closed, pending, expired). ENTRY-only records with a future plan
    horizon land in `pending` and are NEVER scored."""
    if not TRADES_FILE.exists():
        _log(f"[ON-LEARN] no overnight trade log at {TRADES_FILE.name} -- "
             f"nothing to learn from yet (brain logs trades once one fires).")
        return [], [], []
    try:
        data = json.loads(TRADES_FILE.read_text(encoding="utf-8", errors="replace"))
    except (json.JSONDecodeError, OSError) as e:
        _log(f"[ON-LEARN] trade log unreadable ({e}) -- skipping cycle.")
        return [], [], []
    if not isinstance(data, list):
        data = data.get("trades", [])
    return split_trades(data)


def _stats(trades: list[dict]) -> dict[str, Any]:
    pnls = [float(t.get("premium_pnl", 0.0)) for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gw, gl = sum(wins), abs(sum(losses))
    pf = (gw / gl) if gl > 0 else (999.0 if gw > 0 else 0.0)
    return {
        "trades": len(trades),
        "win_rate": round(len(wins) / len(trades) * 100, 1) if trades else 0.0,
        "total_pnl": round(sum(pnls), 4),
        "profit_factor": round(min(pf, 999.0), 2),
        "avg_held_min": round(
            sum(float(t.get("held_min", 0)) for t in trades) / len(trades), 1
        ) if trades else 0.0,
    }


# ---------------------------------------------------------------------------
# Calibration failsafe
# ---------------------------------------------------------------------------
def calibration_ok(closed: list[dict]) -> tuple[bool, str]:
    """High-confidence signals must not be LOSING to low-confidence ones."""
    hi = [t for t in closed if float(t.get("confidence", 0)) >= 2]
    lo = [t for t in closed if float(t.get("confidence", 0)) < 2]
    if len(hi) < 6 or len(lo) < 6:
        return True, "calibration: insufficient split sample -- guard idle"
    hi_wr = _stats(hi)["win_rate"]
    lo_wr = _stats(lo)["win_rate"]
    if hi_wr + CALIBRATION_GAP_PP < lo_wr:
        return False, (f"calibration INVERTED: hi-conf {hi_wr}% vs lo-conf "
                       f"{lo_wr}% -- size-ups frozen until this recovers")
    return True, f"calibration ok: hi-conf {hi_wr}% vs lo-conf {lo_wr}%"


# ---------------------------------------------------------------------------
# Knob proposals
# ---------------------------------------------------------------------------
def propose_confidence_floor(closed: list[dict], current: float) -> tuple[float, str]:
    n = len(closed)
    if n < MIN_TRADES_PER_KNOB:
        return current, f"held -- {n} trades < {MIN_TRADES_PER_KNOB} min sample"
    hi = _stats([t for t in closed if float(t.get("confidence", 0)) >= 2])
    lo = _stats([t for t in closed if float(t.get("confidence", 0)) < 2])
    if hi["trades"] >= 6 and lo["trades"] >= 6:
        if hi["win_rate"] > 60.0 and lo["total_pnl"] < 0:
            target = GUARDRAILS["forecaster_confidence_floor"]["max"]
            why = (f"hi-conf winning {hi['win_rate']}%, lo-conf losing "
                   f"${lo['total_pnl']:+.2f} -> raise floor")
        elif lo["total_pnl"] > 0 and lo["profit_factor"] >= 1.3:
            target = GUARDRAILS["forecaster_confidence_floor"]["min"]
            why = f"lo-conf also profitable (PF {lo['profit_factor']}) -> relax floor"
        else:
            return current, "confidence buckets inconclusive -- held"
        proposed = round(_clamp("forecaster_confidence_floor",
                                current + LEARN_RATE * (target - current)), 3)
        return proposed, why
    return current, "held -- not enough trades in both confidence buckets"


def propose_vix_ceiling(closed: list[dict], current: float) -> tuple[float, str]:
    n = len(closed)
    if n < MIN_TRADES_PER_KNOB:
        return current, f"held -- {n} trades < {MIN_TRADES_PER_KNOB} min sample"
    below = _stats([t for t in closed if float(t.get("entry_vix", 0)) <= current])
    above = _stats([t for t in closed if float(t.get("entry_vix", 0)) > current])
    if above["trades"] >= 5 and above["profit_factor"] < 0.7 \
            and below["trades"] >= 5 and below["profit_factor"] > 1.5:
        target = GUARDRAILS["vix_spot_entry_ceiling"]["min"]
        why = (f"entries above {current} losing (PF {above['profit_factor']}) "
               f"while below wins (PF {below['profit_factor']}) -> tighten")
    elif above["trades"] >= 5 and above["profit_factor"] > 1.5:
        target = GUARDRAILS["vix_spot_entry_ceiling"]["max"]
        why = f"entries above {current} also winning (PF {above['profit_factor']}) -> relax"
    else:
        return current, "vix-ceiling buckets inconclusive -- held"
    proposed = round(_clamp("vix_spot_entry_ceiling",
                            current + LEARN_RATE * (target - current)), 2)
    return proposed, why


def propose_side_size(closed: list[dict], side: str, current: float,
                      allow_up: bool) -> tuple[float, str]:
    trades = [t for t in closed if t.get("side") == side]
    n = len(trades)
    if n < MIN_TRADES_PER_KNOB:
        return current, f"held -- {n} {side} trades < {MIN_TRADES_PER_KNOB} min sample"
    s = _stats(trades)
    if s["total_pnl"] > 0 and s["profit_factor"] >= 1.5:
        if not allow_up:
            return current, (f"{side} winning (PF {s['profit_factor']}) but "
                             f"calibration guard forbids size-ups -- held")
        target = GUARDRAILS["overnight_size_mult"]["max"]
        why = f"{side} winning (PF {s['profit_factor']}, ${s['total_pnl']:+.2f}) -> scale up"
    elif s["total_pnl"] < 0:
        target = GUARDRAILS["overnight_size_mult"]["min"]
        why = f"{side} losing (PF {s['profit_factor']}, ${s['total_pnl']:+.2f}) -> starve"
    else:
        target = GUARDRAILS["overnight_size_mult"]["default"]
        why = f"{side} flat -> drift to neutral"
    proposed = round(_clamp("overnight_size_mult",
                            current + LEARN_RATE * (target - current)), 3)
    return proposed, why


# ---------------------------------------------------------------------------
# Overrides file
# ---------------------------------------------------------------------------
def load_overrides() -> dict[str, Any]:
    try:
        return json.loads(OVERRIDES_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {
            "version": 1,
            "knobs": {
                "forecaster_confidence_floor":
                    GUARDRAILS["forecaster_confidence_floor"]["default"],
                "vix_spot_entry_ceiling":
                    GUARDRAILS["vix_spot_entry_ceiling"]["default"],
                "overnight_size_mult": {"PUT": 1.0, "CALL": 1.0},
            },
            "history": [],
        }


def save_overrides(ov: dict[str, Any]) -> None:
    atomic_write_json(OVERRIDES_FILE, ov)


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------
def print_report(closed: list[dict], pending: list[dict], expired: list[dict]) -> None:
    print("\n  Overnight learner scoreboard")
    print("  " + "=" * 74)
    print(f"  closed={len(closed)}  pending(not scored)={len(pending)}  "
          f"expired-unresolved={len(expired)}")
    by_side = defaultdict(list)
    by_regime = defaultdict(list)
    for t in closed:
        by_side[t.get("side", "?")].append(t)
        by_regime[t.get("intl_regime_at_entry", "UNKNOWN")].append(t)
    print(f"  {'Side':<8}{'Trades':>7}{'Win%':>8}{'TotP&L':>10}{'PF':>8}{'AvgHold':>9}")
    print("  " + "-" * 74)
    for side, ts in sorted(by_side.items()):
        s = _stats(ts)
        print(f"  {side:<8}{s['trades']:>7}{s['win_rate']:>7.1f}%"
              f"{s['total_pnl']:>10.2f}{s['profit_factor']:>8.2f}"
              f"{s['avg_held_min']:>8.1f}m")
    print("  " + "-" * 74)
    print("  per intl regime at entry:")
    for reg, ts in sorted(by_regime.items()):
        s = _stats(ts)
        print(f"  {reg:<22}{s['trades']:>5}{s['win_rate']:>7.1f}%"
              f"{s['total_pnl']:>10.2f}{s['profit_factor']:>8.2f}")
    for line in describe_pending(pending):
        print(f"  {line}")
    print("  " + "=" * 74)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def learn(dry_run: bool) -> int:
    closed, pending, expired = load_closed_trades()
    for line in describe_pending(pending):
        _log(f"[ON-LEARN] {line}")
    if not closed:
        _log("[ON-LEARN] no CLOSED overnight trades yet -- nothing to score. "
             f"({len(pending)} pending plan(s) excluded, "
             f"{len(expired)} expired-unresolved.)")
        return 0

    ok, cal_msg = calibration_ok(closed)
    _log(f"[ON-LEARN] {cal_msg}")

    ov = load_overrides()
    knobs = ov["knobs"]
    changes = []

    cur = float(knobs.get("forecaster_confidence_floor",
                          GUARDRAILS["forecaster_confidence_floor"]["default"]))
    new, why = propose_confidence_floor(closed, cur)
    _log(f"[ON-LEARN] confidence_floor {cur} -> {new}  ({why})")
    if abs(new - cur) > 1e-9:
        knobs["forecaster_confidence_floor"] = new
        changes.append({"knob": "forecaster_confidence_floor",
                        "from": cur, "to": new, "rationale": why})

    cur = float(knobs.get("vix_spot_entry_ceiling",
                          GUARDRAILS["vix_spot_entry_ceiling"]["default"]))
    new, why = propose_vix_ceiling(closed, cur)
    _log(f"[ON-LEARN] vix_entry_ceiling {cur} -> {new}  ({why})")
    if abs(new - cur) > 1e-9:
        knobs["vix_spot_entry_ceiling"] = new
        changes.append({"knob": "vix_spot_entry_ceiling",
                        "from": cur, "to": new, "rationale": why})

    sizes = knobs.setdefault("overnight_size_mult", {"PUT": 1.0, "CALL": 1.0})
    for side in ("PUT", "CALL"):
        cur = float(sizes.get(side, 1.0))
        new, why = propose_side_size(closed, side, cur, allow_up=ok)
        _log(f"[ON-LEARN] size_mult[{side}] {cur} -> {new}  ({why})")
        if abs(new - cur) > 1e-9:
            sizes[side] = new
            changes.append({"knob": f"overnight_size_mult.{side}",
                            "from": cur, "to": new, "rationale": why})

    if changes and not dry_run:
        ov["history"].append({
            "ts": datetime.now(ET).astimezone().isoformat(),
            "evidence": _stats(closed),
            "calibration": cal_msg,
            "changes": changes,
        })
        ov["history"] = ov["history"][-200:]
        save_overrides(ov)
        _log(f"[ON-LEARN] {len(changes)} change(s) written to "
             f"{OVERRIDES_FILE.name}")
    elif changes:
        _log(f"[ON-LEARN] (dry-run) {len(changes)} change(s) NOT written")
    else:
        _log("[ON-LEARN] no changes -- every knob held.")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Athena overnight learner")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--report", action="store_true")
    args = ap.parse_args(argv)
    if args.report:
        closed, pending, expired = load_closed_trades()
        print_report(closed, pending, expired)
        return 0
    # ATHENA_FREEZE_PARAMS=1 forces dry-run: analysis still journals, but no
    # override is written while frozen shadow evidence is accumulating.
    frozen = os.getenv("ATHENA_FREEZE_PARAMS", "0") == "1"
    if frozen and not args.dry_run:
        _log("[ON-LEARN] ATHENA_FREEZE_PARAMS=1 -- forcing dry-run")
    return learn(dry_run=args.dry_run or frozen)


if __name__ == "__main__":
    raise SystemExit(main())
