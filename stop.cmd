@echo off
schtasks /End /TN "SiteMonitor-8866"
echo Monitoring stopped. The task will start again on next boot.
pause
