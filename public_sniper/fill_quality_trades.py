#!/usr/bin/env python3
"""
Trade-based Fill Quality  (public_sniper/fill_quality_trades.py)
===============================================================
The rigorous version. Quotes alone can't see when a resting order is HIT — a
marketable trade fills you without moving the quoted BBO. So this merges a
BID_ASK timeline (bars) with actual TRADE prints (time & sales) and asks the
honest question: if you rest passively at the touch, do real trades hit you,
and do you keep the spread or get run over (adverse selection)?

Fill model (conservative, queue-agnostic):
  rest a BUY at the prevailing BID B: a trade printing at price <= B hits you
      -> fill at B, entry capture = mid - B, then mark to the mid `hold_sec`
         later (adverse selection).
  rest a SELL at the prevailing ASK A: a trade at price >= A hits you -> fill
      at A, capture = A - mid, mark forward likewise.

  python fill_quality_trades.py --bars <babars.jsonl> --trades <trades.jsonl> [--hold 120]
"""
from __future__ import annotations
import argparse, json, statistics as st
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
OUT = REPO / "_fill_quality_trades.json"


def load(path):
    return [json.loads(l) for l in Path(path).read_text().splitlines() if l.strip()]


def bar_at(bars, t):
    """last bar with bar['t'] <= t (bars sorted ascending)."""
    lo, hi, res = 0, len(bars) - 1, None
    while lo <= hi:
        m = (lo + hi) // 2
        if bars[m]["t"] <= t:
            res = bars[m]; lo = m + 1
        else:
            hi = m - 1
    return res


def analyze(bars, trades, hold_sec=120):
    bars = sorted(bars, key=lambda b: b["t"])
    t0, t1 = bars[0]["t"], bars[-1]["t"]
    tr = [x for x in trades if t0 <= x["t"] <= t1]
    buy = {"hits": [], "post": []}
    sell = {"hits": [], "post": []}
    for x in tr:
        b = bar_at(bars, x["t"])
        if not b:
            continue
        B, A = b["bid"], b["ask"]; M = (B + A) / 2.0
        later = bar_at(bars, x["t"] + hold_sec) or bars[-1]
        lm = (later["bid"] + later["ask"]) / 2.0
        if x["price"] <= B:                    # a print at/through the bid hits a resting buy
            buy["hits"].append(M - B); buy["post"].append(lm - B)
        if x["price"] >= A:                    # a print at/through the ask hits a resting sell
            sell["hits"].append(A - M); sell["post"].append(A - lm)

    def agg(side, name):
        h, p = side["hits"], side["post"]
        return {
            "side": name, "trades_in_window": len(tr),
            "fills": len(h),
            "hit_rate_of_trades": round(len(h) / len(tr), 3) if tr else None,
            "entry_capture_$per_contract": round(st.mean(h) * 100, 2) if h else None,
            "net_after_adverse_$per_contract": round(st.mean(p) * 100, 2) if p else None,
            "pct_kept_edge": round(sum(v > 0 for v in p) / len(p), 3) if p else None,
        }
    return {"window_sec": round(t1 - t0), "bars": len(bars),
            "buy": agg(buy, "BUY@bid"), "sell": agg(sell, "SELL@ask")}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bars", required=True)
    ap.add_argument("--trades", required=True)
    ap.add_argument("--hold", type=int, default=120)
    a = ap.parse_args()
    res = analyze(load(a.bars), load(a.trades), a.hold)
    OUT.write_text(json.dumps(res, indent=2))
    print(json.dumps(res, indent=2))
    for s in (res["buy"], res["sell"]):
        net = s["net_after_adverse_$per_contract"]
        tag = ("POSITIVE" if (net or -1) > 2 else "~BREAKEVEN" if net is not None and net > -2
               else "NEGATIVE" if net is not None else "NO FILLS")
        print(f"=> {s['side']}: {s['fills']} fills of {s['trades_in_window']} trades "
              f"({s['hit_rate_of_trades']}); net ${net}/contract -> {tag}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
