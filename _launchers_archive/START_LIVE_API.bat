@echo off
title Athena v2 Live API (port 8001)
cd /d "%~dp0"
echo Starting Athena v2 Live API on http://localhost:8001
echo Dashboard: http://localhost:5173  (run npm run dev in web/frontend)
echo Docs:      http://localhost:8001/docs
echo.
python -m uvicorn api.live_api:app --host 0.0.0.0 --port 8001 --reload
pause
