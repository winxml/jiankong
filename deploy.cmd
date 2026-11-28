@echo off
setlocal
set "SITEMONITOR_INSTALL_DIR=%~dp0"
if not "%~1"=="" set "SITEMONITOR_INSTALL_DIR=%~f1"
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; try { $dir=Join-Path ([IO.Path]::GetTempPath()) ('SiteMonitor-bootstrap-'+[guid]::NewGuid().ToString('N')); New-Item -ItemType Directory -Path $dir | Out-Null; $file=Join-Path $dir 'deploy.ps1'; Invoke-WebRequest 'https://github.com/winxml/jiankong/releases/latest/download/deploy.ps1' -UseBasicParsing -OutFile $file; & $file -InstallDir $env:SITEMONITOR_INSTALL_DIR; exit $LASTEXITCODE } catch { Write-Host $_.Exception.Message -ForegroundColor Red; exit 1 }"
if errorlevel 1 (echo Deployment failed. & pause & exit /b 1)
pause
