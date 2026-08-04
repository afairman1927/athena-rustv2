@echo off
REM ============================================================
REM  LAUNCH_ATHENA.bat   (one-click full startup)
REM  Prompts for paper or live, kills zombies, dismisses any
REM  hidden Gateway disclaimer dialog, launches the brain in
REM  the background, then opens the color-coded TUI dashboard.
REM ============================================================
setlocal enabledelayedexpansion
title Athena - Launcher
cd /d "%~dp0"

cls
echo.
echo  ============================================================
echo                  ATHENA VIX BRAIN - LAUNCHER
echo  ============================================================
echo.
echo    [1]  PAPER TRADING   ^(port 4002, simulated^)
echo    [2]  LIVE  TRADING   ^(port 4001, REAL MONEY^)
echo    [Q]  Quit
echo.
set MODE=
set /p MODE=  Choose [1/2/Q]:
if /I "%MODE%"=="Q" goto :end
if "%MODE%"=="" set MODE=1

set IB_PORT_TARGET=4002
set MODE_LABEL=PAPER
if "%MODE%"=="2" (
    set IB_PORT_TARGET=4001
    set MODE_LABEL=LIVE
    echo.
    echo  *** WARNING: LIVE TRADING MODE - REAL MONEY ***
    echo.
    set CONFIRM=
    set /p CONFIRM=  Type YES to confirm:
    if /I not "!CONFIRM!"=="YES" (
        echo  Cancelled.
        goto :end
    )
)

echo.
echo  Mode: %MODE_LABEL%  ^(port %IB_PORT_TARGET%^)
echo.

REM ---- 1. Kill any leftover brain python ---------------------
echo  [1/5] Stopping any prior brain instances...
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'vix_mean_revert_brain' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
timeout /t 1 /nobreak >nul

REM ---- 2. Patch .env to the selected port --------------------
echo  [2/5] Setting IB_PORT=%IB_PORT_TARGET% in .env...
powershell -NoProfile -Command "$txt = Get-Content '.env' -Raw; $txt = [regex]::Replace($txt, '(?m)^IB_PORT\s*=.*$', 'IB_PORT=%IB_PORT_TARGET%                  # set by LAUNCH_ATHENA.bat ' + (Get-Date -Format 's')); Set-Content '.env' -Value $txt -NoNewline"

REM ---- 3. Probe Gateway port (IBC handles disclaimer) -------
echo  [3/5] Probing IB Gateway on port %IB_PORT_TARGET%...
powershell -NoProfile -Command "$port=%IB_PORT_TARGET%; $r=Test-NetConnection -ComputerName 127.0.0.1 -Port $port -WarningAction SilentlyContinue -InformationLevel Quiet; if (-not $r) { Write-Host ('       [ERROR] IB Gateway NOT listening on port ' + $port + '.') -ForegroundColor Red; Write-Host '       IBC may have failed or Gateway crashed. Tail of latest IBC log:' -ForegroundColor Red; $log = Get-ChildItem 'C:\IBC\Logs\IBC-*GATEWAY*.txt' -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 1; if ($log) { Write-Host ('       --- ' + $log.FullName + ' ---') -ForegroundColor Yellow; Get-Content $log.FullName -Tail 30 | ForEach-Object { Write-Host ('       ' + $_) } } else { Write-Host '       (no IBC log found at C:\IBC\Logs)' -ForegroundColor Yellow }; exit 1 }; Write-Host ('       [OK] IB Gateway listening on 4002.') -ForegroundColor Green"
if errorlevel 1 (
    echo.
    echo  Aborting - IB Gateway not reachable. Check IBC log above or restart via C:\IBC\athena_gateway_cycle.bat
    pause
    goto :end
)

REM Informational: tail the most recent IBC log so any warnings surface
powershell -NoProfile -Command "$log = Get-ChildItem 'C:\IBC\Logs\IBC-*GATEWAY*.txt' -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 1; if ($log) { Write-Host ('       IBC log tail (' + $log.Name + '):') -ForegroundColor DarkGray; Get-Content $log.FullName -Tail 8 | ForEach-Object { Write-Host ('         ' + $_) -ForegroundColor DarkGray } }"

REM ============================================================
REM  LAUNCH SEQUENCE  (9 processes, then dashboard)
REM
REM  4. Intl regime tracker   (IB clientId=142, UDP 25010)
REM  5. Rust sniper           (IB order router, UDP 25005)
REM  6. VIX mean-revert brain (IB clientId=random, UDP 25005 out)
REM  7. Overnight gap brain   (IB clientId=129, self-gates 3:30P-10A)
REM  8. Watchdog              (process monitor, Telegram alerts)
REM  9. Session reporter      (trade log aggregator)
REM  10. Regime transition detector (no IB, reads state files)
REM ============================================================

REM ---- 4. International regime tracker (must start before brain) ----------
echo  [4/9] Launching international regime tracker...
powershell -NoProfile -Command "Start-Process -FilePath 'pythonw' -ArgumentList '-X','utf8','brain\international_regime_tracker.py' -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput '_intl_tracker.log' -RedirectStandardError '_intl_tracker.err'"
timeout /t 3 /nobreak >nul
powershell -NoProfile -Command "$p=Get-CimInstance Win32_Process|Where-Object{$_.CommandLine -match 'international_regime_tracker'}; if($p){Write-Host('       Intl tracker alive PID '+$p.ProcessId) -ForegroundColor Green}else{Write-Host '       WARNING: intl tracker not found -- check _intl_tracker.log' -ForegroundColor Yellow}"

REM ---- 5. Rust sniper (IB order router, must be listening before brain) ---
echo  [5/9] Launching Rust sniper...
powershell -NoProfile -Command "$r='%~dp0sniper\target\release\athena_sniper.exe'; $d='%~dp0sniper\target\debug\athena_sniper.exe'; if(Test-Path $r){$b=$r}elseif(Test-Path $d){$b=$d}else{$b=$null}; if($b){Start-Process -FilePath $b -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput '_sniper.log' -RedirectStandardError '_sniper.err'; Start-Sleep 2; $p=Get-CimInstance Win32_Process|Where-Object{$_.CommandLine -match 'athena_sniper'}; if($p){Write-Host('       Sniper alive PID '+$p.ProcessId) -ForegroundColor Green}else{Write-Host '       (sniper starting -- check _sniper.log)' -ForegroundColor Yellow}}else{Write-Host '       [WARN] Sniper binary not found. Build: cd sniper && cargo build --release. Trading will be watch-mode only.' -ForegroundColor Yellow}"

REM ---- 6. VIX mean-revert brain (main trading process) --------------------
echo  [6/9] Launching VIX brain...
powershell -NoProfile -Command "Start-Process -FilePath 'pythonw' -ArgumentList '-X','utf8','brain\vix_mean_revert_brain.py' -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput '_vix_brain.log' -RedirectStandardError '_vix_brain.err'"
timeout /t 4 /nobreak >nul
powershell -NoProfile -Command "$b=Get-CimInstance Win32_Process|Where-Object{$_.CommandLine -match 'vix_mean_revert_brain'}; if($b){Write-Host('       Brain alive PID '+$b.ProcessId) -ForegroundColor Green}else{Write-Host '       WARNING: Brain not running -- check _vix_brain.log' -ForegroundColor Yellow}"

REM ---- 7. Overnight gap brain (self-gates to 3:30 PM - 10:00 AM ET) ------
echo  [7/9] Launching overnight gap brain ^(self-gated 3:30P-10A ET^)...
powershell -NoProfile -Command "Start-Process -FilePath 'pythonw' -ArgumentList '-X','utf8','brain\vix_overnight_gap.py' -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput '_overnight_gap.log' -RedirectStandardError '_overnight_gap.err'"
timeout /t 1 /nobreak >nul
powershell -NoProfile -Command "$p=Get-CimInstance Win32_Process|Where-Object{$_.CommandLine -match 'vix_overnight_gap'}; if($p){Write-Host('       Gap brain alive PID '+$p.ProcessId) -ForegroundColor Green}else{Write-Host '       (gap brain starting -- check _overnight_gap.log)' -ForegroundColor Yellow}"

REM ---- 8. Watchdog (monitors all daemons, sends Telegram alerts) ----------
echo  [8/9] Launching watchdog...
powershell -NoProfile -Command "Start-Process -FilePath 'pythonw' -ArgumentList '-X','utf8','brain\watchdog.py' -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput '_watchdog.log' -RedirectStandardError '_watchdog.err'"
timeout /t 1 /nobreak >nul
powershell -NoProfile -Command "$p=Get-CimInstance Win32_Process|Where-Object{$_.CommandLine -match 'watchdog\.py'}; if($p){Write-Host('       Watchdog alive PID '+$p.ProcessId) -ForegroundColor Green}else{Write-Host '       (watchdog starting -- check _watchdog.log)' -ForegroundColor Yellow}"

REM ---- 9. Session reporter (helper, reads trade logs) ---------------------
echo  [9/9] Launching session reporter and regime transition detector...
powershell -NoProfile -Command "Start-Process -FilePath 'pythonw' -ArgumentList '-X','utf8','brain\session_reporter.py' -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput '_session_reporter.log' -RedirectStandardError '_session_reporter.err'"

REM ---- 10. Regime transition detector (no IB, reads state files) ----------
powershell -NoProfile -Command "Start-Process -FilePath 'pythonw' -ArgumentList '-X','utf8','brain\regime_transition_detector.py' -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput '_regime_trans.log' -RedirectStandardError '_regime_trans.err'"

echo.
echo  ============================================================
echo   All processes launched. Starting dashboard...
echo   Logs: _intl_tracker.log  _sniper.log  _vix_brain.log
echo         _overnight_gap.log  _watchdog.log  _regime_trans.log
echo   Stop everything: KILL_ALL_ATHENA.bat
echo  ============================================================
echo.
timeout /t 2 /nobreak >nul

REM ---- Status monitor (separate window -- shows what's alive and when) -----
echo  Starting status monitor...
start "ATHENA STATUS" cmd /k "cd /d %~dp0 && python -X utf8 athena_status_monitor.py"
timeout /t 1 /nobreak >nul

REM ---- Dashboard (foreground -- Ctrl-C here to close view, not the brain) -
python -X utf8 -u brain_dashboard.py

echo.
echo  ============================================================
echo   Dashboard closed. All background processes still running.
echo   - Reopen dashboard:        START_DASHBOARD_TUI.bat
echo   - Stop everything:         KILL_ALL_ATHENA.bat
echo  ============================================================
goto :final_end

:end
echo.
echo  Launcher cancelled.
pause

:final_end
endlocal
