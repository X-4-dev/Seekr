<#
    Album retry counters are keyed by `Artist\Album`, and that is not a unique key.

    Soularr can file two different releases under one name (2026-08-27:
    `Alex M.O.R.P.H_\Phoenix Flying` at 44,447,121 bytes and again at 27,531,807). The
    counter file that release A filled up is then read as release B's, and B inherits a
    budget it never spent.

    THE SHARP END IS ASSEMBLE, not the retry. `Test-PnAttemptExceeded` on the pull counter
    is what excludes an album from every future batch -- so an exhausted counter left by a
    release that is long gone makes the pipeline SILENTLY IGNORE a completely different
    album, for ever, with nothing in the log to say why.

    The fix records WHICH RELEASE the counts belong to, inside the counter file. Counts
    for a different release read as zero. The file layout is unchanged, so `retry -Album`
    -- which names a path and knows nothing about releases -- keeps working untouched.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'The counter file can hold a release fingerprint' {
    BeforeEach {
        $script:cfg = @{ StateDir = (Join-Path $TestDrive ('s' + [guid]::NewGuid().ToString('n'))) }
        New-Item -ItemType Directory -Path $script:cfg.StateDir -Force | Out-Null
    }

    It 'round-trips a string value, not just integers' {
        # Save-PnAttemptTable cast every value with [int], so a fingerprint would have
        # been written as 0 and every release would have looked identical.
        $back = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Save-PnAttemptTable -Config $c -Key 'A\B' -Table @{ Release = 't4b900'; pull = 2 }
            Get-PnAttemptTable -Config $c -Key 'A\B'
        }
        $back.Release | Should -Be 't4b900'
        [int]$back.pull | Should -Be 2
    }

    It 'survives a fingerprint containing a quote' {
        $back = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Save-PnAttemptTable -Config $c -Key 'A\B' -Table @{ Release = "it's"; pull = 1 }
            Get-PnAttemptTable -Config $c -Key 'A\B'
        }
        $back.Release | Should -Be "it's"
    }
}

Describe 'Attempts belong to a release, not to a path' {
    BeforeEach {
        $script:cfg = @{ StateDir = (Join-Path $TestDrive ('r' + [guid]::NewGuid().ToString('n')))
                         MaxTransientAttempts = 3 }
        New-Item -ItemType Directory -Path $script:cfg.StateDir -Force | Out-Null
    }

    It 'accumulates across passes for the SAME release' {
        $n = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $rel = Get-PnAlbumRelease -TrackCount 4 -Bytes 900
            Add-PnAttempt -Config $c -Key 'A\B' -Phase 'pull' -Release $rel | Out-Null
            Add-PnAttempt -Config $c -Key 'A\B' -Phase 'pull' -Release $rel | Out-Null
            Get-PnAttempt -Config $c -Key 'A\B' -Phase 'pull' -Release $rel
        }
        $n | Should -Be 2
    }

    It 'reads ZERO for a different release at the same path' {
        $n = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $old = Get-PnAlbumRelease -TrackCount 4 -Bytes 900
            $new = Get-PnAlbumRelease -TrackCount 8 -Bytes 1700
            Add-PnAttempt -Config $c -Key 'A\B' -Phase 'pull' -Release $old | Out-Null
            Add-PnAttempt -Config $c -Key 'A\B' -Phase 'pull' -Release $old | Out-Null
            Add-PnAttempt -Config $c -Key 'A\B' -Phase 'pull' -Release $old | Out-Null
            Get-PnAttempt -Config $c -Key 'A\B' -Phase 'pull' -Release $new
        }
        $n | Should -Be 0
    }

    It 'starts a new release at attempt 1, not at the old release total' {
        $n = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $old = Get-PnAlbumRelease -TrackCount 4 -Bytes 900
            $new = Get-PnAlbumRelease -TrackCount 8 -Bytes 1700
            foreach ($i in 1..3) { Add-PnAttempt -Config $c -Key 'A\B' -Phase 'pull' -Release $old | Out-Null }
            Add-PnAttempt -Config $c -Key 'A\B' -Phase 'pull' -Release $new
        }
        $n | Should -Be 1
    }

    It 'does not report a different release as exceeded' {
        $out = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $old = Get-PnAlbumRelease -TrackCount 4 -Bytes 900
            $new = Get-PnAlbumRelease -TrackCount 8 -Bytes 1700
            foreach ($i in 1..3) { Add-PnAttempt -Config $c -Key 'A\B' -Phase 'pull' -Release $old | Out-Null }
            [PSCustomObject]@{
                Old = (Test-PnAttemptExceeded -Config $c -Key 'A\B' -Phase 'pull' -Release $old)
                New = (Test-PnAttemptExceeded -Config $c -Key 'A\B' -Phase 'pull' -Release $new)
            }
        }
        $out.Old | Should -BeTrue  -Because 'the release that actually failed is still capped'
        $out.New | Should -BeFalse -Because 'a different album must not inherit that cap'
    }

    It 'a counter written before this change reads as belonging to no release' {
        # Upgrade behaviour, stated explicitly: existing counters carry no fingerprint, so
        # they reset once. That clears exactly the stale ones this bug created.
        $n = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Save-PnAttemptTable -Config $c -Key 'A\B' -Table @{ pull = 3 }
            Get-PnAttempt -Config $c -Key 'A\B' -Phase 'pull' -Release (Get-PnAlbumRelease -TrackCount 4 -Bytes 900)
        }
        $n | Should -Be 0
    }

    It 'still answers the release-agnostic way when no release is given' {
        # Ship counts against a BATCH id and faults against a phase; neither has a release
        # and neither may be disturbed by this.
        $n = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Add-PnAttempt -Config $c -Key '2026-01-01T0000' -Phase 'ship' | Out-Null
            Add-PnAttempt -Config $c -Key '2026-01-01T0000' -Phase 'ship' | Out-Null
            Get-PnAttempt -Config $c -Key '2026-01-01T0000' -Phase 'ship'
        }
        $n | Should -Be 2
    }

    It 'retry -Album still clears the file whatever release wrote it' {
        $n = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $rel = Get-PnAlbumRelease -TrackCount 4 -Bytes 900
            foreach ($i in 1..3) { Add-PnAttempt -Config $c -Key 'A\B' -Phase 'pull' -Release $rel | Out-Null }
            Clear-PnAttempt -Config $c -Key 'A\B'
            Get-PnAttempt -Config $c -Key 'A\B' -Phase 'pull' -Release $rel
        }
        $n | Should -Be 0
    }
}

Describe 'Assemble stops ignoring an album that merely shares a name' {
    BeforeEach {
        $script:root      = Join-Path $TestDrive ('asm' + [guid]::NewGuid().ToString('n').Substring(0, 6))
        $script:completed = Join-Path $script:root 'completed'
        $script:cfg = @{
            Root = $script:root
            BatchesDir = (Join-Path $script:root 'batches'); FailedDir = (Join-Path $script:root 'failed')
            StateDir = (Join-Path $script:root 'state');     LogDir    = (Join-Path $script:root 'logs')
            PnInputDir = (Join-Path $script:root '2process'); PnOutputDir = (Join-Path $script:root 'processed')
            LocalCompletedRoot = $script:completed
            LocalMusicDownloadRoot = (Join-Path $script:root 'music_download')
            BatchTargetTracks = 500; BatchMaxGB = 60; MaxTransientAttempts = 3
            DiskMarginGB = 0; StallTimeoutSeconds = 5; PnBatchCeilingHours = 1
            LogRetentionDays = 30; SummaryTime = '08:00'; NtfyUrl = 'http://127.0.0.1:9/x'
            CleanEmptySourceDirs = $true
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir','LocalCompletedRoot','LocalMusicDownloadRoot')) {
            New-Item -ItemType Directory -Path $script:cfg[$k] -Force | Out-Null
        }
    }

    It 'picks up a DIFFERENT release at a path whose predecessor was given up on' {
        # The real cost of the old key. A path excluded by an exhausted counter was
        # excluded for ever, and nothing in the log ever named it again.
        $rel = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }

            # Release A: 1 track, and the pipeline gave up pulling it.
            $dir = Join-Path $c.LocalCompletedRoot 'Artist\Album'
            New-Item -ItemType Directory -Path $dir -Force | Out-Null
            'a' | Set-Content (Join-Path $dir '01.flac') -NoNewline
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $a = @($t.ListAlbums() | Where-Object { $_.RelPath -eq 'Artist\Album' })[0]
            $relA = Get-PnAlbumRelease -TrackCount $a.TrackCount -Bytes $a.Bytes
            # Given up on and cooling off (2.51.0): the cool-off must not hide release B.
            $null = Set-PnPullGiveUp -Config $c -Key 'Artist\Album' -Release $relA

            # Release B arrives at the same path: three tracks, quite different bytes.
            Remove-Item -LiteralPath $dir -Recurse -Force
            New-Item -ItemType Directory -Path $dir -Force | Out-Null
            foreach ($n in 1..3) {
                Set-Content -LiteralPath (Join-Path $dir ("0{0}.flac" -f $n)) -Value ('x' * 500) -NoNewline
            }

            $res = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            if (-not $res.Success) { return "ASSEMBLE-FAILED: $($res.Message)" }
            return (@($res.Manifest.Albums | ForEach-Object { $_.RelPath }) -join ',')
        }

        $rel | Should -Be 'Artist\Album'
    }

    It 'still refuses the SAME release it gave up on' {
        # The guard this counter exists for must survive the fix.
        $out = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }

            $dir = Join-Path $c.LocalCompletedRoot 'Artist\Album'
            New-Item -ItemType Directory -Path $dir -Force | Out-Null
            'a' | Set-Content (Join-Path $dir '01.flac') -NoNewline

            $t = New-PnTransfer -Config $c -Kind 'Local'
            $a = @($t.ListAlbums() | Where-Object { $_.RelPath -eq 'Artist\Album' })[0]
            $rel = Get-PnAlbumRelease -TrackCount $a.TrackCount -Bytes $a.Bytes
            # A give-up (2.51.0): the cool-off, not a spent count, is what refuses it now.
            $null = Set-PnPullGiveUp -Config $c -Key 'Artist\Album' -Release $rel

            $res = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            return [PSCustomObject]@{ Success = $res.Success; Outcome = $res.Outcome }
        }

        # Nothing left to assemble, so the phase reports idle rather than a batch.
        $out.Success | Should -BeFalse
        $out.Outcome | Should -Be 'idle'
    }
}
