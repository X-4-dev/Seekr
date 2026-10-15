<#
    THE BATCH BUDGET: "run N batches, then stop" (hand-off 2026-09-13-pn-batch-budget-handoff.md),
    and THE TRACK BUDGET: "process about N tracks, then stop, however many batches that takes"
    (2026-09-26: shared servers under fair-use policies may only burst for so long a day).

    Two files, ONE WRITER EACH. A top-up while the watcher is counting is a read-modify-write
    race if both touch one file: the watcher reads 2, the operator adds 3 and writes 5, the
    watcher writes 1, and the top-up is gone.

      StateDir\batch-budget        pn-control.ps1 only   { Unit, Granted, SpentAtSet, SetUtc }
      StateDir\batch-budget-spent  the watcher only      { Spent, Tracks, LastBatchId, UpdatedUtc }

    Absent batch-budget = unlimited. Spent (batches) and Tracks are LIFETIME counters, bumped
    for every batch that reaches 'done' whether or not a budget exists, so a budget set at any
    moment is measured from that moment. SpentAtSet is what lets "1 of 1" be said at all.

    ONE BUDGET AT A TIME. Unit says which counter Granted and SpentAtSet are measured on:
    'batches' or 'tracks'. A file with no Unit was written before tracks existed and is a batch
    budget. Setting or adding in the other unit REPLACES the budget; "3 batches + 700 tracks"
    has no meaning to stop on.

    A track budget also SIZES batches (Get-PnBudgetBatchTarget): the last one is cut to what is
    left, never raised above BatchTargetTracks. An artist is never split, so the batch that
    empties it can still overshoot by at most one artist; Used says by how much.

    A malformed or unreadable batch-budget reads as NO BUDGET, never as zero: zero would
    silently stop a production pipeline over a corrupt file.
#>

# Once per process each. Get-PnBatchBudget runs on every idle tick, and a line per tick over
# one bad file would bury the log.
$script:PnBudgetWarned      = $false
$script:PnBudgetSpentWarned = $false
# Its own latch: sharing the counter's would let a bad track count, rewritten by the next
# batch, silence a later unreadable counter for the rest of the watcher's life.
$script:PnBudgetTracksWarned = $false

function Get-PnBatchBudgetPath {
    param([Parameter(Mandatory)][hashtable]$Config)
    return ([System.IO.Path]::Combine([string]$Config.StateDir, 'batch-budget'))
}

function Get-PnBatchSpentPath {
    param([Parameter(Mandatory)][hashtable]$Config)
    return ([System.IO.Path]::Combine([string]$Config.StateDir, 'batch-budget-spent'))
}

function ConvertTo-PnBudgetCount {
    # A whole number >= 0, or $null. TryParse refuses '2.5' and 'True'; a missing property
    # arrives as $null.
    param($Value)
    if ($null -eq $Value) { return $null }
    $n = 0
    if (-not [int]::TryParse([string]$Value, [ref]$n)) { return $null }
    if ($n -lt 0) { return $null }
    return $n
}

function Write-PnBudgetWarning {
    param([hashtable]$Config, [string]$Message)
    # A warning path that throws is worse than a silent one.
    try { Write-PnLog -Config $Config -Level 'WARN' -Event 'budget' -Message $Message } catch { }
}

function Get-PnBatchBudget {
    <#
        Returns { Active; Unit; Granted; SpentAtSet; Spent; TracksSpent; Remaining; Allotted;
        Used; LastBatchId }. Spent is lifetime BATCHES and TracksSpent lifetime tracks, whatever
        the unit. Unit, Granted, SpentAtSet, Remaining, Allotted and Used are $null when no
        budget is active; the last four are in the budget's unit. Allotted is what the operator
        granted; Used is how much has gone, and exceeds Allotted when a track budget's last
        batch overshot. A batch budget's Used is capped at Allotted, as it was in 2.32.0.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    $spent = 0
    $tracks = 0
    $lastId = ''
    $spentPath = Get-PnBatchSpentPath -Config $Config
    $spentText = $null
    try { $spentText = Read-PnFileWithRetry -Path $spentPath } catch { $spentText = '<unreadable>' }
    if ($null -ne $spentText) {
        $spentOk = $false
        try {
            $spentObj = $spentText | ConvertFrom-Json -ErrorAction Stop
            $n = ConvertTo-PnBudgetCount -Value $spentObj.Spent
            if ($null -ne $n) {
                $spent = $n; $lastId = [string]$spentObj.LastBatchId; $spentOk = $true
                # Absent from a counter written before tracks were counted: none yet.
                $t = ConvertTo-PnBudgetCount -Value $spentObj.Tracks
                if ($null -ne $t) { $tracks = $t }
                elseif ($null -ne $spentObj.Tracks -and -not $script:PnBudgetTracksWarned) {
                    # Present but not a count: the next batch rewrites it from 0, and under a
                    # track budget the floor at SpentAtSet quietly hands tracks back.
                    $script:PnBudgetTracksWarned = $true
                    Write-PnBudgetWarning -Config $Config -Message ("the track count in '$spentPath' could not be read; " +
                        'counting tracks from 0, which lets extra tracks run under a track budget')
                }
            }
        }
        catch { $spentOk = $false }
        if (-not $spentOk -and -not $script:PnBudgetSpentWarned) {
            $script:PnBudgetSpentWarned = $true
            Write-PnBudgetWarning -Config $Config -Message ("the batch counter '$spentPath' could not be read; " +
                'counting from 0, which lets extra batches run under a budget until it is rewritten')
        }
    }

    $active = $false
    $unit = $null
    $granted = $null
    $atSet = $null
    $budgetPath = Get-PnBatchBudgetPath -Config $Config
    $budgetText = $null
    try { $budgetText = Read-PnFileWithRetry -Path $budgetPath } catch { $budgetText = '<unreadable>' }
    if ($null -ne $budgetText) {
        try {
            $budgetObj = $budgetText | ConvertFrom-Json -ErrorAction Stop
            $g = ConvertTo-PnBudgetCount -Value $budgetObj.Granted
            # No Unit = written before track budgets existed = a batch budget. An unknown one
            # is a malformed file, and reads as no budget like any other.
            $u = [string]$budgetObj.Unit
            if ([string]::IsNullOrEmpty($u)) { $u = 'batches' }
            if ($null -ne $g -and @('batches', 'tracks') -contains $u) {
                $active = $true
                $unit = $u.ToLowerInvariant()
                $granted = $g
                # A hand-written file without SpentAtSet measures the grant from zero.
                $atSet = 0
                $s = ConvertTo-PnBudgetCount -Value $budgetObj.SpentAtSet
                if ($null -ne $s -and $s -le $g) { $atSet = $s }
            }
        }
        catch { $active = $false }
        if (-not $active -and -not $script:PnBudgetWarned) {
            $script:PnBudgetWarned = $true
            Write-PnBudgetWarning -Config $Config -Message ("the budget file '$budgetPath' could not be read; treating it " +
                "as NO budget (unlimited). Fix it with: pn-control.ps1 budget -Batches N or -Tracks N, or budget -Clear")
        }
    }

    # A corrupt counter reads as 0 -- but never below where this budget was measured from.
    # Granted is lifetime + N, so a lifetime of 0 would hand back every batch ever run (500 of
    # them, for `-Batches 1` set after 500). Floored, the worst case is the allotment again.
    # Only the counter the budget is measured on: the other one does not decide anything.
    if ($active -and $unit -eq 'batches' -and $spent -lt $atSet)  { $spent = $atSet }
    if ($active -and $unit -eq 'tracks'  -and $tracks -lt $atSet) { $tracks = $atSet }

    $remaining = $null
    $allotted = $null
    $used = $null
    if ($active) {
        $counted   = $(if ($unit -eq 'tracks') { $tracks } else { $spent })
        $remaining = [math]::Max($granted - $counted, 0)
        $allotted  = $granted - $atSet
        # What really ran since the budget was set -- past the allotment when the last batch
        # overshot it, which a track budget does whenever an artist does not fit what is left.
        $used      = $counted - $atSet
        # A batch budget has no overshoot to show, so it reads "N of N" as it did before track
        # budgets. Uncapped, a hand-written file without SpentAtSet ({ "Granted": 5 } on a
        # lifetime of 500) read "SPENT (500 of 5)".
        if ($unit -eq 'batches') { $used = [math]::Max($allotted - $remaining, 0) }
    }
    return [PSCustomObject]@{
        Active      = $active
        Unit        = $unit
        Granted     = $granted
        SpentAtSet  = $atSet
        Spent       = $spent
        TracksSpent = $tracks
        Remaining   = $remaining
        Allotted    = $allotted
        Used        = $used
        LastBatchId = $lastId
    }
}

function Write-PnBatchBudgetFile {
    param([Parameter(Mandatory)][hashtable]$Config, [Parameter(Mandatory)][string]$Unit, [int]$Granted, [int]$SpentAtSet)
    $json = [PSCustomObject]@{
        Unit = $Unit; Granted = $Granted; SpentAtSet = $SpentAtSet; SetUtc = [DateTime]::UtcNow.ToString('o')
    } | ConvertTo-Json
    Write-PnFileAtomic -Path (Get-PnBatchBudgetPath -Config $Config) -Content $json
}

function Set-PnBatchBudget {
    <#
        N more batches, or N more tracks, from now: Granted = lifetime count + N. Replaces any
        budget, in either unit. Reads the watcher's counter, so a set that lands in the instant
        a batch completes can grant one batch's worth fewer. Accepted, not locked against.
    #>
    [CmdletBinding(DefaultParameterSetName = 'Batches')]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory, ParameterSetName = 'Batches')][ValidateRange(0, 1000000)][int]$Batches,
        [Parameter(Mandatory, ParameterSetName = 'Tracks')][ValidateRange(0, 100000000)][int]$Tracks
    )
    $now = Get-PnBatchBudget -Config $Config
    if ($PSCmdlet.ParameterSetName -eq 'Tracks') {
        Write-PnBatchBudgetFile -Config $Config -Unit 'tracks' -Granted ($now.TracksSpent + $Tracks) -SpentAtSet $now.TracksSpent
    }
    else {
        Write-PnBatchBudgetFile -Config $Config -Unit 'batches' -Granted ($now.Spent + $Batches) -SpentAtSet $now.Spent
    }
    return (Get-PnBatchBudget -Config $Config)
}

function Add-PnBatchBudget {
    <#
        Tops an active budget up by N: N more than it had left. It writes back only what came
        from its own file, so it cannot race the watcher. With no budget, or one in the OTHER
        unit, it is Set.

        AN OVERSHOT BUDGET is topped up from what really ran, not from Granted: -Tracks 1200
        spent at 1215 (the last artist taken whole) and `-Add 500` leaves 500, not 485. That
        reads the watcher's counter, but only when it is past Granted, and then no batch is in
        flight to race: the watcher starts none once a budget is spent.
    #>
    [CmdletBinding(DefaultParameterSetName = 'Batches')]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory, ParameterSetName = 'Batches')][ValidateRange(1, 1000000)][int]$Batches,
        [Parameter(Mandatory, ParameterSetName = 'Tracks')][ValidateRange(1, 100000000)][int]$Tracks
    )
    # The parameter set is named after its parameter, so it splats straight through to Set.
    $set  = $PSCmdlet.ParameterSetName
    $unit = $set.ToLowerInvariant()
    $n    = [int]$PSBoundParameters[$set]
    $now = Get-PnBatchBudget -Config $Config
    if (-not $now.Active -or $now.Unit -ne $unit) {
        $setArgs = @{ Config = $Config; $set = $n }
        return (Set-PnBatchBudget @setArgs)
    }
    $counted = $(if ($unit -eq 'tracks') { [int]$now.TracksSpent } else { [int]$now.Spent })
    $base    = [math]::Max([int]$now.Granted, $counted)
    Write-PnBatchBudgetFile -Config $Config -Unit $unit -Granted ($base + $n) -SpentAtSet $now.SpentAtSet
    return (Get-PnBatchBudget -Config $Config)
}

function Get-PnBudgetBatchTarget {
    <#
        The BatchTargetTracks the next Assemble may use: what a track budget has left, when that
        is less than the configured target, and the configured target otherwise. Never more --
        BatchTargetTracks is sized to the box's storage, and a budget does not buy disk.

        A spent budget returns the configured target: the watcher stops before Assembling, so
        a 0 here would only ever reach Assemble through a bug, where it would mean "one artist".
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        # The budget the caller already read this tick, so the files are read once.
        [object]$Budget = $null
    )
    $target = [int]$Config.BatchTargetTracks
    if ($null -eq $Budget) { $Budget = Get-PnBatchBudget -Config $Config }
    if ($Budget.Active -and $Budget.Unit -eq 'tracks' -and [int]$Budget.Remaining -gt 0 -and [int]$Budget.Remaining -lt $target) {
        return [int]$Budget.Remaining
    }
    return $target
}

function Get-PnManifestProcessedTracks {
    <#
        The tracks of a finished batch that Platinum Notes actually SAW -- what a track budget
        is spent on, because the budget stands in for CPU time. Counted: shipped albums, and
        albums quarantined after mastering (Collect, Ship). Not counted: ceded albums (another
        pipeline took them during Pull, and the local copy was discarded) and albums
        quarantined at Pull or Stage, before Platinum Notes ran.

        An album quarantined in a manifest written before 2.48.0 carries no phase and IS
        counted: not knowing must not let the box run past its allowance.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][object]$Manifest)
    $sum = 0
    foreach ($a in @($Manifest.Albums)) {
        $status = [string]$a.Status
        if ($status -eq 'ceded') { continue }
        if ($status -eq 'quarantined') {
            $after = $(if ($a.PSObject.Properties['QuarantinedAfterPhase']) { [string]$a.QuarantinedAfterPhase } else { '' })
            if (@('assembled', 'pulled') -contains $after) { continue }
        }
        $sum += [int]$a.TrackCount
    }
    return $sum
}

function Get-PnBudgetName {
    # 'batch budget' or 'track budget', for log lines, alerts and status.
    param([string]$Unit)
    if ($Unit -eq 'tracks') { return 'track budget' }
    return 'batch budget'
}

function Format-PnBudgetUsage {
    # "1 of 1" for batches (unchanged since 2.32.0), "1200 of 1200 track(s)" for tracks.
    param([object]$Budget)
    $text = '{0} of {1}' -f $Budget.Used, $Budget.Allotted
    if ($Budget.Unit -eq 'tracks') { $text += ' track(s)' }
    return $text
}

function Clear-PnBatchBudget {
    # Unlimited again. The lifetime counter is never touched.
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    $path = Get-PnBatchBudgetPath -Config $Config
    if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Force }   # safety-allow: state file
    return (Get-PnBatchBudget -Config $Config)
}

function Add-PnBatchSpent {
    <#
        Counts one batch that reached 'done'. Returns { Counted; JustSpent; Budget }.

        ONCE PER BATCH ID: a watcher that crashed after writing the count but before moving on
        restarts into the same batch, and must not spend it twice.

        JustSpent is true on the count that TAKES an active budget to zero -- the one moment the
        watcher alerts. Not one that was already at zero: after `-Batches 0` the operator asked
        for the stop, as `stop` does, and neither alerts. The restart check never alerts, or the
        watchdog's 5-minute restarts would page every time.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$BatchId,
        # The batch's tracks that Platinum Notes saw: Get-PnManifestProcessedTracks.
        [ValidateRange(0, [int]::MaxValue)][int]$Tracks = 0
    )
    $before = Get-PnBatchBudget -Config $Config
    if ($before.LastBatchId -and $before.LastBatchId -eq $BatchId) {
        return [PSCustomObject]@{ Counted = $false; JustSpent = $false; Budget = $before }
    }
    $json = [PSCustomObject]@{
        Spent = $before.Spent + 1; Tracks = $before.TracksSpent + $Tracks
        LastBatchId = $BatchId; UpdatedUtc = [DateTime]::UtcNow.ToString('o')
    } | ConvertTo-Json
    Write-PnFileAtomic -Path (Get-PnBatchSpentPath -Config $Config) -Content $json
    $after = Get-PnBatchBudget -Config $Config
    return [PSCustomObject]@{
        Counted   = $true
        JustSpent = ($after.Active -and $after.Remaining -eq 0 -and $before.Active -and $before.Remaining -gt 0)
        Budget    = $after
    }
}
