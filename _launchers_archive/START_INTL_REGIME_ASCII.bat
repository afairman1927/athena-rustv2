@echo off
setlocal

REM ===========================================================================
REM ATHENA INTERNATIONAL MARKETS REGIME TRACKER (ASCII-safe wrapper)
REM
REM Same as START_INTL_REGIME.bat but with no non-ASCII characters.
REM The original .bat embeds Unicode box-drawing chars in comments/echoes,
REM which cmd cannot parse in the default OEM codepage. This wrapper avoids
REM that problem entirely.
REM ===========================================================================

cd /d "%~dp0"
set PROJECT_ROOT=%cd%

echo.
echo ============================================================
echo  ATHENA INTERNATIONAL MARKETS REGIME TRACKER
echo ============================================================
echo.

python --version >nul 2>&1
if errorlevel 1 (
    echo ERROR: Python not found. Please install Python 3.10+
if not "%1"=="--scheduled" pause
    exit /b 1
)

pip show ib_insync >nul 2>&1
if errorlevel 1 (
    echo Installing ib_insync ...
    pip install ib_insync
)

echo Running classifier self-test (no IB needed)...
echo.
cd /d "%PROJECT_ROOT%\brain"
python international_regime_tracker.py --self-test
if errorlevel 1 (
    echo.
    echo SELF-TEST FAILED -- aborting before connecting to IB.
if not "%1"=="--scheduled" pause
    exit /b 1
)

echo.
echo Self-test passed. Starting live tracker against IB Gateway...
echo.
echo   IB Gateway:    %IB_HOST%:%IB_PORT%    (defaults 127.0.0.1:4002)
echo   Client ID:     %INTL_TRACKER_CLIENT_ID%  (default 142)
echo   UDP target:    %ATHENA_INTL_UDP_HOST%:%ATHENA_INTL_UDP_PORT%  (default 127.0.0.1:25010)
echo   Mirror file:   %PROJECT_ROOT%\intl_regime_profile.json
echo.
echo   Close this window to stop the tracker.
echo ============================================================
echo.

python international_regime_tracker.py
set EXITCODE=%errorlevel%

echo.
echo ============================================================
echo Tracker exited with code %EXITCODE%.
echo ============================================================
if not "%1"=="--scheduled" pause
endlocal
