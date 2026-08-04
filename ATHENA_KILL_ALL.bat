@echo off
REM ============================================================
REM  ATHENA_KILL_ALL.bat          *** THE desktop Stop button ***
REM  (2026-07-02 — supersedes KILL_ALL_ATHENA.bat)
REM
REM  Kill order matters:
REM    [1] watchdog FIRST  — so nothing gets auto-resurrected
REM    [2] every Athena python daemon (brains, tracker, reporter,
REM        detector, STATUS monitor, dashboards)
REM    [3] Rust sniper
REM    [4] stale flag files (_watchdog.pid, _gw_cycle_request.json)
REM    [5] archive stale state (timestamped, recoverable)
REM
REM  IB Gateway is LEFT RUNNING by default — keeping the session
REM  alive makes the next START instant. To also kill Gateway+IBC:
REM      ATHENA_KILL_ALL.bat /gateway
REM
REM  NOTE: the Windows scheduled tasks (Athena Day/Overnight Brain
REM  etc.) will still fire at their next window times. This button
REM  stops everything NOW; it does not disable the schedule.
REM ============================================================

setlocal enabledelayedexpansion
title ATHENA - KILL ALL
echo ============================================================
echo  ATHENA - KILL ALL PROCESSES
echo ============================================================
echo.

REM [1] Watchdog first — no resurrection while we sweep.
echo [1] Stopping watchdog first (prevents auto-restarts)...
powershell -NoProfile -Command "Get-CimInstance Win32_Process | ?{$_.Name -like 'python*' -and $_.CommandLine -match 'watchdog\.py'} | %%{ Stop-Process -Id $_.ProcessId -Force -EA SilentlyContinue; Write-Host ('   killed watchdog PID '+$_.ProcessId) }"

REM [2] Every other Athena python process (by command line).
echo [2] Stopping Athena python daemons...
powershell -NoProfile -Command "$pat='vix_mean_revert_brain|vix_overnight_gap|international_regime_tracker|session_reporter|regime_transition_detector|athena_learn|athena_status_monitor|brain_dashboard|dashboard\.py|monitor\.py|historical_bootstrap|antigravity_scanner|api_screener'; $n=0; Get-CimInstance Win32_Process | ?{$_.Name -like 'python*' -and $_.CommandLine -match $pat} | %%{ Stop-Process -Id $_.ProcessId -Force -EA SilentlyContinue; Write-Host ('   killed PID '+$_.ProcessId+'  ('+([regex]::Match($_.CommandLine,$pat).Value)+')'); $n++ }; if($n -eq 0){Write-Host '   no Athena python daemons found.'}"

REM [3] Rust sniper.
echo [3] Stopping Rust sniper...
taskkill /IM "athena_sniper.exe" /F >nul 2>&1
if !errorlevel! EQU 0 (echo    sniper killed.) else (echo    sniper was not running.)

REM [4] Stale flags — next START must boot clean.
echo [4] Clearing stale flag files...
if exist "%~dp0_watchdog.pid" del "%~dp0_watchdog.pid" >nul 2>&1
if exist "%~dp0_gw_cycle_request.json" del "%~dp0_gw_cycle_request.json" >nul 2>&1
if exist "%~dp0_BRAIN_STOP" del "%~dp0_BRAIN_STOP" >nul 2>&1
echo    done.

REM Since 2026-07-02 the brains draw RANDOM clientIds per connect, so the
REM old 30-second wait for IB to release fixed clientId slots is obsolete.
REM A short pause still lets sockets close cleanly.
timeout /t 5 /nobreak >nul

REM [5] Archive stale state (timestamped, recoverable) so the learner never
REM     re-ratchets against frozen evidence on the next launch.
set TS=%date:~10,4%-%date:~4,2%-%date:~7,2%_%time:~0,2%%time:~3,2%
set TS=%TS: =0%
set ARCHIVE=%~dp0_archive_stale\%TS%
mkdir "%ARCHIVE%" 2>nul
echo [5] Archiving stale state to _archive_stale\%TS%
for %%F in (_vix_brain_state.json _vix_bb_history.json _watchdog_state.json intl_regime_profile.json regime_transition_forecast.json _vix_overnight_state.json) do (
    if exist "%~dp0%%F" (
        move "%~dp0%%F" "%ARCHIVE%\" >nul
        echo    archived: %%F
    )
)
if exist "%~dp0brain\learned_overrides.json" (
    copy "%~dp0brain\learned_overrides.json" "%ARCHIVE%\" >nul
    echo    copied:   brain\learned_overrides.json
)

REM [6] Optional: also stop IB Gateway + IBC (only with /gateway argument).
if /I "%~1"=="/gateway" (
    echo [6] /gateway flag: stopping IB Gateway + IBC...
    taskkill /IM ibgateway.exe /F >nul 2>&1
    taskkill /IM ibgateway1.exe /F >nul 2>&1
    powershell -NoProfile -Command "Get-CimInstance Win32_Process | ?{$_.Name -match '^java' -and $_.CommandLine -match 'ibgateway|IBC|jts'} | %%{ Stop-Process -Id $_.ProcessId -Force -EA SilentlyContinue; Write-Host ('   killed java PID '+$_.ProcessId) }"
    echo    Gateway stopped. Next START will relaunch it via IBC.
) else (
    echo [6] IB Gateway left RUNNING (use "ATHENA_KILL_ALL.bat /gateway" to stop it too).
)

echo.
echo ============================================================
echo  DONE. ATHENA is stopped.
echo  Restart everything: ATHENA_START_ALL.bat (desktop button)
echo  Reminder: scheduled tasks still fire at 09:15 / 20:00 etc.
echo ============================================================
pause
endlocal
