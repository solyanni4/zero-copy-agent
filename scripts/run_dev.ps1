param(
    [int]$Port = 8001,
    [string]$DataDir = "C:\ZCA\dev_sandbox",
    [switch]$Clean
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

if ($Clean -and (Test-Path $DataDir)) {
    Write-Host "[DEV] Cleaning sandbox directory: $DataDir" -ForegroundColor Yellow
    Remove-Item -Path $DataDir -Recurse -Force
}

if (-not (Test-Path $DataDir)) {
    New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
}

$env:ZCA_PORT = [string]$Port
$env:ZCA_DATA_DIR = $DataDir

Write-Host "[DEV] Starting zero-copy-agent on port $env:ZCA_PORT (ZCA_DATA_DIR=$env:ZCA_DATA_DIR)" -ForegroundColor Cyan
& "$RepoRoot\.venv\Scripts\python.exe" "$RepoRoot\main.py"
