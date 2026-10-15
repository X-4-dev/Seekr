<#
    In-flight progress for the long transfer phases.

    The watcher runs -WindowStyle Hidden and has no terminal, so anything an operator is
    to SEE must be written down by the watcher and read by a second process. The log is
    the wrong place for this: it is an append-only event history pruned after
    LogRetentionDays, and a line every second during a transfer would drown the events
    that matter. A single small file that is overwritten instead answers "where is it
    right now" without polluting the history.

    The write is atomic -- Write-PnFileAtomic, see Private/Atomic.ps1 -- because
    `pn-control.ps1 watch` re-reads this every couple of seconds and must never catch a
    half-written file. Every read is defensive for the same reason: a reader that throws
    on a torn or absent file would be worse than no progress display at all.
#>

function Get-PnProgressPath {
    param([Parameter(Mandatory)][hashtable]$Config)
    return ([System.IO.Path]::Combine($Config.StateDir, 'progress.json'))
}

function Write-PnProgress {
    <#
        Records where a phase has got to. StartedUtc is preserved across updates to the
        SAME batch and phase, so the reader can derive a real elapsed time and rate; it
        restarts whenever either changes, because a rate carried over from Pull would be
        nonsense once Ship begins.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$BatchId,
        [Parameter(Mandatory)][string]$Phase,
        [int]$Done = 0,
        [int]$Total = 0,
        [long]$BytesDone = 0,
        [long]$BytesTotal = 0
    )

    if (-not (Test-Path -LiteralPath $Config.StateDir)) {
        New-Item -ItemType Directory -Path $Config.StateDir -Force | Out-Null
    }

    $started = $null
    $prev = Read-PnProgress -Config $Config
    if ($null -ne $prev -and $prev.BatchId -eq $BatchId -and $prev.Phase -eq $Phase) {
        # RE-FORMATTED, NEVER JUST STRINGIFIED. ConvertFrom-Json does not hand
        # back the string that was written: it PARSES an ISO-8601 value into a
        # [datetime]. `[string]` on that renders it in the CURRENT CULTURE and
        # drops the 'Z' -- so '2026-09-04T08:00:45.8911846Z' was persisted, on
        # the second update of a phase, as '09/04/2026 08:00:45'.
        #
        # The reader then does [datetime]$Progress.StartedUtc, which parses an
        # unmarked value as LOCAL, and .ToUniversalTime() adds the offset on
        # top. MEASURED at UTC+2: elapsed came out 7,203s for a phase 2s old,
        # so the watch view's rate read 0.28 MB/s against a true ~1024 MB/s and
        # its ETA was wrong by the same factor. Invisible on a UTC machine,
        # which is why it survived -- and always shown, because a corrupted
        # elapsed always clears the >=15s gate the rate line sits behind.
        #
        # Heartbeat.ps1 already names this exact trap and guards its READ; this
        # is the same trap on the WRITE side, which no guard downstream can
        # undo once the marker is gone.
        #
        # THE TEST IS THE VALUE'S SHAPE, NEVER ITS .NET TYPE. ConvertFrom-Json
        # does not agree with itself across hosts, and this module runs on the
        # one where the type test is wrong. MEASURED 2026-09-04, same input
        # string both times:
        #
        #   Windows PowerShell 5.1 -> System.String   (ISO text kept verbatim)
        #   PowerShell 7           -> System.DateTime (parsed, Kind Utc)
        #
        # DEPLOY.md step 3 pins the deployment to 5.1 ("Not pwsh"), so testing
        # `-is [datetime]` classified EVERY value -- including the correct one
        # this function had just written itself -- as unrecoverable legacy and
        # discarded it. StartedUtc was therefore re-stamped on every update, so
        # elapsed never exceeded one write interval, and the rate/ETA line
        # (gated at >= 15s in Format-PnWatchView) never appeared at all during
        # a transfer. The suite caught it and it was written off as flaky; it
        # reproduces 3 runs out of 3 on 5.1 and passes on 7, which is exactly
        # what a host-dependent guard looks like from the outside.
        #
        # Matching the ISO-8601 UTC shape works on both hosts and still refuses
        # the culture-formatted legacy value, which is the whole point of the
        # branch below: '09/04/2026 08:00:45' has no 'T' and no leading
        # four-digit year, so it cannot pass.
        $prevStarted = $prev.StartedUtc
        if ($prevStarted -is [datetime]) {
            # PowerShell 7 parsed it. Kind is Utc for a 'Z' value (measured),
            # so this round-trips to the identical instant and format.
            $started = ([datetime]$prevStarted).ToUniversalTime().ToString('o')
        }
        elseif ([string]$prevStarted -match '^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$') {
            # Windows PowerShell 5.1 handed back the text unchanged. Taken
            # VERBATIM rather than re-rendered: it is already canonical, and a
            # parse here would be one more place for a zone or a culture to get
            # in. Verbatim is also what makes the value byte-stable across
            # updates rather than merely equal as an instant.
            $started = [string]$prevStarted
        }
        else {
            # A legacy value from the broken writer -- '09/04/2026 08:00:45',
            # culture-formatted and unmarked. It is NOT recoverable: it may
            # have been written under a different culture (is 09/04 April or
            # September?) and its zone is gone. Guessing would be a second bug
            # on top of the first, so it is DISCARDED and the clock restarts
            # below.
            #
            # Cost: one phase reports a short elapsed, once, on the upgrade.
            # Against that, propagating it keeps the wrong rate and ETA for the
            # life of the phase. Restarting is the honest answer and it
            # self-heals at the next phase change.
            $started = $null
        }
    }
    if ([string]::IsNullOrWhiteSpace($started)) {
        $started = (Get-Date).ToUniversalTime().ToString('o')
    }

    $body = [PSCustomObject]@{
        BatchId    = $BatchId
        Phase      = $Phase
        Done       = [int]$Done
        Total      = [int]$Total
        BytesDone  = [long]$BytesDone
        BytesTotal = [long]$BytesTotal
        StartedUtc = $started
        UpdatedUtc = (Get-Date).ToUniversalTime().ToString('o')
    } | ConvertTo-Json -Depth 3

    # Measured 2026-08-25: the Move-Item -Force this used to do is NOT an atomic replace.
    # It unlinks the destination and then renames, so a reader polling every couple of
    # seconds could catch the gap and see no progress file at all, and the move itself
    # failed outright whenever a reader had the file open. Write-PnFileAtomic replaces in
    # one step and has neither failure. See Private/Atomic.ps1.
    Write-PnFileAtomic -Path (Get-PnProgressPath -Config $Config) -Content $body
}

function Read-PnProgress {
    <#
        Returns $null for absent, empty or torn content. Callers treat $null as "no
        progress information", which is always a legitimate state -- an older watcher,
        a phase that does not report, or the instant between batches.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    $path = Get-PnProgressPath -Config $Config
    try {
        $raw = Read-PnFileWithRetry -Path $path
        if ([string]::IsNullOrWhiteSpace($raw)) { return $null }
        return ($raw | ConvertFrom-Json -ErrorAction Stop)
    }
    catch { return $null }
}

function Clear-PnProgress {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    foreach ($p in @((Get-PnProgressPath -Config $Config), ((Get-PnProgressPath -Config $Config) + '.tmp'))) {
        if (Test-Path -LiteralPath $p) { Remove-Item -LiteralPath $p -Force -ErrorAction SilentlyContinue }   # safety-allow: state file
    }
}

# ---------------------------------------------------------------------------------------
# The live view. A PURE function: state in, lines out, no console calls, no clock reads
# except the $Now it is handed. pn-control.ps1's `watch` loop does nothing but gather the
# state, call this, and redraw -- which is what makes the display testable at all.
# ---------------------------------------------------------------------------------------

function Get-PnCurrentActivity {
    <#
        A manifest's Phase names what COMPLETED, so the activity is the phase AFTER it.
        Reporting the stored name verbatim tells an operator that Platinum Notes has
        finished at precisely the moment it is running.
    #>
    param([string]$ManifestPhase)
    switch ($ManifestPhase) {
        'assembled' { 'pull' }
        'pulled'    { 'stage' }
        'staged'    { 'process' }
        'processed' { 'collect' }
        'collected' { 'ship' }
        'shipped'   { 'housekeep' }
        'done'      { 'done' }
        default     { 'assemble' }
    }
}

function Get-PnLivenessVerdict {
    <#
        Is the pipeline stuck? Pure: ages in, verdict out.

        The process phase must NOT be judged by the log. It writes one line when Platinum
        Notes is handed the batch and the next when PN is done; in between it is silent
        for as long as PnBatchCeilingHours permits, and judging that silence against
        StallTimeoutSeconds put a stall warning next to a healthy progress bar on
        2026-08-25 ("No log activity for 88.2 min ago", 1556 of 2345 tracks mastered).

        Wait-PnOutput -- the worker's own stall detector, the one that actually decides
        whether to abandon the batch -- watches the output files instead. So does this,
        so an operator and the watcher cannot disagree about whether PN is working.

        $LastOutputAge is the age of the newest mastered file; $null means none exists
        yet, and then the log line that says PN was started is the only clock available.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Activity,
        [AllowNull()][object]$LastLogAge,
        [AllowNull()][object]$LastOutputAge,
        [Parameter(Mandatory)][int]$StallTimeoutSeconds
    )

    $logAge = $null; $outAge = $null
    if ($null -ne $LastLogAge)    { $logAge = ([timespan]$LastLogAge).TotalSeconds }
    if ($null -ne $LastOutputAge) { $outAge = ([timespan]$LastOutputAge).TotalSeconds }

    $stalled = $false
    $reason  = ''
    $note    = ''

    if ($Activity -eq 'process') {
        if ($null -ne $outAge) {
            if ($outAge -gt $StallTimeoutSeconds) {
                $stalled = $true
                $reason  = ('Platinum Notes has produced no new track for {0} - past StallTimeoutSeconds ({1}s). Check that it is running and in the foreground.' -f `
                    (Format-PnDuration -Seconds $outAge), $StallTimeoutSeconds)
            }
            else {
                # Worth saying out loud: an operator looking at a log that has not moved
                # in an hour needs to be told that this is what a healthy run looks like.
                $note = ('quiet by design - the process phase writes no log line until Platinum Notes finishes; newest mastered track {0} ago.' -f `
                    (Format-PnDuration -Seconds $outAge))
            }
        }
        elseif ($null -ne $logAge -and $logAge -gt $StallTimeoutSeconds) {
            $stalled = $true
            $reason  = ('Platinum Notes has produced nothing at all in the {0} since it was handed the batch - past StallTimeoutSeconds ({1}s). Check that it started.' -f `
                (Format-PnDuration -Seconds $logAge), $StallTimeoutSeconds)
        }
    }
    elseif ($null -ne $logAge -and $logAge -gt $StallTimeoutSeconds) {
        # Every other phase logs per album, so a quiet log really is a quiet phase.
        $stalled = $true
        $reason  = ('No log activity in {0} - past StallTimeoutSeconds ({1}s). The {2} phase logs as it goes, so it is not progressing.' -f `
            (Format-PnDuration -Seconds $logAge), $StallTimeoutSeconds, $Activity)
    }

    return [PSCustomObject]@{ Stalled = $stalled; Reason = $reason; Note = $note }
}

function Format-PnBar {
    param([double]$Fraction, [int]$Width = 20)
    if ($Fraction -lt 0) { $Fraction = 0 }
    if ($Fraction -gt 1) { $Fraction = 1 }
    $fill = [int][math]::Round($Width * $Fraction)
    return ('[' + ('#' * $fill) + ('-' * ($Width - $fill)) + ']')
}

function Format-PnDuration {
    param([double]$Seconds)
    if ($Seconds -lt 0) { return '' }
    if ($Seconds -lt 60) { return ('{0:n0}s' -f $Seconds) }
    $m = [int][math]::Floor($Seconds / 60)
    $s = [int][math]::Floor($Seconds % 60)
    if ($m -lt 60) { return ('{0}m{1:d2}s' -f $m, $s) }
    return ('{0}h{1:d2}m' -f [int][math]::Floor($m / 60), ($m % 60))
}

function Format-PnWatchView {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][object]$Status,
        [object]$Progress,
        [int]$ProcessDone = -1,
        [int]$ProcessTotal = -1,
        [string]$LastLog = '',
        # Just the phase/bar/rate lines, for a one-shot snapshot inside `status`. It
        # omits what status already prints for itself -- the batch header and the log
        # tail -- and the forward-looking "next:" hint, which belongs to a live view.
        # It NEVER omits the "Platinum Notes is being driven" warning.
        [switch]$Compact,
        [Parameter(Mandatory)][datetime]$Now
    )

    $out = New-Object System.Collections.ArrayList
    function Add { param([string]$s) [void]$out.Add($s) }

    # Compact has nothing useful to say without a batch, and status already says so.
    if ($Compact -and -not $Status.BatchId) { return @() }

    if (-not $Status.BatchId) {
        Add ('pipeline: {0}' -f $(if ($Status.Enabled) { 'enabled' } else { 'DISABLED' }))
        Add ''
        Add '  no active batch.'
        if ($Status.Enabled) {
            # From the last Assemble's recorded outcome, not the newest log line, which is
            # `enumerating` or `scanning:` on almost every refresh. See AssembleState.ps1.
            $idle = Get-PnIdleView -Status $Status -Now $Now
            if ($null -eq $idle) { Add '  assembling, or waiting for work at the source.' }
            elseif ($idle.Kind -eq 'claimed') {
                Add ('  idle - everything left is claimed by another pipeline (checked {0} ago):' -f $idle.Age)
                Add ('    {0}' -f $idle.Holders)
            }
            elseif ($idle.Kind -eq 'empty') {
                Add ('  idle - nothing to assemble at the source (checked {0} ago).' -f $idle.Age)
            }
            else {
                Add ('  assemble FAILING (checked {0} ago): {1}' -f $idle.Age, $idle.Message)
            }
        }
        if ($LastLog) { Add ''; Add ("  last: {0}" -f $LastLog) }
        return @($out)
    }

    $activity = Get-PnCurrentActivity -ManifestPhase ([string]$Status.Phase)
    if (-not $Compact) {
        Add ('batch {0}   activity: {1}   ({2} album(s), {3} track(s))' -f `
            $Status.BatchId, $activity, $Status.Albums, $Status.Tracks)
        Add ''
    }

    # ---- transfer phases, from the progress file --------------------------------------
    # The record has to be for this batch AND for the phase that is running now. A pull
    # record left behind by a batch that has reached 'process' is not stale information,
    # it is finished information -- and reporting it as "the phase may have moved on"
    # speculates about something the manifest has already settled.
    $usable = $false
    if ($null -ne $Progress -and [string]$Progress.BatchId -eq [string]$Status.BatchId -and
        [string]$Progress.Phase -eq $activity) {
        $age = $null
        # [datetime]'...Z' parses to a LOCAL DateTime holding the right instant, so it must
        # be converted before subtracting from a UTC one. Skipping that silently offsets
        # every age by the machine's UTC offset -- which suppressed the ETA entirely and
        # made ten-minute-old data look fresh.
        try { $age = ($Now.ToUniversalTime() - ([datetime]$Progress.UpdatedUtc).ToUniversalTime()).TotalSeconds } catch { }
        if ($null -ne $age -and $age -le 90) { $usable = $true }
        elseif ($null -ne $age) {
            Add ('  {0}: no recent progress ({1} old) - it reports as it goes, so it may be stuck.' -f `
                $Progress.Phase, (Format-PnDuration -Seconds $age))
            Add ''
        }
    }

    if ($usable) {
        $frac = 0.0
        if ([long]$Progress.BytesTotal -gt 0) { $frac = [double]$Progress.BytesDone / [double]$Progress.BytesTotal }
        Add ('  {0,-8} {1}  {2}/{3} albums   {4:n1}/{5:n1} GB' -f `
            $Progress.Phase, (Format-PnBar -Fraction $frac), $Progress.Done, $Progress.Total,
            ([double]$Progress.BytesDone / 1GB), ([double]$Progress.BytesTotal / 1GB))

        $elapsed = 0.0
        try { $elapsed = ($Now.ToUniversalTime() - ([datetime]$Progress.StartedUtc).ToUniversalTime()).TotalSeconds } catch { }
        # Below ~15s the rate is dominated by connection setup and the ETA is a wild
        # guess; showing a number that swings by minutes is worse than showing none.
        if ($elapsed -ge 15 -and [long]$Progress.BytesDone -gt 0) {
            $rate = [double]$Progress.BytesDone / $elapsed
            $line = ('           {0:n1} MB/s' -f ($rate / 1MB))
            $left = [double]$Progress.BytesTotal - [double]$Progress.BytesDone
            if ($rate -gt 0 -and $left -gt 0) {
                $line += ('   ~{0} remaining' -f (Format-PnDuration -Seconds ($left / $rate)))
            }
            Add $line
        }
    }
    elseif ($activity -eq 'process') {
        # No watcher involvement: outputs appearing under PnOutputDir are the progress.
        if ($ProcessTotal -gt 0) {
            $frac = [double]$ProcessDone / [double]$ProcessTotal
            Add ('  {0,-8} {1}  {2}/{3} tracks mastered' -f 'process', (Format-PnBar -Fraction $frac), $ProcessDone, $ProcessTotal)
        } else {
            Add '  process  Platinum Notes is running.'
        }
        Add ''
        Add '  Platinum Notes is being driven NOW - keep it in the foreground.'
    }
    elseif ($activity -eq 'assemble') {
        Add '  assemble  enumerating the source; no batch until it finishes.'
    }
    else {
        Add ('  {0}  in progress.' -f $activity)
    }

    if ($Compact) { return @($out) }

    # ---- what is coming, so PN never surprises anyone ---------------------------------
    if ($activity -eq 'pull' -or $activity -eq 'stage') {
        Add ''
        Add '  next: process - Platinum Notes will be driven (keep it in front)'
    }

    if ($LastLog) { Add ''; Add ("  last: {0}" -f $LastLog) }
    return @($out)
}
