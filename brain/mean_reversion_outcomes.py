#!/usr/bin/env python3
"""
Mean-Reversion Outcome Tracker  (brain/mean_reversion_outcomes.py)
==================================================================
Validate the MR screener's LIVE signals against what price ACTUALLY did —
before we route a cent to any executor. Read-only, additive, zero IB needed:
it post-processes mean_reversion_triggers.jsonl (the screener's own live
transition log) into realized round-trip outcomes.

WHY THIS EXISTS
  The `hit_rate` and `expected_move_pct` in the trigger log are the screener's
  DAILY-BAR historical backtest (mean_reversion_screener.py:583) — a symbol's
  general tendency. They are NOT what the specific live triggers did. This tool
  measures the realized outcome of each live stretch episode so we can compare
  realized vs estimated and decide whether the edge survives contact with the
  live 5-minute cadence.

STATE MACHINE (from the screener)
  NEUTRAL --stretch--> STRETCHED --pullback confirm--> TRIGGER --z reset--> NEUTRAL
  Episode = from the first NEUTRAL->STRETCHED/TRIGGER until the next return to
  NEUTRAL. TRIGGER = the actionable (reversal-confirmed) entry.

PER EPISODE we compute
  side, entry (first-stretch) price, trigger price (if confirmed), exit price
  (at return to NEUTRAL), realized_move_pct (signed so + = favorable for the
  side), realized-from-trigger, whether `target` was touched, minutes to
  resolve, max favorable / adverse excursion, and net-of-cost realized move.

OUTPUT
  mean_reversion_outcomes.json  (aggregates + per-episode list)
  Console summary: realized win-rate vs estimated hit_rate, realized move vs
  expected move, split by cohort (all stretches vs TRIGGER-confirmed), by
  regime, plus the censored (still-open) rate.

  python mean_reversion_outcomes.py            # analyze + write json + summary
  python mean_reversion_outcomes.py --json     # machine-readable to stdout
  python mean_reversion_outcomes.py --self-test

CAVEAT: "exit" = the screener's z-reset to NEUTRAL, which on the live 5-min tape
often happens on a small move, NOT at the daily-bar target. This tool measures
that live reality on purpose. A higher-fidelity version (pull post-trigger
IBKR bars over expected_revert_bars) is the next fidelity step, noted in README.
"""

from __future__ import annotations

import argparse
import json
import statistics as st
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
TRIGGER_FILE  = REPO / "mean_reversion_triggers.jsonl"
OUTCOMES_FILE = REPO / "mean_reversion_outcomes.json"


def _dt(s: str) -> datetime:
    return datetime.fromisoformat(s)


def load_triggers(path: Path = TRIGGER_FILE) -> list[dict]:
    rows = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except Exception:
            pass
    rows.sort(key=lambda r: r.get("ts", ""))
    return rows


def build_episodes(rows: list[dict]) -> list[dict]:
    """Walk each symbol's ordered transitions and cut them into stretch episodes.
    An episode opens on entry into STRETCHED/TRIGGER from NEUTRAL and closes on
    the next return to NEUTRAL. Unclosed episodes are marked censored."""
    by_sym: dict[str, list[dict]] = {}
    for r in rows:
        by_sym.setdefault(r.get("symbol", "?"), []).append(r)

    episodes = []
    for sym, seq in by_sym.items():
        ep = None
        for r in seq:
            to = r.get("to")
            frm = r.get("from")
            px = r.get("price")
            if ep is None and to in ("STRETCHED", "TRIGGER") and frm == "NEUTRAL":
                ep = {
                    "symbol": sym,
                    "side": r.get("side") or "",
                    "entry_ts": r.get("ts"),
                    "entry_px": px,
                    "target": r.get("target"),
                    "cost_pct": r.get("cost_round_trip_pct", 0.0),
                    "expected_move_pct": r.get("expected_move_pct"),
                    "net_expected_move_pct": r.get("net_expected_move_pct"),
                    "est_hit_rate": r.get("hit_rate"),
                    "regime": (r.get("regime") or {}).get("intl_regime", "UNKNOWN"),
                    "reached_trigger": to == "TRIGGER",
                    "trigger_px": px if to == "TRIGGER" else None,
                    "hi": px, "lo": px,
                }
                continue
            if ep is None:
                continue
            # inside an episode: track excursions, trigger confirmation
            if isinstance(px, (int, float)):
                ep["hi"] = max(ep["hi"], px) if ep["hi"] is not None else px
                ep["lo"] = min(ep["lo"], px) if ep["lo"] is not None else px
            if to == "TRIGGER" and not ep["reached_trigger"]:
                ep["reached_trigger"] = True
                ep["trigger_px"] = px
            if to == "NEUTRAL":
                ep["exit_ts"] = r.get("ts")
                ep["exit_px"] = px
                ep["resolved"] = True
                episodes.append(_finalize(ep))
                ep = None
        if ep is not None:
            ep["exit_ts"] = None
            ep["exit_px"] = None
            ep["resolved"] = False
            episodes.append(_finalize(ep))
    return episodes


def _signed(side: str, entry: float, exit_: float) -> float | None:
    if entry in (None, 0) or exit_ is None:
        return None
    raw = (exit_ - entry) / entry * 100.0
    return -raw if side == "SHORT" else raw   # + = favorable for the side


def _finalize(ep: dict) -> dict:
    side = ep["side"]
    e, x = ep.get("entry_px"), ep.get("exit_px")
    ep["realized_move_pct"] = round(_signed(side, e, x), 4) if (ep["resolved"] and e and x) else None
    tpx = ep.get("trigger_px")
    ep["realized_from_trigger_pct"] = round(_signed(side, tpx, x), 4) if (ep["resolved"] and tpx and x) else None
    # favorable / adverse excursion vs entry
    if e:
        best = ep["lo"] if side == "SHORT" else ep["hi"]
        worst = ep["hi"] if side == "SHORT" else ep["lo"]
        ep["max_favorable_pct"] = round(_signed(side, e, best), 4) if best is not None else None
        ep["max_adverse_pct"] = round(_signed(side, e, worst), 4) if worst is not None else None
    # target touched?
    tgt = ep.get("target")
    if tgt and e:
        ep["reached_target"] = (ep["lo"] is not None and ep["lo"] <= tgt) if side == "SHORT" \
            else (ep["hi"] is not None and ep["hi"] >= tgt)
    else:
        ep["reached_target"] = None
    # net of cost + win flag
    rm = ep["realized_move_pct"]
    if rm is not None:
        ep["net_realized_pct"] = round(rm - float(ep.get("cost_pct") or 0.0), 4)
        ep["win"] = ep["net_realized_pct"] > 0
    else:
        ep["net_realized_pct"] = None
        ep["win"] = None
    # minutes to resolve
    try:
        if ep["resolved"]:
            ep["minutes"] = round((_dt(ep["exit_ts"]) - _dt(ep["entry_ts"])).total_seconds() / 60.0, 1)
        else:
            ep["minutes"] = None
    except Exception:
        ep["minutes"] = None
    for k in ("hi", "lo"):
        ep.pop(k, None)
    return ep


def _agg(eps: list[dict]) -> dict:
    resolved = [e for e in eps if e["resolved"] and e["realized_move_pct"] is not None]
    wins = [e for e in resolved if e["win"]]
    rm = [e["realized_move_pct"] for e in resolved]
    nr = [e["net_realized_pct"] for e in resolved]
    est = [e["est_hit_rate"] for e in eps if isinstance(e.get("est_hit_rate"), (int, float))]
    exp = [e["expected_move_pct"] for e in eps if isinstance(e.get("expected_move_pct"), (int, float))]
    mins = [e["minutes"] for e in resolved if e["minutes"] is not None]
    tgt = [e for e in resolved if e.get("reached_target") is True]
    return {
        "episodes": len(eps),
        "resolved": len(resolved),
        "censored_open": len(eps) - len(resolved),
        "realized_win_rate": round(len(wins) / len(resolved), 3) if resolved else None,
        "estimated_hit_rate_mean": round(st.mean(est), 3) if est else None,
        "realized_move_pct_mean": round(st.mean(rm), 3) if rm else None,
        "realized_move_pct_median": round(st.median(rm), 3) if rm else None,
        "net_realized_pct_mean": round(st.mean(nr), 3) if nr else None,
        "expected_move_pct_mean": round(st.mean(exp), 3) if exp else None,
        "reached_target_rate": round(len(tgt) / len(resolved), 3) if resolved else None,
        "minutes_to_resolve_median": round(st.median(mins), 1) if mins else None,
    }


def analyze(rows: list[dict]) -> dict:
    eps = build_episodes(rows)
    confirmed = [e for e in eps if e["reached_trigger"]]
    by_regime = {}
    for e in eps:
        by_regime.setdefault(e["regime"], []).append(e)
    return {
        "generated": datetime.now().isoformat(),
        "source": str(TRIGGER_FILE.name),
        "n_transitions": len(rows),
        "cohorts": {
            "all_stretch_episodes": _agg(eps),
            "trigger_confirmed": _agg(confirmed),
        },
        "by_regime": {k: _agg(v) for k, v in sorted(by_regime.items(), key=lambda kv: -len(kv[1]))},
        "episodes": eps,
    }


def print_summary(res: dict) -> None:
    def line(tag, a):
        print(f"  {tag:<22} n={a['episodes']:<4} resolved={a['resolved']:<4} "
              f"realized_WR={_p(a['realized_win_rate'])}  est_hit={_p(a['estimated_hit_rate_mean'])}  "
              f"realized_move={_m(a['realized_move_pct_mean'])}  exp_move={_m(a['expected_move_pct_mean'])}  "
              f"target_hit={_p(a['reached_target_rate'])}  t50={a['minutes_to_resolve_median']}m")

    def _p(x): return f"{x*100:4.0f}%" if isinstance(x, (int, float)) else "  n/a"
    def _m(x): return f"{x:+6.2f}%" if isinstance(x, (int, float)) else "  n/a"

    print("=" * 100)
    print(f"MR OUTCOME TRACKER — {res['n_transitions']} transitions from {res['source']}")
    print("=" * 100)
    line("ALL stretch episodes", res["cohorts"]["all_stretch_episodes"])
    line("TRIGGER-confirmed", res["cohorts"]["trigger_confirmed"])
    print("  " + "-" * 96)
    for reg, a in res["by_regime"].items():
        if a["episodes"] >= 5:
            line(f"regime {reg[:14]}", a)
    print("=" * 100)
    c = res["cohorts"]["trigger_confirmed"]
    rw, eh = c["realized_win_rate"], c["estimated_hit_rate_mean"]
    rm, em = c["realized_move_pct_mean"], c["expected_move_pct_mean"]
    print("VERDICT (trigger-confirmed cohort):")
    if rw is not None and eh is not None:
        gap = "MATCHES" if abs(rw - eh) < 0.1 else ("BELOW" if rw < eh else "ABOVE")
        print(f"  realized win-rate {rw*100:.0f}% vs estimated {eh*100:.0f}%  -> {gap} the backtest")
    if rm is not None and em is not None and em != 0:
        print(f"  realized move {rm:+.2f}% vs expected {em:+.2f}%  -> capturing "
              f"{abs(rm/em)*100:.0f}% of the modeled edge")
    print(f"  censored (still-open) episodes: {c['censored_open']}  |  median time-to-resolve: "
          f"{c['minutes_to_resolve_median']} min")
    print("=" * 100)


def self_test() -> int:
    rows = [
        {"ts": "2026-07-13T10:00:00+00:00", "symbol": "T", "from": "NEUTRAL", "to": "STRETCHED",
         "side": "SHORT", "price": 100.0, "target": 95.0, "cost_round_trip_pct": 0.1,
         "expected_move_pct": -5.0, "net_expected_move_pct": 4.9, "hit_rate": 0.8, "regime": {"intl_regime": "X"}},
        {"ts": "2026-07-13T10:05:00+00:00", "symbol": "T", "from": "STRETCHED", "to": "TRIGGER",
         "side": "SHORT", "price": 99.0, "target": 95.0, "hit_rate": 0.8, "regime": {"intl_regime": "X"}},
        {"ts": "2026-07-13T10:20:00+00:00", "symbol": "T", "from": "TRIGGER", "to": "NEUTRAL",
         "side": "", "price": 97.0, "target": 95.0, "regime": {"intl_regime": "X"}},
    ]
    eps = build_episodes(rows)
    p = 0; f = 0
    def ck(n, c):
        nonlocal p, f; p += c; f += (not c); print(f"  {'PASS' if c else 'FAIL'} {n}")
    ck("one episode", len(eps) == 1)
    e = eps[0]
    ck("resolved", e["resolved"] is True)
    ck("reached_trigger", e["reached_trigger"] is True)
    ck("realized +3% (short 100->97)", abs(e["realized_move_pct"] - 3.0) < 1e-6)
    ck("net realized 2.9%", abs(e["net_realized_pct"] - 2.9) < 1e-6)
    ck("win True", e["win"] is True)
    ck("target not touched (lo=97>95)", e["reached_target"] is False)
    ck("minutes 20", e["minutes"] == 20.0)
    a = _agg(eps)
    ck("agg win rate 100%", a["realized_win_rate"] == 1.0)
    print(f"\n{p} passed, {f} failed")
    return 0 if f == 0 else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="MR live-signal outcome tracker (read-only)")
    ap.add_argument("--json", action="store_true", help="print full result JSON to stdout")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--no-write", action="store_true", help="don't write mean_reversion_outcomes.json")
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    if not TRIGGER_FILE.exists():
        print(f"[OUTCOMES] {TRIGGER_FILE} not found"); return 1
    res = analyze(load_triggers())
    if not a.no_write:
        OUTCOMES_FILE.write_text(json.dumps(res, indent=2))
    if a.json:
        print(json.dumps(res, indent=2))
    else:
        print_summary(res)
        if not a.no_write:
            print(f"wrote {OUTCOMES_FILE.name}  ({res['cohorts']['all_stretch_episodes']['episodes']} episodes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
