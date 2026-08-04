@echo off
REM ============================================================
REM  RESTART_INTL_TRACKER.bat
REM  Surgically restarts ONLY the international regime tracker.
REM  Use after an IB re-login / device reauth strands the tracker
REM  in "degenerate evidence (feed effectively dead)" -> UNKNOWN
REM  while the rest of the stack is still healthy. Does NOT touch
REM  any other daemon, so the brain keeps its warmed-up buffer.
REM
REM  NOTE (2026-06-26): runs NON-ELEVATED on purpose. The stack's
REM  Python packages live in the per-user Microsoft Store Python
REM  3.13, whose app-execution alias does NOT resolve under admin
REM  -- elevating breaks the tracker with ModuleNotFoundError. We
REM  pin the interpreter explicitly via PYW.
REM
REM  In normal operation the watchdog now AUTO-restarts a stranded
REM  tracker; this script is the manual fallback.
REM ============================================================
setlocal
title Athena - Restart Intl Tracker

cd /d "%~dp0"
set "PYW=%LOCALAPPDATA%\Microsoft\WindowsApps\pythonw.exe"
if not exist "%PYW%" (
    echo  [ERROR] Pinned interpreter not found: %PYW%
    pause
    goto :end
)

echo ============================================================
echo  Restarting international regime tracker
echo  Interpreter: %PYW%
echo ============================================================

REM ---- 1. Stop any running intl tracker (matched by cmdline) --
echo  [1/3] Stopping existing international_regime_tracker...
powershell -NoProfile -Command "$p = Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'international_regime_tracker' }; if ($p) { $p | ForEach-Object { Write-Host ('       killing PID ' + $_.ProcessId); Stop-Process -Id $_.ProcessId -Force } } else { Write-Host '       (none running)' }"

REM ---- 2. Wait for IB Gateway to release clientId 142 --------
echo  [2/3] Waiting 6s for IB Gateway to release clientId 142...
timeout /t 6 /nobreak >nul

REM ---- 3. Relaunch hidden (same args/logs as LAUNCH_ATHENA) --
echo  [3/3] Relaunching intl tracker...
powershell -NoProfile -Command "Start-Process -FilePath '%PYW%' -ArgumentList '-X','utf8','brain\international_regime_tracker.py' -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput '_intl_tracker.log' -RedirectStandardError '_intl_tracker.err'"
timeout /t 8 /nobreak >nul

powershell -NoProfile -Command "$p = Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'international_regime_tracker' }; if ($p) { Write-Host ('       Tracker alive PID ' + $p.ProcessId) -ForegroundColor Green } else { Write-Host '       WARNING: tracker not found -- check _intl_tracker.err' -ForegroundColor Yellow }"

echo.
echo  Done. Watch the feed recover with:
echo     powershell -NoProfile -Command "Get-Content _intl_tracker.err -Tail 15 -Wait"
echo  Gate reopens once evidence is non-degenerate (warm-up ~1-3 min).
echo ============================================================
pause
:end
endlocal
