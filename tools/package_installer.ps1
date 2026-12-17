param(
    [string]$Version = "",
    [string]$OutDir = ""
)

# Build the Windows installer zip from the current working tree.
# ASCII-only for Windows PowerShell 5. Includes install.cmd/install.ps1/INSTALL.md.
# Excludes .git, .venv, models, wheels, logs, caches and release artifacts.
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
if (-not $Version) {
    $Version = (Get-Content -Raw -LiteralPath (Join-Path $Root "VERSION") -Encoding UTF8).Trim()
}
if (-not $Version) { throw "VERSION is empty" }
if (-not $OutDir) {
    $OutDir = [Environment]::GetFolderPath("Desktop")
}
if (-not $OutDir) { throw "Output directory not found" }
$Work = Join-Path (Split-Path -Parent $Root) "_work\dist"
$Stage = Join-Path $Work ("luozi-" + $Version + "-windows-installer")
if (Test-Path -LiteralPath $Stage) { Remove-Item -LiteralPath $Stage -Recurse -Force }
New-Item -ItemType Directory -Path $Stage -Force | Out-Null

$xd = @(
    ".git", ".venv", "__pycache__", "models", "wheels", "logs", "freefall-src",
    "out_visiontest", "out_visiontest2", ".pytest_cache", ".ruff_cache", ".mypy_cache"
)
$rcArgs = @($Root, $Stage, "/E", "/XD") + $xd + @(
    "/XF", "target_state.json", "*.zip", "*.7z", "*.bundle", "*.log", "*.pyc",
    "/NFL", "/NDL", "/NJH", "/NJS", "/NP", "/R:1", "/W:1"
)
& robocopy @rcArgs | Out-Null
if ($LASTEXITCODE -ge 8) { throw "robocopy failed with exit code $LASTEXITCODE" }
foreach ($required in @("install.cmd", "install.ps1", "INSTALL.md", "start.cmd", "requirements.txt")) {
    if (-not (Test-Path -LiteralPath (Join-Path $Stage $required))) {
        throw "Missing required file in installer stage: $required"
    }
}
$zipName = "luozi-v" + $Version + "-windows-installer.zip"
$zipPath = Join-Path $OutDir $zipName
if (Test-Path -LiteralPath $zipPath) { Remove-Item -LiteralPath $zipPath -Force }
Compress-Archive -Path $Stage -DestinationPath $zipPath -CompressionLevel Optimal
$hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $zipPath).Hash.ToLower()
Write-Output ("Installer: {0}" -f $zipPath)
Write-Output ("Size: {0:N2} MB" -f ((Get-Item -LiteralPath $zipPath).Length / 1MB))
Write-Output ("SHA256: {0}" -f $hash)
