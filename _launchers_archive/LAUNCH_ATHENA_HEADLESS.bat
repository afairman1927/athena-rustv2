@echo off
REM ============================================================
REM  LAUNCH_ATHENA_HEADLESS.bat   ***THE single-click launcher***
REM  Brings up every ATHENA daemon in PAPER mode (port 4002),
REM  verifying each one and GUARDING every daemon so it can
REM  NEVER be started a second time on top of a running copy.
REM  Safe to run repeatedly: it launches only what's missing and
REM  skips whatever is already alive. Ends with a duplicate sweep.
REM  No prompt, no foreground dashboard.
REM  Dashboard: START_DASHBOARD_TUI.bat
REM
REM  Order: intl tracker -> sniper -> VIX brain -> overnight gap
REM         -> watchdog -> session reporter -> regime detector
REM
REM  Runs NON-ELEVATED + pinned interpreter (PYW): the stack's
REM  Python packages live in the per-user Microsoft Store Python
REM  3.13, whose app alias does NOT resolve under admin. Always
REM  launch the whole stack via this script so the no-double
REM  guards (which match by command line) work consistently.
REM ============================================================
setlocal
title Athena - Launch All (PAPER)

cd /d "%~dp0"
set IB_PORT_TARGET=4002
set "PYW=%LOCALAPPDATA%\Microsoft\WindowsApps\pythonw.exe"

if not exist "%PYW%" ( echo  [ERROR] Pinned interpreter not found: %PYW% & pause & exit /b 1 )

echo ============================================================
echo  ATHENA - launching full stack  (PAPER, port %IB_PORT_TARGET%)
echo  Interpreter: %PYW%
echo ============================================================

echo  [env]  Setting IB_PORT=%IB_PORT_TARGET% in .env...
powershell -NoProfile -Command "$txt = Get-Content '.env' -Raw; $txt = [regex]::Replace($txt, '(?m)^IB_PORT\s*=.*$', 'IB_PORT=%IB_PORT_TARGET%                  # set by LAUNCH_ATHENA_HEADLESS.bat ' + (Get-Date -Format 's')); Set-Content '.env' -Value $txt -NoNewline"

echo  [gw]   Probing IB Gateway on port %IB_PORT_TARGET%...
powershell -NoProfile -Command "$r=Test-NetConnection -ComputerName 127.0.0.1 -Port %IB_PORT_TARGET% -WarningAction SilentlyContinue -InformationLevel Quiet; if(-not $r){ Write-Host '       [ERROR] IB Gateway NOT listening on 4002 -- log into the PAPER account first.' -ForegroundColor Red; exit 1 }; Write-Host '       [OK] Gateway listening on 4002.' -ForegroundColor Green"
if errorlevel 1 ( echo  Aborting - Gateway not reachable. & pause & exit /b 1 )

echo.
echo  --- launching daemons (guarded: skips any already running) ---

REM  [1] intl tracker (clientId 142; precedes the brain)
powershell -NoProfile -Command "$s='international_regime_tracker.py'; $lb='_intl_tracker'; $f='intl regime tracker'; $w=4; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($p){Write-Host ('   [SKIP] '+$f+' already running PID '+($p|Select -First 1).ProcessId) -ForegroundColor DarkYellow; exit 0}; Start-Process -FilePath '%PYW%' -ArgumentList '-X','utf8',('brain\'+$s) -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput ($lb+'.log') -RedirectStandardError ($lb+'.err'); Start-Sleep -Seconds $w; $e=''; if(Test-Path ($lb+'.err')){$e=Get-Content ($lb+'.err') -Tail 25 -EA SilentlyContinue|Out-String}; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($e -match 'Traceback|ModuleNotFoundError|ImportError'){Write-Host ('   [FAIL] '+$f+' crashed -- see '+$lb+'.err') -ForegroundColor Red}elseif($p){Write-Host ('   [ OK ] '+$f+'  PID '+($p|Select -First 1).ProcessId) -ForegroundColor Green}else{Write-Host ('   [WARN] '+$f+' not detected -- check '+$lb+'.log') -ForegroundColor Yellow}"

REM  [2] Rust sniper (order router; before the brain) -- guard by NAME
powershell -NoProfile -Command "$x=Get-CimInstance Win32_Process|?{$_.Name -match 'athena_sniper'}; if($x){Write-Host ('   [SKIP] sniper already running PID '+($x|Select -First 1).ProcessId) -ForegroundColor DarkYellow; exit 0}; $r='%~dp0sniper\target\release\athena_sniper.exe'; $d='%~dp0sniper\target\debug\athena_sniper.exe'; if(Test-Path $r){$b=$r}elseif(Test-Path $d){$b=$d}else{$b=$null}; if($b){Start-Process -FilePath $b -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput '_sniper.log' -RedirectStandardError '_sniper.err'; Start-Sleep 2; $p=Get-CimInstance Win32_Process|?{$_.Name -match 'athena_sniper'}; if($p){Write-Host ('   [ OK ] sniper  PID '+($p|Select -First 1).ProcessId) -ForegroundColor Green}else{Write-Host '   [WARN] sniper not detected -- check _sniper.log' -ForegroundColor Yellow}}else{Write-Host '   [WARN] sniper binary not found -- watch-mode only.' -ForegroundColor Yellow}"

REM  [3] VIX mean-revert brain (main trading process)
powershell -NoProfile -Command "$s='vix_mean_revert_brain.py'; $lb='_vix_brain'; $f='VIX brain'; $w=5; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($p){Write-Host ('   [SKIP] '+$f+' already running PID '+($p|Select -First 1).ProcessId) -ForegroundColor DarkYellow; exit 0}; Start-Process -FilePath '%PYW%' -ArgumentList '-X','utf8',('brain\'+$s) -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput ($lb+'.log') -RedirectStandardError ($lb+'.err'); Start-Sleep -Seconds $w; $e=''; if(Test-Path ($lb+'.err')){$e=Get-Content ($lb+'.err') -Tail 25 -EA SilentlyContinue|Out-String}; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($e -match 'Traceback|ModuleNotFoundError|ImportError'){Write-Host ('   [FAIL] '+$f+' crashed -- see '+$lb+'.err') -ForegroundColor Red}elseif($p){Write-Host ('   [ OK ] '+$f+'  PID '+($p|Select -First 1).ProcessId) -ForegroundColor Green}else{Write-Host ('   [WARN] '+$f+' not detected -- check '+$lb+'.log') -ForegroundColor Yellow}"

REM  [4] overnight gap brain (self-gates 3:30P-10A ET)
powershell -NoProfile -Command "$s='vix_overnight_gap.py'; $lb='_overnight_gap'; $f='overnight gap brain'; $w=2; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($p){Write-Host ('   [SKIP] '+$f+' already running PID '+($p|Select -First 1).ProcessId) -ForegroundColor DarkYellow; exit 0}; Start-Process -FilePath '%PYW%' -ArgumentList '-X','utf8',('brain\'+$s) -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput ($lb+'.log') -RedirectStandardError ($lb+'.err'); Start-Sleep -Seconds $w; $e=''; if(Test-Path ($lb+'.err')){$e=Get-Content ($lb+'.err') -Tail 25 -EA SilentlyContinue|Out-String}; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($e -match 'Traceback|ModuleNotFoundError|ImportError'){Write-Host ('   [FAIL] '+$f+' crashed -- see '+$lb+'.err') -ForegroundColor Red}elseif($p){Write-Host ('   [ OK ] '+$f+'  PID '+($p|Select -First 1).ProcessId) -ForegroundColor Green}else{Write-Host ('   [WARN] '+$f+' not detected -- check '+$lb+'.log') -ForegroundColor Yellow}"

REM  [5] watchdog (monitor + intl-tracker self-heal)
powershell -NoProfile -Command "$s='watchdog.py'; $lb='_watchdog'; $f='watchdog'; $w=2; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($p){Write-Host ('   [SKIP] '+$f+' already running PID '+($p|Select -First 1).ProcessId) -ForegroundColor DarkYellow; exit 0}; if(Test-Path '_watchdog.pid'){Remove-Item '_watchdog.pid' -Force -EA SilentlyContinue}; Start-Process -FilePath '%PYW%' -ArgumentList '-X','utf8',('brain\'+$s) -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput ($lb+'.log') -RedirectStandardError ($lb+'.err'); Start-Sleep -Seconds $w; $e=''; if(Test-Path ($lb+'.err')){$e=Get-Content ($lb+'.err') -Tail 25 -EA SilentlyContinue|Out-String}; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($e -match 'Traceback|ModuleNotFoundError|ImportError'){Write-Host ('   [FAIL] '+$f+' crashed -- see '+$lb+'.err') -ForegroundColor Red}elseif($p){Write-Host ('   [ OK ] '+$f+'  PID '+($p|Select -First 1).ProcessId) -ForegroundColor Green}else{Write-Host ('   [WARN] '+$f+' not detected -- check '+$lb+'.log') -ForegroundColor Yellow}"

REM  [6] session reporter
powershell -NoProfile -Command "$s='session_reporter.py'; $lb='_session_reporter'; $f='session reporter'; $w=1; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($p){Write-Host ('   [SKIP] '+$f+' already running PID '+($p|Select -First 1).ProcessId) -ForegroundColor DarkYellow; exit 0}; Start-Process -FilePath '%PYW%' -ArgumentList '-X','utf8',('brain\'+$s) -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput ($lb+'.log') -RedirectStandardError ($lb+'.err'); Start-Sleep -Seconds $w; $e=''; if(Test-Path ($lb+'.err')){$e=Get-Content ($lb+'.err') -Tail 25 -EA SilentlyContinue|Out-String}; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($e -match 'Traceback|ModuleNotFoundError|ImportError'){Write-Host ('   [FAIL] '+$f+' crashed -- see '+$lb+'.err') -ForegroundColor Red}elseif($p){Write-Host ('   [ OK ] '+$f+'  PID '+($p|Select -First 1).ProcessId) -ForegroundColor Green}else{Write-Host ('   [WARN] '+$f+' not detected -- check '+$lb+'.log') -ForegroundColor Yellow}"

REM  [7] regime transition detector (no IB)
powershell -NoProfile -Command "$s='regime_transition_detector.py'; $lb='_regime_trans'; $f='regime transition detector'; $w=1; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($p){Write-Host ('   [SKIP] '+$f+' already running PID '+($p|Select -First 1).ProcessId) -ForegroundColor DarkYellow; exit 0}; Start-Process -FilePath '%PYW%' -ArgumentList '-X','utf8',('brain\'+$s) -WorkingDirectory '%~dp0' -WindowStyle Hidden -RedirectStandardOutput ($lb+'.log') -RedirectStandardError ($lb+'.err'); Start-Sleep -Seconds $w; $e=''; if(Test-Path ($lb+'.err')){$e=Get-Content ($lb+'.err') -Tail 25 -EA SilentlyContinue|Out-String}; $p=Get-CimInstance Win32_Process|?{$_.Name -like 'python*' -and $_.CommandLine -match [regex]::Escape($s)}; if($e -match 'Traceback|ModuleNotFoundError|ImportError'){Write-Host ('   [FAIL] '+$f+' crashed -- see '+$lb+'.err') -ForegroundColor Red}elseif($p){Write-Host ('   [ OK ] '+$f+'  PID '+($p|Select -First 1).ProcessId) -ForegroundColor Green}else{Write-Host ('   [WARN] '+$f+' not detected -- check '+$lb+'.log') -ForegroundColor Yellow}"

echo.
echo ============================================================
echo  Final check (+ duplicate sweep)
echo ============================================================
powershell -NoProfile -Command "$est=(Get-NetTCPConnection -State Established -RemotePort 4002 -EA SilentlyContinue|?{$_.RemoteAddress -eq '127.0.0.1'}|Measure-Object).Count; Write-Host ('   IB clients on 4002: '+$est); $procs=Get-CimInstance Win32_Process|?{$_.Name -like 'python*'}; $scripts='international_regime_tracker.py','vix_mean_revert_brain.py','vix_overnight_gap.py','watchdog.py','session_reporter.py','regime_transition_detector.py'; $alive=0; $dup=$false; foreach($s in $scripts){ $c=($procs|?{$_.CommandLine -match [regex]::Escape($s)}|Measure-Object).Count; if($c -ge 1){$alive++}; if($c -gt 1){Write-Host ('   [ALERT] DUPLICATE '+$s+' x'+$c) -ForegroundColor Red; $dup=$true} }; Write-Host ('   python daemons alive: '+$alive+'/6'); if(-not $dup){Write-Host '   [OK] no duplicate daemons.' -ForegroundColor Green}"
echo.
echo  Dashboard:  START_DASHBOARD_TUI.bat
echo  Stop all:   KILL_ALL_ATHENA.bat
echo ============================================================
pause
endlocal
