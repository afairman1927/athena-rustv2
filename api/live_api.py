#!/usr/bin/env python3
"""
Athena v2 Live API
==================
Standalone FastAPI server for the live trading dashboard.
Reads state files written by the RUSTv2 brain (one level up in RUSTv2/).

Run from RUSTv2/:
    uvicorn api.live_api:app --port 8001 --reload

Or via START_LIVE_API.bat
"""

import asyncio
import json
import os
import sys
import subprocess
import logging
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional

from fastapi import FastAPI, BackgroundTasks, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import psutil

# ─────────────────────────────────────────────────────────────────────────────
# Paths — all relative to RUSTv2/  (one level up from api/)
# ─────────────────────────────────────────────────────────────────────────────

V2_ROOT          = Path(__file__).parent.parent          # = RUSTv2/
BRAIN_STATE_JSON = V2_ROOT / "_vix_brain_state.json"
VIX_HISTORY_JSON = V2_ROOT / "_vix_bb_history.json"
REGIME_JSON      = V2_ROOT / "intl_regime_profile.json"
TRADES_JSON      = V2_ROOT / "vix_trades.json"
WATCHDOG_JSON    = V2_ROOT / "_watchdog_state.json"
OVERRIDES_JSON   = V2_ROOT / "brain_overrides.json"
BRAIN_SCRIPT     = V2_ROOT / "brain" / "vix_mean_revert_brain.py"
BRAIN_LOG        = V2_ROOT / "_vix_brain.log"

# ─────────────────────────────────────────────────────────────────────────────
# App
# ─────────────────────────────────────────────────────────────────────────────

app = FastAPI(title="Athena v2 Live API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://localhost:3000", "http://localhost:5174"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# WebSocket manager
# ─────────────────────────────────────────────────────────────────────────────

class ConnectionManager:
    def __init__(self):
        self.active: list[WebSocket] = []

    async def connect(self, ws: WebSocket):
        await ws.accept()
        self.active.append(ws)

    def disconnect(self, ws: WebSocket):
        if ws in self.active:
            self.active.remove(ws)


ws_manager = ConnectionManager()

# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _read_json(path: Path):
    try:
        if path.exists():
            with open(path) as f:
                return json.load(f)
    except Exception:
        pass
    return None


async def _live_payload() -> dict:
    brain   = _read_json(BRAIN_STATE_JSON)
    regime  = _read_json(REGIME_JSON)
    history = _read_json(VIX_HISTORY_JSON) or []
    return {"brain": brain, "regime": regime, "vix_history": history}

# ─────────────────────────────────────────────────────────────────────────────
# Pydantic models
# ─────────────────────────────────────────────────────────────────────────────

class LiveParamsRequest(BaseModel):
    bb_period:             Optional[int]   = None
    bb_std_multiplier:     Optional[float] = None
    exit_band_tol:         Optional[float] = None
    cooldown_sec:          Optional[int]   = None
    max_concurrent:        Optional[int]   = None
    min_entry_premium:     Optional[float] = None
    max_vvix:              Optional[float] = None
    peak_give_back_frac:   Optional[float] = None
    trend_slope_threshold: Optional[float] = None
    trend_watch_min:       Optional[int]   = None
    daily_loss_limit:      Optional[float] = None

# ─────────────────────────────────────────────────────────────────────────────
# Endpoints
# ─────────────────────────────────────────────────────────────────────────────

@app.get("/")
async def root():
    return {
        "name": "Athena v2 Live API",
        "v2_root": str(V2_ROOT),
        "docs": "http://localhost:8001/docs",
        "ws": "ws://localhost:8001/ws/live",
    }


@app.get("/health")
async def health():
    return {"status": "healthy", "timestamp": datetime.now().isoformat()}


@app.websocket("/ws/live")
async def websocket_live(ws: WebSocket):
    """Push live payload every 2s."""
    await ws_manager.connect(ws)
    try:
        while True:
            await ws.send_json(await _live_payload())
            await asyncio.sleep(2)
    except (WebSocketDisconnect, Exception):
        ws_manager.disconnect(ws)


@app.get("/api/live/state")
async def live_state():
    return await _live_payload()


@app.get("/api/live/trades")
async def live_trades():
    if not TRADES_JSON.exists():
        return {"trades": []}
    try:
        data = json.loads(TRADES_JSON.read_text())
        trades = data if isinstance(data, list) else [data]
        return {"trades": trades[-100:]}
    except Exception:
        return {"trades": []}


@app.get("/api/live/processes")
async def live_processes():
    watchdog = _read_json(WATCHDOG_JSON)
    running: Dict[str, dict] = {}
    targets = {
        "vix_brain":    "vix_mean_revert_brain",
        "intl_tracker": "international_regime_tracker",
        "sniper":       "athena_sniper",
        "watchdog":     "watchdog",
    }
    for proc in psutil.process_iter(["pid", "cmdline", "status", "cpu_percent", "memory_percent"]):
        try:
            cmdline = " ".join(proc.info["cmdline"] or [])
            for label, token in targets.items():
                if token in cmdline and label not in running:
                    running[label] = {
                        "pid":     proc.info["pid"],
                        "status":  proc.info["status"],
                        "cpu_pct": round(proc.info["cpu_percent"] or 0.0, 1),
                        "mem_pct": round(proc.info["memory_percent"] or 0.0, 1),
                    }
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return {"processes": running, "watchdog": watchdog}


@app.post("/api/live/params")
async def update_params(request: LiveParamsRequest):
    """Write param overrides — brain picks them up within 30s."""
    params = {k: v for k, v in request.model_dump().items() if v is not None}
    if not params:
        raise HTTPException(status_code=400, detail="No params provided")
    OVERRIDES_JSON.write_text(json.dumps({
        "written_at": datetime.now().isoformat(),
        "params": params,
    }, indent=2))
    return {"status": "ok", "params": params, "message": "Brain will apply within 30s"}


@app.post("/api/live/restart-brain")
async def restart_brain(background_tasks: BackgroundTasks):
    """Terminate the brain process and restart it."""
    killed = []
    for proc in psutil.process_iter(["pid", "cmdline"]):
        try:
            if "vix_mean_revert_brain" in " ".join(proc.info["cmdline"] or []):
                proc.terminate()
                killed.append(proc.info["pid"])
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

    async def _spawn():
        await asyncio.sleep(2)
        try:
            flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
            with open(BRAIN_LOG, "a") as log_fh:
                subprocess.Popen(
                    [sys.executable, str(BRAIN_SCRIPT)],
                    cwd=str(BRAIN_SCRIPT.parent),
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    creationflags=flags,
                )
        except Exception as e:
            logger.error(f"Brain restart failed: {e}")

    background_tasks.add_task(_spawn)
    return {"status": "ok", "killed_pids": killed, "message": "Brain restarting in 2s"}


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("live_api:app", host="0.0.0.0", port=8001, reload=True, app_dir=str(Path(__file__).parent))
