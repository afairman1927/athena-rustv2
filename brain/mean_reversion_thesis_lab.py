#!/usr/bin/env python3
"""
MR Thesis Lab  (brain/mean_reversion_thesis_lab.py)
===================================================
Two questions, answered offline from mean_reversion_horizon.json (no IB):

  1. FLIP  — the screener's SHORT/LONG (mean-reversion) calls lost money at 3-5d
     in RISK_ON. Does the OPPOSITE (momentum / continuation) side pay instead?
     Long-favorable excursion == short-adverse excursion, so the flip is a pure
     sign inversion of the excursions already stored per signal.

  2. RECALIBRATE — the screener targets a ~5% reversion in ~8 bars. Realized
     excursions are far smaller. Read the actual favorable/adverse distribution
     and price a realistic target/stop, then a CONSERVATIVE bracket expectancy.

HONEST FRAMING (read it): this is ~7 trading days of signals, almost all in one
regime (GLOBAL_RISK_ON), tiny per-horizon samples (H5 n~13). This is HYPOTHESIS
GENERATION, not a validated edge. The bracket sim assumes the STOP fills before
the target whenever both are touched in a bar (pessimistic, since daily OHLC
hides intra-bar order). Do not trade off this; gather multi-regime weeks first.

  python mean_reversion_thesis_lab.py            # analyze horizon json
  python mean_reversion_thesis_lab.py --self-test
"""
from __future__ import annotations
import argparse, json, statistics as st
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HORIZON_FILE = REPO / "mean_reversion_horizon.json"
OUT_FILE     = REPO / "mean_reversion_thesis.json"


def _pct(v, xs):
    xs = sorted(xs)
    if not xs: return None
    k = (len(xs) - 1) * v
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return round(xs[lo] + (xs[hi] - xs[lo]) * (k - lo), 3)


def flip_and_recalibrate(entries: list[dict], horizons: list[int]) -> dict:
    out = {"by_horizon": {}, "recalibrate": {}}
    for H in horizons:
        cells = [e["h"].get(str(H)) or e["h"].get(H) for e in entries]
        cells = [c for c in cells if c and not c.get("censored")]
        if not cells:
            out["by_horizon"][H] = {"scored": 0}
            continue
        rev_close = [c["realized_close_pct"] for c in cells if c.get("realized_close_pct") is not None]
        mom_close = [-x for x in rev_close]
        # excursions: momentum favorable = -short_adverse ; momentum adverse = -short_favorable
        mom_fav = [-c["max_adverse_pct"] for c in cells if c.get("max_adverse_pct") is not None]
        mom_adv = [-c["max_favorable_pct"] for c in cells if c.get("max_favorable_pct") is not None]
        out["by_horizon"][H] = {
            "scored": len(cells),
            "reversion_win_rate": round(sum(x > 0 for x in rev_close) / len(rev_close), 3) if rev_close else None,
            "reversion_close_mean": round(st.mean(rev_close), 3) if rev_close else None,
            "momentum_win_rate": round(sum(x > 0 for x in mom_close) / len(mom_close), 3) if mom_close else None,
            "momentum_close_mean": round(st.mean(mom_close), 3) if mom_close else None,
            "mom_favorable_p50": _pct(0.5, mom_fav),
            "mom_favorable_p75": _pct(0.75, mom_fav),
            "mom_adverse_p50": _pct(0.5, [abs(x) for x in mom_adv]),
        }
    # recalibrate on the best-populated horizon with >=20 obs
    best_H = max((H for H in horizons if out["by_horizon"].get(H, {}).get("scored", 0) >= 20),
                 default=horizons[0])
    b = out["by_horizon"][best_H]
    tgt = b.get("mom_favorable_p50") or 1.5           # realistic target = median favorable
    stop = b.get("mom_adverse_p50") or 1.5            # stop = median adverse
    cells = [ (e["h"].get(str(best_H)) or e["h"].get(best_H)) for e in entries ]
    cells = [c for c in cells if c and not c.get("censored")]
    exp = _bracket_expectancy(cells, tgt, stop)
    out["recalibrate"] = {
        "horizon": best_H, "target_pct": tgt, "stop_pct": stop,
        "old_target_pct": 5.0,
        "momentum_bracket": exp,
        "note": "conservative: stop assumed to fill first when both touched",
    }
    return out


def _bracket_expectancy(cells: list[dict], target: float, stop: float) -> dict:
    outs = []
    for c in cells:
        fav = -(c.get("max_adverse_pct") or 0.0)      # momentum favorable
        adv = -(c.get("max_favorable_pct") or 0.0)    # momentum adverse (<=0 usually)
        close = -(c.get("realized_close_pct") or 0.0)  # momentum close
        if fav >= target and adv <= -stop:
            outs.append(-stop)          # pessimistic: stop first
        elif fav >= target:
            outs.append(target)
        elif adv <= -stop:
            outs.append(-stop)
        else:
            outs.append(round(close, 3))
    wins = [o for o in outs if o > 0]
    return {
        "n": len(outs),
        "win_rate": round(len(wins) / len(outs), 3) if outs else None,
        "expectancy_pct": round(st.mean(outs), 3) if outs else None,
        "avg_win": round(st.mean(wins), 3) if wins else None,
        "avg_loss": round(st.mean([o for o in outs if o <= 0]) or 0, 3) if outs else None,
    }


def _load(path: Path) -> tuple[list, list]:
    d = json.loads(path.read_text())
    return d.get("entries", []), d.get("horizons", [1, 2, 3, 5, 8])


def print_report(res: dict) -> None:
    print("=" * 90)
    print("MR THESIS LAB — reversion vs momentum (flip) + recalibrated target")
    print("=" * 90)
    print(f"  {'H':<4}{'n':>5}{'rev_win':>9}{'rev_close':>11}{'mom_win':>9}{'mom_close':>11}"
          f"{'mom_fav_p50':>13}{'mom_fav_p75':>13}")
    for H, b in res["by_horizon"].items():
        if not b.get("scored"): continue
        def p(x): return f"{x*100:.0f}%" if isinstance(x, (int, float)) and abs(x) <= 1 else "n/a"
        def m(x): return f"{x:+.2f}%" if isinstance(x, (int, float)) else "n/a"
        print(f"  {str(H)+'d':<4}{b['scored']:>5}{p(b['reversion_win_rate']):>9}{m(b['reversion_close_mean']):>11}"
              f"{p(b['momentum_win_rate']):>9}{m(b['momentum_close_mean']):>11}"
              f"{m(b['mom_favorable_p50']):>13}{m(b['mom_favorable_p75']):>13}")
    r = res["recalibrate"]
    print("-" * 90)
    print(f"  RECALIBRATE @ {r['horizon']}d:  old target 5.0% -> realistic {r['target_pct']}%  "
          f"stop {r['stop_pct']}%")
    e = r["momentum_bracket"]
    print(f"  Momentum bracket (conservative): n={e['n']}  win={e['win_rate']*100:.0f}%  "
          f"expectancy={e['expectancy_pct']:+.2f}%/trade  (avg win {e['avg_win']}, avg loss {e['avg_loss']})")
    print("=" * 90)


def self_test() -> int:
    entries = [
        {"h": {"2": {"censored": False, "realized_close_pct": -1.0,
                     "max_favorable_pct": 0.5, "max_adverse_pct": -2.0}}},   # short lost; momentum won
        {"h": {"2": {"censored": False, "realized_close_pct": 0.5,
                     "max_favorable_pct": 1.0, "max_adverse_pct": -0.5}}},
    ]
    r = flip_and_recalibrate(entries, [2])
    b = r["by_horizon"][2]
    ok = (b["scored"] == 2 and b["momentum_close_mean"] == 0.25 and b["reversion_close_mean"] == -0.25)
    print("  PASS flip sign inversion" if ok else "  FAIL flip", b)
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--no-write", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    if not HORIZON_FILE.exists():
        print(f"[LAB] {HORIZON_FILE.name} not found — run mean_reversion_horizon.py first"); return 1
    entries, horizons = _load(HORIZON_FILE)
    res = flip_and_recalibrate(entries, horizons)
    if not a.no_write:
        OUT_FILE.write_text(json.dumps(res, indent=2))
    print_report(res)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
