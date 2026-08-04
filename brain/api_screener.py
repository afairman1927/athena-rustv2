from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path
import json

app = FastAPI()

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
STATE_FILE = REPO / "_antigravity_state.json"
BRAIN_STATE_FILE = REPO / "_vix_brain_state.json"
UI_DIR = HERE / "screener_ui"

# Ensure UI dir exists
UI_DIR.mkdir(exist_ok=True)

app.mount("/static", StaticFiles(directory=str(UI_DIR)), name="static")

@app.get("/api/state")
def get_state():
    if not STATE_FILE.exists():
        return {"error": "State file not found. Is the scanner running?"}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data
    except Exception as e:
        return {"error": str(e)}

@app.get("/api/brain")
def get_brain():
    """Serve the brain's live positions (VIX-MR / equity / VIX-trend books, each
    tagged LIVE or WATCH) for the Positions & Signals panel."""
    if not BRAIN_STATE_FILE.exists():
        return {"error": "Brain state not found. Is the day brain running?"}
    try:
        return json.loads(BRAIN_STATE_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        return {"error": str(e)}

@app.get("/", response_class=HTMLResponse)
def get_dashboard():
    index_file = UI_DIR / "index.html"
    if index_file.exists():
        return index_file.read_text(encoding="utf-8")
    return "<h1>Dashboard UI not found</h1>"

if __name__ == "__main__":
    import uvicorn
    # reload=False: single process so the launcher/killer can guard & stop it by
    # matching 'api_screener' on the command line (reload spawns a child reloader
    # that survives a parent kill and orphans the port).
    uvicorn.run(app, host="127.0.0.1", port=8080, reload=False)
