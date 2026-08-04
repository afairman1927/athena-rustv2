@echo off
REM ============================================================
REM  ATHENA_START_ALL.bat        *** THE desktop Start button ***
REM  (2026-07-02 — supersedes LAUNCH_ATHENA_HEADLESS.bat)
REM
REM  Brings up the ENTIRE stack from cold, in dependency order:
REM
REM    [1] IB Gateway via IBC (only if 4002 is down) + wait for API
REM    [2] watchdog            (monitor/guardian live during bring-up)
REM    [3] intl regime tracker (IB)
REM    [4] Rust sniper         (IB, order router)
REM    [5] session reporter    (no IB)
REM    [6] regime transition detector (no IB)
REM    [7] day brain           (self-waits for its 09:15-17:05 window)
REM    [8] overnight gap brain (self-gates its 20:00-09:35 window)
REM    [9] ATHENA STATUS window
REM
REM  Every daemon launch is GUARDED (skips anything already running)
REM  so this is safe to click any time — it only starts what's missing.
REM  Brains carry singleton locks + window logic, so launching them
REM  off-window just parks them until their session opens.
REM  If the Gateway can't come up in 3 min we continue anyway:
REM  every brain now runs ResilientIB (brain\ib_conn.py) and will
REM  connect by itself the moment 4002 appears.
REM
REM  Runs NON-ELEVATED + pinned interpreter (Store Python 3.13).
REM ============================================================
setlocal
title ATHENA - START ALL (PAPER)

cd /d "%~dp0"
set IB_PORT_TARGET=4002
set "PYW=%LOCALAPPDATA%\Microsoft\WindowsApps\pythonw.exe"
if not exist "%PYW%" ( echo  [ERROR] Pinned interpreter not found: %PYW% & pause & exit /b 1 )

echo ============================================================
echo  ATHENA - starting full stack  (PAPER, port %IB_PORT_TARGET%)
echo  Interpreter: %PYW%
echo ============================================================

echo  [env]  Setting IB_PORT=%IB_PORT_TARGET% in .env...
powershell -NoProfile -Command "$txt = Get-Content '.env' -Raw; $txt = [regex]::Replace($txt, '(?m)^IB_PORT\s*=.*$', 'IB_PORT=%IB_PORT_TARGET%                  # set by ATHENA_START_ALL.bat ' + (Get-Date -Format 's')); Set-Content '.env' -Value $txt -NoNewline"

REM  Clear any stale module cycle-request from a previous session.
if exist "%~dp0_gw_cycle_request.json" del "%~dp0_gw_cycle_request.json" >nul 2>&1

echo  [1/9]  IB Gateway (via IBC)...
powershell -NoProfile -Command "$up=$false; try{$c=New-Object Net.Sockets.TcpClient; $c.Connect('127.0.0.1',%IB_PORT_TARGET%); $c.Close(); $up=$true}catch{}; if($up){Write-Host '        [SKIP] Gateway already UP on %IB_PORT_TARGET%.' -ForegroundColor DarkYellow}else{Write-Host '        [ .. ] Launching IBC+Gateway (auto-login ~1-2 min)...'; Start-Process 'C:\IBC\athena_gateway_cycle.bat' -WindowStyle Minimized}"

echo         waiting for API port %IB_PORT_TARGET% (up to 3 min)...
powershell -NoProfile -Command "$ok=$false; foreach($i in 1..36){ try{$c=New-Object Net.Sockets.TcpClient; $c.Connect('127.0.0.1',%IB_PORT_TARGET%); $c.Close(); $ok=$true; break}catch{}; Start-Sleep 5 }; if($ok){Write-Host '        [ OK ] %IB_PORT_TARGET% reachable.' -ForegroundColor Green}else{Write-Host '        [WARN] %IB_PORT_TARGET% still down - continuing; ResilientIB daemons will connect when it appears.' -ForegroundColor Yellow}"

echo.
echo  --- launching daemons (guarded: skips any already running) ---

REM  [2/9] watchdog FIRST — guardian + Telegram live while the rest boots
powershell -NoProfile -Command "$s='watchdog.py'; $lb='_watchdog'; $f='watchdog'; $w=2; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($p){Write-Host ('   [SKIP] '+$f+' already running PID '+($p|Select -First 1).ProcessId) -ForegroundColor DarkYellow; exit 0}; if(Test-Path '_watchdog.pid'){Remove-Item '_watchdog.pid' -Force -EA SilentlyContinue}; Start-Process -FilePath '%PYW%' -ArgumentList '-X','utf8',('brain\'+$s) -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput ($lb+'.log') -RedirectStandardError ($lb+'.err'); Start-Sleep -Seconds $w; $e=''; if(Test-Path ($lb+'.err')){$e=Get-Content ($lb+'.err') -Tail 25 -EA SilentlyContinue|Out-String}; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($e -match 'Traceback|ModuleNotFoundError|ImportError'){Write-Host ('   [FAIL] '+$f+' crashed -- see '+$lb+'.err') -ForegroundColor Red}elseif($p){Write-Host ('   [ OK ] '+$f+'  PID '+($p|Select -First 1).ProcessId) -ForegroundColor Green}else{Write-Host ('   [WARN] '+$f+' not detected -- check '+$lb+'.log') -ForegroundColor Yellow}"

REM  [3/9] intl regime tracker (IB)
powershell -NoProfile -Command "$s='international_regime_tracker.py'; $lb='_intl_tracker'; $f='intl regime tracker'; $w=4; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($p){Write-Host ('   [SKIP] '+$f+' already running PID '+($p|Select -First 1).ProcessId) -ForegroundColor DarkYellow; exit 0}; Start-Process -FilePath '%PYW%' -ArgumentList '-X','utf8',('brain\'+$s) -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput ($lb+'.log') -RedirectStandardError ($lb+'.err'); Start-Sleep -Seconds $w; $e=''; if(Test-Path ($lb+'.err')){$e=Get-Content ($lb+'.err') -Tail 25 -EA SilentlyContinue|Out-String}; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($e -match 'Traceback|ModuleNotFoundError|ImportError'){Write-Host ('   [FAIL] '+$f+' crashed -- see '+$lb+'.err') -ForegroundColor Red}elseif($p){Write-Host ('   [ OK ] '+$f+'  PID '+($p|Select -First 1).ProcessId) -ForegroundColor Green}else{Write-Host ('   [WARN] '+$f+' not detected -- check '+$lb+'.log') -ForegroundColor Yellow}"

REM  [3b] Antigravity scanner (IB) - writes _antigravity_state.json for the brain
powershell -NoProfile -Command "$s='antigravity_scanner.py'; $lb='_antigravity'; $f='antigravity scanner'; $w=4; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($p){Write-Host ('   [SKIP] '+$f+' already running PID '+($p|Select -First 1).ProcessId) -ForegroundColor DarkYellow; exit 0}; Start-Process -FilePath '%PYW%' -ArgumentList '-X','utf8',('brain\'+$s) -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput ($lb+'.log') -RedirectStandardError ($lb+'.err'); Start-Sleep -Seconds $w; $e=''; if(Test-Path ($lb+'.err')){$e=Get-Content ($lb+'.err') -Tail 25 -EA SilentlyContinue|Out-String}; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($e -match 'Traceback|ModuleNotFoundError|ImportError'){Write-Host ('   [FAIL] '+$f+' crashed -- see '+$lb+'.err') -ForegroundColor Red}elseif($p){Write-Host ('   [ OK ] '+$f+'  PID '+($p|Select -First 1).ProcessId) -ForegroundColor Green}else{Write-Host ('   [WARN] '+$f+' not detected -- check '+$lb+'.log') -ForegroundColor Yellow}"

REM  [3c] Antigravity screener UI (FastAPI/uvicorn on http://127.0.0.1:8080)
powershell -NoProfile -Command "$s='api_screener.py'; $lb='_screener_ui'; $f='screener UI'; $w=3; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($p){Write-Host ('   [SKIP] '+$f+' already running PID '+($p|Select -First 1).ProcessId) -ForegroundColor DarkYellow; exit 0}; Start-Process -FilePath '%PYW%' -ArgumentList '-X','utf8',('brain\'+$s) -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput ($lb+'.log') -RedirectStandardError ($lb+'.err'); Start-Sleep -Seconds $w; $e=''; if(Test-Path ($lb+'.err')){$e=Get-Content ($lb+'.err') -Tail 25 -EA SilentlyContinue|Out-String}; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($e -match 'Traceback|ModuleNotFoundError|ImportError'){Write-Host ('   [FAIL] '+$f+' crashed -- see '+$lb+'.err') -ForegroundColor Red}elseif($p){Write-Host ('   [ OK ] '+$f+'  PID '+($p|Select -First 1).ProcessId+' -> http://127.0.0.1:8080') -ForegroundColor Green}else{Write-Host ('   [WARN] '+$f+' not detected -- check '+$lb+'.log') -ForegroundColor Yellow}"

REM  [4/9] Rust sniper (order router) — guard by NAME
powershell -NoProfile -Command "$x=Get-CimInstance Win32_Process|?{$_.Name -match 'athena_sniper'}; if($x){Write-Host ('   [SKIP] sniper already running PID '+($x|Select -First 1).ProcessId) -ForegroundColor DarkYellow; exit 0}; $r='%~dp0sniper\target\release\athena_sniper.exe'; $d='%~dp0sniper\target\debug\athena_sniper.exe'; if(Test-Path $r){$b=$r}elseif(Test-Path $d){$b=$d}else{$b=$null}; if($b){Start-Process -FilePath $b -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput '_sniper.log' -RedirectStandardError '_sniper.err'; Start-Sleep 2; $p=Get-CimInstance Win32_Process|?{$_.Name -match 'athena_sniper'}; if($p){Write-Host ('   [ OK ] sniper  PID '+($p|Select -First 1).ProcessId) -ForegroundColor Green}else{Write-Host '   [WARN] sniper not detected -- check _sniper.log' -ForegroundColor Yellow}}else{Write-Host '   [WARN] sniper binary not found -- watch-mode only.' -ForegroundColor Yellow}"

REM  [5/9] session reporter (no IB)
powershell -NoProfile -Command "$s='session_reporter.py'; $lb='_session_reporter'; $f='session reporter'; $w=1; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($p){Write-Host ('   [SKIP] '+$f+' already running PID '+($p|Select -First 1).ProcessId) -ForegroundColor DarkYellow; exit 0}; Start-Process -FilePath '%PYW%' -ArgumentList '-X','utf8',('brain\'+$s) -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput ($lb+'.log') -RedirectStandardError ($lb+'.err'); Start-Sleep -Seconds $w; $e=''; if(Test-Path ($lb+'.err')){$e=Get-Content ($lb+'.err') -Tail 25 -EA SilentlyContinue|Out-String}; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($e -match 'Traceback|ModuleNotFoundError|ImportError'){Write-Host ('   [FAIL] '+$f+' crashed -- see '+$lb+'.err') -ForegroundColor Red}elseif($p){Write-Host ('   [ OK ] '+$f+'  PID '+($p|Select -First 1).ProcessId) -ForegroundColor Green}else{Write-Host ('   [WARN] '+$f+' not detected -- check '+$lb+'.log') -ForegroundColor Yellow}"

REM  [6/9] regime transition detector (no IB)
powershell -NoProfile -Command "$s='regime_transition_detector.py'; $lb='_regime_trans'; $f='regime transition detector'; $w=1; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($p){Write-Host ('   [SKIP] '+$f+' already running PID '+($p|Select -First 1).ProcessId) -ForegroundColor DarkYellow; exit 0}; Start-Process -FilePath '%PYW%' -ArgumentList '-X','utf8',('brain\'+$s) -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput ($lb+'.log') -RedirectStandardError ($lb+'.err'); Start-Sleep -Seconds $w; $e=''; if(Test-Path ($lb+'.err')){$e=Get-Content ($lb+'.err') -Tail 25 -EA SilentlyContinue|Out-String}; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($e -match 'Traceback|ModuleNotFoundError|ImportError'){Write-Host ('   [FAIL] '+$f+' crashed -- see '+$lb+'.err') -ForegroundColor Red}elseif($p){Write-Host ('   [ OK ] '+$f+'  PID '+($p|Select -First 1).ProcessId) -ForegroundColor Green}else{Write-Host ('   [WARN] '+$f+' not detected -- check '+$lb+'.log') -ForegroundColor Yellow}"

REM  [7/9] day brain (waits for its own 09:15 window; singleton-locked)
powershell -NoProfile -Command "$s='vix_mean_revert_brain.py'; $lb='_vix_brain'; $f='VIX day brain'; $w=5; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($p){Write-Host ('   [SKIP] '+$f+' already running PID '+($p|Select -First 1).ProcessId) -ForegroundColor DarkYellow; exit 0}; Start-Process -FilePath '%PYW%' -ArgumentList '-X','utf8',('brain\'+$s) -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput ($lb+'.log') -RedirectStandardError ($lb+'.err'); Start-Sleep -Seconds $w; $e=''; if(Test-Path ($lb+'.err')){$e=Get-Content ($lb+'.err') -Tail 25 -EA SilentlyContinue|Out-String}; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($e -match 'Traceback|ModuleNotFoundError|ImportError'){Write-Host ('   [FAIL] '+$f+' crashed -- see '+$lb+'.err') -ForegroundColor Red}elseif($p){Write-Host ('   [ OK ] '+$f+'  PID '+($p|Select -First 1).ProcessId) -ForegroundColor Green}else{Write-Host ('   [WARN] '+$f+' not detected (may have self-gated) -- check '+$lb+'.log') -ForegroundColor Yellow}"

REM  [8/9] overnight gap brain (self-gates to 20:00-09:35; self-exits at 09:35)
powershell -NoProfile -Command "$s='vix_overnight_gap.py'; $lb='_overnight_gap'; $f='overnight gap brain'; $w=2; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($p){Write-Host ('   [SKIP] '+$f+' already running PID '+($p|Select -First 1).ProcessId) -ForegroundColor DarkYellow; exit 0}; Start-Process -FilePath '%PYW%' -ArgumentList '-X','utf8',('brain\'+$s) -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput ($lb+'.log') -RedirectStandardError ($lb+'.err'); Start-Sleep -Seconds $w; $e=''; if(Test-Path ($lb+'.err')){$e=Get-Content ($lb+'.err') -Tail 25 -EA SilentlyContinue|Out-String}; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($e -match 'Traceback|ModuleNotFoundError|ImportError'){Write-Host ('   [FAIL] '+$f+' crashed -- see '+$lb+'.err') -ForegroundColor Red}elseif($p){Write-Host ('   [ OK ] '+$f+'  PID '+($p|Select -First 1).ProcessId) -ForegroundColor Green}else{Write-Host ('   [WARN] '+$f+' not detected (may have self-gated) -- check '+$lb+'.log') -ForegroundColor Yellow}"

REM  [9/9] ATHENA STATUS window (visible)
powershell -NoProfile -Command "$p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match 'athena_status_monitor'}; if($p){Write-Host '   [SKIP] STATUS monitor already open.' -ForegroundColor DarkYellow}else{Write-Host '   [ OK ] opening ATHENA STATUS window.' -ForegroundColor Green}"
start "ATHENA STATUS" cmd /k "cd /d %~dp0 && python -X utf8 athena_status_monitor.py"

echo.
echo ============================================================
echo  Final check (+ duplicate sweep)
echo ============================================================
powershell -NoProfile -Command "$est=(Get-NetTCPConnection -State Established -RemotePort 4002 -EA SilentlyContinue|?{$_.RemoteAddress -eq '127.0.0.1'}|Measure-Object).Count; Write-Host ('   IB clients on 4002: '+$est); $procs=Get-CimInstance Win32_Process|?{$_.Name -like 'python*'}; $scripts='international_regime_tracker.py','vix_mean_revert_brain.py','vix_overnight_gap.py','watchdog.py','session_reporter.py','regime_transition_detector.py','antigravity_scanner.py'; $alive=0; $dup=$false; foreach($s in $scripts){ $c=($procs|?{$_.CommandLine -match [regex]::Escape($s)}|Measure-Object).Count; if($c -ge 1){$alive++}; if($c -gt 1){Write-Host ('   [ALERT] DUPLICATE '+$s+' x'+$c) -ForegroundColor Red; $dup=$true} }; Write-Host ('   python daemons alive: '+$alive+'/7'); if(-not $dup){Write-Host '   [OK] no duplicate daemons.' -ForegroundColor Green}"
echo.
echo  Stop everything:  ATHENA_KILL_ALL.bat  (desktop: ATHENA KILL ALL)
echo ============================================================
pause
endlocal
