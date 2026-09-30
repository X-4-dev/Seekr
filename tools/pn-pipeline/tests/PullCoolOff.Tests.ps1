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

    It 'still holds a cooling counter whose value has a line break (the text reader refuses it)' {
        # Save-PnAttemptTable does not escape a line break, so the fast one-line reader
        # returns $null for this valid file. Skipped, the album stopped cooling off.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $k = Get-PnPullAttemptKey -Source 'stack1' -RelPath 'A\B'
            $null = Add-PnAttempt -Config $c -Key $k -Phase 'pull' -Release 't2b200' -Reason "first line`nsecond line"
            $null = Set-PnPullGiveUp -Config $c -Key $k -Release 't2b200'
            $file = @(Get-ChildItem -LiteralPath $c.StateDir -Filter 'attempts-*.psd1')[0].FullName
            $idx = Get-PnPullCoolOffIndex -Config $c
            [PSCustomObject]@{
                FastReader = (ConvertFrom-PnAttemptText -Text ([IO.File]::ReadAllText($file)))
                Cooling    = (Test-PnPullCoolingOff -Index $idx -Source 'stack1' -RelPath 'A\B' -TrackCount 2 -Bytes 200)
            }
        }
        $r.FastReader | Should -BeNullOrEmpty -Because 'this is the case being tested: the fast reader cannot read it'
        $r.Cooling | Should -BeTrue
    }
}

Describe 'The stale-counter sweep and the ladder' {
    It 'keeps a give-up counter that is still cooling off past the sweep''s usual window' {
        $r = InModuleScope PnPipeline -Parameters @{ d = (Join-Path $TestDrive 'sw') } {
            param($d)
            New-Item -ItemType Directory -Path $d -Force | Out-Null
            # 14-day window from StackFailedRetentionDays 7; a 30-day last step outlives it.
            $c = @{ StateDir = $d; StackFailedRetentionDays = 7; PullCoolOffHours = @(1, 720) }
            $k = Get-PnPullAttemptKey -Source 'stack1' -RelPath 'A\B'
            $null = Set-PnPullGiveUp -Config $c -Key $k -Release 't2b200' -Now (Get-Date).AddDays(-20)
            $null = Set-PnPullGiveUp -Config $c -Key $k -Release 't2b200' -Now (Get-Date).AddDays(-20)
            (Get-Item (Get-PnAttemptPath -Config $c -Key $k)).LastWriteTime = (Get-Date).AddDays(-20)
            $s = Invoke-PnStaleAttemptSweep -Config $c
            [PSCustomObject]@{ Removed = $s.Removed; Cooling = (Get-PnPullCoolOffIndex -Config $c).Count }
        }
        $r.Removed | Should -Be 0
        $r.Cooling | Should -Be 1 -Because 'its NotBefore is 10 days away still'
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

Describe 'Selection skips cooling albums, through the index' {
    BeforeAll { . "$PSScriptRoot\ClaimTestHelpers.ps1" }
    BeforeEach {
        $script:root = Join-Path $TestDrive ('sel' + [guid]::NewGuid().ToString('n').Substring(0, 6))
        $stack = Join-Path $script:root 'stack1'
        $script:cfg = @{
            Root = $script:root; BatchesDir = (Join-Path $script:root 'batches'); FailedDir = (Join-Path $script:root 'failed')
            StateDir = (Join-Path $script:root 'state'); LogDir = (Join-Path $script:root 'logs')
            PnInputDir = (Join-Path $script:root 'in'); PnOutputDir = (Join-Path $script:root 'out')
            NtfyUrl = ''; BatchTargetTracks = 500; BatchMaxGB = 60; DiskMarginGB = 0; MaxTransientAttempts = 3
            CleanEmptySourceDirs = $true; MaxAlbumDisambiguation = 20; PipelineName = 'pnA'; ClaimReleaseMinutes = 30
            PullChunkGB = 10; StackFailedRetentionDays = 7; PullCoolOffHours = @(1, 6, 24)
            Sources = @(@{ Name = 'stack1'; CompletedPath = $stack; LocalCompletedRoot = $stack })
        }
        foreach ($d in @($script:cfg.BatchesDir, $script:cfg.FailedDir, $script:cfg.StateDir, $script:cfg.LogDir, $script:cfg.PnInputDir, $script:cfg.PnOutputDir)) {
            New-Item -ItemType Directory -Path $d -Force | Out-Null
        }
        foreach ($a in 'Cool', 'Past', 'Legacy', 'Fresh') { New-PnTestAlbum -Path (Join-Path $stack "$a\Album") }
    }

    It 'leaves out only the album still cooling, on the <Route> route, with no per-album file probe' -ForEach @(
        @{ Route = 'inventory' }, @{ Route = 'walk' }
    ) {
        $paths = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; route = $Route } {
            param($c, $route)
            # New-PnTestAlbum writes two 100-byte tracks.
            $rel = Get-PnAlbumRelease -TrackCount 2 -Bytes 200
            $null = Set-PnPullGiveUp -Config $c -Key (Get-PnPullAttemptKey -Source 'stack1' -RelPath 'Cool\Album') -Release $rel
            $null = Set-PnPullGiveUp -Config $c -Key (Get-PnPullAttemptKey -Source 'stack1' -RelPath 'Past\Album') -Release $rel -Now (Get-Date).AddHours(-2)
            $lk = Get-PnPullAttemptKey -Source 'stack1' -RelPath 'Legacy\Album'
            Save-PnAttemptTable -Config $c -Key $lk -Table @{ pull = 9; Release = $rel; Key = $lk }
            Mock Test-PnAttemptExceeded { throw 'selection must not probe counters album by album' }
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                # The Local seam has NO TryGetSourceInventory, so it always walks. The
                # inventory route needs one, in the shape ConvertFrom-PnFindAggregate returns.
                if ($route -eq 'inventory') {
                    $set.Source('stack1') | Add-Member ScriptMethod TryGetSourceInventory {
                        [PSCustomObject]@{ Unparsed = 0; Files = 8; Albums = @(foreach ($n in 'Cool', 'Past', 'Legacy', 'Fresh') {
                            [PSCustomObject]@{ RelPath = "$n\Album"; TrackCount = 2; Bytes = [long]200; LastWriteTime = (Get-Date).AddDays(-1) } }) }
                    } -Force
                }
                $sel = Get-PnBatchSelection -Config $c -TransferSet $set
                [PSCustomObject]@{
                    Route = [string]$sel.Source
                    Paths = @($sel.Units | ForEach-Object { @($_.Albums) } | ForEach-Object { [string]$_.RelPath } | Sort-Object) }
            } finally { $set.Dispose() }
        }
        $paths.Route | Should -Be $Route -Because 'each case must exercise the route it names'
        $paths.Paths | Should -Be @('Fresh\Album', 'Legacy\Album', 'Past\Album')
    }

    It 'logs a cooloff line when a source''s skipped count changes, and not on every poll' {
        $lines = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $script:PnCoolOffLogged = @{}
            $rel = Get-PnAlbumRelease -TrackCount 2 -Bytes 200
            $null = Set-PnPullGiveUp -Config $c -Key (Get-PnPullAttemptKey -Source 'stack1' -RelPath 'Cool\Album') -Release $rel
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                foreach ($i in 1..3) { $null = Get-PnBatchSelection -Config $c -TransferSet $set }   # three idle polls
                $null = Set-PnPullGiveUp -Config $c -Key (Get-PnPullAttemptKey -Source 'stack1' -RelPath 'Fresh\Album') -Release $rel
                $null = Get-PnBatchSelection -Config $c -TransferSet $set                            # the count changes
            } finally { $set.Dispose() }
            @(Get-PnDecisionLine -Config $c -Event 'cooloff')
        }
        $lines.Count | Should -Be 2 -Because 'once when 1 album was skipped, once when it became 2'
        $lines[0].Message | Should -Match "^skipped 1 album\(s\) on 'stack1' that are cooling off; cause: .+; next: the first of them is selectable again at .+; pn-pipeline.ps1 retry -Source 'stack1' clears them all$"
        $lines[1].Message | Should -Match '^skipped 2 album'
    }

    It 'dates the cooloff line from the albums it skipped, not from any other cool-off in the index' {
        # 'Gone' cools off sooner but is no longer on the stack; the line used to report its
        # time, the earliest in the whole index, as when a skipped album came back.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $script:PnCoolOffLogged = @{}
            $rel = Get-PnAlbumRelease -TrackCount 2 -Bytes 200
            $g = Set-PnPullGiveUp -Config $c -Key (Get-PnPullAttemptKey -Source 'stack1' -RelPath 'Cool\Album') -Release $rel
            $null = Set-PnPullGiveUp -Config $c -Key (Get-PnPullAttemptKey -Source 'stack1' -RelPath 'Gone\Album') -Release $rel -Now (Get-Date).AddMinutes(-40)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try { $null = Get-PnBatchSelection -Config $c -TransferSet $set } finally { $set.Dispose() }
            [PSCustomObject]@{ Lines = @(Get-PnDecisionLine -Config $c -Event 'cooloff'); Expected = $g.NotBeforeUtc.ToLocalTime().ToString('yyyy-MM-dd HH:mm') }
        }
        $r.Lines.Count | Should -Be 1
        $r.Lines[0].Message | Should -Match "^skipped 1 album\(s\) on 'stack1' that are cooling off; .+ selectable again at $([regex]::Escape($r.Expected));"
    }

    It 'names retry -Album, not retry -Source, for a source retry -Source refuses' {
        $msg = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $script:PnCoolOffLogged = @{}
            Write-PnCoolOffSummary -Config $c -Source 'retry' -Skipped 1 -NextUtc ([datetime]::UtcNow.AddHours(1))
            @(Get-PnDecisionLine -Config $c -Event 'cooloff')[0].Message
        }
        $msg | Should -Match 'retry -Album <path> clears one$'
    }
}

Describe 'The cool-off index stays cheap (spec F)' {
    <#
        MEASURED 2026-09-30 through Import-PowerShellDataFile: ~2 ms per counter file (10:
        27 ms, 60: 123 ms, 300: 604 ms), and it was built once PER SOURCE per poll. The
        counter files are written by Save-PnAttemptTable in one fixed shape, so they are
        read as text, and the index is built once per selection.
    #>
    BeforeEach {
        $script:cfg = @{ StateDir = (Join-Path $TestDrive ('f' + [guid]::NewGuid().ToString('n').Substring(0, 6))); PullCoolOffHours = @(1, 6, 24) }
        New-Item -ItemType Directory -Path $script:cfg.StateDir -Force | Out-Null
    }

    It 'reads the counter files as text, never through the PowerShell parser' {
        $n = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            foreach ($i in 1..3) { $null = Set-PnPullGiveUp -Config $c -Key "pull|stack1|A$i\Album" -Release 't2b200' }
            Mock Import-PowerShellDataFile { throw 'the index must not parse counter files as PowerShell' }
            (Get-PnPullCoolOffIndex -Config $c).Count
        }
        $n | Should -Be 3
    }

    It 'reads back a key holding an apostrophe and a typographic quote exactly' {
        # U+2019 closes a '...' string for the tokenizer, so Save-PnAttemptTable escapes it
        # by doubling, like the ASCII quote (2026-09-25). The text reader must undo both.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $rel = 'O''Brien\Al' + [char]0x2019 + 'Tarba'
            $null = Set-PnPullGiveUp -Config $c -Key (Get-PnPullAttemptKey -Source 'stack1' -RelPath $rel) -Release 't2b200'
            $idx = Get-PnPullCoolOffIndex -Config $c
            Test-PnPullCoolingOff -Index $idx -Source 'stack1' -RelPath $rel -TrackCount 2 -Bytes 200
        }
        $r | Should -BeTrue
    }

    It 'skips a torn counter file instead of failing the selection' {
        $n = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $null = Set-PnPullGiveUp -Config $c -Key 'pull|stack1|Good\Album' -Release 't2b200'
            [IO.File]::WriteAllText((Join-Path $c.StateDir 'attempts-pull_stack1_Torn-00000000.psd1'), "@{`n    Key = 'pull|stack1|Torn`n")
            (Get-PnPullCoolOffIndex -Config $c).Count
        }
        $n | Should -Be 1
    }

    It 'is built once per selection, not once per source' {
        $calls = InModuleScope PnPipeline -Parameters @{ d = (Join-Path $TestDrive 'once') } {
            param($d)
            . "$PSScriptRoot\ClaimTestHelpers.ps1"
            $s1 = Join-Path $d 's1'; $s2 = Join-Path $d 's2'; $s3 = Join-Path $d 's3'
            foreach ($s in $s1, $s2, $s3) { New-PnTestAlbum -Path (Join-Path $s 'A\Album') }
            $c = @{ StateDir = (Join-Path $d 'state'); LogDir = (Join-Path $d 'logs'); BatchTargetTracks = 500; BatchMaxGB = 60
                    MaxTransientAttempts = 3; PullCoolOffHours = @(1, 6, 24)
                    Sources = @(@{ Name = 's1'; CompletedPath = $s1; LocalCompletedRoot = $s1 },
                                @{ Name = 's2'; CompletedPath = $s2; LocalCompletedRoot = $s2 },
                                @{ Name = 's3'; CompletedPath = $s3; LocalCompletedRoot = $s3 }) }
            New-Item -ItemType Directory -Path $c.StateDir, $c.LogDir -Force | Out-Null
            $script:indexBuilds = 0
            Mock Get-PnPullCoolOffIndex { $script:indexBuilds++; @{} }
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try { $null = Get-PnBatchSelection -Config $c -TransferSet $set } finally { $set.Dispose() }
            $script:indexBuilds
        }
        $calls | Should -Be 1
    }
}
