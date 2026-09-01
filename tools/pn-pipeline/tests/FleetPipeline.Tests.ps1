<#
    THE WHOLE CYCLE, across two sources -- not one phase of it.

    Phase 3 scoped Pull's staging directory by source and stopped there. Every phase
    after it went on computing Combine(PnInputDir, RelPath), so a fleet album staged at
    `_src_stack2\A\B` was invisible to Process, produced no outputs, and killed the
    batch at Collect with "no outputs found" -- AFTER Pull had deleted it from its
    stack. Measured 2026-09-01 by driving a two-source batch through Invoke-PnBatchCycle,
    which nothing did: the phase's own tests each stopped at their own boundary and its
    verification script jumped from Pull straight to PushAlbum by hand.

    So this file's subject is the SEAM BETWEEN the phases, and the only way to test that
    is to run all of them.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-FleetAlbum {
        param([string]$Path, [hashtable]$Files)
        New-Item -ItemType Directory -Path $Path -Force | Out-Null
        foreach ($n in $Files.Keys) {
            Set-Content -LiteralPath (Join-Path $Path $n) -Value ('x' * $Files[$n]) -NoNewline
        }
    }

    function New-FleetConfig {
        param([string]$Root, [string[]]$SourceNames = @('stack1', 'stack2'))

        $cfg = @{
            Root = $Root
            BatchesDir = (Join-Path $Root 'batches'); FailedDir = (Join-Path $Root 'failed')
            StateDir   = (Join-Path $Root 'state');   LogDir    = (Join-Path $Root 'logs')
            PnInputDir = (Join-Path $Root '2process')
            PnOutputDir = (Join-Path $Root 'processed')
            NtfyUrl = ''; BatchTargetTracks = 500; BatchMaxGB = 60
            MaxTransientAttempts = 3; CleanEmptySourceDirs = $true
            MaxAlbumDisambiguation = 20; MaxOutputPathLength = 0
        }
        $srcs = @()
        foreach ($n in $SourceNames) {
            $p = Join-Path $Root $n
            $srcs += @{ Name = $n; CompletedPath = $p; LocalCompletedRoot = $p }
        }
        $cfg['Sources'] = $srcs
        $dest = Join-Path $Root 'music_download'
        $cfg['Destination'] = @{ MusicDownloadPath = $dest; LocalMusicDownloadRoot = $dest }

        foreach ($d in @($cfg.BatchesDir, $cfg.FailedDir, $cfg.StateDir, $cfg.LogDir,
                         $cfg.PnInputDir, $cfg.PnOutputDir, $dest)) {
            New-Item -ItemType Directory -Path $d -Force | Out-Null
        }
        foreach ($s in $srcs) { New-Item -ItemType Directory -Path $s.CompletedPath -Force | Out-Null }
        return $cfg
    }

    function Invoke-FleetCycle {
        param([hashtable]$Config)
        return (InModuleScope PnPipeline -Parameters @{ c = $Config } {
            param($c)
            $set    = New-PnTransferSet -Config $c -Kind 'Local'
            $worker = New-PnWorker -Config $c -Kind 'Mock'
            try {
                $a = Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)
                if (-not $a.Success) {
                    return [PSCustomObject]@{ Assemble = $a; Cycle = $null; Manifest = $null }
                }
                $r = Invoke-PnBatchCycle -Config $c -TransferSet $set -Worker $worker -Manifest $a.Manifest
                return [PSCustomObject]@{ Assemble = $a; Cycle = $r; Manifest = $a.Manifest }
            }
            finally { $set.Dispose() }
        })
    }
}

Describe 'A two-source batch reaches the destination' {

    BeforeEach {
        $script:Root = Join-Path $TestDrive ('f' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        New-Item -ItemType Directory -Path $script:Root -Force | Out-Null
        $script:Cfg  = New-FleetConfig -Root $script:Root
        $script:Dest = $script:Cfg.Destination.MusicDownloadPath

        New-FleetAlbum -Path (Join-Path $script:Root 'stack1\Radiohead\Kid A')  -Files @{ '01.mp3' = 100; '02.mp3' = 100 }
        New-FleetAlbum -Path (Join-Path $script:Root 'stack2\Portishead\Dummy') -Files @{ '01.mp3' = 100 }
        # THE COLLISION: one Artist\Album on both stacks, holding different releases.
        New-FleetAlbum -Path (Join-Path $script:Root 'stack1\Shared\Album') -Files @{ 's1a.mp3' = 50; 's1b.mp3' = 50 }
        New-FleetAlbum -Path (Join-Path $script:Root 'stack2\Shared\Album') -Files @{ 's2a.mp3' = 70 }
    }

    It 'runs every phase to done' {
        # The regression this file exists for. Before the staging path was carried past
        # Pull this returned systemic, "no outputs found under ...\processed", with all
        # four albums already deleted from their stacks.
        $out = Invoke-FleetCycle -Config $script:Cfg
        $out.Cycle.Outcome | Should -Be 'ok'
        $out.Manifest.Phase | Should -Be 'done'
    }

    It 'marks every album shipped, from both stacks' {
        $out = Invoke-FleetCycle -Config $script:Cfg
        @(@($out.Manifest.Albums) | Where-Object { $_.Status -eq 'shipped' }).Count | Should -Be 4
    }

    It 'ships both copies of the shared path, each with its OWN tracks' {
        # The albums are different releases. Merging them, or shipping one twice, both
        # produce a directory that looks right and holds the wrong audio.
        $null = Invoke-FleetCycle -Config $script:Cfg
        Test-Path -LiteralPath (Join-Path $script:Dest 'Shared\Album\s1a_pn.mp3')     | Should -BeTrue
        Test-Path -LiteralPath (Join-Path $script:Dest 'Shared\Album\s1b_pn.mp3')     | Should -BeTrue
        Test-Path -LiteralPath (Join-Path $script:Dest 'Shared\Album (2)\s2a_pn.mp3') | Should -BeTrue
        Test-Path -LiteralPath (Join-Path $script:Dest 'Shared\Album\s2a_pn.mp3')     | Should -BeFalse
    }

    It 'leaves no source name anywhere in the destination' {
        # /music_download is a beets inbox: a '_src_stack2' in it would file the library
        # differently depending on which stack won the download. Source scoping stops at
        # the local staging tree.
        $null = Invoke-FleetCycle -Config $script:Cfg
        @(Get-ChildItem -LiteralPath $script:Dest -Recurse -Force |
          Where-Object { $_.Name -like '_src_*' }).Count | Should -Be 0
    }

    It 'empties both staging trees' {
        # Housekeep must reach into the source-scoped subdirectories too, or the next
        # batch's Stage quarantines the lot as orphaned output.
        $null = Invoke-FleetCycle -Config $script:Cfg
        @(Get-ChildItem -LiteralPath $script:Cfg.PnInputDir  -Recurse -Force).Count | Should -Be 0
        @(Get-ChildItem -LiteralPath $script:Cfg.PnOutputDir -Recurse -Force).Count | Should -Be 0
    }
}

Describe 'One stack fails while the other ships' {

    BeforeEach {
        $script:Root = Join-Path $TestDrive ('g' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        New-Item -ItemType Directory -Path $script:Root -Force | Out-Null
        $script:Cfg  = New-FleetConfig -Root $script:Root
        $script:Dest = $script:Cfg.Destination.MusicDownloadPath

        New-FleetAlbum -Path (Join-Path $script:Root 'stack1\Shared\Album') -Files @{ 's1a.mp3' = 50 }
        New-FleetAlbum -Path (Join-Path $script:Root 'stack2\Shared\Album') -Files @{ 's2a.mp3' = 70 }
    }

    It 'quarantines only the copy that failed, and ships the other' {
        # Both albums have ONE RelPath. Every per-album map keyed on that path applies one
        # album's verdict to both: the survivor was marked with the failure, or the
        # casualty was marked shipped without ever being sent.
        $cfg = $script:Cfg
        $out = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set    = New-PnTransferSet -Config $c -Kind 'Local'
            $worker = New-PnWorker -Config $c -Kind 'Mock'
            try {
                $a = Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)
                $m = $a.Manifest
                foreach ($p in @('assembled', 'pulled', 'staged')) {
                    if ($m.Phase -eq 'assembled') { $null = Invoke-PnPullPhase  -Config $c -TransferSet $set -Manifest $m }
                    if ($m.Phase -eq 'pulled')    { $null = Invoke-PnStagePhase -Config $c -Manifest $m }
                    if ($m.Phase -eq 'staged')    { $null = Invoke-PnProcessPhase -Config $c -Worker $worker -Manifest $m }
                }
                # Destroy stack2's mastered output only. Collect must fail exactly that
                # album and leave stack1's copy of the same path alone.
                $gone = Get-PnSourceStagePath -InputDir $c.PnOutputDir -Source 'stack2' -RelPath 'Shared\Album'
                Remove-Item -LiteralPath $gone -Recurse -Force
                $null = Invoke-PnCollectPhase -Config $c -Manifest $m
                $null = Invoke-PnShipPhase -Config $c -Transfer $set.Destination() -Manifest $m
                return $m
            }
            finally { $set.Dispose() }
        }

        $s1 = @(@($out.Albums) | Where-Object { $_.Source -eq 'stack1' })[0]
        $s2 = @(@($out.Albums) | Where-Object { $_.Source -eq 'stack2' })[0]
        $s1.Status | Should -Be 'shipped'
        $s2.Status | Should -Be 'quarantined'
        Test-Path -LiteralPath (Join-Path $script:Dest 'Shared\Album\s1a_pn.mp3') | Should -BeTrue
    }

    It 'quarantines each stack copy into its own failed directory' {
        # Both halves are saved under failed\<batch>\<album>\input, and the album is
        # already gone from its stack -- so an unscoped path has the second copy
        # overwrite the first's input, destroying the only copy left, inside the
        # function whose whole job is to save it.
        $cfg = $script:Cfg
        $null = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set    = New-PnTransferSet -Config $c -Kind 'Local'
            $worker = New-PnWorker -Config $c -Kind 'Mock'
            try {
                $a = Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)
                $m = $a.Manifest
                $null = Invoke-PnPullPhase    -Config $c -TransferSet $set -Manifest $m
                $null = Invoke-PnStagePhase   -Config $c -Manifest $m
                $null = Invoke-PnProcessPhase -Config $c -Worker $worker -Manifest $m
                # No outputs at all: Collect quarantines both copies.
                Get-ChildItem -LiteralPath $c.PnOutputDir -Force | Remove-Item -Recurse -Force
                foreach ($alb in @($m.Albums)) {
                    Move-PnAlbumToFailed -Config $c -Manifest $m -RelPath $alb.RelPath `
                        -Source ([string]$alb.Source) -Reason 'test'
                }
                return $m
            }
            finally { $set.Dispose() }
        }

        $saved = @(Get-ChildItem -LiteralPath $script:Cfg.FailedDir -Directory -Recurse -Filter 'input')
        $saved.Count | Should -Be 2
        @(@($saved) | ForEach-Object { @(Get-ChildItem -LiteralPath $_.FullName -File).Name } |
          Sort-Object) | Should -Be @('s1a.mp3', 's2a.mp3')
    }
}

Describe 'The whole fleet being down is not an idle pipeline' {

    It 'reports transient, not idle, when no source could be listed' {
        # Both causes of an empty batch look identical from Assemble -- every source is
        # empty, or every source is unreachable -- and calling the second 'idle' leaves a
        # watcher logging nothing while the fleet is down. It is also the behaviour a
        # single-host deployment had before the fleet existed: a download server that
        # would not answer failed Assemble outright.
        $root = Join-Path $TestDrive ('h' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        New-Item -ItemType Directory -Path $root -Force | Out-Null
        $cfg = New-FleetConfig -Root $root
        foreach ($s in @($cfg.Sources)) { Remove-Item -LiteralPath $s.CompletedPath -Recurse -Force }

        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try { Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date) }
            finally { $set.Dispose() }
        }
        $r.Outcome | Should -Be 'transient'
        $r.Message | Should -Match 'stack1'
    }

    It 'is still idle when every source answers and has nothing' {
        $root = Join-Path $TestDrive ('i' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        New-Item -ItemType Directory -Path $root -Force | Out-Null
        $cfg = New-FleetConfig -Root $root

        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try { Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date) }
            finally { $set.Dispose() }
        }
        $r.Outcome | Should -Be 'idle'
    }

    It 'names the reason a source was skipped' {
        # 'connection refused', 'no such directory' and 'permission denied' are three
        # different mornings. The name alone sends an operator to a host with nothing
        # to go on.
        $root = Join-Path $TestDrive ('j' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        New-Item -ItemType Directory -Path $root -Force | Out-Null
        $cfg = New-FleetConfig -Root $root
        Remove-Item -LiteralPath (Join-Path $root 'stack2') -Recurse -Force

        $sel = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try { Get-PnBatchSelection -Config $c -TransferSet $set } finally { $set.Dispose() }
        }
        @($sel.SkippedSources) | Should -Be @('stack2')
        [string]$sel.SkippedReasons['stack2'] | Should -Match 'does not exist'
    }
}
