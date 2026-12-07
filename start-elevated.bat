@echo off
REM Start the service with ADMIN rights (one UAC prompt).
REM
REM WHY THIS EXISTS
REM   Marvis.exe declares level="requireAdministrator" in its manifest, so it
REM   always runs at High integrity. Windows UIPI silently drops SendInput from
REM   a Medium-integrity process to a High-integrity window: the HTTP call still
REM   returns 200 ok, but Marvis sees nothing. Running this service elevated
REM   fixes that.
REM
REM WHY IT CALLS A PS1
REM   A normal (non-elevated) shell cannot read an elevated process's CommandLine
REM   (it is empty) nor Stop-Process it (Access Denied). Filtering pythonw.exe by
REM   '*app.py*' therefore silently matched nothing and the old process kept
REM   holding port 8765. _restart_elevated.ps1 locates the process by the
REM   LISTENING SOCKET and does stop+start inside one elevated context.
REM
REM CHECK FIRST
REM   GET /privilege -> can_inject_to_foreground
REM     true  : no need for this script
REM     false : run this script (one UAC prompt)
REM
REM NOTE ON AUTOSTART
REM   The AtLogOn scheduled task runs at Limited level, so after a reboot the
REM   service is Medium again. Run this script again when you need Marvis.
setlocal
cd /d "%~dp0"

echo Requesting administrator rights (one UAC prompt)...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "Start-Process -FilePath 'powershell.exe' -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File','%~dp0_restart_elevated.ps1' -WorkingDirectory '%~dp0' -Verb RunAs"

if %ERRORLEVEL%==0 (
    echo.
    echo Elevated restart requested. It runs in its own window and prints
    echo "LISTENING pid=..." when done. Verify with:
    echo   curl -H "X-Token: ^<token^>" http://127.0.0.1:8765/privilege
) else (
    echo.
    echo Failed or cancelled at the UAC prompt.
)
