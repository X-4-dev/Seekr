BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'PnPipeline state' {
    BeforeEach {
        # TestDrive is per-Describe, so clear rather than merely create: these tests
        # must not inherit counters written by the ones before them.
        $script:cfg = @{
            StateDir             = (Join-Path $TestDrive 'state')
            MaxTransientAttempts = 3
        }
        if (Test-Path $script:cfg.StateDir) { Remove-Item $script:cfg.StateDir -Recurse -Force }
        New-Item -ItemType Directory -Path $script:cfg.StateDir -Force | Out-Null
    }

    It 'reports disabled when the flag file is absent' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); Get-PnEnabled -Config $c
        }
        $r | Should -BeFalse
    }

    It 'round-trips enable and disable' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Set-PnEnabled -Config $c -Enabled $true
            $on = Get-PnEnabled -Config $c
            Set-PnEnabled -Config $c -Enabled $false
            $off = Get-PnEnabled -Config $c
            @($on, $off)
        }
        $r[0] | Should -BeTrue
        $r[1] | Should -BeFalse
    }

    It 'counts attempts per key per phase independently' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Add-PnAttempt -Config $c -Key 'A\B' -Phase 'pull' | Out-Null
            Add-PnAttempt -Config $c -Key 'A\B' -Phase 'pull' | Out-Null
            Add-PnAttempt -Config $c -Key 'A\B' -Phase 'ship' | Out-Null
            @(
                (Get-PnAttempt -Config $c -Key 'A\B' -Phase 'pull'),
                (Get-PnAttempt -Config $c -Key 'A\B' -Phase 'ship'),
                (Get-PnAttempt -Config $c -Key 'C\D' -Phase 'pull')
            )
        }
        $r[0] | Should -Be 2
        $r[1] | Should -Be 1
        $r[2] | Should -Be 0
    }

    It 'reports the cap as exceeded only at the configured limit' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            1..2 | ForEach-Object { Add-PnAttempt -Config $c -Key 'A' -Phase 'pull' | Out-Null }
            $before = Test-PnAttemptExceeded -Config $c -Key 'A' -Phase 'pull'
            Add-PnAttempt -Config $c -Key 'A' -Phase 'pull' | Out-Null
            $after = Test-PnAttemptExceeded -Config $c -Key 'A' -Phase 'pull'
            @($before, $after)
        }
        $r[0] | Should -BeFalse
        $r[1] | Should -BeTrue
    }

    It 'clears all counters for one key' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Add-PnAttempt -Config $c -Key 'A\B' -Phase 'pull' | Out-Null
            Clear-PnAttempt -Config $c -Key 'A\B'
            Get-PnAttempt -Config $c -Key 'A\B' -Phase 'pull'
        }
        $r | Should -Be 0
    }

    It 'keeps two keys that flatten to the same characters apart' {
        # 'A\B' and 'A/B' both flatten to attempts-A_B; distinct keys must not collide
        # into one counter file, or one album's cap would silently cap another.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Add-PnAttempt -Config $c -Key 'Artist A\Album' -Phase 'pull' | Out-Null
            Get-PnAttempt -Config $c -Key 'Artist B\Album' -Phase 'pull'
        }
        $r | Should -Be 0
    }

    It 'counts a key holding a typographic apostrophe, which PowerShell reads as a quote' {
        # MEASURED 2026-09-25 on both PN boxes: 'Al<U+2019>Tarba & Senbe<U+EF>\Rogue
        # M<U+F8>nsters' and 'mc chris\Life<U+2019>s a Bitch...' were quarantined ~13 times
        # each, every 4.5 minutes, against MaxQuarantineAttempts = 2. The tokenizer treats
        # U+2018..U+201B as single quotes, so a ' '-quoted value escaped for the ASCII quote
        # alone ended early, the counter file failed to parse, and every read came back 0.
        # Built from [char] so this file stays ASCII under 5.1.
        $key = "quarantine|Al$([char]0x2019)Tarba $([char]0x2018)x$([char]0x201A)y$([char]0x201B) O'Neil\Album"
        $why = "expected 14, found 12 in Life$([char]0x2019)s"
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; k = $key; w = $why } {
            param($c, $k, $w)
            Add-PnAttempt -Config $c -Key $k -Phase 'quarantine' -Release 't14b1' -Reason $w | Out-Null
            $n = Add-PnAttempt -Config $c -Key $k -Phase 'quarantine' -Release 't14b1' -Reason $w
            @($n,
              (Get-PnAttempt -Config $c -Key $k -Phase 'quarantine' -Release 't14b1'),
              (Get-PnAttemptReason -Config $c -Key $k -Release 't14b1'),
              [string](Get-PnAttemptTable -Config $c -Key $k)['Key'])
        }
        $r[0] | Should -Be 2
        $r[1] | Should -Be 2
        $r[2] | Should -BeExactly $why
        $r[3] | Should -BeExactly $key
    }
}
