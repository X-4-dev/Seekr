<#
    A quarantine is a RECORD with a BUDGET, and failed/ is a place albums leave.

    Before this, Move-PnAlbumToFailed saved both halves of a quarantined album -- it has
    to, because Pull has already deleted it from /completed -- and then nothing ever
    deleted those copies and nothing ever retried them. Every phase after Assemble is
    manifest-scoped, and Assemble built that manifest only from what the remote sources
    list, so an album quarantined at Collect or Ship was gone from every source and
    invisible to the whole pipeline. failed/ grew without bound, and because FailedDir
    hangs off Root -- which is C: on the production box, the same volume that constrains
    every batch -- the residue directly lowered the batch ceiling.

    Everything here works FROM THE DIRECTORY ALONE. Manifests retire, so neither the retry
    source nor the sweep may depend on one.
#>

function Get-PnQuarantineAttemptKey {
    <#
        The counter key for an album's quarantines: `quarantine|<RelPath>`.

        THE COMPOSITE KEY IS LOAD-BEARING, not decoration. Clear-PnAttempt takes a key and
        deletes that key's whole counter FILE -- every phase recorded in it -- and Pull
        calls `Clear-PnAttempt -Key $a.RelPath` on every album that pulls successfully
        (Private/Phases.ps1). A retried album ALWAYS pulls successfully, because the pull
        is a local copy out of failed/. Keyed on the bare RelPath, the quarantine counter
        would be wiped on every retry, the budget would never be reached, and the album
        would cycle quarantine -> retry -> quarantine for ever -- the disk problem this
        design exists to fix, wearing a new costume.

        "$Batch|$act" is the same idiom the per-phase fault counters already use, and
        Get-PnAttemptPath hashes the key, so the two namespaces cannot collide.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$RelPath)
    return "quarantine|$RelPath"
}

function Get-PnMaxQuarantineAttempts {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    $n = 0
    try { $n = [int]$Config['MaxQuarantineAttempts'] } catch { $n = 0 }
    if ($n -lt 1) { return 2 }
    return $n
}

function Get-PnMaxBatchQuarantines {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    $n = 0
    try { $n = [int]$Config['MaxBatchQuarantines'] } catch { $n = 0 }
    if ($n -lt 1) { return 10 }
    return $n
}

function Test-PnMassQuarantine {
    <#
        Would quarantining $Count albums from one batch, in one judgement, be a PIPELINE
        failure rather than that many bad albums?

        OPERATOR'S RULE (2026-10-07). On 10-05 and 10-07 a Platinum Notes that could not be
        driven quarantined two whole batches (466 and 620 albums): 74 GB copied into failed\
        on C:, which filled the disk, and every one of those albums spent a quarantine
        strike it would be deleted on next time. "PN outages should just stop the pipeline.
        It shouldn't be copying data or deleting it." One or two albums still go through
        failed\ -> retry -> delete. A batch-level failure leaves its albums in the inbox
        (PnInputDir) or the outbox (PnOutputDir) and stops.

        RETRIED ALBUMS ARE NOT COUNTED AGAINST THE LIMIT (operator, 2026-10-14). Batch
        2026-10-13T170659 came back 11 short: 6 new albums and 5 that the batch before had
        quarantined, back through the retry source and refused by Platinum Notes again. 11 >
        10 read as an outage, and every watchdog restart re-judged the same 11 for hours.
        An album that already failed on its own is evidence about the album, and the number
        of them is bounded by the previous batch's own limit -- so they would otherwise
        carry one batch's quarantines into the next batch's count. The whole-batch rule
        still counts them: a PN that masters nothing is an outage whoever's albums it had.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        # Every album that would be quarantined, retried ones included.
        [Parameter(Mandatory)][int]$Count,
        # How many of $Count came from the retry source. Only Collect passes it: there an
        # album is judged on what Platinum Notes made of it. A refused ship or an output
        # that vanished is never the album's fault, retried or not.
        [int]$Retried = 0,
        # How many albums the judgement was over. When EVERY one of them failed, that is
        # "an entire batch" -- also a pipeline failure, whatever MaxBatchQuarantines says --
        # unless the batch is only one or two albums: "A single album should be deleted as
        # before, but it shouldn't be applied to the entire batch" (operator, 2026-10-07).
        # 0 (not given) leaves only the MaxBatchQuarantines test.
        [int]$Total = 0
    )
    if (($Count - $Retried) -gt (Get-PnMaxBatchQuarantines -Config $Config)) { return $true }
    return ($Total -gt $script:PnWholeBatchFloor -and $Count -ge $Total)
}

function New-PnMassQuarantineStop {
    <#
        The one way a phase says "this is a pipeline failure": an ERROR line, ONE alert, and
        a 'systemic' result. Nothing is moved, copied or deleted -- the caller has not
        touched a single album when it calls this.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Manifest,
        [Parameter(Mandatory)][string]$Phase,
        [Parameter(Mandatory)][int]$Count,
        [Parameter(Mandatory)][string]$What,
        [Parameter(Mandatory)][string]$Where,
        # A Platinum Notes outage: stopped whatever the count, so the line says that rather
        # than quoting a limit the batch may be under.
        [switch]$Outage
    )
    $max = Get-PnMaxBatchQuarantines -Config $Config
    $rule = if ($Outage) {
        'A Platinum Notes outage is never charged to the albums'
    } else {
        "More than MaxBatchQuarantines ($max) from one batch is treated as a fault in the pipeline"
    }
    $msg = ("pipeline failure, not $Count bad album(s): $What. $rule, so nothing was quarantined, " +
            "copied or deleted; the albums stay $Where and the pipeline stops. Fix the cause, then " +
            "pn-pipeline.ps1 retry -Batch '$($Manifest.BatchId)'")
    Write-PnLog -Config $Config -Level 'ERROR' -Event $Phase -Batch $Manifest.BatchId -Message $msg
    Add-PnPendingAlert -Config $Config -Message ("Batch $($Manifest.BatchId) stopped in $($Phase): " +
        "$Count album(s) would have been quarantined ($What). Nothing was moved; the albums stay $Where.")
    return (New-PnPhaseResult -Success $false -Outcome 'systemic' -Message "pipeline failure: $What")
}

function Restore-PnProcessQuarantine {
    <#
        Puts back to 'pending' the albums the PROCESS phase quarantined in a batch that has not
        been collected yet, when their staged input is still whole. Called by `retry -Batch`.

        WHY (2026-10-07, batch 2026-10-07T123953). Before 2.52.0 a Platinum Notes that could
        not be driven quarantined the whole batch from the Process phase: 619 albums copied
        to failed\, each charged a strike -- while every one was still complete in
        PnInputDir, because Housekeep had not run. The input in the inbox is the copy to
        reprocess; the failed\ duplicate is removed and the strike taken back.

        ONLY QuarantinedAfterPhase = 'staged'. That is the Process phase's own mark (the
        manifest phase is 'staged' while Process runs). A Stage quarantine ('pulled': the
        MAX_PATH guard, permanent) and a Pull one ('assembled') are about the album itself
        and stay quarantined. An album whose staged input no longer has TrackCount audio
        files is left alone too: it cannot be reprocessed from the inbox.

        THE STRIKE. The Process quarantine's one strike is taken back and any earlier ones
        stay. An album that came from the retry source keeps at least one, because it had
        been quarantined before this.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Manifest
    )

    $restored = 0; $skipped = 0
    $exts = Get-PnAudioExtension
    # SAVED IN A FINALLY. A failed\ entry that will not delete (a locked file) throws out of
    # here, and the albums restored before it have already lost their failed\ copy and
    # their strike -- so the manifest must say they are pending, or nothing records them.
    try {
        foreach ($a in @($Manifest.Albums)) {
            if ($a.Status -ne 'quarantined') { continue }
            if (-not $a.PSObject.Properties['QuarantinedAfterPhase'] -or [string]$a.QuarantinedAfterPhase -ne 'staged') { continue }

            $src   = Get-PnAlbumSource -Album $a
            $inDir = Get-PnSourceStagePath -InputDir $Config.PnInputDir -Source $src -RelPath $a.RelPath
            $audio = @(Get-ChildItem -LiteralPath $inDir -File -ErrorAction SilentlyContinue |
                       Where-Object { $exts -contains $_.Extension.ToLower() })
            if ($audio.Count -lt [int]$a.TrackCount) {
                $skipped++
                Write-PnLog -Config $Config -Level 'WARN' -Event 'operator' -Batch $Manifest.BatchId -Album $a.RelPath `
                    -Message ("left quarantined: its staged input has $($audio.Count) of $($a.TrackCount) track(s), " +
                              "so it cannot be reprocessed from $($Config.PnInputDir)")
                continue
            }

            # The failed\ duplicate goes FIRST, so a later batch's retry source can never offer
            # an album that is pending again here.
            $entry = [System.IO.Path]::Combine([System.IO.Path]::Combine($Config.FailedDir, $Manifest.BatchId),
                                               (Get-PnStageRelPath -Source $src -RelPath $a.RelPath))
            if (Test-Path -LiteralPath $entry) {
                Remove-Item -LiteralPath $entry -Recurse -Force -ErrorAction Stop
                Remove-PnEmptyQuarantineParent -Config $Config -Path $entry
            }

            # ONE strike back, not a reset: with MaxQuarantineAttempts above 2 a retried album
            # can carry more than one earlier strike, and those stay. The stored reason is the
            # outage's own and is NOT carried over: a later real failure must not read as a
            # repeat of it.
            $qKey  = Get-PnQuarantineAttemptKey -RelPath $a.RelPath
            $qRel  = Get-PnAlbumRelease -TrackCount ([int]$a.TrackCount) -Bytes ([long]$a.Bytes)
            $qKeep = [int](Get-PnAttempt -Config $Config -Key $qKey -Phase 'quarantine' -Release $qRel) - 1
            if ($src -eq $script:PnRetrySource -and $qKeep -lt 1) { $qKeep = 1 }
            Clear-PnAttempt -Config $Config -Key $qKey
            for ($i = 1; $i -le $qKeep; $i++) {
                Add-PnAttempt -Config $Config -Key $qKey -Phase 'quarantine' -Release $qRel | Out-Null
            }

            $a.Status = 'pending'
            $a.PSObject.Properties.Remove('QuarantinedAfterPhase')
            $restored++
        }
    }
    finally {
        if ($restored -gt 0) { Save-PnManifest -Config $Config -Manifest $Manifest }
    }
    return [PSCustomObject]@{ Restored = $restored; Skipped = $skipped }
}

function Reset-PnSuspectOutput {
    <#
        Deletes the outbox copy of every album Collect marked RedoOutput, so Platinum Notes
        masters it again from scratch when `retry -Batch` rewinds the batch to Process.

        WHY. Collect stops for a mass shortfall and leaves every album where it is. Some of
        those outputs are short, and some PN still had OPEN -- half-written. PN skips any
        track whose output already exists, so on the re-run a truncated file would be kept,
        pass Collect's count and ship. The input in the inbox is untouched; this deletes
        only derived files.

        THROWS on a file that will not delete, naming it, BEFORE the batch is rewound: that
        is Platinum Notes still holding it, and the operator has to close PN first. A
        rewind that went ahead anyway would re-create exactly the truncated-output case.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Manifest
    )
    $n = 0
    foreach ($a in @($Manifest.Albums)) {
        if (-not ($a.PSObject.Properties['RedoOutput'] -and $a.RedoOutput)) { continue }
        $outDir = Get-PnSourceStagePath -InputDir $Config.PnOutputDir -Source (Get-PnAlbumSource -Album $a) -RelPath $a.RelPath
        if (Test-Path -LiteralPath $outDir) {
            try { Remove-Item -LiteralPath $outDir -Recurse -Force -ErrorAction Stop }
            catch {
                throw ("Could not clear the mastered output of '$($a.RelPath)' ($($_.Exception.Message)). " +
                       "Platinum Notes is probably still holding it: close Platinum Notes, then run retry -Batch again.")
            }
        }
        $a.PSObject.Properties.Remove('RedoOutput')
        $n++
        # Saved per album, so a throw on the next one cannot leave this one marked for a
        # directory that is already gone -- harmless, but it would be re-reported.
        Save-PnManifest -Config $Config -Manifest $Manifest
    }
    return $n
}

function ConvertTo-PnUtcTime {
    <#
        A round-tripped 'o' timestamp back as UTC, whatever ConvertFrom-Json made of it.

        ConvertFrom-Json PARSES an ISO-8601 string into a [datetime] on the way in, in
        Local kind -- measured in the PN watch view, where re-stringifying one dropped the
        zone and put the answer out by the machine's UTC offset at a 3,600x rate. So this
        must cope with both a [datetime] and the raw string, and must never assume the
        machine is on UTC.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][AllowNull()][object]$Value,
        [Parameter(Mandatory)][datetime]$Fallback
    )

    if ($null -eq $Value) { return $Fallback }
    if ($Value -is [datetime]) { return ([datetime]$Value).ToUniversalTime() }

    $s = [string]$Value
    if ([string]::IsNullOrWhiteSpace($s)) { return $Fallback }
    $out = [datetime]::MinValue
    $ok = [datetime]::TryParse($s, [System.Globalization.CultureInfo]::InvariantCulture,
                               [System.Globalization.DateTimeStyles]::RoundtripKind, [ref]$out)
    if ($ok) { return $out.ToUniversalTime() }
    return $Fallback
}

function Get-PnVerdictPath {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Path)
    return ([System.IO.Path]::Combine($Path, 'verdict.json'))
}

function Write-PnQuarantineVerdict {
    <#
        Written with the module's atomic file write, for the same reason the manifest and
        the counter tables are: a crash mid-quarantine must not be able to leave a torn
        record. A torn verdict is worse than no verdict -- it parses as nothing, which
        reads as "no record at all" and silently hands the album a fresh budget.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Path,
        [Parameter(Mandatory)][object]$Verdict
    )
    Write-PnFileAtomic -Path (Get-PnVerdictPath -Path $Path) `
                       -Content ($Verdict | ConvertTo-Json -Depth 4)
}

function Read-PnQuarantineVerdict {
    <#
        The verdict beside an entry, or $null when it has none.

        $null is not a failure: every entry quarantined before this feature has no verdict
        at all, and the caller reads that conservatively rather than condemning it unread.
        An unparseable one is read the same way for the same reason.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Path)

    $p = Get-PnVerdictPath -Path $Path
    if (-not (Test-Path -LiteralPath $p)) { return $null }
    try {
        $raw = Read-PnFileWithRetry -Path $p
        if ([string]::IsNullOrWhiteSpace($raw)) { return $null }
        return ($raw | ConvertFrom-Json)
    }
    catch { return $null }
}

function Get-PnQuarantineAttempt {
    <#
        How many times this album has been quarantined.

        THE ATTEMPT TABLE IS AUTHORITATIVE and the verdict.json mirror is never read back
        as truth -- but AN ENTRY THAT EXISTS IS ITSELF THE RECORD OF ONE QUARANTINE, so a
        table that says nothing reads as 1, not 0.

        That is not a rounding-up. Residue from before this feature carries no counter;
        reading it as 0 would hand it TWO retry passes where the design promises one, and
        would make MaxQuarantineAttempts = 1 -- the documented way to condemn existing
        residue without re-processing it -- offer every one of those albums a pass first.

        Release-keyed exactly as the pull counter is, so a different release arriving under
        the same Artist\Album does not inherit the dead one's budget. See Get-PnAlbumRelease.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$RelPath,
        [Parameter(Mandatory)][int]$TrackCount,
        [Parameter(Mandatory)][long]$Bytes
    )

    $n = Get-PnAttempt -Config $Config `
                       -Key (Get-PnQuarantineAttemptKey -RelPath $RelPath) -Phase 'quarantine' `
                       -Release (Get-PnAlbumRelease -TrackCount $TrackCount -Bytes $Bytes)
    if ($n -lt 1) { return 1 }
    return [int]$n
}

function Get-PnDirectorySize {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) { return [long]0 }
    return [long]((Get-ChildItem -LiteralPath $Path -File -Recurse -Force -ErrorAction SilentlyContinue |
                   Measure-Object -Property Length -Sum).Sum)
}

function Read-PnQuarantineEntry {
    <#
        One failed/ entry, read from the directory and its verdict.

        An entry with NO verdict is read CONSERVATIVELY: not permanent, so it gets its
        chance rather than being condemned unread, dated from the directory's own
        LastWriteTime, and with RelPath and Source recovered from the path -- everything
        below the batch id IS the staging path, and a leading _src_<source> segment is
        exactly what Get-PnStageRelPath put there. The same reading `retry -Album` already
        does when it restores an album to where it was staged.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Path,
        [Parameter(Mandatory)][string]$BatchId
    )

    $inDir  = [System.IO.Path]::Combine($Path, 'input')
    $outDir = [System.IO.Path]::Combine($Path, 'output')
    $v      = Read-PnQuarantineVerdict -Path $Path

    $when = (Get-Item -LiteralPath $Path).LastWriteTime.ToUniversalTime()
    $relPath = ''; $source = ''; $reason = ''; $permanent = $false
    if ($null -ne $v) {
        $relPath   = [string]$v.RelPath
        $source    = [string]$v.Source
        $reason    = [string]$v.Reason
        $permanent = [bool]$v.Permanent
        $when      = ConvertTo-PnUtcTime -Value $v.QuarantinedUtc -Fallback $when
    }

    if ([string]::IsNullOrWhiteSpace($relPath)) {
        $batchRoot = [System.IO.Path]::Combine($Config.FailedDir, $BatchId)
        $stageRel  = Get-PnAlbumKey -Root $batchRoot -Path $Path
        if ($stageRel -match '^_src_([^\\/]+)[\\/](.+)$') {
            if ([string]::IsNullOrWhiteSpace($source)) { $source = $Matches[1] }
            $relPath = $Matches[2]
        }
        else { $relPath = $stageRel }
    }

    # TrackCount and Bytes from input/ with Get-PnAlbumContent -- the same call the Local
    # seam's listing uses, so a retried album is measured exactly as an ordinary one.
    $content = Get-PnAlbumContent -Path $inDir
    $tracks  = @($content.AudioFiles).Count
    $bytes   = [long]$content.TotalBytes

    return [PSCustomObject]@{
        Path           = $Path
        BatchId        = $BatchId
        RelPath        = $relPath
        Source         = $source
        Reason         = $reason
        Permanent      = [bool]$permanent
        QuarantinedUtc = $when
        HasVerdict     = ($null -ne $v)
        InputDir       = $inDir
        OutputDir      = $outDir
        TrackCount     = $tracks
        Bytes          = $bytes
        # The WHOLE entry, both halves -- what the sweep reclaims, as distinct from Bytes,
        # which is what the batch would have to stage.
        TotalBytes     = (Get-PnDirectorySize -Path $Path)
        Attempts       = (Get-PnQuarantineAttempt -Config $Config -RelPath $relPath `
                             -TrackCount $tracks -Bytes $bytes)
    }
}

function Get-PnQuarantineEntry {
    <#
        Every album currently sitting in failed/.

        AN ENTRY IS A DIRECTORY HOLDING BOTH AN `input` AND AN `output` CHILD -- the pair
        Move-PnAlbumToFailed always creates, whether or not either had anything to save.
        Requiring both is also what stops an album genuinely NAMED 'input' being mistaken
        for one; a recursive search for directories called `input` would match the album
        itself and report its parent artist directory as the entry.

        orphaned-output-* is NOT an entry. Those carry no verdict and no album identity, so
        no counter can ever apply to them, and Invoke-PnCondemnedSweep deletes them on sight.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    $out  = New-Object System.Collections.ArrayList
    $root = [string]$Config['FailedDir']
    if ([string]::IsNullOrWhiteSpace($root) -or -not (Test-Path -LiteralPath $root)) { return @() }

    foreach ($batch in @(Get-ChildItem -LiteralPath $root -Directory -ErrorAction SilentlyContinue)) {
        if ($batch.Name -like 'orphaned-output-*') { continue }
        foreach ($d in @(Get-ChildItem -LiteralPath $batch.FullName -Directory -Recurse -ErrorAction SilentlyContinue)) {
            if (-not (Test-Path -LiteralPath ([System.IO.Path]::Combine($d.FullName, 'input'))))  { continue }
            if (-not (Test-Path -LiteralPath ([System.IO.Path]::Combine($d.FullName, 'output')))) { continue }
            [void]$out.Add((Read-PnQuarantineEntry -Config $Config -Path $d.FullName -BatchId $batch.Name))
        }
    }
    return @($out)
}

function Select-PnRetryCandidate {
    <#
        The failed/ entries a batch may offer, oldest quarantine first.

        Three conditions, all from the entry itself: not permanent, a quarantine count
        below MaxQuarantineAttempts, and an input/ half with audio in it.

        THE AUDIO CONDITION IS NOT PEDANTRY. An entry with an empty input/ would reach the
        manifest with TrackCount 0, and Collect's check is `found < TrackCount` -- so zero
        outputs against zero tracks PASSES, and Ship sends an empty directory. The
        condemned sweep deletes those on sight instead, because no retry can ever reach
        them.

        THE COLLISION RULE. Two origin stacks' copies of one `Artist\Album` are distinct
        entries -- keyed on (Source, RelPath) -- but they share ONE staged path, because
        this source hands an album its ORIGINAL RelPath. That is deliberate: nesting the
        batch id and the origin's own _src_ segment into the staging path would add ~45
        characters to every retried album, and MAX_PATH is precisely the constraint that
        pushed the staging trees to C:\pn\in. So only the OLDEST of a colliding set is
        offered in a given batch; the other is offered once the first has left.

        Sorted on the path as a tiebreak, so two entries stamped in the same instant are
        still ordered deterministically.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    $max = Get-PnMaxQuarantineAttempts -Config $Config
    $ok  = @(@(Get-PnQuarantineEntry -Config $Config) | Where-Object {
        (-not $_.Permanent) -and $_.TrackCount -gt 0 -and $_.Attempts -lt $max
    })

    $seen = @{}
    $out  = New-Object System.Collections.ArrayList
    foreach ($e in @($ok | Sort-Object -Property QuarantinedUtc, Path)) {
        $k = ([string]$e.RelPath).ToLowerInvariant()
        if ($seen.ContainsKey($k)) { continue }
        $seen[$k] = $true
        [void]$out.Add($e)
    }
    return @($out)
}

function Get-PnRetryEntryForRelPath {
    <#
        The one entry a retried album's RelPath refers to, or $null.

        DERIVED FROM DISK, and never from anything that outlives a scan. Pull can run
        against a transfer set built on a later tick than the Assemble that chose the album
        -- a watcher restart mid-batch, a fleet rebuild -- so an index held across phases
        would be empty or stale exactly when it was needed. Re-applying
        Select-PnRetryCandidate's ordering gives the same answer the listing gave, which is
        what makes the delete hit the entry that was pulled and not its collision twin.

        The retry transfer caches this for the duration of ONE scan (see its Index), which
        is a different thing: within a scan nothing changes an entry's path, and the walk
        this does is far too expensive to repeat per album.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$RelPath
    )
    return @(@(Select-PnRetryCandidate -Config $Config) |
             Where-Object { [string]$_.RelPath -eq $RelPath })[0]
}

function Remove-PnEmptyQuarantineParent {
    <#
        Deletes the husks an entry leaves above it -- the artist directory, the
        _src_<source> directory, the batch-id directory -- and stops at FailedDir itself.
        Without this, failed/ fills with empty shells the way /completed did before the
        empty-directory sweep.

        Directory.Delete with recursive:$false, NOT Remove-Item -Recurse: the OS itself
        refuses a directory that is not empty, so a quarantine written into a sibling path
        between the emptiness check and this call cannot be destroyed by it.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Path
    )

    # Both sides through GetFullPath before they are compared. In practice FailedDir is
    # already absolute (Path.Combine over Root) and $Path comes off Get-ChildItem's
    # FullName -- but this loop DELETES DIRECTORIES, and a prefix test is the only thing
    # stopping it walking out of failed\ and up the tree. It gets the strict comparison.
    $stop = [string]$Config.FailedDir
    if ([string]::IsNullOrWhiteSpace($stop)) { return }
    $stop = ([System.IO.Path]::GetFullPath($stop)).TrimEnd('\', '/')
    $cur  = [System.IO.Path]::GetDirectoryName([System.IO.Path]::GetFullPath($Path))
    while (-not [string]::IsNullOrWhiteSpace($cur)) {
        $c = $cur.TrimEnd('\', '/')
        if ($c -eq $stop) { break }
        if (-not $c.StartsWith($stop, [StringComparison]::OrdinalIgnoreCase)) { break }
        try { [System.IO.Directory]::Delete($cur, $false) } catch { break }
        $cur = [System.IO.Path]::GetDirectoryName($cur)
    }
}

function Remove-PnOrphanedOutput {
    <#
        failed\orphaned-output-* -- deleted on sight, whatever their age.

        Stage moves a dead batch's mastered outputs here when it finds PnOutputDir
        non-empty. They carry no verdict and no album identity, so no counter can apply to
        them and no batch can ever reprocess them: they are bytes that will never become
        anything. They hold only OUTPUTS -- the inputs they belonged to were either
        shipped or saved as their own quarantine entry -- so there is nothing here that
        exists nowhere else.

        NO AGE WINDOW, deliberately. This is a pipeline and anything sitting in it that
        cannot move is a blockage: FailedDir hangs off Root, which on the production box
        is the same volume that sizes every batch. A retention window would be storage
        held for something that will never happen.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [string]$BatchId = ''
    )

    $removed = 0; $bytes = [long]0; $failed = 0
    $root = [string]$Config['FailedDir']
    if ([string]::IsNullOrWhiteSpace($root) -or -not (Test-Path -LiteralPath $root)) {
        return [PSCustomObject]@{ Removed = 0; Bytes = [long]0; Failed = 0 }
    }

    foreach ($d in @(Get-ChildItem -LiteralPath $root -Directory -Filter 'orphaned-output-*' `
                                   -ErrorAction SilentlyContinue)) {
        $size = Get-PnDirectorySize -Path $d.FullName

        # THE RECORD IS WRITTEN BEFORE THE DELETE, the same rule as the condemned entries
        # above: a log write that threw after Remove-Item left no line saying the directory
        # went, and the throw escaped the sweep, taking its summary and alert with it. If
        # the record cannot be written, the directory waits for the next sweep.
        $held = Get-PnOrphanedAlbumList -Path $d.FullName
        $what = if ($held) { "; it held $held" } else { '' }
        try {
            Write-PnLog -Config $Config -Level 'WARN' -Event 'cleanup' -Batch $BatchId -Message (
                "deleted $($d.Name) ($([math]::Round($size/1GB, 2))GB): mastered output with no " +
                "album identity, which no batch can ever reprocess$what")
        }
        catch {
            $failed++
            continue
        }

        try { Remove-Item -LiteralPath $d.FullName -Recurse -Force -ErrorAction Stop }
        catch {
            # Corrects the "deleted" line just written; the next sweep writes it again.
            $failed++
            $msg = $_.Exception.Message
            try {
                Write-PnLog -Config $Config -Level 'WARN' -Event 'cleanup' -Batch $BatchId -Message (
                    "could NOT delete $($d.Name) after all; leaving it for the next sweep: $msg")
            }
            catch { }
            continue
        }
        $removed++; $bytes += $size
    }
    return [PSCustomObject]@{ Removed = $removed; Bytes = $bytes; Failed = $failed }
}

function Get-PnOrphanedAlbumList {
    <#
        Which album directories an orphaned-output tree holds, for the log.

        orphaned-output-* carries no album identity, and before 2.49.1 neither of its two
        log lines (moved at Stage, deleted at the sweep) said what was inside. Once the
        directory was gone, nothing recorded which albums' outputs it had held. Every
        directory holding at least one file counts, relative to the orphan root, sorted
        ordinally and capped. '' when it holds no files.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Path,
        [int]$MaxNames = 10
    )
    if (-not (Test-Path -LiteralPath $Path)) { return '' }
    $root = $Path.TrimEnd('\') + '\'
    $dirs = @{}
    foreach ($f in @(Get-ChildItem -LiteralPath $Path -File -Recurse -Force -ErrorAction SilentlyContinue)) {
        $dir = [string]$f.DirectoryName
        $rel = if ($dir.Length -gt $root.Length) { $dir.Substring($root.Length) } else { '.' }
        $dirs[$rel] = $true
    }
    if ($dirs.Count -eq 0) { return '' }
    $sorted = [string[]]@($dirs.Keys)
    [Array]::Sort($sorted, [System.StringComparer]::Ordinal)
    $shown = @($sorted | Select-Object -First $MaxNames | ForEach-Object { "'$_'" })
    $more  = if ($sorted.Count -gt $MaxNames) { " and $($sorted.Count - $MaxNames) more" } else { '' }
    return (($shown -join ', ') + $more)
}

function Invoke-PnCondemnedSweep {
    <#
        failed/ becomes a place albums LEAVE.

        Called from Housekeep after the staging trees are emptied -- the point where this
        batch's own quarantines have just been written and the watcher is already in a
        delete-and-heartbeat phase.

        THE WHOLE RULE, in one sentence: an entry that cannot be processed, or has run out
        of retries, goes. Nothing else keeps it.

          permanent            a MAX_PATH quarantine. The mastered path length does not
                               change between runs, so no retry could do anything but fail
                               identically -- it is deleted on its FIRST quarantine rather
                               than burning MaxQuarantineAttempts full Platinum Notes
                               passes to prove it.
          budget spent         it has had its retries and used them.
          no audio in input/   the retry source will never offer it (TrackCount 0 would
                               reach the manifest and make Collect's "expected N, found M"
                               check pass over an empty album), so no counter can ever
                               reach the budget.

        AN AGE LIMIT, AS A BACKSTOP (operator, 2026-10-07: "nothing should stay in failed\
        for too long"). This is a pipeline: anything sitting in it that cannot move is a
        blockage, and FailedDir hangs off Root -- on the production box, the same volume
        that sizes every batch. An album is either processed or it is deleted, and the route
        to deletion runs through its retries; FailedMaxAgeHours catches whatever that route
        misses.

        ONLY FOR ENTRIES THE RETRY SOURCE IS PASSING OVER, never for a backlog it is still
        draining. Age alone would delete albums that never had their retry: after an outage,
        or behind a pile bigger than one batch, the first batch takes only a batch's worth
        of the oldest entries, and every older one left would be condemned at its Housekeep
        -- the last copies, deleted for waiting (code review, 2026-10-07). So when the batch
        being retired carried retry albums, the backlog is moving and the age rule is off
        for this sweep. When it carried none while entries this old exist, nothing is
        picking them -- a collision twin, an album too big for any batch -- and that is
        what the limit is for. The sweep runs only from Housekeep, so an outage, which
        retires no batch, never reaches it at all.

        THAT MEANS THE LAST COPY. Pull deletes an album from its source the moment the
        local copy verifies, so by the time anything here fires, the failed/ entry is the
        only copy that exists. The WARN line per condemnation is the only record that will
        remain, which is why it names the album, the reason and the batch.

        BEST EFFORT PER ENTRY. A locked file fails that entry, is logged, and never fails
        the phase. Housekeep's contract is to leave the staging trees clean; this is
        maintenance hanging off it and must not be able to abandon a batch.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [object]$Manifest = $null
    )

    $max = Get-PnMaxQuarantineAttempts -Config $Config
    # 0 or less turns the age limit off.
    $maxAge = 0
    try { $maxAge = [int]$Config['FailedMaxAgeHours'] } catch { $maxAge = 0 }
    # Off while the retry source is draining a backlog: see the doc comment above.
    if ($maxAge -gt 0 -and $null -ne $Manifest -and
        @(@($Manifest.Albums) | Where-Object { (Get-PnAlbumSource -Album $_) -eq $script:PnRetrySource }).Count -gt 0) {
        $maxAge = 0
    }
    $now = [datetime]::UtcNow
    $batchId = ''
    if ($null -ne $Manifest) { $batchId = [string]$Manifest.BatchId }

    $n = 0; $bytes = [long]0; $stuck = 0
    $entries = @(Get-PnQuarantineEntry -Config $Config)

    # How many entries still share each RelPath, so a counter is cleared only when the
    # LAST of them goes. See "THE COUNTER GOES WITH THE ALBUM IT COUNTED" below.
    $remaining = @{}
    foreach ($e in $entries) {
        $k = ([string]$e.RelPath).ToLowerInvariant()
        if ($remaining.ContainsKey($k)) { $remaining[$k]++ } else { $remaining[$k] = 1 }
    }

    foreach ($e in $entries) {
        Write-PnHeartbeat -Config $Config -Activity 'housekeep'

        $why = ''
        if ($e.Permanent) {
            $why = ('the quarantine was permanent - retrying it could only fail ' +
                    'identically, so it gets no retries rather than wasting them')
        }
        elseif ($e.Attempts -ge $max) {
            $why = "$($e.Attempts) quarantine(s) against a budget of $max"
        }
        elseif ($e.TrackCount -le 0) {
            $why = 'there is no audio in its input half, so no batch can ever retry it'
        }
        elseif ($maxAge -gt 0 -and $e.QuarantinedUtc -lt $now.AddHours(-$maxAge)) {
            $why = ("it sat in failed\ for $([math]::Round(($now - $e.QuarantinedUtc).TotalHours)) h, past " +
                    "FailedMaxAgeHours ($maxAge), and the batch just retired took no retry albums, so " +
                    "nothing is picking it up")
        }
        if ($why -eq '') { continue }

        $size = [long]$e.TotalBytes
        $lastReason = $e.Reason
        if ([string]::IsNullOrWhiteSpace($lastReason)) { $lastReason = 'none recorded' }

        # THE RECORD IS WRITTEN BEFORE THE DELETE, NEVER AFTER. This line is the only record
        # that will remain of the album, so it has to exist before the album stops existing.
        # MEASURED on the 2026-09-28 live drive: the delete ran first, the log write after it
        # threw ("being used by another process"), and an album was destroyed with no record
        # anywhere. If the record cannot be written, nothing is deleted: the entry waits for
        # the next sweep, which is what a locked file already gets. Per album, at WARN,
        # naming the path, the budget and the last reason it failed.
        try {
            Write-PnLog -Config $Config -Level 'WARN' -Event 'cleanup' -Batch $batchId `
                -Album $e.RelPath -Message ("condemned and DELETED from failed\ - $why. " +
                    "Last reason: $lastReason. Source: $($e.Source), quarantined in batch " +
                    "$($e.BatchId), $([math]::Round($size/1MB, 1))MB reclaimed.")
        }
        catch {
            $stuck++
            continue
        }

        try { Remove-Item -LiteralPath $e.Path -Recurse -Force -ErrorAction Stop }
        catch {
            # A locked file -- Platinum Notes still holding an output -- is the real cause,
            # and the next Housekeep tries again. Counted so the caller can see it. This line
            # corrects the "DELETED" one just written; the next sweep writes that one again.
            $stuck++
            $msg = $_.Exception.Message
            try {
                Write-PnLog -Config $Config -Level 'WARN' -Event 'cleanup' -Batch $batchId `
                    -Album $e.RelPath -Message ("condemned, but it could NOT be deleted after all; " +
                        "leaving it for the next sweep: $msg")
            }
            catch { }
            continue
        }
        Remove-PnEmptyQuarantineParent -Config $Config -Path $e.Path
        $n++; $bytes += $size

        # THE COUNTER GOES WITH THE ALBUM IT COUNTED -- cleared here, per entry, and not in
        # a block after the loop that any throw above could skip. MEASURED on the
        # 2026-09-28 live drive: a throw mid-loop skipped that block and stranded
        # attempts-quarantine_Sergi Boal_Nylon & Turtle-*.psd1 in state\.
        #
        # Found by driving this against real Platinum Notes on 2026-09-12: failed\ came back
        # empty, both staging trees were clean, and state\ still held
        # attempts-quarantine_Fleet_Games-<hash>.psd1 reading `quarantine = 2` for an album
        # that no longer existed anywhere. Three things follow from leaving it:
        #
        #   * state\ grows one file per condemned album, for ever -- the same unbounded
        #     growth this sweep exists to stop, one directory over.
        #   * A LATER DOWNLOAD OF THE SAME ALBUM IS CONDEMNED ON SIGHT. Same tracks and bytes
        #     means the same release key, so Get-PnQuarantineAttempt reads the dead album's 2
        #     and the fresh copy is deleted at its FIRST quarantine with no retry at all.
        #   * Test-PnAnyAttemptRecorded stays true for ever, so Assemble runs its per-album
        #     pull filter across the whole source on every poll -- a cost that was only ever
        #     acceptable because it was supposed to be temporary.
        #
        # NOT CLEARED WHEN ANOTHER ENTRY STILL SHARES THE PATH. Two origins' copies of one
        # Artist\Album share a counter (see Get-PnQuarantineAttemptKey), so clearing it while
        # the second is still waiting would hand that one a budget it has already spent.
        $k = ([string]$e.RelPath).ToLowerInvariant()
        $remaining[$k]--
        if ($remaining[$k] -gt 0) { continue }
        try { Clear-PnAttempt -Config $Config -Key (Get-PnQuarantineAttemptKey -RelPath $e.RelPath) }
        catch {
            $msg = $_.Exception.Message
            try {
                Write-PnLog -Config $Config -Level 'WARN' -Event 'cleanup' -Batch $batchId `
                    -Album $e.RelPath -Message ("deleted the entry but could not clear its " +
                        "quarantine counter: $msg")
            }
            catch { }
        }
    }

    $orph = Remove-PnOrphanedOutput -Config $Config -BatchId $batchId
    $n     += [int]$orph.Removed
    $bytes += [long]$orph.Bytes
    $stuck += [int]$orph.Failed

    if ($n -gt 0) {
        Write-PnLog -Config $Config -Level 'INFO' -Event 'cleanup' -Batch $batchId -Message (
            "condemned sweep: removed $n entr(ies) from failed\, reclaiming " +
            "$([math]::Round($bytes/1GB, 2))GB")
        # ON THE AGGREGATE, never per album, and only when the count is non-zero. A bad run
        # can condemn hundreds at once and one ntfy push each is how an operator learns to
        # mute the channel -- which costs every future alert too. The log has the names.
        Add-PnPendingAlert -Config $Config -Message (
            "$n quarantined item(s) reached the end of their retry budget and were deleted " +
            "from failed\, freeing $([math]::Round($bytes/1GB, 2))GB. Every one is named in " +
            "today's log at WARN with its last failure reason.")
    }

    return [PSCustomObject]@{ Removed = $n; Bytes = $bytes; Failed = $stuck }
}
