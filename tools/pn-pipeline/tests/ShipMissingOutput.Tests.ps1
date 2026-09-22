<#
    The album Ship used to throw away.

    Ship built its work list by asking Test-Path for each pending album's mastered output
    and skipping the ones that did not answer. The bookkeeping loop below it then skipped
    the same album again for want of a verdict, and the phase returned success -- so
    Housekeep emptied both staging trees and the batch retired 'done' with that album
    still marked 'pending'. Pull deletes from /completed the moment an album lands, so
    those trees held the only copy: the album was gone from every location on earth, with
    no alert, no ERROR, and not one line in the log naming it.

    Measured 2026-08-26, two albums with one output removed before Ship:

        ship      : Success=True Outcome=ok
        housekeep : Success=True Outcome=ok
        manifest  : Phase=done  A\Kept=shipped, A\Lost=pending
        A\Lost input still on disk : False    saved under failed\ : False
        alert raised : (none)                 log lines naming it : 0

    Test-Path answers false for a directory that exists but cannot be READ, which is the
    same fault that stopped the watcher eleven minutes later in the same batch. Had it
    landed here instead, the album would have been destroyed rather than the run halted.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Ship refuses to drop an album it cannot find the output for' {
    BeforeEach {
        $script:root      = Join-Path $TestDrive 'pipe'
        $script:completed = Join-Path $TestDrive 'completed'
        $script:musicDl   = Join-Path $TestDrive 'music_download'

        foreach ($d in @($script:root, $script:completed, $script:musicDl)) {
            if (Test-Path $d) { Remove-Item $d -Recurse -Force }
        }

        $script:cfg = @{
            Root                   = $script:root
            BatchesDir             = (Join-Path $script:root 'batches')
            FailedDir              = (Join-Path $script:root 'failed')
            StateDir               = (Join-Path $script:root 'state')
            LogDir                 = (Join-Path $script:root 'logs')
            PnInputDir             = (Join-Path $script:root '2process')
            PnOutputDir            = (Join-Path $script:root 'processed')
            LocalCompletedRoot     = $script:completed
            LocalMusicDownloadRoot = $script:musicDl
            BatchTargetTracks      = 500
            BatchMaxGB             = 60
            MaxTransientAttempts   = 5
            DiskMarginGB           = 0
            StallTimeoutSeconds    = 5
            PnBatchCeilingHours    = 1
            LogRetentionDays       = 30
            SummaryTime            = '08:00'
            NtfyUrl                = 'http://127.0.0.1:9/x'
            CleanEmptySourceDirs   = $true
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $script:cfg[$k] -Force | Out-Null
        }
        New-Item -ItemType Directory -Path $script:musicDl -Force | Out-Null

        foreach ($name in @('Kept','Lost')) {
            $dir = Join-Path $script:completed "Artist\$name"
            New-Item -ItemType Directory -Path $dir -Force | Out-Null
            'a' | Set-Content (Join-Path $dir '01.flac') -NoNewline
        }
    }

    It 'quarantines the album instead of losing it, and Housekeep cannot touch it' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }

            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null
            Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest              | Out-Null

            # Collect verified it a moment ago; now Ship cannot see it.
            Remove-Item -LiteralPath ([System.IO.Path]::Combine($c.PnOutputDir, 'Artist\Lost')) -Recurse -Force

            Invoke-PnShipPhase      -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnHousekeepPhase -Config $c -Manifest $a.Manifest              | Out-Null
        }

        $batchId  = (Get-ChildItem (Join-Path $script:root 'batches') -Directory)[0].Name
        $manifest = Get-Content (Join-Path $script:root "batches\$batchId\manifest.json") -Raw | ConvertFrom-Json

        # 'pending' in a retired batch is the state that meant "silently destroyed".
        $lost = @($manifest.Albums | Where-Object { $_.RelPath -eq 'Artist\Lost' })[0]
        $lost.Status | Should -Be 'quarantined'
        @($manifest.Albums | Where-Object { $_.RelPath -eq 'Artist\Kept' })[0].Status | Should -Be 'shipped'

        # The input half is the last copy -- /completed was emptied back in Pull -- so it
        # has to be somewhere Housekeep does not reach.
        (Get-ChildItem (Join-Path $script:cfg.FailedDir "$batchId\Artist\Lost") -Recurse -Filter '01.flac').Count |
            Should -BeGreaterThan 0

        # And it is on the record, in both places an operator looks.
        $log = Get-ChildItem (Join-Path $script:root 'logs') -Filter '*.log' | Select-Object -First 1
        @(Get-Content $log.FullName | Where-Object { $_ -match "`tERROR`t" -and $_ -match 'Artist\\Lost' }).Count |
            Should -BeGreaterThan 0
    }

    It 'calls a whole output tree gone systemic rather than quarantining every album' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }

            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null
            Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest              | Out-Null

            # The drive went away, not one album. Quarantining the batch one at a time
            # would copy nothing anywhere -- the source of those copies is on the same
            # tree -- and bury the real fault under N alerts. Collect draws exactly this
            # line for the same reason; Ship now draws it too.
            Get-ChildItem -LiteralPath $c.PnOutputDir -Force | Remove-Item -Recurse -Force

            Invoke-PnShipPhase -Config $c -Transfer $t -Manifest $a.Manifest
        }

        $r.Success | Should -BeFalse
        $r.Outcome | Should -Be 'systemic'

        $batchId  = (Get-ChildItem (Join-Path $script:root 'batches') -Directory)[0].Name
        $manifest = Get-Content (Join-Path $script:root "batches\$batchId\manifest.json") -Raw | ConvertFrom-Json
        @($manifest.Albums | Where-Object { $_.Status -eq 'quarantined' }).Count | Should -Be 0
    }
}

Describe 'Ship refuses to send a PARTIAL album' {
    <#
        Collect counts `*_pn.*` against TrackCount and quarantines an album Platinum Notes
        did not fully produce -- which is right, and which happened for real on 2026-08-27
        ("expected 8 output(s), found 4"). But Collect runs ONCE, at the phase boundary,
        and Ship can run many times afterwards: its only per-album check was Test-Path on
        the output directory, i.e. does it EXIST, never is it COMPLETE.

        So an album that lost outputs after Collect -- Platinum Notes still finishing, a
        file removed, a partial re-run -- shipped as though it were whole, and the phase
        reported success. Reported by the operator: a partial album reached Ship.

        The completeness rule is Collect's; Ship now applies the same one at the moment it
        actually sends, which is the only moment that can be trusted.
    #>
    BeforeEach {
        $script:root      = Join-Path $TestDrive 'partial'
        $script:completed = Join-Path $script:root 'completed'
        $script:musicDl   = Join-Path $script:root 'music_download'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }

        $script:cfg = @{
            Root = $script:root
            BatchesDir = (Join-Path $script:root 'batches'); FailedDir = (Join-Path $script:root 'failed')
            StateDir = (Join-Path $script:root 'state');     LogDir    = (Join-Path $script:root 'logs')
            PnInputDir = (Join-Path $script:root '2process'); PnOutputDir = (Join-Path $script:root 'processed')
            LocalCompletedRoot = $script:completed; LocalMusicDownloadRoot = $script:musicDl
            BatchTargetTracks = 500; BatchMaxGB = 60; MaxTransientAttempts = 5
            DiskMarginGB = 0; StallTimeoutSeconds = 5; PnBatchCeilingHours = 1
            LogRetentionDays = 30; SummaryTime = '08:00'; NtfyUrl = 'http://127.0.0.1:9/x'
            CleanEmptySourceDirs = $true; OutputRecheckMs = 20
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $script:cfg[$k] -Force | Out-Null
        }
        New-Item -ItemType Directory -Path $script:musicDl -Force | Out-Null

        # Whole = 1 track. Half = 4 tracks, of which Platinum Notes will lose two.
        $whole = Join-Path $script:completed 'Artist\Whole'
        New-Item -ItemType Directory -Path $whole -Force | Out-Null
        'a' | Set-Content (Join-Path $whole '01.flac') -NoNewline

        $half = Join-Path $script:completed 'Artist\Half'
        New-Item -ItemType Directory -Path $half -Force | Out-Null
        foreach ($n in 1..4) { 'a' | Set-Content (Join-Path $half ("0{0}.flac" -f $n)) -NoNewline }
    }

    It 'quarantines an album whose outputs went missing after Collect passed it' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }

            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null
            Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest              | Out-Null

            # Collect passed this album a moment ago. Two of its four outputs go away --
            # the directory is still there, so Test-Path is perfectly happy with it.
            $out = [System.IO.Path]::Combine($c.PnOutputDir, 'Artist\Half')
            @(Get-ChildItem -LiteralPath $out -File -Filter '*_pn.*')[0..1] | Remove-Item -Force

            Invoke-PnShipPhase -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
        }

        $batchId  = (Get-ChildItem (Join-Path $script:root 'batches') -Directory)[0].Name
        $manifest = Get-Content (Join-Path $script:root "batches\$batchId\manifest.json") -Raw | ConvertFrom-Json

        @($manifest.Albums | Where-Object { $_.RelPath -eq 'Artist\Half'  })[0].Status | Should -Be 'quarantined'
        @($manifest.Albums | Where-Object { $_.RelPath -eq 'Artist\Whole' })[0].Status | Should -Be 'shipped'

        # And nothing partial reached the destination.
        Test-Path (Join-Path $script:musicDl 'Artist\Half')  | Should -BeFalse
        Test-Path (Join-Path $script:musicDl 'Artist\Whole') | Should -BeTrue
    }

    It 'says the count in the quarantine reason, the way Collect does' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null
            Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest              | Out-Null
            $out = [System.IO.Path]::Combine($c.PnOutputDir, 'Artist\Half')
            @(Get-ChildItem -LiteralPath $out -File -Filter '*_pn.*')[0..1] | Remove-Item -Force
            Invoke-PnShipPhase -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
        }

        $log = Get-ChildItem (Join-Path $script:root 'logs') -Filter 'pipeline-*.log' | Select-Object -First 1
        (Get-Content $log.FullName -Raw) | Should -Match 'expected 4 output\(s\), found 2'
    }
}

Describe 'Collect quarantines an album Platinum Notes has not let go of' {
    <#
        The readiness wait timing out used to produce a WARN and nothing else -- two lines
        below a comment stating that a still-open file must never be copied, because a
        half-written file copies cleanly and then verifies size-for-size against its own
        truncated source. Nothing downstream can tell that apart from a good album.
    #>
    BeforeEach {
        $script:root      = Join-Path $TestDrive 'stillopen'
        $script:completed = Join-Path $script:root 'completed'
        $script:musicDl   = Join-Path $script:root 'music_download'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }

        $script:cfg = @{
            Root = $script:root
            BatchesDir = (Join-Path $script:root 'batches'); FailedDir = (Join-Path $script:root 'failed')
            StateDir = (Join-Path $script:root 'state');     LogDir    = (Join-Path $script:root 'logs')
            PnInputDir = (Join-Path $script:root '2process'); PnOutputDir = (Join-Path $script:root 'processed')
            LocalCompletedRoot = $script:completed; LocalMusicDownloadRoot = $script:musicDl
            BatchTargetTracks = 500; BatchMaxGB = 60; MaxTransientAttempts = 5
            DiskMarginGB = 0; StallTimeoutSeconds = 5; PnBatchCeilingHours = 1
            LogRetentionDays = 30; SummaryTime = '08:00'; NtfyUrl = 'http://127.0.0.1:9/x'
            CleanEmptySourceDirs = $true; OutputRecheckMs = 20
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $script:cfg[$k] -Force | Out-Null
        }
        New-Item -ItemType Directory -Path $script:musicDl -Force | Out-Null
        foreach ($n in @('Held','Free')) {
            $d = Join-Path $script:completed "Artist\$n"
            New-Item -ItemType Directory -Path $d -Force | Out-Null
            'a' | Set-Content (Join-Path $d '01.flac') -NoNewline
        }
    }

    It 'quarantines only the album whose output is still held, and ships the other' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }

            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null

            # Platinum Notes is still writing one of them when Collect comes round. The
            # readiness wait is short-circuited so the test does not sit for two minutes.
            Mock Wait-PnOutputsReady { return $false }
            $held = @(Get-ChildItem -LiteralPath ([System.IO.Path]::Combine($c.PnOutputDir, 'Artist\Held')) `
                                    -File -Filter '*_pn.*')[0].FullName
            $fs = [System.IO.File]::Open($held, [System.IO.FileMode]::Open,
                                         [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
            try   { Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest | Out-Null }
            finally { $fs.Dispose() }

            Invoke-PnShipPhase -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
        }

        $batchId  = (Get-ChildItem (Join-Path $script:root 'batches') -Directory)[0].Name
        $manifest = Get-Content (Join-Path $script:root "batches\$batchId\manifest.json") -Raw | ConvertFrom-Json

        @($manifest.Albums | Where-Object { $_.RelPath -eq 'Artist\Held' })[0].Status | Should -Be 'quarantined'
        @($manifest.Albums | Where-Object { $_.RelPath -eq 'Artist\Free' })[0].Status | Should -Be 'shipped'
        Test-Path (Join-Path $script:musicDl 'Artist\Held') | Should -BeFalse
    }
}
