$ErrorActionPreference = "SilentlyContinue"
$Overlay = Get-CimInstance Win32_Process -Filter "name='python.exe'" | Where-Object { $_.CommandLine -match "overlay\.py" }
foreach ($p in $Overlay) { Stop-Process -Id $p.ProcessId -Force }
$Listener = Get-NetTCPConnection -LocalPort 8766 -State Listen
foreach ($l in $Listener) { Stop-Process -Id $l.OwningProcess -Force }
Write-Output "Luozi stopped."
