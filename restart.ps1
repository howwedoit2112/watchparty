# WatchParty restart for PC1. PID-matched kill of watchparty python processes,
# reap their ffmpeg children, wait for :8090 release, relaunch with the project
# venv, health probe. NEVER kill bare python.exe (EXL3, ComfyUI, Hermes all live here).
$dir = 'D:\AISHIT\hermesworkspace\projects\watchparty'

# A Hermes/agent shell exports PYTHONPATH pointing at its own site-packages, which
# shadows the project venv and aborts startup with
# "ImportError: cannot import name 'ArgsKwargs' from 'pydantic_core._pydantic_core'".
# Scrub it so a launch from any parent shell is clean.
$env:PYTHONPATH = $null
$env:VIRTUAL_ENV = $null
$env:PYTHONHOME = $null

$targets = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -match 'watchparty\.py' }
foreach ($p in $targets) {
    Write-Output ("kill " + $p.ProcessId)
    Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
}
$ffs = Get-CimInstance Win32_Process -Filter "Name='ffmpeg.exe'" |
    Where-Object { $_.CommandLine -match 'watchparty|projects\\watchparty' }
foreach ($p in $ffs) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }

$deadline = (Get-Date).AddSeconds(20)
while ((Get-Date) -lt $deadline) {
    $row = netstat -ano | Select-String ':8090\s' | Select-String 'LISTENING'
    if (-not $row) { break }
    Start-Sleep -Milliseconds 500
}

Start-Process -FilePath "$dir\.venv\Scripts\python.exe" -ArgumentList 'watchparty.py' `
    -WorkingDirectory $dir -WindowStyle Minimized
Start-Sleep 12
try {
    (Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 "http://127.0.0.1:8090/api/health").Content
} catch { Write-Output "HEALTH-FAIL: $_" }
