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
            NtfyUrl                = 'https://ntfy.sh/x'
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
