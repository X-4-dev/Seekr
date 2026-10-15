<#
    THE ONE LINE AN OPERATOR CAN ACT ON -- Phase D of the 2026-09-21 review.

    This tree lived in Show-PnState inside pn-control.ps1: ~105 lines, a ~9-arm
    if/elseif, ~12 outcomes. It could not move before Phase C, because every verdict needs
    BOTH the pipeline state the module models AND the watcher process the CLI modelled
    (§4c). Now both are available here.

    WHY IT MATTERS THAT IT MOVED, in the review's own numbers (§4d): the three outcomes
    that were covered cost ~2.23s each, because covering them meant spawning a child
    `powershell.exe -File` against a decoy watcher. The nine that were NOT covered were
    uncovered *because* covering them there was too expensive -- `STOPPED` in both forms,
    `IDLE` disabled, `WORKING` + liveness, `NO ACTIVITY`, `IDLE - claimed`,
    `IDLE - nothing to assemble`, `FAILING` and its $logNewer precedence, and
    `ENABLED, no batch yet`. In-process they cost ~0.12s.

    PURE, AND THE ONLY REASON IT CAN BE. Everything that touches the world -- the process
    list, the log tail, the output directory scan, the clock -- is an argument. That is
    what makes ~12 outcomes assertable as a table instead of as twelve child processes.

    THE OPERATOR'S WORDS ARE LOAD-BEARING AND ARE COPIED HERE EXACTLY. §5 lists the three
    stops and their names as things that must survive any change, DrainMode.Tests.ps1
    matches on this prose (`STUCK - a batch stop is pending`, and `-Not -Match 'STOPPING'`),
    and an operator read `-NoWait` as "force stop" on 2026-08-26. This file is a MOVE, not
    a rewrite: every string below is byte-identical to what Show-PnState printed, including
    its leading spaces, so the CLI's renderer is a `Write-Host`/`Write-Warning` switch and
    nothing else.

    IT RETURNS A LIST, because two verdicts can be true at once. A pending stop is stated
    FIRST and IN ADDITION to the WORKING/IDLE line underneath -- "an extra line rather than
    a branch, so the verdict underneath still says what it is doing meanwhile". A caller
    that wants the headline takes the last record, not the first.
#>

function Format-PnAgeText {
    <#
        An age as the operator reads it: '45s ago', '3.2 min ago', '1.4 h ago'.

        MOVED OUT OF pn-control.ps1 with the verdict tree, because two verdicts embed it.

        NOT the same as Format-PnDuration, and deliberately not merged with it.
        Format-PnDuration renders '5m30s' and is what Get-PnIdleView puts in its Age, which
        the verdicts below print as "checked 5m30s ago". This one renders "5.5 min ago" and
        is what NO ACTIVITY and the pre-2.37.0 IDLE fallback use. Both strings are already
        in front of operators and are matched by tests as prose (§5), so unifying them
        would be a behaviour change dressed as a tidy-up.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][TimeSpan]$Span)
    if ($Span.TotalSeconds -lt 90) { return ('{0:n0}s ago'  -f $Span.TotalSeconds) }
    if ($Span.TotalMinutes -lt 90) { return ('{0:n1} min ago' -f $Span.TotalMinutes) }
    return ('{0:n1} h ago' -f $Span.TotalHours)
}

function New-PnVerdict {
    <#
        One verdict. Detail lines share the Message's severity, which is true of every
        multi-line verdict in the tree.

        Severity: 'info' -> Write-Host, 'warn' -> Write-Warning, 'note' -> Write-Host
        -ForegroundColor DarkGray (the liveness aside, which is deliberately quiet).
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Kind,
        [Parameter(Mandatory)][ValidateSet('info','warn','note')][string]$Severity,
        [Parameter(Mandatory)][string]$Message,
        [string[]]$Detail = @()
    )
    return [PSCustomObject]@{
        Kind     = $Kind
        Severity = $Severity
        Message  = $Message
        Detail   = @($Detail)
    }
}

function Get-PnStatusVerdict {
    <#
        Every verdict true of this pipeline right now, in the order an operator reads them.

        $Status is an Invoke-PnCommand status object. $WatcherCount, $UpFor, the log fields
        and $LastOutputAge are the facts the caller gathered; $Now drives the pure leaves.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][object]$Status,
        [Parameter(Mandatory)][int]$WatcherCount,
        # How long the watcher has been up. $null when there is none, or when the process
        # gave no CreationDate.
        [Parameter()][AllowNull()][Nullable[timespan]]$UpFor = $null,
        # Age of the newest log line. $null when there is no log or it is empty.
        [Parameter()][AllowNull()][Nullable[timespan]]$LastLogAge = $null,
        [string]$LastLevel = '',
        [string]$LastEvent = '',
        [string]$LastMessage = '',
        # What is HAPPENING (Get-PnCurrentActivity), as distinct from the manifest phase,
        # which names what COMPLETED.
        [string]$Activity = '',
        # Age of the newest mastered output. Drives the process phase's liveness, because
        # the log cannot: see Get-PnLivenessVerdict.
        [Parameter()][AllowNull()][Nullable[timespan]]$LastOutputAge = $null,
        [int]$PollIntervalSeconds = 300,
        [int]$StallTimeoutSeconds = 0,
        [Parameter()][AllowNull()][Nullable[datetime]]$Now = $null
    )

    if ($null -eq $Now) { $Now = Get-Date }
    $out = New-Object System.Collections.ArrayList

    # ---- a stop already asked for -------------------------------------------------
    # Said before anything else, because a watcher on its way out looks exactly like one
    # that is not: same pid, same phase, same progress. Which stop it is decides how long
    # the rest of the line stays true.
    if ($WatcherCount -gt 0 -and $Status.Draining) {
        if (-not $Status.Enabled) {
            # DISABLED + a pending stop NEVER exits -- the loop tests the enabled flag at
            # the top of the tick and never reaches the stop check. This said STOPPING
            # regardless, which was a confident falsehood about a watcher that was going to
            # sleep there for ever, and it contradicted the IDLE verdict below it.
            #
            # Re-enabling is NOT offered as the way out, however much it reads like one:
            # `enable` CLEARS the flag, so it ends the stop instead of letting it complete.
            [void]$out.Add((New-PnVerdict -Kind 'STUCK' -Severity 'warn' `
                -Message ("  STUCK - a {0} stop is pending, but the pipeline is DISABLED, so the watcher never reaches the stop check and will not exit." -f $Status.DrainMode) `
                -Detail @('    Kill it:  .\pn-control.ps1 stop -Now      Or: start (which CLEARS the stop), then stop again.')))
        }
        else {
            $when = if ($Status.DrainMode -eq 'phase') { 'when the current phase returns' } else { 'at the end of the batch in flight' }
            # SOONER, not just cancel: after a plain `stop` turns out to mean another four
            # hours of mastering, that is the likelier question.
            $sooner = if ($Status.DrainMode -eq 'batch') {
                '    Sooner:  stop -Phase (end of this phase)   stop -Now (at once)   Cancel:  start'
            } else {
                '    Sooner:  stop -Now (at once)   Cancel:  start'
            }
            [void]$out.Add((New-PnVerdict -Kind 'STOPPING' -Severity 'info' `
                -Message ("  STOPPING - a {0} stop is pending; the watcher exits {1}." -f $Status.DrainMode, $when) `
                -Detail @($sooner)))
        }
    }

    # ---- a safety stop (2.53.0) -----------------------------------------------------
    # First, because it is why nothing below is moving: the watcher exits on every start
    # until it clears, and then carries on by itself.
    if ($Status.PSObject.Properties['SafetyKey'] -and -not [string]::IsNullOrWhiteSpace([string]$Status.SafetyKey)) {
        $heldSince = ''
        try { $heldSince = ' since ' + ([datetime]$Status.SafetySince).ToLocalTime().ToString('yyyy-MM-dd HH:mm') } catch { $heldSince = '' }
        [void]$out.Add((New-PnVerdict -Kind 'HELD' -Severity 'warn' `
            -Message ("  HELD - safety stop '{0}'{1}: {2}" -f $Status.SafetyKey, $heldSince, $Status.SafetyMessage) `
            -Detail @('    The watcher exits on every start until this clears, then carries on by itself. Nothing is moved, copied or deleted meanwhile.')))
    }

    # ---- the headline -------------------------------------------------------------
    $budgetSpent = ($Status.BudgetActive -and [int]$Status.BudgetRemaining -le 0)
    $budgetName  = Get-PnBudgetName -Unit ([string]$Status.BudgetUnit)

    if ($WatcherCount -eq 0 -and $budgetSpent) {
        [void]$out.Add((New-PnVerdict -Kind 'STOPPED' -Severity 'info' `
            -Message "  STOPPED - $budgetName spent. Continue without a limit: .\pn-control.ps1 start   (or start -Batches N / -Tracks N, or budget -Add N)"))
    }
    elseif ($WatcherCount -gt 0 -and $Status.Enabled -and -not $Status.BatchId -and $budgetSpent) {
        # Also exactly what a watchdog restart looks like in the second before it exits again.
        [void]$out.Add((New-PnVerdict -Kind 'STOPPING' -Severity 'info' `
            -Message "  STOPPING - $budgetName spent; the watcher exits on its next tick"))
    }
    elseif ($WatcherCount -eq 0 -and $Status.Enabled) {
        [void]$out.Add((New-PnVerdict -Kind 'STOPPED' -Severity 'info' `
            -Message '  STOPPED - enabled but no watcher. Run: .\pn-control.ps1 start'))
    }
    elseif ($WatcherCount -eq 0) {
        [void]$out.Add((New-PnVerdict -Kind 'STOPPED' -Severity 'info' `
            -Message '  STOPPED - disabled and no watcher.'))
    }
    elseif (-not $Status.Enabled) {
        [void]$out.Add((New-PnVerdict -Kind 'IDLE' -Severity 'info' `
            -Message '  IDLE - watcher up but disabled; it is sleeping and doing nothing.'))
    }
    elseif ($Status.BatchId) {
        # A manifest Phase names what COMPLETED, so say what is happening too -- 'staged'
        # on its own reads as "PN is finished" at the moment PN is being driven.
        [void]$out.Add((New-PnVerdict -Kind 'WORKING' -Severity 'info' `
            -Message ("  WORKING - batch {0} at phase '{1}' ({2} running)." -f $Status.BatchId, $Status.Phase, $Activity)))

        $live = Get-PnLivenessVerdict -Activity $Activity -LastLogAge $LastLogAge `
                                      -LastOutputAge $LastOutputAge -StallTimeoutSeconds $StallTimeoutSeconds
        if ($live.Stalled)  { [void]$out.Add((New-PnVerdict -Kind 'STALLED' -Severity 'warn' -Message ('  ' + $live.Reason))) }
        elseif ($live.Note) { [void]$out.Add((New-PnVerdict -Kind 'NOTE'    -Severity 'note' -Message ('  ' + $live.Note))) }
    }
    else {
        # Enabled, watcher up, no batch. Either idle-with-no-work, or not ticking.
        $grace = [int]$PollIntervalSeconds * 2
        $idle  = Get-PnIdleView -Status $Status -Now $Now

        # THE $logNewer PRECEDENCE, which §4d names as the rule most worth covering.
        # WHY it is idle comes from the last Assemble's recorded outcome, not the newest log
        # line -- which is `enumerating` on almost every look. UNLESS a WARN/ERROR was
        # logged AFTER that check: then something went wrong since, and the log says what.
        $logNewer = ($null -ne $idle -and $null -ne $LastLogAge -and $null -ne $idle.AgeSeconds -and
                     $LastLogAge.TotalSeconds -lt $idle.AgeSeconds -and
                     ($LastLevel -eq 'WARN' -or $LastLevel -eq 'ERROR'))

        if ($null -ne $UpFor -and $UpFor.TotalSeconds -gt $grace -and
            ($null -eq $LastLogAge -or $LastLogAge.TotalSeconds -gt $grace)) {
            [void]$out.Add((New-PnVerdict -Kind 'NO ACTIVITY' -Severity 'warn' `
                -Message ("  NO ACTIVITY - watcher has been up {0} with no batch and no log line" -f ((Format-PnAgeText -Span $UpFor) -replace ' ago', '')) `
                -Detail @(
                    ("  in over {0}s (two poll intervals). Either /completed is empty, or Assemble" -f $grace),
                    '  is failing silently. Check the log above and the source path.')))
        }
        elseif ($null -ne $idle -and -not $logNewer -and $idle.Kind -eq 'claimed') {
            # Not "nothing at the source": the stacks hold albums another box has claimed.
            [void]$out.Add((New-PnVerdict -Kind 'IDLE' -Severity 'info' `
                -Message ("  IDLE - everything left is claimed by another pipeline (checked {0} ago):" -f $idle.Age) `
                -Detail @(("         {0}" -f $idle.Holders))))
        }
        elseif ($null -ne $idle -and -not $logNewer -and $idle.Kind -eq 'empty') {
            [void]$out.Add((New-PnVerdict -Kind 'IDLE' -Severity 'info' `
                -Message ("  IDLE - nothing to assemble at the source (checked {0} ago). Waiting." -f $idle.Age)))
        }
        elseif ($null -ne $idle -and -not $logNewer -and $idle.Kind -eq 'failing') {
            [void]$out.Add((New-PnVerdict -Kind 'FAILING' -Severity 'warn' `
                -Message ("  FAILING - the last Assemble (checked {0} ago): {1}" -f $idle.Age, $idle.Message) `
                -Detail @('  It is retrying, not resting. Fix the cause above; no batch will start until it clears.')))
        }
        elseif ($LastLevel -eq 'WARN' -or $LastLevel -eq 'ERROR') {
            # Recent log activity is not the same as progress. A watcher retrying a failing
            # Assemble every tick looks busy in the log and achieves nothing.
            [void]$out.Add((New-PnVerdict -Kind 'FAILING' -Severity 'warn' `
                -Message ("  FAILING - newest log line is {0} ({1}): {2}" -f $LastLevel, $LastEvent, $LastMessage) `
                -Detail @('  It is retrying, not resting. Fix the cause above; no batch will start until it clears.')))
        }
        elseif ($LastEvent -eq 'assemble' -and $LastMessage -match 'nothing to assemble') {
            # A watcher older than 2.37.0 records no Assemble outcome; the log is all there is.
            [void]$out.Add((New-PnVerdict -Kind 'IDLE' -Severity 'info' `
                -Message ("  IDLE - nothing to assemble at the source as of {0}. Waiting." -f `
                    $(if ($LastLogAge) { (Format-PnAgeText -Span $LastLogAge) } else { 'the last check' }))))
        }
        else {
            [void]$out.Add((New-PnVerdict -Kind 'ENABLED' -Severity 'info' `
                -Message ("  ENABLED, no batch yet - next tick within {0}s." -f $PollIntervalSeconds)))
        }
    }

    return @($out)
}
