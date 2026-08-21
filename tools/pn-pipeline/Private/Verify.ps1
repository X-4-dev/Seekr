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
