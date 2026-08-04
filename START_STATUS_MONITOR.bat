@echo off
cd /d "%~dp0"
start "ATHENA STATUS" cmd /k "cd /d %~dp0 && python -X utf8 athena_status_monitor.py"
