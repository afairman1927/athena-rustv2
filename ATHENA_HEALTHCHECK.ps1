<#
.SYNOPSIS
    Athena Health Check + Auto-Heal
    Checks every core Athena service, diagnoses failures, and attempts restarts
    in dependency order.

.USAGE
    Right-click → "Run with PowerShell"   (quick check)
    powershell -ExecutionPolicy Bypass -File ATHENA_HEALTHCHECK.ps1          (same)
    powershell -ExecutionPolicy Bypass -File ATHENA_HEALTHCHECK.ps1 -NoHeal  (check only, no restarts)
    powershell -ExecutionPolicy Bypass -File ATHENA_HEALTHCHECK.ps1 -Verbose (extra detail)

.NOTES
    Restart order (dependency-aware):
      1. IB Gateway  (manual — credentials required)
      2. Intl Regime Tracker
      3. VIX Brain
      4. Session Reporter
      5. Athena Sniper
      6. Watchdog
      7. Live API
      8. Brain Dashboard   (operator UI only — skipped in headless heal)
#>

param(
    [switch]$NoHeal,    # Skip all restart attempts; report only
    [switch]$Verbose    # Extra log detail
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "SilentlyContinue"

# ============================================================
#  PATHS
# ============================================================
$ROOT      = "C:\Users\afair\THE PUB\RUSTv1\athena_protocol\RUSTv2"
$BRAIN_DIR = "$ROOT\brain"
$SNIPER    = "$ROOT\sniper\target\release\athena_sniper.exe"
$LOGFILE   = "$ROOT\School\athena_health.log"

# ============================================================
#  HELPERS
# ============================================================
function Log($msg) {
    $ts  = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    $line = "[$ts] $msg"
    Add-Content -Path $LOGFILE -Value $line -Encoding UTF8 -ErrorAction SilentlyContinue
    if ($Verbose) { Write-Host $line -ForegroundColor DarkGray }
}

function OK($label) {
    Write-Host ("  [OK]  " + $label) -ForegroundColor Green
    Log "OK   $label"
}

function WARN($label, $detail = "") {
    Write-Host ("  [!!]  " + $label) -ForegroundColor Yellow
    if ($detail) { Write-Host ("        $detail") -ForegroundColor DarkYellow }
    Log "WARN $label  $detail"
}

function FAIL($label, $detail = "") {
    Write-Host ("  [XX]  " + $label) -ForegroundColor Red
    if ($detail) { Write-Host ("        $detail") -ForegroundColor DarkRed }
    Log "FAIL $label  $detail"
}

function INFO($msg) {
    Write-Host ("        " + $msg) -ForegroundColor DarkCyan
    Log "INFO $msg"
}

function Section($title) {
    Write-Host ""
    Write-Host "  --- $title ---" -ForegroundColor Cyan
    Log "---- $title ----"
}

# Returns true if any running process CommandLine matches the pattern
function ProcRunning([string]$pattern) {
    $procs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
             Where-Object { $_.CommandLine -match $pattern }
    return ($null -ne $procs -and @($procs).Count -gt 0)
}

# Returns most-recent matching process object (or $null)
function GetProc([string]$pattern) {
    return Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
           Where-Object { $_.CommandLine -match $pattern } |
           Select-Object -First 1
}

# Returns true if port is LISTENING locally
function PortListening([int]$port) {
    $conn = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
    return ($null -ne $conn -and @($conn).Count -gt 0)
}

# Returns how many seconds ago a file was last written (-1 if not found)
function FileAgeSec([string]$path) {
    if (-not (Test-Path $path)) { return -1 }
    return [int](New-TimeSpan -Start (Get-Item $path).LastWriteTime -End (Get-Date)).TotalSeconds
}

# ============================================================
#  BRAIN ALIVE CHECK
#  pythonw launches show blank CommandLine in WMI — detect by:
#    (a) any pythonw process exists, AND
#    (b) _vix_brain.log was written within the last 10 minutes
# ============================================================
function BrainAlive {
    $hasPythonW = $null -ne (Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
                              Where-Object { $_.Name -match 'pythonw' } |
                              Where-Object { $_.CommandLine -eq "" -or $_.CommandLine -match 'vix_mean_revert' } |
                              Select-Object -First 1)
    $logAge = FileAgeSec "$ROOT\_vix_brain.log"
    # Consider alive if log updated within 10 min AND a pythonw process exists
    return ($hasPythonW -and $logAge -ge 0 -and $logAge -lt 600)
}

# ============================================================
#  HEADER
# ============================================================
$timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
Write-Host ""
Write-Host "  ============================================================" -ForegroundColor White
Write-Host "   ATHENA HEALTH CHECK + AUTO-HEAL       $timestamp" -ForegroundColor White
Write-Host "   Root: $ROOT" -ForegroundColor DarkGray
if ($NoHeal) { Write-Host "   Mode: CHECK ONLY (no restarts)" -ForegroundColor Yellow }
else         { Write-Host "   Mode: CHECK + AUTO-HEAL" -ForegroundColor Green }
Write-Host "  ============================================================" -ForegroundColor White

Log "=========================================="
Log "Athena Health Check started   NoHeal=$NoHeal"
Log "Root: $ROOT"

$issues   = [System.Collections.Generic.List[string]]::new()
$healed   = [System.Collections.Generic.List[string]]::new()
$ibGwUp   = $false   # Gate: don't restart IB-dependent services if gateway is down

# ============================================================
#  1. IB GATEWAY
# ============================================================
Section "IB GATEWAY"

$ibGwUp = PortListening 4002
if ($ibGwUp) {
    # Also verify there's a Java process behind it
    $javaProc = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
                Where-Object { $_.Name -match '^java' } |
                Select-Object -First 1
    if ($javaProc) {
        OK "IB Gateway  (Java PID $($javaProc.ProcessId), port 4002 LISTENING)"
    } else {
        WARN "Port 4002 is LISTENING but no Java process found — Gateway may be in odd state"
        $issues.Add("IB Gateway: port up but no Java process")
    }
} else {
    FAIL "IB Gateway  (port 4002 NOT listening)"
    INFO "Cannot auto-restart Gateway — credentials required."
    INFO "To restart: run  C:\IBC\athena_gateway_cycle.bat  or launch IB Gateway manually."
    $issues.Add("IB Gateway DOWN — start it manually before running this script again")
}

# ============================================================
#  2. INTERNATIONAL REGIME TRACKER
# ============================================================
Section "INTL REGIME TRACKER"

if (ProcRunning "international_regime_tracker") {
    $p = GetProc "international_regime_tracker"
    OK "international_regime_tracker.py  (PID $($p.ProcessId))"
} else {
    FAIL "international_regime_tracker.py  NOT running"
    $issues.Add("Intl Regime Tracker not running")
    if (-not $NoHeal) {
        if (-not $ibGwUp) {
            WARN "Skipping restart — IB Gateway is down (tracker needs it)"
        } else {
            INFO "Restarting tracker..."
            Start-Process -FilePath "python" `
                -ArgumentList "-X","utf8","international_regime_tracker.py" `
                -WorkingDirectory $BRAIN_DIR `
                -WindowStyle Hidden `
                -RedirectStandardOutput "$ROOT\_intl_tracker.log" `
                -RedirectStandardError  "$ROOT\_intl_tracker.err"
            Start-Sleep -Seconds 4
            if (ProcRunning "international_regime_tracker") {
                OK "Tracker restarted successfully"
                $healed.Add("Intl Regime Tracker")
            } else {
                FAIL "Tracker restart failed — check $ROOT\_intl_tracker.err"
            }
        }
    }
}

# ============================================================
#  3. VIX BRAIN (pythonw — hidden background process)
# ============================================================
Section "VIX BRAIN"

$brainLogAge = FileAgeSec "$ROOT\_vix_brain.log"
$brainAlive  = BrainAlive

if ($brainAlive) {
    $ageStr = if ($brainLogAge -lt 60) { "${brainLogAge}s ago" } else { "$([int]($brainLogAge/60))m ago" }
    OK "vix_mean_revert_brain.py  (log updated $ageStr)"
    if ($Verbose -and (Test-Path "$ROOT\_vix_brain.log")) {
        INFO "Brain log tail:"
        Get-Content "$ROOT\_vix_brain.log" -Tail 4 | ForEach-Object { INFO $_ }
    }
} else {
    if ($brainLogAge -eq -1) {
        FAIL "vix_mean_revert_brain.py  NOT running  (no log file found)"
    } elseif ($brainLogAge -ge 600) {
        $ageMin = [int]($brainLogAge / 60)
        FAIL "vix_mean_revert_brain.py  STALE  (log last updated ${ageMin}m ago — brain may have crashed)"
    } else {
        FAIL "vix_mean_revert_brain.py  NOT running  (no pythonw process found)"
    }
    $issues.Add("VIX Brain not running or stale")

    if (-not $NoHeal) {
        if (-not $ibGwUp) {
            WARN "Skipping restart — IB Gateway is down (brain needs it)"
        } else {
            INFO "Restarting brain (hidden pythonw)..."
            # Kill any stale pythonw first
            Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
                Where-Object { $_.Name -match 'pythonw' -and ($_.CommandLine -eq "" -or $_.CommandLine -match 'vix_mean_revert') } |
                ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
            Start-Sleep -Seconds 2

            Start-Process -FilePath "pythonw" `
                -ArgumentList "-X","utf8","brain\vix_mean_revert_brain.py" `
                -WorkingDirectory $ROOT `
                -WindowStyle Hidden `
                -RedirectStandardOutput "$ROOT\_vix_brain.log" `
                -RedirectStandardError  "$ROOT\_vix_brain.err"
            Start-Sleep -Seconds 6

            # Re-check: pythonw process + log updated
            if (BrainAlive) {
                OK "Brain restarted successfully"
                $healed.Add("VIX Brain")
            } else {
                FAIL "Brain restart failed — check $ROOT\_vix_brain.err"
                INFO "Last error lines:"
                if (Test-Path "$ROOT\_vix_brain.err") {
                    Get-Content "$ROOT\_vix_brain.err" -Tail 5 | ForEach-Object { INFO $_ }
                }
            }
        }
    }
}

# ============================================================
#  4. SESSION REPORTER
# ============================================================
Section "SESSION REPORTER"

# session_reporter also runs as pythonw — detect by log freshness (it writes hourly at session close)
# or by checking _session_reporter.log existence + pythonw sibling
$srLogAge = FileAgeSec "$ROOT\_session_reporter.log"
$srRunning = ($null -ne (Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -match 'pythonw' -and $_.CommandLine -match 'session_reporter' } |
    Select-Object -First 1))

# Also count pythonw processes: if >1 besides brain, reporter may be hiding
$pythonwCount = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -match 'pythonw' }).Count

if ($srRunning) {
    OK "session_reporter.py  (running)"
} elseif ($srLogAge -ge 0 -and $srLogAge -lt 7200) {
    # Log exists and was written within 2 hours — likely running (logs infrequently)
    $ageMin = [int]($srLogAge / 60)
    OK "session_reporter.py  (log from ${ageMin}m ago — likely running)"
} else {
    if ($srLogAge -eq -1) {
        WARN "session_reporter.py  NOT running  (never started this session)"
    } else {
        WARN "session_reporter.py  log stale ($([int]($srLogAge/60))m ago)"
    }
    $issues.Add("Session Reporter not running")

    if (-not $NoHeal) {
        INFO "Starting session_reporter.py (hidden pythonw)..."
        Start-Process -FilePath "pythonw" `
            -ArgumentList "-X","utf8","brain\session_reporter.py" `
            -WorkingDirectory $ROOT `
            -WindowStyle Hidden `
            -RedirectStandardOutput "$ROOT\_session_reporter.log" `
            -RedirectStandardError  "$ROOT\_session_reporter.err"
        Start-Sleep -Seconds 3
        # session_reporter logs infrequently so just check process exists
        $srNow = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -match 'pythonw' }).Count
        if ($srNow -gt $pythonwCount) {
            OK "session_reporter started"
            $healed.Add("Session Reporter")
        } else {
            # It may have started and logged nothing yet — check err
            if ((Test-Path "$ROOT\_session_reporter.err") -and (Get-Item "$ROOT\_session_reporter.err").Length -gt 0) {
                FAIL "session_reporter failed to start — check $ROOT\_session_reporter.err"
            } else {
                OK "session_reporter started (no immediate errors)"
                $healed.Add("Session Reporter")
            }
        }
    }
}

# ============================================================
#  5. ATHENA SNIPER (Rust)
# ============================================================
Section "ATHENA SNIPER (Rust)"

if (ProcRunning "athena_sniper") {
    $p = GetProc "athena_sniper"
    OK "athena_sniper.exe  (PID $($p.ProcessId))"
    # Verify it's connected to IB Gateway via established TCP
    $conn = Get-NetTCPConnection -RemotePort 4002 -State Established -ErrorAction SilentlyContinue |
            Where-Object { $_.OwningProcess -eq $p.ProcessId }
    if ($conn) { INFO "TCP ESTABLISHED to IB Gateway on port 4002" }
    else        { WARN "Sniper running but no ESTABLISHED connection to port 4002 — may be reconnecting" }
} else {
    FAIL "athena_sniper.exe  NOT running"
    $issues.Add("Athena Sniper not running")

    if (-not $NoHeal) {
        if (-not $ibGwUp) {
            WARN "Skipping restart — IB Gateway is down (sniper needs it)"
        } elseif (-not (Test-Path $SNIPER)) {
            FAIL "Release binary not found: $SNIPER"
            INFO "Run 'cargo build --release' inside $ROOT\sniper\ first."
        } else {
            INFO "Restarting sniper..."
            Start-Process -FilePath $SNIPER `
                -WorkingDirectory $ROOT `
                -WindowStyle Hidden `
                -RedirectStandardOutput "$ROOT\_sniper.log" `
                -RedirectStandardError  "$ROOT\_sniper.err" `
                -Environment @{
                    IB_GATEWAY_HOST = "127.0.0.1"
                    IB_GATEWAY_PORT = "4002"
                    BROKER          = "IBKR"
                }
            Start-Sleep -Seconds 5
            if (ProcRunning "athena_sniper") {
                OK "Sniper restarted"
                $healed.Add("Athena Sniper")
            } else {
                FAIL "Sniper restart failed — check $ROOT\_sniper.err"
            }
        }
    }
}

# ============================================================
#  6. WATCHDOG
# ============================================================
Section "WATCHDOG"

if (ProcRunning "watchdog\.py") {
    $p = GetProc "watchdog\.py"
    OK "watchdog.py  (PID $($p.ProcessId))"
} else {
    FAIL "watchdog.py  NOT running"
    $issues.Add("Watchdog not running")

    if (-not $NoHeal) {
        INFO "Restarting watchdog..."
        Start-Process -FilePath "python" `
            -ArgumentList "-X","utf8","-u","watchdog.py" `
            -WorkingDirectory $BRAIN_DIR `
            -WindowStyle Hidden `
            -RedirectStandardOutput "$ROOT\_watchdog.log" `
            -RedirectStandardError  "$ROOT\_watchdog.err"
        Start-Sleep -Seconds 4
        if (ProcRunning "watchdog\.py") {
            OK "Watchdog restarted"
            $healed.Add("Watchdog")
        } else {
            FAIL "Watchdog restart failed — check $ROOT\_watchdog.err"
        }
    }
}

# ============================================================
#  7. LIVE API (uvicorn port 8001)
# ============================================================
Section "LIVE API"

if (PortListening 8001) {
    $p = GetProc "uvicorn"
    if ($p) { OK "live_api (uvicorn)  (PID $($p.ProcessId), port 8001)" }
    else     { OK "live_api (port 8001 LISTENING)" }
} else {
    FAIL "live_api  NOT running  (port 8001 not listening)"
    $issues.Add("Live API (uvicorn) not running")

    if (-not $NoHeal) {
        INFO "Restarting live_api..."
        Start-Process -FilePath "python" `
            -ArgumentList "-m","uvicorn","api.live_api:app","--host","0.0.0.0","--port","8001","--reload" `
            -WorkingDirectory $ROOT `
            -WindowStyle Hidden `
            -RedirectStandardOutput "$ROOT\_live_api.log" `
            -RedirectStandardError  "$ROOT\_live_api.err"
        Start-Sleep -Seconds 6
        if (PortListening 8001) {
            OK "Live API restarted"
            $healed.Add("Live API")
        } else {
            FAIL "Live API restart failed — check $ROOT\_live_api.err"
        }
    }
}

# ============================================================
#  8. BRAIN DASHBOARD (UI — informational only)
# ============================================================
Section "BRAIN DASHBOARD (operator UI)"

if (ProcRunning "brain_dashboard") {
    $p = GetProc "brain_dashboard"
    OK "brain_dashboard.py  (PID $($p.ProcessId))"
} else {
    WARN "brain_dashboard.py  not running  (optional — operator UI only)"
    INFO "To launch: run START_DASHBOARD_TUI.bat"
}

# ============================================================
#  9. WINDOWS SCHEDULED TASKS (sanity check)
# ============================================================
Section "SCHEDULED TASKS"

$expectedTasks = @(
    @{ Name="Athena Day Brain";         RequiredState="Ready" }
    @{ Name="Athena Day Hist Refresh";  RequiredState="Ready" }
    @{ Name="Athena Day Killer";        RequiredState="Ready" }
    @{ Name="Athena Gateway Restart";   RequiredState="Ready" }   # or Running
    @{ Name="Athena Intl Tracker";      RequiredState="Ready" }
    @{ Name="Athena Sniper";            RequiredState="Ready" }
    @{ Name="Athena Watchdog";          RequiredState="Ready" }
    @{ Name="Athena Watchdog v2";       RequiredState="Ready" }
)

$allTasks = Get-ScheduledTask -ErrorAction SilentlyContinue
foreach ($t in $expectedTasks) {
    $task = $allTasks | Where-Object { $_.TaskName -eq $t.Name } | Select-Object -First 1
    if (-not $task) {
        FAIL "Task '$($t.Name)' NOT FOUND in Task Scheduler"
        $issues.Add("Scheduled task missing: $($t.Name)")
    } elseif ($task.State -eq "Disabled") {
        WARN "Task '$($t.Name)' is DISABLED"
        $issues.Add("Scheduled task disabled: $($t.Name)")
    } elseif ($task.State -eq "Ready" -or $task.State -eq "Running") {
        OK "Task '$($t.Name)'  [$($task.State)]"
    } else {
        WARN "Task '$($t.Name)'  [unexpected state: $($task.State)]"
    }
}

# Overnight tasks — just report, don't flag as errors during the day
$overnightTasks = @("Athena Overnight Brain","Athena Night Hist Refresh","Athena Overnight Killer","VIXBotScheduler_9AM")
foreach ($name in $overnightTasks) {
    $task = $allTasks | Where-Object { $_.TaskName -eq $name } | Select-Object -First 1
    if ($task) {
        INFO "Overnight task '$name':  [$($task.State)]  (disabled during day = normal)"
    }
}

# ============================================================
#  SUMMARY
# ============================================================
Write-Host ""
Write-Host "  ============================================================" -ForegroundColor White
Write-Host "   SUMMARY" -ForegroundColor White
Write-Host "  ============================================================" -ForegroundColor White

if ($issues.Count -eq 0) {
    Write-Host "  All services healthy. No issues found." -ForegroundColor Green
    Log "RESULT: ALL HEALTHY"
} else {
    Write-Host ""
    Write-Host "  Issues found ($($issues.Count)):" -ForegroundColor Red
    foreach ($i in $issues) {
        Write-Host ("    - " + $i) -ForegroundColor Red
        Log "ISSUE: $i"
    }
}

if ($healed.Count -gt 0) {
    Write-Host ""
    Write-Host "  Auto-healed ($($healed.Count)):" -ForegroundColor Green
    foreach ($h in $healed) {
        Write-Host ("    + " + $h) -ForegroundColor Green
        Log "HEALED: $h"
    }
}

Write-Host ""
Write-Host "  Log: $LOGFILE" -ForegroundColor DarkGray
Write-Host ""

Log "Health check complete. Issues=$($issues.Count) Healed=$($healed.Count)"
Log "=========================================="

# Exit with non-zero if unresolved issues remain
$unresolvedCount = $issues.Count - $healed.Count
exit [Math]::Max(0, $unresolvedCount)
