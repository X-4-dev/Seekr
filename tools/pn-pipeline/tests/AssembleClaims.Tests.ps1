BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
    . "$PSScriptRoot\ClaimTestHelpers.ps1"

    function New-ClaimFleetConfig {
        param([string]$Root, [string]$Name = 'pnA', [int]$Target = 500)
        $cfg = @{
            Root = $Root
            BatchesDir = (Join-Path $Root 'batches'); FailedDir = (Join-Path $Root 'failed')
            StateDir = (Join-Path $Root 'state'); LogDir = (Join-Path $Root 'logs')
            PnInputDir = (Join-Path $Root 'in'); PnOutputDir = (Join-Path $Root 'out')
            NtfyUrl = ''; BatchTargetTracks = $Target; BatchMaxGB = 60; DiskMarginGB = 0
            MaxTransientAttempts = 3; CleanEmptySourceDirs = $true; MaxAlbumDisambiguation = 20
            PipelineName = $Name; ClaimReleaseMinutes = 30; PullChunkGB = 10; StackFailedRetentionDays = 7
        }
        $stack = Join-Path $Root 'stack1'
        $cfg['Sources'] = @(@{ Name = 'stack1'; CompletedPath = $stack; LocalCompletedRoot = $stack })
        $dest = Join-Path $Root 'dest'
        $cfg['Destination'] = @{ MusicDownloadPath = $dest; LocalMusicDownloadRoot = $dest }
        foreach ($d in @($cfg.BatchesDir, $cfg.FailedDir, $cfg.StateDir, $cfg.LogDir, $cfg.PnInputDir, $cfg.PnOutputDir, $stack, $dest)) {
            New-Item -ItemType Directory -Path $d -Force | Out-Null
        }
        return $cfg
    }

    function Invoke-ClaimAssemble {
        param([hashtable]$Config)
        InModuleScope PnPipeline -Parameters @{ c = $Config } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try { Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date) } finally { $set.Dispose() }
        }
    }

    function Get-ClaimLog {
        param([hashtable]$Config)
        $p = Join-Path $Config.LogDir "pipeline-$(Get-Date -f yyyy-MM-dd).log"
        if (Test-Path -LiteralPath $p) { return (Get-Content -LiteralPath $p -Raw) }
        return ''
    }
}

Describe 'Assemble claims what it selects' {
    BeforeEach {
        # Refusals live for the WATCHER PROCESS, and a Pester run is one process: a stack refused
        # by one test would still be backing off in the next, and its albums dropped as refused.
        InModuleScope PnPipeline { $script:PnClaimRefusals = @{}; $script:PnClaimUnsafe = @{}; $script:PnLastClaimRefused = '' }
        $script:root  = Join-Path $TestDrive ('a' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $script:cfg   = New-ClaimFleetConfig -Root $script:root
        $script:stack = $script:cfg.Sources[0].LocalCompletedRoot
        foreach ($i in 1..4) { New-PnTestAlbum -Path (Join-Path $script:stack "Artist$i\Album") }
    }

    It 'claims every selected album into a numbered slot and records it on the manifest' {
        $r = Invoke-ClaimAssemble -Config $script:cfg
        $r.Outcome | Should -Be 'ok'
        $albums = @($r.Manifest.Albums)
        $albums.Count | Should -Be 4
        foreach ($a in $albums) {
            $a.ClaimSlot | Should -Match '^a\d{4}$'
            $a.ClaimRelPath | Should -Be ".pn-claim/pnA/$($r.Manifest.BatchId)/$($a.ClaimSlot)"
            Test-Path -LiteralPath (Join-Path $script:stack ($a.ClaimRelPath -replace '/', '\')) | Should -BeTrue
        }
        @(Get-ChildItem -LiteralPath $script:stack -Directory | Where-Object { $_.Name -like 'Artist*' } |
          ForEach-Object { Get-ChildItem -LiteralPath $_.FullName -Directory }).Count | Should -Be 0
        [IO.File]::ReadAllText((Join-Path $script:cfg.StateDir "claim-slot-$($r.Manifest.BatchId)")).Trim() | Should -Be '5'
    }

    It 'claims a flat album and the album beneath it, child first' {
        New-PnTestAlbum -Path (Join-Path $script:stack 'Solo')
        New-PnTestAlbum -Path (Join-Path $script:stack 'Solo\Live')
        $r = Invoke-ClaimAssemble -Config $script:cfg
        @($r.Manifest.Albums | Where-Object { $_.RelPath -eq 'Solo' -or $_.RelPath -eq 'Solo\Live' }).Count | Should -Be 2
        @($r.Manifest.Albums | Where-Object { -not $_.ClaimSlot }).Count | Should -Be 0
    }

    It 'returns its own orphaned claims before selecting, and selects them again' {
        $null = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; s = $script:stack } {
            param($c, $s)
            $id = Get-PnPipelineIdentity -Config $c
            Invoke-PnLocalClaim -Root $s -Name $id.Name -Token $id.Token -BatchId 'OLD' `
                -Items @([PSCustomObject]@{ Slot = 'a0001'; RelPath = 'Artist1\Album' })
        }
        $r = Invoke-ClaimAssemble -Config $script:cfg
        @($r.Manifest.Albums).Count | Should -Be 4
        Test-Path -LiteralPath (Join-Path $script:stack '.pn-claim\pnA\OLD') | Should -BeFalse
        (Get-ClaimLog -Config $script:cfg) | Should -Match 'orphaned claim'
    }

    It 'reaps another pipeline''s stale claims before selecting, and gathers those albums' {
        $null = InModuleScope PnPipeline -Parameters @{ s = $script:stack } {
            param($s)
            Invoke-PnLocalClaim -Root $s -Name 'pnB' -Token ('b' * 32) -BatchId 'B9' `
                -Items @([PSCustomObject]@{ Slot = 'a0001'; RelPath = 'Artist1\Album' }, [PSCustomObject]@{ Slot = 'a0002'; RelPath = 'Artist2\Album' })
        }
        Set-PnTestDirAge -Path (Join-Path $script:stack '.pn-claim\pnB\B9') -Minutes 120
        $r = Invoke-ClaimAssemble -Config $script:cfg
        @($r.Manifest.Albums).Count | Should -Be 4
        (Get-ClaimLog -Config $script:cfg) | Should -Match "released 2 claim\(s\).*pipeline 'pnB'"
    }

    It 'leaves another pipeline''s FRESH claims alone' {
        $null = InModuleScope PnPipeline -Parameters @{ s = $script:stack } {
            param($s)
            Invoke-PnLocalClaim -Root $s -Name 'pnB' -Token ('b' * 32) -BatchId 'B9' `
                -Items @([PSCustomObject]@{ Slot = 'a0001'; RelPath = 'Artist1\Album' })
        }
        $r = Invoke-ClaimAssemble -Config $script:cfg
        @($r.Manifest.Albums).Count | Should -Be 3
        Test-Path -LiteralPath (Join-Path $script:stack '.pn-claim\pnB\B9\a0001') | Should -BeTrue
    }

    It 'is not refused by its own claim directory after StateDir is deleted, as a redeploy does' {
        # Production, 2026-09-14: one box, StateDir deleted at a redeploy, then refused on its own
        # stack as "owned by .owner-<old token>" -- for ever, since no pipeline releases its own name.
        $first = Invoke-ClaimAssemble -Config $script:cfg
        $first.Outcome | Should -Be 'ok'

        Remove-Item -LiteralPath $script:cfg.StateDir -Recurse -Force
        New-Item -ItemType Directory -Path $script:cfg.StateDir -Force | Out-Null
        # A new watcher run, as after the redeploy.
        InModuleScope PnPipeline { $script:PnClaimRefusals = @{}; $script:PnClaimUnsafe = @{}; $script:PnLastClaimRefused = '' }

        $second = Invoke-ClaimAssemble -Config $script:cfg
        $second.Outcome | Should -Be 'ok'
        (Get-ClaimLog -Config $script:cfg) | Should -Not -Match 'NOT gathered from'
    }

    It 'refuses a source whose claim directory another token owns, loudly' {
        New-Item -ItemType Directory -Path (Join-Path $script:stack ('.pn-claim\pnA\.owner-' + ('f' * 32))) -Force | Out-Null
        $r = Invoke-ClaimAssemble -Config $script:cfg
        $r.Success | Should -BeFalse
        # IDLE, not transient (2026-09-14): a refused stack is kept out of selection, so with
        # it the only source there is nothing to assemble. 'transient' repeated every poll.
        $r.Outcome | Should -Be 'idle'
        (Get-ClaimLog -Config $script:cfg) | Should -Match "source 'stack1' was NOT gathered from"
        Test-Path -LiteralPath (Join-Path $script:stack 'Artist1\Album\01.mp3') | Should -BeTrue
    }

    It 'reports transient, not idle, when nothing was won and nothing was lost to another pipeline' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $set.Source('stack1') | Add-Member -MemberType ScriptMethod -Name ClaimAlbums -Force -Value {
                    param([string]$Name, [string]$Token, [string]$BatchId, [object[]]$Items)
                    $res = New-PnClaimResult
                    foreach ($i in @($Items)) { $res.Verdicts[[string]$i.Slot] = 'FAILED' }
                    $res
                }
                Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)
            } finally { $set.Dispose() }
        }
        $r.Success | Should -BeFalse
        $r.Outcome | Should -Be 'transient'
        $r.Message | Should -Not -Match 'claimed by another pipeline'
    }

    It 'loses a same-moment race, refills exactly once, and keeps only what it won' {
        $out = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; s = $script:stack } {
            param($c, $s)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $script:claimSnap = Get-PnBatchSelection -Config $c -TransferSet $set
                # Another pipeline takes two of the listed albums after this one listed them.
                $null = Invoke-PnLocalClaim -Root $s -Name 'pnB' -Token ('b' * 32) -BatchId 'B9' `
                    -Items @([PSCustomObject]@{ Slot = 'a0001'; RelPath = 'Artist1\Album' }, [PSCustomObject]@{ Slot = 'a0002'; RelPath = 'Artist2\Album' })
                $script:claimCalls = 0
                Mock Get-PnBatchSelection {
                    $script:claimCalls++
                    if ($script:claimCalls -eq 1) { return $script:claimSnap }
                    return [PSCustomObject]@{ Source = 'walk'; Units = @(); Unstageable = @(); SkippedSources = @()
                        FaultedSources = @(); SkippedReasons = @{}; EmptySources = @(); SuspectSources = @()
                        AnsweredSources = @('stack1'); SourcesAnswered = 1 }
                }
                $r = Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)
                [PSCustomObject]@{ Result = $r; Calls = $script:claimCalls }
            }
            finally { $set.Dispose() }
        }
        $out.Calls | Should -Be 2 -Because 'exactly one refill round'
        @($out.Result.Manifest.Albums).Count | Should -Be 2
        (Get-ClaimLog -Config $script:cfg) | Should -Match 'another pipeline claimed 2 album\(s\) first'
    }

    It 'trims a refill against the UNION of both rounds, not the second round alone' {
        # Four 200-byte albums, input and output on one volume at ratio 1.0: a batch of B
        # bytes needs 2B free. 1000 bytes free => at most 500 bytes of batch.
        $out = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; s = $script:stack } {
            param($c, $s)
            Mock Get-PnFreeBytes { return [long]1000 }
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $snap = Get-PnBatchSelection -Config $c -TransferSet $set
                $script:unionFirst  = [PSCustomObject]@{ Source = 'walk'; Units = @($snap.Units | Select-Object -First 2)
                    Unstageable = @(); SkippedSources = @(); FaultedSources = @(); SkippedReasons = @{}; EmptySources = @()
                    SuspectSources = @(); AnsweredSources = @('stack1'); SourcesAnswered = 1 }
                $script:unionSecond = [PSCustomObject]@{ Source = 'walk'; Units = @($snap.Units | Select-Object -Skip 2)
                    Unstageable = @(); SkippedSources = @(); FaultedSources = @(); SkippedReasons = @{}; EmptySources = @()
                    SuspectSources = @(); AnsweredSources = @('stack1'); SourcesAnswered = 1 }
                # Another pipeline takes the first album of round one after it was listed.
                $firstRel = [string]@($snap.Units)[0].Albums[0].RelPath
                $null = Invoke-PnLocalClaim -Root $s -Name 'pnB' -Token ('b' * 32) -BatchId 'B9' `
                    -Items @([PSCustomObject]@{ Slot = 'a0001'; RelPath = $firstRel })
                $script:unionCalls = 0
                Mock Get-PnBatchSelection {
                    $script:unionCalls++
                    if ($script:unionCalls -eq 1) { return $script:unionFirst }
                    return $script:unionSecond
                }
                Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)
            }
            finally { $set.Dispose() }
        }
        # Round one wins 1 album (200). Round two offers 2 more (400): the union of 600 needs
        # 1200 > 1000, so exactly one is kept. Trimming round two alone (400 -> 800) keeps both.
        @($out.Manifest.Albums).Count | Should -Be 2
    }
}

Describe 'Get-PnBatchSelection and held claims' {
    It 'does not call a source empty while claims are held on it' {
        $root = Join-Path $TestDrive 'held'
        $cfg  = New-ClaimFleetConfig -Root $root
        $sel = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                [PSCustomObject]@{
                    Plain = (Get-PnBatchSelection -Config $c -TransferSet $set)
                    Held  = (Get-PnBatchSelection -Config $c -TransferSet $set -ClaimHeld @{ stack1 = $true }) }
            } finally { $set.Dispose() }
        }
        @($sel.Plain.EmptySources) | Should -Be @('stack1')
        @($sel.Held.EmptySources).Count | Should -Be 0
    }

    It 'holds a stack whose claim listing did not answer, rather than calling it empty' {
        # Not held is what lets selection report a stack EMPTY, and empty feeds retirement. A
        # listing with no answer parses as Status 'error' with no batches, which used to read as
        # "nothing held" on a stack whose claims had simply not been seen.
        $root = Join-Path $TestDrive 'heldunanswered'
        $cfg  = New-ClaimFleetConfig -Root $root
        $held = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $script:PnClaimRefusals = @{}; $script:PnClaimUnsafe = @{}
            $out = @{}
            foreach ($status in @('ok', 'error')) {
                $set = New-PnTransferSet -Config $c -Kind 'Local'
                try {
                    if ($status -eq 'error') {
                        $set.Source('stack1') | Add-Member -MemberType ScriptMethod -Name ListClaims -Force -Value {
                            [PSCustomObject]@{ Status = 'error'; Now = [long]0; Batches = @(); Owners = @(); Failed = @() }
                        }
                    }
                    $ctx = Invoke-PnClaimMaintenance -Config $c -TransferSet $set -Now (Get-Date)
                    $out[$status] = [bool]$ctx.Held['stack1']
                } finally { $set.Dispose() }
            }
            $out
        }
        $held['ok'] | Should -BeFalse -Because 'an answered, empty listing holds nothing'
        $held['error'] | Should -BeTrue
    }
}
