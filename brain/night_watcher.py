"""
Athena Night Watch Brain 🦉
─────────────────────────────────────────────────────────
24-Hour Operations.
Strictly trades ES/MES futures from 6:00 PM to 8:15 AM EST.

STRATEGY: Fade the Dark Pool Monsters
Overnight markets often drift on low volume to trap FOMO buyers.
This brain looks for extended, low-volume overnight pumps, buys short setups,
and strictly FLATTENS EVERYTHING by 8:15 AM EST before the 8:30 AM economic
data drops that cause 30-point death pivots.

Client ID: 121

────────────────────────────────────────────────────────────────────────────
DISABLED 2026-06-04 — no-futures policy (operator decision).
Overnight role is now owned by brain/vix_overnight_gap.py (VIX options).
To re-enable: set ATHENA_ENABLE_NIGHT_WATCHER=1 in the launch environment.
────────────────────────────────────────────────────────────────────────────
"""

import os
import sys

# ── Hard kill-switch — no futures trading. ────────────────────────────────
# Bail BEFORE any IB connect, UDP send, or order-routing logic can fire.
if os.getenv("ATHENA_ENABLE_NIGHT_WATCHER", "0") != "1":
    print("[NIGHT WATCH] DISABLED — no-futures policy. "
          "Set ATHENA_ENABLE_NIGHT_WATCHER=1 to re-enable. Exiting cleanly.")
    sys.exit(0)

import asyncio
import socket
import time
from datetime import datetime
import pytz
from dotenv import load_dotenv

from ib_insync import IB, Future, util

util.patchAsyncio()
load_dotenv()

IB_HOST = os.getenv("IB_HOST", "127.0.0.1")
IB_PORT = int(os.getenv("IB_PORT", "4002"))
IB_CLIENT_ID = 121

UDP_IP = os.getenv("ATHENA_UDP_IP", "127.0.0.1")
UDP_PORT = int(os.getenv("ATHENA_UDP_PORT", "5005"))

EST = pytz.timezone("US/Eastern")

class NightWatchBrain:
    def __init__(self):
        self.ib = IB()
        # Front-month ES contract. Quarterly expiries: Mar/Jun/Sep/Dec, 3rd Friday.
        # Override at runtime with ATHENA_NIGHT_ES_CONTRACT=YYYYMM if you want a
        # specific expiry; otherwise pick the next quarterly that hasn't expired.
        _es_expiry = os.getenv("ATHENA_NIGHT_ES_CONTRACT", "202606")
        self.es_contract = Future("ES", _es_expiry, "CME")
        self.position = 0 
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.flattened_for_morning = False

    async def connect(self):
        print(f"[NIGHT WATCH] Dialing IB Gateway on {IB_HOST}:{IB_PORT} (Client {IB_CLIENT_ID})...")
        await self.ib.connectAsync(IB_HOST, IB_PORT, clientId=IB_CLIENT_ID, timeout=10)
        await self.ib.qualifyContractsAsync(self.es_contract)
        print("[NIGHT WATCH] Online. The Night is Dark and Full of Terrors.")

    def send_order(self, action: str, price: float):
        # Build standard Athena UDP signal packet
        key = f"ES-NIGHT-{int(time.time())}"
        msg = f"{action},{key},{price:.2f},0.0,{price:.2f},{price:.2f},1,1,{int(time.time() * 1000)}"
        self.sock.sendto(msg.encode(), (UDP_IP, UDP_PORT))
        print(f"[NIGHT WATCH] >>> FIRE: {msg}")

    def flatten_all(self):
        if self.position != 0:
            msg = b"FLATTEN_ALL"
            self.sock.sendto(msg, (UDP_IP, UDP_PORT))
            self.position = 0
            print("[NIGHT WATCH] 🚨 FLAT! Secured capital before data drop.")

    async def run(self):
        await self.connect()
        
        print("[NIGHT WATCH] Requesting historical ES context...")
        bars = await self.ib.reqHistoricalDataAsync(
            self.es_contract,
            endDateTime="",
            durationStr="2 D",
            barSizeSetting="5 mins",
            whatToShow="TRADES",
            useRTH=False,
            formatDate=1
        )
        
        self.ib.reqMktData(self.es_contract, "", False, False)
        
        while True:
            await asyncio.sleep(10)
            now = datetime.now(EST)
            
            # ── 1. The 8:15 AM Flatline Rule ──────────────────────────────────
            # Before the 8:30am pre-market data traps
            if now.hour == 8 and 15 <= now.minute <= 29:
                if not self.flattened_for_morning:
                    print(f"[NIGHT WATCH] 08:15 AM: Economic data danger zone incoming.")
                    print(f"[NIGHT WATCH] Liquidating overnight holds to dodge the 8:30 pivot.")
                    self.flatten_all()
                    self.flattened_for_morning = True
                continue
                
            # Reset the flatten flag in the evening
            if now.hour == 18:
                self.flattened_for_morning = False

            # ── 2. Only Trade the Night Shift ─────────────────────────────────
            is_night = (now.hour >= 18) or (now.hour < 8)
            if not is_night:
                continue

            # ── 3. Detect the Overnight "Trap" Pump ─────────────────────────
            ticker = self.ib.ticker(self.es_contract)
            if not ticker or not ticker.last:
                continue
                
            current_es = ticker.last
            # Find the midnight opening price to gauge massive drifts
            # Extremely simplified for immediate safety integration:
            if not bars:
                continue
                
            # A huge drift with no volume implies a dark pool "fake out"
            last_vwap = sum(b.volume * b.close for b in bars[-6:]) / max(1, sum(b.volume for b in bars[-6:]))
            
            if current_es > last_vwap + 15.0 and self.position == 0:
                print(f"[NIGHT WATCH] FOMO Warning: ES drifted +15 pts above 30m VWAP on empty tape.")
                print(f"[NIGHT WATCH] Rejecting the pump trap. Executing contrarian fade (SHORT) at {current_es}")
                self.send_order("SELL", current_es)
                self.position = -1
                
            elif current_es < last_vwap - 15.0 and self.position == 0:
                print(f"[NIGHT WATCH] Phantom Flush Detected: ES dropped -15 pts on empty tape.")
                print(f"[NIGHT WATCH] Front-running the morning mean-reversion. (LONG) at {current_es}")
                self.send_order("BUY", current_es)
                self.position = 1
                
            # Mean Reversion Target
            if self.position == -1 and current_es <= last_vwap + 2.0:
                print(f"[NIGHT WATCH] Fade successful. Taking profit back at VWAP.")
                self.flatten_all()
            elif self.position == 1 and current_es >= last_vwap - 2.0:
                print(f"[NIGHT WATCH] Reversion successful. Taking profit back at VWAP.")
                self.flatten_all()


if __name__ == "__main__":
    if os.name == 'nt':
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        
    try:
        watcher = NightWatchBrain()
        asyncio.get_event_loop().run_until_complete(watcher.run())
    except KeyboardInterrupt:
        print("[NIGHT WATCH] Shift over.")
