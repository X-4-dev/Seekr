BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Assert-PnConnectionConfig' {
    BeforeEach {
        $script:key = Join-Path $TestDrive 'id.ppk'
        'key-material' | Set-Content -LiteralPath $script:key

        $script:good = @{
            SshHost               = 'dl.example.net'
            SshUser               = 'debian'
            SshPort               = 22
            SshProtocol           = 'Sftp'
            SshTimeoutSeconds     = 30
            SshKeyPath            = $script:key
            SshHostKeyFingerprint = 'ssh-ed25519 255 SHA256:abc'
        }
    }

    It 'accepts a complete key-based connection' {
        InModuleScope PnPipeline -Parameters @{ c = $script:good } {
            param($c)
            { Assert-PnConnectionConfig -Config $c } | Should -Not -Throw
        }
    }

    It 'requires the host' {
        $c = $script:good.Clone(); $c.Remove('SshHost')
        InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            { Assert-PnConnectionConfig -Config $c } | Should -Throw '*SshHost*'
        }
    }

    It 'requires some way to authenticate' {
        $c = $script:good.Clone(); $c.Remove('SshKeyPath')
        InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            { Assert-PnConnectionConfig -Config $c } | Should -Throw '*SshKeyPath*'
        }
    }

    It 'rejects a key path that points at nothing' {
        $c = $script:good.Clone(); $c.SshKeyPath = (Join-Path $TestDrive 'absent.ppk')
        InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            { Assert-PnConnectionConfig -Config $c } | Should -Throw '*absent.ppk*'
        }
    }

    It 'refuses to connect without a pinned host key' {
        # Accepting any host key is what makes SFTP MITM-able, so it must never be
        # reachable by simply leaving a field out.
        $c = $script:good.Clone(); $c.Remove('SshHostKeyFingerprint')
        InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            { Assert-PnConnectionConfig -Config $c } | Should -Throw '*SshHostKeyFingerprint*'
        }
    }

    It 'allows the host-key check to be skipped only by explicit opt-in' {
        $c = $script:good.Clone()
        $c.Remove('SshHostKeyFingerprint')
        $c['AcceptAnySshHostKey'] = $true
        InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            { Assert-PnConnectionConfig -Config $c } | Should -Not -Throw
        }
    }

    It 'rejects setting both a fingerprint and accept-any' {
        $c = $script:good.Clone(); $c['AcceptAnySshHostKey'] = $true
        InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            { Assert-PnConnectionConfig -Config $c } | Should -Throw '*not both*'
        }
    }

    It 'skips the SSH checks entirely for a saved session' {
        InModuleScope PnPipeline {
            { Assert-PnConnectionConfig -Config @{ DownloadSession = 'downloadserver' } } |
                Should -Not -Throw
        }
    }
}

Describe 'Get-PnSessionSpec' {
    It 'maps the config onto WinSCP session properties' {
        $key = Join-Path $TestDrive 'k.ppk'
        'k' | Set-Content -LiteralPath $key
        $r = InModuleScope PnPipeline -Parameters @{ k = $key } {
            param($k)
            Get-PnSessionSpec -Config @{
                SshHost               = 'dl.example.net'
                SshUser               = 'debian'
                SshPort               = 2222
                SshProtocol           = 'Sftp'
                SshTimeoutSeconds     = 45
                SshKeyPath            = $k
                SshKeyPassphrase      = 'secret'
                SshHostKeyFingerprint = 'ssh-ed25519 255 SHA256:abc'
            }
        }
        $r.HostName              | Should -Be 'dl.example.net'
        $r.UserName              | Should -Be 'debian'
        $r.PortNumber            | Should -Be 2222
        $r.Protocol              | Should -Be 'Sftp'
        $r.TimeoutInMilliseconds | Should -Be 45000
        $r.SshPrivateKeyPath     | Should -Be $key
        $r.PrivateKeyPassphrase  | Should -Be 'secret'
        $r.SshHostKeyFingerprint | Should -Be 'ssh-ed25519 255 SHA256:abc'
        $r.ContainsKey('GiveUpSecurityAndAcceptAnySshHostKey') | Should -BeFalse
    }

    It 'omits credential properties that are not configured' {
        # A blank Password must not be sent as an empty string: WinSCP would treat that
        # as an attempt at password auth rather than falling through to the key.
        $r = InModuleScope PnPipeline {
            Get-PnSessionSpec -Config @{
                SshHost = 'h'; SshUser = 'u'; SshPort = 22; SshProtocol = 'Sftp'
                SshTimeoutSeconds = 30; SshPassword = ''; SshKeyPath = ''
                SshHostKeyFingerprint = 'fp'
            }
        }
        $r.ContainsKey('Password')          | Should -BeFalse
        $r.ContainsKey('SshPrivateKeyPath') | Should -BeFalse
    }

    It 'sets the accept-any flag when opted in' {
        $r = InModuleScope PnPipeline {
            Get-PnSessionSpec -Config @{
                SshHost = 'h'; SshUser = 'u'; SshPort = 22; SshProtocol = 'Sftp'
                SshTimeoutSeconds = 30; SshPassword = 'p'; AcceptAnySshHostKey = $true
            }
        }
        $r.GiveUpSecurityAndAcceptAnySshHostKey | Should -BeTrue
    }

    It 'returns just the saved session name when one is configured' {
        $r = InModuleScope PnPipeline {
            Get-PnSessionSpec -Config @{ DownloadSession = 'downloadserver'; SshHost = 'ignored' }
        }
        $r.SavedSession | Should -Be 'downloadserver'
        $r.ContainsKey('HostName') | Should -BeFalse
    }
}

Describe 'Connection validation happens when the WinSCP transfer is built' {
    It 'rejects a config with no way to reach the Download Server' {
        # New-PnWinScpTransfer, not Get-PnConfig: the watcher builds the transfer at
        # startup, so this still fails before any album is pulled.
        InModuleScope PnPipeline {
            { New-PnTransfer -Kind 'WinScp' -Config @{ CompletedPath = '/completed' } } |
                Should -Throw '*SshHost*'
        }
    }

    It 'does not require SSH settings for a Local-transfer run' {
        InModuleScope PnPipeline {
            { New-PnTransfer -Kind 'Local' -Config @{
                LocalCompletedRoot = 'C:\a'; LocalMusicDownloadRoot = 'C:\b'
            } } | Should -Not -Throw
        }
    }

    It 'builds the WinSCP transfer when the connection is complete' {
        $key = Join-Path $TestDrive 'ok.ppk'
        'k' | Set-Content -LiteralPath $key
        InModuleScope PnPipeline -Parameters @{ k = $key } {
            param($k)
            { New-PnTransfer -Kind 'WinScp' -Config @{
                SshHost = 'h'; SshUser = 'u'; SshPort = 22; SshProtocol = 'Sftp'
                SshTimeoutSeconds = 30; SshKeyPath = $k; SshHostKeyFingerprint = 'fp'
            } } | Should -Not -Throw
        }
    }
}

Describe 'Get-PnConfig connection defaults' {
    It 'accepts the documented example config shape' {
        $key = Join-Path $TestDrive 'ex.ppk'
        'k' | Set-Content -LiteralPath $key
        $p = Join-Path $TestDrive 'good.psd1'
        @"
@{
    Root                  = 'C:\pn'
    SshHost               = 'dl.example.net'
    SshUser               = 'debian'
    SshKeyPath            = '$key'
    SshHostKeyFingerprint = 'ssh-ed25519 255 SHA256:abc'
    CompletedPath         = '/completed'
    MusicDownloadPath     = '/music_download'
    PnExePath             = 'C:\PN\Platinum Notes.exe'
    PnInputDir            = 'C:\2process'
    PnOutputDir           = 'C:\processed'
    NtfyUrl               = 'http://127.0.0.1:9/x'
}
"@ | Set-Content -LiteralPath $p -Encoding UTF8

        $c = InModuleScope PnPipeline -Parameters @{ f = $p } { param($f); Get-PnConfig -Path $f }
        $c.SshHost     | Should -Be 'dl.example.net'
        $c.SshPort     | Should -Be 22        # defaulted
        $c.SshProtocol | Should -Be 'Sftp'    # defaulted
    }
}

Describe 'scan-hostkey against a saved-session config' {
    It 'refuses with a message naming DownloadSession, not a property error' {
        # Get-PnSessionSpec returns @{ SavedSession = ... } for a saved-session config.
        # New-PnSessionOptions handles that shape; Get-PnHostKeyFingerprint duplicated the
        # options-building loop and did not, so it tried to assign a SavedSession property
        # onto WinSCP.SessionOptions and died with a property error that named nothing the
        # operator could act on.
        $r = InModuleScope PnPipeline {
            try {
                Get-PnHostKeyFingerprint -Config @{ DownloadSession = 'downloadserver' } | Out-Null
                return 'no error'
            }
            catch { return $_.Exception.Message }
        }
        $r | Should -Match 'DownloadSession'
        $r | Should -Not -Match "property 'SavedSession'"
    }
}
