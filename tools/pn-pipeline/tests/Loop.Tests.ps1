BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Invoke-PnBatchCycle' {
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
            QuietPeriodMinutes     = 0
            MaxTransientAttempts   = 2
            DiskMarginGB           = 0
            StallTimeoutSeconds    = 5
            PnBatchCeilingHours    = 1
            LogRetentionDays       = 30
            SummaryTime            = '08:00'
            NtfyUrl                = 'https://ntfy.sh/x'
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $script:cfg[$k] -Force | Out-Null
        }
        New-Item -ItemType Directory -Path $script:musicDl -Force | Out-Null

        $dir = Join-Path $script:completed 'Artist\Album'
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
        'a' | Set-Content (Join-Path $dir '01.flac') -NoNewline
    }

    It 'runs a batch end to end and leaves both staging trees empty' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnBatchCycle -Config $c -Transfer $t -Worker $w -Manifest $a.Manifest
        }
        $r.Success | Should -BeTrue
        Test-Path (Join-Path $script:musicDl 'Artist\Album\01_pn.mp3')   | Should -BeTrue
        @(Get-ChildItem $script:cfg.PnInputDir  -Recurse -File).Count    | Should -Be 0
        @(Get-ChildItem $script:cfg.PnOutputDir -Recurse -File).Count    | Should -Be 0
    }

    It 'resumes from the recorded phase rather than starting over' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null

            # Simulate a crash after Pull: reload the manifest from disk and carry on.
            $reloaded = Get-PnManifest -Config $c -BatchId $a.Manifest.BatchId
            $reloaded.Phase | Should -Be 'pulled'
            Invoke-PnBatchCycle -Config $c -Transfer $t -Worker $w -Manifest $reloaded
        }
        $r.Success | Should -BeTrue
        Test-Path (Join-Path $script:musicDl 'Artist\Album\01_pn.mp3') | Should -BeTrue
    }

    It 'does not re-pull an album whose files are already staged' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            # /completed is now empty; a second Pull must reconcile, not fail.
            $second = Invoke-PnPullPhase -Config $c -Transfer $t -Manifest $a.Manifest
            $second.Success | Should -BeTrue
        }
    }

    It 'stops the cycle on a systemic failure instead of advancing the phase' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            # Drop every output: Collect then finds nothing anywhere, which is systemic.
            $w.DropRelPaths = @('Artist\Album')
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnBatchCycle -Config $c -Transfer $t -Worker $w -Manifest $a.Manifest
        }
        $r.Success | Should -BeFalse
        $r.Outcome | Should -Be 'systemic'
    }
}

Describe 'Start-PnPipeline' {
    BeforeEach {
        $script:root    = Join-Path $TestDrive 'pipe2'
        $script:cfgPath = Join-Path $TestDrive 'cfg2.psd1'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }
        @"
@{
    Root              = '$script:root'
    DownloadSession   = 'x'
    CompletedPath     = '/completed'
    MusicDownloadPath = '/music_download'
    PnExePath         = 'C:\nope.exe'
    PnInputDir        = '$(Join-Path $script:root '2process')'
    PnOutputDir       = '$(Join-Path $script:root 'processed')'
    NtfyUrl           = 'https://ntfy.sh/x'
}
"@ | Set-Content -Path $script:cfgPath -Encoding UTF8
    }

    It 'does no work at all while disabled' {
        InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            Mock Invoke-RestMethod { }
            Mock Invoke-PnAssemblePhase { throw 'must not be called while disabled' }
            { Start-PnPipeline -ConfigPath $p -TransferKind 'Local' -WorkerKind 'Mock' -MaxTicks 2 } |
                Should -Not -Throw
        }
    }

    It 'stops cleanly when drain is requested and no batch is active' {
        InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            Mock Invoke-RestMethod { }
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            Set-PnEnabled -Config $c -Enabled $true
            Set-PnDrainRequested -Config $c -Requested $true
            Mock Invoke-PnAssemblePhase { throw 'must not assemble while draining' }
            { Start-PnPipeline -ConfigPath $p -TransferKind 'Local' -WorkerKind 'Mock' -MaxTicks 5 } |
                Should -Not -Throw
        }
    }
}
