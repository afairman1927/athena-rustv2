@echo off
REM ============================================================
REM  START_DASHBOARD_TUI.bat
REM  Color-coded terminal dashboard for the VIX brain.
REM ============================================================
setlocal
title Athena Brain - Dashboard
cd /d "%~dp0"
python -X utf8 -u brain_dashboard.py
pause
endlocal
