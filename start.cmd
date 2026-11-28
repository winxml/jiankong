@echo off
cd /d "%~dp0"
schtasks /Run /TN "SiteMonitor-8866" >nul 2>&1
if errorlevel 1 (
  start "" "%~dp0runtime\pythonw.exe" "%~dp0app.py"
)
start "" "http://127.0.0.1:8866"
