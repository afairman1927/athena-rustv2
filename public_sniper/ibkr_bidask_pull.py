#!/usr/bin/env python3
"""
IBKR Bid/Ask Puller  (public_sniper/ibkr_bidask_pull.py)
========================================================
Pulls REAL historical tick-level bid/ask for an option from IBKR — the data
Public's API can't give (it only serves live snapshots + OHLC bars). Option
NBBO is market-wide, so this is a valid quote stream for the fill-quality study
even though fills would ultimately land on Public. READ-ONLY market data.

Writes public_sniper/_quote_stream/ibkr_<SYMBOL>_<STRIKE><R>_<EXP>.jsonl with
{"t":epoch,"bid":..,"ask":..} per tick, ready for fill_quality_probe.py.

  python ibkr_bidask_pull.py --symbol SPY --right C --expiry 20260724 --ticks 1000
  python ibkr_bidask_pull.py --symbol SPX --exchange CBOE --tclass SPXW --step 5
Env: IB_HOST, IB_PORT (default 127.0.0.1:4002), IBKR_PULL_CLIENT_ID.
"""
from __future__ import annotations
import argparse, json, os, random, sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE.parent / "brain") not in sys.path:
    sys.path.insert(0, str(HERE.parent / "brain"))     # ib_conn lives in brain/
STREAM_DIR = HERE / "_quote_stream"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="SPY")
    ap.add_argument("--right", default="C")
    ap.add_argument("--expiry", default="20260724")        # YYYYMMDD
    ap.add_argument("--exchange", default="SMART")          # SPX/XSP: CBOE
    ap.add_argument("--tclass", default="")                # SPX weeklys: SPXW
    ap.add_argument("--step", type=float, default=1.0)      # strike step (SPY 1, SPX 5)
    ap.add_argument("--strike", type=float, default=0.0)    # 0 = auto ATM from spot
    ap.add_argument("--ticks", type=int, default=1000)
    ap.add_argument("--what", default="BID_ASK", choices=["BID_ASK", "TRADES"],
                    help="BID_ASK quote stream, or TRADES time&sales prints")
    ap.add_argument("--end", default="", help="endDateTime as epoch seconds ('' = now) for tick pulls")
    ap.add_argument("--bars", action="store_true", help="pull BID_ASK bars over a window (reqHistoricalData)")
    ap.add_argument("--barsize", default="30 secs")
    ap.add_argument("--duration", default="7200 S")
    ap.add_argument("--underlying-index", action="store_true", help="underlying is an INDEX (SPX/XSP)")
    a = ap.parse_args()

    from ib_conn import IB, Stock, Option, Index
    host = os.getenv("IB_HOST", "127.0.0.1"); port = int(os.getenv("IB_PORT", "4002"))
    cid = int(os.getenv("IBKR_PULL_CLIENT_ID", str(random.randint(9930, 9959))))
    ib = IB()
    print(f"[PULL] connecting IB {host}:{port} cid={cid}")
    ib.connect(host, port, clientId=cid, timeout=15)
    try:
        # ---- underlying spot (for ATM auto) ----
        und = Index(a.symbol, a.exchange if a.underlying_index else "CBOE", "USD") if a.underlying_index \
              else Stock(a.symbol, "SMART", "USD")
        ib.qualifyContracts(und)
        strike = a.strike
        if strike <= 0:
            bars = ib.reqHistoricalData(und, endDateTime="", durationStr="2 D",
                                        barSizeSetting="1 day", whatToShow="TRADES",
                                        useRTH=True, formatDate=1)
            spot = bars[-1].close if bars else 0
            strike = round(spot / a.step) * a.step
            print(f"[PULL] {a.symbol} spot~{spot:.2f} -> ATM strike {strike}")

        opt = Option(a.symbol, a.expiry, strike, a.right, a.exchange, multiplier="100",
                     currency="USD", tradingClass=(a.tclass or a.symbol))
        q = ib.qualifyContracts(opt)
        if not q:
            print(f"[PULL] could not qualify {a.symbol} {strike}{a.right} {a.expiry} on {a.exchange}. "
                  f"Check strike/expiry/exchange (SPX needs --exchange CBOE --tclass SPXW --step 5)."); return 1
        print(f"[PULL] qualified {opt.localSymbol or opt.symbol} conId={opt.conId}")

        if a.bars:  # BID_ASK bars over a window (open=avg bid, close=avg ask per IB)
            bars = ib.reqHistoricalData(opt, endDateTime="", durationStr=a.duration,
                                        barSizeSetting=a.barsize, whatToShow="BID_ASK",
                                        useRTH=True, formatDate=2)
            rows = [{"t": float(b.date), "bid": round(b.open, 4), "ask": round(b.close, 4)}
                    for b in bars if b.open > 0 and b.close >= b.open]
            if not rows:
                print("[PULL] 0 BID_ASK bars."); return 1
            STREAM_DIR.mkdir(exist_ok=True)
            fp = STREAM_DIR / f"ibkr_{a.symbol}_{int(strike)}{a.right}_{a.expiry}_babars.jsonl"
            fp.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
            print(f"[PULL] wrote {len(rows)} BID_ASK bars ({a.barsize}) over {a.duration} -> {fp.name}")
            print(f"[PULL] span {rows[0]['t']:.0f}..{rows[-1]['t']:.0f}")
            return 0
        _end = datetime.fromtimestamp(float(a.end)) if a.end else datetime.now()
        ticks = ib.reqHistoricalTicks(opt, startDateTime="", endDateTime=_end,
                                      numberOfTicks=min(a.ticks, 1000), whatToShow=a.what,
                                      useRth=True, ignoreSize=False)
        rows = []
        for t in ticks:
            ts = getattr(t, "time", None)
            tsec = ts.timestamp() if hasattr(ts, "timestamp") else 0
            if a.what == "BID_ASK":
                b = float(getattr(t, "priceBid", 0) or 0); k = float(getattr(t, "priceAsk", 0) or 0)
                if b > 0 and k >= b:
                    rows.append({"t": tsec, "bid": round(b, 4), "ask": round(k, 4)})
            else:  # TRADES
                p = float(getattr(t, "price", 0) or 0); sz = getattr(t, "size", 0)
                if p > 0:
                    rows.append({"t": tsec, "price": round(p, 4), "size": sz})
        if not rows:
            print(f"[PULL] 0 usable {a.what} ticks (no option data permission? empty history?)."); return 1
        STREAM_DIR.mkdir(exist_ok=True)
        suffix = "" if a.what == "BID_ASK" else "_trades"
        fp = STREAM_DIR / f"ibkr_{a.symbol}_{int(strike)}{a.right}_{a.expiry}{suffix}.jsonl"
        fp.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        import statistics as st
        if a.what == "BID_ASK":
            spreads = [r["ask"] - r["bid"] for r in rows]
            print(f"[PULL] wrote {len(rows)} bid/ask ticks -> {fp.name}")
            print(f"[PULL] spread: median ${st.median(spreads):.2f}  "
                  f"({st.median([(r['ask']-r['bid'])/((r['ask']+r['bid'])/2)*100 for r in rows]):.1f}% of mid)")
        else:
            print(f"[PULL] wrote {len(rows)} trade prints -> {fp.name}")
            print(f"[PULL] trades span {rows[0]['t']:.0f}..{rows[-1]['t']:.0f}  "
                  f"price {min(r['price'] for r in rows):.2f}..{max(r['price'] for r in rows):.2f}")
        return 0
    finally:
        try: ib.disconnect()
        except Exception: pass


if __name__ == "__main__":
    raise SystemExit(main())
