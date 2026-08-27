function Test-PnFilesLanded {
    <#
        Did every file in $SourcePath arrive at $DestinationPath, same name, same size?

        Deliberately ONE-DIRECTIONAL, unlike Test-PnCopyVerified. Use it for a destination
        that other software also writes to and reads from -- the beets inbox Ship pushes
        into. Demanding the two directories be equal there fails the transfer over a
        sidecar nobody cleaned up, and fails it FOR EVER over a leftover release filed
        under the same Artist\Album.

        Test-PnCopyVerified stays two-directional and is still right for Pull, where the
        destination is a staging directory this pipeline owns outright.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$SourcePath,
        [Parameter(Mandatory)][string]$DestinationPath
    )

    if (-not (Test-Path -LiteralPath $SourcePath))      { return $false }
    if (-not (Test-Path -LiteralPath $DestinationPath)) { return $false }

    $src = @(Get-ChildItem -LiteralPath $SourcePath -File -ErrorAction SilentlyContinue)
    $dst = @(Get-ChildItem -LiteralPath $DestinationPath -File -ErrorAction SilentlyContinue)

    $dstByName = @{}
    foreach ($f in $dst) { $dstByName[$f.Name.ToLowerInvariant()] = $f.Length }

    foreach ($f in $src) {
        $k = $f.Name.ToLowerInvariant()
        if (-not $dstByName.ContainsKey($k))  { return $false }
        if ($dstByName[$k] -ne $f.Length)     { return $false }
    }
    return $true
}

function Test-PnCopyVerified {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$SourcePath,
        [Parameter(Mandatory)][string]$DestinationPath
    )

    if (-not (Test-Path -LiteralPath $SourcePath))      { return $false }
    if (-not (Test-Path -LiteralPath $DestinationPath)) { return $false }

    $src = @(Get-ChildItem -LiteralPath $SourcePath -File -ErrorAction SilentlyContinue)
    $dst = @(Get-ChildItem -LiteralPath $DestinationPath -File -ErrorAction SilentlyContinue)

    if ($src.Count -ne $dst.Count) { return $false }

    $dstByName = @{}
    foreach ($f in $dst) { $dstByName[$f.Name] = $f.Length }

    foreach ($f in $src) {
        if (-not $dstByName.ContainsKey($f.Name)) { return $false }
        if ($dstByName[$f.Name] -ne $f.Length)    { return $false }
    }

    return $true
}
