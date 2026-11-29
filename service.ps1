param([ValidateSet('install','start','stop','uninstall')][string]$Action = 'install', [switch]$NoBrowser)
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$name = 'SiteMonitor-8866'
$wrapper = Join-Path $root 'service\SiteMonitorService.exe'
try {
    $admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    if (-not $admin) {
        $command = "& '" + $PSCommandPath.Replace("'", "''") + "' -Action $Action"
        if ($NoBrowser) { $command += ' -NoBrowser' }
        $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($command))
        $child = Start-Process powershell.exe -Verb RunAs -ArgumentList "-NoProfile -ExecutionPolicy Bypass -EncodedCommand $encoded" -Wait -PassThru
        if ($child.ExitCode -ne 0) { throw 'Service operation failed in elevated window.' }
        return
    }
    $existing = Get-CimInstance Win32_Service -Filter "Name='$name'"
    if ($existing -and $existing.PathName.Trim('"') -ne $wrapper) { throw 'The service name belongs to another installation.' }
    function Invoke-Wrapper([string]$Verb) {
        & $wrapper $Verb
        if ($LASTEXITCODE -ne 0) { throw "Service command failed: $Verb" }
    }
    if ($Action -in @('stop','uninstall')) {
        if ($existing) {
            if ((Get-Service $name).Status -ne 'Stopped') { Invoke-Wrapper 'stop' }
            if ($Action -eq 'uninstall') { Invoke-Wrapper 'uninstall' }
        }
        Write-Host 'Done. Program and data files have been kept.'
        return
    }
    if ($Action -eq 'install') {
        if (-not (Test-Path -LiteralPath $wrapper)) { throw 'Missing service wrapper. Update using deploy.cmd first.' }
        & (Join-Path $root 'runtime\python.exe') -c 'import app, ssl, sqlite3'
        if ($LASTEXITCODE -ne 0) { throw 'Runtime validation failed.' }
        $task = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
        if ($task -and $task.Actions.Execute -ne (Join-Path $root 'runtime\python.exe')) { throw 'The scheduled task belongs to another installation.' }
        if (-not $existing -and -not $task -and (Get-NetTCPConnection -LocalPort 8866 -State Listen -ErrorAction SilentlyContinue)) { throw 'Port 8866 is occupied. Stop the manually running monitor before installing the service.' }
        & icacls.exe $root /inheritance:r /grant:r '*S-1-5-32-544:(OI)(CI)F' '*S-1-5-18:(OI)(CI)F' | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Unable to secure installation folder.' }
        Write-Host '  [Service] Applying file permissions; large backups may take longer...'
        Get-ChildItem -LiteralPath $root -Force | ForEach-Object {
            & icacls.exe $_.FullName /reset /T /C | Out-Null
            if ($LASTEXITCODE -ne 0) { throw 'Unable to secure installation files.' }
        }
        if ($task -and $task.State -ne 'Disabled') {
            Disable-ScheduledTask -TaskName $name | Out-Null
            Stop-ScheduledTask -TaskName $name
            for ($i=0; $i -lt 30; $i++) {
                if (-not (Get-NetTCPConnection -LocalPort 8866 -State Listen -ErrorAction SilentlyContinue)) { break }
                Start-Sleep -Seconds 1
            }
            if (Get-NetTCPConnection -LocalPort 8866 -State Listen -ErrorAction SilentlyContinue) { throw 'Port 8866 did not become available.' }
        }
        New-Item -ItemType Directory -Path (Join-Path $root 'data') -Force | Out-Null
        Write-Host '  [Service] Registering Windows service and automatic startup...'
        if (-not $existing) { Invoke-Wrapper 'install' }
        & sc.exe config $name start= delayed-auto | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Unable to configure automatic startup.' }
    }
    if ((Get-Service $name).Status -ne 'Running') { Invoke-Wrapper 'start' }
    Write-Host '  [Service] Waiting for HTTP health check (up to 30 attempts)...'
    $ready = $false
    for ($i=0; $i -lt 30; $i++) {
        try {
            $response = Invoke-WebRequest 'http://127.0.0.1:8866/' -UseBasicParsing -TimeoutSec 2
            if ($response.StatusCode -eq 200 -and $response.Content.Contains('csrf-token') -and (Get-Service $name).Status -eq 'Running') { $ready = $true; break }
        } catch { }
        Start-Sleep -Seconds 1
    }
    if (-not $ready) { throw 'Service health check failed. Check data logs.' }
    if ($Action -eq 'install' -and $task) { Unregister-ScheduledTask -TaskName $name -Confirm:$false }
    Write-Host 'Service is running. Automatic delayed startup is enabled; sign-in is not required.' -ForegroundColor Green
    if (-not $NoBrowser) { Start-Process 'http://127.0.0.1:8866' }
} catch {
    throw
}
