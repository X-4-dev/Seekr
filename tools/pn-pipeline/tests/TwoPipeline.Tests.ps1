<#
    THE WHOLE CYCLE, for TWO pipelines sharing one fleet and one destination (claims spec
    10.1). Per-phase tests stop at their own boundary, and this repo's worst multi-source
    defect lived in the seam between phases, so this drives Assemble through Housekeep for
    both boxes and asserts on what reaches the destination and what is left on the stacks.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
    . "$PSScriptRoot\ClaimTestHelpers.ps1"

    function New-PairWorld {
        param([string]$Root)
        $w = @{ Root = $Root; Stacks = @('stack1', 'stack2'); Dest = (Join-Path $Root 'music_download') }
        foreach ($s in $w.Stacks) { New-Item -ItemType Directory -Path (Join-Path $Root $s) -Force | Out-Null }
        New-Item -ItemType Directory -Path $w.Dest -Force | Out-Null
        return $w
    }

    function New-PairConfig {
        param([hashtable]$World, [string]$Name, [int]$TargetTracks = 500)
        $box = Join-Path $World.Root $Name
        $cfg = @{
            Root = $box
            BatchesDir = (Join-Path $box 'batches'); FailedDir = (Join-Path $box 'failed')
            StateDir = (Join-Path $box 'state'); LogDir = (Join-Path $box 'logs')
            PnInputDir = (Join-Path $box 'in'); PnOutputDir = (Join-Path $box 'out')
            NtfyUrl = ''; BatchTargetTracks = $TargetTracks; BatchMaxGB = 60; DiskMarginGB = 0
            MaxTransientAttempts = 3; CleanEmptySourceDirs = $true
            MaxAlbumDisambiguation = 20; MaxOutputPathLength = 0
            PipelineName = $Name; ClaimReleaseMinutes = 30; PullChunkGB = 0.0000005; StackFailedRetentionDays = 7
        }
        $cfg['Sources'] = @($World.Stacks | ForEach-Object {
            $p = Join-Path $World.Root $_
            @{ Name = $_; CompletedPath = $p; LocalCompletedRoot = $p } })
        $cfg['Destination'] = @{ MusicDownloadPath = $World.Dest; LocalMusicDownloadRoot = $World.Dest }
        foreach ($d in @($cfg.BatchesDir, $cfg.FailedDir, $cfg.StateDir, $cfg.LogDir, $cfg.PnInputDir, $cfg.PnOutputDir)) {
            New-Item -ItemType Directory -Path $d -Force | Out-Null
        }
        return $cfg
    }

    function Add-PairAlbum {
        param([hashtable]$World, [string]$Stack, [string]$RelPath, [string[]]$Tracks = @('01.mp3', '02.mp3'))
        New-PnTestAlbum -Path (Join-Path (Join-Path $World.Root $Stack) $RelPath) -Tracks $Tracks -Size 200
    }

    function Invoke-PairAssemble {
        param([hashtable]$Config)
        InModuleScope PnPipeline -Parameters @{ c = $Config } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try { Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date) } finally { $set.Dispose() }
        }
    }

    function Invoke-PairCycle {
        param([hashtable]$Config)
        InModuleScope PnPipeline -Parameters @{ c = $Config } {
            param($c)
            $m = Get-PnActiveManifest -Config $c
            if ($null -eq $m) { return $null }
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            $worker = New-PnWorker -Config $c -Kind 'Mock'
            try {
                $r = Invoke-PnBatchCycle -Config $c -TransferSet $set -Worker $worker -Manifest $m
                return [PSCustomObject]@{ Cycle = $r; Manifest = $m }
            }
            finally { $set.Dispose() }
        }
    }

    function Set-PairClaimAge {
        param([hashtable]$World, [string]$Name, [int]$Minutes)
        foreach ($s in $World.Stacks) {
            $b = Join-Path $World.Root "$s\.pn-claim\$Name"
            if (-not (Test-Path -LiteralPath $b)) { continue }
            foreach ($c in @(Get-ChildItem -LiteralPath $b -Directory | Where-Object { -not $_.Name.StartsWith('.') })) {
                Set-PnTestDirAge -Path $c.FullName -Minutes $Minutes
            }
        }
    }

    function Get-PairAlbums {
        param([hashtable[]]$Configs)
        $rows = foreach ($c in $Configs) {
            foreach ($d in @(Get-ChildItem -LiteralPath $c.BatchesDir -Directory)) {
                $m = Get-Content -LiteralPath (Join-Path $d.FullName 'manifest.json') -Raw | ConvertFrom-Json
                foreach ($a in @($m.Albums)) {
                    [PSCustomObject]@{ Box = $c.PipelineName; Key = "$($a.Source)|$($a.RelPath)"; Status = $a.Status }
                }
            }
        }
        return @($rows)
    }

    function Assert-PairOutcome {
        param([hashtable]$World, [hashtable[]]$Configs, [int]$Expected, [int]$Suffixed = 0)
        $rows = Get-PairAlbums -Configs $Configs
        $shipped = @($rows | Where-Object Status -eq 'shipped')
        $shipped.Count | Should -Be $Expected -Because 'every album ships once'
        @($shipped | Group-Object Key | Where-Object Count -gt 1).Count | Should -Be 0 -Because 'no album ships from both boxes'

        $albumDirs = @(Get-ChildItem -LiteralPath $World.Dest -Directory -Recurse |
                       Where-Object { @(Get-ChildItem -LiteralPath $_.FullName -File -Filter '*_pn.*').Count -gt 0 })
        $albumDirs.Count | Should -Be $Expected
        @($albumDirs | Where-Object { $_.Name -match ' \(\d+\)$' }).Count | Should -Be $Suffixed

        foreach ($s in $World.Stacks) {
            $root = Join-Path $World.Root $s
            @(Get-ChildItem -LiteralPath $root -Force | Where-Object { $_.Name -ne '.pn-claim' }).Count |
                Should -Be 0 -Because "$s holds nothing but the claim tree once both boxes finish"
            $tree = Join-Path $root '.pn-claim'
            if (Test-Path -LiteralPath $tree) {
                $bad = @(Get-ChildItem -LiteralPath $tree -Recurse -Force | Where-Object { $_.Name -notmatch '^(pnA|pnB|\.owner-[0-9a-f]{32})$' })
                $bad.Count | Should -Be 0 -Because ('only owner markers remain; found ' + (($bad | ForEach-Object { $_.FullName }) -join ', '))
            }
        }
        foreach ($c in $Configs) {
            @(Get-ChildItem -LiteralPath $c.PnInputDir -Recurse -Force -File | Where-Object Name -ne '.pn-batch.json').Count | Should -Be 0 -Because "$($c.PipelineName) keeps no provisional copy"
        }
    }
}

Describe 'Two pipelines, one fleet' {
    BeforeEach {
        $script:W = New-PairWorld -Root (Join-Path $TestDrive ('w' + [guid]::NewGuid().ToString('n').Substring(0, 8)))
        foreach ($i in 1..4) { Add-PairAlbum -World $script:W -Stack 'stack1' -RelPath "Artist$i\Album" }
        foreach ($i in 5..8) { Add-PairAlbum -World $script:W -Stack 'stack2' -RelPath "Artist$i\Album" }
        $script:A = New-PairConfig -World $script:W -Name 'pnA' -TargetTracks 8
        $script:B = New-PairConfig -World $script:W -Name 'pnB' -TargetTracks 8
    }

    It '(a) splits the fleet between them and ships every album exactly once' {
        (Invoke-PairAssemble -Config $script:A).Outcome | Should -Be 'ok'
        (Invoke-PairAssemble -Config $script:B).Outcome | Should -Be 'ok'
        (Invoke-PairCycle -Config $script:A).Cycle.Outcome | Should -Be 'ok'
        (Invoke-PairCycle -Config $script:B).Cycle.Outcome | Should -Be 'ok'
        Assert-PairOutcome -World $script:W -Configs @($script:A, $script:B) -Expected 8
    }

    It '(b) a second pipeline assembling in the middle of the first one''s Pull takes only what is left' {
        $bOutcome = InModuleScope PnPipeline -Parameters @{ a = $script:A; b = $script:B } {
            param($a, $b)
            $script:pairB = $b
            $script:pairBDone = $false
            $script:pairBResult = $null
            # Write-PnProgress runs on the watcher's thread inside Pull's item callback, after
            # the first item of the first chunk: the moment another box would really assemble.
            Mock Write-PnProgress {
                if ($script:pairBDone) { return }
                $script:pairBDone = $true
                $setB = New-PnTransferSet -Config $script:pairB -Kind 'Local'
                try { $script:pairBResult = Invoke-PnAssemblePhase -Config $script:pairB -TransferSet $setB -Now (Get-Date) }
                finally { $setB.Dispose() }
            }
            $set = New-PnTransferSet -Config $a -Kind 'Local'
            $worker = New-PnWorker -Config $a -Kind 'Mock'
            try {
                $m = (Invoke-PnAssemblePhase -Config $a -TransferSet $set -Now (Get-Date)).Manifest
                $null = Invoke-PnBatchCycle -Config $a -TransferSet $set -Worker $worker -Manifest $m
            }
            finally { $set.Dispose() }
            $script:pairBResult.Outcome
        }
        $bOutcome | Should -Be 'ok'
        (Invoke-PairCycle -Config $script:B).Cycle.Outcome | Should -Be 'ok'
        Assert-PairOutcome -World $script:W -Configs @($script:A, $script:B) -Expected 8
    }

    It '(c) the loser of a same-moment Assemble refills once and then goes idle' {
        foreach ($s in $script:W.Stacks) { Get-ChildItem -LiteralPath (Join-Path $script:W.Root $s) -Force | Remove-Item -Recurse -Force }
        Add-PairAlbum -World $script:W -Stack 'stack1' -RelPath 'Only\Album'
        $r = InModuleScope PnPipeline -Parameters @{ a = $script:A; b = $script:B } {
            param($a, $b)
            $setB = New-PnTransferSet -Config $b -Kind 'Local'
            try {
                $script:pairSnap = Get-PnBatchSelection -Config $b -TransferSet $setB
                $setA = New-PnTransferSet -Config $a -Kind 'Local'
                try { $null = Invoke-PnAssemblePhase -Config $a -TransferSet $setA -Now (Get-Date) } finally { $setA.Dispose() }
                $script:pairSel = 0
                Mock Get-PnBatchSelection {
                    $script:pairSel++
                    if ($script:pairSel -eq 1) { return $script:pairSnap }
                    return [PSCustomObject]@{ Source = 'walk'; Units = @(); Unstageable = @(); SkippedSources = @()
                        FaultedSources = @(); SkippedReasons = @{}; EmptySources = @(); SuspectSources = @()
                        AnsweredSources = @('stack1', 'stack2'); SourcesAnswered = 2 }
                }
                [PSCustomObject]@{ Result = (Invoke-PnAssemblePhase -Config $b -TransferSet $setB -Now (Get-Date)); Calls = $script:pairSel }
            }
            finally { $setB.Dispose() }
        }
        $r.Result.Outcome | Should -Be 'idle'
        $r.Result.Message | Should -Match 'claimed by another pipeline'
        $r.Result.Key     | Should -Be 'lost' -Because 'status and watch must not read a lost race as empty stacks'
        $r.Calls | Should -Be 2
        (Invoke-PairCycle -Config $script:A).Cycle.Outcome | Should -Be 'ok'
        Assert-PairOutcome -World $script:W -Configs @($script:A, $script:B) -Expected 1
    }

    It '(c2) a box with nothing unclaimed left names the pipeline holding the claims' {
        # MEASURED 2026-09-17: one box claimed every album on both stacks and the other logged
        # plain "nothing to assemble", word for word what empty stacks say.
        $script:A.BatchTargetTracks = 500
        (Invoke-PairAssemble -Config $script:A).Outcome | Should -Be 'ok'
        $b = Invoke-PairAssemble -Config $script:B
        $b.Outcome | Should -Be 'idle'
        $b.Message | Should -Be "nothing to assemble that another pipeline has not claimed: 'pnA' holds 4 album(s) on 'stack1', 4 on 'stack2'"
        $b.Key     | Should -Be 'claimed:pnA'
    }

    It '(c3) empty stacks still say plain "nothing to assemble"' {
        foreach ($s in $script:W.Stacks) { Get-ChildItem -LiteralPath (Join-Path $script:W.Root $s) -Force | Remove-Item -Recurse -Force }
        $b = Invoke-PairAssemble -Config $script:B
        $b.Outcome | Should -Be 'idle'
        $b.Message | Should -Be 'nothing to assemble'
        $b.Key     | Should -Be 'empty'
    }

    It '(c4) claims released from a quiet pipeline are not reported as held' {
        # The reap runs first, so what it returned to the stack is gathered, not named.
        $script:A.BatchTargetTracks = 500
        (Invoke-PairAssemble -Config $script:A).Outcome | Should -Be 'ok'
        Set-PairClaimAge -World $script:W -Name 'pnA' -Minutes 120
        $script:B.BatchTargetTracks = 500
        $b = Invoke-PairAssemble -Config $script:B
        $b.Outcome | Should -Be 'ok'
        (Invoke-PairCycle -Config $script:B).Cycle.Outcome | Should -Be 'ok'
        $again = Invoke-PairAssemble -Config $script:B
        $again.Message | Should -Be 'nothing to assemble'
    }

    It '(d) two releases sharing one Artist\Album on two stacks ship to Album and Album (2)' {
        foreach ($s in $script:W.Stacks) { Get-ChildItem -LiteralPath (Join-Path $script:W.Root $s) -Force | Remove-Item -Recurse -Force }
        Add-PairAlbum -World $script:W -Stack 'stack1' -RelPath 'Shared\Album' -Tracks @('s1a.mp3', 's1b.mp3')
        Add-PairAlbum -World $script:W -Stack 'stack2' -RelPath 'Shared\Album' -Tracks @('s2a.mp3')
        $script:A.BatchTargetTracks = 2
        (Invoke-PairAssemble -Config $script:A).Outcome | Should -Be 'ok'
        (Invoke-PairAssemble -Config $script:B).Outcome | Should -Be 'ok'
        (Invoke-PairCycle -Config $script:A).Cycle.Outcome | Should -Be 'ok'
        (Invoke-PairCycle -Config $script:B).Cycle.Outcome | Should -Be 'ok'
        Assert-PairOutcome -World $script:W -Configs @($script:A, $script:B) -Expected 2 -Suffixed 1
    }

    It '(e) a pipeline silent past ClaimReleaseMinutes is reaped, and cedes everything uncommitted when it returns' {
        (Invoke-PairAssemble -Config $script:A).Outcome | Should -Be 'ok'
        Set-PairClaimAge -World $script:W -Name 'pnA' -Minutes 120
        $script:B.BatchTargetTracks = 500
        (Invoke-PairAssemble -Config $script:B).Outcome | Should -Be 'ok'
        (Invoke-PairCycle -Config $script:B).Cycle.Outcome | Should -Be 'ok'
        $a = Invoke-PairCycle -Config $script:A
        $a.Cycle.Outcome | Should -Be 'ok'
        @($a.Manifest.Albums | Where-Object Status -eq 'ceded').Count | Should -Be 4
        Assert-PairOutcome -World $script:W -Configs @($script:A, $script:B) -Expected 8
    }

    It '(f) a commit recorded on the stack but not in the manifest survives a reap' {
        $m = (Invoke-PairAssemble -Config $script:A).Manifest
        $first = @($m.Albums | Sort-Object ClaimSlot)[0]
        $stackRoot = Join-Path $script:W.Root $first.Source
        # The crash: the transfer landed and the commit rename ran, but manifest.json never heard.
        $local = InModuleScope PnPipeline -Parameters @{ c = $script:A; a = $first } {
            param($c, $a) Get-PnSourceStagePath -InputDir $c.PnInputDir -Source $a.Source -RelPath $a.RelPath
        }
        $slotDir = Join-Path $stackRoot ($first.ClaimRelPath -replace '/', '\')
        New-Item -ItemType Directory -Path $local -Force | Out-Null
        Get-ChildItem -LiteralPath $slotDir -File | Copy-Item -Destination $local
        $null = InModuleScope PnPipeline -Parameters @{ r = $stackRoot; m = $m; a = $first } {
            param($r, $m, $a) Invoke-PnLocalCommit -Root $r -Name 'pnA' -BatchId $m.BatchId -Slots @($a.ClaimSlot)
        }
        Set-PairClaimAge -World $script:W -Name 'pnA' -Minutes 120
        $script:B.BatchTargetTracks = 500
        (Invoke-PairAssemble -Config $script:B).Outcome | Should -Be 'ok'
        (Invoke-PairCycle -Config $script:B).Cycle.Outcome | Should -Be 'ok'
        $a = Invoke-PairCycle -Config $script:A
        $a.Cycle.Outcome | Should -Be 'ok'
        @($a.Manifest.Albums | Where-Object Status -eq 'shipped').Count | Should -Be 1 -Because 'the tombstone says ALREADY'
        Assert-PairOutcome -World $script:W -Configs @($script:A, $script:B) -Expected 8
    }

    It '(g) a verified local copy does not make an album this pipeline''s after its claim was reaped' {
        $m = (Invoke-PairAssemble -Config $script:A).Manifest
        foreach ($al in @($m.Albums)) {
            $local = InModuleScope PnPipeline -Parameters @{ c = $script:A; a = $al } {
                param($c, $a) Get-PnSourceStagePath -InputDir $c.PnInputDir -Source $a.Source -RelPath $a.RelPath
            }
            $slotDir = Join-Path (Join-Path $script:W.Root $al.Source) ($al.ClaimRelPath -replace '/', '\')
            New-Item -ItemType Directory -Path $local -Force | Out-Null
            Get-ChildItem -LiteralPath $slotDir -File | Copy-Item -Destination $local
        }
        Set-PairClaimAge -World $script:W -Name 'pnA' -Minutes 120
        $script:B.BatchTargetTracks = 500
        (Invoke-PairAssemble -Config $script:B).Outcome | Should -Be 'ok'
        (Invoke-PairCycle -Config $script:B).Cycle.Outcome | Should -Be 'ok'
        $a = Invoke-PairCycle -Config $script:A
        @($a.Manifest.Albums | Where-Object Status -eq 'ceded').Count | Should -Be 4
        Assert-PairOutcome -World $script:W -Configs @($script:A, $script:B) -Expected 8
    }
}
