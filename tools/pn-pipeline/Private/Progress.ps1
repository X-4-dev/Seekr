<#
    In-flight progress for the long transfer phases.

    The watcher runs -WindowStyle Hidden and has no terminal, so anything an operator is
    to SEE must be written down by the watcher and read by a second process. The log is
    the wrong place for this: it is an append-only event history pruned after
    LogRetentionDays, and a line every second during a transfer would drown the events
    that matter. A single small file that is overwritten instead answers "where is it
    right now" without polluting the history.

    The write is atomic -- temp file, then move into place -- because `pn-control.ps1
    watch` re-reads this every couple of seconds and must never catch a half-written
    file. Every read is defensive for the same reason: a reader that throws on a torn or
    absent file would be worse than no progress display at all.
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
        $started = [string]$prev.StartedUtc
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

    $path = Get-PnProgressPath -Config $Config
    $tmp  = "$path.tmp"
    Set-Content -LiteralPath $tmp -Value $body -Encoding UTF8

    # Move, not copy: on the same volume this is a rename, which is atomic, so a reader
    # sees either the old complete file or the new one. -Force overwrites the target.
    Move-Item -LiteralPath $tmp -Destination $path -Force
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
    if (-not (Test-Path -LiteralPath $path)) { return $null }
    try {
        $raw = Get-Content -LiteralPath $path -Raw -ErrorAction Stop
        if ([string]::IsNullOrWhiteSpace($raw)) { return $null }
        return ($raw | ConvertFrom-Json -ErrorAction Stop)
    }
    catch { return $null }
}

function Clear-PnProgress {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    foreach ($p in @((Get-PnProgressPath -Config $Config), ((Get-PnProgressPath -Config $Config) + '.tmp'))) {
        if (Test-Path -LiteralPath $p) { Remove-Item -LiteralPath $p -Force -ErrorAction SilentlyContinue }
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
        if ($Status.Enabled) { Add '  assembling, or waiting for work at the source.' }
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
    $usable = $false
    if ($null -ne $Progress -and [string]$Progress.BatchId -eq [string]$Status.BatchId) {
        $age = $null
        # [datetime]'...Z' parses to a LOCAL DateTime holding the right instant, so it must
        # be converted before subtracting from a UTC one. Skipping that silently offsets
        # every age by the machine's UTC offset -- which suppressed the ETA entirely and
        # made ten-minute-old data look fresh.
        try { $age = ($Now.ToUniversalTime() - ([datetime]$Progress.UpdatedUtc).ToUniversalTime()).TotalSeconds } catch { }
        if ($null -ne $age -and $age -le 90) { $usable = $true }
        elseif ($null -ne $age) {
            Add ('  {0}: no recent progress ({1} old) - the phase may have moved on.' -f `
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
