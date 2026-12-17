param(
    [string]$Version = "",
    [switch]$Force
)

# Publish the current working tree as a desktop version folder:
#   Desktop\<version-word><VERSION>   e.g. Desktop\<banben>2.0.0-dev
# The folder contains source + docs + tests. Heavy artifacts (.venv, model
# weights, wheels, research clone, logs) are excluded. On this Windows machine
# we add local directory junctions for .venv and the local grounder model so
# that the desktop copy is directly runnable without copying 5+ GB.
#
# This script is ASCII-only on purpose: Windows PowerShell 5 reads BOM-less
# scripts as ANSI. Chinese folder prefix is built from code points.

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
if (-not $Version) {
    $Version = (Get-Content -Raw -LiteralPath (Join-Path $Root "VERSION") -Encoding UTF8).Trim()
}
if (-not $Version) { throw "VERSION is empty" }

$versionWord = ([string][char]0x7248) + ([string][char]0x672C)   # banben
$Desktop = [Environment]::GetFolderPath("Desktop")
if (-not $Desktop) { throw "Desktop known folder not found" }
$Dest = Join-Path $Desktop ($versionWord + $Version)

if (Test-Path -LiteralPath $Dest) {
    if (-not $Force) {
        throw "Desktop snapshot already exists: $Dest. Bump VERSION or pass -Force."
    }
    Remove-Item -LiteralPath $Dest -Recurse -Force
}
New-Item -ItemType Directory -Path $Dest | Out-Null

# robocopy prunes heavy directories while copying (never copy 4GB weights then
# delete them). Directory names below are unique in this repository.
$xd = @(
    ".venv", "__pycache__", "models", "wheels", "logs", "freefall-src",
    "out_visiontest", "out_visiontest2"
)
$rcArgs = @($Root, $Dest, "/E", "/XD") + $xd + @("/XF", "target_state.json", "/NFL", "/NDL", "/NJH", "/NJS", "/NP", "/R:1", "/W:1")
& robocopy @rcArgs | Out-Null
$rc = $LASTEXITCODE
if ($rc -ge 8) { throw "robocopy failed with exit code $rc" }

# Local-machine junctions: runnable from the desktop folder without copying GBs.
$venvSrc = Join-Path $Root ".venv"
$venvDst = Join-Path $Dest ".venv"
if ((Test-Path -LiteralPath $venvSrc) -and (-not (Test-Path -LiteralPath $venvDst))) {
    New-Item -ItemType Junction -Path $venvDst -Target $venvSrc | Out-Null
}
$modelSrc = Join-Path $Root "research\grounding\models"
$modelDst = Join-Path $Dest "research\grounding\models"
if ((Test-Path -LiteralPath $modelSrc) -and (-not (Test-Path -LiteralPath $modelDst))) {
    New-Item -ItemType Junction -Path $modelDst -Target $modelSrc | Out-Null
}

$noteTemplate = Join-Path $Root "tools\desktop_release_note.txt"
$noteText = (Get-Content -Raw -Encoding UTF8 -LiteralPath $noteTemplate).Replace("{VERSION}", $Version)
$noteName = ([string][char]0x684C)+([string][char]0x9762)+([string][char]0x7248)+([string][char]0x672C)+([string][char]0x8BF4)+([string][char]0x660E)+".txt"
Set-Content -LiteralPath (Join-Path $Dest $noteName) -Value $noteText -Encoding UTF8

$files = Get-ChildItem -LiteralPath $Dest -Recurse -File -ErrorAction SilentlyContinue
Write-Output "Desktop snapshot created: $Dest"
Write-Output ("Source files: {0}, size: {1:N1} MB (excluding model/venv junctions)" -f $files.Count, (($files | Measure-Object Length -Sum).Sum / 1MB))
