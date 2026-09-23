<#
    `stop` has to be able to stop.

    Reported 2026-08-26: a Platinum Notes click missed, the process phase hung, and `stop`
    then sat on a drain that could never complete -- the batch was at 'staged' and would
    never reach 'done'.

    Drain was tested in exactly ONE place, Start-PnPipeline's `if ($null -eq $manifest)`
    branch, so it was only ever consulted BETWEEN batches. With a batch active the watcher
    went straight into Invoke-PnBatchCycle, which runs every remaining phase in a single
    call, and came back only when the batch finished. A batch that cannot finish therefore
    made drain unreachable for ever, and `stop` waited DrainWaitMinutes (60 by default) for
    something that was never going to happen.

    A phase boundary is the right place to stop. The manifest is persisted between phases,
    so a watcher that exits there loses nothing and resumes exactly where it left off. It
    is also the FINEST granularity available: nothing can interrupt Platinum Notes
    mid-batch, which is what `stop -Now` is for.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'A drain is honoured between phases, not only between batches' {
    BeforeEach {
        $script:root      = Join-Path $TestDrive 'pipe'
        $script:completed = Join-Path $TestDrive 'completed'
        $script:musicDl   = Join-Path $TestDrive 'music_download'
        $script:cfgPath   = Join-Path $TestDrive 'cfg.psd1'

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
            MaxTransientAttempts   = 3
            DiskMarginGB           = 0
            StallTimeoutSeconds    = 5
            PnBatchCeilingHours    = 1
            LogRetentionDays       = 30
            SummaryTime            = '08:00'
            PollIntervalSeconds    = 1
            NtfyUrl                = 'http://127.0.0.1:9/x'
            CleanEmptySourceDirs   = $true
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $script:cfg[$k] -Force | Out-Null
        }
        New-Item -ItemType Directory -Path $script:musicDl -Force | Out-Null
        $dir = Join-Path $script:completed 'Artist\Album'
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
        'a' | Set-Content (Join-Path $dir '01.flac') -NoNewline

        @"
@{
    Root              = '$script:root'
    DownloadSession   = 'x'
    CompletedPath     = '/completed'
    MusicDownloadPath = '/music_download'
    PnExePath         = 'C:\nope.exe'
    PnInputDir        = '$(Join-Path $script:root '2process')'
    PnOutputDir       = '$(Join-Path $script:root 'processed')'
    NtfyUrl           = 'http://127.0.0.1:9/x'
    PollIntervalSeconds = 1
    LocalCompletedRoot     = '$script:completed'
    LocalMusicDownloadRoot = '$script:musicDl'
}
"@ | Set-Content -Path $script:cfgPath -Encoding UTF8
    }

    It 'stops the cycle at the next phase boundary rather than running the batch out' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase  -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase -Config $c -Manifest $a.Manifest              | Out-Null

            # The reported state: parked at 'staged', with a stop asked for.
            Set-PnDrainRequested -Config $c -Requested $true
            Invoke-PnBatchCycle -Config $c -Transfer $t -Worker $w -Manifest (Get-PnActiveManifest -Config $c)
        }

        $r.Success | Should -BeFalse
        $r.Outcome | Should -Be 'drained'

        # Held exactly where it was. Nothing ran, nothing was lost, and a restart resumes.
        $batchId  = (Get-ChildItem (Join-Path $script:root 'batches') -Directory)[0].Name
        $manifest = Get-Content (Join-Path $script:root "batches\$batchId\manifest.json") -Raw | ConvertFrom-Json
        $manifest.Phase | Should -Be 'staged'
    }

    It 'exits the watcher on a drain even though a batch is still active' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; p = $script:cfgPath } {
            param($c, $p)
            Mock Invoke-RestMethod { }
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase  -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase -Config $c -Manifest $a.Manifest              | Out-Null

            Set-PnEnabled        -Config $c -Enabled $true
            Set-PnDrainRequested -Config $c -Requested $true

            # A process phase that never returns is the reported fault. If the watcher
            # reaches it, this test hangs -- which is the bug. It must drain first.
            Mock Invoke-PnProcessPhase { throw 'the watcher must never reach the process phase while draining' }

            # MaxTicks is a safety net: on a correct build the drain breaks out on tick 1.
            { Start-PnPipeline -ConfigPath $p -TransferKind 'Local' -WorkerKind 'Mock' -MaxTicks 3 } |
                Should -Not -Throw
        }

        $log = Get-ChildItem (Join-Path $script:root 'logs') -Filter '*.log' | Select-Object -First 1
        @(Get-Content $log.FullName | Where-Object { $_ -match 'drained, stopping' }).Count |
            Should -BeGreaterThan 0
    }

    It 'still runs the batch normally when no drain is asked for' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnBatchCycle -Config $c -Transfer $t -Worker $w -Manifest $a.Manifest
        }
        $r.Success | Should -BeTrue
        $r.Outcome | Should -Be 'ok'
    }
}
