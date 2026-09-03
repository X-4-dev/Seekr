<#
    Gathering from N download stacks into the one /music_download.

    The single-host config is the shape every existing deployment uses and it must
    keep parsing, mapped to one source named 'default' that shares a host with the
    destination. That back-compat is the contract; these tests pin it as hard as
    they pin the new shape.

    Get-PnConfig and friends are PRIVATE, so every call goes through InModuleScope
    with its arguments passed in -- the same convention as Config.Tests.ps1.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-PnTempConfigFile {
        param([Parameter(Mandatory)][string]$Body)
        $dir = Join-Path $env:TEMP ("pn-ms-" + [guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
        $path = Join-Path $dir 'config.psd1'
        Set-Content -LiteralPath $path -Value $Body -Encoding UTF8
        return $path
    }

    # Load a config file through the private loader.
    function Get-PnTestConfig {
        param([Parameter(Mandatory)][string]$Path)
        return (InModuleScope PnPipeline -Parameters @{ p = $Path } {
            param($p) Get-PnConfig -Path $p
        })
    }

    # The shape every deployment uses today. Root points somewhere harmless.
    $script:SingleHostBody = @'
@{
    Root                  = 'C:\pn'
    SshHost               = 'downloadserver.example.net'
    SshUser               = 'pn'
    SshKeyPath            = 'C:\pn\key.ppk'
    SshHostKeyFingerprint = 'ssh-ed25519 255 SHA256:AAAA'
    CompletedPath         = '/completed'
    MusicDownloadPath     = '/music_download'
    PnExePath             = 'C:\pn\pn.exe'
    PnInputDir            = 'C:\pn\in'
    PnOutputDir           = 'C:\pn\out'
    NtfyUrl               = 'https://ntfy.example.net/pn'
}
'@

    $script:MultiSourceBody = @'
@{
    Root    = 'C:\pn'
    Sources = @(
        @{ Name = 'stack1'; SshHost = 'one.example.net'; SshUser = 'pn'
           SshKeyPath = '__KEY__'
           SshHostKeyFingerprint = 'ssh-ed25519 255 SHA256:AAAA'
           CompletedPath = '/completed' }
        @{ Name = 'stack2'; SshHost = 'two.example.net'; SshUser = 'pn'
           SshKeyPath = '__KEY__'
           SshHostKeyFingerprint = 'ssh-ed25519 255 SHA256:BBBB'
           CompletedPath = '/completed' }
    )
    Destination = @{
        SshHost = 'store.example.net'; SshUser = 'pn'
        SshKeyPath = '__KEY__'
        SshHostKeyFingerprint = 'ssh-ed25519 255 SHA256:CCCC'
        MusicDownloadPath = '/music_download'
    }
    PnExePath  = 'C:\pn\pn.exe'
    PnInputDir = 'C:\pn\in'
    PnOutputDir = 'C:\pn\out'
    NtfyUrl    = 'https://ntfy.example.net/pn'
}
'@

    # The fleet body with SshKeyPath pointing at a file that EXISTS. Connection
    # validation checks the key file before the host key, so a fixture whose key is
    # missing fails on stack1's missing FILE instead of on the thing under test.
    # __KEY__ is a plain token rather than a path so no regex or backslash escaping
    # is involved at any layer.
    function Get-PnFleetBody {
        param([string]$KeyPath = 'C:\pn\key.ppk')
        return $script:MultiSourceBody.Replace('__KEY__', $KeyPath)
    }
}

Describe 'Get-PnConfig normalises both shapes' {

    It 'maps the single-host form to one source named default' {
        $cfg = Get-PnTestConfig -Path (New-PnTempConfigFile -Body $script:SingleHostBody)
        @($cfg.Sources).Count | Should -Be 1
        @($cfg.Sources)[0].Name          | Should -Be 'default'
        @($cfg.Sources)[0].CompletedPath | Should -Be '/completed'
        @($cfg.Sources)[0].SshHost       | Should -Be 'downloadserver.example.net'
    }

    It 'gives the single-host form a destination on the same host' {
        # The whole point of the old shape: one connection served both directions.
        $cfg = Get-PnTestConfig -Path (New-PnTempConfigFile -Body $script:SingleHostBody)
        $cfg.Destination.SshHost           | Should -Be 'downloadserver.example.net'
        $cfg.Destination.MusicDownloadPath | Should -Be '/music_download'
    }

    It 'keeps the top-level CompletedPath so existing readers still work' {
        # Nine call sites read $Config.CompletedPath today. They keep working because
        # a transfer is handed an endpoint PROJECTION rather than being rewritten, so
        # the key must not vanish out from under them.
        $cfg = Get-PnTestConfig -Path (New-PnTempConfigFile -Body $script:SingleHostBody)
        $cfg.CompletedPath | Should -Be '/completed'
    }

    It 'gives an inherited source the port and protocol defaults' {
        # The defaults block runs inside Get-PnConfig. A source that inherits its
        # connection must inherit the DEFAULTED values, not the nulls they had
        # before the defaults were applied.
        $cfg = Get-PnTestConfig -Path (New-PnTempConfigFile -Body $script:SingleHostBody)
        @($cfg.Sources)[0].SshPort     | Should -Be 22
        @($cfg.Sources)[0].SshProtocol | Should -Be 'Sftp'
    }

    It 'reads an explicit multi-source form' {
        $cfg = Get-PnTestConfig -Path (New-PnTempConfigFile -Body (Get-PnFleetBody))
        @($cfg.Sources).Count | Should -Be 2
        @($cfg.Sources).Name  | Should -Be @('stack1', 'stack2')
        $cfg.Destination.SshHost | Should -Be 'store.example.net'
    }

    It 'rejects two sources sharing a name' {
        # Source name is the manifest key that says which host an album came from.
        # Two sources answering to one name makes that key ambiguous, and Pull would
        # fetch from whichever happened to be first.
        $body = (Get-PnFleetBody) -replace "Name = 'stack2'", "Name = 'stack1'"
        $p = New-PnTempConfigFile -Body $body
        { Get-PnTestConfig -Path $p } | Should -Throw -ExpectedMessage '*duplicate*'
    }

    It 'rejects two sources whose names differ only in case' {
        # A source name becomes a staging DIRECTORY name, and Windows directories are
        # case-insensitive: 'Stack1' and 'stack1' would share _src_stack1 and merge the
        # very albums the scoping exists to keep apart.
        $body = (Get-PnFleetBody) -replace "Name = 'stack2'", "Name = 'STACK1'"
        $p = New-PnTempConfigFile -Body $body
        { Get-PnTestConfig -Path $p } | Should -Throw -ExpectedMessage '*duplicate*'
    }

    It 'rejects a source name that cannot be a directory name' {
        # Get-PnStageRelPath replaces \ / : * ? " < > | with '_' so a bad name cannot
        # throw three phases later inside Path.Combine -- but that also maps 'a/b' and
        # 'a_b' onto ONE staging directory. Refused here, where it is a config mistake
        # with a name attached, rather than absorbed there into a silent collision.
        $body = (Get-PnFleetBody) -replace "Name = 'stack2'", "Name = 'a/b'"
        $p = New-PnTempConfigFile -Body $body
        { Get-PnTestConfig -Path $p } | Should -Throw -ExpectedMessage '*directory name*'
    }

    It 'rejects a source with no name' {
        $body = (Get-PnFleetBody) -replace "Name = 'stack2'; ", ''
        $p = New-PnTempConfigFile -Body $body
        { Get-PnTestConfig -Path $p } | Should -Throw -ExpectedMessage '*Name*'
    }

    It 'rejects a source with no CompletedPath and nothing to inherit' {
        # CompletedPath became INHERITABLE from the top level in chunk 5, but it did
        # not become optional: a source that ends up without one has no directory to
        # enumerate, and would silently read whatever the transfer defaulted to. This
        # body has no top-level CompletedPath, so there is nothing to inherit and the
        # refusal stands exactly as it did.
        #
        # `\s*$` rather than `$`: this file's line endings are CRLF, and in .NET
        # multiline mode `$` matches the position before the \n, not before the \r --
        # so the original `\}$` matched NOTHING, the substitution was a no-op, and
        # this test asserted a throw against an entirely valid config. It had been
        # failing on that account since before chunk 5 began.
        $body = (Get-PnFleetBody) -replace "(?m)^\s+CompletedPath = '/completed' \}\s*$", '           }'
        $body | Should -Not -Match "CompletedPath = '/completed' \}"
        $p = New-PnTempConfigFile -Body $body
        { Get-PnTestConfig -Path $p } | Should -Throw -ExpectedMessage '*CompletedPath*'
    }

    It 'INHERITS a top-level CompletedPath onto a source that states none' {
        # The other half of the same change, and the reason it was made: a fleet whose
        # stacks all use /completed writes the path once, like every connection key
        # beside it. Without this, PN could not build a source from a registry row --
        # there is no per-stack block left for the path to live in.
        $body = ((Get-PnFleetBody) -replace "(?m)^\s+CompletedPath = '/completed' \}\s*$", '           }') `
                -replace "(?m)^    Root    = 'C:\\pn'\s*$", "    Root    = 'C:\pn'`r`n    CompletedPath = '/inherited'"
        $cfg = Get-PnTestConfig -Path (New-PnTempConfigFile -Body $body)
        @($cfg.Sources).CompletedPath | Should -Be @('/inherited', '/inherited')
    }

    It 'rejects a multi-source config with no destination' {
        $body = (Get-PnFleetBody) -replace '(?s)    Destination = @\{.*?\r?\n    \}\r?\n', ''
        $p = New-PnTempConfigFile -Body $body
        { Get-PnTestConfig -Path $p } | Should -Throw -ExpectedMessage '*Destination*'
    }

    It 'the shipped example config still loads' {
        # config.example.psd1 is what an operator copies. If it stops parsing, the
        # documented setup path is broken regardless of what the tests above say.
        $example = Join-Path $PSScriptRoot '..\config.example.psd1'
        { Get-PnTestConfig -Path $example } | Should -Not -Throw
    }
}

Describe 'Connection validation covers every endpoint' {

    BeforeEach {
        $script:Key = Join-Path $TestDrive 'key.ppk'
        Set-Content -LiteralPath $script:Key -Value 'x'
    }

    It 'validates each source, naming the one that is wrong' {
        # A fleet has N connections and a message that does not say WHICH failed
        # sends an operator to check all of them.
        $body = (Get-PnFleetBody -KeyPath $script:Key) `
                -replace "SshHostKeyFingerprint = 'ssh-ed25519 255 SHA256:BBBB'", ''
        $cfg = Get-PnTestConfig -Path (New-PnTempConfigFile -Body $body)
        {
            InModuleScope PnPipeline -Parameters @{ c = $cfg } {
                param($c) Assert-PnConnectionConfig -Config $c
            }
        } | Should -Throw -ExpectedMessage '*stack2*'
    }

    It 'validates the destination too' {
        $body = (Get-PnFleetBody -KeyPath $script:Key) `
                -replace "SshHostKeyFingerprint = 'ssh-ed25519 255 SHA256:CCCC'", ''
        $cfg = Get-PnTestConfig -Path (New-PnTempConfigFile -Body $body)
        {
            InModuleScope PnPipeline -Parameters @{ c = $cfg } {
                param($c) Assert-PnConnectionConfig -Config $c
            }
        } | Should -Throw -ExpectedMessage '*destination*'
    }

    It 'accepts a fully specified fleet' {
        $cfg = Get-PnTestConfig -Path (New-PnTempConfigFile -Body (Get-PnFleetBody -KeyPath $script:Key))
        {
            InModuleScope PnPipeline -Parameters @{ c = $cfg } {
                param($c) Assert-PnConnectionConfig -Config $c
            }
        } | Should -Not -Throw
    }

    It 'runs at STARTUP, when the transfer set is built' {
        # Every transfer in the set is built lazily, on first use -- which moved the
        # connection assertion from watcher startup into Assemble, where
        # Get-PnBatchSelection catches a throwing source and reports it SKIPPED. A
        # missing fingerprint would then present as an unreachable stack, for ever, on
        # every tick. New-PnTransferSet asserts up front; it reads config and opens
        # nothing, so this costs no session.
        $body = (Get-PnFleetBody -KeyPath $script:Key) `
                -replace "SshHostKeyFingerprint = 'ssh-ed25519 255 SHA256:BBBB'", ''
        $cfg = Get-PnTestConfig -Path (New-PnTempConfigFile -Body $body)
        {
            InModuleScope PnPipeline -Parameters @{ c = $cfg } {
                param($c) New-PnTransferSet -Config $c -Kind 'WinScp'
            }
        } | Should -Throw -ExpectedMessage '*stack2*'
    }

    It 'does not demand SSH settings from a Local-seam run' {
        # The phase tests and the verification script drive real sources over the
        # filesystem. They have no SSH settings at all and must not need any.
        $cfg = @{ Sources = @(@{ Name = 'stack1'; CompletedPath = 'C:\a' })
                  Destination = @{ MusicDownloadPath = 'C:\b' } }
        {
            InModuleScope PnPipeline -Parameters @{ c = $cfg } {
                param($c) New-PnTransferSet -Config $c -Kind 'Local'
            }
        } | Should -Not -Throw
    }

    It 'still validates a bare single-endpoint config' {
        # Some callers hand it a hashtable that never went through the normaliser.
        # That used to be the only shape it took, and it must keep working.
        {
            InModuleScope PnPipeline {
                Assert-PnConnectionConfig -Config @{ SshUser = 'pn' }
            }
        } | Should -Throw -ExpectedMessage '*SshHost*'
    }
}

Describe 'Get-PnEndpointConfig projects one endpoint over the base' {

    BeforeEach {
        $script:Cfg = Get-PnTestConfig -Path (New-PnTempConfigFile -Body (Get-PnFleetBody))
    }

    It 'gives a source its own host and CompletedPath' {
        $two = InModuleScope PnPipeline -Parameters @{ c = $script:Cfg } {
            param($c) Get-PnEndpointConfig -Config $c -Endpoint (@($c.Sources)[1])
        }
        $two.SshHost       | Should -Be 'two.example.net'
        $two.CompletedPath | Should -Be '/completed'
    }

    It 'keeps the base keys the transfer still needs' {
        # The projection is the WHOLE config with one endpoint over it, not a
        # cut-down bag: New-PnWinScpTransfer reads WinScpDllPath, SshTimeoutSeconds
        # and MaxAlbumDisambiguation off the same hashtable. That is what lets the
        # nine CompletedPath reads in Transfer.ps1 stay exactly as they are.
        $one = InModuleScope PnPipeline -Parameters @{ c = $script:Cfg } {
            param($c) Get-PnEndpointConfig -Config $c -Endpoint (@($c.Sources)[0])
        }
        $one.SshPort                | Should -Be 22
        $one.MaxAlbumDisambiguation | Should -Be 20
        $one.PnInputDir             | Should -Be 'C:\pn\in'
    }

    It 'does not mutate the config it projects from' {
        # Two projections are alive at once -- a source and the destination -- and
        # a shared mutation would make the second silently rewrite the first, which
        # reads as "the pull went to the ship host".
        $null = InModuleScope PnPipeline -Parameters @{ c = $script:Cfg } {
            param($c) Get-PnEndpointConfig -Config $c -Endpoint (@($c.Sources)[1])
        }
        $script:Cfg.SshHost | Should -Not -Be 'two.example.net'
    }

    It 'gives the destination MusicDownloadPath and its own host' {
        $d = InModuleScope PnPipeline -Parameters @{ c = $script:Cfg } {
            param($c) Get-PnEndpointConfig -Config $c -Endpoint $c.Destination
        }
        $d.SshHost           | Should -Be 'store.example.net'
        $d.MusicDownloadPath | Should -Be '/music_download'
    }

    It 'records which endpoint it is' {
        $one = InModuleScope PnPipeline -Parameters @{ c = $script:Cfg } {
            param($c) Get-PnEndpointConfig -Config $c -Endpoint (@($c.Sources)[0])
        }
        $one.EndpointName | Should -Be 'stack1'
    }
}
