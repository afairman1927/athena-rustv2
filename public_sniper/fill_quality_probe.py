#!/usr/bin/env python3
"""
Fill-Quality Probe  (public_sniper/fill_quality_probe.py)
=========================================================
The honest scorer for the spread-capture thesis. Replays a captured bid/ask
stream through the limit_ladder at many entry points and measures — with NO
orders and NO assumptions:

  fill_rate        of ladder attempts, how many actually fill?
  edge_vs_mid      when filled, how far BELOW the mid did we buy (above for sell)?
  post_fill_edge   mark the fill to the mid K ticks LATER — this folds in
                   ADVERSE SELECTION. Positive => we kept the discount; negative
                   => we got picked off (the market moved against us after fill).
  net_capture      mean post_fill_edge in $/contract (x100). THE number.

A resting BUY fills when the market ticks up through our price (bid > limit) or a
seller crosses to us (ask <= limit). This is the same honest model the ladder's
own simulator uses. Stream = JSONL of {"bid":..,"ask":..[,"t":..]} per line.

  python fill_quality_probe.py --stream <file.jsonl> [--side BUY] [--tick 0.10] [--lookahead 12]
  python fill_quality_probe.py --self-test
"""
from __future__ import annotations
import argparse, json, statistics as st
from pathlib import Path
from limit_ladder import LimitLadder, LadderConfig

REPO = Path(__file__).resolve().parent.parent
OUT = REPO / "_fill_quality.json"


def load_stream(path: Path) -> list[tuple]:
    out = []
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
            b, a = float(d["bid"]), float(d["ask"])
            if b > 0 and a >= b:
                out.append((b, a))
        except Exception:
            pass
    return out


def run_trial(cfg: LadderConfig, quotes: list[tuple], start: int, lookahead: int) -> dict | None:
    """One ladder attempt beginning at index `start`. Returns fill/abandon result."""
    lad = LimitLadder(cfg)
    buy = cfg.side.upper() == "BUY"
    prev = None
    for k in range(start, len(quotes)):
        bid, ask = quotes[k]
        if prev is not None:
            # HONEST (conservative) top-of-book fill: a resting BUY is hit only when
            # the OFFER crosses down to our bid (ask <= limit); a SELL only when a
            # BID lifts to our ask (bid >= limit). The market moving AWAY from a
            # resting order does NOT fill it — it strands it (that was the bug that
            # fabricated edge in a trending tape). CAVEAT: quotes can't see marketable
            # prints that hit a resting order without moving the quote, so this
            # UNDER-counts fills — a true fill measure needs TRADE prints, not just BBO.
            filled = (ask <= prev) if buy else (bid >= prev)
            if filled:
                mid = (bid + ask) / 2.0
                edge = (mid - prev) if buy else (prev - mid)
                # adverse selection: mark to the mid `lookahead` ticks later
                j = min(k + lookahead, len(quotes) - 1)
                lb, la = quotes[j]
                later_mid = (lb + la) / 2.0
                post = (later_mid - prev) if buy else (prev - later_mid)
                return {"filled": True, "edge_vs_mid": edge, "post_fill_edge": post}
        a = lad.reprice(bid, ask)
        if a["action"] == "abandon":
            return {"filled": False}
        prev = a["price"]
    return None   # ran off the end, inconclusive


def probe(quotes: list[tuple], side="BUY", tick=0.10, lookahead=12, stride=3) -> dict:
    cfg = LadderConfig(side=side, tick=tick)
    trials = [run_trial(cfg, quotes, i, lookahead) for i in range(0, max(1, len(quotes) - lookahead), stride)]
    trials = [t for t in trials if t is not None]
    fills = [t for t in trials if t["filled"]]
    edge = [t["edge_vs_mid"] for t in fills]
    post = [t["post_fill_edge"] for t in fills]
    return {
        "ticks_in_stream": len(quotes),
        "attempts": len(trials),
        "fills": len(fills),
        "fill_rate": round(len(fills) / len(trials), 3) if trials else None,
        "edge_vs_mid_mean": round(st.mean(edge), 4) if edge else None,
        "edge_vs_mid_$per_contract": round(st.mean(edge) * 100, 2) if edge else None,
        "post_fill_edge_mean": round(st.mean(post), 4) if post else None,
        "net_capture_$per_contract": round(st.mean(post) * 100, 2) if post else None,
        "pct_fills_kept_edge": round(sum(p > 0 for p in post) / len(post), 3) if post else None,
        "verdict": _verdict(post),
    }


def _verdict(post: list[float]) -> str:
    if not post:
        return "no fills — ladder never got filled (too passive / illiquid)"
    m = st.mean(post)
    if m > 0.02:
        return f"POSITIVE net capture (+${m*100:.0f}/contract after adverse selection)"
    if m > -0.02:
        return "~BREAKEVEN after adverse selection (spread captured ~= picked off)"
    return f"NEGATIVE — adverse selection eats the capture (${m*100:.0f}/contract)"


def self_test() -> int:
    p = f = 0
    def ck(n, c):
        nonlocal p, f; p += c; f += (not c); print(f"  {'PASS' if c else 'FAIL'} {n}")
    # normal 2-sided market (ask always above mid): a mid-capped passive ladder
    # can almost never fill — that IS the honest finding, not a bug.
    q = [(1.00, 1.20), (1.01, 1.21), (1.00, 1.20), (0.99, 1.19)] * 6
    r = probe(q, side="BUY", tick=0.01, lookahead=3, stride=2)
    ck("passive ladder rarely fills a 2-sided market", (r["fill_rate"] or 0) < 0.2)
    # spread collapse: the offer crosses down to our resting bid -> a real fill
    q2 = [(1.00, 1.20), (1.00, 1.00), (1.00, 1.20)]
    r2 = probe(q2, side="BUY", tick=0.01, lookahead=1, stride=1)
    ck("fills only when the offer crosses to our bid", (r2["fills"] or 0) >= 1)
    print(f"\n{p} passed, {f} failed")
    print("  sample:", json.dumps(r))
    return 0 if f == 0 else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stream")
    ap.add_argument("--side", default="BUY")
    ap.add_argument("--tick", type=float, default=0.10)
    ap.add_argument("--lookahead", type=int, default=12)
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    if not a.stream:
        print("need --stream <file.jsonl>  (or --self-test)"); return 2
    quotes = load_stream(Path(a.stream))
    if len(quotes) < 5:
        print(f"stream has only {len(quotes)} usable ticks — need a longer capture"); return 1
    r = probe(quotes, side=a.side, tick=a.tick, lookahead=a.lookahead)
    r["stream"] = str(a.stream)
    OUT.write_text(json.dumps(r, indent=2))
    print(json.dumps(r, indent=2))
    print("\n=>", r["verdict"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
