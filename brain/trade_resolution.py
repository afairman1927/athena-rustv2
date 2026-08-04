"""
Athena Trade Resolution Filter
==============================
Single source of truth for the question every learner must ask first:

    "Is this trade RESOLVED, or is it still meant to pan out later?"

Operator directive (2026-07-06): trades that are planned to resolve in a
LATER trading session (overnight holds exiting at next RTH open, positions
with later expiries, etc.) must never be scored as losses just because the
learner ran before the plan's horizon arrived. Scoring an unresolved plan
poisons the per-regime stats with a "negative view on something we had
planned on panning out during a later date/time."

Classification
--------------
RESOLVED   -- has a recorded numeric exit P&L (`premium_pnl`). Scoreable.
PENDING    -- no exit yet AND the plan horizon has not passed:
                * `resolve_by` (written by the overnight brain) in the future, or
                * option `expiry` today or later (plan can still pan out).
              NEVER scored. Reported separately.
EXPIRED    -- no exit ever recorded and expiry passed more than
              EXPIRY_GRACE_DAYS ago. The plan objectively did not pan out.
              Scoreable as a full-premium loss ONLY by learners that opt in
              via include_expired=True; default is to just report them.

Used by: athena_learn_counterfactual.py, athena_learn_overnight.py.
(athena_learn.py's own premium_pnl filter already drops PENDING correctly.)
"""

from __future__ import annotations

import datetime as dt
from typing import Any
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

# A trade with no exit whose expiry passed this many days ago is EXPIRED.
# 1 full day of grace covers exercise/settlement record lag.
EXPIRY_GRACE_DAYS = 1

RESOLVED, PENDING, EXPIRED = "RESOLVED", "PENDING", "EXPIRED"


def _parse_expiry(t: dict[str, Any]) -> dt.date | None:
    exp = t.get("expiry")
    if not exp:
        return None
    s = str(exp).strip()
    for fmt in ("%Y%m%d", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(s[:10] if "-" in s else s[:8], fmt).date()
        except ValueError:
            continue
    return None


def _parse_iso(s: Any) -> dt.datetime | None:
    if not s:
        return None
    try:
        d = dt.datetime.fromisoformat(str(s))
        return d if d.tzinfo else d.replace(tzinfo=ET)
    except ValueError:
        return None


def classify(t: dict[str, Any], now: dt.datetime | None = None) -> str:
    """Classify one trade record as RESOLVED / PENDING / EXPIRED."""
    now = now or dt.datetime.now(ET)

    if isinstance(t.get("premium_pnl"), (int, float)):
        return RESOLVED

    # Plan horizon declared by the brain (overnight entries carry resolve_by).
    rb = _parse_iso(t.get("resolve_by"))
    if rb is not None and now < rb:
        return PENDING

    # Option can still pan out until expiry passes.
    exp = _parse_expiry(t)
    if exp is not None:
        if (now.date() - exp).days > EXPIRY_GRACE_DAYS:
            return EXPIRED
        return PENDING

    # No exit, no declared horizon, no expiry: treat as pending same-day,
    # expired after the grace window (measured from entry).
    ent = _parse_iso(t.get("entry_timestamp") or t.get("ts"))
    if ent is not None and (now.date() - ent.date()).days > EXPIRY_GRACE_DAYS:
        return EXPIRED
    return PENDING


def split_trades(
    trades: list[dict[str, Any]],
    now: dt.datetime | None = None,
    include_expired: bool = False,
) -> tuple[list[dict], list[dict], list[dict]]:
    """-> (scoreable, pending, expired).

    `scoreable` = RESOLVED (+ EXPIRED as synthetic full-premium losses when
    include_expired=True; a `premium_pnl = -entry_premium` is stamped on a
    COPY, the original record is never mutated).
    """
    now = now or dt.datetime.now(ET)
    scoreable: list[dict] = []
    pending: list[dict] = []
    expired: list[dict] = []
    for t in trades:
        c = classify(t, now)
        if c == RESOLVED:
            scoreable.append(t)
        elif c == PENDING:
            pending.append(t)
        else:
            expired.append(t)
            if include_expired:
                prem = t.get("entry_premium") or t.get("premium_est") or 0.0
                try:
                    prem = float(prem)
                except (TypeError, ValueError):
                    prem = 0.0
                synth = dict(t)
                synth["premium_pnl"] = -abs(prem)
                synth["_synthetic_expiry_loss"] = True
                scoreable.append(synth)
    return scoreable, pending, expired


def describe_pending(pending: list[dict[str, Any]]) -> list[str]:
    """Human lines for the report: what's deferred and until when."""
    lines = []
    for t in pending:
        side = t.get("side", "?")
        strike = t.get("strike", "?")
        horizon = t.get("resolve_by") or t.get("expiry") or "unknown horizon"
        ent = str(t.get("entry_timestamp") or t.get("ts") or "?")[:16]
        lines.append(
            f"PENDING (not scored): {side} {strike} entered {ent} "
            f"-- plan resolves by {horizon}"
        )
    return lines


if __name__ == "__main__":
    now = dt.datetime.now(ET)
    fake = [
        {"side": "PUT", "premium_pnl": 0.12},                                    # resolved
        {"side": "CALL", "resolve_by": (now + dt.timedelta(hours=10)).isoformat(),
         "entry_timestamp": now.isoformat()},                                    # pending by plan
        {"side": "PUT", "expiry": (now + dt.timedelta(days=3)).strftime("%Y%m%d"),
         "entry_timestamp": now.isoformat()},                                    # pending by expiry
        {"side": "PUT", "expiry": (now - dt.timedelta(days=5)).strftime("%Y%m%d"),
         "entry_premium": 0.30, "entry_timestamp": (now - dt.timedelta(days=6)).isoformat()},  # expired
    ]
    s, p, e = split_trades(fake)
    assert len(s) == 1 and len(p) == 2 and len(e) == 1, (len(s), len(p), len(e))
    s2, _, _ = split_trades(fake, include_expired=True)
    assert len(s2) == 2 and s2[-1]["premium_pnl"] == -0.30
    print("trade_resolution self-test OK")
    for line in describe_pending(p):
        print(" ", line)
