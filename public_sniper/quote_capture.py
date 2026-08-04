#!/usr/bin/env python3
"""
Quote Capture  (public_sniper/quote_capture.py)
===============================================
Records a real bid/ask TIME SERIES for near-ATM SPXW options from Public's
market-data API — the data the fill-quality probe needs and that nothing in the
stack ever collected. READ-ONLY: market data only, no orders.

  POST /userapigateway/marketdata/{accountId}/quotes   {instruments:[{symbol,type}]}

Writes one JSONL per option to public_sniper/_quote_stream/<YYMMDD>_<OSI>.jsonl,
appending {"t":epoch,"bid":..,"ask":..,"bidSize":..,"askSize":..,"mid":..} each poll.

  python quote_capture.py --minutes 30 --interval 3          # capture 30 min, 3s cadence
  python quote_capture.py --once --force                     # single poll, ignore RTH gate (pipe test)
  python quote_capture.py --strikes 3 --expiry 260724        # ATM +/-3 strikes, given expiry

Credentials: loads .env (PUBLIC_API_SECRET_KEY / PUBLIC_SECRET / PUBLIC_API_KEY,
PUBLIC_ACCOUNT_ID) from the repo root and public_sniper/. Fails loud if missing.
"""
from __future__ import annotations
import argparse, json, os, time, sys
from datetime import datetime
from pathlib import Path
from urllib import request as urlreq, error as urlerr
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
HERE = Path(__file__).resolve().parent
REPO = HERE.parent
STREAM_DIR = HERE / "_quote_stream"
API_BASE = "https://api.public.com"


def _load_env():
    for p in (REPO / ".env", HERE / ".env"):
        if p.exists():
            for line in p.read_text().splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env()
SECRET = (os.getenv("PUBLIC_SECRET") or os.getenv("PUBLIC_API_SECRET_KEY")
          or os.getenv("PUBLIC_API_KEY") or "").strip()
ACCOUNT = os.getenv("PUBLIC_ACCOUNT_ID", "5OG40940").strip()
_tok = {"v": None, "exp": 0.0}


def _http(method, path, body=None, auth=True, timeout=15):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json"}
    if auth:
        h["Authorization"] = f"Bearer {_token()}"
    req = urlreq.Request(API_BASE + path, data=data, headers=h, method=method)
    try:
        with urlreq.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode() or "{}")
    except urlerr.HTTPError as e:
        return {"_err": e.code, "body": e.read().decode(errors="replace")[:300]}
    except Exception as e:
        return {"_err": str(e)}


def _token():
    now = time.time()
    if _tok["v"] and now < _tok["exp"] - 60:
        return _tok["v"]
    r = _http("POST", "/userapiauthservice/personal/access-tokens",
              body={"validityInMinutes": 60, "secret": SECRET}, auth=False)
    if not r.get("accessToken"):
        raise SystemExit(f"[CAPTURE] token mint failed: {r}  (is PUBLIC_API_SECRET_KEY set in .env?)")
    _tok["v"] = r["accessToken"]; _tok["exp"] = now + 55 * 60
    return _tok["v"]


def quotes(instruments):
    return _http("POST", f"/userapigateway/marketdata/{ACCOUNT}/quotes",
                 body={"instruments": instruments})


def spx_spot():
    r = quotes([{"symbol": "SPX", "type": "INDEX"}])
    q = (r.get("quotes") or [{}])[0]
    for k in ("last", "bid", "ask"):
        try:
            v = float(q.get(k))
            if v > 0:
                return v
        except Exception:
            pass
    return None


def build_osis(spot, expiry_yymmdd, n):
    atm = round(spot / 5.0) * 5
    strikes = [atm + 5 * k for k in range(-n, n + 1)]
    return [f"SPXW{expiry_yymmdd}C{int(s * 1000):08d}" for s in strikes]


def in_rth(now=None):
    n = now or datetime.now(ET)
    if n.weekday() >= 5:
        return False
    hm = n.hour * 100 + n.minute
    return 930 <= hm <= 1600


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=30)
    ap.add_argument("--interval", type=float, default=3)
    ap.add_argument("--strikes", type=int, default=3)
    ap.add_argument("--expiry", default=datetime.now(ET).strftime("%y%m%d"))  # default 0DTE
    ap.add_argument("--once", action="store_true", help="single poll then exit (pipe test)")
    ap.add_argument("--force", action="store_true", help="ignore RTH gate")
    a = ap.parse_args()

    if not SECRET:
        print("[CAPTURE] no secret in env/.env (PUBLIC_API_SECRET_KEY). Cannot authenticate."); return 2
    if not a.force and not in_rth():
        print(f"[CAPTURE] outside RTH ({datetime.now(ET):%H:%M ET}); quotes are frozen. Use --force to test the pipe."); return 0

    print(f"[CAPTURE] auth ok, account {ACCOUNT}. resolving SPX spot...")
    spot = spx_spot()
    if not spot:
        print("[CAPTURE] could not read SPX spot (market closed or no INDEX perms). Aborting."); return 1
    osis = build_osis(spot, a.expiry, a.strikes)
    print(f"[CAPTURE] SPX~{spot:.0f}  watching {len(osis)} strikes exp {a.expiry}: {osis[0]}..{osis[-1]}")
    STREAM_DIR.mkdir(exist_ok=True)

    deadline = time.time() + a.minutes * 60
    polls = 0
    while True:
        r = quotes([{"symbol": o, "type": "OPTION"} for o in osis])
        if r.get("_err"):
            print(f"[CAPTURE] quotes error: {r}"); return 1
        ts = time.time()
        for q in r.get("quotes", []):
            sym = q.get("instrument", {}).get("symbol")
            try:
                bid, ask = float(q.get("bid")), float(q.get("ask"))
            except Exception:
                continue
            if bid <= 0 or ask < bid:
                continue
            rec = {"t": ts, "bid": bid, "ask": ask,
                   "bidSize": q.get("bidSize"), "askSize": q.get("askSize"),
                   "mid": round((bid + ask) / 2, 4)}
            fp = STREAM_DIR / f"{a.expiry}_{sym}.jsonl"
            with open(fp, "a") as f:
                f.write(json.dumps(rec) + "\n")
        polls += 1
        if polls % 10 == 0 or a.once:
            print(f"[CAPTURE] poll {polls} @ {datetime.now(ET):%H:%M:%S ET}")
        if a.once or time.time() >= deadline:
            break
        time.sleep(a.interval)
    print(f"[CAPTURE] done: {polls} polls -> {STREAM_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
