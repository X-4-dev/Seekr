<#
    The cool-off ladder (spec D) and the selection index (spec F). A give-up used to leave
    an exhausted counter that excluded the album for 14 days; now each give-up sets a
    NotBefore on the ladder and resets the batch count.
#>
BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Set-PnPullGiveUp walks the ladder' {
    BeforeEach {
        $script:cfg = @{ StateDir = (Join-Path $TestDrive ('s' + [guid]::NewGuid().ToString('n').Substring(0, 6))); PullCoolOffHours = @(1, 6, 24) }
        New-Item -ItemType Directory -Path $script:cfg.StateDir -Force | Out-Null
    }

    It 'give-ups 1-3 cool off 1h, 6h, 24h; the 4th is exhausted; the batch count resets each time' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $now = [datetime]'2026-09-30T12:00:00Z'
            $k = Get-PnPullAttemptKey -Source 'stack1' -RelPath 'A\B'
            $null = Add-PnAttempt -Config $c -Key $k -Phase 'pull' -Release 't2b200'
            $out = foreach ($i in 1..4) { Set-PnPullGiveUp -Config $c -Key $k -Release 't2b200' -Now $now }
            [PSCustomObject]@{ Out = @($out); Count = (Get-PnAttempt -Config $c -Key $k -Phase 'pull' -Release 't2b200') }
        }
        @($r.Out | ForEach-Object { $_.GiveUps })   | Should -Be @(1, 2, 3, 4)
        @($r.Out | ForEach-Object { $_.Hours })     | Should -Be @(1, 6, 24, 24)
        @($r.Out | ForEach-Object { $_.Exhausted }) | Should -Be @($false, $false, $false, $true)
        $r.Out[0].NotBeforeUtc | Should -Be ([datetime]'2026-09-30T13:00:00Z').ToUniversalTime()
        $r.Count | Should -Be 0 -Because 'the next batch gets its full MaxTransientAttempts again'
    }

    It 'falls back to 1, 6, 24 when the config does not say' {
        InModuleScope PnPipeline { @(Get-PnPullCoolOffLadder -Config @{}) } | Should -Be @(1, 6, 24)
    }

    It 'starts a different release at the same path from give-up 1' {
        $g = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $k = Get-PnPullAttemptKey -Source 'stack1' -RelPath 'A\B'
            $null = Set-PnPullGiveUp -Config $c -Key $k -Release 't2b200'
            Set-PnPullGiveUp -Config $c -Key $k -Release 't9b999'
        }
        $g.GiveUps | Should -Be 1
    }
}

Describe 'Get-PnPullCoolOffIndex and Test-PnPullCoolingOff' {
    BeforeEach {
        $script:cfg = @{ StateDir = (Join-Path $TestDrive ('i' + [guid]::NewGuid().ToString('n').Substring(0, 6))); PullCoolOffHours = @(1, 6, 24) }
        New-Item -ItemType Directory -Path $script:cfg.StateDir -Force | Out-Null
    }

    It 'holds a cooling album and answers for it by source, path and release' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $null = Set-PnPullGiveUp -Config $c -Key (Get-PnPullAttemptKey -Source 'stack1' -RelPath 'A\B') -Release 't2b200'
            $idx = Get-PnPullCoolOffIndex -Config $c
            [PSCustomObject]@{
                Count     = $idx.Count
                Cooling   = (Test-PnPullCoolingOff -Index $idx -Source 'stack1' -RelPath 'A\B' -TrackCount 2 -Bytes 200)
                OtherRel  = (Test-PnPullCoolingOff -Index $idx -Source 'stack1' -RelPath 'A\B' -TrackCount 3 -Bytes 200)
                OtherSrc  = (Test-PnPullCoolingOff -Index $idx -Source 'stack2' -RelPath 'A\B' -TrackCount 2 -Bytes 200)
                Case      = (Test-PnPullCoolingOff -Index $idx -Source 'stack1' -RelPath 'a\b' -TrackCount 2 -Bytes 200)
            }
        }
        $r.Count | Should -Be 1
        $r.Cooling | Should -BeTrue
        $r.OtherRel | Should -BeFalse -Because 'a different release at the same path is a different album'
        $r.OtherSrc | Should -BeFalse -Because 'cool-offs are per stack, like the counters'
        $r.Case | Should -BeTrue -Because 'Windows paths compare case-insensitively everywhere else in PN'
    }

    It 'leaves out a cool-off that has expired, a 2.50.x exhausted counter, and fault counters' {
        $n = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $null = Set-PnPullGiveUp -Config $c -Key (Get-PnPullAttemptKey -Source 'stack1' -RelPath 'Old\A') -Release 't1b1' -Now (Get-Date).AddHours(-2)
            Save-PnAttemptTable -Config $c -Key (Get-PnPullAttemptKey -Source 'stack1' -RelPath 'Legacy\A') `
                -Table @{ pull = 9; Release = 't1b1'; Key = (Get-PnPullAttemptKey -Source 'stack1' -RelPath 'Legacy\A') }
            Save-PnAttemptTable -Config $c -Key 'B1|pull' -Table @{ fault = 3 } -Kind 'fault'
            (Get-PnPullCoolOffIndex -Config $c).Count
        }
        $n | Should -Be 0
    }

    It 'is empty, and cheap, with no state directory' {
        InModuleScope PnPipeline { (Get-PnPullCoolOffIndex -Config @{ StateDir = 'Z:\nope\state' }).Count } | Should -Be 0
    }
}

Describe 'Clear-PnSourcePullAttempt' {
    It 'removes every pull counter of one stack and nothing else' {
        $r = InModuleScope PnPipeline -Parameters @{ d = (Join-Path $TestDrive 'clr') } {
            param($d)
            $c = @{ StateDir = $d }
            New-Item -ItemType Directory -Path $d -Force | Out-Null
            foreach ($p in 'A\One', 'A\Two') { $null = Set-PnPullGiveUp -Config $c -Key (Get-PnPullAttemptKey -Source 'ovf-1' -RelPath $p) -Release 't1b1' }
            $null = Set-PnPullGiveUp -Config $c -Key (Get-PnPullAttemptKey -Source 'stack2' -RelPath 'A\One') -Release 't1b1'
            $n = Clear-PnSourcePullAttempt -Config $c -Source 'ovf-1'
            [PSCustomObject]@{ Removed = $n; Left = @(Get-ChildItem -LiteralPath $d -Filter 'attempts-*.psd1').Count }
        }
        $r.Removed | Should -Be 2
        $r.Left | Should -Be 1
    }
}
