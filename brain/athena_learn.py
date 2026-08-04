"""
Athena In-Session Learning Layer
=================================
Telemetry + adjustment layer.  Separate process from the brain so iterating
on the meta-layer never affects live trading.

Knobs adjusted
--------------
  position_size_mult  (per-regime) -- scales POSITION_CONTRACTS per regime.
                                       Dead on a 1-contract base (floor trap).
                                       Kept for when base size grows.
  bb_std_mult         (global)     -- Bollinger band width.  The LIVE knob:
                                       higher = tighter bands = fewer entries.
                                       Brain reads this at startup each session.

Usage
-----
  python -m brain.athena_learn              # apply within guardrails
  python -m brain.athena_learn --dry-run    # compute + show, write nothing
  python -m brain.athena_learn --report     # scoreboard only
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parent
TRADES_LOG    = Path(os.getenv("ATHENA_TRADES_LOG",        str(_REPO / "vix_trades.json")))
REGIME_MIRROR = Path(os.getenv("ATHENA_INTL_PROFILE_PATH", str(_REPO / "intl_regime_profile.json")))
OVERRIDES_OUT = Path(os.getenv("ATHENA_LEARNED_OVERRIDES", str(_HERE / "learned_overrides.json")))
LEARN_LOG     = Path(os.getenv("ATHENA_LEARN_LOG",         str(_REPO / "_athena_learn.log")))

# Scanner books (equity MR + VIX trend) — graded SEPARATELY from the VIX regime
# model so their P&L never pollutes the proven per-regime learner.
SCANNER_TRADES        = Path(os.getenv("ATHENA_SCANNER_TRADES_LOG", str(_REPO / "scanner_trades.json")))
SCANNER_OVERRIDES_OUT = Path(os.getenv("ATHENA_LEARNED_SCANNER",    str(_HERE / "learned_scanner.json")))
# Per-book knobs the school tunes from each book's own paper/live results.
BOOK_SIZE_MIN, BOOK_SIZE_MAX, BOOK_SIZE_DEF = 0.5, 1.5, 1.0   # sizing multiplier
BOOK_CONF_MIN, BOOK_CONF_MAX = 0.45, 0.85                     # confidence-floor range
BOOK_LEARN_RATE       = 0.30
MIN_TRADES_PER_BOOK   = int(os.getenv("ATHENA_LEARN_MIN_TRADES_BOOK", "6"))

# ---------------------------------------------------------------------------
# Guardrails -- the adjuster CANNOT move a knob outside these bounds.
# ---------------------------------------------------------------------------
GUARDRAILS: dict[str, dict[str, float]] = {
    "position_size_mult": {"min": 0.40, "max": 1.25, "default": 1.0},
    "bb_std_mult":        {"min": 1.2,  "max": 2.0,  "default": 1.5},
}

# Sample-size floors
MIN_TRADES_PER_REGIME = int(os.getenv("ATHENA_LEARN_MIN_TRADES",        "8"))
MIN_TRADES_GLOBAL     = int(os.getenv("ATHENA_LEARN_MIN_TRADES_GLOBAL", "8"))

# Learning rates
LEARN_RATE    = float(os.getenv("ATHENA_LEARN_RATE",    "0.25"))
BB_LEARN_RATE = float(os.getenv("ATHENA_BB_LEARN_RATE", "0.15"))

# Spread-cost hold floor: if avg hold (minutes) is below this when losing,
# the problem is spread cost eating premium on short exits — NOT signal quality.
# Widening the bands further would reduce frequency but still lose to spread on
# any trade that exits before enough premium develops.  Freeze bb_std_mult and
# let vix_mean_revert_brain.py's MIN_HOLD_MIN_BEFORE_EXIT fix the hold time first.
# Override: set ATHENA_BB_HOLD_FLOOR=0 in env to disable the freeze.
BB_HOLD_FLOOR = float(os.getenv("ATHENA_BB_HOLD_FLOOR", "2.0"))

# Defensive regimes -- never sized up regardless of P&L
NEVER_SIZE_UP = {"GLOBAL_STRESS", "FLIGHT_TO_QUALITY", "USD_STRESS", "UNKNOWN"}

# Rolling window (Fix 2)
# How many past calendar sessions to include.  Sessions older than this are
# dropped entirely -- not down-weighted, just gone.
ROLLING_WINDOW_SESSIONS = int(os.getenv("ATHENA_LEARN_ROLLING_SESSIONS", "15"))
# Recency half-life in sessions.  A session N sessions back has relative weight
# 0.5^(N / half_life).  Default 10 means a session 10 trading days ago counts
# half as much as today.
RECENCY_HALF_LIFE = float(os.getenv("ATHENA_LEARN_HALF_LIFE", "10.0"))


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
def _log(msg: str) -> None:
    line = f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}  {msg}"
    print(line)
    try:
        with open(LEARN_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Telemetry: load trades
# ---------------------------------------------------------------------------
def load_trades() -> list[dict[str, Any]]:
    """Load the brain trade log. Returns [] if absent/unreadable."""
    if not TRADES_LOG.exists():
        _log(f"[LEARN] no trade log at {TRADES_LOG} -- nothing to learn from yet.")
        return []
    try:
        with open(TRADES_LOG, encoding="utf-8") as f:
            data = json.load(f)
        raw = data if isinstance(data, list) else []
        # Filter out orphaned ENTRY-only events (no exit matched, premium_pnl=None).
        return [t for t in raw if t.get("premium_pnl") is not None]
    except (json.JSONDecodeError, OSError) as e:
        _log(f"[LEARN] trade log unreadable ({e}) -- skipping cycle.")
        return []


# ---------------------------------------------------------------------------
# Summarise: all-time baseline
# ---------------------------------------------------------------------------
def summarise_by_regime(trades: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per-regime outcome stats -- all trades, no recency weighting.
    Used as an all-time baseline in the scoreboard report.
    The learner uses summarise_rolling() instead.
    """
    buckets: dict[str, list[dict]] = defaultdict(list)
    for t in trades:
        regime = t.get("entry_regime", "UNKNOWN") or "UNKNOWN"
        buckets[regime].append(t)

    summary: dict[str, dict[str, Any]] = {}
    for regime, ts in buckets.items():
        pnls = [float(t.get("premium_pnl", 0.0)) for t in ts]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p < 0]
        gross_win  = sum(wins)
        gross_loss = abs(sum(losses))
        profit_factor = (
            (gross_win / gross_loss) if gross_loss > 0
            else float("inf") if gross_win > 0 else 0.0
        )
        holds = [float(t.get("held_min", 0.0)) for t in ts]
        summary[regime] = {
            "trades":        len(ts),
            "win_rate":      (len(wins) / len(ts) * 100.0) if ts else 0.0,
            "total_pnl":     round(sum(pnls), 2),
            "avg_pnl":       round(sum(pnls) / len(ts), 4) if ts else 0.0,
            "profit_factor": round(profit_factor, 2) if profit_factor != float("inf") else 999.0,
            "avg_hold_min":  round(sum(holds) / len(holds), 1) if holds else 0.0,
        }
    return summary


# ---------------------------------------------------------------------------
# Summarise: rolling window with recency weighting (Fix 2)
# ---------------------------------------------------------------------------
def _session_key(trade: dict) -> str:
    """Extract YYYY-MM-DD from entry_timestamp for session grouping."""
    ts = trade.get("entry_timestamp", "") or ""
    return ts[:10] if len(ts) >= 10 else "unknown"


def summarise_rolling(
    trades: list[dict[str, Any]],
    n_sessions: int = ROLLING_WINDOW_SESSIONS,
) -> dict[str, dict[str, Any]]:
    """Per-regime stats with exponential recency weighting across sessions.

    Groups trades by calendar date (one trading day = one session).
    Keeps only the most recent n_sessions dates; older sessions are dropped.
    Within the window each session is weighted by:
        w = exp(-ln(2) / RECENCY_HALF_LIFE * age)
    where age=0 is the most recent session.  At the default half-life of 10,
    a session 10 trading days back counts half as much as today.

    Returns the same schema as summarise_by_regime() so all downstream callers
    (propose_size_mult, _agg_stats, propose_bb_std_mult) need no changes.
    Falls back to summarise_by_regime() when no dateable trades exist.

    Extra metadata keys (prefixed _) are added for the scoreboard report;
    the scoring functions ignore them.
    """
    sessions: dict[str, list[dict]] = defaultdict(list)
    for t in trades:
        key = _session_key(t)
        if key != "unknown":
            sessions[key].append(t)

    if not sessions:
        return summarise_by_regime(trades)

    sorted_dates = sorted(sessions.keys())[-n_sessions:]
    n   = len(sorted_dates)
    lam = math.log(2.0) / RECENCY_HALF_LIFE

    acc: dict[str, dict[str, float]] = defaultdict(lambda: {
        "w_trades": 0.0, "w_wins": 0.0, "w_pnl": 0.0,
        "w_gw": 0.0, "w_gl": 0.0, "w_hold": 0.0, "w_total": 0.0,
    })

    for i, date in enumerate(sorted_dates):
        age    = (n - 1) - i
        weight = math.exp(-lam * age)
        by_regime: dict[str, list] = defaultdict(list)
        for t in sessions[date]:
            r = t.get("entry_regime", "UNKNOWN") or "UNKNOWN"
            by_regime[r].append(t)

        for regime, ts in by_regime.items():
            pnls  = [float(t.get("premium_pnl", 0.0)) for t in ts]
            wins  = sum(1 for p in pnls if p > 0)
            gw    = sum(p for p in pnls if p > 0)
            gl    = abs(sum(p for p in pnls if p < 0))
            holds = [float(t.get("held_min", 0.0)) for t in ts]

            a = acc[regime]
            a["w_trades"] += weight * len(ts)
            a["w_wins"]   += weight * wins
            a["w_pnl"]    += weight * sum(pnls)
            a["w_gw"]     += weight * gw
            a["w_gl"]     += weight * gl
            a["w_hold"]   += weight * (sum(holds) / len(holds) if holds else 0.0)
            a["w_total"]  += weight

    summary: dict[str, dict[str, Any]] = {}
    for regime, a in acc.items():
        wt = a["w_trades"]
        if wt < 1e-9:
            continue
        gw = a["w_gw"]
        gl = a["w_gl"]
        pf = round(gw / gl, 2) if gl > 0 else (999.0 if gw > 0 else 0.0)
        summary[regime] = {
            "trades":        max(1, round(wt)),
            "win_rate":      round(a["w_wins"] / wt * 100.0, 1),
            "total_pnl":     round(a["w_pnl"], 2),
            "avg_pnl":       round(a["w_pnl"] / wt, 4),
            "profit_factor": pf,
            "avg_hold_min":  round(a["w_hold"] / a["w_total"], 1),
            "_sessions":     n,
            "_oldest":       sorted_dates[0],
            "_newest":       sorted_dates[-1],
        }
    return summary


# ---------------------------------------------------------------------------
# Adjustment: score -> guardrailed proposal
# ---------------------------------------------------------------------------
def _clamp(value: float, knob: str) -> float:
    g = GUARDRAILS[knob]
    return max(g["min"], min(g["max"], value))


def propose_size_mult(regime: str, stats: dict[str, Any], current: float) -> tuple[float, str]:
    """Propose a guardrailed position_size_mult for one regime."""
    g = GUARDRAILS["position_size_mult"]
    n = stats["trades"]

    if n < MIN_TRADES_PER_REGIME:
        return current, (
            f"held at {current:.2f} -- only {n} trades "
            f"(< {MIN_TRADES_PER_REGIME} min sample)"
        )

    pf    = stats["profit_factor"]
    total = stats["total_pnl"]

    if total > 0 and pf >= 1.5:
        target = g["max"]
        why = f"winning (PF {pf:.2f}, P&L ${total:+.0f}) -> size toward {target:.2f}"
    elif total < 0:
        target = g["min"]
        why = f"losing (PF {pf:.2f}, P&L ${total:+.0f}) -> size toward {target:.2f}"
    else:
        target = g["default"]
        why = f"flat (PF {pf:.2f}, P&L ${total:+.0f}) -> drift toward neutral {target:.2f}"

    if regime in NEVER_SIZE_UP and target > current:
        return current, f"held at {current:.2f} -- {regime} is defensive, never sized up"

    proposed = current + LEARN_RATE * (target - current)
    proposed = round(_clamp(proposed, "position_size_mult"), 3)
    return proposed, why


def _agg_stats(summary: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Aggregate per-regime stats into a single all-regime view."""
    all_pnls: list[float] = []
    all_trades = 0
    all_wins   = 0
    hold_vals: list[float] = []
    for stats in summary.values():
        all_trades += stats["trades"]
        all_wins   += round(stats["trades"] * stats["win_rate"] / 100.0)
        all_pnls.append(stats["total_pnl"])
        h = stats.get("avg_hold_min", 0.0)
        if h > 0:
            hold_vals.append(h)

    total_pnl  = round(sum(all_pnls), 2)
    gross_win  = sum(p for p in all_pnls if p > 0)
    gross_loss = abs(sum(p for p in all_pnls if p < 0))
    pf = (round(gross_win / gross_loss, 2) if gross_loss > 0
          else 999.0 if gross_win > 0 else 0.0)
    avg_hold = round(sum(hold_vals) / len(hold_vals), 1) if hold_vals else 0.0
    return {
        "trades":        all_trades,
        "win_rate":      round(all_wins / all_trades * 100.0, 1) if all_trades else 0.0,
        "total_pnl":     total_pnl,
        "avg_pnl":       round(total_pnl / all_trades, 4) if all_trades else 0.0,
        "profit_factor": pf,
        "avg_hold_min":  avg_hold,
    }


def propose_bb_std_mult(agg_stats: dict[str, Any], current: float) -> tuple[float, str]:
    """Propose a guardrailed bb_std_mult based on all-regime aggregate P&L.

    bb_std_mult is the LIVE knob -- it tightens/loosens Bollinger bands for
    every entry regardless of regime.  Unlike size_mult (dead on a 1-contract
    base), this actually changes how often the brain fires.

    Losing  -> raise bb_std_mult (tighter bands, only trade bigger spikes)
    Winning -> lower  bb_std_mult (looser bands, capture smaller moves too)
    Neutral -> drift toward guardrail default (1.5)
    """
    g = GUARDRAILS["bb_std_mult"]
    n = agg_stats["trades"]

    if n < MIN_TRADES_GLOBAL:
        return current, (
            f"held at {current:.2f} -- only {n} total trades "
            f"(< {MIN_TRADES_GLOBAL} min)"
        )

    pf       = agg_stats["profit_factor"]
    total    = agg_stats["total_pnl"]
    avg_hold = agg_stats.get("avg_hold_min", 0.0)

    # Spread-cost freeze: when losing AND avg hold is short, the root cause is
    # that trades exit before enough premium develops to clear the bid-ask spread.
    # Widening bb_std_mult (raising the entry threshold) reduces frequency but
    # doesn't fix the hold-time problem.  Freeze the knob until hold time improves
    # via vix_mean_revert_brain.py's MIN_HOLD_MIN_BEFORE_EXIT.
    if total < 0 and BB_HOLD_FLOOR > 0 and 0 < avg_hold < BB_HOLD_FLOOR:
        return current, (
            f"frozen — avg hold {avg_hold:.1f}m < {BB_HOLD_FLOOR:.1f}m floor; "
            f"losses appear spread-driven (PF {pf:.2f}), widening bands won't help"
        )

    if total > 0 and pf >= 1.5:
        target = g["min"]
        why = f"winning (PF {pf:.2f}, P&L ${total:+.0f}) -> loosen bands toward {target:.2f}"
    elif total < 0:
        target = g["max"]
        why = f"losing (PF {pf:.2f}, P&L ${total:+.0f}) -> tighten bands toward {target:.2f}"
    else:
        target = g["default"]
        why = f"neutral (PF {pf:.2f}, P&L ${total:+.0f}) -> drift toward default {target:.2f}"

    proposed = current + BB_LEARN_RATE * (target - current)
    proposed = round(_clamp(proposed, "bb_std_mult"), 3)
    return proposed, why


# ---------------------------------------------------------------------------
# Memory: load/save overrides with audit trail
# ---------------------------------------------------------------------------
def load_overrides() -> dict[str, Any]:
    if not OVERRIDES_OUT.exists():
        return {"version": 2, "global": {}, "regimes": {}, "history": []}
    try:
        with open(OVERRIDES_OUT, encoding="utf-8") as f:
            d = json.load(f)
        d.setdefault("global",  {})
        d.setdefault("regimes", {})
        d.setdefault("history", [])
        return d
    except (json.JSONDecodeError, OSError):
        return {"version": 2, "global": {}, "regimes": {}, "history": []}


def save_overrides(ov: dict[str, Any]) -> None:
    tmp = OVERRIDES_OUT.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(ov, f, indent=2)
    os.replace(tmp, OVERRIDES_OUT)


# ---------------------------------------------------------------------------
# The engine
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Scanner-book school: grade EQUITY / VIX-TREND books, tune size + confidence.
# ---------------------------------------------------------------------------
def _clamp2(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def load_scanner_trades() -> list[dict[str, Any]]:
    """Load scanner_trades.json (equity MR + VIX trend closes). [] if absent."""
    try:
        if not SCANNER_TRADES.exists():
            return []
        raw = json.loads(SCANNER_TRADES.read_text(encoding="utf-8"))
        return [t for t in raw if isinstance(t, dict) and t.get("pnl_pct") is not None]
    except Exception as e:
        _log(f"[LEARN] scanner trade log unreadable ({e}) -- skipping book cycle.")
        return []


def _book_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Grade a set of trades on pnl_pct (comparable across books/prices)."""
    pcts    = [float(r.get("pnl_pct", 0.0)) for r in rows]
    dollars = [float(r.get("pnl", 0.0)) for r in rows]
    wins    = [p for p in pcts if p > 0]
    losses  = [p for p in pcts if p < 0]
    gw, gl  = sum(wins), abs(sum(losses))
    pf      = (gw / gl) if gl > 0 else (999.0 if gw > 0 else 0.0)
    n       = len(rows)
    return {
        "trades":        n,
        "win_rate":      round(len(wins) / n * 100.0, 1) if n else 0.0,
        "avg_pnl_pct":   round(sum(pcts) / n, 4) if n else 0.0,
        "total_pnl_pct": round(sum(pcts), 4),
        "total_pnl":     round(sum(dollars), 2),
        "profit_factor": round(pf, 2),
    }


def summarise_books(trades: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per-book stats: overall + a per-regime breakdown."""
    by_book: dict[str, list] = defaultdict(list)
    for t in trades:
        by_book[t.get("book", "UNKNOWN") or "UNKNOWN"].append(t)
    out: dict[str, dict[str, Any]] = {}
    for book, rows in by_book.items():
        by_reg: dict[str, list] = defaultdict(list)
        for r in rows:
            by_reg[r.get("entry_regime", "UNKNOWN") or "UNKNOWN"].append(r)
        out[book] = {
            "overall":   _book_stats(rows),
            "by_regime": {rg: _book_stats(rs) for rg, rs in sorted(by_reg.items())},
        }
    return out


def propose_book_size_mult(stats: dict[str, Any], current: float) -> tuple[float, str]:
    n = stats["trades"]
    if n < MIN_TRADES_PER_BOOK:
        return current, f"held {current:.2f} -- only {n} trades (< {MIN_TRADES_PER_BOOK})"
    pf, wr, tot = stats["profit_factor"], stats["win_rate"], stats["total_pnl_pct"]
    if tot > 0 and pf >= 1.3 and wr >= 55:
        target, why = BOOK_SIZE_MAX, f"winning (WR {wr:.0f}%, PF {pf:.2f}) -> size up"
    elif tot < 0 or wr < 45:
        target, why = BOOK_SIZE_MIN, f"losing (WR {wr:.0f}%, PF {pf:.2f}) -> size down"
    else:
        target, why = BOOK_SIZE_DEF, f"flat (WR {wr:.0f}%, PF {pf:.2f}) -> neutral"
    proposed = round(_clamp2(current + BOOK_LEARN_RATE * (target - current), BOOK_SIZE_MIN, BOOK_SIZE_MAX), 3)
    return proposed, why


def propose_book_min_conf(stats: dict[str, Any], current: float) -> tuple[float, str]:
    n = stats["trades"]
    if n < MIN_TRADES_PER_BOOK:
        return current, f"held {current:.2f} -- only {n} trades"
    pf, wr, tot = stats["profit_factor"], stats["win_rate"], stats["total_pnl_pct"]
    if wr < 45 or tot < 0:
        target, why = BOOK_CONF_MAX, f"losing -> raise the bar (be pickier) toward {BOOK_CONF_MAX:.2f}"
    elif wr >= 60 and pf >= 1.5:
        target, why = BOOK_CONF_MIN, f"strong -> lower the bar toward {BOOK_CONF_MIN:.2f}"
    else:
        target, why = (BOOK_CONF_MIN + BOOK_CONF_MAX) / 2.0, "middling -> drift to mid"
    proposed = round(_clamp2(current + BOOK_LEARN_RATE * (target - current), BOOK_CONF_MIN, BOOK_CONF_MAX), 3)
    return proposed, why


def book_recommend_enable(stats: dict[str, Any]) -> bool:
    """Advisory only — NEVER flips the live flags. Surfaces 'this book looks
    good enough to consider enabling live.'"""
    return (stats["trades"] >= MIN_TRADES_PER_BOOK
            and stats["win_rate"] >= 55.0
            and stats["profit_factor"] >= 1.3
            and stats["total_pnl_pct"] > 0)


def load_scanner_overrides() -> dict[str, Any]:
    try:
        if SCANNER_OVERRIDES_OUT.exists():
            d = json.loads(SCANNER_OVERRIDES_OUT.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                d.setdefault("books", {})
                return d
    except Exception:
        pass
    return {"version": 1, "books": {}, "history": []}


def _save_scanner_overrides(doc: dict[str, Any]) -> None:
    tmp = SCANNER_OVERRIDES_OUT.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2)
    os.replace(tmp, SCANNER_OVERRIDES_OUT)


def learn_scanner_books(dry_run: bool = False) -> dict[str, Any]:
    """Grade each scanner book and tune its size_mult + min_confidence."""
    trades = load_scanner_trades()
    summ   = summarise_books(trades)
    prev   = load_scanner_overrides()
    prev_books = prev.get("books", {})
    books_out: dict[str, Any] = {}
    changes: list[str] = []

    for book, s in sorted(summ.items()):
        ov = s["overall"]
        cur_size = float(prev_books.get(book, {}).get("size_mult", BOOK_SIZE_DEF))
        cur_conf = float(prev_books.get(book, {}).get("min_confidence", BOOK_CONF_MIN))
        new_size, why_s = propose_book_size_mult(ov, cur_size)
        new_conf, why_c = propose_book_min_conf(ov, cur_conf)
        rec = book_recommend_enable(ov)
        books_out[book] = {
            "size_mult":       new_size,
            "min_confidence":  new_conf,
            "recommend_enable": rec,
            "overall":         ov,
            "by_regime":       s["by_regime"],
            "updated":         datetime.now(timezone.utc).isoformat(),
            "rationale":       {"size": why_s, "conf": why_c},
        }
        if abs(new_size - cur_size) > 1e-6 or abs(new_conf - cur_conf) > 1e-6:
            changes.append(f"{book}: size {cur_size:.2f}->{new_size:.2f}, minConf {cur_conf:.2f}->{new_conf:.2f}")
        _log(f"[LEARN] book {book:10s} n={ov['trades']} WR={ov['win_rate']:.0f}% PF={ov['profit_factor']:.2f} "
             f"-> size {new_size:.2f} minConf {new_conf:.2f} rec_enable={rec}  ({why_s})")

    doc = {
        "version": 1,
        "updated": datetime.now(timezone.utc).isoformat(),
        "books":   books_out,
        "history": (prev.get("history", []) + ([{"ts": datetime.now(timezone.utc).isoformat(),
                                                  "changes": changes}] if changes else []))[-200:],
    }
    if not dry_run:
        _save_scanner_overrides(doc)
        if changes:
            _log(f"[LEARN] scanner books updated -> {SCANNER_OVERRIDES_OUT.name}: " + "; ".join(changes))
    return doc


def learned_book_size_mult(book: str) -> float:
    """Brain-side reader: learned sizing multiplier for a book, 1.0 if none."""
    try:
        v = load_scanner_overrides().get("books", {}).get(book, {}).get("size_mult", BOOK_SIZE_DEF)
        return _clamp2(float(v), BOOK_SIZE_MIN, BOOK_SIZE_MAX)
    except Exception:
        return BOOK_SIZE_DEF


def learned_book_min_conf(book: str) -> Optional[float]:
    """Brain-side reader: learned confidence floor for a book, or None."""
    try:
        v = load_scanner_overrides().get("books", {}).get(book, {}).get("min_confidence", None)
        return float(v) if v is not None else None
    except Exception:
        return None


class LearningEngine:
    """One learn cycle: ingest -> score -> guardrailed adjust -> optionally persist."""

    def __init__(self, dry_run: bool = False):
        self.dry_run = dry_run

    def scoreboard(self) -> dict[str, dict[str, Any]]:
        return summarise_rolling(load_trades())

    def learn_now(self) -> dict[str, Any]:
        trades  = load_trades()
        summary = summarise_rolling(trades)   # Fix 2: recency-weighted, not cumulative
        overrides       = load_overrides()
        current_regimes = overrides["regimes"]
        current_global  = overrides["global"]
        changes: list[dict[str, Any]] = []

        # Per-regime: position_size_mult
        for regime, stats in sorted(summary.items()):
            g_default = GUARDRAILS["position_size_mult"]["default"]
            cur = float(
                current_regimes.get(regime, {}).get("position_size_mult", g_default)
            )
            new, why = propose_size_mult(regime, stats, cur)
            moved = abs(new - cur) > 1e-6
            if moved:
                changes.append({
                    "regime": regime, "knob": "position_size_mult",
                    "from": cur, "to": new, "rationale": why, "evidence": stats,
                })
                if not self.dry_run:
                    current_regimes[regime] = {
                        "position_size_mult": new,
                        "updated":   datetime.now(timezone.utc).isoformat(),
                        "rationale": why,
                        "evidence":  stats,
                    }
            _log(f"[LEARN] {regime:18s} size {cur:.2f} -> {new:.2f}  ({why})")

        # Global: bb_std_mult -- the LIVE knob
        agg        = _agg_stats(summary)
        bb_default = GUARDRAILS["bb_std_mult"]["default"]
        cur_bb     = float(
            current_global.get("bb_std_mult", {}).get("value", bb_default)
        )
        new_bb, why_bb = propose_bb_std_mult(agg, cur_bb)
        bb_moved = abs(new_bb - cur_bb) > 1e-6
        if bb_moved:
            changes.append({
                "regime": "GLOBAL", "knob": "bb_std_mult",
                "from": cur_bb, "to": new_bb, "rationale": why_bb, "evidence": agg,
            })
            if not self.dry_run:
                current_global["bb_std_mult"] = {
                    "value":     new_bb,
                    "updated":   datetime.now(timezone.utc).isoformat(),
                    "rationale": why_bb,
                    "evidence":  agg,
                }
        _log(f"[LEARN] GLOBAL bb_std_mult    {cur_bb:.3f} -> {new_bb:.3f}  ({why_bb})")

        if changes and not self.dry_run:
            overrides["version"] = 2
            overrides["history"].append({
                "ts": datetime.now(timezone.utc).isoformat(),
                "changes": changes,
            })
            overrides["history"] = overrides["history"][-200:]
            save_overrides(overrides)
            _log(f"[LEARN] applied {len(changes)} change(s) -> {OVERRIDES_OUT.name}")
        elif changes and self.dry_run:
            _log(f"[LEARN] DRY-RUN: {len(changes)} change(s) proposed, nothing written.")
        else:
            _log("[LEARN] no changes -- every knob within tolerance or below sample floor.")

        # Scanner books (equity MR + VIX trend) — graded/tuned independently.
        scanner = learn_scanner_books(dry_run=self.dry_run)

        return {
            "summary": summary,
            "changes": changes,
            "applied": bool(changes and not self.dry_run),
            "scanner_books": scanner,
        }


# ---------------------------------------------------------------------------
# Pretty report
# ---------------------------------------------------------------------------
def print_report(
    summary: dict[str, dict[str, Any]],
    all_time: dict[str, dict[str, Any]] | None = None,
) -> None:
    """Print scoreboard.

    summary   -- what the learner used (rolling-weighted, from summarise_rolling)
    all_time  -- optional all-trades baseline for context
    """
    if not summary:
        print("No trades logged yet -- scoreboard is empty.")
        return

    first  = next(iter(summary.values()), {})
    n_sess = first.get("_sessions", "?")
    oldest = first.get("_oldest",   "?")
    newest = first.get("_newest",   "?")

    print()
    print(f"  Athena per-regime scoreboard  "
          f"[rolling: {n_sess} session(s), {oldest} to {newest}, "
          f"half-life={RECENCY_HALF_LIFE:.0f}]")
    print("  " + "=" * 78)
    print(f"  {'Regime':18s} {'Trades':>6s} {'Win%':>6s} {'TotP&L':>10s} "
          f"{'PF':>6s} {'AvgHold':>8s}")
    print("  " + "-" * 78)
    for regime, s in sorted(summary.items(), key=lambda kv: -kv[1]["total_pnl"]):
        print(f"  {regime:18s} {s['trades']:>6d} {s['win_rate']:>5.1f}% "
              f"{s['total_pnl']:>10.2f} {s['profit_factor']:>6.2f} "
              f"{s['avg_hold_min']:>7.1f}m")

    if all_time:
        print("  " + "-" * 78)
        print("  [all-time baseline]")
        for regime, s in sorted(all_time.items(), key=lambda kv: -kv[1]["total_pnl"]):
            print(f"  {regime:18s} {s['trades']:>6d} {s['win_rate']:>5.1f}% "
                  f"{s['total_pnl']:>10.2f} {s['profit_factor']:>6.2f} "
                  f"{s['avg_hold_min']:>7.1f}m")

    print("  " + "=" * 78)
    ov = load_overrides()
    bb = ov.get("global", {}).get("bb_std_mult", {})
    if bb:
        print(f"  [GLOBAL] bb_std_mult = {bb.get('value','?')}  "
              f"({bb.get('rationale','no rationale')})")
    else:
        print("  [GLOBAL] bb_std_mult = not yet set (writes on next learn cycle)")


# ---------------------------------------------------------------------------
# Read-side helpers called by the brain
# ---------------------------------------------------------------------------
def learned_size_mult(regime: str) -> float:
    """Return the learned position_size_mult for a regime, or 1.0 (no-op).
    Safe to call from the brain: guardrail-clamped, never raises.
    NOTE: With POSITION_CONTRACTS=1 this has no effect while size_mult < 0.5.
    """
    try:
        ov = load_overrides()
        v  = float(
            ov.get("regimes", {}).get(regime, {}).get(
                "position_size_mult", GUARDRAILS["position_size_mult"]["default"]
            )
        )
        return _clamp(v, "position_size_mult")
    except Exception:
        return GUARDRAILS["position_size_mult"]["default"]


def learned_bb_std_mult() -> float:
    """Return the learned bb_std_mult override, or guardrail default (1.5).
    Safe to call from the brain at startup: guardrail-clamped, never raises.
    Called via _apply_learned_params() after bootstrap -- highest priority.
    """
    try:
        ov = load_overrides()
        v  = ov.get("global", {}).get("bb_std_mult", {}).get("value")
        if v is None:
            return GUARDRAILS["bb_std_mult"]["default"]
        return _clamp(float(v), "bb_std_mult")
    except Exception:
        return GUARDRAILS["bb_std_mult"]["default"]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Athena in-session learning layer")
    ap.add_argument("--dry-run", action="store_true",
                    help="compute + show proposals, write nothing")
    ap.add_argument("--report", action="store_true",
                    help="just print the per-regime scoreboard and exit")
    args = ap.parse_args(argv)

    if args.report:
        trades   = load_trades()
        rolling  = summarise_rolling(trades)
        all_time = summarise_by_regime(trades)
        print_report(rolling, all_time)
        return 0

    eng      = LearningEngine(dry_run=args.dry_run)
    result   = eng.learn_now()
    trades   = load_trades()
    all_time = summarise_by_regime(trades)
    print_report(result["summary"], all_time)
    return 0


if __name__ == "__main__":
    sys.exit(main())
