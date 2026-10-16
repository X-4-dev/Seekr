<#
    A batch-level failure stops the pipeline; it never fills failed\ (2.52.0).

    THE INCIDENT (2026-10-05 to 10-07, WIN-21GIN19L4E0). Platinum Notes came up zoomed but
    short of full screen, so every ADD FOLDER click missed. The Process phase quarantined two
    whole batches (466 and 620 albums), copying 74 GB into failed\ until C: filled, and
    charged each album a strike the next outage would have turned into a deletion.

    Operator's rules:
      * "PN outages should just stop the pipeline. It shouldn't be copying data or deleting it."
      * One or two albums still go through failed\ -> retry -> delete.
      * A whole batch, or more than a few albums, is a pipeline failure: the albums stay in
        the inbox (PnInputDir) or the outbox (PnOutputDir) and processing stops.
      * Nothing stays in failed\ for too long.

    Process is covered in NeverStarted.Tests.ps1; this file covers Collect, Ship, the
    failed\ age limit and the `retry -Batch` that brings an outage-quarantined batch back.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-BfConfig {
        $root = Join-Path $TestDrive ('bf' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $cfg = @{
            Root                  = $root
            BatchesDir            = (Join-Path $root 'batches')
            FailedDir             = (Join-Path $root 'failed')
            StateDir              = (Join-Path $root 'state')
            LogDir                = (Join-Path $root 'logs')
            PnInputDir            = (Join-Path $root '2process')
            PnOutputDir           = (Join-Path $root 'processed')
            NtfyUrl               = 'http://127.0.0.1:9/x'
            MaxTransientAttempts  = 1
            MaxQuarantineAttempts = 2
            OutputRecheckMs       = 1
            PnErrorLogPath        = (Join-Path $root 'no-pn-log.xml')
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $cfg[$k] -Force | Out-Null
        }
        return $cfg
    }

    # $Count one-track albums from stack1, staged in the inbox; the first $Mastered of them
    # also have their output in the outbox. The LAST $Retry of them come from the retry
    # source instead. Returns the manifest at $Phase.
    function New-BfBatch {
        param([hashtable]$Config, [string]$BatchId, [int]$Count, [int]$Mastered, [string]$Phase, [int]$Retry = 0)
        return (InModuleScope PnPipeline -Parameters @{ c = $Config; id = $BatchId; n = $Count; done = $Mastered; ph = $Phase; rt = $Retry } {
            param($c, $id, $n, $done, $ph, $rt)
            $list = foreach ($i in 1..$n) {
                $rel   = "Artist\Album $i"
                $src   = if ($i -gt ($n - $rt)) { $script:PnRetrySource } else { 'stack1' }
                $stage = Get-PnStageRelPath -Source $src -RelPath $rel
                $in    = [System.IO.Path]::Combine($c.PnInputDir, $stage)
                New-Item -ItemType Directory -Path $in -Force | Out-Null
                Set-Content -LiteralPath ([System.IO.Path]::Combine($in, '01.mp3')) -Value 'a' -NoNewline
                if ($i -le $done) {
                    $out = [System.IO.Path]::Combine($c.PnOutputDir, $stage)
                    New-Item -ItemType Directory -Path $out -Force | Out-Null
                    Set-Content -LiteralPath ([System.IO.Path]::Combine($out, '01_pn.mp3')) -Value 'b' -NoNewline
                }
                [PSCustomObject]@{ RelPath = $rel; TrackCount = 1; Bytes = [long]1; Source = $src }
            }
            $m = New-PnManifest -BatchId $id -Now (Get-Date) -Units @(
                [PSCustomObject]@{ Name = 'Artist'; TrackCount = $n; Bytes = [long]$n; OldestWrite = (Get-Date); Albums = @($list) })
            $m.Phase = $ph
            Save-PnManifest -Config $c -Manifest $m
            $m
        })
    }

    function Get-BfFailedFiles {
        param([hashtable]$Config)
        return @(Get-ChildItem -LiteralPath $Config.FailedDir -Recurse -File -Force -ErrorAction SilentlyContinue)
    }

    # A destination that refuses every album except those named in $Ok.
    function New-BfTransfer {
        param([string[]]$Ok = @())
        $t = [PSCustomObject]@{ Ok = $Ok }
        $t | Add-Member -MemberType ScriptMethod -Name PushAlbums -Value {
            param([object[]]$Items, [scriptblock]$OnItemDone)
            $n = 0
            foreach ($i in @($Items)) {
                $n++
                $good = $this.Ok -contains [string]$i.RelPath
                if ($OnItemDone) { & $OnItemDone $n @($Items).Count $i $good }
                [PSCustomObject]@{ RelPath = $i.RelPath; Key = $i.Key; Success = $good
                                   Reason = $(if ($good) { '' } else { 'destination unreachable' }) }
            }
        }
        return $t
    }
}

Describe 'Collect: more than a few short albums is a pipeline failure' {
    It 'stops, quarantines nothing and leaves every album where it is' {
        $cfg = New-BfConfig
        $m = New-BfBatch -Config $cfg -BatchId 'C1' -Count 12 -Mastered 1 -Phase 'processed'

        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg; m = $m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            $res = Invoke-PnCollectPhase -Config $c -Manifest $m
            [PSCustomObject]@{ Outcome = $res.Outcome; Phase = $m.Phase
                               Statuses = @(@($m.Albums) | ForEach-Object { [string]$_.Status } | Select-Object -Unique) }
        }

        $r.Outcome  | Should -Be 'systemic'
        $r.Phase    | Should -Be 'processed'
        $r.Statuses | Should -Be @('pending')
        Get-BfFailedFiles -Config $cfg | Should -BeNullOrEmpty
        @(Get-ChildItem -LiteralPath $cfg.PnInputDir -Recurse -File | Where-Object Name -ne '.pn-batch.json').Count | Should -Be 12 -Because 'the inbox is untouched'
    }

    It 'still quarantines one or two short albums, as before' {
        $cfg = New-BfConfig
        $m = New-BfBatch -Config $cfg -BatchId 'C2' -Count 12 -Mastered 10 -Phase 'processed'

        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg; m = $m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            $res = Invoke-PnCollectPhase -Config $c -Manifest $m
            [PSCustomObject]@{ Outcome = $res.Outcome
                               Quarantined = @(@($m.Albums) | Where-Object { $_.Status -eq 'quarantined' }).Count }
        }

        $r.Outcome     | Should -Be 'ok'
        $r.Quarantined | Should -Be 2
    }
}

Describe 'Collect: retried albums do not count toward MaxBatchQuarantines' {
    # 2026-10-13, batch 2026-10-13T170659. The batch before quarantined 7 albums; 5 came
    # back through the retry source and Platinum Notes refused them again, alongside 6 new
    # ones. 11 > 10 stopped the pipeline as an outage, and every watchdog restart re-judged
    # the same 11 -- the stop the threshold exists for never happened. A retried album has
    # already failed on its own once; failing again is evidence about the album, not the box.
    It 'quarantines 6 new and 5 retried short albums instead of stopping' {
        $cfg = New-BfConfig
        $m = New-BfBatch -Config $cfg -BatchId 'RC1' -Count 20 -Mastered 9 -Retry 5 -Phase 'processed'

        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg; m = $m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            $res = Invoke-PnCollectPhase -Config $c -Manifest $m
            [PSCustomObject]@{ Outcome = $res.Outcome
                               Quarantined = @(@($m.Albums) | Where-Object { $_.Status -eq 'quarantined' }).Count }
        }

        $r.Outcome     | Should -Be 'ok'
        $r.Quarantined | Should -Be 11
    }

    It 'still stops when the albums not retried are more than MaxBatchQuarantines' {
        $cfg = New-BfConfig
        $m = New-BfBatch -Config $cfg -BatchId 'RC2' -Count 20 -Mastered 4 -Retry 5 -Phase 'processed'

        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg; m = $m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            $res = Invoke-PnCollectPhase -Config $c -Manifest $m
            [PSCustomObject]@{ Outcome = $res.Outcome; Message = $res.Message
                               Statuses = @(@($m.Albums) | ForEach-Object { [string]$_.Status } | Select-Object -Unique) }
        }

        $r.Outcome  | Should -Be 'systemic'
        $r.Message  | Should -BeLike '*16 album(s)*5 of them retried*'
        $r.Statuses | Should -Be @('pending')
        Get-BfFailedFiles -Config $cfg | Should -BeNullOrEmpty
    }

    # 2026-10-16, batches 2026-10-16T043627 and 2026-10-16T051756. Both pipelines drained
    # their sources; the next batch on each was only the 6 / 7 albums the batch before had
    # quarantined. PN refused the same tracks, every album came back short, and until 2.53.1
    # the whole-batch rule called that an outage and stopped every restart until morning.
    It 'quarantines a batch made only of retried albums that all come back short' {
        $cfg = New-BfConfig
        $m = New-BfBatch -Config $cfg -BatchId 'RC3' -Count 6 -Mastered 0 -Retry 6 -Phase 'processed'
        # PN mastered something (the night's albums had 21 of 26 etc.), so this is not the
        # "no outputs anywhere" stop that runs before the count.
        $other = Join-Path $cfg.PnOutputDir 'elsewhere'
        New-Item -ItemType Directory -Path $other -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $other '01_pn.mp3') -Value 'b' -NoNewline

        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg; m = $m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            $res = Invoke-PnCollectPhase -Config $c -Manifest $m
            [PSCustomObject]@{ Outcome = $res.Outcome
                               Quarantined = @(@($m.Albums) | Where-Object { $_.Status -eq 'quarantined' }).Count }
        }

        $r.Outcome     | Should -Be 'ok'
        $r.Quarantined | Should -Be 6
    }

    It 'still stops a retry-only batch when Platinum Notes mastered nothing at all' {
        $cfg = New-BfConfig
        $m = New-BfBatch -Config $cfg -BatchId 'RC5' -Count 6 -Mastered 0 -Retry 6 -Phase 'processed'

        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg; m = $m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            (Invoke-PnCollectPhase -Config $c -Manifest $m).Outcome
        }

        $r | Should -Be 'systemic'
        Get-BfFailedFiles -Config $cfg | Should -BeNullOrEmpty
    }

    It 'still stops when every album not retried comes back short' {
        $cfg = New-BfConfig
        # Albums 1-3 new, 4-6 retried, none mastered: all three new albums short. 6 short
        # is under the limit, so this is the whole-batch rule, and the line must say so.
        $m = New-BfBatch -Config $cfg -BatchId 'RC4' -Count 6 -Mastered 0 -Retry 3 -Phase 'processed'
        $other = Join-Path $cfg.PnOutputDir 'elsewhere'
        New-Item -ItemType Directory -Path $other -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $other '01_pn.mp3') -Value 'b' -NoNewline

        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg; m = $m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            $res = Invoke-PnCollectPhase -Config $c -Manifest $m
            [PSCustomObject]@{ Outcome = $res.Outcome
                               Log = (@(Get-ChildItem -LiteralPath $c.LogDir -Filter 'pipeline-*.log' |
                                          ForEach-Object { Get-Content -LiteralPath $_.FullName -Raw }) -join "`n") }
        }

        $r.Outcome | Should -Be 'systemic'
        $r.Log     | Should -Match 'A whole batch of more than 2 album\(s\) failing'
        $r.Log     | Should -Not -Match 'More than MaxBatchQuarantines' -Because '6 short, 3 of them retried, is under the limit of 10'
        Get-BfFailedFiles -Config $cfg | Should -BeNullOrEmpty
    }
}

Describe 'Ship: a batch the destination refuses stays in the outbox' {
    It 'stops after the give-up instead of quarantining every album' {
        $cfg = New-BfConfig
        $m = New-BfBatch -Config $cfg -BatchId 'S1' -Count 12 -Mastered 12 -Phase 'collected'

        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg; m = $m; t = (New-BfTransfer) } {
            param($c, $m, $t)
            Mock Invoke-RestMethod { }
            $res = Invoke-PnShipPhase -Config $c -Transfer $t -Manifest $m
            [PSCustomObject]@{ Outcome = $res.Outcome; Phase = $m.Phase
                               Statuses = @(@($m.Albums) | ForEach-Object { [string]$_.Status } | Select-Object -Unique) }
        }

        $r.Outcome  | Should -Be 'systemic'
        $r.Phase    | Should -Be 'collected'
        $r.Statuses | Should -Be @('pending')
        Get-BfFailedFiles -Config $cfg | Should -BeNullOrEmpty
        @(Get-ChildItem -LiteralPath $cfg.PnOutputDir -Recurse -File).Count | Should -Be 12 -Because 'the outbox is untouched'
    }

    It 'ships the batch on the next pass once the destination answers' {
        $cfg = New-BfConfig
        $m = New-BfBatch -Config $cfg -BatchId 'S2' -Count 12 -Mastered 12 -Phase 'collected'
        $all = @(1..12 | ForEach-Object { "Artist\Album $_" })

        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg; m = $m; down = (New-BfTransfer); up = (New-BfTransfer -Ok $all) } {
            param($c, $m, $down, $up)
            Mock Invoke-RestMethod { }
            $one = Invoke-PnShipPhase -Config $c -Transfer $down -Manifest $m
            $two = Invoke-PnShipPhase -Config $c -Transfer $up   -Manifest $m
            [PSCustomObject]@{ One = $one.Outcome; Two = $two.Outcome
                               Statuses = @(@($m.Albums) | ForEach-Object { [string]$_.Status } | Select-Object -Unique) }
        }

        $r.One      | Should -Be 'systemic'
        $r.Two      | Should -Be 'ok'
        $r.Statuses | Should -Be @('shipped')
    }

    It 'still quarantines one album the destination refuses' {
        $cfg = New-BfConfig
        $m = New-BfBatch -Config $cfg -BatchId 'S3' -Count 3 -Mastered 3 -Phase 'collected'

        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg; m = $m; t = (New-BfTransfer -Ok @('Artist\Album 1', 'Artist\Album 2')) } {
            param($c, $m, $t)
            Mock Invoke-RestMethod { }
            $res = Invoke-PnShipPhase -Config $c -Transfer $t -Manifest $m
            [PSCustomObject]@{ Outcome = $res.Outcome
                               Quarantined = @(@($m.Albums) | Where-Object { $_.Status -eq 'quarantined' } | ForEach-Object { $_.RelPath }) }
        }

        $r.Outcome     | Should -Be 'ok'
        $r.Quarantined | Should -Be @('Artist\Album 3')
    }

    It 'stops before sending when more than a few albums lost their output after Collect' {
        $cfg = New-BfConfig
        $m = New-BfBatch -Config $cfg -BatchId 'S4' -Count 12 -Mastered 1 -Phase 'collected'

        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg; m = $m; t = (New-BfTransfer -Ok @('Artist\Album 1')) } {
            param($c, $m, $t)
            Mock Invoke-RestMethod { }
            $res = Invoke-PnShipPhase -Config $c -Transfer $t -Manifest $m
            [PSCustomObject]@{ Outcome = $res.Outcome
                               Statuses = @(@($m.Albums) | ForEach-Object { [string]$_.Status } | Select-Object -Unique) }
        }

        $r.Outcome  | Should -Be 'systemic'
        $r.Statuses | Should -Be @('pending')
        Get-BfFailedFiles -Config $cfg | Should -BeNullOrEmpty
    }
}

Describe 'Nothing stays in failed\ for long' {
    BeforeEach {
        $script:cfg = New-BfConfig
        # Two entries, each with one strike: one quarantined 100 h ago, one an hour ago.
        foreach ($e in @(@{ Name = 'Old'; Hours = 100 }, @{ Name = 'New'; Hours = 1 })) {
            $base = Join-Path $script:cfg.FailedDir "B0\_src_stack1\Artist\$($e.Name)"
            New-Item -ItemType Directory -Path (Join-Path $base 'input'), (Join-Path $base 'output') -Force | Out-Null
            Set-Content -LiteralPath (Join-Path $base 'input\01.mp3') -Value 'a' -NoNewline
            @{ RelPath = "Artist\$($e.Name)"; Source = 'stack1'; Reason = 'expected 1, found 0'; Permanent = $false
               QuarantinedUtc = [datetime]::UtcNow.AddHours(-$e.Hours).ToString('o') } |
                ConvertTo-Json | Set-Content -LiteralPath (Join-Path $base 'verdict.json')
        }
    }

    It 'deletes an entry older than FailedMaxAgeHours that still had a retry left' {
        $script:cfg.FailedMaxAgeHours = 72
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            Invoke-PnCondemnedSweep -Config $c
        }
        $r.Removed | Should -Be 1
        Test-Path (Join-Path $script:cfg.FailedDir 'B0\_src_stack1\Artist\Old') | Should -BeFalse
        Test-Path (Join-Path $script:cfg.FailedDir 'B0\_src_stack1\Artist\New') | Should -BeTrue
    }

    It 'keeps both when the limit is off' {
        $script:cfg.FailedMaxAgeHours = 0
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            Invoke-PnCondemnedSweep -Config $c
        }
        $r.Removed | Should -Be 0
    }
}

Describe 'retry -Batch brings an outage-quarantined batch back from the inbox' {
    It 'restores Process quarantines with whole input, removes their failed\ copy and strike, and leaves the rest' {
        $cfg = New-BfConfig
        $m = New-BfBatch -Config $cfg -BatchId 'R1' -Count 4 -Mastered 0 -Phase 'staged'

        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg; m = $m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            # As 2.51 left batch 2026-10-07T123953: albums 1-3 quarantined by the Process
            # phase; album 4 by Stage (MAX_PATH, 'pulled'); album 3's input lost a track.
            foreach ($i in 1..3) {
                Move-PnAlbumToFailed -Config $c -Manifest $m -RelPath "Artist\Album $i" -Source 'stack1' `
                    -Reason 'Platinum Notes never produced any output for this batch'
                Set-PnAlbumStatus -Config $c -Manifest $m -RelPath "Artist\Album $i" -Source 'stack1' -Status 'quarantined'
            }
            $m.Phase = 'pulled'
            Set-PnAlbumStatus -Config $c -Manifest $m -RelPath 'Artist\Album 4' -Source 'stack1' -Status 'quarantined'
            $m.Phase = 'staged'
            Save-PnManifest -Config $c -Manifest $m
            Remove-Item -LiteralPath ([System.IO.Path]::Combine($c.PnInputDir, '_src_stack1\Artist\Album 3\01.mp3'))

            $rq = Restore-PnProcessQuarantine -Config $c -Manifest $m
            $key = { param($n) Get-PnAttempt -Config $c -Key (Get-PnQuarantineAttemptKey -RelPath "Artist\Album $n") `
                                   -Phase 'quarantine' -Release (Get-PnAlbumRelease -TrackCount 1 -Bytes 1) }
            [PSCustomObject]@{
                Restored = $rq.Restored; Skipped = $rq.Skipped
                Statuses = @(@($m.Albums) | ForEach-Object { [string]$_.Status })
                Strike1  = (& $key 1); Strike3 = (& $key 3)
                Entry1   = (Test-Path ([System.IO.Path]::Combine($c.FailedDir, 'R1\_src_stack1\Artist\Album 1')))
                Entry3   = (Test-Path ([System.IO.Path]::Combine($c.FailedDir, 'R1\_src_stack1\Artist\Album 3')))
                Saved    = (Get-PnManifest -Config $c -BatchId 'R1').Albums[0].Status
            }
        }

        $r.Restored | Should -Be 2
        $r.Skipped  | Should -Be 1
        $r.Statuses | Should -Be @('pending', 'pending', 'quarantined', 'quarantined')
        $r.Strike1  | Should -Be 0 -Because 'the outage strike is taken back'
        $r.Entry1   | Should -BeFalse -Because 'the failed\ duplicate goes, so the retry source cannot offer it too'
        $r.Strike3  | Should -Be 1 -Because 'an album it could not restore keeps its record'
        $r.Entry3   | Should -BeTrue
        $r.Saved    | Should -Be 'pending' -Because 'the manifest is saved'
    }

    It 'rewinds a batch Collect stopped back to Process, through the operator command' {
        $root    = Join-Path $TestDrive 'cmd'
        $cfgPath = Join-Path $TestDrive 'cmd.psd1'
        @"
@{
    Root              = '$root'
    DownloadSession   = 'x'
    CompletedPath     = '/completed'
    MusicDownloadPath = '/music_download'
    PnExePath         = 'C:\nope.exe'
    PnInputDir        = '$(Join-Path $root '2process')'
    PnOutputDir       = '$(Join-Path $root 'processed')'
    NtfyUrl           = 'http://127.0.0.1:9/x'
}
"@ | Set-Content -Path $cfgPath -Encoding UTF8
        $cfg = InModuleScope PnPipeline -Parameters @{ p = $cfgPath } { param($p) Get-PnConfig -Path $p }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $cfg[$k] -Force | Out-Null
        }
        New-BfBatch -Config $cfg -BatchId 'R2' -Count 12 -Mastered 1 -Phase 'processed' | Out-Null

        Invoke-PnCommand -ConfigPath $cfgPath -Command 'retry' -Batch 'R2' | Out-Null

        $phase = InModuleScope PnPipeline -Parameters @{ c = $cfg } { param($c) (Get-PnManifest -Config $c -BatchId 'R2').Phase }
        $phase | Should -Be 'staged'
    }
}

Describe 'Test-PnMassQuarantine: more than a few, or a whole batch of more than two' {
    It 'answers <Expected> for <Count> of <Total> at MaxBatchQuarantines 10' -TestCases @(
        @{ Count = 2;  Total = 500; Expected = $false }
        @{ Count = 10; Total = 500; Expected = $false }
        @{ Count = 11; Total = 500; Expected = $true }
        @{ Count = 1;  Total = 1;   Expected = $false }
        @{ Count = 2;  Total = 2;   Expected = $false }
        @{ Count = 3;  Total = 3;   Expected = $true }
        @{ Count = 2;  Total = 3;   Expected = $false }
        @{ Count = 5;  Total = 0;   Expected = $false }
    ) {
        param($Count, $Total, $Expected)
        InModuleScope PnPipeline -Parameters @{ n = $Count; t = $Total } {
            param($n, $t)
            Test-PnMassQuarantine -Config @{ MaxBatchQuarantines = 10 } -Count $n -Total $t
        } | Should -Be $Expected
    }

    # Retried albums (-Retried short of -RetriedTotal in the batch) count toward neither
    # rule since 2.53.1: the whole-batch rule is over the albums not retried. A PN that
    # masters nothing at all is Collect's "no outputs found" stop, before this is asked.
    It 'answers <Expected> for <Count> of <Total> with <Retried> of <RetriedTotal> retried' -TestCases @(
        @{ Count = 11; Retried = 5;  RetriedTotal = 5;  Total = 551; Expected = $false }
        @{ Count = 15; Retried = 5;  RetriedTotal = 5;  Total = 551; Expected = $false }
        @{ Count = 16; Retried = 5;  RetriedTotal = 5;  Total = 551; Expected = $true }
        @{ Count = 11; Retried = 0;  RetriedTotal = 5;  Total = 551; Expected = $true }
        @{ Count = 3;  Retried = 3;  RetriedTotal = 3;  Total = 3;   Expected = $false }
        @{ Count = 6;  Retried = 6;  RetriedTotal = 6;  Total = 6;   Expected = $false }
        @{ Count = 12; Retried = 12; RetriedTotal = 12; Total = 12;  Expected = $false }
        @{ Count = 2;  Retried = 2;  RetriedTotal = 2;  Total = 2;   Expected = $false }
        @{ Count = 6;  Retried = 3;  RetriedTotal = 3;  Total = 6;   Expected = $true }
        @{ Count = 5;  Retried = 2;  RetriedTotal = 3;  Total = 6;   Expected = $true }
        @{ Count = 4;  Retried = 3;  RetriedTotal = 3;  Total = 6;   Expected = $false }
        @{ Count = 4;  Retried = 2;  RetriedTotal = 4;  Total = 6;   Expected = $false }
    ) {
        param($Count, $Retried, $RetriedTotal, $Total, $Expected)
        InModuleScope PnPipeline -Parameters @{ n = $Count; r = $Retried; rt = $RetriedTotal; t = $Total } {
            param($n, $r, $rt, $t)
            Test-PnMassQuarantine -Config @{ MaxBatchQuarantines = 10 } -Count $n -Retried $r -Total $t -RetriedTotal $rt
        } | Should -Be $Expected
    }
}

Describe 'Ship: a small batch the destination refuses whole also stays in the outbox' {
    It 'stops for three of three refused, under MaxBatchQuarantines' {
        $cfg = New-BfConfig
        $m = New-BfBatch -Config $cfg -BatchId 'S5' -Count 3 -Mastered 3 -Phase 'collected'

        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg; m = $m; t = (New-BfTransfer) } {
            param($c, $m, $t)
            Mock Invoke-RestMethod { }
            $res = Invoke-PnShipPhase -Config $c -Transfer $t -Manifest $m
            [PSCustomObject]@{ Outcome = $res.Outcome
                               Statuses = @(@($m.Albums) | ForEach-Object { [string]$_.Status } | Select-Object -Unique) }
        }

        $r.Outcome  | Should -Be 'systemic'
        $r.Statuses | Should -Be @('pending')
        Get-BfFailedFiles -Config $cfg | Should -BeNullOrEmpty
    }
}

Describe 'The age limit never deletes a backlog the retry source is still draining' {
    It 'keeps an old entry when the batch being retired carried retry albums' {
        $cfg = New-BfConfig
        $cfg.FailedMaxAgeHours = 72
        $base = Join-Path $cfg.FailedDir 'B0\_src_stack1\Artist\Old'
        New-Item -ItemType Directory -Path (Join-Path $base 'input'), (Join-Path $base 'output') -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $base 'input\01.mp3') -Value 'a' -NoNewline
        @{ RelPath = 'Artist\Old'; Source = 'stack1'; Reason = 'x'; Permanent = $false
           QuarantinedUtc = [datetime]::UtcNow.AddHours(-100).ToString('o') } |
            ConvertTo-Json | Set-Content -LiteralPath (Join-Path $base 'verdict.json')

        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $draining = [PSCustomObject]@{ BatchId = 'B9'; Albums = @(
                [PSCustomObject]@{ RelPath = 'Other\Album'; Source = 'retry'; Status = 'shipped'; TrackCount = 1; Bytes = [long]1 }) }
            $idle = [PSCustomObject]@{ BatchId = 'B10'; Albums = @(
                [PSCustomObject]@{ RelPath = 'New\Album'; Source = 'stack1'; Status = 'shipped'; TrackCount = 1; Bytes = [long]1 }) }
            [PSCustomObject]@{
                Draining = (Invoke-PnCondemnedSweep -Config $c -Manifest $draining).Removed
                Idle     = (Invoke-PnCondemnedSweep -Config $c -Manifest $idle).Removed
            }
        }
        $r.Draining | Should -Be 0 -Because 'the retry source is still working through failed\'
        $r.Idle     | Should -Be 1 -Because 'a batch that took no retry albums means nothing is picking it'
    }
}

Describe 'A rewind does not keep output Platinum Notes may have left half-written' {
    It 'Collect marks its short albums, and the rewind clears only their outputs' {
        $cfg = New-BfConfig
        $m = New-BfBatch -Config $cfg -BatchId 'W1' -Count 12 -Mastered 1 -Phase 'processed'
        # Album 2 has a (pretend half-written) output, but the album is still short: two tracks.
        $out2 = Join-Path $cfg.PnOutputDir '_src_stack1\Artist\Album 2'
        New-Item -ItemType Directory -Path $out2 -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $out2 '01_pn.mp3') -Value 'trunc' -NoNewline
        $m.Albums[1].TrackCount = 2
        # Its input is whole -- both tracks -- or the gate would refuse to clear the output
        # as the only copy left (SuspectOutput, 2.53.0).
        Set-Content -LiteralPath (Join-Path $cfg.PnInputDir '_src_stack1\Artist\Album 2\02.mp3') -Value 'b' -NoNewline

        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg; m = $m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            $res = Invoke-PnCollectPhase -Config $c -Manifest $m
            $marked = @(@($m.Albums) | Where-Object { $_.PSObject.Properties['RedoOutput'] }).Count
            $saved  = Get-PnManifest -Config $c -BatchId 'W1'
            $n = Reset-PnSuspectOutput -Config $c -Manifest $saved
            [PSCustomObject]@{ Outcome = $res.Outcome; Marked = $marked; Cleared = $n
                               Left = @(@($saved.Albums) | Where-Object { $_.PSObject.Properties['RedoOutput'] }).Count }
        }

        $r.Outcome | Should -Be 'systemic'
        $r.Marked  | Should -Be 11
        $r.Cleared | Should -Be 11
        $r.Left    | Should -Be 0
        Test-Path $out2 | Should -BeFalse -Because 'the half-written file must not survive into the re-run'
        Test-Path (Join-Path $cfg.PnOutputDir '_src_stack1\Artist\Album 1\01_pn.mp3') | Should -BeTrue -Because 'complete output is kept'
        Test-Path (Join-Path $cfg.PnInputDir '_src_stack1\Artist\Album 2\01.mp3') | Should -BeTrue -Because 'the inbox is never touched'
    }
}
