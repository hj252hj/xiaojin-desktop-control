@echo off
REM Foreground start (for debugging). Ctrl+C to stop.
setlocal
cd /d "%~dp0"
".venv\Scripts\python.exe" app.py
