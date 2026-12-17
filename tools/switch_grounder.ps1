param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("api", "local")]
    [string]$Mode
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$Mode = $Mode.ToLower()

# Shared per-user mode file wins over the project default, so the desktop
# version and workspace copy switch together. This script is ASCII-only.
Set-Content -LiteralPath (Join-Path $Root "grounder_mode.txt") -Value $Mode -Encoding ASCII
$sharedDir = Join-Path $env:APPDATA "Luozi"
New-Item -ItemType Directory -Force -Path $sharedDir | Out-Null
Set-Content -LiteralPath (Join-Path $sharedDir "grounder_mode.txt") -Value $Mode -Encoding ASCII

Write-Output "Grounder mode -> $Mode"
if ($Mode -eq "api") {
    Write-Output "Fast eye will use online Qwen API. Local GPU memory is released on restart. API usage consumes tokens/credits."
} else {
    Write-Output "Fast eye will load local Qwen3-VL-2B (~4GB VRAM) on restart; desktop may feel heavier while idle."
}

Write-Output "Restarting Luozi..."
& (Join-Path $Root "stop.cmd")
Start-Sleep -Milliseconds 700
& (Join-Path $Root "start.cmd")
