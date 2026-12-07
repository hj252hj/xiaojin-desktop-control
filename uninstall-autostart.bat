@echo off
REM Remove autostart: unregisters the scheduled task and deletes any legacy
REM Startup folder shortcut.
setlocal
set TASKNAME=xiaojin-desktop-tool
set STARTUP=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup

echo Stopping service...
powershell -NoProfile -Command "Stop-ScheduledTask -TaskName '%TASKNAME%' -ErrorAction SilentlyContinue" >nul 2>&1
powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Where-Object { $_.CommandLine -like '*app.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }" >nul 2>&1

echo Removing scheduled task...
powershell -NoProfile -Command "Unregister-ScheduledTask -TaskName '%TASKNAME%' -Confirm:$false -ErrorAction SilentlyContinue"
if %ERRORLEVEL%==0 (echo     OK) else (echo     No scheduled task found.)

if exist "%STARTUP%\%TASKNAME%.lnk" (
    del /f /q "%STARTUP%\%TASKNAME%.lnk"
    echo Removed legacy Startup shortcut.
)

echo Done.
