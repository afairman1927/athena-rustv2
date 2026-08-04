"""
Check which international vol-index products IB can resolve for this account.
Tests by calling reqContractDetails on each candidate — if IB returns a definition,
we can trade it. Writes results to ib_perms.txt.
"""
import asyncio, sys, logging
logging.disable(logging.CRITICAL)

from ib_insync import IB, Index, Option, util
util.logToConsole(0)

# (symbol, secType, exchange, currency, description)
# Index = the underlying; we test if IB can resolve it (implies data permission)
# Options on that index = the actual tradeable instrument
CANDIDATES = [
    # US
    ("VIX",    "IND", "CBOE",    "USD", "CBOE VIX — US vol"),
    # Europe
    ("V2TX",   "IND", "EUREX",   "EUR", "VSTOXX — Euro Stoxx 50 vol"),
    ("VFTSE",  "IND", "ICEEUUS", "GBP", "FTSE 100 Volatility (UK)"),
    # Asia-Pacific
    ("VHSI",   "IND", "HKFE",    "HKD", "Hang Seng Volatility (HK)"),
    ("VNKY",   "IND", "OSE.JPN", "JPY", "Nikkei 225 Volatility (Japan)"),
    ("AXVI",   "IND", "ASX",     "AUD", "ASX 200 Volatility (Australia)"),
    # Korea
    ("VKOSPI", "IND", "KSE",     "KRW", "KOSPI 200 Volatility (Korea)"),
    # India
    ("INVIXN", "IND", "NSE",     "INR", "India VIX (NSE)"),
    # Proxies already used by intl tracker (confirm they resolve)
    ("EWJ",    "STK", "SMART",   "USD", "iShares Japan ETF (proxy)"),
    ("EWG",    "STK", "SMART",   "USD", "iShares Germany ETF (proxy)"),
    ("VXXB",   "STK", "SMART",   "USD", "iPath VXX (US VIX ETN)"),
    ("SVXY",   "STK", "SMART",   "USD", "ProShares Short VIX (US)"),
]

async def main():
    out = []
    try:
        ib = IB()
        await ib.connectAsync('127.0.0.1', 4002, clientId=799, timeout=15)
        out.append(f"Account: {ib.managedAccounts()}\n")
        out.append("=== CONTRACT RESOLUTION TEST ===")
        out.append("  (YES = IB returned a contract definition = tradeable/queryable)")
        out.append("")

        for sym, sec, exch, ccy, desc in CANDIDATES:
            try:
                from ib_insync import Contract
                c = Contract(symbol=sym, secType=sec, exchange=exch, currency=ccy)
                details = await asyncio.wait_for(
                    ib.reqContractDetailsAsync(c), timeout=8
                )
                if details:
                    d = details[0]
                    out.append(f"  [YES]  {sym:10s}  {exch:10s}  {desc}")
                    out.append(f"         conId={d.contract.conId}  "
                               f"localSymbol={d.contract.localSymbol}  "
                               f"tradingHours={d.tradingHours[:50] if d.tradingHours else 'n/a'}")
                else:
                    out.append(f"  [NO ]  {sym:10s}  {exch:10s}  {desc}  (no definition)")
            except asyncio.TimeoutError:
                out.append(f"  [TO ]  {sym:10s}  {exch:10s}  {desc}  (timeout)")
            except Exception as e:
                out.append(f"  [ERR]  {sym:10s}  {exch:10s}  {desc}  ({e})")

        ib.disconnect()
    except Exception as e:
        import traceback
        out.append(f"CONNECT ERROR: {e}\n{traceback.format_exc()}")

    result = "\n".join(out)
    with open("ib_perms.txt", "w", encoding="utf-8") as f:
        f.write(result)

sys.stdout = open("ib_perms_run.log", "w")
sys.stderr = sys.stdout
asyncio.run(main())
sys.stdout.close()
