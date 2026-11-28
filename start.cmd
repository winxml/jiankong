@echo off
sc.exe query "SiteMonitor-8866" >nul 2>&1
if not errorlevel 1 (
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0service.ps1" -Action start
  pause
  exit /b
)
cd /d "%~dp0"
schtasks /Run /TN "SiteMonitor-8866" >nul 2>&1
if errorlevel 1 (
  start "" "%~dp0runtime\pythonw.exe" "%~dp0app.py"
)
start "" "http://127.0.0.1:8866"
