<#
    A pipeline's claim directory on every stack is named after it, and a second box
    answering to the same name would read the first box's live claims as its own. The
    name is validated; the TOKEN is what turns a collision into a refusal.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-IdentityConfigFile {
        param([string]$Dir, [hashtable]$Extra = @{})
        $lines = @(
            "    Root              = '$Dir\root'"
            "    DownloadSession   = 'x'"
            "    CompletedPath     = '/completed'"
            "    MusicDownloadPath = '/music_download'"
            "    PnExePath         = 'C:\Windows\System32\notepad.exe'"
            "    PnInputDir        = '$Dir\in'"
            "    PnOutputDir       = '$Dir\out'"
            "    NtfyUrl           = 'http://127.0.0.1:9/x'"
        )
        foreach ($k in $Extra.Keys) { $lines += "    $k = $($Extra[$k])" }
        $path = Join-Path $Dir 'config.psd1'
        (@('@{') + $lines + @('}')) -join "`r`n" | Set-Content -LiteralPath $path -Encoding UTF8
        return $path
    }
}

Describe 'Get-PnPipelineNameProblem' {
    It 'accepts a computer name and the documented character set' {
        InModuleScope PnPipeline {
            @('WIN-21GIN19L4E0', 'pn2', 'box.a_b-c') | ForEach-Object { Get-PnPipelineNameProblem -Name $_ }
        } | ForEach-Object { $_ | Should -BeNullOrEmpty }
    }

    It 'refuses empty, leading punctuation, spaces, + and slashes' {
        $r = InModuleScope PnPipeline {
            @('', ' ', '.hidden', '-x', 'a b', 'box+1', 'a/b', 'a\b', ('x' * 33)) |
                ForEach-Object { Get-PnPipelineNameProblem -Name $_ }
        }
        @($r | Where-Object { [string]::IsNullOrEmpty($_) }).Count | Should -Be 0
    }
}

Describe 'Get-PnPipelineIdentity' {
    BeforeEach {
        $script:state = Join-Path $TestDrive ('s' + [guid]::NewGuid().ToString('n'))
    }

    It 'defaults the name to the computer name' {
        $id = InModuleScope PnPipeline -Parameters @{ s = $script:state } {
            param($s) Get-PnPipelineIdentity -Config @{ StateDir = $s }
        }
        $id.Name | Should -Be $env:COMPUTERNAME
    }

    It 'creates a 32-hex token once and returns the same one afterwards' {
        $ids = InModuleScope PnPipeline -Parameters @{ s = $script:state } {
            param($s)
            @((Get-PnPipelineIdentity -Config @{ StateDir = $s; PipelineName = 'pnA' }),
              (Get-PnPipelineIdentity -Config @{ StateDir = $s; PipelineName = 'pnA' }))
        }
        $ids[0].Token | Should -Match '^[0-9a-f]{32}$'
        $ids[1].Token | Should -Be $ids[0].Token
    }

    It 'replaces a corrupt token file rather than composing garbage into a command' {
        New-Item -ItemType Directory -Path $script:state -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $script:state 'pipeline-token') -Value "'; rm -rf /" -NoNewline
        $id = InModuleScope PnPipeline -Parameters @{ s = $script:state } {
            param($s) Get-PnPipelineIdentity -Config @{ StateDir = $s; PipelineName = 'pnA' }
        }
        $id.Token | Should -Match '^[0-9a-f]{32}$'
    }

    It 'throws on an invalid configured name' {
        {
            InModuleScope PnPipeline -Parameters @{ s = $script:state } {
                param($s) Get-PnPipelineIdentity -Config @{ StateDir = $s; PipelineName = 'a b' }
            }
        } | Should -Throw '*cannot be used*'
    }
}

Describe 'Get-PnConfig claim keys' {
    BeforeEach {
        $script:dir = Join-Path $TestDrive ('c' + [guid]::NewGuid().ToString('n'))
        New-Item -ItemType Directory -Path $script:dir -Force | Out-Null
    }

    It 'supplies every claim default' {
        $p = New-IdentityConfigFile -Dir $script:dir
        $c = InModuleScope PnPipeline -Parameters @{ p = $p } { param($p) Get-PnConfig -Path $p }
        $c.PipelineName             | Should -Be $env:COMPUTERNAME
        $c.ClaimReleaseMinutes      | Should -Be 30
        $c.PullChunkGB              | Should -Be 10
        $c.StackFailedRetentionDays | Should -Be 7
    }

    It 'refuses an invalid PipelineName at load' {
        $p = New-IdentityConfigFile -Dir $script:dir -Extra @{ PipelineName = "'box+1'" }
        { InModuleScope PnPipeline -Parameters @{ p = $p } { param($p) Get-PnConfig -Path $p } } |
            Should -Throw '*cannot be used*'
    }

    It 'refuses a CompletedPath holding a glob character' {
        $p = New-IdentityConfigFile -Dir $script:dir
        (Get-Content -LiteralPath $p -Raw).Replace("'/completed'", "'/completed[1]'") |
            Set-Content -LiteralPath $p -Encoding UTF8
        { InModuleScope PnPipeline -Parameters @{ p = $p } { param($p) Get-PnConfig -Path $p } } |
            Should -Throw '*glob*'
    }

    It 'refuses a PullChunkGB that is not positive' {
        $p = New-IdentityConfigFile -Dir $script:dir -Extra @{ PullChunkGB = '0' }
        { InModuleScope PnPipeline -Parameters @{ p = $p } { param($p) Get-PnConfig -Path $p } } |
            Should -Throw '*PullChunkGB*'
    }
}
