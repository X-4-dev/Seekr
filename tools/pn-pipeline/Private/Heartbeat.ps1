<#
    Proof that the watcher is still moving.

    Everything else in this pipeline recovers now. A crash leaves crash.log and the
    watchdog trigger starts a fresh watcher within RepeatMinutes; a phase fault is logged,
    alerted, retried and bounded. A HANG recovers from nothing at all:
    MultipleInstances=IgnoreNew means the watchdog's tick is discarded while the hung
    process is still alive, so it sits there for ever, silent, and the only way anyone
    finds out is by looking.

    Two hangs turned up in this codebase in a week -- a plain SendMessage and a plain
    ShowWindow into Platinum Notes' UI thread -- and both were bounded only once somebody
    went looking. This exists for the third one, whatever it is.

    The file is written by every long-running loop the watcher has: the top of each tick,
    the transfer pool's drain loop, and Wait-PnOutput while PN masters a batch. So a beat
    that has stopped means the watcher has stopped, not that it is busy.
#>

# Throttle state. The hot loops call this every iteration and must not pay for a file
# write each time; a beat every few seconds is far finer than any threshold that reads it.
$script:PnHeartbeatLast = [datetime]::MinValue
$script:PnHeartbeatEverySeconds = 5

function Get-PnHeartbeatPath {
    param([Parameter(Mandatory)][hashtable]$Config)
    return ([System.IO.Path]::Combine($Config.StateDir, 'heartbeat.json'))
}

function Write-PnHeartbeat {
    <#
        Records that this process is still going round, and what it is doing.

        NEVER throws. It is called from inside transfer loops and from the watcher's tick,
        where a failure to write a diagnostic must not disturb the work being diagnosed.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Activity,
        [switch]$Force
    )

    try {
        $now = Get-Date
        if (-not $Force -and
            ($now - $script:PnHeartbeatLast).TotalSeconds -lt $script:PnHeartbeatEverySeconds) {
            return
        }
        $script:PnHeartbeatLast = $now

        if (-not (Test-Path -LiteralPath $Config.StateDir)) {
            New-Item -ItemType Directory -Path $Config.StateDir -Force | Out-Null
        }
        $body = [PSCustomObject]@{
            Pid        = $PID
            Activity   = $Activity
            UpdatedUtc = $now.ToUniversalTime().ToString('o')
        } | ConvertTo-Json -Depth 3

        # Atomic, like every other state file: `status` reads this from another process.
        Write-PnFileAtomic -Path (Get-PnHeartbeatPath -Config $Config) -Content $body
    }
    catch {
        Write-Verbose "heartbeat write failed: $($_.Exception.Message)"
    }
}

function Read-PnHeartbeat {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    try {
        $raw = Read-PnFileWithRetry -Path (Get-PnHeartbeatPath -Config $Config)
        if ([string]::IsNullOrWhiteSpace($raw)) { return $null }
        return ($raw | ConvertFrom-Json -ErrorAction Stop)
    }
    catch { return $null }
}

function Clear-PnHeartbeat {
    <#
        On a clean exit, so a watcher that STOPPED never reads as one that hung. The
        difference matters: one is a decision somebody made, the other is a fault.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    foreach ($p in @((Get-PnHeartbeatPath -Config $Config), ((Get-PnHeartbeatPath -Config $Config) + '.tmp'))) {
        if (Test-Path -LiteralPath $p) { Remove-Item -LiteralPath $p -Force -ErrorAction SilentlyContinue }   # safety-allow: state file
    }
}

function Get-PnHeartbeatVerdict {
    <#
        Pure: a heartbeat and a clock in, a verdict out.

        ABSENT IS NOT STALE, and that is the important rule here. No heartbeat means an
        older watcher that never wrote one, or one that has not reached its first beat --
        it is ignorance, not evidence, and this verdict can end in killing a process.
        StaleMinutes of 0 disables the judgement entirely.
    #>
    [CmdletBinding()]
    param(
        [AllowNull()][object]$Heartbeat,
        [Parameter(Mandatory)][datetime]$Now,
        [Parameter(Mandatory)][int]$StaleMinutes
    )

    $none = [PSCustomObject]@{ Stale = $false; Age = $null; Pid = 0; Activity = ''; Reason = '' }
    if ($StaleMinutes -le 0)     { return $none }
    if ($null -eq $Heartbeat)    { return $none }

    $age = $null
    try {
        # A UTC 'o' string parses to a LOCAL DateTime holding the right instant, so it has
        # to be converted before subtracting from a UTC one -- the same trap the watch view
        # hit, where skipping it offset every age by the machine's UTC offset.
        $age = ($Now.ToUniversalTime() - ([datetime]$Heartbeat.UpdatedUtc).ToUniversalTime())
    }
    catch { return $none }
    if ($null -eq $age) { return $none }

    $activity = [string]$Heartbeat.Activity
    $stale    = $age.TotalMinutes -ge $StaleMinutes
    $reason   = ''
    if ($stale) {
        $reason = ("stale: no heartbeat for {0:n1} min (threshold {1} min); it was in '{2}'" -f `
                   $age.TotalMinutes, $StaleMinutes, $activity)
    }
    return [PSCustomObject]@{
        Stale    = $stale
        Age      = $age
        Pid      = [int]$Heartbeat.Pid
        Activity = $activity
        Reason   = $reason
    }
}

function Test-PnWatcherProcessShape {
    <#
        Is this pid actually one of our watchers? A pid alone is not enough to kill on:
        pids are reused, and the heartbeat may name a process that died and whose number
        has since been handed to something else entirely.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][int]$ProcessId)

    try {
        # -OperationTimeoutSec, because this whole session has been about calls that block
        # for ever, and it would be poor form for the hang detector to contain one. WMI can
        # wedge; a check that cannot answer must answer "no" rather than wait.
        $p = Get-CimInstance Win32_Process -Filter "ProcessId=$ProcessId" `
                             -OperationTimeoutSec 15 -ErrorAction Stop
        if ($null -eq $p) { return $false }
        if ([string]$p.Name -notmatch '^(powershell|pwsh)\.exe$') { return $false }
        return ([string]$p.CommandLine -match 'pn-pipeline\.ps1|Start-PnPipeline')
    }
    catch { return $false }
}

function Test-PnWatcherTakeover {
    <#
        Should this process kill the one holding the mutex and take over?

        Only when ALL of it lines up: a staleness check that is switched on, a heartbeat
        that exists, a beat older than the threshold, a holder that is not us, and a pid
        that still looks like a watcher. Anything short of that stands aside -- the cost of
        standing aside wrongly is a watcher that stays down until somebody looks, and the
        cost of killing wrongly is killing somebody else's process.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][datetime]$Now,
        # Injected so the decision is testable without starting a real watcher.
        [scriptblock]$IsWatcher
    )

    # There is deliberately no -HolderPid. The mutex tells you it is held, not by whom, and
    # the only pid this may act on is the one in the HEARTBEAT -- the file that also carries
    # the evidence of being stale. Taking a pid from the caller would let those two disagree,
    # and the disagreement would be resolved by killing something.
    $no = { param($why) [PSCustomObject]@{ Takeover = $false; Pid = 0; Reason = $why } }

    $stale = [int]$Config['HeartbeatStaleMinutes']
    if ($stale -le 0) { return (& $no 'staleness checking is disabled') }

    $v = Get-PnHeartbeatVerdict -Heartbeat (Read-PnHeartbeat -Config $Config) -Now $Now -StaleMinutes $stale
    if (-not $v.Stale) { return (& $no 'the holder is still beating') }
    if ($v.Pid -le 0)  { return (& $no 'the heartbeat names no process') }
    if ($v.Pid -eq $PID) { return (& $no 'the heartbeat is our own') }

    if (-not $IsWatcher) { $IsWatcher = { param($id) Test-PnWatcherProcessShape -ProcessId $id } }
    if (-not (& $IsWatcher $v.Pid)) {
        return (& $no "pid $($v.Pid) is not a watcher, or is no longer running")
    }

    # A SECOND, INDEPENDENT SIGNAL before killing anything, and it exists because of the
    # costliest way this can be wrong.
    #
    # The heartbeat is written by code; a bug in that code -- one was found and fixed on
    # 2026-08-26, a closure that could not see the module's own private Write-PnHeartbeat
    # and failed silently -- makes a working watcher look dead. During `process` that
    # working watcher is Platinum Notes mastering a batch for hours, and killing it costs
    # all of it.
    #
    # Mastered output landing under PnOutputDir is produced by PN itself, not by us, so it
    # cannot be faked by a bug in our reporting. Get-PnLivenessVerdict already trusts it
    # for exactly this reason: it judges the process phase on output files rather than on
    # anything the watcher writes down. If output has appeared inside the staleness window,
    # something is very much alive -- stand aside, whatever the heartbeat says.
    $outDir = [string]$Config['PnOutputDir']
    if (-not [string]::IsNullOrWhiteSpace($outDir)) {
        try {
            $newest = @(Get-ChildItem -LiteralPath $outDir -File -Recurse -Filter '*_pn.*' `
                                      -ErrorAction SilentlyContinue |
                        Sort-Object LastWriteTime -Descending | Select-Object -First 1)
            if ($newest.Count -gt 0) {
                $outAge = $Now - $newest[0].LastWriteTime
                if ($outAge.TotalMinutes -lt $stale) {
                    # One -f over one string. Written as "a" + "b" -f $x it silently binds
                    # the format operator to "b" alone -- it binds tighter than + -- and the
                    # placeholder in "a" reaches the operator's eyes as literal {0:n1}.
                    return (& $no ('Platinum Notes produced output {0:n1} min ago, so the watcher is working despite a stale heartbeat' -f $outAge.TotalMinutes))
                }
            }
        }
        catch { }   # Unreadable output tells us nothing either way; fall through to the beat.
    }

    return [PSCustomObject]@{ Takeover = $true; Pid = $v.Pid; Reason = $v.Reason }
}
