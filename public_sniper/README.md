# Athena Public Sniper

Second-broker execution leg. A UDP-signal → Public.com REST executor, parallel to
the Rust `athena_sniper.exe` (which routes to IBKR Gateway). This leg owns the
looser-restriction book: **leveraged ETFs + high-beta equities** (04:00–20:00 ET
via Public's EXTENDED session) and **all options** — equity options, index
options (VIX via the `VIX-INDEX` root), and multi-leg spreads (RTH only, because
Public's API only allows EXTENDED hours for DAY-TIF *equity* orders).

The executor is deliberately **symbol-agnostic for options**: the signal supplies
the exact option identifier (from a brain that has queried the chain). The sniper
forwards it, guards it, preflights it, and routes it — it never constructs option
symbols itself, so it stays correct for equity options, index options, and spreads.

## Safety model (why you can run it right now)

Ships **DRY-RUN**. It journals the exact order it *would* send and does **not**
place it. Going live is two deliberate acts by you:

1. Mint a secret key at `https://public.com/settings/security/api`.
2. Create `public_sniper/public_secret.bat` (git-ignored) with:
   ```bat
   set "PUBLIC_SECRET=your_secret_here"
   set "PUBLIC_ENABLE_TRADING=1"
   ```

Options also require an **options level enabled** on the Public brokerage account.

Even when live, every order clears hard guards: per-order **notional cap**
(`PUBLIC_MAX_NOTIONAL`, options use a ×100 multiplier), symbol allow/deny,
signal-staleness reject, session reject (options + weekends + outside 04:00–20:00),
market-order-in-EXTENDED reject, duplicate-packet dedup, and — for single-leg —
a mandatory Public `preflight/single-leg` whose buying-power requirement must fit
the cap before the order is placed.

## Validate before going live (no orders placed)

```bash
# offline — no creds, no network
python athena_public_sniper.py --self-test

# against the live API, but NON-submitting preflight only (needs PUBLIC_SECRET)
python athena_public_sniper.py --preflight-eq  "BUY UVXY 3 24.10"
python athena_public_sniper.py --preflight-opt "BUY VIX260722C00020000 1 1.50 OPEN"
```

Run the two `--preflight-*` checks once after setting your secret. They confirm the
payload schema (including the `expiration.timeInForce` shape) and the economics
against your real account **without submitting anything**. Only after those return
clean should you set `PUBLIC_ENABLE_TRADING=1`.

## Wire format (UDP 127.0.0.1:25006)

**CSV, single-leg (equity or option):**
```
ACTION,SYMBOL,LIMIT_PRICE,CONFIDENCE,TIMESTAMP,QTY[,k=v ...]
  keys: type=EQUITY|OPTION (default EQUITY)
        oc=OPEN|CLOSE       (options; also equity short via SELL+oc=OPEN)
        sess=CORE|EXTENDED|AUTO   (equities only; AUTO -> ET clock)
        amount=<notional>   (equities; used only when QTY is 0/empty)
```
`LIMIT_PRICE` is per-share (equity) or per-contract (option); `0` = MARKET.
Field order matches the existing sniper's `ACTION,SYMBOL,PRICE,CONF,TS,QTY`.

**JSON passthrough (spreads / complex):** a datagram beginning with `{` is treated
as a near-complete Public order body. The sniper injects a fresh `orderId`, runs
guards (needs `est_notional` or `limitPrice`+`quantity`), and routes to
`/order` (single) or `/order/multileg` (has `legs`).

Emit a test signal with the helper:
```bash
python send_test_signal.py BUY UVXY 3 24.10
python send_test_signal.py BUY VIX260722C00020000 1 1.50 --option --oc OPEN
```

## Environment variables

| Var | Default | Meaning |
|---|---|---|
| `PUBLIC_SECRET` | (empty) | Secret key. Empty ⇒ forced DRY-RUN. |
| `PUBLIC_ENABLE_TRADING` | `0` | `1` + secret ⇒ live. |
| `PUBLIC_ACCOUNT_ID` | `5OG40940` | Brokerage account. |
| `PUBLIC_UDP_PORT` | `25006` | Signal port. |
| `PUBLIC_MAX_NOTIONAL` | `250` | Per-order cap ($). |
| `PUBLIC_MAX_QTY` | `1000` | Per-order share/contract cap. |
| `PUBLIC_SIGNAL_MAX_AGE_SEC` | `30` | Reject signals older than this. |
| `PUBLIC_ALLOW_SYMBOLS` / `PUBLIC_DENY_SYMBOLS` | (empty) | Root allow/deny lists. |
| `PUBLIC_TIF` | `DAY` | Time-in-force. |
| `PUBLIC_API_BASE` | `https://api.public.com` | API base URL. |

## Artifacts written (to repo root)

- `_public_sniper_state.json` — heartbeat + counters (ready for watchdog liveness).
- `_public_sniper_trades.json` — journal of every intent / reject / placement.

## Not yet wired (on purpose)

- **No scheduled task and no watchdog entry yet.** Launch manually via
  `School\autopilot_public_sniper.bat` while validating. When you're satisfied,
  register it like the other autopilots and add a `_public_sniper_state.json`
  liveness row to `watchdog.py` (`STATE_FILE_LIVENESS`) — say the word and I'll
  wire both.
- **No Public-side brain yet.** This is the executor only; it waits for UDP
  signals on 25006. The signal generator (the Public "brain") is the next build.
