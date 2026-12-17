param([switch]$Dashboard)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $Root

if (-not $env:DASHSCOPE_API_KEY) {
    $env:DASHSCOPE_API_KEY = [Environment]::GetEnvironmentVariable("DASHSCOPE_API_KEY", "User")
}
if (-not $env:DASHSCOPE_API_KEY) {
    Write-Output "DASHSCOPE_API_KEY is not set. Configure the Qianwen API key first."
    exit 1
}

$Python = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $Python)) {
    Write-Output "Virtual environment missing. Create .venv and install requirements.txt first."
    exit 1
}

$Port = 8766
$HealthUrl = "http://127.0.0.1:$Port/api/health"
$LogDir = Join-Path $env:TEMP "FreefallDeck"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

function Get-DeckHealth {
    try { return Invoke-RestMethod -Uri $HealthUrl -TimeoutSec 1 } catch { return $null }
}

$Health = Get-DeckHealth
if (-not $Health -or $Health.app -ne "Luozi") {
    $OutLog = Join-Path $LogDir "server.out.log"
    $ErrLog = Join-Path $LogDir "server.err.log"
    Start-Process -FilePath $Python -ArgumentList @("-u", "server.py", "--port", "$Port") -WorkingDirectory $Root -WindowStyle Hidden -RedirectStandardOutput $OutLog -RedirectStandardError $ErrLog | Out-Null
    for ($i = 0; $i -lt 40; $i++) {
        Start-Sleep -Milliseconds 250
        $Health = Get-DeckHealth
        if ($Health -and $Health.app -eq "Luozi") { break }
    }
    if (-not $Health -or $Health.app -ne "Luozi") {
        Write-Output "Backend did not start. See $ErrLog"
        exit 1
    }
}

if ($Dashboard) {
    Start-Process "http://127.0.0.1:$Port/"
    Write-Output "Opened the optional full dashboard: http://127.0.0.1:$Port/"
    exit 0
}

$Overlay = Get-CimInstance Win32_Process -Filter "name='python.exe'" -ErrorAction SilentlyContinue | Where-Object { $_.CommandLine -match "overlay\.py" }
if (-not $Overlay) {
    Start-Process -FilePath $Python -ArgumentList @("-u", "overlay.py") -WorkingDirectory $Root -WindowStyle Hidden | Out-Null
}

Write-Output "Luozi v2.0 (pure-vision realtime desktop agent) is running."
Write-Output "Floating overlay: top-right of the desktop. Right-click is not needed; drag the title bar to move it."
Write-Output "Optional full dashboard: http://127.0.0.1:$Port/  (or run .\start.ps1 -Dashboard)"
