# WatchParty restart (Windows). PID-matched kill of watchparty python processes,
# reap their ffmpeg children, wait for the configured port to free, relaunch with
# the project venv, health probe. NEVER kill bare python.exe (other python apps
# may be running).
$dir = $PSScriptRoot
$port = 8090
try {
    $cfg = Get-Content (Join-Path $dir 'config.json') -Raw | ConvertFrom-Json
    if ($cfg.port) { $port = [int]$cfg.port }
} catch { Write-Output ("config read failed, using port " + $port) }

# A parent shell may export PYTHONPATH pointing at another app's site-packages,
# which shadows the project venv. Scrub it for the launch, then restore the
# caller's environment once the child has inherited the clean copy.
$saved = @{ PYTHONPATH = $env:PYTHONPATH; VIRTUAL_ENV = $env:VIRTUAL_ENV; PYTHONHOME = $env:PYTHONHOME }
$env:PYTHONPATH = $null
$env:VIRTUAL_ENV = $null
$env:PYTHONHOME = $null
$abort = $false
try {
    # Snapshot live playback positions before a hard kill (best effort).
    try {
        Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 -Method Post "http://127.0.0.1:$port/api/checkpoint" | Out-Null
    } catch { Write-Output ("checkpoint skipped: " + $_.Exception.Message) }

    $servers = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -match 'watchparty\.py' })
    $serverPids = @($servers | ForEach-Object { $_.ProcessId })
    # ffmpeg children of the matched servers only - never a filename substring.
    $ffs = @(Get-CimInstance Win32_Process -Filter "Name='ffmpeg.exe'" |
        Where-Object { $serverPids -contains $_.ParentProcessId })
    foreach ($p in $ffs) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
    foreach ($p in $servers) {
        Write-Output ("kill " + $p.ProcessId)
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
    }

    $deadline = (Get-Date).AddSeconds(20)
    while ((Get-Date) -lt $deadline) {
        $row = netstat -ano | Select-String ":$port\s" | Select-String 'LISTENING'
        if (-not $row) { break }
        Start-Sleep -Milliseconds 500
    }
    if (netstat -ano | Select-String ":$port\s" | Select-String 'LISTENING') {
        Write-Output ("ABORT: port " + $port + " is still listening after 20s - not launching a duplicate")
        $abort = $true
    } else {
        Start-Process -FilePath "$dir\.venv\Scripts\python.exe" -ArgumentList 'watchparty.py' `
            -WorkingDirectory $dir -WindowStyle Minimized
        Start-Sleep 12
        try {
            (Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 "http://127.0.0.1:$port/api/health").Content
        } catch { Write-Output "HEALTH-FAIL: $_" }
    }
} finally {
    $env:PYTHONPATH = $saved.PYTHONPATH
    $env:VIRTUAL_ENV = $saved.VIRTUAL_ENV
    $env:PYTHONHOME = $saved.PYTHONHOME
}
if ($abort) { exit 1 }
