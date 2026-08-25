BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

# Get-PnConfig and Initialize-PnDirectories are private, so every call goes through
# InModuleScope with the path passed in as a parameter.
Describe 'Get-PnConfig' {
    BeforeEach {
        $script:cfgPath = Join-Path $TestDrive 'config.psd1'
        @'
@{
    Root              = 'D:\pn-pipeline'
    DownloadSession   = 'downloadserver'
    CompletedPath     = '/completed'
    MusicDownloadPath = '/music_download'
    PnExePath         = 'C:\PN\Platinum Notes.exe'
    PnInputDir        = 'D:\2process'
    PnOutputDir       = 'D:\processed'
    NtfyUrl           = 'https://ntfy.sh/pn-test'
}
'@ | Set-Content -Path $script:cfgPath -Encoding UTF8
    }

    It 'applies documented defaults when values are omitted' {
        $c = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p); Get-PnConfig -Path $p
        }
        $c.PollIntervalSeconds   | Should -Be 300
        $c.BatchTargetTracks     | Should -Be 500
        $c.BatchMaxGB            | Should -Be 60
        $c.MaxTransientAttempts  | Should -Be 5
        $c.DiskMarginGB          | Should -Be 2
        $c.StallTimeoutSeconds   | Should -Be 180
        $c.PnBatchCeilingHours   | Should -Be 12
        $c.LogRetentionDays      | Should -Be 30
        $c.SummaryTime           | Should -Be '08:00'
        $c.CleanEmptySourceDirs  | Should -BeTrue
    }

    It 'derives the working directories from Root' {
        $c = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p); Get-PnConfig -Path $p
        }
        $c.BatchesDir | Should -Be 'D:\pn-pipeline\batches'
        $c.FailedDir  | Should -Be 'D:\pn-pipeline\failed'
        $c.StateDir   | Should -Be 'D:\pn-pipeline\state'
        $c.LogDir     | Should -Be 'D:\pn-pipeline\logs'
    }

    It 'keeps the Platinum Notes folders exactly as configured' {
        $c = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p); Get-PnConfig -Path $p
        }
        $c.PnInputDir  | Should -Be 'D:\2process'
        $c.PnOutputDir | Should -Be 'D:\processed'
    }

    It 'lets an explicit value override a default' {
        (Get-Content $script:cfgPath -Raw).Replace("}", "    BatchTargetTracks = 120`n}") |
            Set-Content -Path $script:cfgPath -Encoding UTF8
        $c = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p); Get-PnConfig -Path $p
        }
        $c.BatchTargetTracks | Should -Be 120
    }

    It 'throws naming the missing key' {
        (Get-Content $script:cfgPath -Raw).Replace("PnOutputDir       = 'D:\processed'", '') |
            Set-Content -Path $script:cfgPath -Encoding UTF8
        InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            { Get-PnConfig -Path $p } | Should -Throw '*PnOutputDir*'
        }
    }

    It 'throws when the file does not exist' {
        InModuleScope PnPipeline -Parameters @{ p = (Join-Path $TestDrive 'nope.psd1') } {
            param($p)
            { Get-PnConfig -Path $p } | Should -Throw '*not found*'
        }
    }
}

Describe 'Initialize-PnDirectories' {
    It 'creates the derived directories and the Platinum Notes folders' {
        $root = Join-Path $TestDrive 'root'
        InModuleScope PnPipeline -Parameters @{ r = $root } {
            param($r)
            Initialize-PnDirectories -Config @{
                BatchesDir  = (Join-Path $r 'batches')
                FailedDir   = (Join-Path $r 'failed')
                StateDir    = (Join-Path $r 'state')
                LogDir      = (Join-Path $r 'logs')
                PnInputDir  = (Join-Path $r '2process')
                PnOutputDir = (Join-Path $r 'processed')
            }
        }
        foreach ($d in @('batches','failed','state','logs','2process','processed')) {
            Test-Path (Join-Path $root $d) | Should -BeTrue
        }
    }

    It 'names the unavailable drive instead of leaking a DriveNotFoundException' {
        InModuleScope PnPipeline {
            {
                Initialize-PnDirectories -Config @{
                    BatchesDir  = 'Q:\pipe\batches'
                    FailedDir   = 'Q:\pipe\failed'
                    StateDir    = 'Q:\pipe\state'
                    LogDir      = 'Q:\pipe\logs'
                    PnInputDir  = 'Q:\2process'
                    PnOutputDir = 'Q:\processed'
                }
            } | Should -Throw '*not available*'
        }
    }
}

Describe 'DrainWaitMinutes' {
    BeforeEach {
        $script:cfgPath = Join-Path $TestDrive 'dw.psd1'
    }

    It 'defaults to 60 when the config does not mention it' {
        @'
@{
    Root              = 'D:\pn-pipeline'
    DownloadSession   = 'x'
    CompletedPath     = '/completed'
    MusicDownloadPath = '/music_download'
    PnExePath         = 'C:\PN\Platinum Notes.exe'
    PnInputDir        = 'D:\2process'
    PnOutputDir       = 'D:\processed'
    NtfyUrl           = 'https://ntfy.sh/x'
}
'@ | Set-Content -Path $script:cfgPath -Encoding UTF8

        $c = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p); Get-PnConfig -Path $p
        }
        $c.DrainWaitMinutes | Should -Be 60
    }

    It 'takes the configured value when one is given' {
        @'
@{
    Root              = 'D:\pn-pipeline'
    DownloadSession   = 'x'
    CompletedPath     = '/completed'
    MusicDownloadPath = '/music_download'
    PnExePath         = 'C:\PN\Platinum Notes.exe'
    PnInputDir        = 'D:\2process'
    PnOutputDir       = 'D:\processed'
    NtfyUrl           = 'https://ntfy.sh/x'
    DrainWaitMinutes  = 480
}
'@ | Set-Content -Path $script:cfgPath -Encoding UTF8

        $c = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p); Get-PnConfig -Path $p
        }
        $c.DrainWaitMinutes | Should -Be 480
    }
}
