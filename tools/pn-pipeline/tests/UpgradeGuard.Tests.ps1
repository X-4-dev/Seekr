<#
    THE UPGRADE GUARD (2.53.0, spec 3.7). On the production box Root was
    Desktop\pn-pipeline\logs, inside the code folder, and DEPLOY.md's "replace the folder"
    upgrade deleted every manifest with it. Root inside the code folder is now refused, by
    any spelling of the same place; and a start over staged files no batch owns is refused.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
    $script:code = Join-Path $TestDrive 'Pipeline Code Folder'
    $script:logs = Join-Path $script:code 'logs'
    New-Item -ItemType Directory -Path $script:logs -Force | Out-Null

    function Test-Refused {
        param([string]$Root)
        InModuleScope PnPipeline -Parameters @{ r = $Root; c = $script:code } {
            param($r, $c)
            try { Assert-PnRootOutsideCode -Root $r -CodeRoot $c; return '' } catch { return $_.Exception.Message }
        }
    }
}

Describe 'Assert-PnRootOutsideCode' {
    It 'refuses Root that is the code folder, or inside it, with the fix in the message' {
        (Test-Refused -Root $script:code) | Should -Match ([regex]::Escape('Move Root to its own folder (for example C:\pn\state), set Root in config.psd1, then start again.'))
        (Test-Refused -Root $script:logs) | Should -Not -BeNullOrEmpty
        (Test-Refused -Root ($script:logs + '\')) | Should -Not -BeNullOrEmpty
        (Test-Refused -Root (Join-Path $script:code 'state\not-created-yet')) | Should -Not -BeNullOrEmpty
    }

    It 'allows a sibling whose name merely starts the same' {
        (Test-Refused -Root ($script:code + '-state')) | Should -BeNullOrEmpty
    }

    It 'sees through an 8.3 short name' {
        $short = (New-Object -ComObject Scripting.FileSystemObject).GetFolder($script:logs).ShortPath
        $short | Should -Not -Be $script:logs -Because 'this test needs 8.3 names on the TestDrive volume'
        (Test-Refused -Root $short) | Should -Not -BeNullOrEmpty
    }

    It 'sees through a junction on Root itself' {
        $link = Join-Path $TestDrive 'state-link'
        New-Item -ItemType Junction -Path $link -Target $script:logs | Out-Null
        (Test-Refused -Root $link) | Should -Not -BeNullOrEmpty
    }

    It 'is what Get-PnConfig does with Root inside the module folder' {
        $mod = (Resolve-Path "$PSScriptRoot\..").Path
        $p = Join-Path $TestDrive 'cfg-root-in-code.psd1'
        @"
@{
    Root = '$(Join-Path $mod 'logs')'; DownloadSession = 'x'; CompletedPath = '/completed'; MusicDownloadPath = '/music_download'
    PnExePath = 'C:\nope.exe'; PnInputDir = 'C:\pn\in'; PnOutputDir = 'C:\pn\out'; NtfyUrl = 'http://127.0.0.1:9/x'
}
"@ | Set-Content -Path $p -Encoding UTF8
        { InModuleScope PnPipeline -Parameters @{ p = $p } { param($p) Get-PnConfig -Path $p } } |
            Should -Throw '*Move Root to its own folder*'
    }
}

Describe 'Test-PnStartAllowed' {
    BeforeEach {
        $root = Join-Path $TestDrive ('s' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $script:cfg = @{ Root = $root; BatchesDir = (Join-Path $root 'batches'); StateDir = (Join-Path $root 'state')
                         LogDir = (Join-Path $root 'logs'); FailedDir = (Join-Path $root 'failed')
                         PnInputDir = (Join-Path $root 'in'); PnOutputDir = (Join-Path $root 'out') }
        foreach ($k in @('BatchesDir','StateDir','LogDir','FailedDir','PnInputDir','PnOutputDir')) { New-Item -ItemType Directory -Path $script:cfg[$k] -Force | Out-Null }
    }

    It 'allows a start over empty staging trees' {
        (InModuleScope PnPipeline -Parameters @{ c = $script:cfg } { param($c) Test-PnStartAllowed -Config $c }).Allowed | Should -BeTrue
    }

    It 'refuses a start over staged audio with no batch, naming it' {
        New-Item -ItemType Directory -Path (Join-Path $script:cfg.PnInputDir 'Lost\Album') -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $script:cfg.PnInputDir 'Lost\Album\01.flac') -Value 'x'
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } { param($c) Test-PnStartAllowed -Config $c }
        $r.Allowed | Should -BeFalse
        $r.Message | Should -Match 'belong to no batch'
    }

    It 'refuses a start over a lost manifest, pointing at adopt' {
        Set-Content -LiteralPath (Join-Path $script:cfg.PnInputDir '.pn-batch.json') -Value '{ "BatchId": "LOST", "Phase": "staged", "Albums": [] }'
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } { param($c) Test-PnStartAllowed -Config $c }
        $r.Allowed | Should -BeFalse
        $r.Key     | Should -Be 'manifest-missing:LOST'
        $r.Message | Should -Match 'adopt'
    }
}

Describe 'status shows the safety stop' {
    It 'carries the key, since when, and the message' {
        $root = Join-Path $TestDrive 'status-safety'
        $p = Join-Path $TestDrive 'cfg-status-safety.psd1'
        @"
@{
    Root = '$root'; DownloadSession = 'x'; CompletedPath = '/completed'; MusicDownloadPath = '/music_download'
    PnExePath = 'C:\nope.exe'; PnInputDir = '$(Join-Path $root 'in')'; PnOutputDir = '$(Join-Path $root 'out')'
    NtfyUrl = 'http://127.0.0.1:9/x'; DiskBrakeGB = 0
}
"@ | Set-Content -Path $p -Encoding UTF8
        InModuleScope PnPipeline -Parameters @{ p = $p } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            $null = Set-PnSafetyStop -Config $c -Key 'brake:C:' -Message 'C: is low'
        }
        $s = Invoke-PnCommand -ConfigPath $p -Command status
        $s.SafetyKey     | Should -Be 'brake:C:'
        $s.SafetyMessage | Should -Be 'C: is low'
        $s.SafetySince   | Should -Match '^\d{4}-\d{2}-\d{2}T'
    }
}
