<#
.SYNOPSIS
    Register the pipeline watcher as an at-logon scheduled task, with the settings an
    unattended long-running watcher actually needs.

.DESCRIPTION
    The obvious `Register-ScheduledTask` one-liner produces a task that looks right and
    fails hours later. Three defaults are wrong for this workload:

      ExecutionTimeLimit      defaults to 3 DAYS. Task Scheduler kills the watcher
                              mid-batch at 72 hours and it reads as a pipeline hang.
                              Set to PT0S -- no limit.
      LogonType               must be Interactive. S4U or Password ("run whether the user
                              is logged on or not") runs the task in session 0, which has
                              no desktop, which is the exact `no foreground window at all`
                              failure step 16 exists to prevent.
      MultipleInstancesPolicy defaults to starting a parallel instance. Start-PnPipeline
                              already holds a Global\PnPipelineWatcher mutex so the second
                              copy would warn and exit, but IgnoreNew stops it starting.

    Priority is also set to 5 (normal). Task Scheduler's default is 7 -- below normal --
    and Platinum Notes is launched as a child of the watcher, so it inherits it. On a
    dedicated box nothing is competing and it makes no measurable difference; normal
    priority simply costs nothing.

    After registering, this prints the fields worth checking back from the registered
    definition, and cross-checks the trigger against the auto-logon configuration --
    a mismatch there means a logged-on console with no watcher on it.

    RUN THIS ELEVATED, AS THE PIPELINE ACCOUNT.

.PARAMETER User
    The account the trigger fires for and the task runs as. Defaults to whoever is running
    this. Must be the account that auto-logs-on, owns the WinSCP saved session and
    installed Platinum Notes.

.PARAMETER DelayMinutes
    How long after logon to start, letting the desktop finish coming up before Platinum
    Notes is launched into it. 0 to start immediately.

.EXAMPLE
    .\Register-PnScheduledTask.ps1 -WhatIf
.EXAMPLE
    .\Register-PnScheduledTask.ps1
.EXAMPLE
    .\Register-PnScheduledTask.ps1 -User 'MYSERVER\pnservice' -DelayMinutes 2
#>
[CmdletBinding(SupportsShouldProcess)]
param(
    [string]$TaskName     = 'PnPipeline',
    [string]$ScriptRoot,
    [string]$User         = [Security.Principal.WindowsIdentity]::GetCurrent().Name,
    [ValidateRange(0, 60)][int]$DelayMinutes = 1,
    [ValidateRange(0, 10)][int]$Priority     = 5
)

$ErrorActionPreference = 'Stop'

# See the note in pn-pipeline.ps1: in an ADVANCED script, $PSScriptRoot is EMPTY while
# param() defaults are evaluated under `powershell.exe -File`. Resolve it here in the
# body instead, so this keeps working if it is ever run from a scheduled task.
if ([string]::IsNullOrWhiteSpace($ScriptRoot)) { $ScriptRoot = $PSScriptRoot }

$isAdmin = ([Security.Principal.WindowsPrincipal] `
    [Security.Principal.WindowsIdentity]::GetCurrent()
).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    # -WhatIf registers nothing, so let it preview the paths from an ordinary prompt.
    if ($WhatIfPreference) {
        Write-Warning 'Not elevated. -WhatIf still previews, but the real run must be elevated.'
    }
    else {
        throw 'Run this elevated: -RunLevel Highest cannot be registered from a non-elevated session.'
    }
}

$entry = [IO.Path]::Combine($ScriptRoot, 'pn-pipeline.ps1')
if (-not (Test-Path -LiteralPath $entry)) {
    throw "pn-pipeline.ps1 not found at '$entry'. Pass -ScriptRoot pointing at the pipeline folder."
}
# Resolve so the task never carries a relative or 8.3 path.
$entry      = (Resolve-Path -LiteralPath $entry).ProviderPath
$ScriptRoot = (Resolve-Path -LiteralPath $ScriptRoot).ProviderPath

$psExe = [IO.Path]::Combine($env:SystemRoot, 'System32\WindowsPowerShell\v1.0\powershell.exe')

# -ExecutionPolicy Bypass is unconditional here: it is harmless when step 1's RemoteSigned
# took, and it is the whole difference when machine policy overrode it.
$argument = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}" run' -f $entry

Write-Host "task      : $TaskName"
Write-Host "runs as   : $User"
Write-Host "command   : $psExe"
Write-Host "arguments : $argument"
Write-Host "workingdir: $ScriptRoot"
Write-Host ''

$action = New-ScheduledTaskAction -Execute $psExe -Argument $argument -WorkingDirectory $ScriptRoot

$trigger = New-ScheduledTaskTrigger -AtLogOn -User $User
if ($DelayMinutes -gt 0) {
    # Not every build exposes Delay on a logon trigger. It is a nicety, not load-bearing,
    # so a failure here warns rather than sinking the registration.
    try { $trigger.Delay = "PT${DelayMinutes}M" }
    catch { Write-Warning "could not set the logon delay on this build: $($_.Exception.Message)" }
}

$principal = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel Highest

$settings = New-ScheduledTaskSettingsSet `
    -ExecutionTimeLimit (New-TimeSpan -Seconds 0) `
    -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -DontStopOnIdleEnd `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 5) `
    -Priority $Priority

if (-not $PSCmdlet.ShouldProcess($TaskName, 'register scheduled task')) { return }

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings -Force | Out-Null

# ---------------------------------------------------------------------------------------
# Verify from what was actually registered, not from what we asked for.
# ---------------------------------------------------------------------------------------
$x = [xml](Export-ScheduledTask -TaskName $TaskName)

# The principal comes back as a SID -- that is normal, and the more robust form.
$regUser = [string]$x.Task.Principals.Principal.UserId
try {
    $regUser = (New-Object Security.Principal.SecurityIdentifier $regUser).Translate(
        [Security.Principal.NTAccount]).Value
} catch { }

$checks = @(
    @{ Name = 'LogonType';       Got = [string]$x.Task.Principals.Principal.LogonType; Want = 'InteractiveToken' }
    @{ Name = 'RunLevel';        Got = [string]$x.Task.Principals.Principal.RunLevel;  Want = 'HighestAvailable' }
    @{ Name = 'ExecutionTimeLimit'; Got = [string]$x.Task.Settings.ExecutionTimeLimit; Want = 'PT0S' }
    @{ Name = 'MultipleInstances';  Got = [string]$x.Task.Settings.MultipleInstancesPolicy; Want = 'IgnoreNew' }
    @{ Name = 'RunOnlyIfIdle';   Got = $(if ($x.Task.Settings.RunOnlyIfIdle) { [string]$x.Task.Settings.RunOnlyIfIdle } else { 'false' }); Want = 'false' }
    @{ Name = 'runs as';         Got = $regUser;                                       Want = $User }
    @{ Name = 'trigger user';    Got = [string]$x.Task.Triggers.LogonTrigger.UserId;   Want = $User }
)

Write-Host 'registered definition:'
$bad = 0
foreach ($c in $checks) {
    $ok = $c.Got -eq $c.Want
    if (-not $ok) { $bad++ }
    Write-Host ("  {0,-19} {1,-22} {2}" -f $c.Name, $c.Got, $(if ($ok) { 'ok' } else { "WANT '$($c.Want)'" }))
}
Write-Host ("  {0,-19} {1}" -f 'logon delay', [string]$x.Task.Triggers.LogonTrigger.Delay)
Write-Host ("  {0,-19} {1}" -f 'state', (Get-ScheduledTask -TaskName $TaskName).State)

# ---------------------------------------------------------------------------------------
# The trigger matches on a NAME. Auto-logon has to produce exactly that name, and the
# machine name is part of it -- renaming the box later silently breaks this.
# ---------------------------------------------------------------------------------------
Write-Host ''
Write-Host '--- auto-logon cross-check ---'
$w = Get-ItemProperty -LiteralPath 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon' -ErrorAction SilentlyContinue
$auto = "$($w.DefaultDomainName)\$($w.DefaultUserName)"
Write-Host "  trigger fires for : $User"
Write-Host "  auto-logon is     : $auto   (AutoAdminLogon '$($w.AutoAdminLogon)')"
if ([string]$w.AutoAdminLogon -ne '1') {
    Write-Warning '  auto-logon is NOT enabled -- nothing will log on, so this task will never fire. See step 16.'
} elseif ($auto -ne $User) {
    Write-Warning "  MISMATCH: the trigger wants '$User' but auto-logon signs in '$auto'. The console will log on with no watcher on it."
}
if ($null -ne $w.DefaultPassword) {
    Write-Warning '  DefaultPassword is set IN CLEAR TEXT. Use Sysinternals Autologon (LSA secret), then delete this value.'
}

$lp = Get-ItemProperty -LiteralPath 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' -ErrorAction SilentlyContinue
if (-not [string]::IsNullOrWhiteSpace([string]$lp.LegalNoticeCaption) -or
    -not [string]::IsNullOrWhiteSpace([string]$lp.LegalNoticeText)) {
    Write-Warning '  A logon banner (LegalNoticeCaption/Text) is set. Auto-logon halts at it and nobody is there to click OK.'
}

Write-Host ''
Write-Host 'Reminders:'
Write-Host '  - An At-logon trigger fires at the NEXT logon. It does not start the watcher now.'
Write-Host '  - The watcher only does work when the enabled flag is set:  .\pn-pipeline.ps1 enable'
Write-Host '  - Renaming this machine breaks the trigger (it matches on name). Re-run this if you do.'
if ($bad -gt 0) { Write-Warning "$bad registered field(s) did not match. Do not reboot until they do." }
