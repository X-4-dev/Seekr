<#
    The second look before a quarantine, and the pruning of crash.log.

    Ship quarantines a pending album whose mastered output will not answer Test-Path --
    which is right, because the alternative destroyed it. But the fault that provoked all
    of this was MOMENTARY: the operator counted 530 directories afterwards, so
    `Fourward\Talk to Me` was present the whole time and merely unreadable for an instant.
    Quarantining on the first refusal turns a blip into a manual `retry`, and this path is
    rare enough that a short pause and a second look costs nothing at all.

    Once only. A blip is absorbed; a directory that is genuinely gone still quarantines on
    the same tick rather than holding the phase open.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Ship looks twice before it quarantines' {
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
            OutputRecheckMs        = 50
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $script:cfg[$k] -Force | Out-Null
        }
        New-Item -ItemType Directory -Path $script:musicDl -Force | Out-Null

        foreach ($name in @('Kept','Blip')) {
            $dir = Join-Path $script:completed "Artist\$name"
            New-Item -ItemType Directory -Path $dir -Force | Out-Null
            'a' | Set-Content (Join-Path $dir '01.flac') -NoNewline
        }
    }

    It 'ships an album whose output was unreadable only for an instant' {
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

            # Refuse the FIRST look at Artist\Blip and allow every one after it -- what a
            # scanner holding a directory for an instant looks like from in here. One mock
            # with no -ParameterFilter, because Pester needs a default to fall back on and
            # everything else must reach the real cmdlet untouched.
            # The real cmdlet is captured as a CommandInfo BEFORE the mock exists, and
            # invoked with & so no name resolution happens at call time. Naming it, even
            # fully qualified as Microsoft.PowerShell.Management\Test-Path, resolves to the
            # mock again inside module scope and recurses until the call depth blows.
            #
            # Every Test-Path in the module passes -LiteralPath; -Path is handled anyway so
            # the fallback cannot bind nothing.
            $script:realTestPath = Get-Command Test-Path -CommandType Cmdlet
            $script:refused = @{}
            Mock Test-Path {
                param([string]$LiteralPath, [string]$Path)
                $target = if ($LiteralPath) { $LiteralPath } else { $Path }
                if ($target -like '*Artist\Blip' -and -not $script:refused[$target]) {
                    $script:refused[$target] = $true
                    return $false
                }
                if ($LiteralPath) { & $script:realTestPath -LiteralPath $LiteralPath }
                else              { & $script:realTestPath -Path $Path }
            }

            Invoke-PnShipPhase -Config $c -Transfer $t -Manifest $a.Manifest
        }

        $r.Success | Should -BeTrue

        $batchId  = (Get-ChildItem (Join-Path $script:root 'batches') -Directory)[0].Name
        $manifest = Get-Content (Join-Path $script:root "batches\$batchId\manifest.json") -Raw | ConvertFrom-Json
        @($manifest.Albums | Where-Object { $_.RelPath -eq 'Artist\Blip' })[0].Status | Should -Be 'shipped'
        @($manifest.Albums | Where-Object { $_.Status -eq 'quarantined' }).Count | Should -Be 0
        Test-Path (Join-Path $script:musicDl 'Artist\Blip\01_pn.mp3') | Should -BeTrue
    }

    It 'still quarantines an output that is genuinely gone' {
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

            Remove-Item -LiteralPath ([System.IO.Path]::Combine($c.PnOutputDir, 'Artist\Blip')) -Recurse -Force

            Invoke-PnShipPhase -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
        }

        $batchId  = (Get-ChildItem (Join-Path $script:root 'batches') -Directory)[0].Name
        $manifest = Get-Content (Join-Path $script:root "batches\$batchId\manifest.json") -Raw | ConvertFrom-Json
        @($manifest.Albums | Where-Object { $_.RelPath -eq 'Artist\Blip' })[0].Status | Should -Be 'quarantined'
    }
}

Describe 'crash.log is pruned like every other log' {
    BeforeEach {
        $script:root = Join-Path $TestDrive 'prune'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }
        $script:cfg = @{
            Root              = $script:root
            LogDir            = (Join-Path $script:root 'logs')
            LogRetentionDays  = 30
        }
        New-Item -ItemType Directory -Path $script:cfg.LogDir -Force | Out-Null
    }

    It 'trims crash.log to its recent entries instead of letting it grow for ever' {
        $crash = Join-Path $script:cfg.LogDir 'crash.log'

        # A crash-loop's worth. The entry script APPENDS, deliberately -- a repeating crash
        # must not overwrite its own history -- and Invoke-PnLogPrune only ever knew about
        # pipeline-*.log, so this file had no ceiling at all.
        $block = @(
            ('=' * 78)
            '2026-08-26 05:07:08  pn-pipeline.ps1 run'
            '  System.Exception: boom'
            '  stack      :'
            '    at somewhere'
        ) -join [Environment]::NewLine
        Set-Content -LiteralPath $crash -Value (((1..4000) | ForEach-Object { $block }) -join [Environment]::NewLine)

        $before = (Get-Item $crash).Length
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c) Invoke-PnLogPrune -Config $c
        }
        $after = (Get-Item $crash).Length

        $after | Should -BeLessThan $before
        # The most recent entries survive -- a pruned crash log that kept the OLDEST
        # records would be worse than none.
        $text = Get-Content -LiteralPath $crash -Raw
        $text | Should -Match 'pn-pipeline\.ps1 run'
        $text | Should -Match 'trimmed'
    }

    It 'leaves a small crash.log alone' {
        $crash = Join-Path $script:cfg.LogDir 'crash.log'
        Set-Content -LiteralPath $crash -Value 'one short record'
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c) Invoke-PnLogPrune -Config $c
        }
        (Get-Content -LiteralPath $crash -Raw).Trim() | Should -Be 'one short record'
    }
}
