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
           SshKeyPath = 'C:\pn\key.ppk'
           SshHostKeyFingerprint = 'ssh-ed25519 255 SHA256:AAAA'
           CompletedPath = '/completed' }
        @{ Name = 'stack2'; SshHost = 'two.example.net'; SshUser = 'pn'
           SshKeyPath = 'C:\pn\key.ppk'
           SshHostKeyFingerprint = 'ssh-ed25519 255 SHA256:BBBB'
           CompletedPath = '/completed' }
    )
    Destination = @{
        SshHost = 'store.example.net'; SshUser = 'pn'
        SshKeyPath = 'C:\pn\key.ppk'
        SshHostKeyFingerprint = 'ssh-ed25519 255 SHA256:CCCC'
        MusicDownloadPath = '/music_download'
    }
    PnExePath  = 'C:\pn\pn.exe'
    PnInputDir = 'C:\pn\in'
    PnOutputDir = 'C:\pn\out'
    NtfyUrl    = 'https://ntfy.example.net/pn'
}
'@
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
        # Nine call sites read $Config.CompletedPath today. They are re-pointed at a
        # source projection over the following tasks; until then the key must not
        # vanish out from under them.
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
        $cfg = Get-PnTestConfig -Path (New-PnTempConfigFile -Body $script:MultiSourceBody)
        @($cfg.Sources).Count | Should -Be 2
        @($cfg.Sources).Name  | Should -Be @('stack1', 'stack2')
        $cfg.Destination.SshHost | Should -Be 'store.example.net'
    }

    It 'rejects two sources sharing a name' {
        # Source name is the manifest key that says which host an album came from.
        # Two sources answering to one name makes that key ambiguous, and Pull would
        # fetch from whichever happened to be first.
        $body = $script:MultiSourceBody -replace "Name = 'stack2'", "Name = 'stack1'"
        $p = New-PnTempConfigFile -Body $body
        { Get-PnTestConfig -Path $p } | Should -Throw -ExpectedMessage '*duplicate*'
    }

    It 'rejects a source with no name' {
        $body = $script:MultiSourceBody -replace "Name = 'stack2'; ", ''
        $p = New-PnTempConfigFile -Body $body
        { Get-PnTestConfig -Path $p } | Should -Throw -ExpectedMessage '*Name*'
    }

    It 'rejects a source with no CompletedPath' {
        $body = $script:MultiSourceBody -replace "(?m)^\s+CompletedPath = '/completed' \}$", '           }'
        $p = New-PnTempConfigFile -Body $body
        { Get-PnTestConfig -Path $p } | Should -Throw -ExpectedMessage '*CompletedPath*'
    }

    It 'rejects a multi-source config with no destination' {
        $body = $script:MultiSourceBody -replace '(?s)    Destination = @\{.*?\r?\n    \}\r?\n', ''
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
