@echo off
REM ============================================================
REM  KILL_ALL_ATHENA.bat
REM  Stops every python.exe whose command line references the
REM  Athena codebase, then waits for IB Gateway clientId slots
REM  to release.
REM ============================================================

setlocal enabledelayedexpansion
title Athena - Kill All
echo ============================================================
echo  ATHENA - KILL ALL PYTHON PROCESSES
echo ============================================================
echo.

REM List Athena-related python processes before killing.
echo Scanning for Athena python.exe instances...
wmic process where "name='python.exe' OR name='pythonw.exe'" get ProcessId,CommandLine /format:list 2^>nul ^| findstr /I "athena_protocol RUSTv2 vix_mean_revert_brain vix_overnight_gap athena_learn international_regime_tracker watchdog dashboard session_reporter regime_transition_detector" > "%TEMP%\athena_procs.txt"

set FOUND=0
for /f "tokens=2 delims==" %%P in ('findstr /I "ProcessId" "%TEMP%\athena_procs.txt" 2^>nul') do (
    set /a FOUND+=1
    echo   killing PID %%P
    taskkill /PID %%P /F >nul 2>&1
)

if !FOUND! EQU 0 (
    echo   no Athena python processes found.
) else (
    echo.
    echo   killed !FOUND! process(es^).
)

REM Kill Rust sniper (athena_sniper.exe) if running.
echo Stopping Rust sniper...
taskkill /IM "athena_sniper.exe" /F >nul 2>&1
if !errorlevel! EQU 0 (echo   sniper killed.) else (echo   sniper was not running.)

REM Also clean up any orphan ib_insync sockets - kill anything still bound to
REM the IB Gateway ports we use (4001/4002/7496/7497).
echo.
echo Releasing IB Gateway clientId slots...
echo   waiting 30 seconds for IB Gateway to time out stale clients...
timeout /t 30 /nobreak >nul

REM Clean up the watchdog PID file so the next launcher doesn't get confused.
if exist "%~dp0_watchdog.pid" del "%~dp0_watchdog.pid" >nul 2>&1

REM Archive stale state so the learner doesn't keep re-ratcheting position
REM size against frozen evidence on the next launch. Timestamped backup so
REM you can recover if needed.
set TS=%date:~10,4%-%date:~4,2%-%date:~7,2%_%time:~0,2%%time:~3,2%
set TS=%TS: =0%
set ARCHIVE=%~dp0_archive_stale\%TS%
mkdir "%ARCHIVE%" 2>nul
echo.
echo Archiving stale state to %ARCHIVE%
for %%F in (_vix_brain_state.json _vix_bb_history.json _watchdog_state.json intl_regime_profile.json regime_transition_forecast.json _vix_overnight_gap_state.json) do (
    if exist "%~dp0%%F" (
        move "%~dp0%%F" "%ARCHIVE%\" >nul
        echo   archived: %%F
    )
)
if exist "%~dp0brain\learned_overrides.json" (
    copy "%~dp0brain\learned_overrides.json" "%ARCHIVE%\" >nul
    echo   copied:   brain\learned_overrides.json (learner's stale ratchet evidence)
)

echo.
echo ============================================================
echo  DONE. Athena is stopped. IB Gateway disclaimer may need
echo  re-acceptance before relaunch.
echo ============================================================
endlocal
