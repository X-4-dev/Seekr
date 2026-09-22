<#
    Phase 4: PN gathers TWO REAL download stacks into one destination.

    verify-multisource.ps1 drives the same code against synthetic albums it
    creates itself. This drives it against the real output of the two
    test-environment stacks -- real artist and album names, real audio, real
    directory shapes -- which is the last stage of the fleet that nothing has
    exercised on real data.

    DESTRUCTIVE, deliberately: PN's Pull deletes an album from its source
    /completed as soon as a local copy verifies, which is exactly what
    production does. It moves the two stacks' completed trees into
    test-environment/media/music_download. Never point this at production.

    Run:  powershell.exe -NoProfile -File C:\Users\you\PycharmProjects\seekr\tools\pn-pipeline\verify-fleet-gather.ps1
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

$repo    = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$testEnv = Join-Path $repo 'test-environment'
$src1 = Join-Path $testEnv 'media\completed'
$src2 = Join-Path $testEnv 'media2\completed'
$dest = Join-Path $testEnv 'media\music_download'
foreach ($p in @($src1, $src2, $dest)) {
    if (-not (Test-Path -LiteralPath $p)) { throw "missing: $p" }
}

# What each stack is holding BEFORE the gather, as leaf album names, so the
# assertions below can name what should have moved.
# Get-PnSourceStagePath is module-private, and the checks below run OUTSIDE
# InModuleScope. Same rule, restated once here rather than reaching into the
# module for one path: 'default' keeps the plain path, anything else is scoped.
function Get-PnSourceStagePathLocal {
    param([string]$InputDir, [string]$Source, [string]$RelPath)
    if ([string]::IsNullOrWhiteSpace($Source) -or $Source -eq 'default') {
        return [System.IO.Path]::Combine($InputDir, $RelPath)
    }
    $safe = ($Source -replace '[\\/:*?"<>|]', '_')
    return [System.IO.Path]::Combine($InputDir, "_src_$safe", $RelPath)
}

function Get-AlbumLeaves {
    param([string]$Root)
    $out = New-Object System.Collections.ArrayList
    foreach ($artist in @(Get-ChildItem -LiteralPath $Root -Directory -ErrorAction SilentlyContinue)) {
        # `.pn-*` IS CONTROL STATE, NOT AN ARTIST. Pull leaves `.pn-claim/<host>/<batch>/
        # .committed/aNNNN` tombstones behind on purpose -- verify-claims asserts the sweep
        # keeps them -- so counting them made 'both stacks emptied their completed trees'
        # fail on a stack that committed every album it held. It could not pass at all once
        # Pull began claiming. The three enumeration paths in the module all prune this;
        # this script's own helper was the one place that did not (handoff §14s).
        if ($artist.Name.StartsWith('.pn-')) { continue }
        foreach ($alb in @(Get-ChildItem -LiteralPath $artist.FullName -Directory -ErrorAction SilentlyContinue)) {
            [void]$out.Add("$($artist.Name)\$($alb.Name)")
        }
    }
    return @($out)
}

# What is still sitting in a claim slot, which the prune above deliberately stops
# Get-AlbumLeaves from seeing. Tombstones under `.committed` are EMPTY directories and the
# two markers (`.owner-<hash>`, `<slot>.rel`) are bookkeeping; anything else under
# `.pn-claim` is an album's audio that was claimed and never committed.
function Get-ClaimedAudio {
    param([string]$Root)
    $c = Join-Path $Root '.pn-claim'
    if (-not (Test-Path -LiteralPath $c)) { return @() }
    return @(Get-ChildItem -LiteralPath $c -File -Recurse -Force -ErrorAction SilentlyContinue |
             Where-Object { $_.Name -notlike '.owner-*' -and $_.Extension -ne '.rel' } |
             ForEach-Object { $_.FullName })
}

$before1 = Get-AlbumLeaves -Root $src1
$before2 = Get-AlbumLeaves -Root $src2
Write-Host "stack1 holds $($before1.Count) album(s); stack2 holds $($before2.Count)"
if (($before1.Count + $before2.Count) -eq 0) {
    Write-Host "NOTHING TO GATHER. Let both stacks finish an album first." -ForegroundColor Yellow
    exit 1
}

$root = Join-Path $env:TEMP ("pn-fleet-" + [guid]::NewGuid().ToString('N').Substring(0, 8))
$cfg = @{
    Root = $root
    BatchesDir = (Join-Path $root 'batches'); FailedDir = (Join-Path $root 'failed')
    StateDir   = (Join-Path $root 'state');   LogDir    = (Join-Path $root 'logs')
    PnInputDir = (Join-Path $root '2process'); PnOutputDir = (Join-Path $root 'processed')
    NtfyUrl = ''; BatchTargetTracks = 5000; BatchMaxGB = 500
    MaxTransientAttempts = 3; CleanEmptySourceDirs = $true
    MaxAlbumDisambiguation = 20; MaxOutputPathLength = 0
    Sources = @(
        @{ Name = 'stack1'; CompletedPath = $src1; LocalCompletedRoot = $src1 }
        @{ Name = 'stack2'; CompletedPath = $src2; LocalCompletedRoot = $src2 }
    )
    Destination = @{ MusicDownloadPath = $dest; LocalMusicDownloadRoot = $dest }
}
foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
    New-Item -ItemType Directory -Path $cfg[$k] -Force | Out-Null
}

Write-Host "`n== Assemble across both stacks =="
$sel = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
    param($c)
    $set = New-PnTransferSet -Config $c -Kind 'Local'
    try { Get-PnBatchSelection -Config $c -TransferSet $set } finally { $set.Dispose() }
}
$albums = @(@($sel.Units).Albums)
Check 'no source was skipped' { @($sel.SkippedSources).Count -eq 0 }
Check 'every album carries the stack it came from' {
    @($albums | Where-Object { [string]::IsNullOrWhiteSpace($_.Source) }).Count -eq 0
}
Check 'each stack contributed exactly what it held' {
    $s1 = @($albums | Where-Object { $_.Source -eq 'stack1' }).Count
    $s2 = @($albums | Where-Object { $_.Source -eq 'stack2' }).Count
    Write-Host "        stack1 $s1/$($before1.Count), stack2 $s2/$($before2.Count)"
    ($s1 -eq $before1.Count) -and ($s2 -eq $before2.Count)
}

Write-Host "`n== Pull, then Ship, through the real phases =="
$m = InModuleScope PnPipeline -Parameters @{ c = $cfg; u = @($sel.Units) } {
    param($c, $u)
    $mm = New-PnManifest -BatchId 'FLEET' -Units $u -Now (Get-Date)
    Save-PnManifest -Config $c -Manifest $mm
    $set = New-PnTransferSet -Config $c -Kind 'Local'
    try {
        # PULL IS RE-DRIVEN, because that is what the watcher does. A commit that answers
        # FAILED is a MODELLED TRANSIENT: the album stays pending, its attempt counter goes
        # up, and the next pass retries it. On the first real run of this script one album
        # of 45 hit exactly that -- an open read handle on one track blocked the rename of
        # its claim slot, and the same move succeeded by hand a minute later -- so driving
        # the phase once reported an album the gather had "left behind" when the pipeline
        # was behaving exactly as designed. Bounded by the same counter the phase is.
        $tries = [Math]::Max([int]$c.MaxTransientAttempts, 1)
        for ($attempt = 1; $attempt -le $tries; $attempt++) {
            $pr = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $mm
            if ([string]$pr.Outcome -ne 'transient') { break }
            Write-Host "        pull is transient (attempt $attempt of $tries): $($pr.Message)" -ForegroundColor Yellow
        }
        # Platinum Notes is not available here, so the mastering step is skipped
        # and the STAGED copies are shipped. The gather -- which stack an album
        # came from, where it staged, and where it lands -- is what this
        # verifies; PN itself is exercised by the production runbook.
        foreach ($a in @($mm.Albums)) {
            if ($a.Status -ne 'pending') { continue }
            $src = Get-PnSourceStagePath -InputDir $c.PnInputDir `
                       -Source ([string]$a.Source) -RelPath $a.RelPath
            if (-not (Test-Path -LiteralPath $src)) { continue }
            $r = $set.Destination().PushAlbum($src, $a.RelPath)
            Add-PnManifestProperty -Manifest $a -Name 'ShippedTo' -Value ([string]$r.RemotePath)
        }
        Save-PnManifest -Config $c -Manifest $mm
    }
    finally { $set.Dispose() }
    return $mm
}

Check 'each stack staged into its own directory' {
    $scoped = @(Get-ChildItem -LiteralPath $cfg.PnInputDir -Directory -ErrorAction SilentlyContinue |
                Where-Object { $_.Name -like '_src_*' })
    $sources = @(@($m.Albums) | ForEach-Object { $_.Source } | Sort-Object -Unique)
    Write-Host "        staged under: $((@($scoped | ForEach-Object { $_.Name }) -join ', '))"
    $scoped.Count -eq $sources.Count
}
Check 'every album reached the destination' {
    @(@($m.Albums) | Where-Object { [string]::IsNullOrWhiteSpace($_.ShippedTo) }).Count -eq 0
}
Check 'no stack name reached the destination' {
    @(Get-ChildItem -LiteralPath $dest -Recurse -Force -ErrorAction SilentlyContinue |
      Where-Object { $_.Name -like '_src_*' }).Count -eq 0
}
Check 'both stacks emptied their completed trees' {
    $r1 = @(Get-AlbumLeaves -Root $src1); $r2 = @(Get-AlbumLeaves -Root $src2)
    foreach ($l in @($r1 + $r2)) { Write-Host "        left behind: $l" -ForegroundColor Red }
    ($r1.Count -eq 0) -and ($r2.Count -eq 0)
}
Check 'neither claim tree still holds an album' {
    # @(a + b), NOT this: `return @()` from a function emits NOTHING, so with both trees
    # clean the addition is $null + $null and @() around THAT is an array of one $null --
    # a FAIL reporting an empty path. Same family as the `@()` rule in the handoff's §15e.
    # Wrap each call, then add.
    $held = @()
    $held += @(Get-ClaimedAudio -Root $src1)
    $held += @(Get-ClaimedAudio -Root $src2)
    foreach ($f in $held) { Write-Host "        still claimed: $f" -ForegroundColor Red }
    $held.Count -eq 0
}
Check 'where two albums shared a destination, they are the SAME release' {
    # NOT "landed.Count >= before1 + before2". Two sources delivering the same
    # release is the DUPLICATION case, and the design's 8.5 says so explicitly --
    # converging them on one directory is the right outcome, not a loss. Both
    # merges in the first real run were exactly that: stack1 had 5 of Pinups'
    # 7 tracks and stack2 had all 7, so the gather ended on the complete copy;
    # and both stacks held the same 31-track Homework.
    #
    # What must never happen is two DIFFERENT releases in one directory. Their
    # track names would be disjoint, which is precisely what
    # Test-PnDestinationFree keys on, so that is what this asserts.
    $groups = @($m.Albums | Where-Object { $_.ShippedTo } |
                Group-Object -Property ShippedTo | Where-Object { $_.Count -gt 1 })
    Write-Host "        $($groups.Count) destination(s) received more than one album"
    $bad = 0
    foreach ($g in $groups) {
        $sets = @()
        foreach ($a in $g.Group) {
            $staged = Get-PnSourceStagePathLocal -InputDir $cfg.PnInputDir `
                          -Source ([string]$a.Source) -RelPath $a.RelPath
            $names = @(@(Get-ChildItem -LiteralPath $staged -File -ErrorAction SilentlyContinue) |
                       ForEach-Object { $_.Name.ToLowerInvariant() })
            $sets += , $names
        }
        $shared = @($sets[0] | Where-Object { $sets[1] -contains $_ })
        $who = (@($g.Group | ForEach-Object { "$($_.Source):$($_.RelPath)" }) -join '  +  ')
        if ($shared.Count -eq 0) {
            Write-Host "        DIFFERENT RELEASES MERGED: $who" -ForegroundColor Red
            $bad++
        }
        else {
            Write-Host "        same release ($($shared.Count) shared track name(s)): $who"
        }
    }
    $bad -eq 0
}
Check 'no album was lost: every one has a destination that exists' {
    $missing = @($m.Albums | Where-Object {
        (-not $_.ShippedTo) -or (-not (Test-Path -LiteralPath $_.ShippedTo)) })
    $missing.Count -eq 0
}

Write-Host ""
if ($fails -eq 0) { Write-Host "ALL CHECKS PASSED" -ForegroundColor Green }
else { Write-Host "$fails CHECK(S) FAILED" -ForegroundColor Red }
Write-Host "workspace left at $root for inspection"
Write-Host "destination: $dest"
exit $fails
