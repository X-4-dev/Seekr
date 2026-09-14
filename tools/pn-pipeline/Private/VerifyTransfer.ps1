function New-PnVerifyTransfer {
    <#
        The WinSCP transfer a verify-*.ps1 script measures with: a named source, optionally
        re-pointed at a scratch root, or the destination. Returns { Transfer; RealPath }.

        RealPath is the endpoint's CONFIGURED CompletedPath (or MusicDownloadPath), trailing
        '/' trimmed, captured before any scratch root replaces it -- the scripts refuse a
        scratch root on another filesystem or inside the live path, and need it for that.

        One copy, in the module, because the scripts' racing jobs are separate processes that
        cannot share a script function: verify-claims.ps1 carried this resolution three times
        and verify-ship-rename.ps1 twice. A fleet config resolves its sources from Seekr,
        exactly as the watcher does.
    #>
    [CmdletBinding(DefaultParameterSetName = 'Source')]
    param(
        [Parameter(Mandatory)][string]$ConfigPath,
        [Parameter(Mandatory, ParameterSetName = 'Source')][string]$Source,
        [Parameter(ParameterSetName = 'Source')][string]$ScratchRoot,
        [Parameter(Mandatory, ParameterSetName = 'Destination')][switch]$Destination
    )

    $c = Get-PnConfig -Path $ConfigPath
    if ($Destination) {
        $dest = $c.Destination
        if ($null -eq $dest) { $dest = @{} }
        $e = Get-PnEndpointConfig -Config $c -Endpoint $dest
        $real = [string]$e['MusicDownloadPath']
    }
    else {
        if (-not [string]::IsNullOrWhiteSpace([string]$c['SeekrUrl'])) { $c['Sources'] = @((Get-PnFleet -Config $c).Sources) }
        $spec = @(@($c.Sources) | Where-Object { [string]$_.Name -eq $Source })
        if ($spec.Count -eq 0) { throw "No source '$Source' in the config." }
        $e = Get-PnEndpointConfig -Config $c -Endpoint $spec[0]
        $real = [string]$e['CompletedPath']
        if (-not [string]::IsNullOrWhiteSpace($ScratchRoot)) { $e['CompletedPath'] = $ScratchRoot }
    }
    return [PSCustomObject]@{ Transfer = (New-PnWinScpTransfer -Config $e); RealPath = $real.TrimEnd('/') }
}
