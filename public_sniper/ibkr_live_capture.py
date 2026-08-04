#!/usr/bin/env python3
"""
IBKR Live Tape Capture + Fill Quality  (public_sniper/ibkr_live_capture.py)
==========================================================================
The RIGHT way to run the spread-capture fill test — live, at the open, not
reconstructed from history. Subscribes to a near-ATM SPX option's real-time
feed and records bid/ask/last/volume as one aligned tape, then measures, from
REAL trade prints, whether a passive resting order gets hit and keeps the
spread or is adverse-selected. READ-ONLY market data. No orders.

Why live beats historical: quotes + trades come off the SAME stream, dense and
time-aligned — no 1000-tick paging, no sparse-trade mismatch, no after-hours
bar hangs (all of which blocked the historical reconstruction).

  python ibkr_live_capture.py --minutes 45 --strikes 2         # run at 09:30
  python ibkr_live_capture.py --self-test                      # offline logic test
Env: IB_HOST, IB_PORT (default 127.0.0.1:4002), LIVE_CAP_CLIENT_ID.
"""
from __future__ import annotations
import argparse, json, os, random, sys, time, statistics as st
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
HERE = Path(__file__).resolve().parent
REPO = HERE.parent
if str(REPO / "brain") not in sys.path:
    sys.path.insert(0, str(REPO / "brain"))
TAPE_DIR = HERE / "_live_tape"
RESULT = REPO / "_live_fill_quality.json"


# ── Fill-quality analysis on an aligned tape (unit-testable, no IB) ──────────
def analyze_tape(tape: list[dict], hold_sec: float = 120) -> dict:
    """tape: [{t,bid,ask,last,volume}] ascending. A trade = a volume increase;
    it printed at `last`. Resting BUY@bid fills if last<=bid; SELL@ask if last>=ask."""
    buy_e, buy_p, sell_e, sell_p = [], [], [], []
    trades = 0
    prev_vol = None
    for i, r in enumerate(tape):
        vol = r.get("volume")
        traded = prev_vol is not None and vol is not None and vol > prev_vol
        prev_vol = vol if vol is not None else prev_vol
        if not traded:
            continue
        B, A, P = r["bid"], r["ask"], r.get("last")
        if not (B > 0 and A >= B and P):
            continue
        trades += 1
        M = (B + A) / 2.0
        # mid hold_sec later (adverse selection)
        lm = M
        for j in range(i, len(tape)):
            if tape[j]["t"] >= r["t"] + hold_sec:
                lm = (tape[j]["bid"] + tape[j]["ask"]) / 2.0; break
        if P <= B:
            buy_e.append(M - B); buy_p.append(lm - B)
        if P >= A:
            sell_e.append(A - M); sell_p.append(A - lm)

    def agg(name, e, p):
        return {"side": name, "fills": len(e),
                "entry_capture_$per_contract": round(st.mean(e) * 100, 2) if e else None,
                "net_after_adverse_$per_contract": round(st.mean(p) * 100, 2) if p else None,
                "pct_kept_edge": round(sum(v > 0 for v in p) / len(p), 3) if p else None}
    return {"ticks": len(tape), "trades_detected": trades,
            "buy": agg("BUY@bid", buy_e, buy_p), "sell": agg("SELL@ask", sell_e, sell_p)}


def _verdict(a: dict) -> str:
    out = []
    for s in (a["buy"], a["sell"]):
        n = s["net_after_adverse_$per_contract"]
        tag = ("NO FILLS" if n is None else "POSITIVE" if n > 2 else
               "~BREAKEVEN" if n > -2 else "NEGATIVE")
        out.append(f"{s['side']}: {s['fills']} fills, net ${n}/contract -> {tag}")
    return " | ".join(out)


# ── Live capture ─────────────────────────────────────────────────────────────
def capture(minutes: float, strikes: int, expiry: str, mdtype: int) -> int:
    from ib_conn import IB, Index, Option
    host = os.getenv("IB_HOST", "127.0.0.1"); port = int(os.getenv("IB_PORT", "4002"))
    cid = int(os.getenv("LIVE_CAP_CLIENT_ID", str(random.randint(9900, 9929))))
    ib = IB()
    print(f"[LIVE] connecting IB {host}:{port} cid={cid}")
    ib.connect(host, port, clientId=cid, timeout=15)
    ib.reqMarketDataType(mdtype)   # 1=live, 3=delayed (fallback)
    try:
        spx = Index("SPX", "CBOE", "USD"); ib.qualifyContracts(spx)
        st_ = ib.reqMktData(spx, "", True, False); ib.sleep(2.0)
        spot = st_.last or st_.close or 0
        if not spot:
            bars = ib.reqHistoricalData(spx, "", "1 D", "1 day", "TRADES", True, 1)
            spot = bars[-1].close if bars else 0
        atm = round(spot / 5) * 5
        print(f"[LIVE] SPX~{spot:.0f} ATM {atm} exp {expiry}")
        opts = []
        for k in range(-strikes, strikes + 1):
            o = Option("SPX", expiry, atm + 5 * k, "C", "CBOE", multiplier="100",
                       currency="USD", tradingClass="SPXW")
            if ib.qualifyContracts(o):
                o_ticker = ib.reqMktData(o, "233", False, False)   # 233=RTVolume (last+size+vol)
                opts.append((o, o_ticker))
        if not opts:
            print("[LIVE] no options qualified/subscribed."); return 1
        print(f"[LIVE] streaming {len(opts)} strikes for {minutes} min...")
        TAPE_DIR.mkdir(exist_ok=True)
        tapes = {o.localSymbol or f"{o.strike}": [] for o, _ in opts}
        deadline = time.time() + minutes * 60
        while time.time() < deadline:
            ib.sleep(0.25)
            now = time.time()
            for o, tk in opts:
                b, a = tk.bid, tk.ask
                if b and a and b > 0 and a >= b:
                    key = o.localSymbol or f"{o.strike}"
                    tapes[key].append({"t": now, "bid": float(b), "ask": float(a),
                                       "last": float(tk.last) if tk.last else None,
                                       "volume": float(tk.volume) if tk.volume else None})
        # write tapes + analyze the ATM one
        results = {}
        for key, tape in tapes.items():
            if len(tape) < 20:
                continue
            fp = TAPE_DIR / f"{datetime.now(ET):%Y%m%d}_{key.replace(' ', '')}.jsonl"
            fp.write_text("\n".join(json.dumps(r) for r in tape) + "\n")
            results[key] = analyze_tape(tape)
        RESULT.write_text(json.dumps(results, indent=2))
        for key, r in results.items():
            print(f"[LIVE] {key}: {r['ticks']} ticks, {r['trades_detected']} trades -> {_verdict(r)}")
        print(f"[LIVE] wrote tapes -> {TAPE_DIR}  result -> {RESULT.name}")
        return 0
    finally:
        try: ib.disconnect()
        except Exception: pass


def self_test() -> int:
    p = f = 0
    def ck(n, c):
        nonlocal p, f; p += c; f += (not c); print(f"  {'PASS' if c else 'FAIL'} {n}")
    # tape: a trade prints AT the bid (hits a resting buy), then mid drifts down (adverse)
    tape = [
        {"t": 0, "bid": 1.00, "ask": 1.10, "last": 1.05, "volume": 100},
        {"t": 1, "bid": 1.00, "ask": 1.10, "last": 1.00, "volume": 105},   # trade at bid -> buy hit
        {"t": 200, "bid": 0.90, "ask": 1.00, "last": 1.00, "volume": 105}, # no new print; mid dropped -> adverse
    ]
    r = analyze_tape(tape, hold_sec=120)
    ck("detects the trade", r["trades_detected"] == 1)
    ck("buy filled at bid", r["buy"]["fills"] == 1)
    ck("entry capture = mid-bid = +5", abs(r["buy"]["entry_capture_$per_contract"] - 5.0) < 1e-6)
    ck("adverse: net below entry", r["buy"]["net_after_adverse_$per_contract"] < 5.0)
    print(f"\n{p} passed, {f} failed"); return 0 if f == 0 else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=45)
    ap.add_argument("--strikes", type=int, default=2)
    ap.add_argument("--expiry", default=datetime.now(ET).strftime("%Y%m%d"))  # 0DTE
    ap.add_argument("--mdtype", type=int, default=1)
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    return capture(a.minutes, a.strikes, a.expiry, a.mdtype)


if __name__ == "__main__":
    raise SystemExit(main())
