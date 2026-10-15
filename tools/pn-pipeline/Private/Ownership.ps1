<#
    RULE 2: NOTHING NO BATCH OWNS (2.53.0, spec 3.2).

    The staging trees used to be treated as wholly the active batch's: Stage moved stray
    output aside, ADD FOLDER mastered stray input, Process counted it, and Housekeep would
    have deleted it -- the only copy of 737 albums on 2026-10-14. Now every audio file in the
    inbox and every *_pn.* in the outbox must sit DIRECTLY in an album folder of the active
    batch, whatever that album's status. Anything else stops the pipeline and is named.

    THE BATCH MARKER. PnInputDir\.pn-batch.json is the manifest written beside the files it
    describes (Save-PnStagingMarker, Batch.ps1). It survives a lost Root, which is what lets
    `pn-pipeline.ps1 adopt` put the batch back.
#>

function Resolve-PnDirectoryPath {
    <#
        A directory's LONG, absolute path, without a trailing separator. Get-ChildItem reports
        long paths, so an 8.3 root in the config (C:\Users\ADMINI~1\...) would match no file
        to its folder; diagnose-strays.ps1 measured the same on the production box.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Path)
    if ([System.IO.Directory]::Exists($Path)) {
        return (Get-Item -LiteralPath $Path -Force).FullName.TrimEnd('\', '/')
    }
    return ([System.IO.Path]::GetFullPath($Path)).TrimEnd('\', '/')
}

function Get-PnRelativePath {
    <#
        $Path relative to $Root. THROWS when $Path is not under $Root -- unlike Get-PnAlbumKey,
        which falls back to the leaf name, a guess this file must never make.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Root,
        [Parameter(Mandatory)][string]$Path
    )
    $r = Resolve-PnDirectoryPath -Path $Root
    $p = [System.IO.Path]::GetFullPath($Path)
    if (-not $p.StartsWith($r + '\', [StringComparison]::OrdinalIgnoreCase)) {
        throw "'$Path' is not under '$Root'."
    }
    return $p.Substring($r.Length + 1)
}

function Get-PnStagingMarkerPath {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    return ([System.IO.Path]::Combine([string]$Config.PnInputDir, '.pn-batch.json'))
}

function Read-PnStagingMarker {
    <#
        The marker's manifest, or $null when there is none. THROWS when one is there but
        cannot be read, parsed, or names no batch: a marker is evidence of a batch, and "no
        marker" would be the one wrong answer.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    # A hand-built config with no PnInputDir stages nothing: never read a relative path.
    if ([string]::IsNullOrWhiteSpace([string]$Config['PnInputDir'])) { return $null }
    $p   = Get-PnStagingMarkerPath -Config $Config
    $raw = Read-PnFileWithRetry -Path $p
    if ($null -eq $raw) { return $null }
    if ([string]::IsNullOrWhiteSpace($raw)) { throw "the batch marker $p is empty" }
    $m = $raw | ConvertFrom-Json
    if ([string]::IsNullOrWhiteSpace([string]$m.BatchId)) { throw "the batch marker $p names no batch" }
    return $m
}

function Get-PnStagingOwnership {
    <#
        What in the staging trees no album of $Manifest owns. Read-only.

          inbox    every audio file (Get-PnAudioExtension) directly in an album's stage folder
          outbox   every *_pn.* directly in an album's output folder

        ANY STATUS OWNS ITS FOLDER: shipped and quarantined albums keep their files until
        Housekeep. Everything else -- the marker, cover art, empty folders -- is not counted.

        A TREE THAT CANNOT BE LISTED IS NOT CLEAN. Error names the first folder that failed.
        Strays are full folder paths, ordinal-sorted, so the first is stable between checks
        and the stop key does not change while nothing does.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][AllowNull()][object]$Manifest
    )
    $owned = @{}
    if ($null -ne $Manifest) {
        foreach ($a in @($Manifest.Albums)) {
            $rel = (Get-PnStageRelPath -Source (Get-PnAlbumSource -Album $a) -RelPath ([string]$a.RelPath)).TrimEnd('\', '/').ToLowerInvariant()
            $owned["in|$rel"]  = $true
            $owned["out|$rel"] = $true
        }
    }

    $exts   = Get-PnAudioExtension
    $strays = @{}
    $err    = ''
    foreach ($tree in @(@{ Tag = 'in';  Root = [string]$Config['PnInputDir'] },
                        @{ Tag = 'out'; Root = [string]$Config['PnOutputDir'] })) {
        if ([string]::IsNullOrWhiteSpace($tree.Root) -or -not [System.IO.Directory]::Exists($tree.Root)) { continue }
        $root = Resolve-PnDirectoryPath -Path $tree.Root
        $listErr = $null
        $all = @(Get-ChildItem -LiteralPath $root -File -Recurse -Force -ErrorAction SilentlyContinue -ErrorVariable listErr)
        if (@($listErr).Count -gt 0 -and -not $err) {
            $first = @($listErr)[0]
            $what  = [string]$first.TargetObject
            if ([string]::IsNullOrWhiteSpace($what)) { $what = $root }
            $err = "could not list '$what': $($first.Exception.Message)"
        }
        foreach ($f in $all) {
            if ($tree.Tag -eq 'in') {
                if ($exts -notcontains $f.Extension.ToLowerInvariant()) { continue }
            }
            elseif ($f.Name -notlike '*_pn.*') { continue }
            $dir = ([string]$f.DirectoryName).TrimEnd('\', '/')
            $rel = ''
            if ($dir.Length -gt $root.Length) { $rel = $dir.Substring($root.Length + 1) }
            if ($owned.ContainsKey("$($tree.Tag)|$($rel.ToLowerInvariant())")) { continue }
            $strays[$dir] = $true
        }
    }
    $sorted = [string[]]@($strays.Keys)
    [Array]::Sort($sorted, [StringComparer]::Ordinal)
    return [PSCustomObject]@{ Strays = @($sorted); Error = $err }
}

function Get-PnOwnershipStop {
    <#
        $null when the staging trees hold nothing the active batch ($Manifest, or $null) does
        not own; otherwise { Key; Message } naming the case (spec 3.2):

          marker, its manifest missing   manifest-missing:<batch>, pointing at adopt
          marker for the active batch    "also hold N folder(s) it does not own"
          marker for another batch       those folders belong to it; revive it or move them
          no marker                      "belong to no batch"
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][AllowNull()][object]$Manifest
    )
    $in  = [string]$Config['PnInputDir']
    $out = [string]$Config['PnOutputDir']
    $activeId = ''
    if ($null -ne $Manifest) { $activeId = [string]$Manifest.BatchId }

    $marker = $null
    try { $marker = Read-PnStagingMarker -Config $Config }
    catch {
        return [PSCustomObject]@{ Key = 'strays:marker'; Message = (
            "The batch marker in $in cannot be read ($($_.Exception.Message)). Nothing runs until it can: " +
            "fix it or move it out, then pn-control start.") }
    }
    $markerId = ''
    if ($null -ne $marker) { $markerId = [string]$marker.BatchId }

    $markerManifest = $null
    if ($markerId -and $markerId -ne $activeId) {
        $markerManifest = Get-PnManifest -Config $Config -BatchId $markerId
        if ($null -eq $markerManifest) {
            $n = @($marker.Albums).Count
            return [PSCustomObject]@{ Key = "manifest-missing:$markerId"; Message = (
                "Batch $markerId's manifest is missing; its $n album(s) are still staged in $in. " +
                "Run 'pn-pipeline.ps1 adopt' to restore it.") }
        }
    }

    $own = Get-PnStagingOwnership -Config $Config -Manifest $Manifest
    if ($own.Error) {
        return [PSCustomObject]@{ Key = 'strays:unlistable'; Message = (
            "The staging trees cannot be checked: $($own.Error). Nothing runs until they can be listed in full.") }
    }
    $s = @($own.Strays)
    if ($s.Count -eq 0) { return $null }

    $shown = (@($s | Select-Object -First 5) -join ', ')
    if ($s.Count -gt 5) { $shown += " and $($s.Count - 5) more" }
    if ($activeId -and $markerId -eq $activeId) {
        $msg = "Batch $activeId's staging folders also hold $($s.Count) folder(s) it does not own: $shown. Move them out, then pn-control start."
    }
    elseif ($null -ne $markerManifest) {
        $state = "at phase '$($markerManifest.Phase)'"
        if ([bool]$markerManifest.Abandoned) { $state = "abandoned $state" }
        $msg = ("$($s.Count) folder(s) in $in / $out are not the active batch's; the marker names batch $markerId, $($state): " +
                "$shown. Revive it with 'pn-pipeline.ps1 retry -Batch $markerId', or move them out, then pn-control start.")
    }
    else {
        $msg = "$($s.Count) folder(s) in $in / $out belong to no batch: $shown. Move them out, then pn-control start."
    }
    return [PSCustomObject]@{ Key = "strays:$($s[0])"; Message = $msg }
}

function Test-PnStartAllowed {
    <#
        For `pn-control start` (spec 3.7): refuse to start a watcher that could only stop on
        the gate -- staged files no batch owns, or a batch whose manifest is gone. The disk is
        not checked: the brake clears by itself, and a watcher waiting on it is wanted.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    $stop = Get-PnOwnershipStop -Config $Config -Manifest (Get-PnActiveManifest -Config $Config)
    if ($null -eq $stop) { return [PSCustomObject]@{ Allowed = $true; Key = ''; Message = '' } }
    return [PSCustomObject]@{ Allowed = $false; Key = [string]$stop.Key; Message = [string]$stop.Message }
}
