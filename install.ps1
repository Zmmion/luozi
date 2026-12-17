param(
    [switch]$CheckOnly,
    [switch]$SkipDeps,
    [switch]$SkipApiKey,
    [switch]$NoShortcut,
    [switch]$Start
)

# Luozi Windows installer (ASCII-only for Windows PowerShell 5 compatibility).
# Installs Python dependencies into .\.venv, stores the API key in the Windows
# user environment (never in repo files), creates a desktop shortcut and
# optionally starts the app. Local GPU grounding is optional and not bundled.
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Write-Host "== Luozi Windows installer (v0.6.1-snapshot) =="
Write-Host "Install folder: $Root"

function Resolve-Python {
    $candidates = @(
        @{ Exe = "py"; Pre = @("-3.12") },
        @{ Exe = "python"; Pre = @() },
        @{ Exe = "python3"; Pre = @() }
    )
    foreach ($c in $candidates) {
        $cmd = Get-Command $c.Exe -ErrorAction SilentlyContinue
        if (-not $cmd) { continue }
        try {
            $code = "import sys; raise SystemExit(0 if (3,10) <= sys.version_info[:2] < (3,14) else 1)"
            & $c.Exe @($c.Pre) -c $code 2>$null | Out-Null
            if ($LASTEXITCODE -eq 0) { return $c }
        } catch { }
    }
    $known = @(
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python313\python.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python311\python.exe"),
        "C:\Program Files\Python312\python.exe",
        "C:\Program Files\Python313\python.exe",
        "C:\Python312\python.exe",
        (Join-Path $env:USERPROFILE ".dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe")
    )
    foreach ($p in $known) {
        if (-not $p -or -not (Test-Path -LiteralPath $p)) { continue }
        try {
            $code = "import sys; raise SystemExit(0 if (3,10) <= sys.version_info[:2] < (3,14) else 1)"
            & $p -c $code 2>$null | Out-Null
            if ($LASTEXITCODE -eq 0) { return @{ Exe = $p; Pre = @() } }
        } catch { }
    }
    return $null
}

$py = Resolve-Python
if (-not $py -and -not $CheckOnly) {
    Write-Host "[INFO] Python 3.10-3.13 not found."
    $ans = Read-Host "Download and install Python 3.12 automatically now? [Y/n]"
    if (-not $ans -or $ans -match '^(y|yes)$') {
        $ver = "3.12.10"
        $installer = Join-Path $env:TEMP ("python-" + $ver + "-amd64.exe")
        $url = "https://www.python.org/ftp/python/" + $ver + "/python-" + $ver + "-amd64.exe"
        Write-Host "[INFO] Downloading $url ..."
        try {
            Invoke-WebRequest -Uri $url -OutFile $installer -UseBasicParsing
            Write-Host "[INFO] Installing Python ($ver) for current user ..."
            $p = Start-Process -FilePath $installer -ArgumentList "/quiet InstallAllUsers=0 PrependPath=1 Include_test=0 Include_launcher=1" -Wait -PassThru
            Write-Host "[INFO] Python installer exit code: $($p.ExitCode)"
        } catch {
            Write-Host "[WARN] Automatic Python install failed: $_"
        }
        $py = Resolve-Python
    }
}
if (-not $py) {
    Write-Host "[ERROR] Python 3.10-3.13 not found. Python 3.12 is recommended."
    Write-Host "Download: https://www.python.org/downloads/windows/"
    Write-Host "Install Python, tick 'Add python.exe to PATH', then run install.cmd again."
    exit 1
}
$pyVersion = (& $py.Exe @($py.Pre) --version 2>&1 | Out-String).Trim()
Write-Host "[OK] $pyVersion"

$venvDir = Join-Path $Root ".venv"
$venvPy = Join-Path $venvDir "Scripts\python.exe"
if ($CheckOnly) {
    Write-Host "[CheckOnly] venv exists: $(Test-Path -LiteralPath $venvPy)"
    Write-Host "[CheckOnly] requirements.txt exists: $(Test-Path -LiteralPath (Join-Path $Root 'requirements.txt'))"
    exit 0
}

if (-not (Test-Path -LiteralPath $venvPy)) {
    Write-Host "[1/4] Creating .venv ..."
    & $py.Exe @($py.Pre) -m venv $venvDir
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $venvPy)) {
        throw "Failed to create .venv. Check your Python installation."
    }
} else {
    Write-Host "[1/4] .venv already exists; reusing it."
}

if (-not $SkipDeps) {
    Write-Host "[2/4] Installing Python dependencies (network required) ..."
    & $venvPy -m pip install --upgrade pip --disable-pip-version-check
    & $venvPy -m pip install -r (Join-Path $Root "requirements.txt") --disable-pip-version-check
    if ($LASTEXITCODE -ne 0) { throw "pip install failed. Check your network / proxy." }
} else {
    Write-Host "[2/4] Skipped dependencies (-SkipDeps)."
}

$key = $env:DASHSCOPE_API_KEY
if (-not $key) { $key = [Environment]::GetEnvironmentVariable("DASHSCOPE_API_KEY", "User") }
if (-not $key -and -not $SkipApiKey) {
    Write-Host "[3/4] API key: enter DASHSCOPE_API_KEY (hidden; leave blank to configure later)."
    $sec = Read-Host "DASHSCOPE_API_KEY" -AsSecureString
    if ($sec.Length -gt 0) {
        $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
        try { $key = [Runtime.InteropServices.Marshal]::PtrToStringUni($bstr) }
        finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
        if ($key) {
            [Environment]::SetEnvironmentVariable("DASHSCOPE_API_KEY", $key, "User")
            $env:DASHSCOPE_API_KEY = $key
            Write-Host "[OK] API key saved in the Windows user environment (not in repo files)."
        }
    }
}
if (-not $key) { Write-Host "[WARN] DASHSCOPE_API_KEY is not set; configure it before starting." }

try {
    Set-Content -LiteralPath (Join-Path $Root "grounder_mode.txt") -Value "api" -Encoding ascii
} catch { }

if (-not $NoShortcut) {
    try {
        $ws = New-Object -ComObject WScript.Shell
        $desktop = [Environment]::GetFolderPath("Desktop")
        if ($desktop) {
            $name = ([string][char]0x843D) + ([string][char]0x5B50) + " Luozi.lnk"
            $lnk = $ws.CreateShortcut((Join-Path $desktop $name))
            $lnk.TargetPath = Join-Path $Root "start.cmd"
            $lnk.WorkingDirectory = $Root
            $lnk.Description = "Luozi v0.6.1-snapshot"
            $lnk.IconLocation = "C:\Windows\System32\shell32.dll,137"
            $lnk.Save()
            Write-Host "[OK] Desktop shortcut: $name"
        }
    } catch {
        Write-Host "[WARN] Could not create desktop shortcut: $_"
    }
}

Write-Host "[4/4] Installation finished."
Write-Host "Start: double-click start.cmd (or the new desktop shortcut)."
Write-Host "Dashboard: http://127.0.0.1:8766/  (or run: .\start.ps1 -Dashboard)"
Write-Host "Docs: README.md, INSTALL.md, docs\GIT_WORKFLOW.md"
Write-Host "Note: API mode is default. Local GPU fast-eye requires extra CUDA/PyTorch setup (not bundled)."
if ($Start) { & (Join-Path $Root "start.cmd") }
