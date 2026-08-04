@echo off
REM ============================================================================
REM  INSTALL_IB_ASYNC.bat  (2026-07-02)
REM  Installs ib_async (maintained successor to ib_insync) into the SAME
REM  Python the ATHENA stack launches with (LAUNCH_ATHENA_HEADLESS.bat /
REM  autopilot_stack.bat both use %%LOCALAPPDATA%%\Microsoft\WindowsApps).
REM
REM  Safe to run any time: brain\ib_conn.py falls back to ib_insync until
REM  this succeeds, then picks up ib_async on each brain's next launch
REM  (overnight gap: next 20:00 start; day brain: next 09:15 start).
REM  No same-session restart needed — the fallback keeps everything running.
REM ============================================================================
setlocal

set "PY=%LOCALAPPDATA%\Microsoft\WindowsApps\python.exe"
if not exist "%PY%" set "PY=python"

echo.
echo   Installing ib_async into: %PY%
echo.
"%PY%" -m pip install --upgrade ib_async
if errorlevel 1 (
    echo.
    echo   [FAIL] pip install failed — check network / pip. ib_conn.py will
    echo          keep using ib_insync until this succeeds. Nothing is broken.
    pause
    exit /b 1
)

echo.
"%PY%" -c "import ib_async; print('  [ OK ] ib_async', ib_async.__version__, 'installed — brains adopt it on their next scheduled launch.')"
echo.
pause
