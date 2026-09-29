<#
    failed/ grew without bound. Nothing ever deleted a quarantine entry, and because
    FailedDir hangs off Root -- which is C: on the production box, the same volume that
    constrains every batch -- the residue directly lowered the ceiling for every future
    batch. Sweeping it raises throughput.

    The sweep hangs off Housekeep but is NOT part of its contract. Housekeep's job is to
    leave the staging trees clean; this is maintenance, and it must never be able to
    abandon a batch.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-SweepConfig {
        param([int]$MaxQuarantineAttempts = 2, [int]$LogRetentionDays = 30)
        $root = Join-Path $TestDrive ('s' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $cfg = @{
            Root = $root
            BatchesDir = (Join-Path $root 'batches'); FailedDir = (Join-Path $root 'failed')
            StateDir   = (Join-Path $root 'state');   LogDir    = (Join-Path $root 'logs')
            PnInputDir = (Join-Path $root '2process'); PnOutputDir = (Join-Path $root 'processed')
            NtfyUrl = ''; LogRetentionDays = $LogRetentionDays
            MaxTransientAttempts = 5; MaxQuarantineAttempts = $MaxQuarantineAttempts
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $cfg[$k] -Force | Out-Null
        }
        return $cfg
    }

    function New-SweepEntry {
        param(
            [hashtable]$Config, [string]$BatchId = 'B1', [string]$StageRel = 'Artist\Album',
            [string]$RelPath = 'Artist\Album', [int]$Attempts = 1, [switch]$Permanent,
            [switch]$EmptyInput, [datetime]$QuarantinedUtc = ([datetime]::UtcNow)
        )
        $base = Join-Path (Join-Path $Config.FailedDir $BatchId) $StageRel
        New-Item -ItemType Directory -Path (Join-Path $base 'input')  -Force | Out-Null
        New-Item -ItemType Directory -Path (Join-Path $base 'output') -Force | Out-Null
        if (-not $EmptyInput) {
            Set-Content -LiteralPath (Join-Path $base 'input\01.flac') -Value ('x' * 10) -NoNewline
        }
        $v = [PSCustomObject]@{
            RelPath = $RelPath; Source = 'stack1'; BatchId = $BatchId
            Reason = 'expected 1 output(s), found 0'; Permanent = [bool]$Permanent
            Attempts = $Attempts; QuarantinedUtc = $QuarantinedUtc.ToString('o')
        }
        Set-Content -LiteralPath (Join-Path $base 'verdict.json') `
                    -Value ($v | ConvertTo-Json -Depth 4) -Encoding UTF8

        if ($Attempts -gt 0 -and -not $Permanent) {
            $tracks = 1; $bytes = 10
            if ($EmptyInput) { $tracks = 0; $bytes = 0 }
            InModuleScope PnPipeline -Parameters @{ c = $Config; r = $RelPath; n = $Attempts; t = $tracks; b = $bytes } {
                param($c, $r, $n, $t, $b)
                $rel = Get-PnAlbumRelease -TrackCount $t -Bytes ([long]$b)
                1..$n | ForEach-Object {
                    Add-PnAttempt -Config $c -Key (Get-PnQuarantineAttemptKey -RelPath $r) `
                                  -Phase 'quarantine' -Release $rel | Out-Null }
            }
        }
        return $base
    }
}

Describe 'Invoke-PnCondemnedSweep' {
    BeforeEach { $script:cfg = New-SweepConfig }

    It 'deletes an entry that has spent its budget and leaves an eligible one alone' {
        New-SweepEntry -Config $script:cfg -BatchId 'B1' -StageRel 'A\Spent' -RelPath 'A\Spent' -Attempts 2 | Out-Null
        New-SweepEntry -Config $script:cfg -BatchId 'B1' -StageRel 'A\Alive' -RelPath 'A\Alive' -Attempts 1 | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $s = Invoke-PnCondemnedSweep -Config $c
            [PSCustomObject]@{ Removed = $s.Removed; Left = @(@(Get-PnQuarantineEntry -Config $c) |
                ForEach-Object { $_.RelPath }) }
        }
        $r.Removed | Should -Be 1
        @($r.Left)  | Should -Be @('A\Alive')
    }

    It 'clears the quarantine counter of the album it just condemned' {
        <#
            FOUND BY DRIVING THIS AGAINST REAL PLATINUM NOTES, 2026-09-12. failed\ came
            back empty, both staging trees were clean, and state\ still held
            attempts-quarantine_Fleet_Games-<hash>.psd1 reading `quarantine = 2` for an
            album that no longer existed anywhere. No test saw it, because every test
            asserted on failed\ and none of them looked at state\.

            It is not only a leak. A later download of the same album has the same tracks
            and bytes, so it resolves to the same release key, reads the dead album's 2,
            and is deleted at its FIRST quarantine with no retry.
        #>
        New-SweepEntry -Config $script:cfg -Attempts 2 | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $key = Get-PnQuarantineAttemptKey -RelPath 'Artist\Album'
            $rel = Get-PnAlbumRelease -TrackCount 1 -Bytes 10
            $before = Get-PnAttempt -Config $c -Key $key -Phase 'quarantine' -Release $rel
            Invoke-PnCondemnedSweep -Config $c | Out-Null
            [PSCustomObject]@{
                Before = $before
                After  = (Get-PnAttempt -Config $c -Key $key -Phase 'quarantine' -Release $rel)
                Files  = @(Get-ChildItem -LiteralPath $c.StateDir -Filter 'attempts-*.psd1' -File).Count
            }
        }
        $r.Before | Should -Be 2
        $r.After  | Should -Be 0   # a re-download starts with its full budget
        $r.Files  | Should -Be 0   # and state\ does not grow one file per dead album
    }

    It 'keeps the counter while another entry still shares that RelPath' {
        <#
            Two origins' copies of one Artist\Album share ONE counter (see
            Get-PnQuarantineAttemptKey), so clearing it while the second is still waiting
            would hand that one a budget it has already spent.

            The twin has to be condemned for a reason that does NOT read the counter, or
            the shared counter condemns them both together and there is no survivor to
            protect. PERMANENT is exactly that reason: it skips the budget entirely.
        #>
        New-SweepEntry -Config $script:cfg -BatchId 'B1' -StageRel '_src_stack1\Artist\Album' `
                       -RelPath 'Artist\Album' -Permanent -Attempts 0 | Out-Null
        New-SweepEntry -Config $script:cfg -BatchId 'B2' -StageRel '_src_stack2\Artist\Album' `
                       -RelPath 'Artist\Album' -Attempts 1 | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            Invoke-PnCondemnedSweep -Config $c | Out-Null
            [PSCustomObject]@{
                Counter = (Get-PnAttempt -Config $c `
                              -Key (Get-PnQuarantineAttemptKey -RelPath 'Artist\Album') `
                              -Phase 'quarantine' -Release (Get-PnAlbumRelease -TrackCount 1 -Bytes 10))
                Left    = @(Get-PnQuarantineEntry -Config $c).Count
            }
        }
        $r.Left    | Should -Be 1   # the second origin's copy is still waiting
        $r.Counter | Should -Be 1   # and its spent budget was not handed back
    }

    It 'deletes a permanent entry however young it is' {
        New-SweepEntry -Config $script:cfg -Permanent -Attempts 0 | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); Mock Invoke-RestMethod { }
            (Invoke-PnCondemnedSweep -Config $c).Removed
        }
        $r | Should -Be 1
    }

    It 'removes the emptied batch-id directory above it' {
        New-SweepEntry -Config $script:cfg -StageRel '_src_stack1\Artist\Album' -Attempts 2 | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); Mock Invoke-RestMethod { }
            Invoke-PnCondemnedSweep -Config $c | Out-Null
            @(Get-ChildItem -LiteralPath $c.FailedDir -Recurse -Force -ErrorAction SilentlyContinue).Count
        }
        $r | Should -Be 0
    }

    It 'names every condemned album in the log, because that is the last record of it' {
        New-SweepEntry -Config $script:cfg -Attempts 2 | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); Mock Invoke-RestMethod { }
            Invoke-PnCondemnedSweep -Config $c | Out-Null
            @(Get-ChildItem -LiteralPath $c.LogDir -Filter '*.log' |
              ForEach-Object { Get-Content -LiteralPath $_.FullName } |
              Where-Object { $_ -match "`tWARN`t" -and $_ -match 'Artist\\Album' }).Count
        }
        $r | Should -BeGreaterThan 0
    }

    It 'alerts on the aggregate, once, not once per album' {
        1..3 | ForEach-Object {
            New-SweepEntry -Config $script:cfg -StageRel "A\Alb$_" -RelPath "A\Alb$_" -Attempts 2 | Out-Null }
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); Mock Invoke-RestMethod { }
            Invoke-PnCondemnedSweep -Config $c | Out-Null
            @(Get-Content -LiteralPath (Get-PnAlertQueuePath -Config $c) -ErrorAction SilentlyContinue).Count
        }
        $r | Should -Be 1
    }

    It 'raises no alert at all when there is nothing to condemn' {
        New-SweepEntry -Config $script:cfg -Attempts 1 | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); Mock Invoke-RestMethod { }
            Invoke-PnCondemnedSweep -Config $c | Out-Null
            Test-Path -LiteralPath (Get-PnAlertQueuePath -Config $c)
        }
        $r | Should -BeFalse
    }

    It 'deletes orphaned-output directories however young they are' {
        <#
            NO AGE WINDOW ANYWHERE, and that is the policy rather than an oversight. This
            is a pipeline: anything sitting in it that cannot move is a blockage, and
            FailedDir hangs off Root -- on the production box, the same volume that sizes
            every batch. An orphaned output carries no verdict and no album identity, so
            no counter can apply and no batch can ever reprocess it. Holding storage for
            an outcome that will never arrive is exactly what this sweep exists to stop.
        #>
        foreach ($n in @('orphaned-output-20260101-010101', 'orphaned-output-20991231-235959')) {
            $d = Join-Path $script:cfg.FailedDir $n
            New-Item -ItemType Directory -Path $d -Force | Out-Null
            Set-Content -LiteralPath (Join-Path $d 'x_pn.mp3') -Value 'x' -NoNewline
        }
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); Mock Invoke-RestMethod { }
            $s = Invoke-PnCondemnedSweep -Config $c
            [PSCustomObject]@{ Removed = $s.Removed
                               Left = @(Get-ChildItem -LiteralPath $c.FailedDir -Directory).Count }
        }
        $r.Removed | Should -Be 2
        $r.Left    | Should -Be 0
    }

    <#
        The same order as the condemned entries (F1 of the 2026-09-28 drive): the record
        first, then the delete. Before 2.49.1 a log write that threw after Remove-Item
        left no line, and the throw escaped the sweep with its summary and alert.
    #>
    It 'records an orphan, naming what it held, before deleting it' {
        $d = Join-Path $script:cfg.FailedDir 'orphaned-output-20260101-010101'
        New-Item -ItemType Directory -Path (Join-Path $d 'Artist\Album') -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $d 'Artist\Album\01_pn.mp3') -Value 'x' -NoNewline
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; d = $d } {
            param($c, $d)
            Mock Invoke-RestMethod { }
            $script:orphan = $d
            $script:seen = New-Object System.Collections.ArrayList
            Mock Write-PnLog {
                if ($Message -match '^deleted orphaned-output-') {
                    [void]$script:seen.Add([PSCustomObject]@{
                        Message = $Message; Existed = (Test-Path -LiteralPath $script:orphan) })
                }
            }
            $s = Invoke-PnCondemnedSweep -Config $c
            [PSCustomObject]@{ Removed = $s.Removed; Seen = @($script:seen) }
        }
        $r.Removed         | Should -Be 1
        @($r.Seen).Count   | Should -Be 1
        $r.Seen[0].Existed | Should -BeTrue
        $r.Seen[0].Message | Should -Match ([regex]::Escape("it held 'Artist\Album'"))
    }

    It 'leaves an orphan in place, and still finishes the sweep, when its record cannot be written' {
        New-SweepEntry -Config $script:cfg -Attempts 2 | Out-Null
        $d = Join-Path $script:cfg.FailedDir 'orphaned-output-20260101-010101'
        New-Item -ItemType Directory -Path $d -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $d 'x_pn.mp3') -Value 'x' -NoNewline
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $script:summary = $false
            Mock Write-PnLog {
                if ($Message -match '^deleted orphaned-output-') { throw 'being used by another process' }
                if ($Message -match '^condemned sweep: removed') { $script:summary = $true }
            }
            $s = Invoke-PnCondemnedSweep -Config $c
            [PSCustomObject]@{ Removed = $s.Removed; Failed = $s.Failed; Summary = $script:summary }
        }
        Test-Path -LiteralPath $d | Should -BeTrue   # no record, no delete
        $r.Removed | Should -Be 1                    # the condemned entry still went
        $r.Failed  | Should -Be 1
        $r.Summary | Should -BeTrue                  # and the sweep reached its summary
    }

    It 'deletes an entry with no audio at once, because no retry can ever reach it' {
        # It can NEVER be offered -- the retry source needs audio in input/ -- so no
        # counter will ever reach the budget. An age window would be the only thing
        # keeping it alive, and there is no age window.
        New-SweepEntry -Config $script:cfg -BatchId 'B1' -StageRel 'A\Empty' `
                       -RelPath 'A\Empty' -EmptyInput -Attempts 1 | Out-Null
        New-SweepEntry -Config $script:cfg -BatchId 'B2' -StageRel 'A\Alive' `
                       -RelPath 'A\Alive' -Attempts 1 | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); Mock Invoke-RestMethod { }
            Invoke-PnCondemnedSweep -Config $c | Out-Null
            @(@(Get-PnQuarantineEntry -Config $c) | ForEach-Object { $_.RelPath })
        }
        @($r) | Should -Be @('A\Alive')
    }

    It 'never consults LogRetentionDays at all' {
        # The sweep used to read it for two classes. Nothing in failed\ is kept on a
        # timer any more: an album is either processed or deleted, and the route to
        # deletion runs through its retries.
        $c0 = New-SweepConfig -LogRetentionDays 3650
        New-SweepEntry -Config $c0 -StageRel 'A\Empty' -RelPath 'A\Empty' -EmptyInput -Attempts 1 | Out-Null
        $d = Join-Path $c0.FailedDir 'orphaned-output-20991231-235959'
        New-Item -ItemType Directory -Path $d -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $d 'x_pn.mp3') -Value 'x' -NoNewline

        $r = InModuleScope PnPipeline -Parameters @{ c = $c0 } {
            param($c); Mock Invoke-RestMethod { }
            (Invoke-PnCondemnedSweep -Config $c).Removed
        }
        $r | Should -Be 2   # a ten-year retention buys nothing, because nothing reads it
    }

    It 'never fails Housekeep when an entry cannot be deleted' {
        New-SweepEntry -Config $script:cfg -Attempts 2 | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            # A locked file is the real cause: Platinum Notes still holding an output.
            $f = [System.IO.File]::Open(
                [System.IO.Path]::Combine($c.FailedDir, 'B1\Artist\Album\input\01.flac'),
                [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::None)
            try { $s = Invoke-PnCondemnedSweep -Config $c } finally { $f.Dispose() }
            [PSCustomObject]@{ Removed = $s.Removed; Failed = $s.Failed
                               Still = @(Get-PnQuarantineEntry -Config $c).Count }
        }
        $r.Removed | Should -Be 0
        $r.Failed  | Should -Be 1
        $r.Still   | Should -Be 1     # left alone, to be retried on the next Housekeep
    }

    <#
        SILENT LOSS, MEASURED on the 2026-09-28 live drive: `Sergi Boal\Nylon & Turtle`
        was deleted from failed\ with no "condemned and DELETED" line, and its counter was
        left stranded in state\. The delete ran first; the log write after it threw
        (another process held the log); and that throw also skipped the counter-clearing
        block after the loop. The record now comes first, and counters go per entry.
    #>
    It 'writes the record while the album still exists, before deleting it' {
        New-SweepEntry -Config $script:cfg -Attempts 2 | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $script:existedAtRecord = $null
            $script:entry = [IO.Path]::Combine($c.FailedDir, 'B1\Artist\Album')
            Mock Write-PnLog {
                if ($Message -match 'condemned and DELETED') {
                    $script:existedAtRecord = Test-Path -LiteralPath $script:entry
                }
            }
            $s = Invoke-PnCondemnedSweep -Config $c
            [PSCustomObject]@{ Removed = $s.Removed; Existed = $script:existedAtRecord }
        }
        $r.Existed | Should -BeTrue
        $r.Removed | Should -Be 1
    }

    It 'deletes nothing, and keeps the counter, when the record cannot be written' {
        New-SweepEntry -Config $script:cfg -Attempts 2 | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            Mock Write-PnLog { throw 'The process cannot access the file because it is being used by another process.' }
            $s = Invoke-PnCondemnedSweep -Config $c
            [PSCustomObject]@{
                Removed = $s.Removed; Failed = $s.Failed
                Still   = @(Get-PnQuarantineEntry -Config $c).Count
                Counter = (Get-PnAttempt -Config $c -Key (Get-PnQuarantineAttemptKey -RelPath 'Artist\Album') `
                              -Phase 'quarantine' -Release (Get-PnAlbumRelease -TrackCount 1 -Bytes 10))
            }
        }
        $r.Removed | Should -Be 0
        $r.Failed  | Should -Be 1
        $r.Still   | Should -Be 1   # the next sweep tries again, with a record this time
        $r.Counter | Should -Be 2
    }

    It 'clears each condemned album''s counter even when a later entry fails' {
        New-SweepEntry -Config $script:cfg -BatchId 'B1' -StageRel 'A\First'  -RelPath 'A\First'  -Attempts 2 | Out-Null
        New-SweepEntry -Config $script:cfg -BatchId 'B1' -StageRel 'A\Second' -RelPath 'A\Second' -Attempts 2 | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            # Whichever entry the sweep reaches second finds the log locked.
            $script:records = 0
            Mock Write-PnLog {
                if ($Message -match 'condemned and DELETED') {
                    $script:records++
                    if ($script:records -gt 1) { throw 'being used by another process' }
                }
            }
            Invoke-PnCondemnedSweep -Config $c | Out-Null
            $rel = Get-PnAlbumRelease -TrackCount 1 -Bytes 10
            $left = @(@(Get-PnQuarantineEntry -Config $c) | ForEach-Object { $_.RelPath })
            [PSCustomObject]@{
                Left     = $left
                GoneCtr  = @('A\First', 'A\Second' | Where-Object { $left -notcontains $_ } | ForEach-Object {
                               Get-PnAttempt -Config $c -Key (Get-PnQuarantineAttemptKey -RelPath $_) -Phase 'quarantine' -Release $rel })
                LeftCtr  = @($left | ForEach-Object {
                               Get-PnAttempt -Config $c -Key (Get-PnQuarantineAttemptKey -RelPath $_) -Phase 'quarantine' -Release $rel })
            }
        }
        @($r.Left).Count | Should -Be 1
        @($r.GoneCtr)    | Should -Be @(0)   # the deleted one's counter went with it
        @($r.LeftCtr)    | Should -Be @(2)   # the unrecorded one kept everything
    }
}

Describe 'Housekeep runs the sweep without letting it decide the phase' {
    BeforeEach { $script:cfg = New-SweepConfig }

    It 'retires the batch and condemns in the same pass' {
        New-SweepEntry -Config $script:cfg -Attempts 2 | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $units = @([PSCustomObject]@{ Name = 'Z'; TrackCount = 0; Bytes = 0; Albums = @() })
            $m = New-PnManifest -BatchId 'B9' -Units $units -Now (Get-Date)
            Save-PnManifest -Config $c -Manifest $m
            $h = Invoke-PnHousekeepPhase -Config $c -Manifest $m
            [PSCustomObject]@{ Success = $h.Success; Entries = @(Get-PnQuarantineEntry -Config $c).Count }
        }
        $r.Success | Should -BeTrue
        $r.Entries | Should -Be 0
    }

    It 'still succeeds when the sweep throws outright' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            Mock Invoke-PnCondemnedSweep { throw 'the disk went away' }
            $units = @([PSCustomObject]@{ Name = 'Z'; TrackCount = 0; Bytes = 0; Albums = @() })
            $m = New-PnManifest -BatchId 'BA' -Units $units -Now (Get-Date)
            Save-PnManifest -Config $c -Manifest $m
            $h = Invoke-PnHousekeepPhase -Config $c -Manifest $m
            [PSCustomObject]@{ Success = $h.Success; Phase = $m.Phase }
        }
        $r.Success | Should -BeTrue
        $r.Phase   | Should -Be 'done'
    }
}

Describe 'End to end at MaxQuarantineAttempts = 2: quarantine, retry, quarantine, condemned' {
    BeforeAll {
        function New-E2EConfig {
            $root = Join-Path $TestDrive ('e' + [guid]::NewGuid().ToString('n').Substring(0, 8))
            $src  = Join-Path $root 'stack1'
            $dest = Join-Path $root 'music_download'
            $cfg = @{
                Root = $root
                BatchesDir = (Join-Path $root 'batches'); FailedDir = (Join-Path $root 'failed')
                StateDir   = (Join-Path $root 'state');   LogDir    = (Join-Path $root 'logs')
                PnInputDir = (Join-Path $root '2process'); PnOutputDir = (Join-Path $root 'processed')
                NtfyUrl = ''; BatchTargetTracks = 500; BatchMaxGB = 60
                MaxTransientAttempts = 3; MaxQuarantineAttempts = 2
                CleanEmptySourceDirs = $true; MaxAlbumDisambiguation = 20
                MaxOutputPathLength = 0; LogRetentionDays = 30; DiskMarginGB = 0
                Sources = @(@{ Name = 'stack1'; CompletedPath = $src; LocalCompletedRoot = $src })
                Destination = @{ MusicDownloadPath = $dest; LocalMusicDownloadRoot = $dest }
            }
            foreach ($d in @($cfg.BatchesDir, $cfg.FailedDir, $cfg.StateDir, $cfg.LogDir,
                             $cfg.PnInputDir, $cfg.PnOutputDir, $src, $dest)) {
                New-Item -ItemType Directory -Path $d -Force | Out-Null
            }
            # TWO albums, and the companion is load-bearing. Collect returns 'systemic'
            # -- "no outputs found under <PnOutputDir>" -- when a batch produces NOT ONE
            # output anywhere, because that means PN's output folder or its mirroring
            # changed rather than that one album failed. A batch of exactly one dropped
            # album hits that guard and never reaches the per-album quarantine at all.
            foreach ($n in @('Album', 'Keep')) {
                $alb = Join-Path $src "Artist\$n"
                New-Item -ItemType Directory -Path $alb -Force | Out-Null
                Set-Content -LiteralPath (Join-Path $alb '01.flac') -Value ('x' * 10) -NoNewline
            }
            return $cfg
        }

        function Add-E2EAlbum {
            param([hashtable]$Config, [string]$RelPath)
            $p = Join-Path ([string]$Config.Sources[0].LocalCompletedRoot) $RelPath
            New-Item -ItemType Directory -Path $p -Force | Out-Null
            Set-Content -LiteralPath (Join-Path $p '01.flac') -Value ('x' * 10) -NoNewline
        }

        function Invoke-E2ECycle {
            param([hashtable]$Config, [string[]]$Drop = @())
            return (InModuleScope PnPipeline -Parameters @{ c = $Config; d = $Drop } {
                param($c, $d)
                Mock Invoke-RestMethod { }
                $set = New-PnTransferSet -Config $c -Kind 'Local'
                $w   = New-PnWorker -Config $c -Kind 'Mock'
                $w.DropRelPaths = @($d)
                try {
                    $a = Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)
                    if (-not $a.Success) { return [PSCustomObject]@{ Assembled = $false } }
                    Invoke-PnBatchCycle -Config $c -TransferSet $set -Worker $w -Manifest $a.Manifest | Out-Null
                    return [PSCustomObject]@{ Assembled = $true; Manifest = $a.Manifest }
                }
                finally { $set.Dispose() }
            })
        }
    }

    It 'survives the first quarantine, is retried, and is condemned on the second' {
        $cfg = New-E2EConfig

        # Batch 1: the worker refuses it, Collect quarantines it, Housekeep keeps it
        # (one quarantine against a budget of two).
        Invoke-E2ECycle -Config $cfg -Drop @('_src_stack1\Artist\Album') | Out-Null
        $after1 = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c); @(Get-PnQuarantineEntry -Config $c) | ForEach-Object {
                [PSCustomObject]@{ RelPath = $_.RelPath; Attempts = $_.Attempts } }
        }
        @($after1).Count       | Should -Be 1
        @($after1)[0].Attempts | Should -Be 1

        # Batch 2: the retry source offers it, and the worker refuses it again. A fresh
        # album on the stack rides along so the batch produces SOME output -- without one,
        # Collect reports the whole tree gone ('systemic') instead of quarantining.
        Add-E2EAlbum -Config $cfg -RelPath 'Artist\Fresh'
        Invoke-E2ECycle -Config $cfg -Drop @('_src_retry\Artist\Album') | Out-Null
        $after2 = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            [PSCustomObject]@{
                Entries = @(Get-PnQuarantineEntry -Config $c).Count
                # The whole tree, so a husk left behind would show here too.
                Left    = @(Get-ChildItem -LiteralPath $c.FailedDir -Recurse -Force `
                                          -ErrorAction SilentlyContinue).Count
                Counter = (Get-PnAttempt -Config $c `
                              -Key (Get-PnQuarantineAttemptKey -RelPath 'Artist\Album') `
                              -Phase 'quarantine' -Release (Get-PnAlbumRelease -TrackCount 1 -Bytes 10))
            }
        }
        # ZERO, NOT TWO, and that is the point of the fix. The counter is cleared with the
        # album it counted: leaving it would grow state\ by a file per dead album, and
        # would condemn a LATER download of the same album on sight, because the same
        # tracks and bytes resolve to the same release key.
        $after2.Counter | Should -Be 0
        $after2.Entries | Should -Be 0
        $after2.Left    | Should -Be 0

        # THE LOG IS NOW THE ONLY RECORD THAT THE BUDGET WAS REACHED, so it is what the
        # count is asserted from. It is also all that is left of the album.
        $named = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            @(Get-ChildItem -LiteralPath $c.LogDir -Filter '*.log' |
              ForEach-Object { Get-Content -LiteralPath $_.FullName } |
              Where-Object { $_ -match 'condemned and DELETED' -and $_ -match 'Artist\\Album' -and
                             $_ -match '2 quarantine\(s\) against a budget of 2' }).Count
        }
        $named | Should -BeGreaterThan 0
    }
}
