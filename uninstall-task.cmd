@echo off
schtasks /End /TN "SiteMonitor-8866"
schtasks /Delete /TN "SiteMonitor-8866" /F
echo Startup task removed. Program and data files have been kept.
pause
