# WatchParty Console launcher.
# Starts the local WatchParty server if it is not already answering, then opens
# the admin console in a dedicated app window (Chrome/Edge --app) so it gets its
# own taskbar button and stays accessible when minimized.
$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$configPath = Join-Path $root 'config.json'

function Show-LauncherError([string]$message) {
    try {
        Add-Type -AssemblyName PresentationFramework
        [System.Windows.MessageBox]::Show($message, 'WatchParty Console',
            [System.Windows.MessageBoxButton]::OK,
            [System.Windows.MessageBoxImage]::Error) | Out-Null
    } catch {
        Write-Output $message
    }
}

try {
    if (-not (Test-Path -LiteralPath $configPath)) {
        throw "config.json not found at $configPath"
    }
    $cfg = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $auth = [string]$cfg.auth_token
    if ([string]::IsNullOrWhiteSpace($auth)) {
        throw "config.json auth_token is empty. Set an auth_token before opening the admin console (an empty token leaves the server open to the LAN)."
    }
    $port = 8090
    if ($cfg.port) { $port = [int]$cfg.port }
    $bind = '0.0.0.0'
    if ($cfg.bind) { $bind = [string]$cfg.bind }
    # A server bound to one specific local address is not reachable on 127.0.0.1.
    $hostAddr = '127.0.0.1'
    if ($bind -eq '::') {
        $hostAddr = '::1'
    } elseif ($bind -and $bind -notin @('0.0.0.0', 'localhost')) {
        $hostAddr = $bind
    }
    $urlHost = $hostAddr
    if ($hostAddr -match ':') {
        # Zone-scoped IPv6 (fe80::1%12) needs %25 in a URL and bracket literals.
        $encHost = $hostAddr -replace '%', '%25'
        if ($encHost -notmatch '^\[') { $urlHost = '[' + $encHost + ']' } else { $urlHost = $encHost }
    }
    $healthUrl = "http://${urlHost}:${port}/api/health"

    function Test-WatchParty {
        try {
            $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 -Uri $healthUrl
            return ($r.StatusCode -eq 200)
        } catch {
            return $false
        }
    }

    if (-not (Test-WatchParty)) {
        $py = Join-Path $root '.venv\Scripts\python.exe'
        if (-not (Test-Path -LiteralPath $py)) {
            throw "Project venv missing at $py`nCreate it with: py -3.11 -m venv `".venv`" then pip install -r requirements.txt"
        }
        # Scrub inherited Python env for the child so another app's PYTHONPATH
        # cannot shadow the project venv, and keep the dev endpoint off.
        $saved = @{
            PYTHONPATH = $env:PYTHONPATH
            VIRTUAL_ENV = $env:VIRTUAL_ENV
            PYTHONHOME = $env:PYTHONHOME
            WATCHPARTY_DEV = $env:WATCHPARTY_DEV
        }
        $env:PYTHONPATH = $null
        $env:VIRTUAL_ENV = $null
        $env:PYTHONHOME = $null
        $env:WATCHPARTY_DEV = '0'
        try {
            Start-Process -FilePath $py -ArgumentList 'watchparty.py' `
                -WorkingDirectory $root -WindowStyle Hidden
        } finally {
            $env:PYTHONPATH = $saved.PYTHONPATH
            $env:VIRTUAL_ENV = $saved.VIRTUAL_ENV
            $env:PYTHONHOME = $saved.PYTHONHOME
            $env:WATCHPARTY_DEV = $saved.WATCHPARTY_DEV
        }
        $deadline = (Get-Date).AddSeconds(45)
        $up = $false
        while ((Get-Date) -lt $deadline) {
            if (Test-WatchParty) { $up = $true; break }
            Start-Sleep -Milliseconds 500
        }
        if (-not $up) {
            throw "WatchParty did not become healthy at $healthUrl.`nCheck $root\logs\watchparty.log"
        }
    }

    $url = "http://${urlHost}:${port}/admin?t=" + [uri]::EscapeDataString($auth)

    $profileDir = Join-Path $env:LOCALAPPDATA 'WatchPartyConsole\profile'
    New-Item -ItemType Directory -Force -Path $profileDir | Out-Null

    $candidates = @()
    if ($env:ProgramFiles) { $candidates += (Join-Path $env:ProgramFiles 'Google\Chrome\Application\chrome.exe') }
    if (${env:ProgramFiles(x86)}) { $candidates += (Join-Path ${env:ProgramFiles(x86)} 'Google\Chrome\Application\chrome.exe') }
    if ($env:LOCALAPPDATA) { $candidates += (Join-Path $env:LOCALAPPDATA 'Google\Chrome\Application\chrome.exe') }
    if (${env:ProgramFiles(x86)}) { $candidates += (Join-Path ${env:ProgramFiles(x86)} 'Microsoft\Edge\Application\msedge.exe') }
    if ($env:ProgramFiles) { $candidates += (Join-Path $env:ProgramFiles 'Microsoft\Edge\Application\msedge.exe') }
    $browser = $null
    foreach ($cand in $candidates) {
        if ($cand -and (Test-Path -LiteralPath $cand)) { $browser = $cand; break }
    }

    if ($browser) {
        # --app gives a standalone window with its own taskbar button; the
        # dedicated user-data-dir keeps it separate from normal browsing.
        $arguments = '--app="' + $url + '" --user-data-dir="' + $profileDir + '" ' +
                     '--no-first-run --no-default-browser-check --window-size=1440,1000'
        Start-Process -FilePath $browser -ArgumentList $arguments
    } else {
        Start-Process $url
    }
} catch {
    Show-LauncherError $_.Exception.Message
    exit 1
}
