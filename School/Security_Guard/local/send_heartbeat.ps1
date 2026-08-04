<#
.SYNOPSIS
    Athena Security_Guard heartbeat sender.

.DESCRIPTION
    Runs LOCALLY on TheNewBeast. Checks that the Athena stack is alive,
    restarts anything that is down, then HMAC-signs a status payload and
    POSTs it to the Security_Guard Notion Worker webhook.

    RUNS STANDALONE. Notion is optional and not required. With no env vars
    set, this checks the stack, restarts what is down, and writes
    security_guard.log - which is the whole job. The Notion POST is a
    reporting nicety on top, and it costs money (Business plan + paid
    credits per run from 2026-10-15). Skip it unless you want the dashboard.

    Register it with Task Scheduler and it is your watchdog, full stop.

.SETUP  (OPTIONAL - only if you want Notion reporting)
    1. Deploy the worker:   ntn workers deploy --name Security_Guard
    2. Get the webhook URL: ntn workers webhooks list
    3. Set both env vars ONCE, machine-wide (run as Administrator):

       [Environment]::SetEnvironmentVariable(
           'ATHENA_GUARD_URL', '<paste webhook URL>', 'Machine')
       [Environment]::SetEnvironmentVariable(
           'ATHENA_WEBHOOK_SECRET', '<a long random string>', 'Machine')

    4. Push the SAME secret to the worker so signatures match:
       ntn workers env set ATHENA_WEBHOOK_SECRET=<same long random string>

.NOTES
    Never hardcode the secret in this file - it lives in the repo.
#>

[CmdletBinding()]
param(
    # -NoRestart reports only, never restarts. Use this for your first run.
    [switch]$NoRestart
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# --- What we watch -----------------------------------------------------------
# ProcessName is matched against Get-Process. Launcher is the .bat that starts
# it. Adjust these to match your stack - these are the School\ launchers.

$SchoolDir = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)

$Components = @(
    [pscustomobject]@{
        Key         = 'sniperUp'
        Name        = 'sniper'
        ProcessName = 'sniper'
        Launcher    = Join-Path $SchoolDir 'autopilot_sniper.bat'
    }
    [pscustomobject]@{
        Key         = 'brainUp'
        Name        = 'brain'
        ProcessName = 'python'
        Launcher    = Join-Path $SchoolDir 'autopilot_day_brain.bat'
    }
    [pscustomobject]@{
        Key         = 'gatewayUp'
        Name        = 'gateway'
        ProcessName = 'javaw'
        Launcher    = $null   # IB Gateway: report only, do not auto-launch
    }
)

$LogFile = Join-Path $PSScriptRoot 'security_guard.log'

function Write-Log {
    param([string]$Message)
    $line = "{0}  {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    Add-Content -LiteralPath $LogFile -Value $line
    Write-Host $line
}

# --- 1. Check what is alive, restart what is not -----------------------------

$status   = @{}
$restarts = @()

foreach ($c in $Components) {
    $proc = Get-Process -Name $c.ProcessName -ErrorAction SilentlyContinue
    $alive = [bool]$proc

    if (-not $alive) {
        Write-Log "DOWN: $($c.Name)"

        if (-not $NoRestart -and $c.Launcher -and (Test-Path -LiteralPath $c.Launcher)) {
            try {
                Start-Process -FilePath $c.Launcher -WindowStyle Hidden
                $restarts += $c.Name
                Write-Log "  -> restarted via $(Split-Path -Leaf $c.Launcher)"
                Start-Sleep -Seconds 5
                $alive = [bool](Get-Process -Name $c.ProcessName -ErrorAction SilentlyContinue)
            }
            catch {
                Write-Log "  -> RESTART FAILED: $($_.Exception.Message)"
            }
        }
    }

    $status[$c.Key] = $alive
}

# --- 2. Build the payload ----------------------------------------------------

$reportPath = Join-Path $SchoolDir 'guard_reports\backtests.json'
$lastBacktest = $null
if (Test-Path -LiteralPath $reportPath) {
    $runs = Get-Content -LiteralPath $reportPath -Raw | ConvertFrom-Json
    if ($runs) {
        $lastBacktest = ($runs | Sort-Object date -Descending | Select-Object -First 1).date
    }
}

$payload = [ordered]@{
    host         = $env:COMPUTERNAME
    timestamp    = (Get-Date).ToUniversalTime().ToString('o')
    sniperUp     = $status['sniperUp']
    brainUp      = $status['brainUp']
    gatewayUp    = $status['gatewayUp']
    restarts     = $restarts
    lastBacktest = $lastBacktest
}

# -Compress matters: the worker verifies the HMAC over these exact bytes.
$body = $payload | ConvertTo-Json -Compress -Depth 5

# --- 3. Sign it --------------------------------------------------------------

$secret = $env:ATHENA_WEBHOOK_SECRET
$url    = $env:ATHENA_GUARD_URL

# Reporting to Notion is OPTIONAL and costs money (Workers need a Business
# plan, and paid credits per run from 2026-10-15). If the env vars are not
# set, we have already done the part that matters - checked the stack,
# restarted what was down, and written the log. Stop here, successfully.
if (-not $secret -or -not $url) {
    $down = @($Components | Where-Object { -not $status[$_.Key] } | ForEach-Object { $_.Name })
    if ($down.Count -gt 0) {
        Write-Log "local-only mode - STILL DOWN: $($down -join ', ')"
    } else {
        Write-Log 'local-only mode - all green'
    }
    exit 0
}

$hmac      = [System.Security.Cryptography.HMACSHA256]::new([Text.Encoding]::UTF8.GetBytes($secret))
$hashBytes = $hmac.ComputeHash([Text.Encoding]::UTF8.GetBytes($body))
$signature = 'sha256=' + (($hashBytes | ForEach-Object { $_.ToString('x2') }) -join '')
$hmac.Dispose()

# --- 4. Ship it --------------------------------------------------------------

try {
    Invoke-RestMethod -Uri $url -Method Post -Body $body -ContentType 'application/json' `
        -Headers @{ 'x-athena-signature' = $signature } | Out-Null

    $down = @($Components | Where-Object { -not $status[$_.Key] } | ForEach-Object { $_.Name })
    if ($down.Count -gt 0) {
        Write-Log "heartbeat sent - DOWN: $($down -join ', ')"
    } else {
        Write-Log 'heartbeat sent - all green'
    }
}
catch {
    Write-Log "heartbeat FAILED to send: $($_.Exception.Message)"
    exit 1
}
