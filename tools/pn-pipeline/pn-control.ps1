<#
.SYNOPSIS
    Start or stop the pipeline cleanly -- the watcher PROCESS and the enabled flag
    together, which `pn-pipeline.ps1 enable`/`disable` do not do.

.DESCRIPTION
    `enable` and `disable` only write a flag file. Neither starts nor stops the watcher
    process, and `status` reports nothing about whether one is alive -- so `Enabled True`
    with a dead watcher looks exactly like a healthy idle pipeline. This wraps both halves.

    start   Make sure a watcher is running (starting the scheduled task if not), then
            enable. `enable` also clears any stale drain flag. A SPENT batch budget is
            cleared, so a plain start after "run N batches" runs without a limit; a budget
            with batches left is kept. -Batches N sets a new budget instead.

    stop    Request a stop, of which there are THREE, in order of how much work they let
            finish:

              stop           finish the BATCH in flight -- every remaining phase, including
                             the ship -- and stop before assembling another. Hours, if
                             Platinum Notes has just started mastering. The default since
                             2.44.0.
              stop -Phase    stop when the current PHASE returns, holding the batch there;
                             it resumes at that phase on the next start. This is what a
                             plain `stop` did before 2.44.0. -Stage means the same thing.
              stop -Now      kill the watcher. Immediate, and it can leave Platinum Notes
                             mid-batch.

            The first two wait for the watcher to exit by default and -NoWait returns at
            once; neither is a timeout on the stop itself. With no watcher running, stop
            only disables the pipeline.

    status  Everything `pn-pipeline.ps1 status` reports, plus whether a watcher is
            actually running, its heartbeat, what the scheduled task thinks, the batch's
            progress, the newest log lines and a one-line verdict.

    watch   A live view of the batch, redrawn every -RefreshSeconds. It only reads, so
            Ctrl+C stops the watching and never the pipeline.

    budget  Show or change the BATCH BUDGET: how many more batches the watcher assembles
            before it stops on its own. With no budget it runs until stopped. The budget is
            consulted only BETWEEN batches, so a batch in flight always finishes. Only a
            batch that reaches 'done' spends it; idle polls, retries and abandoned batches
            do not.

    ONE INTERACTION MATTERS MORE THAN ANY OTHER, and it is why this script exists:

        DISABLED + DRAIN = THE WATCHER NEVER EXITS.

    The loop tests the enabled flag at the top of a tick and `continue`s when it is unset,
    so a disabled watcher never reaches the drain check below it and sleeps forever. A
    drain therefore only completes while the pipeline is ENABLED. `stop` refuses to
    pretend otherwise and tells you to use -Now.

.PARAMETER Action
    What to do: start, stop, status, watch or budget (first positional argument).

.PARAMETER Now
    stop only. Kill the watcher instead of draining: disable first (so a restart does not
    pick work straight back up), then stop the scheduled task. Nothing permanent is lost --
    the manifest resumes at the last completed phase -- but it can leave Platinum Notes
    mid-batch with files in the staging trees, which the next Stage quarantines as orphaned
    output. Prefer a plain `stop`.

.PARAMETER Phase
    stop only. Stop when the current PHASE returns instead of at the end of the batch,
    holding the batch where it is; it resumes at that phase on the next start. This is what
    a plain `stop` did before 2.44.0, and it is the stop to use when you need the box back
    without killing Platinum Notes mid-master. -Stage is an alias for it.

    It is not a timeout either: if the current phase is 'process', Platinum Notes is
    mastering and a phase stop still waits for that to finish. Only -Now is immediate.

.PARAMETER NoWait
    stop only. Request the stop and return immediately, instead of waiting for the
    watcher to exit. The stop still happens; you just are not told when it finishes.

.PARAMETER Wait
    Accepted and ignored: waiting is the default. Kept so existing notes and scripts
    do not break. Passed together with -NoWait, -NoWait wins.

.PARAMETER TimeoutMinutes
    stop only. How long to wait for the watcher to exit, up to 10080 (7 days). Omitted or 0,
    the default comes from config.psd1 and depends on which stop was asked for, because they
    are waits for very different things:

      stop           PnBatchCeilingHours (12 h), the pipeline's own bound on a batch.
      stop -Phase    DrainWaitMinutes (60), sized for one phase returning.

    It bounds only how long this command WATCHES. It is not a timeout on the stop: when it
    expires nothing is cancelled, the flag stays set, and the watcher still stops where the
    stop said it would.

.PARAMETER Batches
    budget: set the budget to N more batches, counted from now. start: the same, then start --
    so `start -Batches 1` is "run one batch, then stop". 0 means "finish the current batch and
    start no other", a gentler stop that never interrupts a phase.

    One race is accepted rather than locked against: -Batches is measured from the watcher's
    count, so a set that lands in the instant a batch completes can grant one batch fewer.
    -Add has no such race.

.PARAMETER Add
    budget only: top the budget up by N. Works while the watcher runs. A watcher that already
    stopped on a spent budget resumes at the next watchdog tick (within 5 minutes), or at once
    with `start`. With no budget set, -Add N is the same as -Batches N.

.PARAMETER Clear
    budget only: remove the budget, so the watcher runs until stopped. The count of completed
    batches is kept. A plain `start` does this itself when the budget is spent.

.PARAMETER RefreshSeconds
    watch only. Seconds between redraws, 1 to 60. Default 2.

.PARAMETER TaskName
    The scheduled task that runs the watcher. Default 'PnPipeline', the name
    Register-PnScheduledTask.ps1 registers. start starts it, stop -Now stops it, and status
    reports its last run and result.

.PARAMETER ScriptRoot
    The pipeline folder: where PnPipeline.psd1 is, and where config.psd1 is looked for when
    -ConfigPath is not given. Default: the folder this script is in.

.PARAMETER ConfigPath
    The config file to read and change. Default: config.psd1 in -ScriptRoot. It should be the
    config the scheduled task's watcher runs with.

.NOTES
    -WhatIf and -Confirm cover every change this script makes: enabling, starting the task,
    requesting a drain, disabling and killing, and setting, topping up or clearing the budget.
    Reading -- status, watch, and budget with no flag -- is unaffected.

.EXAMPLE
    .\pn-control.ps1 start

    Start the watcher through the scheduled task and enable the pipeline. A SPENT batch budget
    is cleared, so it runs until stopped; a budget with batches left is kept.

.EXAMPLE
    .\pn-control.ps1 start -Batches 1

    Run one batch, then stop.

.EXAMPLE
    .\pn-control.ps1 start -Batches 5

    Run five batches, then stop. A later plain start after those five runs without a limit.

.EXAMPLE
    .\pn-control.ps1 start -Batches 0

    Start the watcher so a batch already in flight finishes, but start no new one.

.EXAMPLE
    .\pn-control.ps1 stop

    Finish the batch in flight -- master it, ship it, tidy up -- then stop before assembling
    another. Waits up to PnBatchCeilingHours for the watcher to exit; Ctrl+C stops the
    waiting, not the pipeline.

.EXAMPLE
    .\pn-control.ps1 stop -Phase

    Stop when the current phase returns, holding the batch there for the next start. What a
    plain `stop` did before 2.44.0. -Stage is the same thing.

.EXAMPLE
    .\pn-control.ps1 stop -TimeoutMinutes 240

    Stop at the end of the batch, and wait up to 4 hours for the watcher to exit -- a shorter
    leash than PnBatchCeilingHours, or a longer one than a -Phase stop's default.

.EXAMPLE
    .\pn-control.ps1 stop -NoWait

    Request the stop and return at once. The watcher keeps running until the batch is done.

.EXAMPLE
    .\pn-control.ps1 stop -Now

    Disable, stop the scheduled task and kill the watcher immediately. It can leave Platinum
    Notes mid-batch; prefer a plain stop.

.EXAMPLE
    .\pn-control.ps1 status

    One snapshot: flags, budget, batch, watcher and heartbeat, task, progress, the newest log
    lines and a verdict.

.EXAMPLE
    .\pn-control.ps1 watch

    A live view, redrawn every 2 seconds. Ctrl+C stops watching; the pipeline keeps running.

.EXAMPLE
    .\pn-control.ps1 watch -RefreshSeconds 10

    The same live view, redrawn every 10 seconds.

.EXAMPLE
    .\pn-control.ps1 budget

    Show the budget ("unlimited", "N of M batch(es) remaining" or "SPENT") and how many
    batches this pipeline has completed in total. Changes nothing.

.EXAMPLE
    .\pn-control.ps1 budget -Batches 3

    Allow 3 more batches, counted from now, without starting anything. A running watcher
    applies it between batches.

.EXAMPLE
    .\pn-control.ps1 budget -Batches 0

    Finish the batch in progress and start no other: a stop that never interrupts a phase.

.EXAMPLE
    .\pn-control.ps1 budget -Add 2

    Top the budget up by 2, even mid-batch. A watcher already stopped on a spent budget
    resumes at the next watchdog tick (within 5 minutes), or at once with start.

.EXAMPLE
    .\pn-control.ps1 budget -Clear

    Remove the budget, so the watcher runs until stopped. The completed-batch count is kept.

.EXAMPLE
    .\pn-control.ps1 start -WhatIf

    Say what start would change (the budget, the enabled flag, starting the task) and change
    nothing.

.EXAMPLE
    .\pn-control.ps1 stop -Now -Confirm

    Ask before disabling the pipeline and killing the watcher.

.EXAMPLE
    .\pn-control.ps1 status -TaskName PnPipelineTest -ConfigPath D:\pn-test\config.psd1

    Look at a second pipeline registered under another task name, with its own config.

.EXAMPLE
    C:\tools\pn-control.ps1 status -ScriptRoot D:\pn-pipeline

    Run a copy of this script kept elsewhere against the pipeline folder D:\pn-pipeline.
#>
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory, Position = 0)]
    [ValidateSet('start', 'stop', 'status', 'watch', 'budget')]
    [string]$Action,

    [switch]$Now,
    # stop: the PHASE stop -- what a plain `stop` did before 2.44.0. -Stage is the same
    # switch under the name an operator is likelier to reach for.
    [Alias('Stage')]
    [switch]$Phase,
    # Waiting is the DEFAULT for stop. -Wait is still accepted so existing notes and
    # scripts keep working; it is now a no-op. -NoWait is the opt-out.
    [switch]$Wait,
    [switch]$NoWait,
    [ValidateRange(1, 60)][int]$RefreshSeconds = 2,
    # 0 = unset: take DrainWaitMinutes from config.psd1. An explicit value wins, so a
    # one-off long wait needs no config edit. Up to 7 days for a very large batch.
    [ValidateRange(0, 10080)][int]$TimeoutMinutes = 0,

    # budget / start -Batches. No defaults: "not passed" is read from $PSBoundParameters,
    # because 0 is a meaningful -Batches.
    [ValidateRange(0, 100000)][int]$Batches,
    [ValidateRange(1, 100000)][int]$Add,
    [switch]$Clear,

    [string]$TaskName   = 'PnPipeline',
    [string]$ScriptRoot,
    [string]$ConfigPath
)

$ErrorActionPreference = 'Stop'

# See the note in pn-pipeline.ps1: in an ADVANCED script, $PSScriptRoot is EMPTY while
# param() defaults are evaluated under `powershell.exe -File`. Resolve it here in the
# body instead, so this keeps working if it is ever run from a scheduled task.
if ([string]::IsNullOrWhiteSpace($ScriptRoot)) { $ScriptRoot = $PSScriptRoot }

$manifestPath = [IO.Path]::Combine($ScriptRoot, 'PnPipeline.psd1')
if ([string]::IsNullOrWhiteSpace($ConfigPath)) { $ConfigPath = [IO.Path]::Combine($ScriptRoot, 'config.psd1') }
$configPath   = $ConfigPath
foreach ($p in @($manifestPath, $configPath)) {
    if (-not (Test-Path -LiteralPath $p)) { throw "Not found: '$p'. Pass -ScriptRoot pointing at the pipeline folder." }
}
Import-Module $manifestPath -Force
# MEASURED: Get-Module can return SEVERAL modules named PnPipeline when one has been
# imported from more than one path, and `& <array> {...}` then stringifies them into a
# command name -- "The term 'PnPipeline PnPipeline' is not recognized". Pin one.
$script:pnModule = @(Get-Module PnPipeline)[-1]

# The batch budget's flags: one per call, and only where they mean something. Captured into
# $bound because inside a Where-Object block $PSBoundParameters is that block's own, empty one.
$bound = $PSBoundParameters
$budgetFlags = @(@('Batches', 'Add', 'Clear') | Where-Object { $bound.ContainsKey($_) })
if ($budgetFlags.Count -gt 1) {
    throw '-Batches, -Add and -Clear cannot be combined; pass one of them.'
}
if ($budgetFlags.Count -gt 0 -and @('stop', 'status', 'watch') -contains $Action) {
    Write-Warning "-$($budgetFlags[0]) applies to budget (and -Batches to start); ignored."
}
if ($Action -eq 'start' -and ($bound.ContainsKey('Add') -or $bound.ContainsKey('Clear'))) {
    Write-Warning '-Add and -Clear apply to budget only; ignored. start -Batches N sets a budget and starts.'
}

function Get-PnBudgetNow {
    & $script:pnModule { param($p) Get-PnBatchBudget -Config (Get-PnConfig -Path $p) } $configPath
}

function Format-PnBudgetText {
    param($Active, $Remaining, $Allotted)
    if (-not $Active) { return 'unlimited' }
    if ([int]$Remaining -le 0) { return ("SPENT ({0} of {0}) - no new batch will start" -f $Allotted) }
    return ("{0} of {1} batch(es) remaining" -f $Remaining, $Allotted)
}

function Get-PnWatcherProcess {
    # The watcher is `powershell.exe ... -File "...\pn-pipeline.ps1" run`, so match that
    # SHAPE, not the bare string.
    #
    # MEASURED: a loose `-like '*pn-pipeline.ps1*'` also matches any shell whose own
    # command line merely mentions the script -- including the one running THIS script,
    # which reported a watcher that did not exist. Hence both guards:
    #   - $PID excluded, because `.\pn-control.ps1` runs inside the caller's shell
    #   - `-File <path> run` adjacency, so a -Command block quoting the name does not match
    #
    # A watcher started by calling Start-PnPipeline directly will NOT match; that is a
    # deliberate manual mode, not something this script manages.
    $shape = '-File\s+"?[^"]*pn-pipeline\.ps1"?\s+run(\s|$)'
    $found = @(Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -match $shape })

    # `return ,@(...)`, NOT `return @(...)`. MEASURED: returning a one-element array
    # unrolls it to a bare CimInstance, and `.Count` on a CimInstance is $null -- the CIM
    # property adapter answers for unknown names -- not 1. So `(Get-PnWatcherProcess).Count
    # -gt 0` was FALSE with exactly one watcher running, and `start` could never see it.
    # Same trap the pipeline itself hit with Get-PnAlbumChunk.
    return ,$found
}

function Get-PnTaskInfo {
    try { Get-ScheduledTaskInfo -TaskName $TaskName -ErrorAction Stop } catch { $null }
}

function Get-PnLogPath {
    param($Config)
    # Today's log, or the newest one if the day has just rolled over and nothing has
    # been written yet -- otherwise a restart at 00:01 looks like total silence.
    $today = [IO.Path]::Combine($Config.LogDir, "pipeline-$(Get-Date -Format 'yyyy-MM-dd').log")
    if (Test-Path -LiteralPath $today) { return $today }
    $recent = @(Get-ChildItem -LiteralPath $Config.LogDir -Filter 'pipeline-*.log' -ErrorAction SilentlyContinue |
                Sort-Object LastWriteTime -Descending)
    if ($recent.Count -gt 0) { return $recent[0].FullName }
    return $null
}

function Format-PnAge {
    param([TimeSpan]$Span)
    if ($Span.TotalSeconds -lt 90)   { return ('{0:n0}s ago'  -f $Span.TotalSeconds) }
    if ($Span.TotalMinutes -lt 90)   { return ('{0:n1} min ago' -f $Span.TotalMinutes) }
    return ('{0:n1} h ago' -f $Span.TotalHours)
}

function Show-PnState {
    param([int]$Lines = 6)

    $st   = Invoke-PnCommand -ConfigPath $configPath -Command 'status'
    $proc = Get-PnWatcherProcess
    $ti   = Get-PnTaskInfo
    $cfg  = & $script:pnModule { param($p) Get-PnConfig -Path $p } $configPath

    Write-Host ''
    Write-Host 'config:'
    Write-Host ("  {0,-12} {1}" -f 'File',  $configPath)
    Write-Host ("  {0,-12} {1}" -f 'Root',  $cfg.Root)
    Write-Host ("  {0,-12} every {1}s, batch target {2} tracks / {3} GB" -f `
        'Cadence', $cfg.PollIntervalSeconds, $cfg.BatchTargetTracks, $cfg.BatchMaxGB)

    Write-Host 'pipeline:'
    Write-Host ("  {0,-12} {1}" -f 'Enabled',  $st.Enabled)
    # WHICH stop is pending, not merely that one is: 'batch' has hours of work left to do
    # and 'phase' stops at the end of the one it is in, and an operator watching a pipeline
    # that is still shipping needs to be able to tell those apart.
    Write-Host ("  {0,-12} {1}" -f 'Draining', $(
        if ($st.Draining) { "True ($($st.DrainMode) stop pending)" } else { $st.Draining }))
    Write-Host ("  {0,-12} {1}" -f 'Budget', (Format-PnBudgetText -Active $st.BudgetActive -Remaining $st.BudgetRemaining -Allotted $st.BudgetAllotted))
    Write-Host ("  {0,-12} {1}" -f 'BatchId',  $(if ($st.BatchId) { $st.BatchId } else { '(none)' }))
    Write-Host ("  {0,-12} {1}" -f 'Phase',    $(if ($st.Phase) { $st.Phase } else { '(none)' }))
    Write-Host ("  {0,-12} {1} album(s), {2} track(s), {3} quarantined" -f 'Batch', $st.Albums, $st.Tracks, $st.Quarantined)
    Write-Host ("  {0,-12} {1}" -f 'Failed',   $st.Failed)

    # An abandoned batch is deliberately NOT the active one -- that is what stops the
    # watchdog reviving it every five minutes -- so it would otherwise appear nowhere at
    # all, and the work sitting in it would be invisible rather than merely stopped.
    if ($st.Abandoned -gt 0) {
        Write-Host 'abandoned:'
        foreach ($b in @($st.AbandonedBatches)) {
            Write-Warning ("  {0} at '{1}', {2} album(s) still pending" -f $b.BatchId, $b.Phase, $b.Pending)
            if ($b.Reason) { Write-Host ("      {0}" -f $b.Reason) }
            Write-Host   ("      revive with: pn-pipeline.ps1 retry -Batch '{0}'" -f $b.BatchId)
        }
    }

    Write-Host 'watcher:'
    $upFor = $null
    if ($proc.Count -eq 0) {
        Write-Host '  NOT RUNNING  <- nothing will happen regardless of the Enabled flag'
    } else {
        foreach ($p in $proc) {
            $up = ''
            if ($p.CreationDate) {
                $upFor = (Get-Date) - $p.CreationDate
                $up = ', up ' + (Format-PnAge -Span $upFor) -replace ' ago', ''
            }
            Write-Host ("  running, pid {0}{1}" -f $p.ProcessId, $up)
        }
        if ($proc.Count -gt 1) { Write-Warning '  more than one watcher matched; only one can hold the mutex' }

        # A live pid is not the same as a watcher that is DOING anything. Two hangs in this
        # codebase looked exactly like a healthy `running, pid NNNN` line.
        $hb = & $script:pnModule { param($c) Read-PnHeartbeat -Config $c } $cfg
        if ($null -eq $hb) {
            Write-Host '  heartbeat    none yet (or a watcher older than 2.16.0)'
        }
        else {
            $v = & $script:pnModule {
                param($h, $n, $m) Get-PnHeartbeatVerdict -Heartbeat $h -Now $n -StaleMinutes $m
            } $hb (Get-Date) ([int]$cfg.HeartbeatStaleMinutes)
            $age = if ($v.Age) { Format-PnAge -Span $v.Age } else { 'unknown' }
            if ($v.Stale) {
                Write-Host ("  heartbeat    HUNG - last beat {0}, in '{1}'" -f $age, $hb.Activity) -ForegroundColor Red
                Write-Host  '               the next watchdog tick will kill it and take over.'
            }
            else {
                Write-Host ("  heartbeat    beating, last {0}, in '{1}'" -f $age, $hb.Activity)
            }
        }
    }
    if ($null -ne $ti) {
        Write-Host ("  {0,-12} LastRun {1}, LastResult {2}" -f 'task', $ti.LastRunTime, $ti.LastTaskResult)
    } else {
        Write-Host ("  {0,-12} '{1}' is not registered" -f 'task', $TaskName)
    }

    # ---- a one-shot bar, so a snapshot answers "how far along" too ----
    # Same renderer as `watch`, in compact form: no header (printed above), no log tail
    # (printed below), no forward hint. Returns nothing when there is no active batch.
    $prog = & $script:pnModule { param($c) Read-PnProgress -Config $c } $cfg
    $activity = & $script:pnModule { param($p) Get-PnCurrentActivity -ManifestPhase $p } ([string]$st.Phase)

    # One directory scan answers two questions: how many tracks are done, and when the
    # last one landed. The second is what says whether PN is working -- see the verdict
    # below, and Get-PnLivenessVerdict for why the log cannot answer it.
    $pDone = -1; $pTotal = -1; $outAge = $null
    if ($st.BatchId -and $activity -eq 'process') {
        $outs   = @(Get-ChildItem -LiteralPath $cfg.PnOutputDir -File -Recurse -Filter '*_pn.*' -ErrorAction SilentlyContinue)
        $pTotal = [int]$st.Tracks
        $pDone  = $outs.Count
        if ($outs.Count -gt 0) {
            $newest = ($outs | Sort-Object LastWriteTime -Descending | Select-Object -First 1)
            $outAge = (Get-Date) - $newest.LastWriteTime
        }
    }
    $bar = & $script:pnModule {
        param($s, $pr, $pd, $pt, $n)
        Format-PnWatchView -Compact -Status $s -Progress $pr -ProcessDone $pd -ProcessTotal $pt -Now $n
    } $st $prog $pDone $pTotal (Get-Date)

    if (@($bar).Count -gt 0) {
        Write-Host 'progress:'
        foreach ($b in @($bar)) {
            if ($b -match 'Platinum Notes is being driven NOW') { Write-Host $b -ForegroundColor Yellow }
            else { Write-Host $b }
        }
    }

    # ---- activity: the part that actually says whether anything is happening ----
    $log     = Get-PnLogPath -Config $cfg
    $lastAge = $null
    $script:lastLevel = ''; $script:lastMsg = ''; $script:lastEvent = ''
    Write-Host 'activity:'
    if (-not $log) {
        Write-Host '  no log file at all -- nothing has ever run against this Root'
    } else {
        $tail = @(Get-Content -LiteralPath $log -Tail $Lines -ErrorAction SilentlyContinue)
        if ($tail.Count -eq 0) {
            Write-Host "  log is empty: $log"
        } else {
            $lastStamp = $null
            $f = $tail[-1] -split "`t"
            if ($f.Count -ge 1) { try { $lastStamp = [datetime]$f[0] } catch { } }
            if ($f.Count -ge 6) { $script:lastLevel = $f[1]; $script:lastMsg = $f[5]; $script:lastEvent = $f[2] }
            if ($lastStamp) {
                $lastAge = (Get-Date) - $lastStamp
                Write-Host ("  last event   {0}  ({1})" -f $lastStamp.ToString('HH:mm:ss'), (Format-PnAge -Span $lastAge))
            }
            Write-Host ("  last {0} line(s) of {1}:" -f $tail.Count, (Split-Path -Leaf $log))
            foreach ($l in $tail) {
                $p2 = $l -split "`t"
                if ($p2.Count -ge 6) {
                    Write-Host ("    {0}  {1,-5} {2,-10} {3} {4}" -f `
                        ([datetime]$p2[0]).ToString('HH:mm:ss'), $p2[1], $p2[2], $p2[4], $p2[5])
                } else { Write-Host "    $l" }
            }
        }
    }

    # ---- verdict: one line an operator can act on ----
    Write-Host 'verdict:'

    # A STOP ALREADY ASKED FOR, said before anything else, because a watcher on its way out
    # looks exactly like one that is not: same pid, same phase, same progress. Which stop it
    # is decides how long the rest of the line stays true -- a phase stop lands at the end of
    # the phase named below, a batch stop after the ship. An extra line rather than a branch,
    # so the WORKING/IDLE verdict underneath still says what it is doing meanwhile.
    if ($proc.Count -gt 0 -and $st.Draining) {
        if (-not $st.Enabled) {
            # DISABLED + a pending stop NEVER exits -- the loop tests the enabled flag at
            # the top of the tick and never reaches the stop check. This line said STOPPING
            # regardless, which was a confident falsehood about a watcher that was going to
            # sleep there for ever, and it contradicted the IDLE verdict below it.
            #
            # Re-enabling is NOT offered as the way out, however much it reads like one:
            # `enable` CLEARS the flag, so it ends the stop instead of letting it complete.
            Write-Warning ("  STUCK - a {0} stop is pending, but the pipeline is DISABLED, so the watcher never reaches the stop check and will not exit." -f $st.DrainMode)
            Write-Warning '    Kill it:  .\pn-control.ps1 stop -Now      Or: start (which CLEARS the stop), then stop again.'
        }
        else {
            $when = if ($st.DrainMode -eq 'phase') { 'when the current phase returns' } else { 'at the end of the batch in flight' }
            Write-Host ("  STOPPING - a {0} stop is pending; the watcher exits {1}." -f $st.DrainMode, $when)
            # SOONER, not just cancel: after a plain `stop` turns out to mean another four
            # hours of mastering, that is the likelier question.
            if ($st.DrainMode -eq 'batch') {
                Write-Host '    Sooner:  stop -Phase (end of this phase)   stop -Now (at once)   Cancel:  start'
            }
            else {
                Write-Host '    Sooner:  stop -Now (at once)   Cancel:  start'
            }
        }
    }

    $budgetSpent = ($st.BudgetActive -and [int]$st.BudgetRemaining -le 0)
    if ($proc.Count -eq 0 -and $budgetSpent) {
        Write-Host '  STOPPED - batch budget spent. Continue without a limit: .\pn-control.ps1 start   (or start -Batches N, or budget -Add N)'
    }
    elseif ($proc.Count -gt 0 -and $st.Enabled -and -not $st.BatchId -and $budgetSpent) {
        # Also exactly what a watchdog restart looks like in the second before it exits again.
        Write-Host '  STOPPING - batch budget spent; the watcher exits on its next tick'
    }
    elseif ($proc.Count -eq 0 -and $st.Enabled) {
        Write-Host '  STOPPED - enabled but no watcher. Run: .\pn-control.ps1 start'
    }
    elseif ($proc.Count -eq 0) {
        Write-Host '  STOPPED - disabled and no watcher.'
    }
    elseif (-not $st.Enabled) {
        Write-Host '  IDLE - watcher up but disabled; it is sleeping and doing nothing.'
    }
    elseif ($st.BatchId) {
        # A manifest Phase names what COMPLETED, so say what is happening too -- 'staged'
        # on its own reads as "PN is finished" at the moment PN is being driven.
        Write-Host ("  WORKING - batch {0} at phase '{1}' ({2} running)." -f $st.BatchId, $st.Phase, $activity)

        $live = & $script:pnModule {
            param($a, $l, $o, $s)
            Get-PnLivenessVerdict -Activity $a -LastLogAge $l -LastOutputAge $o -StallTimeoutSeconds $s
        } $activity $lastAge $outAge ([int]$cfg.StallTimeoutSeconds)

        if ($live.Stalled)  { Write-Warning ('  ' + $live.Reason) }
        elseif ($live.Note) { Write-Host    ('  ' + $live.Note) -ForegroundColor DarkGray }
    }
    else {
        # Enabled, watcher up, no batch. Either idle-with-no-work, or not ticking.
        $grace = [int]$cfg.PollIntervalSeconds * 2
        # WHY it is idle comes from the last Assemble's recorded outcome, not the newest log
        # line -- which is `enumerating` on almost every look (see AssembleState.ps1). Unless
        # a WARN/ERROR was logged AFTER that check: then something went wrong since, and the
        # log line below says what.
        $idle = & $script:pnModule { param($s, $n) Get-PnIdleView -Status $s -Now $n } $st (Get-Date)
        $logNewer = ($null -ne $idle -and $null -ne $lastAge -and $null -ne $idle.AgeSeconds -and
                     $lastAge.TotalSeconds -lt $idle.AgeSeconds -and
                     ($script:lastLevel -eq 'WARN' -or $script:lastLevel -eq 'ERROR'))
        if ($null -ne $upFor -and $upFor.TotalSeconds -gt $grace -and
            ($null -eq $lastAge -or $lastAge.TotalSeconds -gt $grace)) {
            Write-Warning ("  NO ACTIVITY - watcher has been up {0} with no batch and no log line" -f ((Format-PnAge -Span $upFor) -replace ' ago', ''))
            Write-Warning ("  in over {0}s (two poll intervals). Either /completed is empty, or Assemble" -f $grace)
            Write-Warning '  is failing silently. Check the log above and the source path.'
        } elseif ($null -ne $idle -and -not $logNewer -and $idle.Kind -eq 'claimed') {
            # Not "nothing at the source": the stacks hold albums another box has claimed.
            Write-Host ("  IDLE - everything left is claimed by another pipeline (checked {0} ago):" -f $idle.Age)
            Write-Host ("         {0}" -f $idle.Holders)
        } elseif ($null -ne $idle -and -not $logNewer -and $idle.Kind -eq 'empty') {
            Write-Host ("  IDLE - nothing to assemble at the source (checked {0} ago). Waiting." -f $idle.Age)
        } elseif ($null -ne $idle -and -not $logNewer -and $idle.Kind -eq 'failing') {
            Write-Warning ("  FAILING - the last Assemble (checked {0} ago): {1}" -f $idle.Age, $idle.Message)
            Write-Warning '  It is retrying, not resting. Fix the cause above; no batch will start until it clears.'
        } elseif ($script:lastLevel -eq 'WARN' -or $script:lastLevel -eq 'ERROR') {
            # Recent log activity is not the same as progress. A watcher retrying a failing
            # Assemble every tick looks busy in the log and achieves nothing.
            Write-Warning ("  FAILING - newest log line is {0} ({1}): {2}" -f `
                $script:lastLevel, $script:lastEvent, $script:lastMsg)
            Write-Warning '  It is retrying, not resting. Fix the cause above; no batch will start until it clears.'
        } elseif ($script:lastEvent -eq 'assemble' -and $script:lastMsg -match 'nothing to assemble') {
            # A watcher older than 2.37.0 records no Assemble outcome; the log is all there is.
            Write-Host ("  IDLE - nothing to assemble at the source as of {0}. Waiting." -f `
                $(if ($lastAge) { (Format-PnAge -Span $lastAge) } else { 'the last check' }))
        } else {
            Write-Host ("  ENABLED, no batch yet - next tick within {0}s." -f $cfg.PollIntervalSeconds)
        }
    }
    Write-Host ''
    return $st
}

function Wait-PnWatcherGone {
    param([int]$Minutes)
    $deadline = (Get-Date).AddMinutes($Minutes)
    $spin = 0
    while ((Get-Date) -lt $deadline) {
        if ((Get-PnWatcherProcess).Count -eq 0) { return $true }
        Start-Sleep -Seconds 10
        $spin += 10
        if ($spin % 60 -eq 0) {
            $st = Invoke-PnCommand -ConfigPath $configPath -Command 'status'
            Write-Host ("  still running after {0:n0} min - phase '{1}'" -f ($spin / 60), $(if ($st.Phase) { $st.Phase } else { 'idle' }))
        }
    }
    return $false
}

switch ($Action) {

    'status' { [void](Show-PnState); break }

    'watch' {
        # A live view for a watcher that has no terminal of its own. Everything shown is
        # READ -- the manifest, the progress file, the output directory, the log tail --
        # so this never touches the pipeline and Ctrl+C only stops the watching.
        $cfg = & $script:pnModule { param($p) Get-PnConfig -Path $p } $configPath
        Write-Host "watching (refresh ${RefreshSeconds}s). Ctrl+C stops watching; the pipeline keeps running." -ForegroundColor DarkGray
        Start-Sleep -Milliseconds 700

        while ($true) {
            $st   = Invoke-PnCommand -ConfigPath $configPath -Command 'status'
            $prog = & $script:pnModule { param($c) Read-PnProgress -Config $c } $cfg

            # Process progress needs no cooperation from the watcher: the outputs landing
            # under PnOutputDir ARE the progress, so this works even against an older
            # watcher that writes no progress file at all.
            $pDone = -1; $pTotal = -1
            if ($st.BatchId -and [string]$st.Phase -eq 'staged') {
                $pTotal = [int]$st.Tracks
                $pDone  = @(Get-ChildItem -LiteralPath $cfg.PnOutputDir -File -Recurse -Filter '*_pn.*' -ErrorAction SilentlyContinue).Count
            }

            $last = ''
            $lp = Get-PnLogPath -Config $cfg
            if ($lp) {
                $tailLine = @(Get-Content -LiteralPath $lp -Tail 1 -ErrorAction SilentlyContinue)
                if ($tailLine.Count -gt 0) {
                    $lf = $tailLine[0] -split "`t"
                    if ($lf.Count -ge 6) {
                        $last = ('{0}  {1} {2} {3}' -f ([datetime]$lf[0]).ToString('HH:mm:ss'), $lf[2], $lf[4], $lf[5])
                    } else { $last = $tailLine[0] }
                }
            }

            $lines = & $script:pnModule {
                param($s, $pr, $pd, $pt, $ll, $n)
                Format-PnWatchView -Status $s -Progress $pr -ProcessDone $pd -ProcessTotal $pt -LastLog $ll -Now $n
            } $st $prog $pDone $pTotal $last (Get-Date)

            try { Clear-Host } catch { }
            Write-Host ("pn-pipeline   {0}   refresh {1}s   Ctrl+C to stop watching" -f (Get-Date -Format 'HH:mm:ss'), $RefreshSeconds) -ForegroundColor DarkGray
            Write-Host ''
            foreach ($l in $lines) {
                if     ($l -match 'Platinum Notes is being driven NOW') { Write-Host $l -ForegroundColor Yellow }
                elseif ($l -match 'next: process')                      { Write-Host $l -ForegroundColor Cyan }
                elseif ($l -match 'no recent progress|DISABLED')        { Write-Host $l -ForegroundColor DarkYellow }
                else                                                    { Write-Host $l }
            }

            $w = Get-PnWatcherProcess
            if ($w.Count -eq 0) {
                Write-Host ''
                Write-Host '  WATCHER NOT RUNNING - nothing will progress.' -ForegroundColor Red
            }
            Start-Sleep -Seconds $RefreshSeconds
        }
        break
    }

    'budget' {
        if ($bound.ContainsKey('Batches')) {
            if ($PSCmdlet.ShouldProcess('batch budget', "set to $Batches batch(es)")) {
                $null = & $script:pnModule { param($p, $n) Set-PnBatchBudget -Config (Get-PnConfig -Path $p) -Batches $n } $configPath $Batches
                Write-Host "batch budget set to $Batches more batch(es), counted from now."
            }
        }
        elseif ($bound.ContainsKey('Add')) {
            if ($PSCmdlet.ShouldProcess('batch budget', "top up by $Add batch(es)")) {
                $null = & $script:pnModule { param($p, $n) Add-PnBatchBudget -Config (Get-PnConfig -Path $p) -Batches $n } $configPath $Add
                Write-Host "batch budget topped up by $Add."
            }
        }
        elseif ($bound.ContainsKey('Clear')) {
            if ($PSCmdlet.ShouldProcess('batch budget', 'clear')) {
                $null = & $script:pnModule { param($p) Clear-PnBatchBudget -Config (Get-PnConfig -Path $p) } $configPath
                Write-Host 'batch budget cleared: the watcher runs until stopped.'
            }
        }

        $budgetNow = Get-PnBudgetNow
        Write-Host ''
        Write-Host ("  {0,-12} {1}" -f 'Budget', (Format-PnBudgetText -Active $budgetNow.Active -Remaining $budgetNow.Remaining -Allotted $budgetNow.Allotted))
        Write-Host ("  {0,-12} {1} batch(es) completed by this pipeline in total" -f 'Completed', $budgetNow.Spent)
        if ($budgetNow.Active -and [int]$budgetNow.Remaining -gt 0 -and (Get-PnWatcherProcess).Count -eq 0) {
            Write-Host ''
            # The watchdog only restarts a REGISTERED task, and a watcher it starts only works
            # while the pipeline is ENABLED. Promise the 5 minutes only when both are true.
            $enabledNow = [bool](Invoke-PnCommand -ConfigPath $configPath -Command 'status').Enabled
            if ($null -ne (Get-PnTaskInfo) -and $enabledNow) {
                Write-Host 'No watcher is running. The scheduled task''s watchdog starts one within 5 minutes, or start it now with:  .\pn-control.ps1 start'
            }
            else {
                Write-Host 'No watcher is running, and nothing will start one on its own (the task is not registered, or the pipeline is disabled). Run:  .\pn-control.ps1 start'
            }
        }
        break
    }

    'start' {
        if ($Now -or $Wait -or $NoWait -or $Phase) { Write-Warning '-Now, -Phase, -Wait and -NoWait apply to stop only; ignored.' }

        # THE BATCH BUDGET, before anything else is touched. -Batches sets it.
        #
        # Without -Batches, a SPENT budget is CLEARED and start carries on: "run N batches,
        # then stop" is finished, and a plain start means run again without a limit (operator,
        # 2026-09-14). It used to refuse, which made continuing two commands. It must not be
        # left in place either: the watcher would log "budget spent" and exit within a second,
        # and the clean-exit diagnosis below would blame the mutex or preflight. A budget with
        # batches LEFT is kept -- an interrupted `start -Batches 5` resumes its remainder.
        if ($bound.ContainsKey('Batches')) {
            if ($PSCmdlet.ShouldProcess('batch budget', "set to $Batches batch(es)")) {
                $null = & $script:pnModule { param($p, $n) Set-PnBatchBudget -Config (Get-PnConfig -Path $p) -Batches $n } $configPath $Batches
                Write-Host "batch budget set to $Batches more batch(es), counted from now."
            }
        }
        else {
            $budgetNow = Get-PnBudgetNow
            if ($budgetNow.Active -and [int]$budgetNow.Remaining -le 0) {
                if ($PSCmdlet.ShouldProcess('batch budget', 'clear the spent budget')) {
                    $null = & $script:pnModule { param($p) Clear-PnBatchBudget -Config (Get-PnConfig -Path $p) } $configPath
                    # Parenthesised WHOLE: in command mode `Write-Host (a) + b` passes '+' and b
                    # as extra arguments instead of joining them.
                    Write-Host (("the batch budget was spent ({0} of {1}) and is now cleared: the watcher runs until stopped. " -f `
                        $budgetNow.Used, $budgetNow.Allotted) + "Use 'start -Batches N' for another limited run.")
                }
            }
        }

        # Enable FIRST -- this must happen BEFORE the task is started.
        #
        # MEASURED: a completed `stop` leaves the drain flag SET (only `enable` ever clears
        # it, and the watcher does not consume it when it acts on it). Starting the task
        # while it is still set means the new watcher reads it on its first tick, logs
        # "drained, stopping" and exits within a second -- long before a trailing enable
        # could clear it. `start` then reported a clean exit and left nothing running, so
        # the operator had to run `start` twice after every `stop`.
        if ($PSCmdlet.ShouldProcess('pipeline', 'enable')) {
            Invoke-PnCommand -ConfigPath $configPath -Command 'enable' | Out-Null
            Write-Host 'enabled (drain flag cleared)'
        }

        $proc = Get-PnWatcherProcess
        if ($proc.Count -gt 0) {
            Write-Host "watcher already running (pid $($proc[0].ProcessId))"
        }
        else {
            if ($null -eq (Get-PnTaskInfo)) {
                throw "Scheduled task '$TaskName' is not registered. Run .\Register-PnScheduledTask.ps1 first."
            }
            if ($PSCmdlet.ShouldProcess($TaskName, 'start scheduled task')) {
                Write-Host "starting the watcher via scheduled task '$TaskName'..."
                Start-ScheduledTask -TaskName $TaskName

                # It runs -WindowStyle Hidden, so the process list is the only evidence.
                # MEASURED: a cold start can take well over 30s -- dot-sourcing the module,
                # loading the WinSCP assembly and reading Platinum Notes' settings all happen
                # before the loop. A 30s budget reported a false failure while the watcher was
                # still coming up, so this waits 90s.
                $ok = $false
                foreach ($i in 1..45) {
                    Start-Sleep -Seconds 2
                    if ((Get-PnWatcherProcess).Count -gt 0) { $ok = $true; break }
                }
                if (-not $ok) {
                    $ti = Get-PnTaskInfo
                    $rc = $ti.LastTaskResult

                    if ($rc -eq 267009) {
                        # 267009 = SCHED_S_TASK_RUNNING. Not an error -- the task is up, the
                        # process just has not matched yet. Never diagnose this as a failure.
                        Write-Host 'task reports STILL RUNNING (267009); the watcher just has not'
                        Write-Host 'matched the process query yet. Re-check with:  .\pn-control.ps1 status'
                    }
                    elseif ($rc -eq 0) {
                        Write-Warning ("no watcher appeared within 90s (task LastTaskResult {0})." -f $rc)
                        # A CLEAN exit. Start-PnPipeline returns 0 in exactly three cases.
                        Write-Warning 'It started and exited CLEANLY. That is one of three things:'
                        Write-Warning '  - the Global\PnPipelineWatcher mutex is already held by another watcher,'
                        Write-Warning '  - preflight failed (Windows long paths off, or Platinum Notes misconfigured), which alerts and returns by design, or'
                        Write-Warning '  - the batch budget is spent (start -Batches 0 does exactly that).'
                        Write-Warning 'Check the log for a `preflight` or `budget` line to tell them apart.'
                    }
                    else {
                        Write-Warning ("no watcher appeared within 90s (task LastTaskResult {0})." -f $rc)
                        # Non-zero and not 267009 means a TERMINATING error, which the hidden
                        # window swallowed.
                        # Config validation is the usual culprit, so try it here where the
                        # message is visible instead of leaving the operator guessing.
                        Write-Warning "LastTaskResult $rc is a TERMINATING error, not a clean exit."
                        Write-Host ''
                        Write-Host 'checking the config, the usual cause:'
                        try {
                            $probe = & $script:pnModule { param($p) Get-PnConfig -Path $p } $configPath
                            Write-Host "  config loads OK (Root $($probe.Root))"
                            Write-Host '  So the failure is later. Run the watcher command in the foreground to see it:'
                            Write-Host "    powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$ScriptRoot\pn-pipeline.ps1`" run"
                        }
                        catch {
                            Write-Warning "  CONFIG FAILED TO LOAD -- this is the failure:"
                            Write-Warning "  $($_.Exception.Message)"
                        }
                    }

                    # When it did not simply come up slowly, show whether it got far enough to log.
                    try {
                        if ($rc -eq 267009) { throw 'skip' }
                        $c   = & $script:pnModule { param($p) Get-PnConfig -Path $p } $configPath
                        $log = [IO.Path]::Combine($c.LogDir, "pipeline-$(Get-Date -Format 'yyyy-MM-dd').log")
                        if (Test-Path -LiteralPath $log) {
                            Write-Host ''
                            Write-Host "last 10 log lines ($log):"
                            Get-Content -LiteralPath $log -Tail 10 | ForEach-Object { Write-Host "  $_" }
                        } else {
                            Write-Host ''
                            Write-Host '  no log file for today -- it died before logging started.'
                        }
                    } catch { }
                } else {
                    Write-Host "watcher started (pid $((Get-PnWatcherProcess)[0].ProcessId))"
                }
            }
        }

        [void](Show-PnState)
        break
    }

    'stop' {
        $cfgForWait = & $script:pnModule { param($p) Get-PnConfig -Path $p } $configPath
        $st = Invoke-PnCommand -ConfigPath $configPath -Command 'status'
        $proc = Get-PnWatcherProcess

        # WHICH STOP. Plain `stop` finishes the batch in flight; -Phase (alias -Stage) stops
        # when the current phase returns, which is what a plain `stop` did before 2.44.0.
        # -Now is neither: it kills the watcher, and nothing below this line applies to it.
        $drainMode = if ($Phase) { 'phase' } else { 'batch' }

        if ($Now) {
            if ($Phase) { Write-Warning '-Phase and -Now are contradictory; -Now wins and the watcher is killed.' }
            if ($PSCmdlet.ShouldProcess('pipeline', 'disable and kill the watcher')) {
                Invoke-PnCommand -ConfigPath $configPath -Command 'disable' | Out-Null
                Write-Host 'disabled'
                if ($null -ne (Get-PnTaskInfo)) { Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue }
                foreach ($p in $proc) {
                    try { Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop; Write-Host "killed pid $($p.ProcessId)" }
                    catch { Write-Warning "could not stop pid $($p.ProcessId): $($_.Exception.Message)" }
                }
                if ($st.BatchId) {
                    Write-Warning "Batch $($st.BatchId) was at phase '$($st.Phase)'. Nothing permanent is lost - the manifest"
                    Write-Warning 'resumes at the last completed phase - but Platinum Notes may have been left mid-batch,'
                    Write-Warning 'and the next Stage will quarantine anything stranded in the staging trees as orphaned output.'
                }
            }
            [void](Show-PnState)
            break
        }

        if ($proc.Count -eq 0) {
            Write-Host 'no watcher is running; nothing to stop.'
            if ($st.Enabled -and $PSCmdlet.ShouldProcess('pipeline', 'disable')) {
                Invoke-PnCommand -ConfigPath $configPath -Command 'disable' | Out-Null
                Write-Host 'disabled, so a restart does not pick work straight back up.'
            }
            [void](Show-PnState)
            break
        }

        if (-not $st.Enabled) {
            # "Re-enable it so the drain can run" was not quite true, and the untrue half
            # is the half an operator acts on: `enable` CLEARS the flag, so re-enabling
            # alone leaves a running pipeline with no stop pending. It takes both steps.
            Write-Warning 'The pipeline is DISABLED, so a stop can never complete: the loop tests the'
            Write-Warning 'enabled flag first and never reaches the stop check, so the watcher sleeps'
            Write-Warning 'forever instead of exiting. Nothing was requested. Either:'
            Write-Warning '    .\pn-control.ps1 start   and then stop again  (start clears any pending stop)'
            Write-Warning '    .\pn-control.ps1 stop -Now                    (kill the watcher now)'
            [void](Show-PnState)
            break
        }

        if ($PSCmdlet.ShouldProcess('pipeline', "request a $drainMode stop")) {
            Invoke-PnCommand -ConfigPath $configPath -Command 'drain' -DrainMode $drainMode | Out-Null
            if ($st.BatchId) {
                $act = & $script:pnModule { param($p) Get-PnCurrentActivity -ManifestPhase $p } ([string]$st.Phase)
                if ($drainMode -eq 'phase') {
                    # Since 2.15.0 a phase stop lands on the next PHASE boundary, not the end
                    # of the batch. It used to be checked only between batches, so a batch
                    # that could not finish -- a hung Platinum Notes handover, say -- made a
                    # drain impossible and this command waited DrainWaitMinutes for nothing.
                    Write-Host "stop requested (-Phase) - batch $($st.BatchId) has completed '$($st.Phase)' and is in '$act'."
                    Write-Host "The watcher stops when '$act' returns, and resumes there on the next start."
                    if ($act -eq 'process') {
                        Write-Host 'That phase is Platinum Notes mastering the batch, which can be hours.'
                        Write-Host 'Use  .\pn-control.ps1 stop -Now  if you need it down before then.'
                    }
                }
                else {
                    Write-Host "stop requested - batch $($st.BatchId) has completed '$($st.Phase)' and is in '$act'."
                    Write-Host 'The watcher finishes every remaining phase of this batch, ships it, and stops'
                    Write-Host 'before assembling another. A whole batch can take hours.'
                    Write-Host 'Sooner:  stop -Phase  (at the end of this phase)   stop -Now  (at once)'
                }
            } else {
                Write-Host "stop requested - no active batch, so the watcher exits on its next tick."
            }
        }

        if ($Wait -and $NoWait) {
            Write-Warning '-Wait and -NoWait are contradictory; -NoWait wins.'
        }

        $lands = if ($drainMode -eq 'phase') { 'at the next phase boundary' } else { 'at the end of the batch' }

        if ($NoWait) {
            # Said plainly, because it has been read as "force stop": -NoWait stops this
            # command waiting. It does not stop the watcher any sooner, and on 2026-08-26
            # an operator reached for it to break out of a drain that could never complete
            # and was left with the watcher still running.
            Write-Host "not waiting (-NoWait). The watcher is STILL RUNNING and stops on its own $lands."
            Write-Host 'This flag only ends the wait, not the watcher.'
            Write-Host 'Check:  .\pn-control.ps1 status      Force it down:  .\pn-control.ps1 stop -Now'
        }
        else {
            $waitMin = $TimeoutMinutes
            $waitSrc = '-TimeoutMinutes'
            if ($waitMin -le 0) {
                if ($drainMode -eq 'phase') {
                    $waitMin = [int]$cfgForWait.DrainWaitMinutes
                    $waitSrc = 'DrainWaitMinutes'
                    if ($waitMin -le 0) { $waitMin = 60; $waitSrc = 'built-in default' }
                }
                else {
                    # A WHOLE BATCH, not a phase: DrainWaitMinutes (60) is sized for one
                    # phase returning, and a batch stop routinely outlasts it -- Process
                    # alone runs for hours -- so the default wait would expire on every
                    # healthy stop and print a warning about a pipeline doing exactly what
                    # it was told. PnBatchCeilingHours is the pipeline's own idea of how
                    # long a batch may take, so it is the honest bound here.
                    $waitMin = [int]([double]$cfgForWait.PnBatchCeilingHours * 60)
                    $waitSrc = 'PnBatchCeilingHours'
                    if ($waitMin -le 0) { $waitMin = 720; $waitSrc = 'built-in default' }
                    # Wait-PnWatcherGone takes minutes and 7 days is the documented ceiling
                    # for -TimeoutMinutes; a config asking for more gets the same bound.
                    if ($waitMin -gt 10080) { $waitMin = 10080; $waitSrc = "$waitSrc, capped at 7 days" }
                }
            }
            $hrs = [math]::Round($waitMin / 60.0, 1)
            Write-Host "waiting up to $waitMin min (~$hrs h) for the watcher to exit (from $waitSrc). Ctrl+C stops the waiting, not the pipeline."
            if (Wait-PnWatcherGone -Minutes $waitMin) { Write-Host 'watcher exited.' }
            else {
                Write-Warning "gave up watching after $waitMin min. NOTHING WAS CANCELLED: the stop is still pending and the watcher still exits $lands."
                if ($drainMode -eq 'phase') {
                    Write-Warning "Waiting this long means the current phase has not returned. If that is 'process', Platinum Notes is still mastering and this is normal."
                    Write-Warning "If it is anything else, the phase is stuck: .\pn-control.ps1 status, then stop -Now."
                }
                else {
                    Write-Warning "A batch that outlasts PnBatchCeilingHours is not normal: .\pn-control.ps1 status says which phase it is in."
                    Write-Warning "Sooner:  .\pn-control.ps1 stop -Phase  (at the end of this phase)   stop -Now  (at once)."
                }
            }
        }
        [void](Show-PnState)
        break
    }
}
