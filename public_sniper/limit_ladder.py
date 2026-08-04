#!/usr/bin/env python3
"""
Limit Ladder — the "assisted breath" execution engine  (public_sniper/limit_ladder.py)
======================================================================================
A passive-first limit-order pricer for Public.com options fills. It prices like a
liquidity provider, not a taker:

  BUY:  start at the BID. Climb toward the MID fast at first, then EASE OFF so you
        are crawling by the time you approach the mid. NEVER cross the mid (hard
        cap, per Public_Trading_Preferences). If the BID is RISING, follow it up a
        few ticks (ride the lifting quote). The moment the breath stalls (bid stops
        rising / starts falling, or you've crawled at the mid past patience),
        ABANDON the breath — cancel and, if configured, start a fresh one.
  SELL: the mirror image — start at the ASK, ease down toward the mid, follow a
        falling ask, never cross the mid.

Each order attempt is one "breath": inhale from bid toward mid, follow the rise,
let go before straining. This is a COST/FILL layer, not an edge — it makes fills
cheaper (capturing part of the spread) but predicts nothing. Its whole value is
measurable: did it fill BELOW the mid, and how often did it fail to fill at all?
The simulator below scores exactly that against a replayed quote stream.

  python limit_ladder.py --self-test        # offline unit tests
  python limit_ladder.py --demo             # watch it breathe on synthetic quotes
"""
from __future__ import annotations
import argparse
from dataclasses import dataclass, field


def round_to_tick(x: float, tick: float) -> float:
    return round(round(x / tick) * tick, 4)


@dataclass
class LadderConfig:
    side: str = "BUY"          # BUY | SELL
    tick: float = 0.05         # price increment (SPX: 0.05 <3.00, 0.10 >=3.00)
    ease: float = 0.35         # fraction of remaining gap-to-mid closed per breath (ease-out)
    chase_ticks: int = 3       # how many ticks to follow a rising bid (BUY) / falling ask (SELL)
    patience: int = 4          # breaths allowed crawling at the mid before abandoning
    max_breaths: int = 40      # hard stop on a single attempt
    start_offset_ticks: int = 0  # start N ticks inside the bid (0 = exactly at bid)


@dataclass
class LadderState:
    limit: float | None = None
    last_ref: float | None = None      # last bid (BUY) / ask (SELL) seen, for momentum
    breaths: int = 0
    crawl_breaths: int = 0             # consecutive breaths parked within a tick of mid
    done: bool = False
    reason: str = ""
    history: list = field(default_factory=list)


class LimitLadder:
    """Stateful across reprice() calls. Feed it fresh (bid, ask) each 'breath';
    it returns the limit to rest, or signals abandon. Never crosses the mid."""

    def __init__(self, cfg: LadderConfig):
        self.cfg = cfg
        self.s = LadderState()

    def _mid(self, bid: float, ask: float) -> float:
        return round_to_tick((bid + ask) / 2.0, self.cfg.tick)

    def reprice(self, bid: float, ask: float) -> dict:
        c, s = self.cfg, self.s
        if s.done:
            return {"action": "done", "reason": s.reason, "price": s.limit}
        s.breaths += 1
        mid = self._mid(bid, ask)
        t = c.tick
        buy = c.side.upper() == "BUY"
        ref = bid if buy else ask                      # the side we track for momentum

        if s.breaths > c.max_breaths:
            return self._abandon("max breaths reached", mid)

        # ---- first breath: anchor at the (offset) bid/ask --------------------
        if s.limit is None:
            s.limit = (round_to_tick(bid + c.start_offset_ticks * t, t) if buy
                       else round_to_tick(ask - c.start_offset_ticks * t, t))
            s.last_ref = ref
            return self._post(bid, ask, mid, "anchor")

        rising = ref > s.last_ref                        # bid rising (BUY) / ask falling handled below
        falling = ref < s.last_ref
        if not buy:
            rising, falling = (ref < s.last_ref), (ref > s.last_ref)  # SELL: "good" momentum = ask falling
        s.last_ref = ref

        # ---- momentum: follow the lifting quote a few ticks ------------------
        if rising:
            if buy:
                target = min(mid, ref + c.chase_ticks * t)      # chase up, capped at mid
                s.limit = max(s.limit, round_to_tick(target, t))
            else:
                target = max(mid, ref - c.chase_ticks * t)      # chase down, capped at mid
                s.limit = min(s.limit, round_to_tick(target, t))
            s.crawl_breaths = 0
            return self._post(bid, ask, mid, "chase")

        # ---- the breath stalled or reversed: abandon -------------------------
        if falling:
            return self._abandon("quote reversed — breath stalled", mid)

        # ---- passive ease-out toward the mid (decelerating crawl) ------------
        gap = mid - s.limit if buy else s.limit - mid
        if abs(gap) <= t + 1e-9:
            # parked within a tick of the mid: crawl, then run out of patience
            s.crawl_breaths += 1
            if s.crawl_breaths >= c.patience:
                return self._abandon("crawled at mid, no fill", mid)
            return self._post(bid, ask, mid, "crawl")
        step = max(t, round_to_tick(abs(gap) * c.ease, t))       # ease-out, min one tick
        s.limit = round_to_tick(s.limit + step if buy else s.limit - step, t)
        # never cross the mid
        s.limit = min(s.limit, mid) if buy else max(s.limit, mid)
        return self._post(bid, ask, mid, "ease")

    def _post(self, bid, ask, mid, phase) -> dict:
        r = {"action": "post", "price": self.s.limit, "phase": phase,
             "bid": bid, "ask": ask, "mid": mid, "breath": self.s.breaths}
        self.s.history.append(r)
        return r

    def _abandon(self, reason, mid) -> dict:
        self.s.done = True
        self.s.reason = reason
        r = {"action": "abandon", "reason": reason, "price": self.s.limit,
             "mid": mid, "breath": self.s.breaths}
        self.s.history.append(r)
        return r


# ── Quote-replay simulator (measures fill quality, no orders) ────────────────
def simulate(cfg: LadderConfig, quotes: list[tuple]) -> dict:
    """quotes: [(bid, ask), ...] one per breath. A resting BUY fills when the ask
    drops to <= our limit (a seller meets our price); SELL fills when bid >= limit.
    Fill price = our limit (we posted it). Returns fill quality vs mid and vs taker."""
    lad = LimitLadder(cfg)
    buy = cfg.side.upper() == "BUY"
    prev = None                       # limit resting from the PREVIOUS breath
    for bid, ask in quotes:
        # A resting order fills against the CURRENT quote before we reprice it.
        # BUY at prev fills if the market ticks UP through it (bid > prev) or a
        # seller crosses down to it (ask <= prev). SELL is the mirror. Equality
        # at the touch = still queued, not filled (honest about adverse selection).
        if prev is not None:
            filled = (bid > prev or ask <= prev) if buy else (ask < prev or bid >= prev)
            if filled:
                mid = (bid + ask) / 2.0
                taker = ask if buy else bid            # cost of just crossing the spread
                edge_vs_mid = (mid - prev) if buy else (prev - mid)     # + = better than mid
                saved = (taker - prev) if buy else (prev - taker)       # + = saved vs taker
                return {"filled": True, "fill_price": round(prev, 4),
                        "mid_at_fill": round(mid, 4),
                        "edge_vs_mid": round(edge_vs_mid, 4),
                        "saved_vs_taker": round(saved, 4),
                        "breaths": lad.s.breaths, "history": lad.s.history}
        a = lad.reprice(bid, ask)
        if a["action"] == "abandon":
            return {"filled": False, "reason": a["reason"], "breaths": lad.s.breaths,
                    "history": lad.s.history}
        prev = a["price"]
    return {"filled": False, "reason": "quote stream ended", "breaths": lad.s.breaths,
            "history": lad.s.history}


def _demo():
    print("BREATH 1 — bid lifts, ladder chases and fills below mid:")
    q = [(1.00, 1.20), (1.02, 1.20), (1.05, 1.21), (1.08, 1.22), (1.10, 1.16)]
    r = simulate(LadderConfig(side="BUY", tick=0.01, chase_ticks=3), q)
    for h in r["history"]:
        print(f"   breath {h['breath']:>2} {h['action']:<7} {h.get('phase',''):<6} "
              f"limit={h['price']:.2f}  (bid {h.get('bid','-')}, ask {h.get('ask','-')}, mid {h.get('mid','-')})")
    print(f"   => {r}\n")

    print("BREATH 2 — bid stalls then slips, ladder abandons (no overpay):")
    q = [(1.00, 1.20), (1.00, 1.20), (1.00, 1.19), (0.99, 1.19)]
    r = simulate(LadderConfig(side="BUY", tick=0.01), q)
    for h in r["history"]:
        print(f"   breath {h['breath']:>2} {h['action']:<7} {h.get('phase',''):<6} limit={h['price']:.2f}")
    print(f"   => filled={r['filled']} reason={r.get('reason')}")


def _self_test() -> int:
    p = f = 0
    def ck(n, c):
        nonlocal p, f; p += c; f += (not c); print(f"  {'PASS' if c else 'FAIL'} {n}")

    lad = LimitLadder(LadderConfig(side="BUY", tick=0.01))
    a = lad.reprice(1.00, 1.20)
    ck("anchors at bid", a["price"] == 1.00)
    # static quote: ease-out toward mid 1.10, steps shrink, never crosses
    prices = [a["price"]]
    for _ in range(30):
        a = lad.reprice(1.00, 1.20)
        if a["action"] == "abandon":
            break
        prices.append(a["price"])
    ck("never crosses mid (<=1.10)", max(prices) <= 1.10 + 1e-9)
    steps = [round(prices[i+1]-prices[i], 4) for i in range(len(prices)-1) if prices[i+1] >= prices[i]]
    ck("decelerates (first step >= last)", steps and steps[0] >= steps[-1])
    ck("eventually abandons at mid crawl", lad.s.done)

    # rising bid -> chases up
    lad2 = LimitLadder(LadderConfig(side="BUY", tick=0.01, chase_ticks=3))
    lad2.reprice(1.00, 1.20); a = lad2.reprice(1.06, 1.20)
    ck("chases a rising bid", a["phase"] == "chase" and a["price"] > 1.00)
    ck("chase capped at mid", a["price"] <= 1.13 + 1e-9)

    # falling bid -> abandons
    lad3 = LimitLadder(LadderConfig(side="BUY", tick=0.01))
    lad3.reprice(1.00, 1.20); a = lad3.reprice(0.98, 1.20)
    ck("abandons on falling bid", a["action"] == "abandon")

    # fill accounting: buy fills below mid = positive edge
    r = simulate(LadderConfig(side="BUY", tick=0.01, chase_ticks=3),
                 [(1.00, 1.20), (1.05, 1.21), (1.08, 1.09)])
    ck("fills and beats mid", r["filled"] and r["edge_vs_mid"] > 0)

    print(f"\n{p} passed, {f} failed")
    return 0 if f == 0 else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--demo", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        return _self_test()
    if a.demo:
        _demo(); return 0
    ap.print_help(); return 0


if __name__ == "__main__":
    raise SystemExit(main())
