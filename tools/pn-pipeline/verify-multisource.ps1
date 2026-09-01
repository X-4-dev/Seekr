<#
    Phase 3 verification: two REAL sources on disk, driven through the real module.

    The spec is explicit twice over -- verify a new distribution mechanism by driving
    albums all the way through, not by testing the mechanism. This uses the Local
    transfer seam with two actual source directories, real files, and the real
    Assemble/Pull/sweep code paths: config normalisation, the transfer set,
    per-source selection, source-scoped staging, per-source deletes, the manifest
    Source field, and the same-RelPath collision that is the whole point of the phase.

    The last section drives the WHOLE cycle -- Assemble through Housekeep -- with the
    Mock worker, which mirrors the input tree exactly as Platinum Notes does. That
    section exists because its absence hid the phase's worst defect: everything before
    it stops after Pull and then calls PushAlbum by hand, so nothing crossed the seam
    where the source-scoped staging path was being dropped.

    NOT covered here, and stated rather than implied: the WinSCP seam's own session
    handling (no SSH endpoint on this box), and Platinum Notes itself.

    Run:  powershell.exe -NoProfile -File .\verify-multisource.ps1
#>

$ErrorActionPreference = 'Stop'
Import-Module "$PSScriptRoot\PnPipeline.psd1" -Force

$fails = 0
function Check {
    param([string]$What, [scriptblock]$Test)
    try {
        $r = & $Test
        if ($r) { Write-Host "  PASS  $What" -ForegroundColor Green }
        else { Write-Host "  FAIL  $What" -ForegroundColor Red; $script:fails++ }
    }
    catch {
        Write-Host "  FAIL  $What -- $($_.Exception.Message)" -ForegroundColor Red
        $script:fails++
    }
}

$root = Join-Path $env:TEMP ("pn-verify-" + [guid]::NewGuid().ToString('N').Substring(0, 8))
Write-Host "workspace: $root"

function New-Album {
    param([string]$Path, [hashtable]$Files)
    New-Item -ItemType Directory -Path $Path -Force | Out-Null
    foreach ($n in $Files.Keys) {
        Set-Content -LiteralPath (Join-Path $Path $n) -Value ('x' * $Files[$n]) -NoNewline
    }
}

# --- two sources, one destination -----------------------------------------
$src1 = Join-Path $root 'stack1'
$src2 = Join-Path $root 'stack2'
$dest = Join-Path $root 'music_download'
$inp  = Join-Path $root '2process'
foreach ($d in @($src1, $src2, $dest, $inp)) { New-Item -ItemType Directory -Path $d -Force | Out-Null }

# Unique to each stack.
New-Album -Path (Join-Path $src1 'Radiohead\Kid A')      -Files @{ '01.flac' = 100; '02.flac' = 100 }
New-Album -Path (Join-Path $src2 'Portishead\Dummy')     -Files @{ '01.flac' = 100 }
# THE COLLISION: the same Artist\Album on BOTH stacks, with different content.
New-Album -Path (Join-Path $src1 'Shared\Album')         -Files @{ 's1a.flac' = 50; 's1b.flac' = 50 }
New-Album -Path (Join-Path $src2 'Shared\Album')         -Files @{ 's2a.flac' = 70 }

$cfg = @{
    Root = $root; BatchesDir = (Join-Path $root 'batches'); FailedDir = (Join-Path $root 'failed')
    StateDir = (Join-Path $root 'state'); LogDir = (Join-Path $root 'logs')
    PnInputDir = $inp; PnOutputDir = (Join-Path $root 'processed')
    NtfyUrl = ''; BatchTargetTracks = 500; BatchMaxGB = 60
    MaxTransientAttempts = 3; CleanEmptySourceDirs = $true
    MaxAlbumDisambiguation = 20
    Sources = @(
        @{ Name = 'stack1'; CompletedPath = $src1; LocalCompletedRoot = $src1 }
        @{ Name = 'stack2'; CompletedPath = $src2; LocalCompletedRoot = $src2 }
    )
    Destination = @{ MusicDownloadPath = $dest; LocalMusicDownloadRoot = $dest }
}
foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnOutputDir')) {
    New-Item -ItemType Directory -Path $cfg[$k] -Force | Out-Null
}

Write-Host "`n== Assemble across both sources =="
$sel = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
    param($c)
    $set = New-PnTransferSet -Config $c -Kind 'Local'
    try { Get-PnBatchSelection -Config $c -TransferSet $set } finally { $set.Dispose() }
}
$albums = @(@($sel.Units).Albums)
Check 'both sources contribute albums' {
    (@($albums | Where-Object { $_.Source -eq 'stack1' }).Count -gt 0) -and
    (@($albums | Where-Object { $_.Source -eq 'stack2' }).Count -gt 0)
}
Check 'every album is tagged with its source' {
    @($albums | Where-Object { [string]::IsNullOrWhiteSpace($_.Source) }).Count -eq 0
}
Check 'the shared path appears once per source' {
    @($albums | Where-Object { $_.RelPath -like '*Shared*' }).Count -eq 2
}
Check 'no source was skipped' { @($sel.SkippedSources).Count -eq 0 }

Write-Host "`n== Manifest carries the source =="
$m = InModuleScope PnPipeline -Parameters @{ c = $cfg; u = @($sel.Units) } {
    param($c, $u)
    $mm = New-PnManifest -BatchId 'VERIFY' -Units $u -Now (Get-Date)
    Save-PnManifest -Config $c -Manifest $mm
    Get-PnManifest -Config $c -BatchId 'VERIFY'
}
Check 'Source survives the manifest round trip' {
    @(@($m.Albums) | Where-Object { $_.Source -eq 'stack2' }).Count -gt 0
}

Write-Host "`n== Pull: two sources holding one path stage SEPARATELY =="
$null = InModuleScope PnPipeline -Parameters @{ c = $cfg; mm = $m } {
    param($c, $mm)
    $set = New-PnTransferSet -Config $c -Kind 'Local'
    try { Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $mm } finally { $set.Dispose() }
}
$s1dir = Join-Path $inp '_src_stack1\Shared\Album'
$s2dir = Join-Path $inp '_src_stack2\Shared\Album'
Check 'stack1 staged its own copy' { Test-Path -LiteralPath $s1dir }
Check 'stack2 staged its own copy' { Test-Path -LiteralPath $s2dir }
Check 'the two copies did NOT merge' {
    (@(Get-ChildItem -LiteralPath $s1dir -File).Count -eq 2) -and
    (@(Get-ChildItem -LiteralPath $s2dir -File).Count -eq 1)
}
Check 'each copy holds ITS OWN tracks' {
    (Test-Path -LiteralPath (Join-Path $s1dir 's1a.flac')) -and
    (Test-Path -LiteralPath (Join-Path $s2dir 's2a.flac')) -and
    -not (Test-Path -LiteralPath (Join-Path $s1dir 's2a.flac'))
}

Write-Host "`n== Pull deleted from the right host, and swept =="
Check 'stack1 no longer holds Shared\Album' { -not (Test-Path -LiteralPath (Join-Path $src1 'Shared\Album')) }
Check 'stack2 no longer holds Shared\Album' { -not (Test-Path -LiteralPath (Join-Path $src2 'Shared\Album')) }
Check 'emptied shells were swept from both sources' {
    (-not (Test-Path -LiteralPath (Join-Path $src1 'Radiohead'))) -and
    (-not (Test-Path -LiteralPath (Join-Path $src2 'Portishead')))
}

Write-Host "`n== A dead source is SKIPPED, and the live one still moves =="
New-Album -Path (Join-Path $src1 'Later\Record') -Files @{ '01.flac' = 10 }
$cfg2 = @{}
foreach ($k in $cfg.Keys) { $cfg2[$k] = $cfg[$k] }
$cfg2['Sources'] = @(
    @{ Name = 'stack1'; CompletedPath = $src1; LocalCompletedRoot = $src1 }
    @{ Name = 'dead';   CompletedPath = (Join-Path $root 'nope'); LocalCompletedRoot = (Join-Path $root 'nope') }
)
$sel2 = InModuleScope PnPipeline -Parameters @{ c = $cfg2 } {
    param($c)
    $set = New-PnTransferSet -Config $c -Kind 'Local'
    try { Get-PnBatchSelection -Config $c -TransferSet $set } finally { $set.Dispose() }
}
Check 'the live source still produced albums' {
    @(@($sel2.Units).Albums | Where-Object { $_.RelPath -like '*Later*' }).Count -eq 1
}
# `if` is NOT an expression in Windows PowerShell 5.1 -- using it as one is a parse
# error. Assign first. Phases.ps1 carries a comment about exactly this.
$skippedNote = '(none)'
if (@($sel2.SkippedSources).Count -gt 0) { $skippedNote = (@($sel2.SkippedSources) -join ', ') }
Check 'the dead source was reported as skipped' { @($sel2.SkippedSources) -contains 'dead' }
Write-Host "  note  skipped sources reported: $skippedNote"

Write-Host "`n== Ship: both copies reach the destination, second as (2) =="
# Through the DESTINATION projection, not the raw fleet config: the fleet config has
# no top-level LocalMusicDownloadRoot -- it lives under Destination -- so passing it
# raw gave the transfer a null root and wrote relative to the current directory.
# The checks below still passed, for entirely the wrong reason.
$ship1 = InModuleScope PnPipeline -Parameters @{ c = $cfg; d = $s1dir } {
    param($c, $d)
    $set = New-PnTransferSet -Config $c -Kind 'Local'
    try { $set.Destination().PushAlbum($d, 'Shared\Album') } finally { $set.Dispose() }
}
$ship2 = InModuleScope PnPipeline -Parameters @{ c = $cfg; d = $s2dir } {
    param($c, $d)
    $set = New-PnTransferSet -Config $c -Kind 'Local'
    try { $set.Destination().PushAlbum($d, 'Shared\Album') } finally { $set.Dispose() }
}
# Anchored at the destination root, not just checked by leaf name: a null root still
# produces 'Album' and 'Album (2)' as RELATIVE paths, so a leaf-only assertion passes
# while the files land wherever the process happens to be running.
Check 'both copies landed under the destination root' {
    ($ship1.RemotePath -like "$dest*") -and ($ship2.RemotePath -like "$dest*")
}
Check 'the destination really holds both on disk' {
    (Test-Path -LiteralPath (Join-Path $dest 'Shared\Album\s1a.flac')) -and
    (Test-Path -LiteralPath (Join-Path $dest 'Shared\Album (2)\s2a.flac'))
}
Check 'the first copy took the plain path' { (Split-Path -Leaf $ship1.RemotePath) -eq 'Album' }
Check 'the second copy took Album (2)' { (Split-Path -Leaf $ship2.RemotePath) -eq 'Album (2)' }
Check 'neither destination is source-scoped' {
    ($ship1.RemotePath -notmatch '_src_') -and ($ship2.RemotePath -notmatch '_src_')
}

Write-Host "`n== The WHOLE cycle, not just Assemble and Pull =="
# The gap that hid the phase's worst defect. Everything above drives Assemble and Pull
# and then calls PushAlbum BY HAND, so it never crossed the seam between Pull and the
# phases after it -- where the source-scoped staging path was dropped and every fleet
# album became invisible to Process, produced no outputs, and killed the batch at
# Collect with "no outputs found", after Pull had deleted it from its stack.
#
# The Mock worker mirrors the input tree exactly as Platinum Notes does, so Stage,
# Process and Collect are all really exercised. Only PN ITSELF is still out of reach.
$root2 = Join-Path $env:TEMP ("pn-verify-cycle-" + [guid]::NewGuid().ToString('N').Substring(0, 8))
$c1 = Join-Path $root2 'stack1'
$c2 = Join-Path $root2 'stack2'
$cd = Join-Path $root2 'music_download'
foreach ($d in @($c1, $c2, $cd)) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
New-Album -Path (Join-Path $c1 'Radiohead\Kid A')  -Files @{ '01.mp3' = 100; '02.mp3' = 100 }
New-Album -Path (Join-Path $c2 'Portishead\Dummy') -Files @{ '01.mp3' = 100 }
New-Album -Path (Join-Path $c1 'Shared\Album')     -Files @{ 's1a.mp3' = 50; 's1b.mp3' = 50 }
New-Album -Path (Join-Path $c2 'Shared\Album')     -Files @{ 's2a.mp3' = 70 }

$cfg3 = @{
    Root = $root2; BatchesDir = (Join-Path $root2 'batches'); FailedDir = (Join-Path $root2 'failed')
    StateDir = (Join-Path $root2 'state'); LogDir = (Join-Path $root2 'logs')
    PnInputDir = (Join-Path $root2 '2process'); PnOutputDir = (Join-Path $root2 'processed')
    NtfyUrl = ''; BatchTargetTracks = 500; BatchMaxGB = 60
    MaxTransientAttempts = 3; CleanEmptySourceDirs = $true
    MaxAlbumDisambiguation = 20; MaxOutputPathLength = 0
    Sources = @(
        @{ Name = 'stack1'; CompletedPath = $c1; LocalCompletedRoot = $c1 }
        @{ Name = 'stack2'; CompletedPath = $c2; LocalCompletedRoot = $c2 }
    )
    Destination = @{ MusicDownloadPath = $cd; LocalMusicDownloadRoot = $cd }
}
foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
    New-Item -ItemType Directory -Path $cfg3[$k] -Force | Out-Null
}

$cycle = InModuleScope PnPipeline -Parameters @{ c = $cfg3 } {
    param($c)
    $set    = New-PnTransferSet -Config $c -Kind 'Local'
    $worker = New-PnWorker -Config $c -Kind 'Mock'
    try {
        $a = Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)
        if (-not $a.Success) { return [PSCustomObject]@{ Result = $a; Manifest = $null } }
        $r = Invoke-PnBatchCycle -Config $c -TransferSet $set -Worker $worker -Manifest $a.Manifest
        return [PSCustomObject]@{ Result = $r; Manifest = $a.Manifest }
    }
    finally { $set.Dispose() }
}

Check 'the batch ran every phase to done' {
    ($cycle.Result.Outcome -eq 'ok') -and ($cycle.Manifest.Phase -eq 'done')
}
Check 'all four albums are marked shipped' {
    @(@($cycle.Manifest.Albums) | Where-Object { $_.Status -eq 'shipped' }).Count -eq 4
}
Check 'each stack copy of the shared path shipped its OWN tracks' {
    (Test-Path -LiteralPath (Join-Path $cd 'Shared\Album\s1a_pn.mp3')) -and
    (Test-Path -LiteralPath (Join-Path $cd 'Shared\Album (2)\s2a_pn.mp3')) -and
    -not (Test-Path -LiteralPath (Join-Path $cd 'Shared\Album\s2a_pn.mp3'))
}
Check 'no source name reached the destination' {
    @(Get-ChildItem -LiteralPath $cd -Recurse -Force | Where-Object { $_.Name -like '_src_*' }).Count -eq 0
}
Check 'Housekeep emptied both staging trees, scoped directories included' {
    (@(Get-ChildItem -LiteralPath $cfg3.PnInputDir  -Recurse -Force).Count -eq 0) -and
    (@(Get-ChildItem -LiteralPath $cfg3.PnOutputDir -Recurse -Force).Count -eq 0)
}
if ($cycle.Result.Outcome -ne 'ok') {
    Write-Host "  note  cycle said: $($cycle.Result.Outcome) - $($cycle.Result.Message)"
}

Write-Host ""
if ($fails -eq 0) { Write-Host "ALL CHECKS PASSED" -ForegroundColor Green }
else { Write-Host "$fails CHECK(S) FAILED" -ForegroundColor Red }
Write-Host "workspace left at $root for inspection"
exit $fails
