<#
    Removing the directory shells Pull leaves behind in CompletedPath.

    Pull deletes the album directory it took and nothing above it, so once the pipeline has
    consumed a whole unit its artist directory stays there, empty. That is not only untidy:
    Get-PnBoundedBatchUnit lists EVERY top-level entry on every tick, and ListUnitAlbums on
    an empty one still costs an SFTP round trip -- ~0.83s measured -- so each shell is a
    permanent tax on every future Assemble, and they accumulate.

    WHAT THIS DELIBERATELY DOES NOT DO is walk CompletedPath. A complete answer needs one
    listing per directory in the tree, which is the ~16 minute enumeration that
    Private/Batch.ps1 exists to avoid, and its cost grows with the backlog rather than with
    the batch. So the sweep is bounded the same way Assemble is:

      * the units this batch consumed get a thorough bottom-up descent. They are expected
        to be empty, so that is about one listing each;
      * every other top-level entry is followed only while it holds no files, and is
        abandoned the moment one turns up. A live artist answers on its second listing --
        its first album holds audio -- so a populated source costs roughly two round trips
        per top-level entry. A PURE shell holds no file at any depth and is followed to
        the bottom, which is what reclaims the `Artist\Album\` skeletons left behind by
        batches that ran before this existed.

    The gap that buys: an empty directory sitting beside a populated one, inside an entry
    the batch did not consume, survives until that entry empties. Closing it means the
    full walk on every batch, which is not worth it.

    Nothing here removes a file, and CompletedPath itself is never a candidate.
#>

function Remove-PnEmptyShellTree {
    <#
        For an entry the batch did NOT consume. Descends only while everything it has seen
        so far is a directory, and abandons the whole entry the moment it meets a file.

        That single rule is what keeps the sweep bounded. A live artist directory answers
        on its second listing -- its first album holds audio -- so a populated source costs
        about two round trips per top-level entry rather than the one-per-directory walk
        Get-PnBoundedBatchUnit was written to avoid. A PURE shell, which is what an earlier
        batch leaves behind, holds no files at any depth and so is followed to the bottom
        and reclaimed however deep it goes.

        The gap it accepts: an empty directory sitting beside a populated one, inside an
        entry the batch did not consume, survives. It is reclaimed as soon as that entry
        empties, and chasing it now would cost the full walk on every batch.

        Returns $true when $RelPath itself was removed.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][object]$Transfer,
        [Parameter(Mandatory)][string]$RelPath,
        [Parameter(Mandatory)][hashtable]$Tally
    )

    $children = @($Transfer.ListRemoteChildren($RelPath))
    if (@($children | Where-Object { -not $_.IsDirectory }).Count -gt 0) { return $false }

    foreach ($c in @($children)) {
        $child = Join-PnRelPath -Parent $RelPath -Child $c.Name
        if (-not (Remove-PnEmptyShellTree -Transfer $Transfer -RelPath $child -Tally $Tally)) {
            # A child survived, so this directory cannot go and nothing below it is worth
            # following: the file that stopped the child stops the whole entry.
            return $false
        }
    }

    if ($Transfer.RemoveRemoteDirectory($RelPath)) {
        $Tally.Removed++
        return $true
    }
    $Tally.Failed++
    return $false
}

function Remove-PnEmptySourceTree {
    <#
        Depth-first, so a nested shell collapses bottom-up in a single pass: the album
        directory goes, which makes the artist directory empty, which then goes too.

        Returns $true when $RelPath itself was removed, so the caller knows to re-check.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][object]$Transfer,
        [Parameter(Mandatory)][string]$RelPath,
        [Parameter(Mandatory)][hashtable]$Tally
    )

    $children   = @($Transfer.ListRemoteChildren($RelPath))
    $removedAny = $false

    foreach ($c in @($children | Where-Object { $_.IsDirectory })) {
        $child = Join-PnRelPath -Parent $RelPath -Child $c.Name
        if (Remove-PnEmptySourceTree -Transfer $Transfer -RelPath $child -Tally $Tally) {
            $removedAny = $true
        }
    }

    # Only re-list when a child actually went, so the common case -- an empty shell with
    # nothing under it -- costs exactly one listing.
    if ($removedAny) { $children = @($Transfer.ListRemoteChildren($RelPath)) }

    if (@($children).Count -gt 0) { return $false }

    # This listing is the emptiness check, and it is the last thing before the removal on
    # purpose: on the WinSCP side the removal is recursive, so the window between the two
    # is the only thing protecting a download that lands in the meantime.
    if ($Transfer.RemoveRemoteDirectory($RelPath)) {
        $Tally.Removed++
        return $true
    }
    $Tally.Failed++
    return $false
}

function Remove-PnEmptySourceDirectory {
    <#
        Sweeps EVERY source's completed root.

        $DeepRoots maps source name -> the top-level entries THAT source contributed to
        the batch. One flat list across a fleet would hand stack2's roots to stack1 and
        make each sweep descend directories that stack never had.

        A source that will not answer is SKIPPED and named, not fatal: housekeeping
        must never be the thing that fails a batch whose albums all shipped.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][Alias('Transfer')][object]$TransferSet,
        [object]$DeepRoots = @{}
    )

    # A single transfer is a one-source fleet named 'default'. A FLAT DeepRoots list --
    # what every caller passed before this -- is that one source's roots, so it is
    # accepted as such rather than silently ignored, which would make the sweep stop
    # descending and quietly leave every consumed directory behind.
    $TransferSet = ConvertTo-PnTransferSet -InputObject $TransferSet
    if ($DeepRoots -isnot [hashtable]) {
        $DeepRoots = @{ 'default' = @($DeepRoots) }
    }

    $removed = 0
    $failed  = 0
    $skipped = New-Object System.Collections.ArrayList

    foreach ($name in @($TransferSet.SourceNames())) {
        try {
            $roots = @()
            if ($DeepRoots.ContainsKey($name)) { $roots = @($DeepRoots[$name]) }
            $r = Remove-PnEmptySourceDirectoryForSource -Transfer ($TransferSet.Source($name)) `
                                                        -DeepRoots $roots
            $removed += [int]$r.Removed
            $failed  += [int]$r.Failed
        }
        catch { [void]$skipped.Add([string]$name) }
    }

    return [PSCustomObject]@{ Removed = $removed; Failed = $failed; Skipped = @($skipped) }
}

function Remove-PnEmptySourceDirectoryForSource {
    <#
        One source's completed root. $DeepRoots names the top-level entries this batch
        consumed FROM THIS SOURCE -- the ones worth descending into. Everything else is
        checked one level deep.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][object]$Transfer,
        [string[]]$DeepRoots = @()
    )

    $tally = @{ Removed = 0; Failed = 0 }

    $deep = @{}
    foreach ($d in @($DeepRoots)) {
        if (-not [string]::IsNullOrWhiteSpace($d)) { $deep[$d] = $true }
    }

    # One session for the whole sweep. The WinSCP transfer's OpenSession builds a NEW SSH
    # session on every call and disposes it at the end, which is right for a phase that
    # makes one big call and wrong for a sweep that makes one small call per directory --
    # it would pay a full handshake per directory. BeginSourceScan pins a session the
    # primitives reuse; the Local transfer implements it as a no-op.
    $Transfer.BeginSourceScan()
    try {
        # One command if the server can run it. `find -type d -empty -delete` collapses a
        # nested shell bottom-up in a single pass, which is what the walk below does at one
        # round trip per directory -- ~32s of an 85s batch on the dev link, and it scales
        # with round-trip time.
        #
        # It is deliberately WIDER than the walk: it reclaims an empty directory anywhere
        # under the source, where the walk abandons an unconsumed entry at the first file
        # it meets. That narrowness only ever existed to bound round trips, and one command
        # has none to bound. $DeepRoots is therefore not needed on this path -- everything
        # is descended, consumed or not.
        if ($Transfer.PSObject.Methods['TrySweepEmptySourceDirectories']) {
            $fast = $null
            try { $fast = $Transfer.TrySweepEmptySourceDirectories() } catch { $fast = $null }
            if ($null -ne $fast) {
                return [PSCustomObject]@{ Removed = [int]$fast.Removed; Failed = [int]$fast.Failed }
            }
        }

        foreach ($name in @($Transfer.ListUnitNames())) {
            if ($deep.ContainsKey($name)) {
                [void](Remove-PnEmptySourceTree -Transfer $Transfer -RelPath $name -Tally $tally)
                continue
            }

            [void](Remove-PnEmptyShellTree -Transfer $Transfer -RelPath $name -Tally $tally)
        }
    }
    finally { $Transfer.EndSourceScan() }

    return [PSCustomObject]@{ Removed = $tally.Removed; Failed = $tally.Failed }
}
