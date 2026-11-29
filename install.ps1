param([switch]$NoBrowser)
$ErrorActionPreference = 'Stop'
& (Join-Path $PSScriptRoot 'service.ps1') -Action install -NoBrowser:$NoBrowser
