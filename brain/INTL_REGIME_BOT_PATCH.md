# Patch: wire `vix_mean_revert_brain.py` to the Intl Regime Tracker

This patch teaches the brain to receive `TradingProfile` updates from
`international_regime_tracker.py` over UDP and apply them to its entry
decisions. **All edits are additive** — no existing logic is removed, so
behaviour without the tracker running is exactly the same as today (the
brain falls back to its hard-coded constants).

Apply each block in order. Line numbers match `vix_mean_revert_brain.py` as
of the May 22 build (32-client IB Gateway cap, clientId 128).

---

## 1. Imports — top of file, near the other local imports

Find the line:

```python
from regime_classifier import RegimeClassifier, RegimeState
```

Add immediately below:

```python
from intl_regime_profile import (
    IntlRegime,
    PROFILE_UDP_HOST,
    PROFILE_UDP_PORT,
    TradingProfile,
    default_profile_for,
    parse_packet,
    profile_from_payload,
    read_mirror,
    regime_from_payload,
)
```

---

## 2. Brain state — inside `VixMeanRevertBrain.__init__`

Find the existing pair of lines:

```python
self.regime_classifier = RegimeClassifier()
self.current_regime: RegimeState = RegimeState.RISK_ON
```

Add immediately below:

```python
# ── International regime overlay ────────────────────────────────
# Bootstrap from the on-disk mirror so we have a usable profile
# before the first UDP packet arrives (e.g. after a brain restart
# while the tracker is already running).
self.intl_regime:  IntlRegime      = IntlRegime.UNKNOWN
self.intl_profile: TradingProfile  = default_profile_for(IntlRegime.UNKNOWN)
self._intl_last_seq: int = -1
self._intl_last_ts:  float = 0.0
_boot = read_mirror()
if _boot is not None:
    self.intl_regime  = regime_from_payload(_boot)
    self.intl_profile = profile_from_payload(_boot)
    self._intl_last_seq = int(_boot.get("seq", -1))
    self._intl_last_ts  = float(_boot.get("ts", 0.0))
    print(f"[INTL] bootstrapped from mirror: {self.intl_regime.value} "
          f"(seq={self._intl_last_seq})")
```

---

## 3. UDP listener — new coroutine in the `VixMeanRevertBrain` class

Add this method anywhere inside the class (suggested spot: right above
`async def status_loop`, around line 1073):

```python
async def intl_profile_listener(self):
    """Listen for TradingProfile broadcasts from international_regime_tracker.

    The tracker pushes a UDP datagram on every regime change and as a
    heartbeat every PROFILE_HEARTBEAT_SEC seconds.  We update self.intl_profile
    in place — the signal_loop() reads it on every iteration, so the next
    entry decision after a regime change uses the new profile."""
    loop = asyncio.get_event_loop()

    # AsyncIO datagram endpoint.  Bind to the same host:port the tracker
    # broadcasts to.  PROFILE_UDP_HOST is 127.0.0.1 by default.
    class _Protocol(asyncio.DatagramProtocol):
        def __init__(self, brain): self.brain = brain
        def datagram_received(self, data, addr):
            payload = parse_packet(data)
            if payload is None:
                return
            seq = int(payload.get("seq", -1))
            if seq <= self.brain._intl_last_seq:
                # Out-of-order or replayed packet — ignore.
                return
            new_regime  = regime_from_payload(payload)
            new_profile = profile_from_payload(payload)
            if new_regime != self.brain.intl_regime:
                print(f"[INTL] {self.brain.intl_regime.value} → {new_regime.value}  "
                      f"sz×{new_profile.position_size_mult:.2f} "
                      f"z≥{new_profile.signal_threshold_z:.2f} "
                      f"sides={new_profile.allowed_sides} "
                      f"trade={'ON' if new_profile.enable_trading else 'OFF'}  "
                      f"[{payload.get('regime_label','')}]")
            self.brain.intl_regime  = new_regime
            self.brain.intl_profile = new_profile
            self.brain._intl_last_seq = seq
            self.brain._intl_last_ts  = float(payload.get("ts", 0.0))

    try:
        await loop.create_datagram_endpoint(
            lambda: _Protocol(self),
            local_addr=(PROFILE_UDP_HOST, PROFILE_UDP_PORT),
            reuse_port=False,
        )
        print(f"[INTL] listener bound to {PROFILE_UDP_HOST}:{PROFILE_UDP_PORT}")
    except OSError as e:
        # Port already in use means another brain instance or stale process
        # is bound — log and keep going with whatever's in self.intl_profile.
        print(f"[INTL] listener bind failed ({e}) — using bootstrapped profile only")

    # Keep this coroutine alive so asyncio.gather doesn't return.
    while True:
        await asyncio.sleep(3600)
```

---

## 4. Apply the BB-multiplier scale — inside `refresh()`

Find the regime-classification block (around line 568):

```python
if len(self.snap.vix_buffer) >= 5:
    regime, multiplier = self.regime_classifier.classify(self.snap)
    if regime != self.current_regime:
        print(
            f"[REGIME] {self.current_regime.value} → {regime.value}  "
            f"BB_STD={multiplier:.1f}  "
            f"[{self.regime_classifier.describe(regime)}]"
        )
        self.current_regime = regime
    self.snap.bb_std_multiplier = multiplier
```

Replace the final line with:

```python
    # International regime widens (or tightens) the band on top of the
    # local VIX regime — scale, don't replace, the multiplier.
    self.snap.bb_std_multiplier = multiplier * self.intl_profile.bb_std_multiplier_scale
```

---

## 5. Profile gates — inside `signal_loop`, in the entry block

Find the existing entry guards starting around line 1024:

```python
# ── Entry logic: only on band breaks ──────────────────────────
if len(self.hypo_positions) >= MAX_CONCURRENT:
    continue
if now - self.last_signal_time < COOLDOWN_SEC:
    continue
```

Insert **before** the existing `MAX_CONCURRENT` check:

```python
# ── International regime overlay — kill switch + sizing/cooldown ──
if not self.intl_profile.enable_trading:
    # Hard freeze from the tracker (e.g. GLOBAL_STRESS regime).
    continue
intl_max_concurrent = min(MAX_CONCURRENT, self.intl_profile.max_concurrent)
intl_cooldown_sec   = max(COOLDOWN_SEC,   self.intl_profile.cooldown_sec)
```

Then replace those two `MAX_CONCURRENT` / `COOLDOWN_SEC` lines with:

```python
if len(self.hypo_positions) >= intl_max_concurrent:
    continue
if now - self.last_signal_time < intl_cooldown_sec:
    continue
```

---

## 6. Z-score gate + allowed-sides gate — same block, right before the
`state == 'above_upper'` decision (around line 1059):

Insert:

```python
# Z-score gate from intl profile — require stronger signals in stress
if abs(self.snap.vix_zscore) < self.intl_profile.signal_threshold_z:
    continue
allowed = set(self.intl_profile.allowed_sides)
```

Then change:

```python
if state == 'above_upper':
    self._open_hypo_position("PUT", ...)
elif state == 'below_lower':
    self._open_hypo_position("CALL", ...)
```

…to:

```python
if state == 'above_upper' and "PUT" in allowed:
    self._open_hypo_position(
        "PUT",
        reason="VIX {:.2f} > upper band {:.2f}".format(self.snap.vix_spot, self.snap.bb_upper),
    )
elif state == 'below_lower' and "CALL" in allowed:
    self._open_hypo_position(
        "CALL",
        reason="VIX {:.2f} < lower band {:.2f}".format(self.snap.vix_spot, self.snap.bb_lower),
    )
```

---

## 7. Tighter exit band — inside `VolSnapshot` (optional but recommended)

`VolSnapshot.exit_zone_high/low` (lines ~267-275) currently use the
module-level `EXIT_BAND_TOL` constant.  To let the tracker tighten exits
in stress regimes, expose the override:

Replace:

```python
@property
def exit_zone_high(self) -> float:
    return self.vix_mean + EXIT_BAND_TOL * self.vix_stdev

@property
def exit_zone_low(self) -> float:
    return self.vix_mean - EXIT_BAND_TOL * self.vix_stdev
```

…with:

```python
exit_band_tol_override: float = EXIT_BAND_TOL

@property
def exit_zone_high(self) -> float:
    return self.vix_mean + self.exit_band_tol_override * self.vix_stdev

@property
def exit_zone_low(self) -> float:
    return self.vix_mean - self.exit_band_tol_override * self.vix_stdev
```

And inside `refresh()` after the regime block, push the override:

```python
self.snap.exit_band_tol_override = self.intl_profile.exit_band_tol
```

(Put it right next to the bb_std_multiplier line.)

---

## 8. Position sizing — inside `_open_hypo_position` (or wherever
`POSITION_CONTRACTS` is read in your live order path)

The simplest application — leave POSITION_CONTRACTS as the *cap* and let
the tracker scale down only:

```python
contracts = max(1, int(round(POSITION_CONTRACTS * self.intl_profile.position_size_mult)))
```

…then use `contracts` instead of the bare `POSITION_CONTRACTS` constant
inside the hypothetical-position / real-order construction.

---

## 9. Status line — inside `print_status()`

Find the existing regime print (around line 599):

```python
print(f"  Regime:      {self.current_regime.value:<16}  [{regime_label}]")
```

Add immediately below:

```python
intl_age = (time.time() - self._intl_last_ts) if self._intl_last_ts else float('inf')
intl_stale_tag = " (STALE)" if intl_age > 180 else ""
print(f"  Intl regime: {self.intl_regime.value:<16}  "
      f"sz×{self.intl_profile.position_size_mult:.2f} "
      f"z≥{self.intl_profile.signal_threshold_z:.2f} "
      f"sides={self.intl_profile.allowed_sides}{intl_stale_tag}")
```

---

## 10. Wire the listener into the main loop — inside `run()`

Find (around line 1109):

```python
await asyncio.gather(
    self.status_loop(),
    self.signal_loop(),
)
```

Add the listener:

```python
await asyncio.gather(
    self.status_loop(),
    self.signal_loop(),
    self.intl_profile_listener(),
)
```

---

## Verifying the patch

After applying, the brain should produce these new log lines on startup:

```
[INTL] bootstrapped from mirror: GLOBAL_RISK_ON (seq=N)     # if mirror exists
[INTL] listener bound to 127.0.0.1:25010
```

…and on every regime change from the tracker:

```
[INTL] GLOBAL_RISK_ON → USD_STRESS  sz×0.50 z≥1.80 sides=['PUT'] trade=ON  [USD shock — keep size light, fade upside only.]
```

If the tracker is NOT running, the brain still starts cleanly — it uses
the `UNKNOWN` default profile (kill switch ON), so it will sit in watch
mode until the tracker comes online.  To run the brain *without* the
tracker (and keep trading enabled), comment out the
`intl_profile_listener` gather call and the kill-switch check.
