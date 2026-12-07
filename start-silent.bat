@echo off
REM Windowless background start. Used by the Scheduled Task.
REM Log: logs\service.log
setlocal
cd /d "%~dp0"
if not exist logs mkdir logs
".venv\Scripts\pythonw.exe" -u app.py >> "logs\service.log" 2>&1
