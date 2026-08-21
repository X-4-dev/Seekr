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

function Test-PnQuietPeriodElapsed {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Units,
        [Parameter(Mandatory)][int]$QuietPeriodMinutes,
        [Parameter(Mandatory)][datetime]$Now
    )

    if ($Units.Count -eq 0) { return $false }

    $newest = ($Units | Sort-Object OldestWrite -Descending | Select-Object -First 1).OldestWrite
    return (($Now - $newest).TotalMinutes -ge $QuietPeriodMinutes)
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
    $shaped | ConvertTo-Json -Depth 5 |
        Set-Content -LiteralPath (Get-PnManifestPath -Config $Config -BatchId $Manifest.BatchId) -Encoding UTF8
}

function Get-PnManifest {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$BatchId
    )
    $path = Get-PnManifestPath -Config $Config -BatchId $BatchId
    if (-not (Test-Path -LiteralPath $path)) { return $null }
    $m = Get-Content -LiteralPath $path -Raw | ConvertFrom-Json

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
