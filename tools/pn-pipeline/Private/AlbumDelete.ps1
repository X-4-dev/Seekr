<#
    RULE 1: ONE DELETE PATH (2.53.0, spec 3.1).

    "It's only supposed to delete albums that failed the processing step" (operator,
    2026-10-14). An album's files go when it has SHIPPED, or when it failed processing and
    spent its retries (CONDEMNED). Two more reasons remove a redundant COPY, never the album:

      Duplicate      another copy holds every audio file this one does (-KeptPath), or the
                     album was never committed so its stack still holds it (-SourceHolds)
      SuspectOutput  an album's OUTPUT, while its input is whole in the inbox

    Remove-PnAlbumFiles is the only code that deletes album files under PnInputDir,
    PnOutputDir or FailedDir. It checks the reason first. A check that fails is a BUG:
    nothing is deleted, an ERROR is logged and a PN-SAFETY 'delete:<reason>' error stops the
    pipeline. tests\DeleteSites.Tests.ps1 fails on any other delete in the module.

    THE LOG LINE IS WRITTEN BEFORE THE DELETE -- the condemned sweep's rule since 2026-09-28,
    when an album was destroyed with no record because the log write came second and threw.
    If the line cannot be written, nothing is deleted.
#>

function Test-PnSamePath {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$A, [Parameter(Mandatory)][string]$B)
    $x = [System.IO.Path]::GetFullPath($A).TrimEnd('\', '/')
    $y = [System.IO.Path]::GetFullPath($B).TrimEnd('\', '/')
    return $x.Equals($y, [StringComparison]::OrdinalIgnoreCase)
}

function Test-PnUnderRoot {
    <# Strictly below PnInputDir, PnOutputDir or FailedDir -- never one of them itself. #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config, [Parameter(Mandatory)][string]$Path)
    $full = [System.IO.Path]::GetFullPath($Path).TrimEnd('\', '/')
    foreach ($r in @([string]$Config['PnInputDir'], [string]$Config['PnOutputDir'], [string]$Config['FailedDir'])) {
        if ([string]::IsNullOrWhiteSpace($r)) { continue }
        $root = [System.IO.Path]::GetFullPath($r).TrimEnd('\', '/')
        if ($full.StartsWith($root + '\', [StringComparison]::OrdinalIgnoreCase)) { return $true }
    }
    return $false
}

function Get-PnDuplicateGap {
    <#
        The audio files under $Path that $KeptPath does not hold at the same size, as paths
        relative to $Path. Empty means deleting $Path loses no audio.

        AUDIO IN A SUBFOLDER IS ALWAYS A GAP: Copy-PnDirectoryFile copies one level, so no kept
        copy can hold it. A part of $Path that cannot be listed is a gap too.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Path, [Parameter(Mandatory)][string]$KeptPath)
    $exts = Get-PnAudioExtension
    $kept = @{}
    foreach ($k in @(Get-ChildItem -LiteralPath $KeptPath -File -Force -ErrorAction SilentlyContinue)) {
        $kept[$k.Name.ToLowerInvariant()] = [long]$k.Length
    }
    $top = Resolve-PnDirectoryPath -Path $Path
    $gap = New-Object System.Collections.ArrayList
    $listErr = $null
    $files = @(Get-ChildItem -LiteralPath $Path -File -Recurse -Force -ErrorAction SilentlyContinue -ErrorVariable listErr)
    if (@($listErr).Count -gt 0) { [void]$gap.Add("(could not list: $(@($listErr)[0].Exception.Message))") }
    foreach ($f in $files) {
        if ($exts -notcontains $f.Extension.ToLowerInvariant()) { continue }
        $nested = (([string]$f.DirectoryName).TrimEnd('\', '/') -ne $top)
        $n = $f.Name.ToLowerInvariant()
        if ($nested -or -not $kept.ContainsKey($n) -or $kept[$n] -ne [long]$f.Length) {
            [void]$gap.Add((Get-PnRelativePath -Root $Path -Path $f.FullName))
        }
    }
    return @($gap)
}

function Get-PnCondemnedReason {
    <#
        Why a failed\ entry is condemned, or '' when it is not. ONE TEST, shared by the sweep
        that chooses and the gate that checks. The words are the sweep's, unchanged:
        CondemnedSweep.Tests.ps1 reads them, and so does an operator reading the log.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Entry,
        [int]$MaxAgeHours = 0,
        [datetime]$Now = ([datetime]::UtcNow)
    )
    $max = Get-PnMaxQuarantineAttempts -Config $Config
    if ($Entry.Permanent) {
        return ('the quarantine was permanent - retrying it could only fail ' +
                'identically, so it gets no retries rather than wasting them')
    }
    if ($Entry.Attempts -ge $max) { return "$($Entry.Attempts) quarantine(s) against a budget of $max" }
    if ($Entry.TrackCount -le 0) { return 'there is no audio in its input half, so no batch can ever retry it' }
    if ($MaxAgeHours -gt 0 -and $Entry.QuarantinedUtc -lt $Now.AddHours(-$MaxAgeHours)) {
        return ("it sat in failed\ for $([math]::Round(($Now - $Entry.QuarantinedUtc).TotalHours)) h, past " +
                "FailedMaxAgeHours ($MaxAgeHours), and the batch just retired took no retry albums, so " +
                "nothing is picking it up")
    }
    return ''
}

function Get-PnAlbumDeleteRefusal {
    <# Why $Reason does not allow deleting $Path, or '' when it does. Reads the disk; changes nothing. #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Reason,
        [Parameter(Mandatory)][string]$Path,
        [object]$Album = $null,
        [object]$Entry = $null,
        [string]$KeptPath = '',
        [string]$ComparePath = '',
        [int]$MinTracks = 0,
        [switch]$SourceHolds,
        [int]$MaxAgeHours = 0
    )
    if (-not (Test-PnUnderRoot -Config $Config -Path $Path)) {
        return 'it is not inside PnInputDir, PnOutputDir or FailedDir'
    }
    $exts = Get-PnAudioExtension
    $own  = @()
    if ($null -ne $Album) {
        $src = Get-PnAlbumSource -Album $Album
        $own = @((Get-PnSourceStagePath -InputDir $Config.PnInputDir  -Source $src -RelPath ([string]$Album.RelPath)),
                 (Get-PnSourceStagePath -InputDir $Config.PnOutputDir -Source $src -RelPath ([string]$Album.RelPath)))
    }
    $isOwn = (@($own | Where-Object { Test-PnSamePath -A $_ -B $Path }).Count -gt 0)

    switch ($Reason) {
        'Shipped' {
            if ($null -eq $Album) { return 'no album was named' }
            if ([string]$Album.Status -ne 'shipped') {
                return "the album's status is '$($Album.Status)', not 'shipped'"
            }
            if (-not $isOwn) { return "it is not that album's staged input or output folder" }
            return ''
        }
        'Condemned' {
            if ($null -eq $Entry) { return 'no failed\ entry was named' }
            if (-not (Test-PnSamePath -A ([string]$Entry.Path) -B $Path)) { return 'it is not the failed\ entry that was named' }
            $fresh = Read-PnQuarantineEntry -Config $Config -Path ([string]$Entry.Path) -BatchId ([string]$Entry.BatchId)
            if ((Get-PnCondemnedReason -Config $Config -Entry $fresh -MaxAgeHours $MaxAgeHours) -eq '') {
                return ("its quarantine budget is not spent ($($fresh.Attempts) of $(Get-PnMaxQuarantineAttempts -Config $Config)), " +
                        "it is not permanent, and it is not past FailedMaxAgeHours")
            }
            return ''
        }
        'SuspectOutput' {
            if ($null -eq $Album) { return 'no album was named' }
            if (-not (Test-PnSamePath -A $own[1] -B $Path)) { return "it is not that album's output folder" }
            $have = @(Get-ChildItem -LiteralPath $own[0] -File -ErrorAction SilentlyContinue |
                      Where-Object { $exts -contains $_.Extension.ToLowerInvariant() }).Count
            if ($have -ge [int]$Album.TrackCount) { return '' }
            # OR A WHOLE INPUT KEPT IN failed\. `retry -Batch` leaves an album quarantined when
            # its staged copy is short, and ADD FOLDER masters that copy anyway; its failed\
            # entry still holds the whole input, so the output is derived from a copy that
            # survives. Only a path under FailedDir counts: the inbox is what is being judged.
            if ([string]::IsNullOrWhiteSpace($KeptPath)) {
                return "its input in the inbox has $have of $($Album.TrackCount) track(s), so this output may be the only copy left"
            }
            $failedRoot = [System.IO.Path]::GetFullPath([string]$Config['FailedDir']).TrimEnd('\', '/')
            $keptFull   = [System.IO.Path]::GetFullPath($KeptPath).TrimEnd('\', '/')
            if (-not $keptFull.StartsWith($failedRoot + '\', [StringComparison]::OrdinalIgnoreCase)) {
                return "its input in the inbox has $have of $($Album.TrackCount) track(s), and the kept copy '$KeptPath' is not in FailedDir"
            }
            $kept = @(Get-ChildItem -LiteralPath $KeptPath -File -ErrorAction SilentlyContinue |
                      Where-Object { $exts -contains $_.Extension.ToLowerInvariant() }).Count
            if ($kept -lt [int]$Album.TrackCount) {
                return ("its input in the inbox has $have of $($Album.TrackCount) track(s) and its failed\ copy has " +
                        "$kept of $($Album.TrackCount) track(s), so this output may be the only copy left")
            }
            return ''
        }
        'Duplicate' {
            if ($SourceHolds) {
                if ($null -eq $Album) { return 'no album was named' }
                if (-not $isOwn) { return "it is not that album's staged input or output folder" }
                if ([bool]$Album.Committed) {
                    return 'the album is committed, so its stack no longer holds it and this may be the only copy'
                }
                if ((Get-PnAlbumSource -Album $Album) -eq $script:PnRetrySource) {
                    $entry = Get-PnRetryEntryForRelPath -Config $Config -RelPath ([string]$Album.RelPath)
                    if ($null -eq $entry) {
                        return "it came from the retry source and its failed\ entry is gone, so this staged copy may be the only one"
                    }
                }
                return ''
            }
            if ([string]::IsNullOrWhiteSpace($KeptPath)) { return 'no kept copy was named' }
            if (-not (Test-Path -LiteralPath $KeptPath)) { return "the kept copy '$KeptPath' does not exist" }
            $k = [System.IO.Path]::GetFullPath($KeptPath).TrimEnd('\', '/')
            $p = [System.IO.Path]::GetFullPath($Path).TrimEnd('\', '/')
            if ($k.Equals($p, [StringComparison]::OrdinalIgnoreCase) -or $k.StartsWith($p + '\', [StringComparison]::OrdinalIgnoreCase)) {
                return 'the kept copy is inside what would be deleted'
            }
            $cmp = $Path
            if (-not [string]::IsNullOrWhiteSpace($ComparePath)) { $cmp = $ComparePath }
            $gap = @(Get-PnDuplicateGap -Path $cmp -KeptPath $KeptPath)
            if ($gap.Count -gt 0) {
                return "the kept copy '$KeptPath' lacks $($gap.Count) audio file(s) this one holds, first '$($gap[0])'"
            }
            if ($MinTracks -gt 0) {
                $keptTracks = @(Get-ChildItem -LiteralPath $KeptPath -File -ErrorAction SilentlyContinue |
                                Where-Object { $exts -contains $_.Extension.ToLowerInvariant() }).Count
                if ($keptTracks -lt $MinTracks) { return "the kept copy '$KeptPath' holds $keptTracks of $MinTracks track(s)" }
            }
            return ''
        }
    }
    return "'$Reason' is not a delete reason"
}

function Remove-PnAlbumFiles {
    <#
        THE ONLY DELETE OF ALBUM FILES. See the file header. Returns { Removed; Error }:
        Removed = $true also for a path already gone. Error = 'log' when the record could not
        be written (nothing was deleted), otherwise the delete's own failure -- a file PN is
        still holding -- which the caller handles as it always has.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][ValidateSet('Shipped','Condemned','Duplicate','SuspectOutput')][string]$Reason,
        [Parameter(Mandatory)][string]$Path,
        [object]$Album = $null,
        [object]$Entry = $null,
        [string]$KeptPath = '',
        [string]$ComparePath = '',
        [int]$MinTracks = 0,
        [switch]$SourceHolds,
        [int]$MaxAgeHours = 0,
        [string]$Batch = '',
        [string]$Name = '',
        [string]$Message = '',
        [ValidateSet('INFO','WARN')][string]$Level = 'INFO'
    )
    if (-not (Test-Path -LiteralPath $Path)) { return [PSCustomObject]@{ Removed = $true; Error = '' } }

    $why = Get-PnAlbumDeleteRefusal -Config $Config -Reason $Reason -Path $Path -Album $Album -Entry $Entry `
               -KeptPath $KeptPath -ComparePath $ComparePath -MinTracks $MinTracks -SourceHolds:$SourceHolds `
               -MaxAgeHours $MaxAgeHours
    if ($why) {
        $msg = ("refused to delete '$Path' ($Reason): $why. Nothing was deleted, and the pipeline stops: " +
                "a delete that fails its own check is a bug.")
        try { Write-PnLog -Config $Config -Level 'ERROR' -Event 'safety' -Batch $Batch -Album $Name -Message $msg } catch { }
        throw (New-PnSafetyException -Key "delete:$Reason" -Message $msg)
    }

    $line = $Message
    if ([string]::IsNullOrWhiteSpace($line)) { $line = "deleting '$Path' ($Reason)" }
    try { Write-PnLog -Config $Config -Level $Level -Event 'cleanup' -Batch $Batch -Album $Name -Message $line }
    catch { return [PSCustomObject]@{ Removed = $false; Error = 'log' } }

    try { Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction Stop }
    catch { return [PSCustomObject]@{ Removed = $false; Error = [string]$_.Exception.Message } }
    if (Test-Path -LiteralPath $Path) { return [PSCustomObject]@{ Removed = $false; Error = 'it was still there after the delete' } }
    return [PSCustomObject]@{ Removed = $true; Error = '' }
}
