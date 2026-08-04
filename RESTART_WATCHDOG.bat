@echo off
REM ============================================================
REM  RESTART_WATCHDOG.bat
REM  Restarts ONLY the watchdog (brain\watchdog.py). Use after
REM  patching watchdog.py so the running monitor picks up new code
REM  (e.g. the intl-tracker self-heal). Does NOT touch the brain,
REM  sniper, or tracker.
REM
REM  NOTE: runs NON-ELEVATED + pinned interpreter (PYW). The
REM  watchdog must run under the per-user Store Python so its
REM  self-heal relaunches the tracker with the same env. Elevating
REM  breaks deps (ModuleNotFoundError: psutil / ib_insync).
REM ============================================================
setlocal
title Athena - Restart Watchdog

cd /d "%~dp0"
set "PYW=%LOCALAPPDATA%\Microsoft\WindowsApps\pythonw.exe"
if not exist "%PYW%" (
    echo  [ERROR] Pinned interpreter not found: %PYW%
    pause
    goto :end
)

echo ============================================================
echo  Restarting watchdog
echo  Interpreter: %PYW%
echo ============================================================

REM ---- 1. Stop any running watchdog (matched by cmdline) ------
echo  [1/3] Stopping existing watchdog...
powershell -NoProfile -Command "$p = Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'watchdog\.py' }; if ($p) { $p | ForEach-Object { Write-Host ('       killing PID ' + $_.ProcessId); Stop-Process -Id $_.ProcessId -Force } } else { Write-Host '       (none running)' }"

REM ---- 2. Clear any stale singleton lockfile -----------------
echo  [2/3] Clearing stale lockfile...
if exist "_watchdog.pid" del /q "_watchdog.pid"
timeout /t 2 /nobreak >nul

REM ---- 3. Relaunch hidden ------------------------------------
echo  [3/3] Relaunching watchdog...
powershell -NoProfile -Command "Start-Process -FilePath '%PYW%' -ArgumentList '-X','utf8','brain\watchdog.py' -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput '_watchdog.log' -RedirectStandardError '_watchdog.err'"
timeout /t 4 /nobreak >nul

powershell -NoProfile -Command "$p = Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'watchdog\.py' }; if ($p) { Write-Host ('       Watchdog alive PID ' + $p.ProcessId) -ForegroundColor Green } else { Write-Host '       WARNING: watchdog not found -- check _watchdog.err' -ForegroundColor Yellow }"

echo.
echo  Done. Self-heal for the intl tracker is active.
echo ============================================================
pause
:end
endlocal
