param([string]$TaskName = 'SiteMonitor-8866', [switch]$NoBrowser)
$ErrorActionPreference = 'Stop'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Please right-click install.cmd and choose Run as administrator.'
}
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
if (Get-Service -Name 'SiteMonitor-8866' -ErrorAction SilentlyContinue) {
    & (Join-Path $root 'service.ps1') -Action install -NoBrowser:$NoBrowser
    return
}
$python = Join-Path $root 'runtime\python.exe'
if (-not (Test-Path -LiteralPath $python)) { throw 'Missing runtime. Extract the complete release zip first.' }
& $python -c 'import flask, waitress, requests, ssl, sqlite3'
if ($LASTEXITCODE -ne 0) { throw 'Runtime check failed. Install required Windows updates / Universal C Runtime and retry.' }
Write-Host 'Runtime OK'
# Restrict all program and data files: service code runs as SYSTEM and must not be writable by ordinary users.
& icacls.exe $root /inheritance:r /grant:r '*S-1-5-32-544:(OI)(CI)F' '*S-1-5-18:(OI)(CI)F' | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Unable to secure installation directory.' }
Get-ChildItem -LiteralPath $root -Force | ForEach-Object {
    & icacls.exe $_.FullName /reset /T /C | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Unable to apply inherited installation permissions.' }
}
$taskName = $TaskName
$old = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($old) { Stop-ScheduledTask -TaskName $taskName }
$action = New-ScheduledTaskAction -Execute $python -Argument ('"' + (Join-Path $root 'app.py') + '"') -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$taskPrincipal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Principal $taskPrincipal -Force | Out-Null
Start-ScheduledTask -TaskName $taskName
$ready = $false
for ($i=0; $i -lt 20; $i++) {
    Start-Sleep -Seconds 1
    try {
        $response = Invoke-WebRequest 'http://127.0.0.1:8866/' -UseBasicParsing -TimeoutSec 2
        if ($response.StatusCode -eq 200 -and $response.Content.Contains('csrf-token')) { $ready = $true; break }
    } catch { }
}
if (-not $ready) { throw 'Service did not become ready. Check data\service.log and Task Scheduler; port 8866 may be occupied.' }
Write-Host 'Installed. Open http://127.0.0.1:8866 on this server to set the admin password.' -ForegroundColor Green
if (-not $NoBrowser) { Start-Process 'http://127.0.0.1:8866' }
