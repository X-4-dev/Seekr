function Get-PnAudioExtension {
    return @('.wav', '.mp3', '.m4a', '.flac', '.aiff', '.aif')
}

function Get-PnAlbumDirectory {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Root)

    if (-not (Test-Path -LiteralPath $Root)) { return @() }

    $exts = Get-PnAudioExtension

    # A leaf album is any directory that DIRECTLY contains audio. Checking direct
    # children (not recursing) is what stops the parent artist directory from
    # also matching.
    $dirs = Get-ChildItem -LiteralPath $Root -Directory -Recurse -ErrorAction SilentlyContinue
    $result = foreach ($d in $dirs) {
        $hasAudio = Get-ChildItem -LiteralPath $d.FullName -File -ErrorAction SilentlyContinue |
                    Where-Object { $exts -contains $_.Extension.ToLower() } |
                    Select-Object -First 1
        if ($hasAudio) { $d }
    }

    return @($result | Sort-Object LastWriteTime | ForEach-Object { $_.FullName })
}

function Get-PnAlbumContent {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Path)

    $exts  = Get-PnAudioExtension
    $files = @(Get-ChildItem -LiteralPath $Path -File -ErrorAction SilentlyContinue)

    $audio = @($files | Where-Object { $exts -contains $_.Extension.ToLower() })
    $other = @($files | Where-Object { $exts -notcontains $_.Extension.ToLower() })

    return [PSCustomObject]@{
        AudioFiles = $audio
        OtherFiles = $other
        TotalBytes = [long](($files | Measure-Object -Property Length -Sum).Sum)
    }
}

function Get-PnAlbumKey {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Root,
        [Parameter(Mandatory)][string]$Path
    )

    $r = $Root.TrimEnd('\', '/')
    $p = $Path.TrimEnd('\', '/')
    if ($p.StartsWith($r, [StringComparison]::OrdinalIgnoreCase)) {
        return $p.Substring($r.Length).TrimStart('\', '/')
    }
    return (Split-Path $p -Leaf)
}

function Get-PnUnitName {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$AlbumKey)

    # The packing unit is the top-level entry under /completed: an artist directory
    # for nested layouts, the album itself for flat ones.
    # @() is load-bearing: a flat album key has one component, and an unrolled scalar
    # string would make $parts[0] index a CHARACTER ('S' out of 'Some Single').
    $parts = @($AlbumKey -split '[\\/]' | Where-Object { $_ -ne '' })
    if ($parts.Count -eq 0) { return $AlbumKey }
    return $parts[0]
}

function Group-PnPackingUnit {
    [CmdletBinding()]
    param([Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Albums)

    if ($Albums.Count -eq 0) { return @() }

    $groups = $Albums | Group-Object -Property { Get-PnUnitName -AlbumKey $_.RelPath }

    $units = foreach ($g in $groups) {
        [PSCustomObject]@{
            Name        = $g.Name
            Albums      = @($g.Group)
            TrackCount  = [int](($g.Group | Measure-Object -Property TrackCount -Sum).Sum)
            Bytes       = [long](($g.Group | Measure-Object -Property Bytes -Sum).Sum)
            OldestWrite = ($g.Group | Sort-Object LastWriteTime | Select-Object -First 1).LastWriteTime
        }
    }

    return @($units | Sort-Object OldestWrite)
}
