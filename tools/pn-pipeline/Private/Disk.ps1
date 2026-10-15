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

function Get-PnOutputSizeRatio {
    <#
        How many bytes of output a byte of input produces, for the headroom guard.

        READ DEFENSIVELY AND UPWARDS. The cost of reading this too LOW is a volume filled
        mid-batch -- loud (Housekeep returns 'systemic' when it cannot empty a staging
        tree) but a whole batch wasted. The cost of reading it too high is the ceiling
        this key exists to raise, which is merely the status quo. So anything that is not
        a usable positive number is read as 1.0, never as something smaller.

        NO UPPER CLAMP. A deployment converting up to FLAC genuinely needs a ratio above
        1.0, and refusing one would silently under-reserve for exactly that case.

        [double]$raw, not [double]::TryParse: PowerShell's string -> double conversion is
        culture-INVARIANT, while TryParse's common overload is not, and would read the
        documented '0.55' as fifty-five on a comma-decimal machine.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    # ABSENT IS NOT A MISTAKE. Get-PnConfig supplies the default, so a config reaching
    # here without the key is a hand-built one -- every phase test in the suite -- and
    # warning about it would put a line in the log for the documented default.
    if (-not $Config.ContainsKey('OutputSizeRatio')) { return [double]1.0 }

    $raw = $Config['OutputSizeRatio']
    $val = [double]0
    try { if ($null -ne $raw) { $val = [double]$raw } } catch { $val = [double]0 }
    if ($val -gt 0) { return [double]$val }

    # Once per process. Guarded on LogDir because this is reachable from a hand-built
    # config that has none, and an alert path that throws is worse than a silent one.
    if (-not $script:PnOutputRatioWarned -and
        -not [string]::IsNullOrWhiteSpace([string]$Config['LogDir'])) {
        $script:PnOutputRatioWarned = $true
        Write-PnLog -Config $Config -Level 'WARN' -Event 'assemble' -Message (
            "OutputSizeRatio is '$raw', which is not a positive number. Reading it as 1.0 " +
            "-- output the same size as input, which is what the headroom guard assumed " +
            "before this key existed. Batches will be sized as they were.")
    }
    return [double]1.0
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

        Input and output coexist until Housekeep, so both are charged -- but NOT equally.
        Conversion is ~80% FLAC -> MP3 320 and ~20% MP3 -> MP3, so output runs near half
        of input. Charging it a full copy reserved space that would never be used, and
        Assemble's silent tail-trim then halved every batch: measured 2026-09-11, ~151GB
        free and a 10GB margin gave a 70GB ceiling against BatchMaxGB = 100. OutputSizeRatio
        is what the output volume is charged, summed PER VOLUME; it defaults to 1.0, which
        is exactly the old arithmetic, so no existing deployment changes behaviour until
        an operator sets it.

        Platinum Notes' own temporary .wav intermediates are NOT modelled here and never
        were -- DiskMarginGB is what absorbs them. Lowering the reserved output share makes
        that margin matter more, which is why DiskMarginGB = 10 should stay on a box that
        sets a ratio below 1.

        Root is deliberately not sized. It holds manifests, state and logs, which are
        negligible, plus FailedDir, which is not predictable from the batch about to run --
        and it was never sized before this either.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][long]$Bytes
    )

    # THE BRAKE FLOOR IS RESERVED TOO (2.53.0), when it is the larger. A batch sized to end
    # Process between DiskMarginGB and DiskBrakeGB free is paused by its own brake, which then
    # waits for floor + 5 GB that only the batch's own staged files could give back: it never
    # finishes without an operator.
    $margin = [math]::Max([long]$Config['DiskMarginGB'] * 1GB, [long](Get-PnDiskBrakeFloorBytes -Config $Config))
    $ratio  = Get-PnOutputSizeRatio -Config $Config

    # One entry per volume, holding the bytes that will land on it. INPUT IS CHARGED 1x
    # AND OUTPUT $ratio x, still summed per volume -- so sharing a drive asks for
    # (1 + ratio) x + margin on it, and splitting asks 1x + margin and ratio x + margin.
    $need = @{}
    foreach ($pair in @(
        @{ Dir = [string]$Config['PnInputDir'];  Share = [double]1.0 },
        @{ Dir = [string]$Config['PnOutputDir']; Share = [double]$ratio })) {
        $vol = Get-PnPathVolume -Path ([string]$pair.Dir)
        if ($vol -eq '') { continue }
        if (-not $need.ContainsKey($vol)) { $need[$vol] = [long]0 }
        # Ceiling, not truncation: rounding a requirement DOWN is the direction that
        # overfills the disk, and this whole function exists to not do that.
        $need[$vol] += [long][math]::Ceiling([double]$Bytes * $pair.Share)
    }

    # No staging directories configured -- every caller and config that predates this.
    # Fall back to the original question rather than answering a different one.
    if ($need.Count -eq 0) {
        $want = [long][math]::Ceiling([double]$Bytes * (1.0 + $ratio)) + $margin
        return ((Get-PnFreeBytes -Path $Config.Root) -ge $want)
    }

    foreach ($vol in $need.Keys) {
        if ((Get-PnFreeBytes -Path "$vol\") -lt ($need[$vol] + $margin)) { return $false }
    }
    return $true
}
