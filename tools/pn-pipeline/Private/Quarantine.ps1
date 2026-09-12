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
        no counter can ever apply to them, and Invoke-PnCondemnedSweep handles them on age.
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
        outputs against zero tracks PASSES, and Ship sends an empty directory. The sweep
        deals with those separately, on age, because their output/ half may still hold
        mastered audio nothing ever shipped.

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

        DERIVED FROM DISK EVERY TIME, never cached. Pull can run against a transfer set
        built on a later tick than the Assemble that chose the album -- a watcher restart
        mid-batch, a fleet rebuild -- so an index held in memory would be empty exactly
        when it was needed. Re-applying Select-PnRetryCandidate's ordering gives the same
        answer the listing gave, which is what makes the delete hit the entry that was
        pulled and not its collision twin.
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

    $stop = ([string]$Config.FailedDir).TrimEnd('\', '/')
    if ([string]::IsNullOrWhiteSpace($stop)) { return }
    $cur = [System.IO.Path]::GetDirectoryName($Path)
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
        failed\orphaned-output-* on AGE alone.

        Stage moves a dead batch's mastered outputs here when it finds PnOutputDir
        non-empty, and they carry no verdict and no album identity -- so no counter can
        apply to them and the retry budget has nothing to say. They hold only outputs; the
        inputs they belonged to were either shipped or saved as their own quarantine entry.
        LogRetentionDays is the window already configured for "how long is this worth
        keeping", and reusing it means there is not a second retention knob to get wrong.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][datetime]$Cutoff,
        [string]$BatchId = ''
    )

    $removed = 0; $bytes = [long]0; $failed = 0
    $root = [string]$Config['FailedDir']
    if ([string]::IsNullOrWhiteSpace($root) -or -not (Test-Path -LiteralPath $root)) {
        return [PSCustomObject]@{ Removed = 0; Bytes = [long]0; Failed = 0 }
    }

    foreach ($d in @(Get-ChildItem -LiteralPath $root -Directory -Filter 'orphaned-output-*' `
                                   -ErrorAction SilentlyContinue)) {
        if ($d.LastWriteTime.ToUniversalTime() -ge $Cutoff) { continue }
        $size = Get-PnDirectorySize -Path $d.FullName
        try { Remove-Item -LiteralPath $d.FullName -Recurse -Force -ErrorAction Stop }
        catch {
            $failed++
            Write-PnLog -Config $Config -Level 'WARN' -Event 'cleanup' -Batch $BatchId -Message (
                "could not delete $($d.Name): $($_.Exception.Message)")
            continue
        }
        Write-PnLog -Config $Config -Level 'WARN' -Event 'cleanup' -Batch $BatchId -Message (
            "deleted $($d.Name) ($([math]::Round($size/1GB, 2))GB): mastered output with no " +
            "album identity, older than LogRetentionDays ($($Config.LogRetentionDays))")
        $removed++; $bytes += $size
    }
    return [PSCustomObject]@{ Removed = $removed; Bytes = $bytes; Failed = $failed }
}

function Invoke-PnCondemnedSweep {
    <#
        failed/ becomes a place albums LEAVE.

        Called from Housekeep after the staging trees are emptied -- the point where this
        batch's own quarantines have just been written and the watcher is already in a
        delete-and-heartbeat phase.

        An entry goes when it is permanent, or when its quarantine counter has reached
        MaxQuarantineAttempts. One more class goes on AGE: an entry with no audio in its
        input/ can never be offered by the retry source, so no counter will ever reach the
        budget and it would sit here for ever -- the unbounded growth this exists to
        remove, reached by the one path the budget cannot see. Age rather than at once,
        because its output/ half may still hold mastered audio nothing ever shipped.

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
    $cut = (Get-Date).ToUniversalTime().AddDays(-1 * [int]$Config['LogRetentionDays'])
    $batchId = ''
    if ($null -ne $Manifest) { $batchId = [string]$Manifest.BatchId }

    $n = 0; $bytes = [long]0; $stuck = 0
    foreach ($e in @(Get-PnQuarantineEntry -Config $Config)) {
        Write-PnHeartbeat -Config $Config -Activity 'housekeep'

        $why = ''
        if ($e.Permanent) {
            $why = 'the quarantine was permanent - retrying it could only fail identically'
        }
        elseif ($e.Attempts -ge $max) {
            $why = "$($e.Attempts) quarantine(s) against a budget of $max"
        }
        elseif ($e.TrackCount -le 0 -and $e.QuarantinedUtc -lt $cut) {
            $why = ("there is no audio in its input half, so no batch can ever retry it, " +
                    "and it is older than LogRetentionDays ($($Config.LogRetentionDays))")
        }
        if ($why -eq '') { continue }

        $size = [long]$e.TotalBytes
        try { Remove-Item -LiteralPath $e.Path -Recurse -Force -ErrorAction Stop }
        catch {
            # A locked file -- Platinum Notes still holding an output -- is the real cause,
            # and the next Housekeep tries again. Counted so the caller can see it.
            $stuck++
            Write-PnLog -Config $Config -Level 'WARN' -Event 'cleanup' -Batch $batchId `
                -Album $e.RelPath -Message ("condemned, but it could not be deleted; " +
                    "leaving it for the next sweep: $($_.Exception.Message)")
            continue
        }
        Remove-PnEmptyQuarantineParent -Config $Config -Path $e.Path

        # THE LAST MOMENT THIS ALBUM EXISTS ANYWHERE, so this line is the only record that
        # will remain of it. Per album, at WARN, naming the path, the budget and the last
        # reason it failed.
        $lastReason = $e.Reason
        if ([string]::IsNullOrWhiteSpace($lastReason)) { $lastReason = 'none recorded' }
        Write-PnLog -Config $Config -Level 'WARN' -Event 'cleanup' -Batch $batchId `
            -Album $e.RelPath -Message ("condemned and DELETED from failed\ - $why. " +
                "Last reason: $lastReason. Source: $($e.Source), quarantined in batch " +
                "$($e.BatchId), $([math]::Round($size/1MB, 1))MB reclaimed.")
        $n++; $bytes += $size
    }

    $orph = Remove-PnOrphanedOutput -Config $Config -Cutoff $cut -BatchId $batchId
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
