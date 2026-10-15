<#
    THE DISK BRAKE (2.53.0, spec 3.3).

    Test-PnDiskHeadroom sizes a batch at Assemble and nothing watched free space after that.
    When a disk filled mid-run, PN failed tracks, the albums came back short, and Collect
    charged them quarantine strikes -- the second of which deletes an album. PN's own log
    holds 59 0x80070070 'not enough space on the disk' events, and on 10-07 a whole batch
    copied into failed\ filled C:.

    Below DiskBrakeGB on any staging volume, nothing is copied, moved or charged. Outside
    Process that is the gate's stop; during Process the worker pauses PN instead (see
    Invoke-PnBrakePause in PnWorker.ps1). It releases by itself at DiskBrakeGB + 5 GB, so a
    disk hovering at the floor does not flap.
#>

$script:PnBrakeReleaseMarginGB = 5
# Volumes whose free space could not be read, already said once in this process.
$script:PnBrakeUnreadableWarned = @{}

function Get-PnDiskBrakeFloorBytes {
    <#
        The floor in bytes; 0 means the brake is off. ABSENT IS OFF: Get-PnConfig supplies the
        default, so a config without the key is hand-built -- every phase test in the suite --
        and those must not depend on the free space of the machine running them.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    if (-not $Config.ContainsKey('DiskBrakeGB')) { return [long]0 }
    $gb = [double]0
    try { $gb = [double]$Config['DiskBrakeGB'] } catch { $gb = [double]0 }
    if ($gb -le 0) { return [long]0 }
    return [long]($gb * 1GB)
}

function Get-PnBrakeVolumes {
    <#
        Every distinct volume the pipeline writes to: both staging trees, Root (FailedDir and
        the state live there), and PN's temp root, where its .wav intermediates land.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    $temp = [string]$Config['PnTempRoot']
    if ([string]::IsNullOrWhiteSpace($temp)) { $temp = [System.IO.Path]::Combine([string]$env:LOCALAPPDATA, 'Temp') }
    $out = New-Object System.Collections.ArrayList
    foreach ($p in @([string]$Config['PnInputDir'], [string]$Config['PnOutputDir'], [string]$Config['Root'], $temp)) {
        $v = Get-PnPathVolume -Path $p
        if ($v -and -not $out.Contains($v)) { [void]$out.Add($v) }
    }
    return @($out)
}

function Get-PnBrakeState {
    <#
        Below:    some volume has less than the floor free.
        Released: every volume has at least floor + 5 GB free.
        Volume / FreeBytes: the volume with the least free space.
        FREE SPACE THAT CANNOT BE READ IS BELOW THE FLOOR (fail safe), said once per volume.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    $floor   = Get-PnDiskBrakeFloorBytes -Config $Config
    $release = $floor + [long]($script:PnBrakeReleaseMarginGB * 1GB)
    $st = [PSCustomObject]@{
        Enabled = ($floor -gt 0); Below = $false; Released = $true
        Volume = ''; FreeBytes = [long]-1; FloorBytes = $floor; ReleaseBytes = $release
    }
    if ($floor -le 0) { return $st }
    $worstFree = [long]::MaxValue
    foreach ($v in @(Get-PnBrakeVolumes -Config $Config)) {
        $free = [long]0
        try { $free = [long](Get-PnFreeBytes -Path "$v\") } catch { $free = [long]0 }
        if ($free -le 0 -and -not $script:PnBrakeUnreadableWarned.ContainsKey($v)) {
            $script:PnBrakeUnreadableWarned[$v] = $true
            try {
                Write-PnLog -Config $Config -Level 'WARN' -Event 'brake' -Message (
                    "free space on $v could not be read; the disk brake treats it as full until it can")
            } catch { }
        }
        if ($free -lt $worstFree) { $worstFree = $free; $st.Volume = $v; $st.FreeBytes = $free }
        if ($free -lt $floor)   { $st.Below = $true }
        if ($free -lt $release) { $st.Released = $false }
    }
    return $st
}

function Format-PnBrakeMessage {
    [CmdletBinding()]
    param([Parameter(Mandatory)][object]$State)
    return ("Disk brake: {0} has {1:n1}GB free, below DiskBrakeGB ({2:n0}GB). Nothing is copied, moved " +
            "or charged meanwhile; the batch carries on by itself once every staging volume has " +
            "{3:n0}GB free.") -f $State.Volume, ([double]$State.FreeBytes / 1GB),
            ([double]$State.FloorBytes / 1GB), ([double]$State.ReleaseBytes / 1GB)
}

function Get-PnBrakeRecordPath {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    return ([System.IO.Path]::Combine([string]$Config.StateDir, 'brake.json'))
}

function Get-PnBrakeRecord {
    <# The brake record, or $null. One that will not parse reads as none. #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    $raw = $null
    try { $raw = Read-PnFileWithRetry -Path (Get-PnBrakeRecordPath -Config $Config) } catch { $raw = $null }
    if ([string]::IsNullOrWhiteSpace($raw)) { return $null }
    try { return ($raw | ConvertFrom-Json) } catch { return $null }
}

function Set-PnBrakeRecord {
    <#
        The brake fired for this batch. Paused is whether PN is paused NOW; the record itself
        outlives the pause until Collect consumes it, so a watcher killed mid-pause still
        leaves the evidence that the batch's short albums are not the albums' fault.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$BatchId,
        [Parameter(Mandatory)][bool]$Paused,
        [string]$Volume = '',
        [long]$FreeBytes = -1
    )
    $prev = Get-PnBrakeRecord -Config $Config
    $pausedUtc = [datetime]::UtcNow.ToString('o')
    if ($null -ne $prev -and [string]$prev.BatchId -eq $BatchId -and -not [string]::IsNullOrWhiteSpace([string]$prev.PausedUtc)) {
        $pausedUtc = (ConvertTo-PnUtcTime -Value $prev.PausedUtc -Fallback ([datetime]::UtcNow)).ToString('o')
    }
    Write-PnFileAtomic -Path (Get-PnBrakeRecordPath -Config $Config) -Content ([PSCustomObject]@{
        BatchId = $BatchId; Paused = $Paused; PausedUtc = $pausedUtc; Volume = $Volume; FreeBytes = $FreeBytes
    } | ConvertTo-Json -Depth 3)
}

function Clear-PnBrakeRecord {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    $p = Get-PnBrakeRecordPath -Config $Config
    if (Test-Path -LiteralPath $p) { Remove-Item -LiteralPath $p -Force -ErrorAction SilentlyContinue }   # safety-allow: state file
}

function Test-PnBatchBrakeFired {
    <# The manifest says so, or a brake record names this batch (a watcher killed mid-pause). #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Manifest
    )
    if ($Manifest.PSObject.Properties['BrakeFired'] -and [bool]$Manifest.BrakeFired) { return $true }
    $r = Get-PnBrakeRecord -Config $Config
    return ($null -ne $r -and [string]$r.BatchId -eq [string]$Manifest.BatchId)
}

function Assert-PnBrakeRoom {
    <#
        Throws a PN-SAFETY 'brake:<volume>' error when the brake is on, or when writing $Bytes
        under $Path would leave its volume below the floor. Before each Pull chunk and each copy
        into failed\. The size test applies with the brake off too (floor 0): a copy that
        cannot fit is not started.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [long]$Bytes = 0,
        [string]$Path = '',
        [string]$What = 'this copy'
    )
    $st = Get-PnBrakeState -Config $Config
    if ($st.Enabled -and $st.Below) {
        throw (New-PnSafetyException -Key "brake:$($st.Volume)" -Message (Format-PnBrakeMessage -State $st))
    }
    if ($Bytes -le 0 -or [string]::IsNullOrWhiteSpace($Path)) { return }
    $vol = Get-PnPathVolume -Path $Path
    if (-not $vol) { return }
    $free = [long]0
    try { $free = [long](Get-PnFreeBytes -Path "$vol\") } catch { $free = [long]0 }
    # 'room:', NOT 'brake:'. The gate clears a brake: stop once every volume reaches floor + 5,
    # and this copy may still not fit there -- so each watchdog restart sent "Cleared, resuming"
    # and the copy then threw it again. A room: stop is a phase stop: it holds, quietly, until
    # the phase that refused completes.
    if ($Bytes -gt ($free - $st.FloorBytes)) {
        throw (New-PnSafetyException -Key "room:$vol" -Message (
            ("{0} needs {1:n2}GB on {2}, which has {3:n2}GB free and keeps DiskBrakeGB ({4:n0}GB) in reserve: " +
             "not started. Nothing was copied or charged; the batch carries on once there is room.") -f
            $What, ([double]$Bytes / 1GB), $vol, ([double]$free / 1GB), ([double]$st.FloorBytes / 1GB)))
    }
}
