BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
    . "$PSScriptRoot\ClaimTestHelpers.ps1"

    function New-CommandWorld {
        param([string]$Dir)
        $stack = Join-Path $Dir 'stack'
        New-PnTestAlbum -Path (Join-Path $stack 'Artist\One')
        New-PnTestAlbum -Path (Join-Path $stack 'Artist\Two')
        $cfgPath = Join-Path $Dir 'config.psd1'
        @(
            '@{'
            "    Root = '$Dir\root'"
            "    DownloadSession = 'x'"
            "    CompletedPath = '/completed'"
            "    MusicDownloadPath = '/music_download'"
            "    LocalCompletedRoot = '$stack'"
            "    LocalMusicDownloadRoot = '$Dir\dest'"
            "    PnExePath = 'C:\Windows\System32\notepad.exe'"
            "    PnInputDir = '$Dir\in'"
            "    PnOutputDir = '$Dir\out'"
            "    NtfyUrl = 'http://127.0.0.1:9/x'"
            "    PipelineName = 'pnA'"
            '}'
        ) -join "`r`n" | Set-Content -LiteralPath $cfgPath -Encoding UTF8
        return [PSCustomObject]@{ Config = $cfgPath; Stack = $stack }
    }
}

Describe 'claims and release-claims' {
    BeforeEach {
        $script:dir = Join-Path $TestDrive ('o' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $script:w = New-CommandWorld -Dir $script:dir
        $null = InModuleScope PnPipeline -Parameters @{ s = $script:w.Stack } {
            param($s)
            Invoke-PnLocalClaim -Root $s -Name 'pnB' -Token ('b' * 32) -BatchId 'B9' `
                -Items @([PSCustomObject]@{ Slot = 'a0001'; RelPath = 'Artist\One' })
        }
    }

    It 'lists another pipeline''s batch' {
        $rows = @(Invoke-PnCommand -ConfigPath $script:w.Config -Command claims -TransferKind Local)
        $row = @($rows | Where-Object { $_.Kind -eq 'claim' })[0]
        $row.Pipeline | Should -Be 'pnB'
        $row.Slots | Should -Be 1
        $row.Mine | Should -BeFalse
    }

    It 'refuses to release a fresh foreign batch without -Force, and releases it with -Force' {
        { Invoke-PnCommand -ConfigPath $script:w.Config -Command release-claims -Pipeline pnB -TransferKind Local } |
            Should -Throw '*-Force*'
        Test-Path -LiteralPath (Join-Path $script:w.Stack 'Artist\One') | Should -BeFalse
        $rows = @(Invoke-PnCommand -ConfigPath $script:w.Config -Command release-claims -Pipeline pnB -Force -TransferKind Local)
        $rows[0].Released | Should -Be 1
        Test-Path -LiteralPath (Join-Path $script:w.Stack 'Artist\One\01.mp3') | Should -BeTrue
    }

    It 'releases a stale foreign batch without -Force' {
        Set-PnTestDirAge -Path (Join-Path $script:w.Stack '.pn-claim\pnB\B9') -Minutes 120
        $rows = @(Invoke-PnCommand -ConfigPath $script:w.Config -Command release-claims -Pipeline pnB -TransferKind Local)
        $rows[0].Released | Should -Be 1
    }

    It 'refuses to release this pipeline''s claims while its batch is active' {
        $cfg = InModuleScope PnPipeline -Parameters @{ p = $script:w.Config } { param($p) Get-PnConfig -Path $p }
        $null = InModuleScope PnPipeline -Parameters @{ c = $cfg; s = $script:w.Stack } {
            param($c, $s)
            Initialize-PnDirectories -Config $c
            $id = Get-PnPipelineIdentity -Config $c
            $null = Invoke-PnLocalClaim -Root $s -Name $id.Name -Token $id.Token -BatchId 'ACTIVE' `
                -Items @([PSCustomObject]@{ Slot = 'a0001'; RelPath = 'Artist\Two' })
            $alb = [PSCustomObject]@{ RelPath = 'Artist\Two'; TrackCount = 2; Bytes = [long]200; Source = 'default'
                                      ClaimSlot = 'a0001'; ClaimRelPath = ".pn-claim/$($id.Name)/ACTIVE/a0001" }
            $u = [PSCustomObject]@{ Name = 'Artist'; Albums = @($alb); TrackCount = 2; Bytes = [long]200; OldestWrite = (Get-Date) }
            Save-PnManifest -Config $c -Manifest (New-PnManifest -BatchId 'ACTIVE' -Units @($u) -Now (Get-Date))
        }
        { Invoke-PnCommand -ConfigPath $script:w.Config -Command release-claims -Pipeline pnA -TransferKind Local } |
            Should -Throw '*active*'
    }
}
