@echo off
REM ============================================================
REM  ATHENA - Trade Variable Lab
REM  Rebuilds reports\trade_variable_dashboard.html from the
REM  current vix_trades.json, then opens it in your browser.
REM
REM  100%% read-only on your trade data and the brain. It only
REM  reads vix_trades.json and writes the HTML report. Safe to
REM  run any weekend or between sessions.
REM ============================================================
cd /d "%~dp0"
echo.
echo   [ATHENA] Building Trade Variable Lab from vix_trades.json ...
echo.
python -X utf8 "brain\trade_analyzer.py"
if errorlevel 1 (
  echo.
  echo   [FAIL] analyzer crashed -- see the message above.
  pause
  exit /b 1
)
echo.
echo   [ OK ] opening reports\trade_variable_dashboard.html
start "" "reports\trade_variable_dashboard.html"
timeout /t 2 >nul
