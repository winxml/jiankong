@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0service.ps1" -Action uninstall
if errorlevel 1 (echo Service operation failed. & pause & exit /b 1)
pause
