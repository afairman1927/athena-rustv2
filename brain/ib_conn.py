"""
ATHENA IB CONNECTION MANAGER (ib_conn.py) — added 2026-07-02
============================================================
One resilient IB connection for every ATHENA brain. This is the in-process
half of the connection story; the watchdog remains the out-of-process backstop.

Why this exists:
  Every brain used to call ib.connectAsync() exactly ONCE at boot. When the
  nightly IBC/Gateway restart (~23:55) or a heavy-traffic drop killed the
  socket or the market-data subscriptions, the brain sat alive-but-deaf
  logging "feed silent" until its window ended (see _overnight_gap.err:
  "VIX feed silent 100.1m"). The watchdog's external sweeps only catch the
  "4002 up + 0 ESTABLISHED clients" signature — a half-dead socket that
  still shows ESTABLISHED slips straight past it. Only the module itself
  knows its feed is deaf, so the module must own reconnection.

What it does:
  - connect with retry + exponential backoff, forever, while the module
    wants to be connected (module window logic still owns shutdown)
  - fresh RANDOM clientId on every (re)connect attempt — ghost-slot fix
    (IB Gateway holds stale clientId slots 60-180s after a hard disconnect
    and reports misleading error 10141; see vix_mean_revert 2026-06-10)
  - disconnectedEvent -> automatic single-flight reconnect task, plus an
    ensure_alive() backstop the brain calls each loop tick
  - re-runs every registered subscription factory after each reconnect
    (subscriptions do NOT survive a Gateway restart even when TCP does)
  - kick(reason): module calls this on prolonged feed silence to force a
    full disconnect->reconnect->resubscribe cycle (rate-limited)
  - escalation: after ESCALATE_AFTER consecutive failed attempts, atomically
    writes _gw_cycle_request.json for the watchdog. Module requests,
    watchdog executes — single authority, capped + cooled-down over there.
  - status() dict merged into each brain's state JSON so ATHENA STATUS can
    show per-module connection health and reconnect counters

Library: prefers ib_async (maintained successor to ib_insync — the original
author passed away in 2024 and ib_insync is frozen at 0.9.86), falls back to
ib_insync so nothing breaks before `pip install ib_async` has happened.
Import IB/contract classes FROM HERE so every module rides the same library:

    from ib_conn import IB, Index, Option, Future, Stock, util, ResilientIB
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable, Optional

# ── Library shim: ib_async first, ib_insync fallback ─────────────────────────
try:
    from ib_async import IB, Contract, Future, Index, Option, Stock, util  # type: ignore
    IB_LIB = "ib_async"
except ImportError:  # pragma: no cover — pre-migration boxes
    from ib_insync import IB, Contract, Future, Index, Option, Stock, util  # type: ignore
    IB_LIB = "ib_insync"

__all__ = [
    "IB", "Contract", "Future", "Index", "Option", "Stock", "util",
    "IB_LIB", "ResilientIB", "CYCLE_REQUEST_PATH",
]

log = logging.getLogger("ib_conn")

HERE = Path(__file__).resolve().parent          # ...\RUSTv2\brain
PROJECT_ROOT = HERE.parent                      # ...\RUSTv2
CYCLE_REQUEST_PATH = PROJECT_ROOT / "_gw_cycle_request.json"

# Client ids 500-9499 stay clear of the fixed ids in use on this box:
# sniper=100, legacy sector brain=126, old day brain=128, intl tracker=142.
_CID_LO, _CID_HI = 500, 9499


class ResilientIB:
    """Owns one IB() and keeps it alive. Every public method is no-raise —
    a connection manager must never be the thing that kills the brain."""

    def __init__(
        self,
        module: str,
        host: Optional[str] = None,
        port: Optional[int] = None,
        client_id: Optional[int] = None,      # None = fresh random per attempt
        market_data_type: int = 1,             # 1=live, 3=delayed-or-live
        connect_timeout: float = 20.0,
        backoff_max: float = 60.0,
        escalate_after: int = 10,              # consecutive failures -> cycle request
        kick_min_interval: float = 180.0,      # min secs between forced cycles
    ):
        self.module = module
        self.host = host or os.getenv("IB_HOST", "127.0.0.1")
        self.port = int(port or os.getenv("IB_PORT", "4002"))
        self._fixed_client_id = client_id
        self.market_data_type = market_data_type
        self.connect_timeout = connect_timeout
        self.backoff_max = backoff_max
        self.escalate_after = max(2, int(escalate_after))
        self.kick_min_interval = kick_min_interval

        self.ib = IB()
        self.client_id: Optional[int] = None

        self._subs: list[tuple[str, Callable[[], Awaitable[None]]]] = []
        self._reconnect_cbs: list[Callable[[], None]] = []
        self._want_connected = False
        self._reconnecting = False
        self._reconnect_task: Optional[asyncio.Task] = None
        self._last_kick_ts = 0.0
        self._pending_kick_reason: Optional[str] = None

        # Telemetry (surfaced via status() -> brain state JSON -> ATHENA STATUS)
        self.connected_since: Optional[float] = None
        self.reconnects_today = 0
        self.last_reconnect_iso: Optional[str] = None
        self.consecutive_failures = 0
        self.escalations_today = 0
        self.last_escalation_iso: Optional[str] = None
        self._counters_day = datetime.now().strftime("%Y-%m-%d")

        self.ib.disconnectedEvent += self._on_disconnected

    # ── Registration ─────────────────────────────────────────────────────────

    def register(self, name: str, factory: Callable[[], Awaitable[None]]) -> None:
        """Register an async subscription factory. It runs after EVERY
        successful (re)connect — it must fully rebuild its subscriptions
        (fresh reqMktData etc.) and overwrite the brain's ticker refs."""
        self._subs.append((name, factory))

    def add_reconnect_callback(self, fn: Callable[[], None]) -> None:
        """Sync callback fired after a successful reconnect + resubscribe.
        Brains use this to reset feed-freshness anchors (last_tick_ts etc.)
        so the silence detector gets a grace period instead of immediately
        re-kicking a connection that just came back."""
        self._reconnect_cbs.append(fn)

    # ── Public lifecycle ──────────────────────────────────────────────────────

    async def start(self) -> None:
        """Connect (retrying forever) and run all subscription factories.
        Replaces the old single-shot `await ib.connectAsync(...)` at boot:
        a brain launched while the Gateway is down now simply waits for it."""
        self._want_connected = True
        await self._connect_until_up(initial=True)

    def shutdown(self) -> None:
        """Deliberate disconnect (self-shutdown windows, KeyboardInterrupt).
        Sets _want_connected=False FIRST so the disconnect event doesn't
        trigger a pointless reconnect loop."""
        self._want_connected = False
        try:
            if self._reconnect_task and not self._reconnect_task.done():
                self._reconnect_task.cancel()
        except Exception:
            pass
        try:
            if self.ib.isConnected():
                self.ib.disconnect()
        except Exception:
            pass

    async def ensure_alive(self) -> None:
        """Backstop — call once per brain loop tick. Covers any case where
        the disconnectedEvent was missed or task scheduling failed."""
        try:
            if not self._want_connected:
                return
            if self._pending_kick_reason:
                reason, self._pending_kick_reason = self._pending_kick_reason, None
                await self.force_reconnect(reason)
                return
            if not self.ib.isConnected() and not self._reconnecting:
                self._spawn_reconnect("ensure_alive: socket down (event missed?)")
        except Exception as e:  # never propagate into the trading loop
            log.debug("[CONN:%s] ensure_alive swallow: %s", self.module, e)

    def kick(self, reason: str) -> bool:
        """Force a full reconnect cycle from SYNC brain code (feed-silence
        detectors). Rate-limited so a 5s status loop can call it freely.
        Returns True if a cycle was scheduled."""
        now = time.time()
        if now - self._last_kick_ts < self.kick_min_interval:
            return False
        self._last_kick_ts = now
        log.warning("[CONN:%s] kick requested: %s", self.module, reason)
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.force_reconnect(reason))
            return True
        except RuntimeError:
            # No running loop in this context — ensure_alive() picks it up.
            self._pending_kick_reason = reason
            return False

    async def force_reconnect(self, reason: str) -> None:
        """Tear the socket down and rebuild connection + subscriptions.
        Used for half-dead sessions: TCP says connected, feed says deaf."""
        try:
            log.warning("[CONN:%s] force reconnect: %s", self.module, reason)
            if self.ib.isConnected():
                try:
                    self.ib.disconnect()   # fires _on_disconnected -> reconnect
                except Exception:
                    pass
                await asyncio.sleep(1.0)
            if self._want_connected and not self._reconnecting:
                self._spawn_reconnect(reason)
        except Exception as e:
            log.error("[CONN:%s] force_reconnect swallow: %s", self.module, e)

    def escalate_gateway_cycle(self, reason: str) -> None:
        """Public escalation hook for modules that detect a failure mode
        invisible to connect-level retries: connectAsync keeps succeeding
        (TCP/session is fine) but the resulting subscriptions never produce
        ticks — e.g. IBKR Error 10197 "competing live session" holds the
        data server-side until Gateway itself re-logs in. A kick()/reconnect
        gets a new clientId against the SAME Gateway session and cannot
        clear that. Writes the same _gw_cycle_request.json the watchdog
        already honors for connect-level escalations (see _escalate)."""
        self._escalate(reason)

    def status(self) -> dict:
        """Telemetry for the brain's state JSON (read by ATHENA STATUS)."""
        self._roll_day()
        return {
            "conn_lib": IB_LIB,
            "conn_connected": self._safe_is_connected(),
            "conn_client_id": self.client_id,
            "conn_up_since": self.connected_since,
            "conn_reconnects_today": self.reconnects_today,
            "conn_last_reconnect": self.last_reconnect_iso,
            "conn_consec_failures": self.consecutive_failures,
            "conn_escalations_today": self.escalations_today,
            "conn_last_escalation": self.last_escalation_iso,
        }

    # ── Internals ─────────────────────────────────────────────────────────────

    def _safe_is_connected(self) -> bool:
        try:
            return bool(self.ib.isConnected())
        except Exception:
            return False

    def _roll_day(self) -> None:
        today = datetime.now().strftime("%Y-%m-%d")
        if today != self._counters_day:
            self._counters_day = today
            self.reconnects_today = 0
            self.escalations_today = 0

    def _next_client_id(self) -> int:
        if self._fixed_client_id is not None:
            return int(self._fixed_client_id)
        return random.randint(_CID_LO, _CID_HI)

    def _on_disconnected(self) -> None:
        """disconnectedEvent handler (runs inside the IB event loop)."""
        if not self._want_connected or self._reconnecting:
            return
        log.warning("[CONN:%s] disconnected event — starting reconnect", self.module)
        self._spawn_reconnect("disconnectedEvent")

    def _spawn_reconnect(self, reason: str) -> None:
        if self._reconnecting:
            return
        self._reconnecting = True   # set BEFORE create_task: no double-spawn
        try:
            loop = asyncio.get_running_loop()
            self._reconnect_task = loop.create_task(self._reconnect_body(reason))
        except RuntimeError:
            # Not inside a loop (shouldn't happen in the brains) — let
            # ensure_alive() retry from the loop next tick.
            self._reconnecting = False
            self._pending_kick_reason = reason

    async def _reconnect_body(self, reason: str) -> None:
        try:
            await self._connect_until_up(initial=False)
        finally:
            self._reconnecting = False

    async def _connect_until_up(self, initial: bool) -> None:
        """Retry connectAsync forever (while wanted), with backoff, a fresh
        clientId per attempt, resubscribe-on-success, and escalation."""
        attempt = 0
        while self._want_connected:
            attempt += 1
            # Defensive teardown of any half-open client before retrying.
            try:
                if self.ib.isConnected():
                    self.ib.disconnect()
            except Exception:
                pass

            cid = self._next_client_id()
            try:
                await self.ib.connectAsync(
                    self.host, self.port, clientId=cid,
                    timeout=self.connect_timeout,
                )
                self.client_id = cid
                try:
                    self.ib.reqMarketDataType(self.market_data_type)
                except Exception as e:
                    log.warning("[CONN:%s] reqMarketDataType(%s) failed: %s",
                                self.module, self.market_data_type, e)

                self._roll_day()
                self.connected_since = time.time()
                self.consecutive_failures = 0
                if not initial:
                    self.reconnects_today += 1
                    self.last_reconnect_iso = datetime.now().isoformat(timespec="seconds")
                log.info("[CONN:%s] %s to IB Gateway %s:%s (clientId=%s, lib=%s)",
                         self.module, "connected" if initial else "RECONNECTED",
                         self.host, self.port, cid, IB_LIB)

                await self._resubscribe_all()
                self._fire_reconnect_cbs(initial)
                return

            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.consecutive_failures += 1
                cf = self.consecutive_failures
                log.warning("[CONN:%s] connect attempt %d failed (clientId=%s): "
                            "%s: %s", self.module, cf, cid, type(e).__name__, e)
                # Escalate at the threshold, then again every 20 failures so a
                # long outage re-raises its hand (watchdog dedupes by ts).
                if cf == self.escalate_after or (
                    cf > self.escalate_after
                    and (cf - self.escalate_after) % 20 == 0
                ):
                    self._escalate(
                        f"{cf} consecutive connect failures "
                        f"(last: {type(e).__name__}: {e})"
                    )
                # Backoff: 2,4,8,16,32,60,60,... plus jitter.
                delay = min(2.0 * (2 ** min(attempt - 1, 5)), self.backoff_max)
                delay += random.uniform(0.0, 1.5)
                await asyncio.sleep(delay)

    async def _resubscribe_all(self) -> None:
        """Run every registered subscription factory. Subscriptions do not
        survive a Gateway restart, so this runs after EVERY connect."""
        for name, factory in self._subs:
            try:
                await factory()
                log.info("[CONN:%s] resubscribed: %s", self.module, name)
            except Exception as e:
                # A failed subscribe is not fatal — the brain's feed-silence
                # detector will kick() us and we try again on the next cycle.
                log.error("[CONN:%s] resubscribe '%s' failed: %s: %s",
                          self.module, name, type(e).__name__, e)

    def _fire_reconnect_cbs(self, initial: bool) -> None:
        if initial:
            return
        for fn in self._reconnect_cbs:
            try:
                fn()
            except Exception as e:
                log.warning("[CONN:%s] reconnect callback failed: %s", self.module, e)

    def _escalate(self, reason: str) -> None:
        """Atomically write the Gateway cycle-request flag for the watchdog.
        The watchdog owns caps/cooldowns/Telegram; we just raise our hand."""
        try:
            self._roll_day()
            payload = {
                "module": self.module,
                "reason": reason,
                "ts": time.time(),
                "iso": datetime.now().isoformat(timespec="seconds"),
                "pid": os.getpid(),
                "consec_failures": self.consecutive_failures,
            }
            tmp = CYCLE_REQUEST_PATH.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, indent=2))
            os.replace(tmp, CYCLE_REQUEST_PATH)   # atomic on NTFS
            self.escalations_today += 1
            self.last_escalation_iso = payload["iso"]
            log.error("[CONN:%s] ESCALATED — wrote Gateway cycle request (%s)",
                      self.module, reason)
        except Exception as e:
            log.error("[CONN:%s] escalation write failed: %s", self.module, e)
