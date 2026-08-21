function Get-PnFreeBytes {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Path)

    $qualifier = (Split-Path -Path $Path -Qualifier -ErrorAction SilentlyContinue)
    if ([string]::IsNullOrWhiteSpace($qualifier)) { return [long]0 }

    $drive = Get-PSDrive -Name $qualifier.TrimEnd(':') -ErrorAction SilentlyContinue
    if ($null -eq $drive) { return [long]0 }
    return [long]$drive.Free
}

function Test-PnDiskHeadroom {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][long]$Bytes
    )
    # Input and output coexist until Housekeep. Conversion is FLAC -> MP3 320 or
    # MP3 320 -> MP3 320, so output never exceeds input: 2x is the worst case.
    $required = ($Bytes * 2) + ([long]$Config.DiskMarginGB * 1GB)
    return ((Get-PnFreeBytes -Path $Config.Root) -ge $required)
}
