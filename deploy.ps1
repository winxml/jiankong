param([string]$InstallDir = $PSScriptRoot, [switch]$NoBrowser, [switch]$DownloadOnly)
$ErrorActionPreference = 'Stop'
$repo = 'winxml/jiankong'
$taskName = 'SiteMonitor-8866'
try {
    $InstallDir = [IO.Path]::GetFullPath($InstallDir)
    if ($InstallDir.TrimEnd('\') -eq [IO.Path]::GetPathRoot($InstallDir).TrimEnd('\')) { throw 'Use a dedicated installation folder, not a drive root.' }
    if (-not [Environment]::Is64BitOperatingSystem -or $env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { throw 'Windows x64 is required.' }
    $admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    if (-not $admin -and -not $DownloadOnly) {
        $command = "& '" + $PSCommandPath.Replace("'", "''") + "' -InstallDir '" + $InstallDir.Replace("'", "''") + "'"
        if ($NoBrowser) { $command += ' -NoBrowser' }
        $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($command))
        $child = Start-Process powershell.exe -Verb RunAs -ArgumentList "-NoProfile -ExecutionPolicy Bypass -EncodedCommand $encoded" -Wait -PassThru
        exit $child.ExitCode
    }
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $stage = Join-Path ([IO.Path]::GetTempPath()) ('SiteMonitor-deploy-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $stage | Out-Null
    $release = Invoke-RestMethod -Uri "https://api.github.com/repos/$repo/releases/latest" -Headers @{'User-Agent'='SiteMonitor-Installer'}
    $tag = $release.tag_name
    foreach ($name in @('SiteMonitor-Windows-x64.zip', 'manifest.json')) {
        $asset = @($release.assets | Where-Object name -eq $name)
        if ($asset.Count -ne 1) { throw "Missing release asset: $name" }
        Invoke-WebRequest -Uri $asset[0].browser_download_url -OutFile (Join-Path $stage $name) -UseBasicParsing
    }
    $manifest = Get-Content -LiteralPath (Join-Path $stage 'manifest.json') -Raw | ConvertFrom-Json
    $zip = Join-Path $stage 'SiteMonitor-Windows-x64.zip'
    if ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ne $manifest.sha256) { throw 'Package checksum mismatch.' }
    Expand-Archive -LiteralPath $zip -DestinationPath $stage
    $source = Join-Path $stage 'SiteMonitor'
    & (Join-Path $source 'runtime\python.exe') -c 'import flask, waitress, requests, ssl, sqlite3, app'
    if ($LASTEXITCODE -ne 0) { throw 'Downloaded runtime validation failed.' }
    if ($DownloadOnly) { Write-Host "Verified release $tag at $source"; exit 0 }
    $marker = Join-Path $InstallDir '.sitemonitor-install'
    if ((Test-Path -LiteralPath $InstallDir) -and -not (Test-Path -LiteralPath $marker)) {
        $unrelated = @(Get-ChildItem -LiteralPath $InstallDir -Force | Where-Object { $_.PSIsContainer -or $_.Name -notin @('deploy.cmd', 'deploy.ps1') })
        if ($unrelated.Count) { throw 'Use a dedicated folder containing only deploy.cmd and optionally deploy.ps1, or an existing managed installation.' }
    }
    $service = Get-CimInstance Win32_Service -Filter "Name='SiteMonitor-8866'"
    if ($service -and $service.PathName.Trim('"') -ne (Join-Path $InstallDir 'service\SiteMonitorService.exe')) { throw 'An existing service belongs to another directory.' }
    $old = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    if ($old -and ($old.Actions.Execute -ne (Join-Path $InstallDir 'runtime\python.exe'))) { throw 'An existing monitor task belongs to another directory. No changes made.' }
    $listener = Get-NetTCPConnection -LocalPort 8866 -State Listen -ErrorAction SilentlyContinue
    if ($listener -and -not $old -and -not $service) { throw 'Port 8866 is already in use. No changes made.' }
    if ($service) {
        Stop-Service -Name $taskName
        (Get-Service $taskName).WaitForStatus('Stopped', [TimeSpan]::FromSeconds(45))
    }
    if ($old) {
        Stop-ScheduledTask -TaskName $taskName
        for ($i=0; $i -lt 30; $i++) {
            if (-not (Get-NetTCPConnection -LocalPort 8866 -State Listen -ErrorAction SilentlyContinue)) { break }
            Start-Sleep -Seconds 1
        }
        if (Get-NetTCPConnection -LocalPort 8866 -State Listen -ErrorAction SilentlyContinue) { throw 'Existing monitor did not stop.' }
    }
    New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
    # Secure the target before writing program files or backup data.
    & icacls.exe $InstallDir /inheritance:r /grant:r '*S-1-5-32-544:(OI)(CI)F' '*S-1-5-18:(OI)(CI)F' | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Unable to secure installation directory.' }
    if ($old -or $service) {
        $backup = Join-Path $InstallDir ('backups\' + (Get-Date -Format 'yyyyMMdd-HHmmss-fff'))
        New-Item -ItemType Directory -Path $backup -Force | Out-Null
        Get-ChildItem -LiteralPath $InstallDir -Force | Where-Object Name -ne 'backups' | Copy-Item -Destination $backup -Recurse -Force
        Write-Host "Previous installation and local data backed up to $backup"
    }
    Get-ChildItem -LiteralPath $source -Force | Copy-Item -Destination $InstallDir -Recurse -Force
    Set-Content -LiteralPath $marker -Value $tag -Encoding ASCII
    & (Join-Path $InstallDir 'install.ps1') -NoBrowser:$NoBrowser
    $legacyScript = Join-Path $InstallDir 'uninstall-task.cmd'
    if (Test-Path -LiteralPath $legacyScript) { Remove-Item -LiteralPath $legacyScript }
    Write-Host "Deployment complete: $tag -> $InstallDir" -ForegroundColor Green
} catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    if ($backup) { Write-Host "Backup retained at $backup. Restore it before restarting if installation failed." }
    exit 1
}
