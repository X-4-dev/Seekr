<#
    What is in the staging trees that the active batch does not own?

    READ-ONLY. It lists files and reads manifests; it never moves, deletes, clicks or
    writes state. Safe to run while the watcher is running.

    Why it exists (batch 2026-10-14T125645): Process ended reason=complete after counting
    1371 outputs for a 1371-track batch, yet Collect found 62 albums short -- all 56 of
    _src_downloader3, the last folder Platinum Notes reaches. Process counts every *_pn.*
    file under PnOutputDir recursively; Collect counts each album's own folder, top level
    only. So at least ~200 of the outputs Process counted were not this batch's album
    outputs. This script says where they are:

      1. Every batch whose manifest is neither done nor abandoned, and the one the watcher
         treats as active.
      2. INBOX: audio files under PnInputDir, split into (a) top level of a batch album's
         folder -- what Process hands over and expects back, (b) nested BELOW a batch album
         folder (disc subfolders), (c) in no batch album folder at all. (b) and (c) are
         mastered by ADD FOLDER and counted by Process, but no album is waiting for them.
      3. OUTBOX: the same split for *_pn.* files under PnOutputDir.
      4. The albums Collect marked RedoOutput: input vs output, top level and recursive.
      5. Whether Platinum Notes is running, and failed\orphaned-output-* on disk.

    Usage:
      .\diagnose-strays.ps1
      .\diagnose-strays.ps1 -ConfigPath D:\pn\config.psd1 -Top 40
#>
[CmdletBinding()]
param(
    [string]$ConfigPath,
    # How many directories to list per "not owned by the batch" group.
    [int]$Top = 25
)

$ErrorActionPreference = 'Stop'

if ([string]::IsNullOrWhiteSpace($ConfigPath)) {
    $ConfigPath = Join-Path $PSScriptRoot 'config.psd1'
}

Import-Module (Join-Path $PSScriptRoot 'PnPipeline.psd1') -Force
$pnModule = Get-Module PnPipeline

& $pnModule {
    param($ConfigPath, $Top)

    function Write-Section { param([string]$Text) Write-Host ''; Write-Host "== $Text ==" }

    # Which batch album folder (lower-cased full path) a file belongs to, and whether it
    # sits directly in it. Walks up from the file's folder to the staging root.
    function Get-Owner {
        param([string]$FilePath, [string]$Root, [hashtable]$AlbumDirs)
        $dir = [System.IO.Path]::GetDirectoryName($FilePath)
        $direct = $true
        $rootKey = $Root.TrimEnd('\').ToLowerInvariant()
        while ($dir -and $dir.ToLowerInvariant() -ne $rootKey) {
            if ($AlbumDirs.ContainsKey($dir.ToLowerInvariant())) {
                return [PSCustomObject]@{ Album = $dir; Direct = $direct }
            }
            $direct = $false
            $dir = [System.IO.Path]::GetDirectoryName($dir)
        }
        return $null
    }

    # Split one staging tree into owned-direct / owned-nested / unowned, and print it.
    function Show-Tree {
        param([string]$Label, [string]$Root, [object[]]$Files, [hashtable]$AlbumDirs, [int]$Top)

        $direct = 0; $nested = New-Object System.Collections.ArrayList; $unowned = New-Object System.Collections.ArrayList
        foreach ($f in $Files) {
            $o = Get-Owner -FilePath $f.FullName -Root $Root -AlbumDirs $AlbumDirs
            if ($null -eq $o)  { [void]$unowned.Add($f) }
            elseif ($o.Direct) { $direct++ }
            else               { [void]$nested.Add($f) }
        }
        Write-Host ("  {0} file(s) under {1}" -f $Files.Count, $Root)
        Write-Host ("    top level of a batch album folder  : {0}" -f $direct)
        Write-Host ("    NESTED below a batch album folder  : {0}" -f $nested.Count)
        Write-Host ("    in NO batch album folder           : {0}" -f $unowned.Count)

        foreach ($grp in @(@{ Name = 'nested'; Set = $nested }, @{ Name = 'not in the batch'; Set = $unowned })) {
            if ($grp.Set.Count -eq 0) { continue }
            Write-Host ''
            Write-Host ("  $Label, $($grp.Name) -- by folder (newest file first, top $Top):")
            $byDir = @($grp.Set | Group-Object DirectoryName | ForEach-Object {
                $newest = ($_.Group | Sort-Object LastWriteTime -Descending | Select-Object -First 1).LastWriteTime
                [PSCustomObject]@{ Dir = $_.Name; Files = $_.Count; Newest = $newest }
            } | Sort-Object Newest -Descending)
            foreach ($d in @($byDir | Select-Object -First $Top)) {
                $rel = $d.Dir.Substring([Math]::Min($Root.Length, $d.Dir.Length)).TrimStart('\')
                Write-Host ("    {0,4}  {1:yyyy-MM-dd HH:mm}  {2}" -f $d.Files, $d.Newest, $rel)
            }
            if ($byDir.Count -gt $Top) { Write-Host ("    ... and {0} more folder(s)" -f ($byDir.Count - $Top)) }
            $oldest = ($grp.Set | Sort-Object LastWriteTime | Select-Object -First 1).LastWriteTime
            $newest = ($grp.Set | Sort-Object LastWriteTime -Descending | Select-Object -First 1).LastWriteTime
            Write-Host ("    written between {0:yyyy-MM-dd HH:mm} and {1:yyyy-MM-dd HH:mm}" -f $oldest, $newest)
        }
    }

    $cfg = Get-PnConfig -Path $ConfigPath
    # The LONG form of each root: Get-ChildItem reports long paths, so an 8.3 root in the
    # config (C:\Users\ADMINI~1\...) would match no file to any album folder.
    $inRoot  = (Get-Item -LiteralPath $cfg.PnInputDir).FullName.TrimEnd('\')
    $outRoot = (Get-Item -LiteralPath $cfg.PnOutputDir).FullName.TrimEnd('\')
    Write-Host ("PnInputDir  : {0}" -f $inRoot)
    Write-Host ("PnOutputDir : {0}" -f $outRoot)
    Write-Host ("BatchesDir  : {0}" -f $cfg.BatchesDir)
    Write-Host ("FailedDir   : {0}" -f $cfg.FailedDir)

    # ------------------------------------------------------------------ 1. batches
    Write-Section '1. batches not done'
    foreach ($d in @(Get-ChildItem -LiteralPath $cfg.BatchesDir -Directory -ErrorAction SilentlyContinue | Sort-Object Name)) {
        $m = Get-PnManifest -Config $cfg -BatchId $d.Name
        if ($null -eq $m -or $m.Phase -eq 'done') { continue }
        $st = (@($m.Albums) | Group-Object Status | ForEach-Object { "$($_.Name)=$($_.Count)" }) -join ' '
        Write-Host ("  {0}  phase={1} abandoned={2}  albums: {3}" -f $m.BatchId, $m.Phase, [bool]$m.Abandoned, $st)
    }
    $active = Get-PnActiveManifest -Config $cfg
    if ($null -eq $active) { Write-Host '  no active batch'; return }
    Write-Host ("  ACTIVE: {0} (phase {1})" -f $active.BatchId, $active.Phase)

    $inDirs = @{}; $outDirs = @{}
    $pending = @(@($active.Albums) | Where-Object { $_.Status -eq 'pending' })
    foreach ($a in $pending) {
        $src = Get-PnAlbumSource -Album $a
        $inDirs[(Get-PnSourceStagePath -InputDir $inRoot -Source $src -RelPath $a.RelPath).ToLowerInvariant()] = $a
        $outDirs[(Get-PnSourceStagePath -InputDir $outRoot -Source $src -RelPath $a.RelPath).ToLowerInvariant()] = $a
    }
    $expected = [int](@($pending | Measure-Object -Property TrackCount -Sum).Sum)
    Write-Host ("  {0} pending album(s), {1} track(s) expected back" -f $pending.Count, $expected)

    # ------------------------------------------------------------------ 2. inbox
    Write-Section '2. INBOX (audio files)'
    $exts = Get-PnAudioExtension
    $inFiles = @(Get-ChildItem -LiteralPath $inRoot -File -Recurse -Force -ErrorAction SilentlyContinue |
                 Where-Object { $exts -contains $_.Extension.ToLower() })
    Show-Tree -Label 'INBOX' -Root $inRoot -Files $inFiles -AlbumDirs $inDirs -Top $Top
    Write-Host ''
    Write-Host '  top-level folders of the inbox:'
    foreach ($t in @(Get-ChildItem -LiteralPath $inRoot -Directory -Force -ErrorAction SilentlyContinue)) {
        $n = @($inFiles | Where-Object { $_.FullName.StartsWith($t.FullName + '\', [StringComparison]::OrdinalIgnoreCase) }).Count
        Write-Host ("    {0,6} audio  {1}" -f $n, $t.Name)
    }

    # ------------------------------------------------------------------ 3. outbox
    Write-Section '3. OUTBOX (*_pn.* files)'
    $outFiles = @(Get-ChildItem -LiteralPath $outRoot -File -Recurse -Force -Filter '*_pn.*' -ErrorAction SilentlyContinue)
    Write-Host ("  Process's own count (recursive, every *_pn.*): {0} against {1} expected" -f $outFiles.Count, $expected)
    Show-Tree -Label 'OUTBOX' -Root $outRoot -Files $outFiles -AlbumDirs $outDirs -Top $Top

    # ------------------------------------------------------------------ 4. short albums
    Write-Section '4. albums marked RedoOutput by Collect'
    $redo = @($pending | Where-Object { $_.PSObject.Properties['RedoOutput'] -and $_.RedoOutput })
    Write-Host ("  {0} album(s)" -f $redo.Count)
    Write-Host '   tracks  in-top in-all  out-top out-all  album'
    foreach ($a in @($redo | Sort-Object { Get-PnAlbumSource -Album $_ }, RelPath)) {
        $src = Get-PnAlbumSource -Album $a
        $i = Get-PnSourceStagePath -InputDir $inRoot  -Source $src -RelPath $a.RelPath
        $o = Get-PnSourceStagePath -InputDir $outRoot -Source $src -RelPath $a.RelPath
        $inTop  = @(Get-ChildItem -LiteralPath $i -File -ErrorAction SilentlyContinue | Where-Object { $exts -contains $_.Extension.ToLower() }).Count
        $inAll  = @(Get-ChildItem -LiteralPath $i -File -Recurse -ErrorAction SilentlyContinue | Where-Object { $exts -contains $_.Extension.ToLower() }).Count
        $outTop = @(Get-ChildItem -LiteralPath $o -File -Filter '*_pn.*' -ErrorAction SilentlyContinue).Count
        $outAll = @(Get-ChildItem -LiteralPath $o -File -Recurse -Filter '*_pn.*' -ErrorAction SilentlyContinue).Count
        Write-Host ("   {0,6}  {1,6} {2,6}  {3,7} {4,7}  {5}\{6}" -f $a.TrackCount, $inTop, $inAll, $outTop, $outAll, $src, $a.RelPath)
    }

    # ------------------------------------------------------------------ 5. PN + orphans
    Write-Section '5. Platinum Notes and orphaned output'
    $proc = Get-Process -Name 'Platinum Notes' -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($proc) { Write-Host ("  Platinum Notes running: pid {0}, started {1:yyyy-MM-dd HH:mm}, CPU {2:N0}s" -f $proc.Id, $proc.StartTime, $proc.CPU) }
    else       { Write-Host '  Platinum Notes is NOT running' }
    $newestOut = $outFiles | Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if ($newestOut) { Write-Host ("  newest output: {0:yyyy-MM-dd HH:mm:ss}  {1}" -f $newestOut.LastWriteTime, $newestOut.FullName) }
    foreach ($d in @(Get-ChildItem -LiteralPath $cfg.FailedDir -Directory -Filter 'orphaned-output-*' -ErrorAction SilentlyContinue)) {
        $f = @(Get-ChildItem -LiteralPath $d.FullName -File -Recurse -ErrorAction SilentlyContinue)
        $gb = [math]::Round((($f | Measure-Object Length -Sum).Sum) / 1GB, 2)
        Write-Host ("  {0}: {1} file(s), {2}GB" -f $d.Name, $f.Count, $gb)
    }
} $ConfigPath $Top
