function Get-PnFreeBytes {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Path)

    $qualifier = (Split-Path -Path $Path -Qualifier -ErrorAction SilentlyContinue)
    if ([string]::IsNullOrWhiteSpace($qualifier)) { return [long]0 }

    $drive = Get-PSDrive -Name $qualifier.TrimEnd(':') -ErrorAction SilentlyContinue
    if ($null -eq $drive) { return [long]0 }
    return [long]$drive.Free
}

function Get-PnPathVolume {
    <#
        The volume a path lives on, uppercased, or '' if it has no qualifier. Used to tell
        whether two configured directories share a disk.
    #>
    [CmdletBinding()]
    param([string]$Path)
    if ([string]::IsNullOrWhiteSpace($Path)) { return '' }
    $q = (Split-Path -Path $Path -Qualifier -ErrorAction SilentlyContinue)
    if ([string]::IsNullOrWhiteSpace($q)) { return '' }
    return $q.ToUpperInvariant()
}

function Test-PnDiskHeadroom {
    <#
        Is there room on the disks that will actually HOLD this batch?

        It measured `Config.Root`, which was correct only by accident: the documented
        layout put Root and both staging trees on one drive. On 2026-08-27 the operator
        moved PnInputDir/PnOutputDir to C:\pn\in and C:\pn\out to buy back MAX_PATH budget
        (the old root spent 40 of the 260) and left Root where it was -- at which point
        this guard was reporting on a volume that receives none of the ~100GB a full batch
        stages, and would have waved the batch through and filled the system drive.

        Input and output coexist until Housekeep, and conversion is FLAC -> MP3 320 or
        MP3 320 -> MP3 320, so output never exceeds input: one copy each. Requirements are
        summed PER VOLUME, so sharing a disk asks for 2x on it and splitting asks for 1x on
        each -- which is the same arithmetic as before whenever they do share.

        Root is deliberately not sized. It holds manifests, state and logs, which are
        negligible, plus FailedDir, which is not predictable from the batch about to run --
        and it was never sized before this either.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][long]$Bytes
    )

    $margin = [long]$Config['DiskMarginGB'] * 1GB

    # One entry per volume, holding the bytes that will land on it.
    $need = @{}
    foreach ($dir in @($Config['PnInputDir'], $Config['PnOutputDir'])) {
        $vol = Get-PnPathVolume -Path ([string]$dir)
        if ($vol -eq '') { continue }
        if (-not $need.ContainsKey($vol)) { $need[$vol] = [long]0 }
        $need[$vol] += $Bytes
    }

    # No staging directories configured -- every caller and config that predates this.
    # Fall back to the original question rather than answering a different one.
    if ($need.Count -eq 0) {
        return ((Get-PnFreeBytes -Path $Config.Root) -ge (($Bytes * 2) + $margin))
    }

    foreach ($vol in $need.Keys) {
        if ((Get-PnFreeBytes -Path "$vol\") -lt ($need[$vol] + $margin)) { return $false }
    }
    return $true
}
