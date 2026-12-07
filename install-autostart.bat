@echo off
REM Register the logon autostart scheduled task for the CURRENT user.
REM Runs the service inside the interactive desktop session, which is required
REM for screen capture and input injection.
setlocal
set TASKNAME=xiaojin-desktop-tool
set DIR=%~dp0
if "%DIR:~-1%"=="\" set DIR=%DIR:~0,-1%

echo Registering scheduled task "%TASKNAME%" (AtLogOn, current user)...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$dir='%DIR%';" ^
  "$a=New-ScheduledTaskAction -Execute (Join-Path $dir '.venv\Scripts\python.exe') -Argument 'app.py' -WorkingDirectory $dir;" ^
  "$t=New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME;" ^
  "$s=New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) -Hidden;" ^
  "$p=New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited;" ^
  "Register-ScheduledTask -TaskName '%TASKNAME%' -Action $a -Trigger $t -Settings $s -Principal $p -Force | Out-Null"

if %ERRORLEVEL%==0 (
    echo     OK: task registered
) else (
    echo     FAILED: error %ERRORLEVEL%
    goto :eof
)

echo.
echo Starting the service now...
powershell -NoProfile -Command "Start-ScheduledTask -TaskName '%TASKNAME%'"
echo Done. It also starts automatically at next logon.
echo Check: netstat -ano ^| findstr 8765
