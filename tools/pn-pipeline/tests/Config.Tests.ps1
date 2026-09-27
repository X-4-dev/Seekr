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
    NtfyUrl           = 'http://127.0.0.1:9/pn-test'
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

    It 'defaults OverflowBoxes to an empty list, which allows no overflow box' {
        $c = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p); Get-PnConfig -Path $p
        }
        @($c.OverflowBoxes).Count | Should -Be 0
    }

    It 'loads a well-formed OverflowBoxes entry' {
        (Get-Content $script:cfgPath -Raw).Replace("}",
            "    OverflowBoxes = @(@{ Host = 'box.example.net'; User = 'u1'; Path = '/home/u1/overflow'; Port = 23 })`n}") |
            Set-Content -Path $script:cfgPath -Encoding UTF8
        $c = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p); Get-PnConfig -Path $p
        }
        @($c.OverflowBoxes).Count | Should -Be 1
        $c.OverflowBoxes[0].Host | Should -Be 'box.example.net'
    }

    It 'refuses a malformed OverflowBoxes entry: <Why>' -ForEach @(
        @{ Why = 'not a table';     Entry = "'box.example.net'" }
        @{ Why = 'no Host';         Entry = "@{ User = 'u1'; Path = '/o' }" }
        @{ Why = 'no User';         Entry = "@{ Host = 'b'; Path = '/o' }" }
        @{ Why = 'no Path';         Entry = "@{ Host = 'b'; User = 'u1' }" }
        @{ Why = 'relative Path';   Entry = "@{ Host = 'b'; User = 'u1'; Path = 'o' }" }
        @{ Why = 'Port 0';          Entry = "@{ Host = 'b'; User = 'u1'; Path = '/o'; Port = 0 }" }
        @{ Why = 'unknown key';     Entry = "@{ Host = 'b'; User = 'u1'; Path = '/o'; HostKey = 'x' }" }
    ) {
        (Get-Content $script:cfgPath -Raw).Replace("}", "    OverflowBoxes = @($Entry)`n}") |
            Set-Content -Path $script:cfgPath -Encoding UTF8
        InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            { Get-PnConfig -Path $p } | Should -Throw '*OverflowBoxes*'
        }
    }

    It 'throws when the file does not exist' {
        InModuleScope PnPipeline -Parameters @{ p = (Join-Path $TestDrive 'nope.psd1') } {
            param($p)
            { Get-PnConfig -Path $p } | Should -Throw '*not found*'
        }
    }

    # Explorer's "Copy as path" wraps the path in double quotes, and pasting that between
    # the psd1's single quotes loads cleanly: PnExePath became '"C:\...\Platinum Notes.exe"'
    # on a production box (2026-09-13). Test-Path then fails on it, so the watcher could
    # launch Platinum Notes only if it was already open. A Windows path cannot contain a
    # double quote, so there is no legitimate value this refuses.
    It 'refuses <Key> wrapped in double quotes, and names the key' -TestCases @(
        @{ Key = 'Root' }
        @{ Key = 'PnExePath' }
        @{ Key = 'PnInputDir' }
        @{ Key = 'PnOutputDir' }
        @{ Key = 'SshKeyPath' }
        @{ Key = 'WinScpDllPath' }
    ) {
        param($Key)
        $text   = Get-Content $script:cfgPath -Raw
        $quoted = "    $Key = '`"C:\quoted\path`"'"
        if ($text -match "(?m)^\s*$Key\s*=") { $text = $text -replace "(?m)^\s*$Key\s*=.*$", $quoted }
        else                                 { $text = $text.Replace('}', "$quoted`n}") }
        Set-Content -Path $script:cfgPath -Value $text -Encoding UTF8

        InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath; k = $Key } {
            param($p, $k)
            { Get-PnConfig -Path $p } | Should -Throw "*$k*double quote*"
        }
    }

    It 'refuses a double-quoted path inside Destination, and says it is in Destination' {
        @'
@{
    Root    = 'C:\pn'
    Sources = @(
        @{ Name = 'stack1'; SshHost = 'one.example.net'; SshUser = 'pn'
           SshKeyPath = 'C:\keys\one.ppk'
           SshHostKeyFingerprint = 'ssh-ed25519 255 SHA256:AAAA'
           CompletedPath = '/completed' }
    )
    Destination = @{
        SshHost = 'store.example.net'; SshUser = 'pn'
        SshKeyPath = '"C:\keys\store.ppk"'
        SshHostKeyFingerprint = 'ssh-ed25519 255 SHA256:CCCC'
        MusicDownloadPath = '/music_download'
    }
    PnExePath   = 'C:\pn\pn.exe'
    PnInputDir  = 'C:\pn\in'
    PnOutputDir = 'C:\pn\out'
    NtfyUrl     = 'http://127.0.0.1:9/pn-test'
}
'@ | Set-Content -Path $script:cfgPath -Encoding UTF8

        InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            { Get-PnConfig -Path $p } | Should -Throw '*Destination*SshKeyPath*double quote*'
        }
    }

    It 'refuses a double-quoted path on a Sources entry, and names the source' {
        @'
@{
    Root    = 'C:\pn'
    Sources = @(
        @{ Name = 'stack1'; SshHost = 'one.example.net'; SshUser = 'pn'
           SshKeyPath = '"C:\keys\one.ppk"'
           SshHostKeyFingerprint = 'ssh-ed25519 255 SHA256:AAAA'
           CompletedPath = '/completed' }
    )
    Destination = @{
        SshHost = 'store.example.net'; SshUser = 'pn'
        SshKeyPath = 'C:\keys\store.ppk'
        SshHostKeyFingerprint = 'ssh-ed25519 255 SHA256:CCCC'
        MusicDownloadPath = '/music_download'
    }
    PnExePath   = 'C:\pn\pn.exe'
    PnInputDir  = 'C:\pn\in'
    PnOutputDir = 'C:\pn\out'
    NtfyUrl     = 'http://127.0.0.1:9/pn-test'
}
'@ | Set-Content -Path $script:cfgPath -Encoding UTF8

        InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            { Get-PnConfig -Path $p } | Should -Throw '*stack1*SshKeyPath*double quote*'
        }
    }

    # The guard is for DOUBLE quotes only. A single quote is legal in a Windows path, and
    # an artist folder like O'Brien is ordinary.
    It 'accepts a single quote inside a path' {
        (Get-Content $script:cfgPath -Raw).Replace("PnInputDir        = 'D:\2process'", "PnInputDir        = 'D:\O''Brien'") |
            Set-Content -Path $script:cfgPath -Encoding UTF8
        $c = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p); Get-PnConfig -Path $p
        }
        $c.PnInputDir | Should -Be "D:\O'Brien"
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
    NtfyUrl           = 'http://127.0.0.1:9/x'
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
    NtfyUrl           = 'http://127.0.0.1:9/x'
    DrainWaitMinutes  = 480
}
'@ | Set-Content -Path $script:cfgPath -Encoding UTF8

        $c = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p); Get-PnConfig -Path $p
        }
        $c.DrainWaitMinutes | Should -Be 480
    }
}
