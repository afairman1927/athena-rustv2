@echo off
setlocal

REM ===========================================================================
REM ATHENA MEAN-REVERSION DASHBOARD (ASCII-safe wrapper)
REM
REM Pretty live-refreshing terminal viewer over the MR screener's own output
REM files. Opens NO IB connection of its own -- pure read-only display, safe
REM to run in a second window alongside START_MR_SCREENER_ASCII.bat.
REM
REM If the screener isn't running yet, this just shows "no data yet" instead
REM of crashing -- start the screener first for live numbers.
REM ===========================================================================

cd /d "%~dp0"
set PROJECT_ROOT=%cd%

echo.
echo ============================================================
echo  ATHENA MEAN-REVERSION DASHBOARD  (read-only viewer)
echo ============================================================
echo.

python --version >nul 2>&1
if errorlevel 1 (
    echo ERROR: Python not found. Please install Python 3.10+
    pause
    exit /b 1
)

pip show rich >nul 2>&1
if errorlevel 1 (
    echo Installing rich ...
    pip install rich
)

echo Reading:
echo   %PROJECT_ROOT%\_mean_reversion_state.json
echo   %PROJECT_ROOT%\_mean_reversion_live_state.json
echo   %PROJECT_ROOT%\mean_reversion_triggers.jsonl
echo.
echo   Close this window to stop. Ctrl+C also works.
echo ============================================================
echo.

cd /d "%PROJECT_ROOT%\brain"
python -X utf8 -u mr_dashboard.py
set EXITCODE=%errorlevel%

echo.
echo ============================================================
echo Dashboard exited with code %EXITCODE%.
echo ============================================================
pause
endlocal
