<#
    Where does Ship ACTUALLY put albums?

    Ship reports an album shipped only after listing it back, by name and size, over
    the session that uploaded it. So "shipped, then nowhere to be found" means one of:

      A. the session reached a different server or account than the one being
         checked by hand, or
      B. the files landed where expected and something removed them later.

    This script tells those apart with evidence the pipeline log does not keep:

      1. The Destination exactly as the watcher builds it, from the same config file,
         with every inherited key shown.
      2. A WinSCP SESSION LOG of a connection built from that projection. The log
         names the host, the server banner, the host key, the account's home and
         what '/uploads' resolves to.
      3. Whether albums from the last batch manifest exist at the destination now.
      4. ONE REAL SHIP of a tiny probe album through the production code path
         (Destination().PushAlbums -> Get-PnPushWork). Its result is printed, then
         read back from a FRESH session immediately and again after -RecheckSeconds.

    It writes ONE probe directory, <MusicDownloadPath>/_pn-diagnose/<stamp>/probe-album
    (a few bytes), and NEVER deletes anything, remote or local, so the probe stays
    there for you to look for with your own WinSCP. Remove it by hand afterwards.

    Do NOT run while the watcher is running.

    Usage:
      .\diagnose-ship.ps1
      .\diagnose-ship.ps1 -RecheckSeconds 120
      .\diagnose-ship.ps1 -Manifest .\logs\batches\2026-10-05T143157\manifest.json -Sample 20
#>
[CmdletBinding()]
param(
    [string]$ConfigPath,
    [string]$Manifest,
    [int]$Sample = 10,
    [int]$RecheckSeconds = 60,
    [string]$OutDir
)

$ErrorActionPreference = 'Stop'

if ([string]::IsNullOrWhiteSpace($ConfigPath)) { $ConfigPath = Join-Path $PSScriptRoot 'config.psd1' }
$stamp = (Get-Date).ToString('yyyyMMdd-HHmmss')
if ([string]::IsNullOrWhiteSpace($OutDir)) { $OutDir = Join-Path $PSScriptRoot "diagnose-ship-$stamp" }
New-Item -ItemType Directory -Path $OutDir -Force | Out-Null

Import-Module (Join-Path $PSScriptRoot 'PnPipeline.psd1') -Force
$pnModule = Get-Module PnPipeline

& $pnModule {
    param($ConfigPath, $Manifest, $Sample, $RecheckSeconds, $OutDir, $stamp)

    function Write-Section { param([string]$Text) Write-Host ''; Write-Host "== $Text ==" }

    $cfg = Get-PnConfig -Path $ConfigPath

    # --- 1. the Destination as the watcher builds it --------------------------------------
    Write-Section 'destination, as the watcher builds it'
    $set  = New-PnTransferSet -Config $cfg -Kind 'WinScp'
    $dest = $set.Destination()
    $dc   = $dest.Config
    $spec = Get-PnSessionSpec -Config $dc
    foreach ($k in @($spec.Keys | Sort-Object)) {
        $v = [string]$spec[$k]
        if ($k -match 'Password|Passphrase') { $v = '<set>' }
        Write-Host ("  {0,-38}: {1}" -f $k, $v)
    }
    Write-Host ("  {0,-38}: {1}" -f 'MusicDownloadPath (Ship writes under)', $dc.MusicDownloadPath)
    Write-Host ("  {0,-38}: {1}" -f 'Get-PnDestinationPath (log says)', (Get-PnDestinationPath -Config $cfg))
    Write-Host '  Destination block keys in the file  :' (@($cfg.Destination.Keys | Sort-Object) -join ', ')

    # --- 2. a logged session ---------------------------------------------------------------
    Write-Section 'logged session'
    $logPath = Join-Path $OutDir 'winscp-session.log'
    Import-PnWinScpAssembly -Config $dc
    $opts = New-PnSessionOptions -Config $dc
    $s = New-Object WinSCP.Session
    $s.SessionLogPath = $logPath
    $s.Open($opts)
    try {
        Write-Host "  session log      : $logPath"
        Write-Host "  HomePath         : $($s.HomePath)"
        $root = ([string]$dc.MusicDownloadPath).TrimEnd('/')
        if ($root -eq '') { $root = '/' }
        if ($s.FileExists($root)) {
            $entries = @($s.ListDirectory($root).Files | Where-Object { $_.Name -ne '..' -and $_.Name -ne '.' })
            Write-Host "  '$root' exists, $($entries.Count) entr(ies); first 15:"
            $entries | Select-Object -First 15 | ForEach-Object { Write-Host ("    {0}{1}" -f $_.Name, $(if ($_.IsDirectory) { '/' } else { '' })) }
        }
        else { Write-Host "  '$root' DOES NOT EXIST on this session" }

        # --- 3. last batch's shipped albums, now -------------------------------------------
        if ([string]::IsNullOrWhiteSpace($Manifest)) {
            $latest = Get-ChildItem -LiteralPath $cfg.BatchesDir -Directory -ErrorAction SilentlyContinue |
                      Sort-Object Name -Descending |
                      Where-Object { Test-Path -LiteralPath (Join-Path $_.FullName 'manifest.json') } |
                      Where-Object { @((Get-Content -Raw -LiteralPath (Join-Path $_.FullName 'manifest.json') | ConvertFrom-Json).Albums |
                                       Where-Object { $_.Status -eq 'shipped' }).Count -gt 0 } |
                      Select-Object -First 1
            if ($latest) { $Manifest = Join-Path $latest.FullName 'manifest.json' }
        }
        if ($Manifest -and (Test-Path -LiteralPath $Manifest)) {
            $m = Get-Content -Raw -LiteralPath $Manifest | ConvertFrom-Json
            $shipped = @($m.Albums | Where-Object { $_.Status -eq 'shipped' })
            Write-Section "batch $($m.BatchId): $($shipped.Count) shipped album(s), checking $([Math]::Min($Sample, $shipped.Count))"
            foreach ($a in @($shipped | Select-Object -First $Sample)) {
                $p = $dest.ToRemote([string]$dc.MusicDownloadPath, [string]$a.RelPath)
                if ($a.PSObject.Properties['ShippedTo'] -and $a.ShippedTo) { $p = [string]$a.ShippedTo }
                $here = $s.FileExists($p)
                $n = ''
                if ($here) { $n = " ($(@($s.ListDirectory($p).Files | Where-Object { -not $_.IsDirectory }).Count) file(s))" }
                Write-Host ("  {0,-8} {1}{2}" -f $(if ($here) { 'PRESENT' } else { 'MISSING' }), $p, $n)
            }
        }
        else { Write-Host '  no manifest with shipped albums found; skipped' }
    }
    finally { $s.Dispose() }

    # --- 4. one real ship through the production path --------------------------------------
    Write-Section 'probe ship (production code path)'
    $rel   = "_pn-diagnose\$stamp\probe-album"
    $local = Join-Path $OutDir 'probe-album'
    New-Item -ItemType Directory -Path $local -Force | Out-Null
    $body = "pn diagnose-ship probe $stamp from $env:COMPUTERNAME"
    [System.IO.File]::WriteAllText((Join-Path $local '01 probe_pn.flac'), $body)
    [System.IO.File]::WriteAllText((Join-Path $local '02 probe_pn.flac'), "$body (2)")
    $item = [PSCustomObject]@{ RelPath = $rel; LocalDir = $local; Bytes = 100; Source = 'diagnose'; Key = "diagnose|$rel"; TempLeaf = '' }
    $res = @($dest.PushAlbums(@($item), $null))
    foreach ($r in $res) {
        Write-Host "  Success    : $($r.Success)"
        Write-Host "  RemotePath : $($r.RemotePath)"
        Write-Host "  Reason     : $($r.Reason)"
    }
    $remote = [string]$res[0].RemotePath
    if (-not $remote) { $remote = $dest.ToRemote([string]$dc.MusicDownloadPath, $rel) }

    $check = {
        param($label)
        $s2 = New-Object WinSCP.Session
        $s2.SessionLogPath = Join-Path $OutDir "winscp-recheck-$label.log"
        $s2.Open($opts)
        try {
            if ($s2.FileExists($remote)) {
                $f = @($s2.ListDirectory($remote).Files | Where-Object { -not $_.IsDirectory } | ForEach-Object { "$($_.Name)=$($_.Length)" })
                Write-Host "  [$label] PRESENT at $remote : $($f -join ', ')"
            }
            else { Write-Host "  [$label] MISSING at $remote" }
        }
        finally { $s2.Dispose() }
    }
    & $check 'now'
    if ($RecheckSeconds -gt 0) {
        Write-Host "  waiting ${RecheckSeconds}s, then looking again from a fresh session..."
        Start-Sleep -Seconds $RecheckSeconds
        & $check "after-${RecheckSeconds}s"
    }

    Write-Section 'next'
    Write-Host "  Look for '$remote' with your own WinSCP, logged in the way you normally check."
    Write-Host "  Compare the host, banner and host key in $logPath with your WinSCP's session log."
    Write-Host "  Everything this run produced is in $OutDir"
} $ConfigPath $Manifest $Sample $RecheckSeconds $OutDir $stamp
