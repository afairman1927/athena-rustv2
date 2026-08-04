"""
Athena Session Tape Store
=========================
Durable, crash-safe per-session tape of what the brains actually saw:
VIX prints, Bollinger stats, z-scores, and the intl regime in force.

Why this exists
---------------
The counterfactual learner (School/04) replays "what indicator settings
would have worked better last session?" against the REAL tape. The old
`_vix_bb_history.json` was a 300-entry rolling buffer written non-atomically
-- it held ~2.5 hours and was found truncated mid-write (corrupt JSON).
This store fixes both problems:

  * JSONL append-only files -- one JSON object per line. Appends are
    crash-safe by construction: a power cut can only truncate the LAST
    line, which the tolerant reader simply skips.
  * One file per (session, date):  School/tape/YYYY-MM-DD_day.jsonl
                                   School/tape/YYYY-MM-DD_overnight.jsonl
  * Overnight sessions span two calendar days; they are keyed by the
    MORNING they resolve on (now_et + 12h -> date), so "last night" is
    always exactly one file.

Writers: vix_mean_revert_brain.py (day), vix_overnight_gap.py (overnight).
Readers: athena_learn_counterfactual.py, dashboards.

No third-party deps. Pure stdlib.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

# School/tape/ lives next to the snapshots store.
_REPO_ROOT = Path(__file__).resolve().parent.parent
TAPE_DIR = Path(os.getenv("ATHENA_TAPE_DIR", str(_REPO_ROOT / "School" / "tape")))

# Keep this many days of tape on disk. Older files are pruned on write.
TAPE_RETENTION_DAYS = int(os.getenv("ATHENA_TAPE_RETENTION_DAYS", "45"))

SESSIONS = ("day", "overnight")


# ---------------------------------------------------------------------------
# Session-date keying
# ---------------------------------------------------------------------------
def session_date(session: str, now: Optional[datetime] = None) -> str:
    """YYYY-MM-DD key for the (session, now) pair.

    day:       the calendar date in ET.
    overnight: keyed by the morning the session RESOLVES on. The overnight
               brain runs 20:00 ET -> 09:35 ET; shifting by +12h maps
               20:00 -> next morning, and 00:00-09:35 -> same morning.
    """
    now = now or datetime.now(ET)
    if session == "overnight":
        return (now + timedelta(hours=12)).strftime("%Y-%m-%d")
    return now.strftime("%Y-%m-%d")


def tape_path(session: str, date_key: Optional[str] = None) -> Path:
    if session not in SESSIONS:
        raise ValueError(f"unknown session {session!r} (want one of {SESSIONS})")
    date_key = date_key or session_date(session)
    return TAPE_DIR / f"{date_key}_{session}.jsonl"


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------
def append_tape(session: str, entry: dict[str, Any]) -> bool:
    """Append one sample to the current session tape. Never raises.

    Returns True on success. Callers (live brains) must be able to shrug
    off a failed tape write -- the tape is a learner input, not a trading
    dependency.
    """
    try:
        path = tape_path(session)
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(entry, separators=(",", ":"), default=str)
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        return True
    except Exception:
        return False


def prune_old_tapes() -> int:
    """Delete tape files older than TAPE_RETENTION_DAYS. Returns count removed."""
    removed = 0
    try:
        cutoff = (datetime.now(ET) - timedelta(days=TAPE_RETENTION_DAYS)).strftime("%Y-%m-%d")
        for p in TAPE_DIR.glob("*.jsonl"):
            date_part = p.name[:10]
            if len(date_part) == 10 and date_part < cutoff:
                p.unlink(missing_ok=True)
                removed += 1
    except Exception:
        pass
    return removed


def atomic_write_json(path: Path, obj: Any) -> None:
    """tmp + fsync + os.replace -- a partial write can never be observed.

    Shared helper for the small rolling/state JSON files that used to be
    written with a bare open(...,'w') (the corruption source in
    _vix_bb_history.json).
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.stem}_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, default=str)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Reading (tolerant)
# ---------------------------------------------------------------------------
def read_tape(session: str, date_key: str) -> list[dict[str, Any]]:
    """Read one session tape. Skips unparseable lines (truncated tail etc.)."""
    path = tape_path(session, date_key)
    out: list[dict[str, Any]] = []
    if not path.exists():
        return out
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                    if isinstance(d, dict):
                        out.append(d)
                except json.JSONDecodeError:
                    continue  # torn line -- expected on crash, skip
    except OSError:
        return out
    return out


def latest_tape_date(session: str) -> Optional[str]:
    """Most recent date key that has a tape file for this session."""
    try:
        dates = sorted(
            p.name[:10] for p in TAPE_DIR.glob(f"*_{session}.jsonl")
            if len(p.name) >= 10
        )
        return dates[-1] if dates else None
    except Exception:
        return None


def salvage_legacy_history(path: Optional[Path] = None) -> list[dict[str, Any]]:
    """Best-effort parse of the legacy _vix_bb_history.json rolling buffer.

    The file is a JSON array that may be truncated mid-write. We recover
    every complete `{...}` object we can find, in order. Used only as a
    fallback when no JSONL tape exists for the requested window.
    """
    path = path or (_REPO_ROOT / "_vix_bb_history.json")
    try:
        raw = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    depth, start = 0, None
    for i, ch in enumerate(raw):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
                if depth == 0 and start is not None:
                    try:
                        d = json.loads(raw[start:i + 1])
                        if isinstance(d, dict) and "vix" in d:
                            out.append(d)
                    except json.JSONDecodeError:
                        pass
                    start = None
    return out


# ---------------------------------------------------------------------------
# Self-test
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import time

    print("session_tape self-test")
    print("=" * 60)
    # Round-trip a few lines through a temp session
    key = session_date("day")
    n0 = len(read_tape("day", key))
    ok = append_tape("day", {"ts": time.time(), "vix": 16.0, "z": 0.1, "selftest": True})
    assert ok, "append failed"
    rows = read_tape("day", key)
    assert len(rows) == n0 + 1, "readback mismatch"
    assert rows[-1].get("selftest") is True
    print(f"  tape file: {tape_path('day', key)}  rows={len(rows)}")
    legacy = salvage_legacy_history()
    print(f"  legacy salvage: {len(legacy)} samples recovered from _vix_bb_history.json")
    on_key = session_date("overnight")
    print(f"  overnight session key right now -> {on_key}")
    print("OK")
