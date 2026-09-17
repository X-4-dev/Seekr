# ============================================================================
#  Register PnReconnectConsole -- move a disconnected RDP session back to the
#  console so its desktop keeps rendering. Idempotent: safe to re-run.
#  RUN ELEVATED.
# ============================================================================

$ErrorActionPreference = 'Stop'

# ---- settings -------------------------------------------------------------
$dir      = 'C:\Users\Administrator\Desktop\pn-pipeline'
$user     = 'Administrator'          # bare name: query user never prints a domain
$taskName = 'PnReconnectConsole'
# ---------------------------------------------------------------------------

$exe    = [IO.Path]::Combine($env:SystemRoot, 'System32\WindowsPowerShell\v1.0\powershell.exe')
$script = [IO.Path]::Combine($dir, 'Reconnect-PnConsole.ps1')

# ---- preconditions --------------------------------------------------------
$isAdmin = ([Security.Principal.WindowsPrincipal] `
    [Security.Principal.WindowsIdentity]::GetCurrent()
).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) { throw 'Run this elevated: registering a SYSTEM task needs elevation.' }

# The task registers happily against a file that does not exist, then fails silently on
# every disconnect. Check before, not after.
if (-not (Test-Path -LiteralPath $script)) {
    throw "Reconnect-PnConsole.ps1 not found at '$script'. Copy it across and Unblock-File it first."
}
if ((Get-Item -LiteralPath $script).Length -lt 200) {
    throw "'$script' is suspiciously small -- did the copy truncate?"
}

# Mark of the Web on a freshly copied file blocks execution even with the policy set.
Unblock-File -LiteralPath $script -ErrorAction SilentlyContinue

Write-Host "task   : $taskName"
Write-Host "script : $script"
Write-Host "for    : $user"
Write-Host ''

# ---- build ----------------------------------------------------------------
# Single-line, single-quoted: no here-string, so this survives being pasted into a console.
$subscription = '<QueryList><Query Id="0" Path="Microsoft-Windows-TerminalServices-LocalSessionManager/Operational"><Select Path="Microsoft-Windows-TerminalServices-LocalSessionManager/Operational">*[System[EventID=24]]</Select></Query></QueryList>'

$cls = Get-CimClass -ClassName MSFT_TaskEventTrigger -Namespace Root/Microsoft/Windows/TaskScheduler
$trigger = New-CimInstance -CimClass $cls -ClientOnly
$trigger.Enabled      = $true
$trigger.Subscription = $subscription

# Built by concatenation, NOT '...{0}...' + '...' -f $x -- the format operator binds tighter
# than +, so that form leaves a literal {0} in the path and registers without complaint.
$argument = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $script + '" -User ' + $user

$action = New-ScheduledTaskAction -Execute $exe -Argument $argument -WorkingDirectory $dir

# SYSTEM is required, not a convenience: an ordinary administrator cannot reassign a
# session and tscon fails with "Access is denied".
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest

# The battery flags matter on a VM with a virtual battery, or a box with a UPS exposed as an
# HID battery: without them a power blip makes Task Scheduler refuse to start this task.
#
# QUEUE, not IgnoreNew. Each run now waits for the session to settle (see
# Reconnect-PnConsole.ps1) -- 20s, up to 120s while a connection is being set up -- and
# IgnoreNew DISCARDED any event 24 that arrived meanwhile. A real disconnect landing during
# another run's wait would then leave the desktop unrendered until the next disconnect. The
# 5-minute limit still covers the longest wait.
$settings = New-ScheduledTaskSettingsSet `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 5) `
    -MultipleInstances Queue `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -DontStopOnIdleEnd

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings -Force | Out-Null

# ---- verify from what was actually registered -----------------------------
$x = [xml](Export-ScheduledTask -TaskName $taskName)
$pass = 0; $fail = 0
function Check { param([string]$Name, $Got, $Want)
    if ([string]$Got -eq [string]$Want) { $script:pass++; Write-Host ("  [PASS] {0,-22} {1}" -f $Name, $Got) }
    else { $script:fail++; Write-Host ("  [FAIL] {0,-22} '{1}'  want '{2}'" -f $Name, $Got, $Want) }
}

Write-Host 'registered definition:'
Check 'principal'      $x.Task.Principals.Principal.UserId              'S-1-5-18'
Check 'RunLevel'       $x.Task.Principals.Principal.RunLevel            'HighestAvailable'
Check 'ExecutionLimit' $x.Task.Settings.ExecutionTimeLimit              'PT5M'
Check 'MultipleInst'   $x.Task.Settings.MultipleInstancesPolicy         'Queue'
Check 'onBatteries'    $x.Task.Settings.DisallowStartIfOnBatteries      'false'
Check 'stopOnBattery'  $x.Task.Settings.StopIfGoingOnBatteries          'false'
Check 'arguments'      $x.Task.Actions.Exec.Arguments                   $argument
Check 'workingdir'     $x.Task.Actions.Exec.WorkingDirectory            $dir

$sub = [string]$x.Task.Triggers.EventTrigger.Subscription
if ($sub -match 'EventID=24' -and $sub -match 'LocalSessionManager/Operational') {
    $pass++; Write-Host '  [PASS] trigger               event 24, LocalSessionManager/Operational'
} else {
    $fail++; Write-Host "  [FAIL] trigger               '$sub'"
}

# <LogonType> is correctly ABSENT for the well-known SYSTEM SID, and <Enabled> is absent
# from the trigger because true is the default. Neither is a fault.

Write-Host ''
Write-Host "=== $pass passed, $fail failed ==="
if ($fail -gt 0) { Write-Warning 'Do not rely on this task until the failures above are resolved.'; exit 1 }

Write-Host 'Registered. To test:'
Write-Host '  1. RDP in, then close the window with the X (NOT Sign out).'
Write-Host '  2. From another machine, after ~30 seconds (it waits 20s for the session to settle):'
Write-Host "       query session /server:$env:COMPUTERNAME"
Write-Host "     -- '$user' should be back on console, State Active."
Write-Host '  3. Confirm the trigger actually fired, not just that the session looks right:'
Write-Host "       Get-ScheduledTaskInfo -TaskName $taskName | Select-Object LastRunTime, LastTaskResult"
Write-Host '     -- LastTaskResult 0, LastRunTime just after your disconnect.'
Write-Host '  4. RDP in again and STAY connected for a minute: you must not be disconnected.'
$logDir = $dir
try {
    $cfgFile = [IO.Path]::Combine($dir, 'config.psd1')
    if ([IO.File]::Exists($cfgFile)) {
        $cfgRoot = [string](Import-PowerShellDataFile -LiteralPath $cfgFile -ErrorAction Stop)['Root']
        if (-not [string]::IsNullOrWhiteSpace($cfgRoot)) { $logDir = [IO.Path]::Combine($cfgRoot, 'logs') }
    }
}
catch { }   # Reported by the watcher, not by this; the script itself falls back the same way.
Write-Host "     Every decision is logged in $([IO.Path]::Combine($logDir, 'reconnect-console.log')):"
Write-Host "     'reconnected during the wait; left alone' is the race that used to end the connection."
