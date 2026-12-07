@echo off
REM Start the Gemini-computeruse (GCU) MCP server on 127.0.0.1:8001.
REM Run this from an interactive desktop session (Scheduled Task with /IT),
REM otherwise GCU cannot see the interactive desktop.
setlocal
REM This file lives inside the GCU package directory (setup-gcu.ps1 copies it there).
set "GCU_DIR=%~dp0"
if "%GCU_DIR:~-1%"=="\" set "GCU_DIR=%GCU_DIR:~0,-1%"
cd /d "%GCU_DIR%"
set "PYTHONPATH=%GCU_DIR%\src"
set "PLAYWRIGHT_BROWSERS_PATH=%GCU_DIR%\.state\playwright"
"%GCU_DIR%\.venv\Scripts\python.exe" -m gemini_computer_use serve >> "%GCU_DIR%\serve.log" 2>&1
