BeforeAll {
    . "$PSScriptRoot\ClaimTestHelpers.ps1"
}

Describe 'Test-PnGitBashPath only accepts Git Bash' {
    <#
        Get-PnTestBash, and Watch-PnMutationRun.ps1's guard through it, decide from this
        whether the 60 shell-backed tests run. Any bash.exe on PATH used to pass, and on a
        box with WSL that is C:\Windows\System32\bash.exe -- not Git Bash.
    #>
    BeforeEach {
        $script:root = Join-Path $TestDrive ([guid]::NewGuid().ToString('N'))
        function New-FakeFile([string]$Rel) {
            $p = Join-Path $script:root $Rel
            New-Item -ItemType Directory -Path (Split-Path -Parent $p) -Force | Out-Null
            Set-Content -LiteralPath $p -Value '' -NoNewline
            $p
        }
    }

    It 'accepts <root>\bin\bash.exe in a Git for Windows tree' {
        $null = New-FakeFile 'Git\cmd\git.exe'
        Test-PnGitBashPath -Path (New-FakeFile 'Git\bin\bash.exe') | Should -BeTrue
    }

    It 'accepts <root>\usr\bin\bash.exe in a Git for Windows tree' {
        $null = New-FakeFile 'Git\cmd\git.exe'
        Test-PnGitBashPath -Path (New-FakeFile 'Git\usr\bin\bash.exe') | Should -BeTrue
    }

    It 'rejects WSL''s launcher in System32' {
        Test-PnGitBashPath -Path (New-FakeFile 'Windows\System32\bash.exe') | Should -BeFalse
    }

    It 'rejects a bin\bash.exe with no Git beside it (MSYS2, Cygwin, a stray copy)' {
        Test-PnGitBashPath -Path (New-FakeFile 'msys64\usr\bin\bash.exe') | Should -BeFalse
    }

    It 'rejects a path that does not exist, and an empty one' {
        $null = New-FakeFile 'Git\cmd\git.exe'
        Test-PnGitBashPath -Path (Join-Path $script:root 'Git\bin\bash.exe') | Should -BeFalse
        Test-PnGitBashPath -Path '' | Should -BeFalse
    }
}
