param(
    [ValidateSet("api")]
    [string]$Mode = "api"
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)

# API-only since the local fast-eye model was removed (2026-12-17).
# Writes the per-project and shared mode files, stops the old service and restarts.
if ($Mode -ne "api") {
    throw "Local fast-eye mode has been removed; Luozi runs with the API grounder only."
}
Set-Content -LiteralPath (Join-Path $Root "grounder_mode.txt") -Value "api" -Encoding ASCII
$sharedDir = Join-Path $env:APPDATA "Luozi"
New-Item -ItemType Directory -Force -Path $sharedDir | Out-Null
Set-Content -LiteralPath (Join-Path $sharedDir "grounder_mode.txt") -Value "api" -Encoding ASCII

Write-Output "Grounder mode -> api"
Write-Output "Fast eye uses the online Qwen API. Local fast-eye models are no longer used."
Write-Output "Restarting Luozi..."
& (Join-Path $Root "stop.cmd")
Start-Sleep -Milliseconds 700
& (Join-Path $Root "start.cmd")
