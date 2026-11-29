param([string]$InstallDir = $PSScriptRoot, [switch]$NoBrowser, [switch]$DownloadOnly)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$step = '检查安装环境'
$logging = $false
function Show-Step([int]$Number, [string]$Text) {
    $script:step = $Text
    Write-Host ("`n[{0}/9] {1}  {2}" -f $Number, (Get-Date -Format 'HH:mm:ss'), $Text) -ForegroundColor Cyan
}
function Download-Asset([string]$Url, [string]$Path, [long]$Size) {
    $client = New-Object Net.WebClient
    $client.Headers.Add('User-Agent', 'SiteMonitor-Installer')
    $timer = [Diagnostics.Stopwatch]::StartNew()
    try {
        $download = $client.DownloadFileTaskAsync([Uri]$Url, $Path)
        $lastReport = -5
        while (-not $download.IsCompleted) {
            if ($timer.Elapsed.TotalSeconds -ge 900) { $client.CancelAsync(); throw '下载超过 15 分钟，请检查 GitHub 网络连接后重试。' }
            if ($timer.Elapsed.TotalSeconds - $lastReport -ge 5) {
                $bytes = 0
                if (Test-Path -LiteralPath $Path) { $bytes = (Get-Item -LiteralPath $Path).Length }
                Write-Host ("  已下载 {0:N1} / {1:N1} MB，已用时 {2:N0} 秒" -f ($bytes/1MB), ($Size/1MB), $timer.Elapsed.TotalSeconds)
                $lastReport = $timer.Elapsed.TotalSeconds
            }
            Start-Sleep -Milliseconds 250
        }
        $download.GetAwaiter().GetResult()
        Write-Host ('  下载完成：' + [IO.Path]::GetFileName($Path))
    } finally { $client.Dispose() }
}
$repo = 'winxml/jiankong'
$taskName = 'SiteMonitor-8866'
try {
    Show-Step 1 '检查安装目录、系统和管理员权限'
    $InstallDir = [IO.Path]::GetFullPath($InstallDir)
    if ($InstallDir.TrimEnd('\') -eq [IO.Path]::GetPathRoot($InstallDir).TrimEnd('\')) { throw 'Use a dedicated installation folder, not a drive root.' }
    if (-not [Environment]::Is64BitOperatingSystem -or $env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { throw 'Windows x64 is required.' }
    $admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    if (-not $admin -and -not $DownloadOnly) {
        $command = "& '" + $PSCommandPath.Replace("'", "''") + "' -InstallDir '" + $InstallDir.Replace("'", "''") + "'"
        if ($NoBrowser) { $command += ' -NoBrowser' }
        $command = "try { $command } catch { Write-Host `$_ -ForegroundColor Red; Read-Host 'Press Enter to close'; exit 1 }"
        Write-Host '正在请求管理员权限，请在授权窗口中选择“是”。'
        $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($command))
        $child = Start-Process powershell.exe -Verb RunAs -ArgumentList "-NoProfile -ExecutionPolicy Bypass -EncodedCommand $encoded" -Wait -PassThru
        exit $child.ExitCode
    }
    $logPath = Join-Path ([IO.Path]::GetTempPath()) ('SiteMonitor-deploy-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + [guid]::NewGuid().ToString('N') + '.log')
    Start-Transcript -LiteralPath $logPath -Force | Out-Null
    $logging = $true
    Write-Host "安装目录：$InstallDir"
    Write-Host "部署日志：$logPath"
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $stage = Join-Path ([IO.Path]::GetTempPath()) ('SiteMonitor-deploy-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $stage | Out-Null
    Show-Step 2 '查询 GitHub 最新发布版本'
    $release = Invoke-RestMethod -Uri "https://api.github.com/repos/$repo/releases/latest" -Headers @{'User-Agent'='SiteMonitor-Installer'} -TimeoutSec 60
    $tag = $release.tag_name
    Write-Host "目标版本：$tag"
    Show-Step 3 '下载部署包和校验文件（每 5 秒显示进度）'
    foreach ($name in @('SiteMonitor-Windows-x64.zip', 'manifest.json')) {
        $asset = @($release.assets | Where-Object name -eq $name)
        if ($asset.Count -ne 1) { throw "Missing release asset: $name" }
        Write-Host "正在下载：$name"
        Download-Asset $asset[0].browser_download_url (Join-Path $stage $name) $asset[0].size
    }
    Show-Step 4 '校验 SHA-256 并解压部署包，请稍候'
    $manifest = Get-Content -LiteralPath (Join-Path $stage 'manifest.json') -Raw | ConvertFrom-Json
    $zip = Join-Path $stage 'SiteMonitor-Windows-x64.zip'
    if ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ne $manifest.sha256) { throw 'Package checksum mismatch.' }
    Expand-Archive -LiteralPath $zip -DestinationPath $stage
    $source = Join-Path $stage 'SiteMonitor'
    Show-Step 5 '验证 Python 和程序依赖'
    & (Join-Path $source 'runtime\python.exe') -c 'import flask, waitress, requests, ssl, sqlite3, app'
    if ($LASTEXITCODE -ne 0) { throw 'Downloaded runtime validation failed.' }
    if ($DownloadOnly) { Write-Host "Verified release $tag at $source"; exit 0 }
    Show-Step 6 '检查现有安装并停止旧监控进程'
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
    Show-Step 7 '设置目录权限并备份旧程序和数据'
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
    Show-Step 8 '复制新版本程序文件，保留本机 data 目录'
    Get-ChildItem -LiteralPath $source -Force | Copy-Item -Destination $InstallDir -Recurse -Force
    Show-Step 9 '注册并启动 Windows 系统服务，检查管理页面'
    & (Join-Path $InstallDir 'install.ps1') -NoBrowser:$NoBrowser
    if ((Get-Service -Name $taskName -ErrorAction Stop).Status -ne 'Running') { throw '系统服务未运行，部署不能标记为成功。' }
    Set-Content -LiteralPath $marker -Value $tag -Encoding ASCII
    $legacyScript = Join-Path $InstallDir 'uninstall-task.cmd'
    if (Test-Path -LiteralPath $legacyScript) { Remove-Item -LiteralPath $legacyScript }
    Write-Host "部署成功：$tag -> $InstallDir；服务 SiteMonitor-8866 正在运行。" -ForegroundColor Green
} catch {
    Write-Host "部署失败，当前步骤：$step" -ForegroundColor Red
    Write-Host $_.Exception.Message -ForegroundColor Red
    Write-Host $_.InvocationInfo.PositionMessage
    if ($logPath) { Write-Host "请提供此日志排查：$logPath" }
    if ($backup) { Write-Host "Backup retained at $backup. Restore it before restarting if installation failed." }
    throw
} finally {
    if ($logging) { Stop-Transcript | Out-Null }
}
