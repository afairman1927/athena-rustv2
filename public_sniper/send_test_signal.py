#!/usr/bin/env python3
"""
send_test_signal.py — fire a UDP signal at the Public sniper for testing.
The sniper defaults to DRY-RUN, so this journals a "would place" record only
(no order) unless you have explicitly enabled live trading.

Examples:
  python send_test_signal.py BUY UVXY 3 24.10
  python send_test_signal.py BUY VIX260722C00020000 1 1.50 --option --oc OPEN
  python send_test_signal.py SELL SOXL 5 30.00 --session EXTENDED
"""
import argparse, socket, time

ap = argparse.ArgumentParser()
ap.add_argument("action"); ap.add_argument("symbol")
ap.add_argument("qty"); ap.add_argument("limit", nargs="?", default="0")
ap.add_argument("--option", action="store_true", help="mark as an OPTION order")
ap.add_argument("--oc", default="OPEN", help="OPEN|CLOSE (options)")
ap.add_argument("--session", default="AUTO", help="CORE|EXTENDED|AUTO (equities)")
ap.add_argument("--conf", default="0.8")
ap.add_argument("--host", default="127.0.0.1"); ap.add_argument("--port", type=int, default=25006)
a = ap.parse_args()

fields = [a.action.upper(), a.symbol.upper(), a.limit, a.conf, str(time.time()), a.qty]
if a.option:
    fields += ["type=OPTION", f"oc={a.oc.upper()}"]
elif a.session.upper() != "AUTO":
    fields += ["type=EQUITY", f"sess={a.session.upper()}"]
msg = ",".join(fields)

s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.sendto(msg.encode(), (a.host, a.port))
print(f"sent -> {a.host}:{a.port}\n  {msg}")
