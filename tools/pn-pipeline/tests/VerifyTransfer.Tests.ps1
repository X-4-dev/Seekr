<#
    New-PnVerifyTransfer: the one place the verify-*.ps1 scripts build a WinSCP transfer for a
    named source (optionally re-pointed at a scratch root) or for the destination.

    verify-claims.ps1 carried the same fleet/endpoint resolution THREE times -- its racing jobs
    are separate processes and cannot share a script function -- and verify-ship-rename.ps1
    twice. A fix made to one copy and not the others is exactly the drift the module exists
    to prevent. Jobs import the module, so a module function reaches all of them.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-VerifyConfig {
        param([string[]]$Extra = @())
        $id   = [guid]::NewGuid().ToString('n').Substring(0, 8)
        $root = Join-Path $TestDrive "v$id"
        $path = Join-Path $TestDrive "cfg-$id.psd1"
        $lines = @(
            '@{'
            "    Root = '$root'"
            "    PnExePath = 'C:\nope.exe'"
            "    PnInputDir = '$root\in'"
            "    PnOutputDir = '$root\out'"
            "    NtfyUrl = 'http://127.0.0.1:9/x'"
            "    SshHost = 'h'"
            "    SshUser = 'u'"
            "    SshPassword = 'p'"
            "    AcceptAnySshHostKey = `$true"
        ) + $Extra + @('}')
        ($lines -join "`r`n") | Set-Content -LiteralPath $path -Encoding UTF8
        return $path
    }
}

Describe 'New-PnVerifyTransfer' {
    It 'builds a single-host source against the scratch root, and reports its real CompletedPath' {
        $p = New-VerifyConfig -Extra @("    CompletedPath = '/mnt/data/completed/'", "    MusicDownloadPath = '/mnt/data/music_download'")
        $r = InModuleScope PnPipeline -Parameters @{ p = $p } {
            param($p) New-PnVerifyTransfer -ConfigPath $p -Source 'default' -ScratchRoot '/mnt/data/completed-claimtest'
        }
        $r.RealPath | Should -Be '/mnt/data/completed' -Because 'a trailing slash must not defeat the same-path guard'
        $r.Transfer.Config.CompletedPath | Should -Be '/mnt/data/completed-claimtest'
        $r.Transfer.PSObject.Methods['ClaimAlbums'] | Should -Not -BeNullOrEmpty -Because 'it is the WinSCP transfer'
    }

    It 'without -ScratchRoot leaves the transfer on the real path' {
        $p = New-VerifyConfig -Extra @("    CompletedPath = '/mnt/data/completed'", "    MusicDownloadPath = '/mnt/data/music_download'")
        $r = InModuleScope PnPipeline -Parameters @{ p = $p } { param($p) New-PnVerifyTransfer -ConfigPath $p -Source 'default' }
        $r.Transfer.Config.CompletedPath | Should -Be '/mnt/data/completed'
    }

    It 'picks a named source from a hand-written Sources list, with its own host and path' {
        $p = New-VerifyConfig -Extra @(
            "    CompletedPath = '/completed'"
            "    MusicDownloadPath = '/music_download'"
            "    Sources = @("
            "        @{ Name = 'stackA'; SshHost = 'a.example'; CompletedPath = '/srv/a/completed' }"
            "        @{ Name = 'stackB'; SshHost = 'b.example' }"
            "    )"
            # Get-PnConfig refuses Sources without a Destination: with more than one source the
            # destination is no longer implied by the connection.
            "    Destination = @{ SshHost = 'dest.example'; MusicDownloadPath = '/music_download' }")
        $r = InModuleScope PnPipeline -Parameters @{ p = $p } { param($p) New-PnVerifyTransfer -ConfigPath $p -Source 'stackB' -ScratchRoot '/completed-x' }
        $r.Transfer.Config.SshHost | Should -Be 'b.example'
        $r.RealPath | Should -Be '/completed' -Because 'stackB inherits the top-level CompletedPath'
        $r.Transfer.Config.CompletedPath | Should -Be '/completed-x'
    }

    It 'names the unknown source' {
        $p = New-VerifyConfig -Extra @("    CompletedPath = '/completed'", "    MusicDownloadPath = '/music_download'")
        { InModuleScope PnPipeline -Parameters @{ p = $p } { param($p) New-PnVerifyTransfer -ConfigPath $p -Source 'nope' } } |
            Should -Throw "*No source 'nope'*"
    }

    It 'builds the destination and reports its real MusicDownloadPath' {
        $p = New-VerifyConfig -Extra @("    CompletedPath = '/completed'", "    MusicDownloadPath = '/mnt/data/music_download/'")
        $r = InModuleScope PnPipeline -Parameters @{ p = $p } { param($p) New-PnVerifyTransfer -ConfigPath $p -Destination }
        $r.RealPath | Should -Be '/mnt/data/music_download'
        $r.Transfer.Config.MusicDownloadPath | Should -Be '/mnt/data/music_download/'
    }
}
