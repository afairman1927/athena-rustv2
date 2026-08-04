use std::env;
use std::io;
use std::sync::Arc;
use tokio::net::UdpSocket;
use tokio::sync::Mutex;

use ibapi::Client;
use ibapi::contracts::{Contract, Currency, Exchange, SecurityType, Symbol};
use ibapi::orders::{order_builder, Action};

// ─── Constants ────────────────────────────────────────────────────────────────
const UDP_PORT: u16 = 25005;
const DEFAULT_QTY: f64 = 1.0;

// 2026-07-02: reconnect resilience.
// The old sniper connected to IB Gateway exactly ONCE at boot and exited if
// that failed. The nightly IBC/Gateway restart (~23:55 ET) killed the socket,
// after which every order errored into the void while the brain kept
// journaling hypothetical fills. Mirror of the brain's ResilientIB fix:
//   - never exit on connect failure; retry with backoff forever
//   - on any place_order error: drop the client, reconnect, retry the order ONCE
//   - fresh random clientId per attempt (Gateway holds ghost slots 60-180s
//     after a hard disconnect; a fixed id can collide with its own ghost)
const RECONNECT_MAX_BACKOFF_SECS: u64 = 30;
const CLIENT_ID_LO: i32 = 10_000; // brain uses 500-9499; fixed ids live below 500
const CLIENT_ID_HI: i32 = 19_999;

// ─── Broker Mode ──────────────────────────────────────────────────────────────
#[derive(Clone, Debug, PartialEq)]
enum BrokerMode {
    Ibkr,
    Public,
}

// ─── Resilient IB client holder ──────────────────────────────────────────────
struct IbHolder {
    addr: String,
    client: Mutex<Option<Arc<Client>>>,
}

fn random_client_id() -> i32 {
    // Avoid pulling in the `rand` crate: nanos-of-now is plenty for id spread.
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.subsec_nanos())
        .unwrap_or(0) as i32;
    CLIENT_ID_LO + (nanos.abs() % (CLIENT_ID_HI - CLIENT_ID_LO + 1))
}

impl IbHolder {
    fn new(addr: String) -> Self {
        IbHolder { addr, client: Mutex::new(None) }
    }

    /// Get the live client, connecting (with retry+backoff) if necessary.
    /// `max_attempts` of 0 = retry forever (used at boot).
    async fn get_or_connect(&self, max_attempts: u32) -> Option<Arc<Client>> {
        {
            let guard = self.client.lock().await;
            if let Some(ref c) = *guard {
                return Some(Arc::clone(c));
            }
        }
        let mut attempt: u32 = 0;
        let mut backoff = 1u64;
        loop {
            attempt += 1;
            let cid = random_client_id();
            println!("[SNIPER] Connecting to IB Gateway @ {} (clientId={}, attempt {}) …", self.addr, cid, attempt);
            match Client::connect(&self.addr, cid).await {
                Ok(client) => {
                    println!("[SNIPER] ✅  Connected to IB Gateway (clientId={}).", cid);
                    let arc = Arc::new(client);
                    let mut guard = self.client.lock().await;
                    *guard = Some(Arc::clone(&arc));
                    return Some(arc);
                }
                Err(e) => {
                    eprintln!("[SNIPER] ❌  Gateway connect failed: {} (attempt {})", e, attempt);
                    if max_attempts > 0 && attempt >= max_attempts {
                        return None;
                    }
                    tokio::time::sleep(tokio::time::Duration::from_secs(backoff)).await;
                    backoff = std::cmp::min(backoff * 2, RECONNECT_MAX_BACKOFF_SECS);
                }
            }
        }
    }

    /// Drop the (presumed dead) client so the next call reconnects fresh.
    async fn invalidate(&self) {
        let mut guard = self.client.lock().await;
        *guard = None;
        println!("[SNIPER] 🔄  IB client invalidated — will reconnect on next use.");
    }
}

// ─── Entry Point ──────────────────────────────────────────────────────────────
#[tokio::main]
async fn main() -> io::Result<()> {
    let _ = dotenvy::dotenv();

    let broker_str = env::var("BROKER").unwrap_or_else(|_| "IBKR".to_string());
    let mode = match broker_str.trim().to_uppercase().as_str() {
        "PUBLIC" => BrokerMode::Public,
        _        => BrokerMode::Ibkr,
    };

    println!("╔══════════════════════════════════════════╗");
    println!("║     ATHENA SNIPER  —  EXECUTION ENGINE   ║");
    println!("╚══════════════════════════════════════════╝");
    println!("  Broker Mode : {:?}", mode);
    println!("  UDP Port    : {}", UDP_PORT);
    println!();

    // ── IBKR: resilient connection holder (never exits on connect failure) ────
    let ib_holder: Option<Arc<IbHolder>> = if mode == BrokerMode::Ibkr {
        let gw_host = env::var("IB_GATEWAY_HOST").unwrap_or_else(|_| "127.0.0.1".to_string());
        let gw_port = env::var("IB_GATEWAY_PORT").unwrap_or_else(|_| "4002".to_string());
        let addr    = format!("{}:{}", gw_host.trim(), gw_port.trim());
        let holder  = Arc::new(IbHolder::new(addr));

        // Kick off the initial connect in the background so a down Gateway
        // no longer kills the sniper at boot — signals arriving before the
        // first successful connect will trigger connect-on-demand.
        let boot = Arc::clone(&holder);
        tokio::spawn(async move {
            boot.get_or_connect(0).await; // retry forever
        });
        Some(holder)
    } else {
        println!("  PUBLIC.COM mode — Rust sniper in standby.");
        println!("  Start public_sniper.py in another terminal.\n");
        None
    };

    // ── Bind UDP socket with resilience loop ────────────────────────────────────
    let bind_addr = format!("127.0.0.1:{}", UDP_PORT);
    let mut retry_count = 0;
    let mut retry_delay_ms = 100u64;

    loop {
        match UdpSocket::bind(&bind_addr).await {
            Ok(sock) => {
                println!("👂  Listening for Brain signals on {} …\n", bind_addr);
                signal_receive_loop(&sock, &ib_holder, &mode).await;
                // If signal loop ends (shouldn't in normal operation), rebind
                println!("[SNIPER] Signal loop ended, attempting to rebind socket...");
                retry_count = 0;
                retry_delay_ms = 100;
            }
            Err(e) => {
                retry_count += 1;
                eprintln!("[SNIPER] 🔴 Failed to bind socket: {} (attempt {})", e, retry_count);
                eprintln!("         Retrying in {}ms...", retry_delay_ms);

                tokio::time::sleep(tokio::time::Duration::from_millis(retry_delay_ms)).await;

                // Exponential backoff: cap at 30 seconds between retries
                retry_delay_ms = std::cmp::min(retry_delay_ms * 2, 30000);
            }
        }
    }
}

// ─── Signal Receive Loop (resilient to transient errors) ─────────────────────
async fn signal_receive_loop(sock: &UdpSocket, ib_holder: &Option<Arc<IbHolder>>, mode: &BrokerMode) {
    let mut buf = [0u8; 1024];
    let mut consecutive_errors = 0;

    loop {
        match sock.recv_from(&mut buf).await {
            Ok((len, addr)) => {
                consecutive_errors = 0;  // Reset error counter on success
                let msg = String::from_utf8_lossy(&buf[..len]).trim().to_string();
                if msg.is_empty() { continue; }

                println!("[SNIPER] ⚡  Signal from {:?} → {}", addr, msg);

                // Format: ACTION,OSI_SYMBOL,LIMIT_PRICE,CONFIDENCE,TIMESTAMP[,QTY]
                //   e.g.  BUY,VIX   260521P00020000,1.35,1.0,1716123456.789,1
                let parts: Vec<&str> = msg.splitn(6, ',').collect();
                if parts.len() < 4 {
                    println!("   -> ⚠️   Malformed signal — skipping.\n");
                    continue;
                }

                let action      = parts[0].trim().to_uppercase();
                let symbol      = parts[1].trim().to_string();
                let limit_price: f64 = parts[2].trim().parse().unwrap_or(0.0);
                let confidence: f64  = parts[3].trim().parse().unwrap_or(0.0);
                // QTY: optional field 6 from the brain. Clamp [1,10], floor to
                // whole contracts (IBKR options cannot be fractional). Missing
                // field -> DEFAULT_QTY, preserving old single-contract behavior.
                let qty_raw: f64 = if parts.len() >= 6 {
                    parts[5].trim().parse::<f64>().unwrap_or(DEFAULT_QTY).max(1.0).min(10.0)
                } else {
                    DEFAULT_QTY
                };
                let qty: i64 = qty_raw.floor() as i64;
                let qty: i64 = if qty < 1 { 1 } else { qty };

                println!("   -> Action     : {}", action);
                println!("   -> Symbol     : {}", symbol);
                println!("   -> Limit      : ${:.4}", limit_price);
                println!("   -> Confidence : {:.3}", confidence);
                println!("   -> Qty        : {} contracts", qty);

                match mode {
                    BrokerMode::Ibkr => {
                        if let Some(ref holder) = ib_holder {
                            let holder_ref = Arc::clone(holder);
                            tokio::spawn(async move {
                                execute_ibkr(holder_ref, action, symbol, limit_price, qty as f64).await;
                            });
                        }
                    }
                    BrokerMode::Public => {
                        println!("   -> [INFO] BROKER=PUBLIC set — stop this and run public_sniper.py.\n");
                    }
                }
            }
            Err(e) => {
                consecutive_errors += 1;
                eprintln!("[SNIPER] 🟠 Receive error: {} (error #{} in a row)", e, consecutive_errors);

                // If we're getting hammered with errors, back off briefly
                if consecutive_errors > 5 {
                    eprintln!("[SNIPER] Too many consecutive errors, brief backoff...");
                    tokio::time::sleep(tokio::time::Duration::from_millis(500)).await;
                    consecutive_errors = 0;  // Reset after backoff
                }
                // Continue listening — don't give up!
            }
        }
    }
}

// ─── Option venue selection ───────────────────────────────────────────────────
// All options route SMART. For single-listed index options (VIX, SPX, etc.)
// SMART always resolves to CBOE anyway — there's nowhere else to go — so
// routing quality is identical to direct-routing while keeping the path
// consistent for any multi-listed underliers added later.

// ─── IBKR Order Execution (with reconnect-and-retry) ─────────────────────────
async fn execute_ibkr(holder: Arc<IbHolder>, action: String, symbol: String, limit_price: f64, qty: f64) {
    println!("   -> [IBKR] 🚀  Routing {} x{} {} @ ${:.4} …", action, qty, symbol, limit_price);

    // OSI/local symbol (>10 chars or has spaces) → option via SMART
    // Short ticker → equity fallback via SMART routing
    let contract = if symbol.len() > 10 || symbol.contains(' ') {
        Contract {
            local_symbol:  symbol.clone(),
            security_type: SecurityType::Other("OPT".to_string()),
            exchange:      Exchange("SMART".to_string()),
            currency:      Currency("USD".to_string()),
            ..Contract::default()
        }
    } else {
        Contract {
            symbol:        Symbol(symbol.clone()),
            security_type: SecurityType::Other("STK".to_string()),
            exchange:      Exchange("SMART".to_string()),
            currency:      Currency("USD".to_string()),
            ..Contract::default()
        }
    };

    if action != "BUY" && action != "SELL" {
        println!("   -> [IBKR] ⚠️   Unknown action '{}' — skipping.\n", action);
        return;
    }

    // Two passes: normal attempt, then reconnect + one retry on failure.
    // Covers the nightly-Gateway-restart dead socket without risking
    // duplicate orders (exactly one retry, and only after a placement ERROR).
    for pass in 1..=2u8 {
        // Bound connect attempts so a hard-down Gateway doesn't queue stale
        // orders forever: 5 tries (~30s of backoff) per pass, then give up.
        let client = match holder.get_or_connect(5).await {
            Some(c) => c,
            None => {
                println!("   -> [IBKR] ❌  No Gateway connection — order NOT placed: {} {} @ ${:.4}\n",
                         action, symbol, limit_price);
                return;
            }
        };

        let order_action = if action == "BUY" { Action::Buy } else { Action::Sell };
        let mut order = order_builder::limit_order(order_action, qty, limit_price);
        // CRITICAL for GTH (8:15 PM-9:25 AM ET): without outside_rth=true, IBKR
        // HOLDS the order until 9:30 AM RTH and the overnight fill never happens.
        // VIX options trade GTH + Curb + RTH, so we always allow outside-RTH fills.
        order.outside_rth = true;
        let order_id = client.next_order_id();

        match client.place_order(order_id, &contract, &order).await {
            Ok(_) => {
                println!("   -> [IBKR] ✅  Order #{} placed: {} {} @ ${:.4} (pass {})\n",
                         order_id, action, symbol, limit_price, pass);
                return;
            }
            Err(e) => {
                eprintln!("   -> [IBKR] ❌  place_order failed (pass {}): {}", pass, e);
                if pass == 1 {
                    eprintln!("   -> [IBKR] 🔄  Assuming dead socket — reconnecting and retrying once …");
                    holder.invalidate().await;
                } else {
                    eprintln!("   -> [IBKR] 🛑  Retry also failed — order NOT placed: {} {} @ ${:.4}\n",
                              action, symbol, limit_price);
                }
            }
        }
    }
}
