<#
    A quarantine is a RECORD, not just two directories.

    failed/ grew without bound and nothing in it could ever recover. Every phase after
    Assemble is manifest-scoped, and Assemble built that manifest only from what the
    remote sources list -- so a Collect- or Ship-quarantined album, already deleted from
    /completed by Pull, was invisible to the whole pipeline. `retry -Album` restored bytes
    into PnInputDir that no phase would ever look at, printed "Restored ... for the next
    batch", and the next Housekeep deleted them. The old test in tests/Command.Tests.ps1
    asserted only that the files landed in the staging tree, which is why this stayed
    dormant.

    These tests pin the record: what is written, what it says, and how the budget counts.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-QConfig {
        param([int]$MaxQuarantineAttempts = 2)
        $root = Join-Path $TestDrive ('q' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $cfg = @{
            Root                  = $root
            BatchesDir            = (Join-Path $root 'batches')
            FailedDir             = (Join-Path $root 'failed')
            StateDir              = (Join-Path $root 'state')
            LogDir                = (Join-Path $root 'logs')
            PnInputDir            = (Join-Path $root '2process')
            PnOutputDir           = (Join-Path $root 'processed')
            NtfyUrl               = ''
            LogRetentionDays      = 30
            MaxTransientAttempts  = 5
            MaxQuarantineAttempts = $MaxQuarantineAttempts
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $cfg[$k] -Force | Out-Null
        }
        return $cfg
    }

    # One failed/ entry on disk, exactly as Move-PnAlbumToFailed lays it out.
    function New-QEntry {
        param(
            [hashtable]$Config, [string]$BatchId = 'B1', [string]$StageRel = 'Artist\Album',
            [string]$RelPath = 'Artist\Album', [string]$Source = 'stack1',
            [int]$Tracks = 1, [switch]$NoVerdict, [switch]$Permanent, [switch]$EmptyInput,
            [datetime]$QuarantinedUtc = ([datetime]::UtcNow)
        )
        $base = Join-Path (Join-Path $Config.FailedDir $BatchId) $StageRel
        $in   = Join-Path $base 'input'
        $out  = Join-Path $base 'output'
        New-Item -ItemType Directory -Path $in  -Force | Out-Null
        New-Item -ItemType Directory -Path $out -Force | Out-Null
        if (-not $EmptyInput) {
            1..$Tracks | ForEach-Object {
                Set-Content -LiteralPath (Join-Path $in ("0$_.flac")) -Value ('x' * 10) -NoNewline
            }
        }
        if (-not $NoVerdict) {
            $v = [PSCustomObject]@{
                RelPath = $RelPath; Source = $Source; BatchId = $BatchId
                Reason = 'expected 1 output(s), found 0'; Permanent = [bool]$Permanent
                Attempts = 1; QuarantinedUtc = $QuarantinedUtc.ToString('o')
            }
            Set-Content -LiteralPath (Join-Path $base 'verdict.json') `
                        -Value ($v | ConvertTo-Json -Depth 4) -Encoding UTF8
        }
        return $base
    }
}

Describe 'The verdict record' {
    BeforeEach { $script:cfg = New-QConfig }

    It 'round-trips through the atomic writer' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $p = Join-Path $c.FailedDir 'B1\Artist\Album'
            New-Item -ItemType Directory -Path $p -Force | Out-Null
            Write-PnQuarantineVerdict -Config $c -Path $p -Verdict ([PSCustomObject]@{
                RelPath = 'Artist\Album'; Source = 'downloader2'; BatchId = '2026-09-11T2245'
                Reason = 'expected 12 output(s), found 7'; Permanent = $false
                Attempts = 1; QuarantinedUtc = '2026-09-11T22:51:03.1234567Z' })
            Read-PnQuarantineVerdict -Path $p
        }
        $r.RelPath   | Should -Be 'Artist\Album'
        $r.Source    | Should -Be 'downloader2'
        $r.BatchId   | Should -Be '2026-09-11T2245'
        $r.Reason    | Should -Be 'expected 12 output(s), found 7'
        $r.Permanent | Should -BeFalse
    }

    It 'returns $null rather than throwing when there is no verdict' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); Read-PnQuarantineVerdict -Path (Join-Path $c.FailedDir 'nope')
        }
        $r | Should -BeNullOrEmpty
    }

    It 'reads the timestamp back as UTC from BOTH shapes ConvertFrom-Json can produce' {
        <#
            ConvertFrom-Json does not agree with itself across hosts. MEASURED
            2026-09-12 on this box: Windows PowerShell 5.1 hands back a [string] for an
            ISO-8601 field, while PowerShell 7 PARSES it into a [datetime] in LOCAL kind
            -- the shape that cost 3,600x-wrong timestamps in the PN watch view, and that
            is invisible on a machine which happens to sit on UTC.

            So BOTH shapes are fed in explicitly rather than via a live ConvertFrom-Json
            call. The earlier version of this test did the latter, and on 5.1 that meant
            the [datetime] branch -- the whole reason this function exists -- was never
            executed: a mutation deleting its .ToUniversalTime() left the test green.
            Machine timezone at the time of writing: W. Europe Standard Time, UTC+1 in
            September, so a dropped conversion is an hour out and cannot hide.
        #>
        $r = InModuleScope PnPipeline {
            $want = ([datetime]'2026-09-11T22:51:03Z').ToUniversalTime()
            # Exactly what PowerShell 7's ConvertFrom-Json yields: Local kind, shifted.
            $asLocal = ([datetime]'2026-09-11T22:51:03Z').ToLocalTime()
            [PSCustomObject]@{
                LocalKind = $asLocal.Kind.ToString()
                FromDateTime = (ConvertTo-PnUtcTime -Value $asLocal -Fallback ([datetime]::MinValue))
                FromString   = (ConvertTo-PnUtcTime -Value '2026-09-11T22:51:03.0000000Z' -Fallback ([datetime]::MinValue))
                Want         = $want
                # An unqualified string must not be read as if it were already UTC.
                FromNoZone   = (ConvertTo-PnUtcTime -Value '2026-09-11T22:51:03' -Fallback ([datetime]::MinValue))
                WantNoZone   = ([datetime]'2026-09-11T22:51:03').ToUniversalTime()
            }
        }
        $r.LocalKind    | Should -Be 'Local'   # the fixture really is the dangerous shape
        $r.FromDateTime | Should -Be $r.Want
        $r.FromString   | Should -Be $r.Want
        $r.FromNoZone   | Should -Be $r.WantNoZone
    }

    It 'falls back when the timestamp is missing or unreadable' {
        $r = InModuleScope PnPipeline {
            $fb = ([datetime]'2020-01-01T00:00:00Z').ToUniversalTime()
            @((ConvertTo-PnUtcTime -Value $null -Fallback $fb),
              (ConvertTo-PnUtcTime -Value 'not a date' -Fallback $fb))
        }
        @($r) | ForEach-Object { $_ | Should -Be (([datetime]'2020-01-01T00:00:00Z').ToUniversalTime()) }
    }
}

Describe 'Get-PnQuarantineEntry reads failed/ from the directory alone' {
    BeforeEach { $script:cfg = New-QConfig }

    It 'finds an entry and reports its identity, size and attempt count' {
        New-QEntry -Config $script:cfg -Tracks 3 | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); @(Get-PnQuarantineEntry -Config $c)
        }
        @($r).Count       | Should -Be 1
        $r[0].RelPath     | Should -Be 'Artist\Album'
        $r[0].Source      | Should -Be 'stack1'
        $r[0].BatchId     | Should -Be 'B1'
        $r[0].TrackCount  | Should -Be 3
        $r[0].Bytes       | Should -Be 30
        $r[0].HasVerdict  | Should -BeTrue
        $r[0].Permanent   | Should -BeFalse
    }

    # No angle brackets in an It name: Pester templates <name> and would render this
    # as "_src_$null" in every report.
    It 'reads a fleet entry under its _src_ segment back to its ORIGINAL RelPath' {
        # The staged path stays _src_retry\Artist\Album. Nesting the batch id and the
        # origin's own _src_ segment into it would add ~45 characters to every retried
        # album, and MAX_PATH is precisely what pushed the staging trees to C:\pn\in.
        New-QEntry -Config $script:cfg -StageRel '_src_stack2\Artist\Album' `
                   -RelPath 'Artist\Album' -Source 'stack2' | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); @(Get-PnQuarantineEntry -Config $c)
        }
        $r[0].RelPath | Should -Be 'Artist\Album'
        $r[0].Source  | Should -Be 'stack2'
    }

    It 'takes RelPath and Source from the VERDICT, not from the failed/ path' {
        <#
            The test above cannot tell those two apart: Move-PnAlbumToFailed derives the
            path FROM the RelPath, so stripping the _src_ segment off the path and reading
            the verdict give the same answer for every entry it writes. A mutation making
            Read-PnQuarantineEntry ignore the verdict entirely left it green.

            The spec's requirement is specific -- "RelPath is the album's ORIGINAL RelPath,
            read from verdict.json, not the failed/ path" -- so it needs a fixture where
            the two disagree and the verdict is the one that wins. That matters because
            the path is a LOSSY encoding: Get-PnStageRelPath replaces anything Windows
            refuses in a source name with '_', so a path can no longer name the source
            that produced it.
        #>
        New-QEntry -Config $script:cfg -StageRel '_src_stack2\Artist\Album' `
                   -RelPath 'Original Artist\Original Album' -Source 'origin-2' | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); @(Get-PnQuarantineEntry -Config $c)
        }
        $r[0].RelPath | Should -Be 'Original Artist\Original Album'
        $r[0].Source  | Should -Be 'origin-2'
    }

    It 'recovers RelPath and Source from the path when there is no verdict at all' {
        # Every entry quarantined before this feature. Manifests retire, so the directory
        # has to be able to answer on its own.
        New-QEntry -Config $script:cfg -StageRel '_src_stack2\Artist\Album' -NoVerdict | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); @(Get-PnQuarantineEntry -Config $c)
        }
        $r[0].RelPath    | Should -Be 'Artist\Album'
        $r[0].Source     | Should -Be 'stack2'
        $r[0].HasVerdict | Should -BeFalse
        $r[0].Permanent  | Should -BeFalse   # conservative: it gets its chance
    }

    It 'is not fooled by an album literally named "input"' {
        <#
            An entry is recognised by holding BOTH an `input` and an `output` child -- the
            pair Move-PnAlbumToFailed always creates. Requiring both is not belt-and-braces:
            it is what stops `Artist\input`, a perfectly legal album name, being read as an
            entry whose parent is `Artist`. That would report a RelPath of 'Artist', offer
            the wrong directory to a batch, and hand the sweep an artist folder to delete.

            The requirement was documented in the code and covered by nothing: a mutation
            dropping the `output` half killed no test at all.
        #>
        New-QEntry -Config $script:cfg -StageRel 'Artist\input' -RelPath 'Artist\input' | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); @(Get-PnQuarantineEntry -Config $c)
        }
        @($r).Count   | Should -Be 1              # 'Artist' is NOT a second entry
        $r[0].RelPath | Should -Be 'Artist\input'
    }

    It 'ignores orphaned-output-* directories' {
        # They carry no verdict and no album identity, so no counter can apply to them.
        New-QEntry -Config $script:cfg | Out-Null
        $o = Join-Path $script:cfg.FailedDir 'orphaned-output-20260827-101500\Artist\Album'
        New-Item -ItemType Directory -Path (Join-Path $o 'input')  -Force | Out-Null
        New-Item -ItemType Directory -Path (Join-Path $o 'output') -Force | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); @(Get-PnQuarantineEntry -Config $c)
        }
        @($r).Count | Should -Be 1
    }

    It 'returns nothing, and does not throw, when failed/ does not exist yet' {
        # The state every install is in before its first quarantine.
        Remove-Item -LiteralPath $script:cfg.FailedDir -Recurse -Force
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); @(Get-PnQuarantineEntry -Config $c)
        }
        @($r).Count | Should -Be 0
    }

    It 'returns nothing, and does not throw, when the config names no FailedDir at all' {
        <#
            The other half of the same guard, and the half that is actually load-bearing.
            A missing DIRECTORY is already absorbed by Get-ChildItem -ErrorAction
            SilentlyContinue -- a mutation deleting the Test-Path left the test above
            green -- but a missing or blank KEY reaches Get-ChildItem as -LiteralPath ''
            and throws. Hand-built configs without FailedDir are common in this suite, and
            the sweep runs on every Housekeep.
        #>
        $r = InModuleScope PnPipeline {
            @(Get-PnQuarantineEntry -Config @{ StateDir = 'x'; MaxQuarantineAttempts = 2 })
        }
        @($r).Count | Should -Be 0
    }
}

Describe 'Get-PnQuarantineAttempt: an entry that exists IS the record of one quarantine' {
    <#
        The attempt table is authoritative; verdict.json only mirrors it. But a table that
        says NOTHING -- residue from before this feature -- must read as 1, not 0.

        Reading it as 0 would give pre-upgrade residue TWO retry passes where the design
        promises one, and would make MaxQuarantineAttempts = 1 (the documented way to
        condemn existing residue without re-processing it) offer every one of those albums
        a pass first.
    #>
    BeforeEach { $script:cfg = New-QConfig }

    It 'reads an uncounted album as 1' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); Get-PnQuarantineAttempt -Config $c -RelPath 'Artist\Album' -TrackCount 1 -Bytes 10
        }
        $r | Should -Be 1
    }

    It 'reads the table once it says something' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $rel = Get-PnAlbumRelease -TrackCount 1 -Bytes 10
            Add-PnAttempt -Config $c -Key (Get-PnQuarantineAttemptKey -RelPath 'Artist\Album') `
                          -Phase 'quarantine' -Release $rel | Out-Null
            Add-PnAttempt -Config $c -Key (Get-PnQuarantineAttemptKey -RelPath 'Artist\Album') `
                          -Phase 'quarantine' -Release $rel | Out-Null
            Get-PnQuarantineAttempt -Config $c -RelPath 'Artist\Album' -TrackCount 1 -Bytes 10
        }
        $r | Should -Be 2
    }

    It 'does not let a DIFFERENT release inherit the dead one budget' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Add-PnAttempt -Config $c -Key (Get-PnQuarantineAttemptKey -RelPath 'Artist\Album') `
                          -Phase 'quarantine' -Release (Get-PnAlbumRelease -TrackCount 1 -Bytes 10) | Out-Null
            Add-PnAttempt -Config $c -Key (Get-PnQuarantineAttemptKey -RelPath 'Artist\Album') `
                          -Phase 'quarantine' -Release (Get-PnAlbumRelease -TrackCount 1 -Bytes 10) | Out-Null
            # A different release arriving under the same Artist\Album.
            Get-PnQuarantineAttempt -Config $c -RelPath 'Artist\Album' -TrackCount 9 -Bytes 999
        }
        $r | Should -Be 1
    }

    It 'keeps the quarantine counter in a different FILE from the pull counter' {
        # The composite key is load-bearing: Clear-PnAttempt deletes a key's whole counter
        # FILE, and Pull calls it with the bare RelPath on every album that pulls. A
        # retried album ALWAYS pulls successfully, because the pull is a local copy.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            @((Get-PnAttemptPath -Config $c -Key 'Artist\Album'),
              (Get-PnAttemptPath -Config $c -Key (Get-PnQuarantineAttemptKey -RelPath 'Artist\Album')))
        }
        $r[0] | Should -Not -Be $r[1]
    }
}

Describe 'Get-PnMaxQuarantineAttempts' {
    It 'defaults to 2 when the key is missing, zero or nonsense' {
        $r = InModuleScope PnPipeline {
            @(@{}, @{ MaxQuarantineAttempts = 0 }, @{ MaxQuarantineAttempts = -3 },
              @{ MaxQuarantineAttempts = 'lots' }) | ForEach-Object {
                Get-PnMaxQuarantineAttempts -Config $_
            }
        }
        @($r) | ForEach-Object { $_ | Should -Be 2 }
    }

    It 'takes the configured value when it is a positive number' {
        $r = InModuleScope PnPipeline { Get-PnMaxQuarantineAttempts -Config @{ MaxQuarantineAttempts = 1 } }
        $r | Should -Be 1
    }
}

Describe 'Move-PnAlbumToFailed writes the record it will later be judged by' {
    BeforeEach {
        $script:cfg = New-QConfig
        $script:manifest = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $units = @([PSCustomObject]@{ Name = 'Artist'; TrackCount = 1; Bytes = 10; Albums = @(
                [PSCustomObject]@{ RelPath = 'Artist\Album'; TrackCount = 1; Bytes = 10; Source = 'stack1' }) })
            $m = New-PnManifest -BatchId 'B7' -Units $units -Now (Get-Date)
            Save-PnManifest -Config $c -Manifest $m
            return $m
        }
        # The staged input half, which is what the quarantine saves.
        $staged = Join-Path $script:cfg.PnInputDir '_src_stack1\Artist\Album'
        New-Item -ItemType Directory -Path $staged -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $staged '01.flac') -Value ('x' * 10) -NoNewline
    }

    It 'writes a readable verdict and increments the counter to 1' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; m = $script:manifest } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            Move-PnAlbumToFailed -Config $c -Manifest $m -RelPath 'Artist\Album' -Source 'stack1' `
                                 -Reason 'expected 1 output(s), found 0'
            $e = @(Get-PnQuarantineEntry -Config $c)[0]
            [PSCustomObject]@{
                RelPath = $e.RelPath; Source = $e.Source; Reason = $e.Reason
                Permanent = $e.Permanent; Attempts = $e.Attempts; HasVerdict = $e.HasVerdict
                Batch = $e.BatchId
            }
        }
        $r.HasVerdict | Should -BeTrue
        $r.RelPath    | Should -Be 'Artist\Album'
        $r.Source     | Should -Be 'stack1'
        $r.Batch      | Should -Be 'B7'
        $r.Reason     | Should -Be 'expected 1 output(s), found 0'
        $r.Permanent  | Should -BeFalse
        $r.Attempts   | Should -Be 1
    }

    It 'marks a -Permanent quarantine permanent and does NOT count it' {
        # A permanent class is condemned immediately: the mastered path length does not
        # change between runs, so retrying is guaranteed to fail identically.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; m = $script:manifest } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            Move-PnAlbumToFailed -Config $c -Manifest $m -RelPath 'Artist\Album' -Source 'stack1' `
                                 -Reason 'would be written to a path Platinum Notes cannot open' -Permanent
            $e = @(Get-PnQuarantineEntry -Config $c)[0]
            [PSCustomObject]@{
                Permanent = $e.Permanent
                Table = (Get-PnAttempt -Config $c -Key (Get-PnQuarantineAttemptKey -RelPath 'Artist\Album') `
                            -Phase 'quarantine' -Release (Get-PnAlbumRelease -TrackCount 1 -Bytes 10))
            }
        }
        $r.Permanent | Should -BeTrue
        $r.Table     | Should -Be 0    # not counted; the sweep takes it on Permanent alone
    }

    It 'still saves both halves and still marks the album quarantined' {
        # Everything this function did before must go on happening.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; m = $script:manifest } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            Move-PnAlbumToFailed -Config $c -Manifest $m -RelPath 'Artist\Album' -Source 'stack1' -Reason 'x'
            $e = @(Get-PnQuarantineEntry -Config $c)[0]
            [PSCustomObject]@{
                Tracks = $e.TrackCount
                Status = @($m.Albums | Where-Object { $_.RelPath -eq 'Artist\Album' })[0].Status
            }
        }
        $r.Tracks | Should -Be 1
        $r.Status | Should -Be 'quarantined'
    }

    It 'records the SECOND quarantine of a pre-upgrade entry as the second, not the first' {
        <#
            An album that came from the retry source HAS been quarantined before -- that is
            what the retry source is. Residue from before this feature carries no counter,
            so without this the second quarantine of such an album records as its first and
            the budget runs one pass longer than MaxQuarantineAttempts says.
        #>
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $units = @([PSCustomObject]@{ Name = 'Artist'; TrackCount = 1; Bytes = 10; Albums = @(
                [PSCustomObject]@{ RelPath = 'Artist\Album'; TrackCount = 1; Bytes = 10; Source = 'retry' }) })
            $m = New-PnManifest -BatchId 'B8' -Units $units -Now (Get-Date)
            Save-PnManifest -Config $c -Manifest $m
            $staged = [System.IO.Path]::Combine($c.PnInputDir, '_src_retry\Artist\Album')
            New-Item -ItemType Directory -Path $staged -Force | Out-Null
            Set-Content -LiteralPath ([System.IO.Path]::Combine($staged, '01.flac')) -Value ('x' * 10) -NoNewline

            Move-PnAlbumToFailed -Config $c -Manifest $m -RelPath 'Artist\Album' -Source 'retry' -Reason 'again'
            Get-PnAttempt -Config $c -Key (Get-PnQuarantineAttemptKey -RelPath 'Artist\Album') `
                          -Phase 'quarantine' -Release (Get-PnAlbumRelease -TrackCount 1 -Bytes 10)
        }
        $r | Should -Be 2
    }
}

Describe 'Select-PnRetryCandidate: who gets another go' {
    BeforeEach { $script:cfg = New-QConfig }

    It 'offers an eligible entry' {
        New-QEntry -Config $script:cfg | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); @(Select-PnRetryCandidate -Config $c) | ForEach-Object { $_.RelPath }
        }
        @($r) | Should -Be @('Artist\Album')
    }

    It 'omits a permanent one' {
        New-QEntry -Config $script:cfg -Permanent | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); @(Select-PnRetryCandidate -Config $c).Count
        }
        $r | Should -Be 0
    }

    It 'omits one that has spent its budget' {
        New-QEntry -Config $script:cfg | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $rel = Get-PnAlbumRelease -TrackCount 1 -Bytes 10
            1..2 | ForEach-Object {
                Add-PnAttempt -Config $c -Key (Get-PnQuarantineAttemptKey -RelPath 'Artist\Album') `
                              -Phase 'quarantine' -Release $rel | Out-Null }
            @(Select-PnRetryCandidate -Config $c).Count
        }
        $r | Should -Be 0    # MaxQuarantineAttempts = 2
    }

    It 'omits one with no audio to retry from' {
        # An empty input/ would reach the manifest with TrackCount 0, which Collect then
        # reads as "expected 0 outputs, found 0" -- a pass -- and Ship would send nothing.
        New-QEntry -Config $script:cfg -EmptyInput | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); @(Select-PnRetryCandidate -Config $c).Count
        }
        $r | Should -Be 0
    }

    It 'offers a verdict-less entry ONCE rather than condemning it unread' {
        New-QEntry -Config $script:cfg -NoVerdict | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); @(Select-PnRetryCandidate -Config $c).Count
        }
        $r | Should -Be 1
    }

    It 'does NOT offer a verdict-less entry when MaxQuarantineAttempts is 1' {
        # The documented first-run option: condemn the existing residue without
        # re-processing it. An entry that exists is already one quarantine.
        $c1 = New-QConfig -MaxQuarantineAttempts 1
        New-QEntry -Config $c1 -NoVerdict | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $c1 } {
            param($c); @(Select-PnRetryCandidate -Config $c).Count
        }
        $r | Should -Be 0
    }

    It 'offers only the OLDEST of two origins colliding on one RelPath' {
        <#
            Two origin stacks' copies of one Artist\Album are distinct entries but share
            ONE staged path -- deliberately, because the retry source hands them their
            ORIGINAL RelPath so the staging path stays _src_retry\Artist\Album. Nesting the
            batch id and the origin's own _src_ segment into it would add ~45 characters to
            every retried album, and MAX_PATH is precisely the constraint that pushed the
            staging trees to C:\pn\in in the first place.
        #>
        $old = [datetime]::UtcNow.AddDays(-2)
        $new = [datetime]::UtcNow
        New-QEntry -Config $script:cfg -BatchId 'B1' -StageRel '_src_stack1\Artist\Album' `
                   -Source 'stack1' -QuarantinedUtc $old | Out-Null
        New-QEntry -Config $script:cfg -BatchId 'B2' -StageRel '_src_stack2\Artist\Album' `
                   -Source 'stack2' -QuarantinedUtc $new | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); @(Select-PnRetryCandidate -Config $c)
        }
        @($r).Count  | Should -Be 1
        $r[0].Source | Should -Be 'stack1'
    }

    It 'returns them oldest quarantine first' {
        New-QEntry -Config $script:cfg -BatchId 'B1' -StageRel 'A\Newer' -RelPath 'A\Newer' `
                   -QuarantinedUtc ([datetime]::UtcNow) | Out-Null
        New-QEntry -Config $script:cfg -BatchId 'B1' -StageRel 'A\Older' -RelPath 'A\Older' `
                   -QuarantinedUtc ([datetime]::UtcNow.AddDays(-5)) | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); @(Select-PnRetryCandidate -Config $c) | ForEach-Object { $_.RelPath }
        }
        @($r) | Should -Be @('A\Older', 'A\Newer')
    }
}

Describe 'The retry transfer' {
    BeforeEach { $script:cfg = New-QConfig }

    It 'lists its candidates as an inventory, oldest first' {
        New-QEntry -Config $script:cfg -Tracks 2 | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $inv = (New-PnRetryTransfer -Config $c).TryGetSourceInventory()
            [PSCustomObject]@{
                Count = @($inv.Albums).Count; RelPath = @($inv.Albums)[0].RelPath
                Tracks = @($inv.Albums)[0].TrackCount; Bytes = @($inv.Albums)[0].Bytes
                Files = $inv.Files; Unparsed = $inv.Unparsed
            }
        }
        $r.Count    | Should -Be 1
        $r.RelPath  | Should -Be 'Artist\Album'
        $r.Tracks   | Should -Be 2
        $r.Bytes    | Should -Be 20
        $r.Unparsed | Should -Be 0
        # -1 is "unknown", NOT zero. A positive Files against a zero listing is what
        # Get-PnBatchSelection reads as a SUSPECT source -- an ERROR every tick and an
        # alert -- and a failed/ holding nothing but condemned entries is neither
        # suspect nor a machine anyone should be sent to look at.
        $r.Files    | Should -Be -1
    }

    It 'pulls out of the entry input half and verifies the copy' {
        New-QEntry -Config $script:cfg -Tracks 2 | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $dest = [System.IO.Path]::Combine($c.PnInputDir, '_src_retry\Artist\Album')
            $ok = (New-PnRetryTransfer -Config $c).PullAlbum('Artist\Album', $dest)
            [PSCustomObject]@{ Ok = $ok; Files = @(Get-ChildItem -LiteralPath $dest -File).Count }
        }
        $r.Ok    | Should -BeTrue
        $r.Files | Should -Be 2
    }

    It 'deletes the entry and the husk directories above it' {
        # failed/ must not fill with husks the way /completed did before the
        # empty-directory sweep.
        $entry = New-QEntry -Config $script:cfg -StageRel '_src_stack1\Artist\Album'
        # Pull has staged and verified its copy first: the gate deletes the failed\ entry
        # only as a Duplicate of that copy (2.53.0).
        $kept = Join-Path $script:cfg.PnInputDir '_src_retry\Artist\Album'
        New-Item -ItemType Directory -Path $kept -Force | Out-Null
        Copy-Item -LiteralPath (Join-Path $entry 'input\01.flac') -Destination $kept
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $ok = (New-PnRetryTransfer -Config $c).RemoveRemoteAlbum('Artist\Album')
            [PSCustomObject]@{
                Ok = $ok
                Left = @(Get-ChildItem -LiteralPath $c.FailedDir -Recurse -Force -ErrorAction SilentlyContinue).Count
            }
        }
        $r.Ok   | Should -BeTrue
        $r.Left | Should -Be 0
    }

    It 'lets a refused delete through RemoveRemoteAlbums as a safety stop, never a quiet $false' {
        # Nothing is staged under _src_retry, so the Duplicate check refuses: read as $false,
        # Pull would offer the entry again and the album would be mastered twice.
        New-QEntry -Config $script:cfg -StageRel '_src_stack1\Artist\Album' | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $err = $null
            try { $null = (New-PnRetryTransfer -Config $c).RemoveRemoteAlbums([string[]]@('Artist\Album')) } catch { $err = $_ }
            ConvertFrom-PnSafetyError -ErrorRecord $err
        }
        $r.Key | Should -Be 'delete:Duplicate'
        Test-Path -LiteralPath (Join-Path $script:cfg.FailedDir 'B1\_src_stack1\Artist\Album\input\01.flac') | Should -BeTrue
    }

    It 'reports an album it no longer holds as already gone' {
        # Pull reads a missing verdict as NOT deleted, which costs a redundant cycle; the
        # opposite loses the album. Here the entry is genuinely absent, and saying so is
        # what stops Pull raising "could not delete it from the source" for ever.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); (New-PnRetryTransfer -Config $c).RemoveRemoteAlbum('Nothing\Here')
        }
        $r | Should -BeTrue
    }

    It 'enumerates failed/ once per scan, not once per album' {
        <#
            Resolving ONE album means a recursive walk of failed\ that reads every verdict,
            sizes every entry and costs an MD5 plus an Import-PowerShellDataFile per entry
            to read its counter. Pull resolves each album twice -- once to copy, once to
            delete -- so an uncached seam is O(n^2) in the size of failed\.

            Measured before the fix: 2.49s per enumeration at 200 entries, which is ~16.6
            minutes of pure overhead for a 200-album retry batch, and worst on exactly the
            large-residue first run this feature exists for.
        #>
        1..5 | ForEach-Object {
            New-QEntry -Config $script:cfg -StageRel "A\Alb$_" -RelPath "A\Alb$_" | Out-Null }
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            # A HASHTABLE, not a plain $calls++. An assignment inside the mock's
            # scriptblock creates a LOCAL and the outer variable never moves -- the same
            # trap Invoke-PnAssemblePhase documents for its progress throttle. Mutating a
            # captured hashtable is what actually crosses the boundary.
            $probe = @{ N = 0 }
            $t = New-PnRetryTransfer -Config $c
            Mock Get-PnQuarantineEntry { $probe.N++; return @() }

            # Inside a scan: one walk, however many albums are resolved.
            $t.BeginSourceScan()
            1..5 | ForEach-Object { $null = $t.ResolveEntry("A\Alb$_") }
            $t.EndSourceScan()
            $inScan = $probe.N

            # Outside one: the disk stays the source of truth, so each resolve walks.
            $probe.N = 0
            1..5 | ForEach-Object { $null = $t.ResolveEntry("A\Alb$_") }
            [PSCustomObject]@{ InScan = $inScan; OutOfScan = $probe.N }
        }
        $r.InScan    | Should -Be 1
        $r.OutOfScan | Should -Be 5
    }

    It 'lists no unit names, so the empty-source-directory prune never descends failed/' {
        New-QEntry -Config $script:cfg | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); @((New-PnRetryTransfer -Config $c).ListUnitNames()).Count
        }
        $r | Should -Be 0
    }
}

Describe "'retry' is a reserved source name" {
    It 'refuses a configured source that would shadow it' {
        $r = InModuleScope PnPipeline { Get-PnSourceNameProblem -Name 'retry' }
        $r | Should -Match 'reserved'
    }

    It 'refuses it whatever the case, because the staging folder is one directory either way' {
        $r = InModuleScope PnPipeline { Get-PnSourceNameProblem -Name 'Retry' }
        $r | Should -Match 'reserved'
    }

    It 'still accepts an ordinary name' {
        $r = InModuleScope PnPipeline { Get-PnSourceNameProblem -Name 'stack1' }
        $r | Should -Be ''
    }
}

Describe 'A quarantined album re-enters the next batch as an ordinary manifest entry' {
    BeforeAll {
        function New-RetryFleetConfig {
            param([int]$MaxQuarantineAttempts = 2)
            $root = Join-Path $TestDrive ('rf' + [guid]::NewGuid().ToString('n').Substring(0, 8))
            $src  = Join-Path $root 'stack1'
            $dest = Join-Path $root 'music_download'
            $cfg = @{
                Root = $root
                BatchesDir = (Join-Path $root 'batches'); FailedDir = (Join-Path $root 'failed')
                StateDir   = (Join-Path $root 'state');   LogDir    = (Join-Path $root 'logs')
                PnInputDir = (Join-Path $root '2process'); PnOutputDir = (Join-Path $root 'processed')
                NtfyUrl = ''; BatchTargetTracks = 500; BatchMaxGB = 60
                MaxTransientAttempts = 3; MaxQuarantineAttempts = $MaxQuarantineAttempts
                CleanEmptySourceDirs = $true; MaxAlbumDisambiguation = 20
                MaxOutputPathLength = 0; LogRetentionDays = 30; DiskMarginGB = 0
                Sources = @(@{ Name = 'stack1'; CompletedPath = $src; LocalCompletedRoot = $src })
                Destination = @{ MusicDownloadPath = $dest; LocalMusicDownloadRoot = $dest }
            }
            foreach ($d in @($cfg.BatchesDir, $cfg.FailedDir, $cfg.StateDir, $cfg.LogDir,
                             $cfg.PnInputDir, $cfg.PnOutputDir, $src, $dest)) {
                New-Item -ItemType Directory -Path $d -Force | Out-Null
            }
            # TWO albums, and the second is load-bearing. Collect returns 'systemic' --
            # "no outputs found under <PnOutputDir>" -- when a batch produces NOT ONE
            # output anywhere, because that means PN's output folder or its mirroring
            # changed rather than that one album failed. A batch of exactly one dropped
            # album hits that guard and never reaches the per-album quarantine at all.
            # 'Artist\Keep' masters normally and is what makes the quarantine of
            # 'Artist\Album' the ordinary single-album failure this suite is about.
            foreach ($n in @('Album', 'Keep')) {
                $alb = Join-Path $src "Artist\$n"
                New-Item -ItemType Directory -Path $alb -Force | Out-Null
                Set-Content -LiteralPath (Join-Path $alb '01.flac') -Value ('x' * 10) -NoNewline
            }
            return $cfg
        }

        # A fresh album on the stack, so a later batch has a companion that masters. Same
        # reason as the pair above: a batch of one dropped album is 'systemic', not a
        # quarantine.
        function Add-SourceAlbum {
            param([hashtable]$Config, [string]$RelPath)
            $p = Join-Path ([string]$Config.Sources[0].LocalCompletedRoot) $RelPath
            New-Item -ItemType Directory -Path $p -Force | Out-Null
            Set-Content -LiteralPath (Join-Path $p '01.flac') -Value ('x' * 10) -NoNewline
        }

        # One whole batch. $Drop names staging-relative album directories the mock worker
        # refuses to master, which is what makes Collect quarantine them for real.
        function Invoke-RetryCycle {
            param([hashtable]$Config, [string[]]$Drop = @())
            return (InModuleScope PnPipeline -Parameters @{ c = $Config; d = $Drop } {
                param($c, $d)
                Mock Invoke-RestMethod { }
                $set = New-PnTransferSet -Config $c -Kind 'Local'
                $w   = New-PnWorker -Config $c -Kind 'Mock'
                $w.DropRelPaths = @($d)
                try {
                    $a = Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)
                    if (-not $a.Success) { return [PSCustomObject]@{ Assembled = $false; Manifest = $null } }
                    $r = Invoke-PnBatchCycle -Config $c -TransferSet $set -Worker $w -Manifest $a.Manifest
                    return [PSCustomObject]@{ Assembled = $true; Cycle = $r; Manifest = $a.Manifest }
                }
                finally { $set.Dispose() }
            })
        }

        # Assemble + Pull only, so the staging tree can be inspected before Housekeep
        # deletes it.
        function Invoke-RetryPullOnly {
            param([hashtable]$Config)
            return (InModuleScope PnPipeline -Parameters @{ c = $Config } {
                param($c)
                Mock Invoke-RestMethod { }
                $set = New-PnTransferSet -Config $c -Kind 'Local'
                try {
                    $a = Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)
                    if (-not $a.Success) { return [PSCustomObject]@{ Assembled = $false; Manifest = $null } }
                    $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $a.Manifest
                    return [PSCustomObject]@{ Assembled = $true; Pull = $p; Manifest = $a.Manifest }
                }
                finally { $set.Dispose() }
            })
        }
    }

    BeforeEach {
        $script:rcfg = New-RetryFleetConfig
        # Batch 1: the worker refuses this album, so Collect quarantines it for real and
        # Pull has already deleted it from stack1's completed root.
        Invoke-RetryCycle -Config $script:rcfg -Drop @('_src_stack1\Artist\Album') | Out-Null
    }

    It 'reaches the manifest with Source=retry and stages under the retry scope' {
        $r = Invoke-RetryPullOnly -Config $script:rcfg
        $alb = @($r.Manifest.Albums | Where-Object { $_.RelPath -eq 'Artist\Album' })[0]
        $alb        | Should -Not -BeNullOrEmpty
        $alb.Source | Should -Be 'retry'
        Test-Path -LiteralPath (Join-Path $script:rcfg.PnInputDir '_src_retry\Artist\Album\01.flac') |
            Should -BeTrue
    }

    It 'deletes the failed/ entry once the pull verifies' {
        # Pull deletes from a source the moment a copy verifies, and the retry source
        # implements that as a local delete -- so a successfully retried album removes its
        # own residue, which `retry -Album` never did because it copies rather than moves.
        Invoke-RetryPullOnly -Config $script:rcfg | Out-Null
        $left = InModuleScope PnPipeline -Parameters @{ c = $script:rcfg } {
            param($c); @(Get-PnQuarantineEntry -Config $c).Count
        }
        $left | Should -Be 0
    }

    It 'A SUCCESSFUL PULL DOES NOT RESET THE QUARANTINE COUNTER' {
        <#
            THE REGRESSION TEST FOR THE COMPOSITE KEY, and the reason it is spelled out.

            Clear-PnAttempt takes a key and deletes that key's whole counter FILE, and Pull
            calls it with the bare RelPath on every album that pulls successfully. A
            retried album ALWAYS pulls successfully, because the pull is a local copy out
            of failed/. Keyed on the bare RelPath the quarantine counter would be wiped on
            every retry, the budget would never be reached, and the album would cycle
            quarantine -> retry -> quarantine for ever -- the disk problem this design
            exists to fix, wearing a new costume.

            Without this test the budget silently becomes infinite and every other test in
            this file still passes.
        #>
        Invoke-RetryPullOnly -Config $script:rcfg | Out-Null
        $n = InModuleScope PnPipeline -Parameters @{ c = $script:rcfg } {
            param($c)
            Get-PnAttempt -Config $c -Key (Get-PnQuarantineAttemptKey -RelPath 'Artist\Album') `
                          -Phase 'quarantine' -Release (Get-PnAlbumRelease -TrackCount 1 -Bytes 10)
        }
        $n | Should -Be 1
    }

    It 'masters and ships on the second pass, leaving nothing behind' {
        # The whole point: a retry that works is indistinguishable from an ordinary batch.
        Invoke-RetryCycle -Config $script:rcfg | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:rcfg } {
            param($c)
            [PSCustomObject]@{
                Entries = @(Get-PnQuarantineEntry -Config $c).Count
                Shipped = @(Get-ChildItem -LiteralPath ([string]$c.Destination.LocalMusicDownloadRoot) `
                                          -Recurse -File -Filter '*_pn.*' -ErrorAction SilentlyContinue |
                            Where-Object { $_.FullName -match 'Album' }).Count
            }
        }
        $r.Entries | Should -Be 0
        $r.Shipped | Should -BeGreaterThan 0
    }
}
