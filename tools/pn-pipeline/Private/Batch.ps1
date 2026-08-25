function New-PnBatchId {
    [CmdletBinding()]
    param([Parameter(Mandatory)][datetime]$Now)
    return $Now.ToString('yyyy-MM-ddTHHmm')
}

function Select-PnBatchUnit {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Units,
        [Parameter(Mandatory)][int]$TargetTracks,
        [Parameter(Mandatory)][long]$MaxBytes
    )

    if ($Units.Count -eq 0) { return @() }

    $chosen = New-Object System.Collections.ArrayList
    $tracks = 0
    $bytes  = [long]0

    foreach ($u in $Units) {
        # An artist is never split. A unit that alone exceeds a limit becomes a solo
        # batch, because an oversized batch is better than a broken artist.
        if ($chosen.Count -eq 0) {
            [void]$chosen.Add($u)
            $tracks = [int]$u.TrackCount
            $bytes  = [long]$u.Bytes
            continue
        }
        $nextTracks = $tracks + [int]$u.TrackCount
        $nextBytes  = $bytes + [long]$u.Bytes
        if ($nextTracks -gt $TargetTracks) { break }
        if ($nextBytes  -gt $MaxBytes)     { break }
        [void]$chosen.Add($u)
        $tracks = $nextTracks
        $bytes  = $nextBytes
    }

    return @($chosen)
}

function Get-PnBoundedBatchUnit {
    <#
        Builds a batch by enumerating top-level entries one at a time and stopping as
        soon as the next one will not fit -- rather than listing the whole of
        CompletedPath and then selecting from it.

        The full listing exists only to support oldest-first ordering, which costs one
        SFTP round trip per directory across the entire backlog: measured at ~0.83s per
        directory over ~1,100 directories, that is ~16 minutes before EVERY batch, and it
        grows with the backlog rather than with the batch. Enumeration order is whatever
        the server returns; nothing starves, because Pull deletes what it takes and the
        head of the list is therefore always consumed.

        The one invariant that constrains stopping early: a packing unit is a top-level
        entry (Get-PnUnitName takes $parts[0]) and is never split, so a unit must be
        enumerated in full before it can be accepted. Descending one top-level entry at
        a time satisfies that by construction.

        Selection semantics match Select-PnBatchUnit exactly: always take at least one
        unit even if it alone is oversized, and STOP at the first unit that does not fit
        rather than skipping it for a smaller one.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Transfer,
        # Called once per top-level entry with (scanned, units, tracks, bytes). Optional so
        # this stays a pure function for the tests; Assemble supplies the throttled logger.
        [scriptblock]$OnProgress
    )

    $targetTracks = [int]$Config.BatchTargetTracks
    $maxBytes     = [long]$Config.BatchMaxGB * 1GB

    $chosen = New-Object System.Collections.ArrayList
    $tracks = 0
    $bytes  = [long]0

    $scanned = 0
    foreach ($name in @($Transfer.ListUnitNames())) {
        $scanned++
        if ($OnProgress) { & $OnProgress $scanned $chosen.Count $tracks $bytes }
        $albums = @($Transfer.ListUnitAlbums($name))

        # The attempt filter has to run HERE, not over a finished listing: a unit
        # quarantined by record would otherwise sit at the head of the enumeration and
        # consume batch slots on every cycle.
        $albums = @($albums | Where-Object {
            -not (Test-PnAttemptExceeded -Config $Config -Key $_.RelPath -Phase 'pull')
        })
        if ($albums.Count -eq 0) { continue }

        # Reuse the real aggregation so OldestWrite and the sums cannot drift from
        # what the full-listing path produces. All albums share one top-level entry,
        # so this is always exactly one unit.
        $unit = @(Group-PnPackingUnit -Albums $albums)[0]

        if ($chosen.Count -eq 0) {
            [void]$chosen.Add($unit)
            $tracks = [int]$unit.TrackCount
            $bytes  = [long]$unit.Bytes
            continue
        }
        if (($tracks + [int]$unit.TrackCount) -gt $targetTracks) { break }
        if (($bytes  + [long]$unit.Bytes)     -gt $maxBytes)     { break }

        [void]$chosen.Add($unit)
        $tracks += [int]$unit.TrackCount
        $bytes  += [long]$unit.Bytes
    }

    return @($chosen)
}

function New-PnManifest {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$BatchId,
        [Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Units,
        [Parameter(Mandatory)][datetime]$Now
    )

    $albums = New-Object System.Collections.ArrayList
    foreach ($u in $Units) {
        foreach ($a in @($u.Albums)) {
            [void]$albums.Add([PSCustomObject]@{
                RelPath    = $a.RelPath
                TrackCount = [int]$a.TrackCount
                Bytes      = [long]$a.Bytes
                Status     = 'pending'
            })
        }
    }

    return [PSCustomObject]@{
        BatchId    = $BatchId
        Phase      = 'assembled'
        CreatedUtc = $Now.ToUniversalTime().ToString('o')
        Albums     = @($albums)
    }
}

function Get-PnBatchDir {
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$BatchId
    )
    return ([System.IO.Path]::Combine($Config.BatchesDir, $BatchId))
}

function Get-PnManifestPath {
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$BatchId
    )
    return ([System.IO.Path]::Combine((Get-PnBatchDir -Config $Config -BatchId $BatchId), 'manifest.json'))
}

function Save-PnManifest {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Manifest
    )
    $dir = Get-PnBatchDir -Config $Config -BatchId $Manifest.BatchId
    if (-not (Test-Path -LiteralPath $dir)) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }

    # Force Albums to serialise as a JSON array even when it holds one element or none:
    # ConvertTo-Json emits a bare object for a single-element array, and Get-PnManifest
    # would then hand callers something they cannot index.
    $shaped = [PSCustomObject]@{
        BatchId    = $Manifest.BatchId
        Phase      = $Manifest.Phase
        CreatedUtc = $Manifest.CreatedUtc
        Albums     = [object[]]@($Manifest.Albums)
    }

    # Depth 5 is enough for manifest -> Albums -> properties and keeps the file readable.
    #
    # Atomic, not Set-Content: `status`, `watch` and `pn-report` all read this file from
    # another process while the watcher writes it. An in-place write refused those readers
    # outright ("used by another process") and, worse, handed some of them a half-written
    # album list that parsed cleanly. See Private/Atomic.ps1.
    Write-PnFileAtomic `
        -Path    (Get-PnManifestPath -Config $Config -BatchId $Manifest.BatchId) `
        -Content ($shaped | ConvertTo-Json -Depth 5)
}

function Get-PnManifest {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$BatchId
    )
    $path = Get-PnManifestPath -Config $Config -BatchId $BatchId
    $raw  = Read-PnFileWithRetry -Path $path
    if ($null -eq $raw) { return $null }
    if ([string]::IsNullOrWhiteSpace($raw)) {
        # Absent means "no such batch"; empty means the file is corrupt. Returning $null
        # for the second would tell Get-PnActiveManifest the batch is not running.
        throw "Manifest is empty: $path"
    }
    $m = $raw | ConvertFrom-Json

    # ConvertFrom-Json yields $null for an empty array and a bare object for a
    # one-element one; normalise so callers can always enumerate .Albums.
    $albums = @()
    if ($null -ne $m.Albums) { $albums = [object[]]@($m.Albums) }
    $m | Add-Member -NotePropertyName Albums -NotePropertyValue $albums -Force

    return $m
}

function Get-PnActiveManifest {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    if (-not (Test-Path -LiteralPath $Config.BatchesDir)) { return $null }

    $dirs = @(Get-ChildItem -LiteralPath $Config.BatchesDir -Directory -ErrorAction SilentlyContinue |
              Sort-Object Name -Descending)
    foreach ($d in $dirs) {
        $m = Get-PnManifest -Config $Config -BatchId $d.Name
        if ($null -ne $m -and $m.Phase -ne 'done') { return $m }
    }
    return $null
}

function Set-PnManifestPhase {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Manifest,
        [Parameter(Mandatory)]
        [ValidateSet('assembled','pulled','staged','processed','collected','shipped','done')]
        [string]$Phase
    )
    $Manifest.Phase = $Phase
    Save-PnManifest -Config $Config -Manifest $Manifest
}

function Set-PnAlbumStatus {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Manifest,
        [Parameter(Mandatory)][string]$RelPath,
        [Parameter(Mandatory)][ValidateSet('pending','shipped','quarantined')][string]$Status
    )
    foreach ($a in @($Manifest.Albums)) {
        if ($a.RelPath -eq $RelPath) { $a.Status = $Status }
    }
    Save-PnManifest -Config $Config -Manifest $Manifest
}
