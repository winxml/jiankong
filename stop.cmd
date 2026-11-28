@echo off
sc.exe query "SiteMonitor-8866" >nul 2>&1
if not errorlevel 1 (
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0service.ps1" -Action stop
  pause
  exit /b
)
schtasks /End /TN "SiteMonitor-8866"
echo Monitoring stopped. The task will start again on next boot.
pause
