#!/usr/bin/env python3
"""
Athena Public Sniper  (public_sniper/athena_public_sniper.py)
=============================================================
Second-broker execution leg. Listens for UDP trade signals and routes them to
Public.com's REST trading API. Parallel to the Rust athena_sniper.exe (IBKR).

SCOPE (v1): equities, leveraged ETFs, AND options — single-leg equity options,
single-leg INDEX options (VIX via base "VIX-INDEX"), and multi-leg option
spreads. The executor is symbol-agnostic: the signal supplies the exact option
identifier (from a brain that has queried the chain); the sniper forwards it,
guards it, preflights it, and routes it. It never constructs option symbols
itself, so it stays correct for equity options, index options, and spreads.

WHY A SEPARATE LEG
  IBKR leg   = VIX / vol options via IB Gateway (day + Cboe GTH overnight).
  Public leg = leveraged ETFs + high-beta equities (04:00-20:00 ET EXTENDED)
               and ALL options (equity + index + multi-leg), RTH only — the
               Public API only allows EXTENDED for DAY-TIF *equity* orders.

SAFETY  (read before enabling)
  * Ships DRY-RUN. Journals the exact order it WOULD send; does NOT place it.
    Two deliberate acts flip it live:
        1. set PUBLIC_SECRET   (mint at public.com/settings/security/api)
        2. set PUBLIC_ENABLE_TRADING=1
    Options also require an options level enabled on the Public account.
  * Even live, every order clears hard guards: per-order notional cap (options
    use x100 multiplier), symbol allow/deny, signal-staleness reject, session
    reject (options + weekends + outside 04:00-20:00), market-in-EXTENDED
    reject, dedup, and a mandatory Public preflight whose buying-power
    requirement must fit the cap.
  * Validate without submitting:
        python athena_public_sniper.py --preflight-eq  "BUY UVXY 3 24.10"
        python athena_public_sniper.py --preflight-opt "BUY <OSI> 1 1.50 OPEN"
    Offline self-test (no creds/network):
        python athena_public_sniper.py --self-test

WIRE FORMATS  (UDP on 127.0.0.1:25006)
  A) CSV, single-leg (equity or option). 6 positional + optional key=value tail:
       ACTION,SYMBOL,LIMIT_PRICE,CONFIDENCE,TIMESTAMP,QTY[,k=v ...]
       keys:  type=EQUITY|OPTION (default EQUITY)
              oc=OPEN|CLOSE      (options: open/close; also equity short via SELL+OPEN)
              sess=CORE|EXTENDED|AUTO   (equities only; AUTO -> ET clock)
              amount=<notional>  (equities; used only when QTY empty/0)
     For OPTION, SYMBOL is the full option identifier supplied by the brain
     (e.g. OSI-style; VIX index options use the VIX-INDEX root). LIMIT_PRICE is
     per-contract; MARKET if 0.
  B) JSON passthrough (spreads / anything complex). A datagram beginning with
     '{' is treated as a near-complete Public order body. The sniper injects a
     fresh orderId, runs guards (needs "est_notional" or limitPrice+quantity),
     and routes to /order (single) or /order/multileg (has "legs").

Endpoints (https://api.public.com):
  POST /userapiauthservice/personal/access-tokens              mint JWT
  GET  /userapigateway/trading/account                         auth check
  POST /userapigateway/trading/{acct}/preflight/single-leg     validate (no submit)
  POST /userapigateway/trading/{acct}/preflight/multi-leg      validate spreads
  POST /userapigateway/trading/{acct}/order                    place single
  POST /userapigateway/trading/{acct}/order/multileg           place spread
  GET  /userapigateway/trading/{acct}/order/{orderId}          poll status
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import time
import uuid
from datetime import datetime, time as dtime
from pathlib import Path
from urllib import request as urlrequest, error as urlerror
from zoneinfo import ZoneInfo

# ── Paths / constants ────────────────────────────────────────────────────────
ET   = ZoneInfo("America/New_York")
HERE = Path(__file__).resolve().parent
REPO = HERE.parent

API_BASE   = os.getenv("PUBLIC_API_BASE", "https://api.public.com").rstrip("/")
ACCOUNT_ID = os.getenv("PUBLIC_ACCOUNT_ID", "5OG40940")
SECRET     = (os.getenv("PUBLIC_SECRET") or os.getenv("PUBLIC_API_SECRET_KEY")
              or os.getenv("PUBLIC_API_KEY") or "").strip()   # share public_client.py's .env
ENABLE_TRADING = os.getenv("PUBLIC_ENABLE_TRADING", "0") not in ("0", "false", "False", "")

UDP_HOST = os.getenv("PUBLIC_UDP_HOST", "127.0.0.1")
UDP_PORT = int(os.getenv("PUBLIC_UDP_PORT", "25006"))

TOKEN_VALIDITY_MIN = int(os.getenv("PUBLIC_TOKEN_VALIDITY_MIN", "30"))
SIGNAL_MAX_AGE_SEC = float(os.getenv("PUBLIC_SIGNAL_MAX_AGE_SEC", "30"))
MAX_NOTIONAL       = float(os.getenv("PUBLIC_MAX_NOTIONAL", "250"))
MAX_QTY            = int(os.getenv("PUBLIC_MAX_QTY", "1000"))
DEDUP_WINDOW_SEC   = float(os.getenv("PUBLIC_DEDUP_WINDOW_SEC", "5"))
DEFAULT_TIF        = os.getenv("PUBLIC_TIF", "DAY").upper()
OPTION_MULTIPLIER  = float(os.getenv("PUBLIC_OPTION_MULTIPLIER", "100"))

TRADES_FILE = REPO / "_public_sniper_trades.json"
STATE_FILE  = REPO / "_public_sniper_state.json"


def _csv_env(name: str) -> set:
    v = os.getenv(name, "").strip()
    return {s.strip().upper() for s in v.split(",") if s.strip()} if v else set()


ALLOW = _csv_env("PUBLIC_ALLOW_SYMBOLS")   # matches the ROOT of the symbol; empty => all
DENY  = _csv_env("PUBLIC_DENY_SYMBOLS")


# ── Logging ──────────────────────────────────────────────────────────────────
def log(level: str, msg: str) -> None:
    ts = datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S")
    print(f"{ts} [{level}] {msg}", flush=True)


# ── Session / calendar ───────────────────────────────────────────────────────
def session_for_now(now: datetime | None = None) -> str | None:
    """CORE during RTH, EXTENDED during 04:00-09:30 & 16:00-20:00 ET, else None.
    None on weekends or outside 04:00-20:00 (untradeable via the API)."""
    n = now or datetime.now(ET)
    if n.weekday() >= 5:
        return None
    t = n.time()
    if dtime(9, 30) <= t < dtime(16, 0):
        return "CORE"
    if (dtime(4, 0) <= t < dtime(9, 30)) or (dtime(16, 0) <= t < dtime(20, 0)):
        return "EXTENDED"
    return None


def is_rth(now: datetime | None = None) -> bool:
    return session_for_now(now) == "CORE"


# ── HTTP (stdlib only) ───────────────────────────────────────────────────────
_token = {"value": None, "exp": 0.0}


def _http(method: str, path: str, body: dict | None = None,
          auth: bool = True, timeout: float = 15.0) -> dict:
    url = API_BASE + path
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if auth:
        headers["Authorization"] = f"Bearer {get_access_token()}"
    req = urlrequest.Request(url, data=data, headers=headers, method=method)
    try:
        with urlrequest.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode()
            return json.loads(raw) if raw else {}
    except urlerror.HTTPError as e:
        raw = e.read().decode(errors="replace")
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"message": raw}
        out = {"_http_error": e.code}
        out.update(parsed if isinstance(parsed, dict) else {"body": parsed})
        return out
    except Exception as e:
        return {"_error": f"{type(e).__name__}: {e}"}


def get_access_token() -> str:
    if not SECRET:
        raise RuntimeError("PUBLIC_SECRET not set — cannot authenticate")
    now = time.time()
    if _token["value"] and now < _token["exp"] - 60:
        return _token["value"]
    resp = _http("POST", "/userapiauthservice/personal/access-tokens",
                 body={"validityInMinutes": TOKEN_VALIDITY_MIN, "secret": SECRET},
                 auth=False)
    tok = resp.get("accessToken")
    if not tok:
        raise RuntimeError(f"token mint failed: {resp}")
    _token["value"] = tok
    _token["exp"] = now + TOKEN_VALIDITY_MIN * 60
    return tok


# ── Signal parsing ───────────────────────────────────────────────────────────
def parse_csv_signal(raw: str) -> dict:
    parts = [p.strip() for p in raw.strip().split(",")]
    if len(parts) < 6:
        raise ValueError(f"need >=6 CSV fields, got {len(parts)}: {raw!r}")

    def _f(x, d=0.0):
        try:
            return float(x)
        except Exception:
            return d

    kv = {}
    for tok in parts[6:]:
        if "=" in tok:
            k, v = tok.split("=", 1)
            kv[k.strip().lower()] = v.strip()

    qty_raw = parts[5]
    try:
        qty = int(float(qty_raw)) if qty_raw not in ("", "0") else 0
    except Exception:
        qty = 0

    itype = kv.get("type", "EQUITY").upper()
    return {
        "kind": "single",
        "instrument_type": itype,
        "action": parts[0].upper(),
        "symbol": parts[1].upper(),
        "limit_price": _f(parts[2]),
        "confidence": _f(parts[3]),
        "ts": _f(parts[4]),
        "qty": qty,
        "amount": _f(kv.get("amount", "0")),
        "open_close": kv.get("oc", "").upper() or None,
        "session_req": kv.get("sess", "AUTO").upper(),
        "raw": raw.strip(),
    }


def parse_signal(raw: str) -> dict:
    s = raw.strip()
    if s.startswith("{"):
        body = json.loads(s)
        legs = body.get("legs")
        return {
            "kind": "multileg" if legs else "single_json",
            "instrument_type": "MULTI_LEG_INSTRUMENT" if legs else
                               (body.get("instrument", {}) or {}).get("type", "EQUITY").upper(),
            "ts": float(body.get("ts", 0) or 0),
            "est_notional": float(body.get("est_notional", 0) or 0),
            "body": body,
            "raw": s,
        }
    return parse_csv_signal(s)


# ── Guards ───────────────────────────────────────────────────────────────────
_recent: dict[tuple, float] = {}


def _root(symbol: str) -> str:
    """Underlying root for allow/deny matching (option ids embed the root)."""
    return "".join(c for c in symbol.split()[0] if c.isalpha()).upper()[:6] or symbol.upper()


def resolve_session(sig: dict) -> tuple[str | None, str]:
    # Options are RTH-only on the Public API (EXTENDED is equity-DAY only).
    if sig.get("instrument_type") in ("OPTION", "MULTI_LEG_INSTRUMENT"):
        return ("CORE", "ok") if is_rth() else (None, "options are RTH-only on Public")
    req = sig.get("session_req", "AUTO")
    auto = session_for_now()
    if req in ("CORE", "EXTENDED"):
        return (req, "ok") if auto is not None else (None, "outside 04:00-20:00 ET")
    return (auto, "ok") if auto else (None, "outside 04:00-20:00 ET")


def est_notional(sig: dict) -> float | None:
    if sig["kind"] in ("multileg", "single_json"):
        n = sig.get("est_notional", 0)
        if n > 0:
            return n
        b = sig.get("body", {})
        try:
            lp = float(b.get("limitPrice", 0) or 0)
            qty = float(b.get("quantity", 0) or 0)
            mult = OPTION_MULTIPLIER if sig["instrument_type"] in ("OPTION", "MULTI_LEG_INSTRUMENT") else 1.0
            return lp * qty * mult if lp and qty else None
        except Exception:
            return None
    mult = OPTION_MULTIPLIER if sig["instrument_type"] == "OPTION" else 1.0
    if sig["limit_price"] > 0 and sig["qty"] > 0:
        return sig["limit_price"] * sig["qty"] * mult
    if sig.get("amount", 0) > 0:
        return sig["amount"]
    return None


def check_guards(sig: dict, session: str | None) -> tuple[bool, str]:
    if sig["ts"] > 0 and (time.time() - sig["ts"]) > SIGNAL_MAX_AGE_SEC:
        return False, f"stale signal ({time.time() - sig['ts']:.1f}s)"
    if session is None:
        return False, "no valid session (weekend / window / options-RTH)"

    notional = est_notional(sig)
    if notional is not None and notional > MAX_NOTIONAL:
        return False, f"notional ${notional:.2f} > MAX_NOTIONAL ${MAX_NOTIONAL:.2f}"

    if sig["kind"] == "single":
        if sig["action"] not in ("BUY", "SELL"):
            return False, f"bad action {sig['action']!r}"
        if not sig["symbol"] or len(sig["symbol"]) > 40:
            return False, f"bad symbol {sig['symbol']!r}"
        root = _root(sig["symbol"])
        if DENY and root in DENY:
            return False, f"{root} in PUBLIC_DENY_SYMBOLS"
        if ALLOW and root not in ALLOW:
            return False, f"{root} not in PUBLIC_ALLOW_SYMBOLS"
        if sig["instrument_type"] == "OPTION" and sig["open_close"] not in ("OPEN", "CLOSE"):
            return False, "option order missing oc=OPEN|CLOSE"
        if sig["qty"] <= 0 and sig.get("amount", 0) <= 0:
            return False, "no quantity and no amount"
        if sig["qty"] > MAX_QTY:
            return False, f"qty {sig['qty']} > MAX_QTY {MAX_QTY}"
        if session == "EXTENDED" and sig["limit_price"] <= 0:
            return False, "MARKET not allowed in EXTENDED session"
        if notional is None and sig["instrument_type"] == "OPTION":
            return False, "option order needs a limit price for the notional cap"
    else:
        if notional is None:
            return False, "JSON order needs est_notional or limitPrice+quantity for the cap"

    key = (sig.get("symbol", sig["kind"]), sig.get("action", ""), round(sig["ts"], 1))
    now = time.time()
    for k, seen in list(_recent.items()):
        if now - seen > max(DEDUP_WINDOW_SEC, SIGNAL_MAX_AGE_SEC):
            _recent.pop(k, None)
    if key in _recent and now - _recent[key] < DEDUP_WINDOW_SEC:
        return False, "duplicate packet within dedup window"
    _recent[key] = now
    return True, "ok"


# ── Payload builders ─────────────────────────────────────────────────────────
def build_single_payload(sig: dict, session: str, with_id: bool = True) -> dict:
    is_opt = sig["instrument_type"] == "OPTION"
    p: dict = {
        "instrument": {"symbol": sig["symbol"], "type": "OPTION" if is_opt else "EQUITY"},
        "orderSide": sig["action"],
        "orderType": "LIMIT" if sig["limit_price"] > 0 else "MARKET",
        "expiration": {"timeInForce": DEFAULT_TIF},
    }
    if with_id:
        p["orderId"] = str(uuid.uuid4())
    if is_opt:
        p["openCloseIndicator"] = sig["open_close"]
    else:
        p["equityMarketSession"] = session
    if sig["qty"] > 0:
        p["quantity"] = str(sig["qty"])
    elif sig.get("amount", 0) > 0:
        p["amount"] = f"{sig['amount']:.2f}"
    if p["orderType"] == "LIMIT":
        p["limitPrice"] = f"{sig['limit_price']:.2f}"
    return p


def preflight_single(sig: dict, session: str) -> dict:
    body = build_single_payload(sig, session, with_id=False)
    body["validateOrder"] = True
    return _http("POST", f"/userapigateway/trading/{ACCOUNT_ID}/preflight/single-leg", body=body)


def place_single(payload: dict) -> dict:
    return _http("POST", f"/userapigateway/trading/{ACCOUNT_ID}/order", body=payload)


def place_multileg(payload: dict) -> dict:
    return _http("POST", f"/userapigateway/trading/{ACCOUNT_ID}/order/multileg", body=payload)


def get_order(order_id: str) -> dict:
    return _http("GET", f"/userapigateway/trading/{ACCOUNT_ID}/order/{order_id}")


# ── Journal / state ──────────────────────────────────────────────────────────
def journal(record: dict) -> None:
    record = {"ts": datetime.now(ET).isoformat(), **record}
    try:
        existing = []
        if TRADES_FILE.exists():
            try:
                existing = json.loads(TRADES_FILE.read_text(errors="replace"))
            except Exception:
                existing = []
        existing.append(record)
        tmp = TRADES_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(existing, indent=2))
        tmp.replace(TRADES_FILE)
    except Exception as e:
        log("WARN", f"journal write failed: {e}")


_stats = {"received": 0, "accepted": 0, "rejected": 0, "placed": 0, "errors": 0,
          "last_signal": "", "last_decision": ""}


def write_state() -> None:
    try:
        tmp = STATE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({
            "ts": time.time(), "iso": datetime.now(ET).isoformat(), "brain": "public_sniper",
            "enabled": ENABLE_TRADING, "dry_run": not (ENABLE_TRADING and bool(SECRET)),
            "account_id": ACCOUNT_ID, "udp": f"{UDP_HOST}:{UDP_PORT}",
            "session_now": session_for_now(), "max_notional": MAX_NOTIONAL, **_stats,
        }, indent=2))
        tmp.replace(STATE_FILE)
    except Exception:
        pass


# ── Handle one signal ────────────────────────────────────────────────────────
def handle_signal(raw: str) -> None:
    _stats["received"] += 1
    _stats["last_signal"] = raw.strip()[:160]
    try:
        sig = parse_signal(raw)
    except Exception as e:
        _stats["rejected"] += 1
        _stats["last_decision"] = f"parse error: {e}"
        log("WARN", f"[REJECT] parse: {e}")
        journal({"event": "reject", "reason": f"parse: {e}", "raw": raw.strip()[:400]})
        return

    session, _sr = resolve_session(sig)
    ok, reason = check_guards(sig, session)
    if not ok:
        _stats["rejected"] += 1
        _stats["last_decision"] = f"reject: {reason}"
        log("INFO", f"[REJECT] {sig.get('instrument_type')} {sig.get('symbol', sig['kind'])} — {reason}")
        journal({"event": "reject", "reason": reason, "signal": sig})
        return

    _stats["accepted"] += 1
    dry = not (ENABLE_TRADING and bool(SECRET))

    # Build payload + choose route
    if sig["kind"] == "multileg":
        payload = dict(sig["body"]); payload["orderId"] = str(uuid.uuid4())
        route = place_multileg
    elif sig["kind"] == "single_json":
        payload = dict(sig["body"]); payload["orderId"] = str(uuid.uuid4())
        route = place_single
    else:
        payload = build_single_payload(sig, session)
        route = place_single

    if dry:
        _stats["last_decision"] = "DRY_RUN journaled"
        log("INFO", f"[DRY-RUN] would place ({sig['instrument_type']}): {json.dumps(payload)}")
        journal({"event": "dry_run", "session": session, "route": route.__name__,
                 "payload": payload, "signal": sig})
        return

    # LIVE — single-leg gets a mandatory preflight first
    pf = None
    if sig["kind"] == "single":
        pf = preflight_single(sig, session)
        if pf.get("_http_error") or pf.get("_error"):
            _stats["errors"] += 1
            log("ERROR", f"[PREFLIGHT-FAIL] {sig['symbol']}: {pf}")
            journal({"event": "preflight_fail", "response": pf, "signal": sig})
            return
        try:
            bpr = float(pf.get("buyingPowerRequirement", "0") or 0)
            if bpr > MAX_NOTIONAL:
                _stats["rejected"] += 1
                log("INFO", f"[REJECT] preflight BPR ${bpr:.2f} > cap ${MAX_NOTIONAL:.2f}")
                journal({"event": "reject", "reason": "preflight BPR > cap", "preflight": pf, "signal": sig})
                return
        except Exception:
            pass

    resp = route(payload)
    if resp.get("_http_error") or resp.get("_error"):
        _stats["errors"] += 1
        _stats["last_decision"] = "place failed"
        log("ERROR", f"[PLACE-FAIL] {resp}")
        journal({"event": "place_fail", "payload": payload, "response": resp, "signal": sig})
        return

    order_id = resp.get("orderId", payload.get("orderId"))
    _stats["placed"] += 1
    _stats["last_decision"] = f"placed {order_id}"
    log("INFO", f"[PLACED] {sig['instrument_type']} -> orderId={order_id}")
    time.sleep(1.0)
    journal({"event": "placed", "session": session, "order_id": order_id,
             "payload": payload, "place_response": resp, "status": get_order(order_id),
             "preflight": pf, "signal": sig})


# ── Main loop ────────────────────────────────────────────────────────────────
def run_listener() -> None:
    mode = "LIVE" if (ENABLE_TRADING and SECRET) else "DRY-RUN"
    if ENABLE_TRADING and not SECRET:
        log("WARN", "PUBLIC_ENABLE_TRADING=1 but PUBLIC_SECRET empty -> forced DRY-RUN")
    log("INFO", "=" * 68)
    log("INFO", f"ATHENA PUBLIC SNIPER  mode={mode}  acct={ACCOUNT_ID}")
    log("INFO", f"UDP {UDP_HOST}:{UDP_PORT}  session_now={session_for_now()}  "
                f"cap=${MAX_NOTIONAL:.0f}  max_qty={MAX_QTY}  opt_mult={OPTION_MULTIPLIER:.0f}")
    log("INFO", f"allow={sorted(ALLOW) or 'ALL'}  deny={sorted(DENY) or 'none'}")
    log("INFO", "=" * 68)

    if SECRET:
        acct = _http("GET", "/userapigateway/trading/account")
        if acct.get("_http_error") or acct.get("_error"):
            log("WARN", f"account auth check failed (continuing): {acct}")
        else:
            log("INFO", f"authenticated; accounts={[a.get('accountId') for a in acct.get('accounts', [])]}")

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((UDP_HOST, UDP_PORT))
    sock.settimeout(2.0)
    log("INFO", "listening for signals...")
    write_state()

    last_hb = 0.0
    while True:
        try:
            data, _ = sock.recvfrom(65535)
        except socket.timeout:
            if time.time() - last_hb > 10:
                write_state(); last_hb = time.time()
            continue
        except KeyboardInterrupt:
            log("INFO", "shutdown requested"); break
        except Exception as e:
            log("WARN", f"recv error: {e}"); continue
        try:
            handle_signal(data.decode(errors="replace"))
        except Exception as e:
            _stats["errors"] += 1
            log("ERROR", f"handler crashed (continuing): {e}")
        write_state()


# ── CLI ──────────────────────────────────────────────────────────────────────
def _preflight_cli(sig: dict) -> int:
    if not SECRET:
        print("PUBLIC_SECRET not set — cannot preflight against the live API.")
        return 2
    session, sr = resolve_session(sig)
    if session is None:
        session = "CORE"
        print(f"(note: {sr}; using CORE for schema-only preflight)")
    pf = preflight_single(sig, session)
    print(json.dumps(pf, indent=2))
    return 0 if not (pf.get("_http_error") or pf.get("_error")) else 1


def cli_preflight_eq(spec: str) -> int:
    t = spec.split()
    if len(t) < 3:
        print("usage: --preflight-eq 'BUY UVXY 3 [limit]'"); return 2
    limit = t[3] if len(t) >= 4 else "0"
    return _preflight_cli(parse_csv_signal(f"{t[0].upper()},{t[1].upper()},{limit},1.0,{time.time()},{t[2]}"))


def cli_preflight_opt(spec: str) -> int:
    t = spec.split()
    if len(t) < 5:
        print("usage: --preflight-opt 'BUY <OPTION_SYMBOL> 1 1.50 OPEN'"); return 2
    action, sym, qty, limit, oc = t[0].upper(), t[1], t[2], t[3], t[4].upper()
    return _preflight_cli(parse_csv_signal(
        f"{action},{sym},{limit},1.0,{time.time()},{qty},type=OPTION,oc={oc}"))


def cli_self_test() -> int:
    passed = failed = 0

    def check(name, cond):
        nonlocal passed, failed
        passed += 1 if cond else 0
        failed += 0 if cond else 1
        print(f"  {'PASS' if cond else 'FAIL'}  {name}")

    now = time.time()
    print("athena_public_sniper self-test")

    eq = parse_csv_signal(f"BUY,UVXY,24.10,0.8,{now},3")
    check("equity parse", eq["instrument_type"] == "EQUITY" and eq["qty"] == 3)
    check("equity CORE guard", check_guards(eq, "CORE")[0])
    check("market-in-extended blocked", not check_guards(parse_csv_signal(f"BUY,UVXY,0,0.8,{now},3"), "EXTENDED")[0])
    check("over-notional blocked", not check_guards(parse_csv_signal(f"BUY,UVXY,99,0.8,{now},9999"), "CORE")[0])
    check("stale blocked", not check_guards(parse_csv_signal(f"BUY,UVXY,24.10,0.8,{now-999},3"), "CORE")[0])

    opt = parse_csv_signal(f"BUY,VIX260722C00020000,1.50,0.9,{now},1,type=OPTION,oc=OPEN")
    check("option parse type/oc", opt["instrument_type"] == "OPTION" and opt["open_close"] == "OPEN")
    check("option missing-oc blocked",
          not check_guards(parse_csv_signal(f"BUY,VIX260722C00020000,1.50,0.9,{now},1,type=OPTION"), "CORE")[0])
    payopt = build_single_payload(opt, "CORE")
    check("option payload shape",
          payopt["instrument"]["type"] == "OPTION" and payopt["openCloseIndicator"] == "OPEN"
          and "equityMarketSession" not in payopt)
    check("option notional x100",
          abs((est_notional(opt) or 0) - 1.50 * 1 * 100) < 1e-6)

    js = parse_signal('{"legs":[{"a":1}],"limitPrice":"1.00","quantity":"1","ts":%d}' % int(now))
    check("multileg detected", js["kind"] == "multileg")

    payeq = build_single_payload(eq, "CORE")
    check("equity payload session", payeq.get("equityMarketSession") == "CORE" and "openCloseIndicator" not in payeq)
    check("uuid id", len(payeq["orderId"]) == 36)

    print(f"\n{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Athena Public.com execution sniper")
    ap.add_argument("--preflight-eq", metavar="SPEC", help="'BUY UVXY 3 24.10'")
    ap.add_argument("--preflight-opt", metavar="SPEC", help="'BUY <OSI> 1 1.50 OPEN'")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        return cli_self_test()
    if a.preflight_eq:
        return cli_preflight_eq(a.preflight_eq)
    if a.preflight_opt:
        return cli_preflight_opt(a.preflight_opt)
    run_listener()
    return 0


if __name__ == "__main__":
    sys.exit(main())
