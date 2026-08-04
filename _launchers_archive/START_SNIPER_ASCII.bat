@echo off
setlocal

REM ===========================================================================
REM ATHENA SNIPER -- launcher for the Rust execution engine
REM
REM Listens on UDP 127.0.0.1:25005 for signals from vix_mean_revert_brain.py
REM and routes them to IB Gateway as paper orders.
REM
REM IMPORTANT: IB_GATEWAY_PORT is forced to 4002 (paper). Default in source
REM is 4001 (live). Do NOT remove the SET line below without explicit
REM operator signoff to flip to live trading.
REM ===========================================================================

cd /d "%~dp0"
set PROJECT_ROOT=%cd%

REM ?????? Force paper-trading port. 4001=live, 4002=paper. ????????????????????????????????????????????????????????????
set IB_GATEWAY_HOST=127.0.0.1
set IB_GATEWAY_PORT=4002
set BROKER=IBKR

echo.
echo ============================================================
echo  ATHENA SNIPER  --  LIVE-to-PAPER execution engine
echo  IB Gateway   : %IB_GATEWAY_HOST%:%IB_GATEWAY_PORT% (paper)
echo  UDP port     : 25005 (receives from brain)
echo ============================================================
echo.

REM Prefer release binary if built; fall back to debug.
set SNIPER_DIR=%PROJECT_ROOT%\sniper
set RELEASE_BIN=%SNIPER_DIR%\target\release\athena_sniper.exe
set DEBUG_BIN=%SNIPER_DIR%\target\debug\athena_sniper.exe

if exist "%RELEASE_BIN%" (
    set SNIPER_BIN=%RELEASE_BIN%
    echo Using release binary.
) else if exist "%DEBUG_BIN%" (
    set SNIPER_BIN=%DEBUG_BIN%
    echo Using debug binary.  ^(Run 'cargo build --release' in sniper\ for production.^)
) else (
    echo No sniper binary found. Building release ^(cargo build --release^)...
    pushd "%SNIPER_DIR%"
    cargo build --release
    if errorlevel 1 (
        echo ERROR: cargo build failed. See output above.
        popd
if not "%1"=="--scheduled" pause
        exit /b 1
    )
    popd
    set SNIPER_BIN=%RELEASE_BIN%
)

echo.
echo Launching: %SNIPER_BIN%
echo Look for these lines on a healthy boot:
echo   Connecting to IB Gateway @ 127.0.0.1:4002 ...
echo   Connected to IB Gateway!
echo   Listening for Brain signals on 127.0.0.1:25005 ...
echo.
echo ============================================================
echo.

"%SNIPER_BIN%"
set EXITCODE=%errorlevel%

echo.
echo ============================================================
echo Sniper exited with code %EXITCODE%.
echo ============================================================
if not "%1"=="--scheduled" pause
endlocal
