#!/usr/bin/env python3
"""
Mean-Reversion Horizon Tracker  (brain/mean_reversion_horizon.py)
=================================================================
The honest test of the MR edge: for each ACTIONABLE (TRIGGER-confirmed) live
signal, pull the ACTUAL post-trigger daily bars from IBKR and ask —
    within N trading days, did price actually reach the reversion target?
    how much of the modeled move was realized?
This is the daily-bar horizon the screener's hit_rate/expected_move were
estimated on (mean_reversion_screener.py daily ADJUSTED_LAST), which the live
5-minute WATCH loop cannot observe. mean_reversion_outcomes.py showed the live
cadence captures ~2% of the modeled edge; this tool checks the real horizon.

READ-ONLY. Market-data requests only (reqHistoricalData). No orders, no UDP.
One historical request per unique symbol (paced), evaluated in memory.

Entries: TRIGGER-confirmed episodes from mean_reversion_triggers.jsonl, deduped
to the first signal per (symbol, trading-day, side). For each entry we score
horizons [1,2,3,5,8] daily bars AFTER the entry day:
   reached_target  (SHORT: any bar low <= target; LONG: any bar high >= target)
   realized_move   (signed, entry trigger price -> close at horizon end)
   max_favorable / max_adverse excursion
   censored        (fewer than N forward bars exist yet -> not scored at N)

Output: mean_reversion_horizon.json + console summary (target-hit rate by
horizon vs the screener's estimated hit_rate, on the non-censored subset).

  python mean_reversion_horizon.py                 # connect IB, analyze, write
  python mean_reversion_horizon.py --self-test     # offline, synthetic bars
  python mean_reversion_horizon.py --duration "90 D" --horizons 1,2,3,5,8
Env: MR_HORIZON_CLIENT_ID (default random 9960-9990), IB_HOST, IB_PORT.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import statistics as st
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

TRIGGER_FILE = REPO / "mean_reversion_triggers.jsonl"
OUT_FILE     = REPO / "mean_reversion_horizon.json"
DEFAULT_HORIZONS = [1, 2, 3, 5, 8]


# ── Entry extraction ─────────────────────────────────────────────────────────
def confirmed_entries(rows: list[dict]) -> list[dict]:
    """First TRIGGER-confirmed signal per (symbol, day, side). Uses the trigger
    price as the entry basis and the target/side/estimates carried on the row."""
    rows = [r for r in rows if r.get("to") == "TRIGGER" and r.get("side") in ("SHORT", "LONG")]
    rows.sort(key=lambda r: r.get("ts", ""))
    seen = set()
    out = []
    for r in rows:
        day = (r.get("ts") or "")[:10]
        key = (r.get("symbol"), day, r.get("side"))
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "symbol": r.get("symbol"), "day": day, "side": r.get("side"),
            "entry_px": r.get("price"), "target": r.get("target"),
            "expected_move_pct": r.get("expected_move_pct"),
            "est_hit_rate": r.get("hit_rate"),
            "regime": (r.get("regime") or {}).get("intl_regime", "UNKNOWN"),
        })
    return out


# ── Pure evaluation (unit-testable, no IB) ───────────────────────────────────
def evaluate(entry: dict, bars: list[dict], horizons: list[int]) -> dict:
    """bars: ascending list of {date:'YYYYMMDD', o,h,l,c} for the entry's symbol.
    Scores each horizon using bars strictly AFTER the entry day."""
    side, tp, tgt = entry["side"], entry.get("entry_px"), entry.get("target")
    fwd = [b for b in bars if b["date"] > entry["day"].replace("-", "")]
    res = {"symbol": entry["symbol"], "day": entry["day"], "side": side,
           "entry_px": tp, "target": tgt, "fwd_bars_available": len(fwd), "h": {}}

    def signed(px):
        if not tp or px is None:
            return None
        raw = (px - tp) / tp * 100.0
        return round(-raw if side == "SHORT" else raw, 4)

    for H in horizons:
        if len(fwd) < H:
            res["h"][H] = {"censored": True}
            continue
        win = fwd[:H]
        if side == "SHORT":
            hit = any(b["l"] <= tgt for b in win) if tgt else None
            best = signed(min(b["l"] for b in win))
            worst = signed(max(b["h"] for b in win))
        else:
            hit = any(b["h"] >= tgt for b in win) if tgt else None
            best = signed(max(b["h"] for b in win))
            worst = signed(min(b["l"] for b in win))
        res["h"][H] = {
            "censored": False,
            "reached_target": hit,
            "realized_close_pct": signed(win[-1]["c"]),
            "max_favorable_pct": best,
            "max_adverse_pct": worst,
        }
    return res


def aggregate(evals: list[dict], horizons: list[int], entries: list[dict]) -> dict:
    est = [e["est_hit_rate"] for e in entries if isinstance(e.get("est_hit_rate"), (int, float))]
    exp = [e["expected_move_pct"] for e in entries if isinstance(e.get("expected_move_pct"), (int, float))]
    per_h = {}
    for H in horizons:
        scored = [ev["h"][H] for ev in evals if not ev["h"][H].get("censored")]
        hits = [s for s in scored if s.get("reached_target") is True]
        rc = [s["realized_close_pct"] for s in scored if s.get("realized_close_pct") is not None]
        mf = [s["max_favorable_pct"] for s in scored if s.get("max_favorable_pct") is not None]
        per_h[H] = {
            "scored": len(scored),
            "censored": len(evals) - len(scored),
            "target_hit_rate": round(len(hits) / len(scored), 3) if scored else None,
            "realized_close_pct_mean": round(st.mean(rc), 3) if rc else None,
            "max_favorable_pct_mean": round(st.mean(mf), 3) if mf else None,
        }
    return {
        "entries": len(entries),
        "estimated_hit_rate_mean": round(st.mean(est), 3) if est else None,
        "expected_move_pct_mean": round(st.mean(exp), 3) if exp else None,
        "by_horizon": per_h,
    }


# ── IBKR bar loader ──────────────────────────────────────────────────────────
def load_bars_ibkr(symbols: list[str], duration: str) -> dict:
    from ib_conn import IB, Stock  # noqa: local import so --self-test needs no IB
    host = os.getenv("IB_HOST", "127.0.0.1")
    port = int(os.getenv("IB_PORT", "4002"))
    cid = int(os.getenv("MR_HORIZON_CLIENT_ID", str(random.randint(9960, 9990))))
    ib = IB()
    print(f"[HORIZON] connecting IB {host}:{port} clientId={cid} ...")
    ib.connect(host, port, clientId=cid, timeout=15)
    out = {}
    try:
        for i, sym in enumerate(symbols):
            try:
                c = Stock(sym, "SMART", "USD")
                ib.qualifyContracts(c)
                bars = ib.reqHistoricalData(c, endDateTime="", durationStr=duration,
                                            barSizeSetting="1 day", whatToShow="ADJUSTED_LAST",
                                            useRTH=True, formatDate=1)
                out[sym] = [{"date": str(b.date).replace("-", ""),
                             "o": b.open, "h": b.high, "l": b.low, "c": b.close} for b in bars]
                print(f"[HORIZON] {sym:6s} {len(out[sym])} bars ({i+1}/{len(symbols)})")
            except Exception as e:
                print(f"[HORIZON] {sym}: bar load failed: {e}")
                out[sym] = []
            time.sleep(1.5)  # historical-data pacing
    finally:
        try: ib.disconnect()
        except Exception: pass
    return out


# ── Self-test (synthetic bars, no IB) ────────────────────────────────────────
def self_test() -> int:
    p = f = 0
    def ck(n, c):
        nonlocal p, f; p += c; f += (not c); print(f"  {'PASS' if c else 'FAIL'} {n}")
    # SHORT entry at 100, target 95. Bars: falls to 94 by day 3 -> target hit by H>=3.
    entry = {"symbol": "T", "day": "2026-07-13", "side": "SHORT", "entry_px": 100.0,
             "target": 95.0, "expected_move_pct": -5.0, "est_hit_rate": 0.8, "regime": "X"}
    bars = [{"date": d, "o": 0, "h": hi, "l": lo, "c": c} for d, hi, lo, c in [
        ("20260713", 101, 99, 100), ("20260714", 100, 98, 99), ("20260715", 99, 97, 98),
        ("20260716", 98, 94, 95), ("20260717", 96, 93, 94)]]
    ev = evaluate(entry, bars, [1, 2, 3, 5])
    ck("H1 not censored", ev["h"][1]["censored"] is False)
    ck("H1 no target yet", ev["h"][1]["reached_target"] is False)
    ck("H3 target hit (lo 94<=95)", ev["h"][3]["reached_target"] is True)
    ck("H1 favorable +2% (100->98 low)", abs(ev["h"][1]["max_favorable_pct"] - 2.0) < 1e-6)
    ck("H5 censored (only 4 fwd bars)", ev["h"][5]["censored"] is True)
    agg = aggregate([ev], [1, 3, 5], [entry])
    ck("agg H3 hit rate 100%", agg["by_horizon"][3]["target_hit_rate"] == 1.0)
    ck("agg H5 all censored", agg["by_horizon"][5]["scored"] == 0)
    print(f"\n{p} passed, {f} failed")
    return 0 if f == 0 else 1


def print_summary(agg: dict, horizons: list[int]) -> None:
    print("=" * 92)
    print(f"MR HORIZON TRACKER — {agg['entries']} trigger-confirmed entries "
          f"(deduped per symbol/day/side)")
    print(f"screener estimated hit_rate ~{agg['estimated_hit_rate_mean']}  "
          f"expected_move ~{agg['expected_move_pct_mean']}%")
    print("-" * 92)
    print(f"  {'horizon':<9}{'scored':>7}{'censored':>10}{'target_hit':>12}"
          f"{'realized_close':>16}{'max_favorable':>15}")
    for H in horizons:
        b = agg["by_horizon"][H]
        thr = f"{b['target_hit_rate']*100:.0f}%" if b["target_hit_rate"] is not None else "n/a"
        rc = f"{b['realized_close_pct_mean']:+.2f}%" if b["realized_close_pct_mean"] is not None else "n/a"
        mf = f"{b['max_favorable_pct_mean']:+.2f}%" if b["max_favorable_pct_mean"] is not None else "n/a"
        print(f"  {str(H)+' bar':<9}{b['scored']:>7}{b['censored']:>10}{thr:>12}{rc:>16}{mf:>15}")
    print("=" * 92)
    print("Read: target_hit vs the ~{}% estimate is the real edge test. max_favorable "
          "shows if the move\nexists intraday-to-horizon even when the daily CLOSE didn't "
          "capture it. High censored = too recent.".format(
              int((agg['estimated_hit_rate_mean'] or 0) * 100)))
    print("=" * 92)


def main() -> int:
    ap = argparse.ArgumentParser(description="MR daily-bar horizon validator (read-only IB)")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--duration", default="90 D", help="IB historical duration")
    ap.add_argument("--horizons", default="1,2,3,5,8")
    ap.add_argument("--no-write", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    horizons = [int(x) for x in a.horizons.split(",") if x.strip()]
    if not TRIGGER_FILE.exists():
        print(f"[HORIZON] {TRIGGER_FILE} not found"); return 1

    rows = [json.loads(l) for l in TRIGGER_FILE.read_text().splitlines() if l.strip()]
    entries = confirmed_entries(rows)
    symbols = sorted({e["symbol"] for e in entries})
    print(f"[HORIZON] {len(entries)} confirmed entries across {len(symbols)} symbols")

    try:
        bars = load_bars_ibkr(symbols, a.duration)
    except Exception as e:
        print(f"[HORIZON] IB connection/load failed: {e}")
        print("[HORIZON] Is IB Gateway up on the configured IB_HOST:IB_PORT? Aborting.")
        return 1

    evals = [evaluate(e, bars.get(e["symbol"], []), horizons) for e in entries]
    agg = aggregate(evals, horizons, entries)
    result = {"generated": datetime.now().isoformat(), "duration": a.duration,
              "horizons": horizons, "aggregate": agg, "entries": evals}
    if not a.no_write:
        OUT_FILE.write_text(json.dumps(result, indent=2))
    print_summary(agg, horizons)
    if not a.no_write:
        print(f"wrote {OUT_FILE.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
