<#
    The watcher refuses to start on a box where Windows long paths are off.

    MEASURED 2026-09-14 on production: Collect quarantined `Kim Hiorthøy\Hei`, and
    Move-PnAlbumToFailed's copy into Root\failed\<batch>\_src_<source>\Artist\Album\input\
    threw DirectoryNotFoundException on a 308-character path -- five times, then a systemic
    stop. Setting LongPathsEnabled = 1 cleared it.

    Stage's MAX_PATH guard cannot prevent this. It measures Platinum Notes' OUTPUT path
    under PnOutputDir, and the quarantine path is always at least 21 characters longer (the
    batch id, `input`) plus however much longer Root is than PnOutputDir. Every album that
    guard condemns therefore has a quarantine path past 260, so without long paths the
    guard's own quarantine crashes the same way. The retry source, `retry -Album` and the
    condemned sweep all walk the same tree.

    The pipeline's own copies need the OS setting; Platinum Notes is not long-path aware
    either way, so the Stage guard stays.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Reading the long-path setting' {
    It 'accepts 1 as enabled' {
        InModuleScope PnPipeline { Get-PnLongPathProblem -Value 1 } | Should -Be ''
    }

    It 'refuses 0, and names the registry value to set' {
        $p = InModuleScope PnPipeline { Get-PnLongPathProblem -Value 0 }
        $p | Should -Match 'LongPathsEnabled'
    }

    It 'refuses an absent value -- Windows treats absent as off' {
        $p = InModuleScope PnPipeline { Get-PnLongPathProblem -Value $null }
        $p | Should -Match 'LongPathsEnabled'
    }
}

Describe 'The watcher preflight' {
    BeforeEach {
        $script:root    = Join-Path $TestDrive 'pipe'
        $script:cfgPath = Join-Path $TestDrive 'cfg.psd1'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }
        @"
@{
    Root                 = '$script:root'
    DownloadSession      = 'x'
    CompletedPath        = '/completed'
    MusicDownloadPath    = '/music_download'
    PnExePath            = 'C:\nope.exe'
    PnInputDir           = '$(Join-Path $script:root '2process')'
    PnOutputDir          = '$(Join-Path $script:root 'processed')'
    NtfyUrl              = 'http://127.0.0.1:9/x'
    PollIntervalSeconds  = 1
}
"@ | Set-Content -Path $script:cfgPath -Encoding UTF8
    }

    It 'stops before building anything when long paths are off, and says why' {
        InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            Mock Invoke-RestMethod { }
            Mock Test-PnApplicationConfig { [PSCustomObject]@{ Ok = $true; Checked = $true; Issues = @() } }
            Mock Get-PnLongPathsEnabled { 0 }
            Mock New-PnTransferSet { throw 'the watcher went past preflight' }
            Mock New-PnWorker { throw 'the watcher went past preflight' }

            { Start-PnPipeline -ConfigPath $p -TransferKind 'Local' -WorkerKind 'Real' -MaxTicks 1 } |
                Should -Not -Throw
            Should -Invoke New-PnTransferSet -Times 0 -Exactly
            Should -Invoke New-PnWorker -Times 0 -Exactly
        }

        $log = Get-ChildItem (Join-Path $script:root 'logs') -Filter '*.log' | Select-Object -First 1
        $err = @(Get-Content $log.FullName | Where-Object { $_ -match "`tERROR`tpreflight`t" })
        ($err -join "`n") | Should -Match 'LongPathsEnabled'
    }

    It 'carries on when long paths are on' {
        InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            Mock Invoke-RestMethod { }
            Mock Test-PnApplicationConfig { [PSCustomObject]@{ Ok = $true; Checked = $true; Issues = @() } }
            Mock Get-PnLongPathsEnabled { 1 }
            Mock New-PnTransferSet { throw 'the watcher went past preflight' }

            { Start-PnPipeline -ConfigPath $p -TransferKind 'Local' -WorkerKind 'Real' -MaxTicks 1 } |
                Should -Throw '*went past preflight*'
        }
    }
}
