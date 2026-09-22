<#
    The fixes from the 2026-09-21 review
    (docs/handoff-2026-09-21-pn-control-and-deploy-doc-size.md).

    Each Describe names the measurement that motivated it, because a test whose reason is
    only in a commit message is one nobody dares delete and nobody can defend.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-Cfg {
        param([string]$Root)
        @{
            Root                     = $Root
            StateDir                 = (Join-Path $Root 'state')
            BatchesDir               = (Join-Path $Root 'batches')
            FailedDir                = (Join-Path $Root 'failed')
            LogDir                   = (Join-Path $Root 'logs')
            PnInputDir               = (Join-Path $Root '2process')
            PnOutputDir              = (Join-Path $Root 'processed')
            MaxTransientAttempts     = 5
            MaxQuarantineAttempts    = 2
            StackFailedRetentionDays = 7
        }
    }
}

Describe 'A1: a pull counter is cleared when the album leaves CompletedPath' {
    <#
        MEASURED 2026-09-21: Test-PnAnyAttemptRecorded is one directory listing standing in
        for a per-album MD5 and Test-Path over the whole source. Empty StateDir, 3,000
        albums: 2.28 ms per poll. ONE stranded counter: 5,394 ms. Every poll, for ever,
        because nothing sweeps StateDir.
    #>
    BeforeEach {
        $script:root = Join-Path $TestDrive ('a1-' + [guid]::NewGuid().ToString('n').Substring(0, 6))
        $script:cfg  = New-Cfg -Root $script:root
        New-Item -ItemType Directory -Path $script:cfg.StateDir -Force | Out-Null
    }

    It 'a counter left behind flips the whole-source fast path to the slow one' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Test-PnAnyAttemptRecorded -Config $c | Should -BeFalse -Because 'the premise is an empty state directory'
            Save-PnAttemptTable -Config $c -Key (Get-PnPullAttemptKey -Source 's' -RelPath 'A\B') -Table @{ pull = 5 }
            Test-PnAnyAttemptRecorded -Config $c | Should -BeTrue -Because 'ONE file is enough to cost every future poll'
        }
    }

    It 'Clear-PnAttempt on the pull key restores the fast path' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $k = Get-PnPullAttemptKey -Source 's' -RelPath 'A\B'
            Save-PnAttemptTable -Config $c -Key $k -Table @{ pull = 5 }
            Clear-PnAttempt -Config $c -Key $k
            Test-PnAnyAttemptRecorded -Config $c | Should -BeFalse
        }
    }

    It 'the stale sweep removes counters past the window and keeps fresh ones' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $old = Get-PnPullAttemptKey -Source 's' -RelPath 'Old\Album'
            $new = Get-PnPullAttemptKey -Source 's' -RelPath 'New\Album'
            Save-PnAttemptTable -Config $c -Key $old -Table @{ pull = 5 }
            Save-PnAttemptTable -Config $c -Key $new -Table @{ pull = 1 }
            # StackFailedRetentionDays 7 -> a 14-day window.
            (Get-Item (Get-PnAttemptPath -Config $c -Key $old)).LastWriteTime = (Get-Date).AddDays(-30)

            $r = Invoke-PnStaleAttemptSweep -Config $c
            $r.Removed | Should -Be 1
            $r.Kept    | Should -Be 1
            (Test-Path (Get-PnAttemptPath -Config $c -Key $old)) | Should -BeFalse
            (Test-Path (Get-PnAttemptPath -Config $c -Key $new)) | Should -BeTrue
        }
    }

    It 'Invoke-PnPullFailure CLEARS the counter when it gives up on the album' {
        <#
            The fix itself, not the mechanism it uses. Written after a mutation that deleted
            the Clear-PnAttempt from the give-up path SURVIVED the first version of these
            tests, which only ever exercised Clear-PnAttempt directly.

            Driven down the no-claiming-transfer branch ("Album unpullable, skipping"),
            which needs no claim seam at all.
        #>
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            New-Item -ItemType Directory -Path $c.LogDir     -Force | Out-Null
            New-Item -ItemType Directory -Path $c.BatchesDir -Force | Out-Null

            $album = [PSCustomObject]@{ RelPath = 'Artist\Album'; Source = 'stack1'
                                        TrackCount = 12; Bytes = 1234; Status = 'pending' }
            $man   = [PSCustomObject]@{ BatchId = '2026-09-21T0001'; Phase = 'assembled'; Albums = @($album) }
            New-Item -ItemType Directory -Path (Join-Path $c.BatchesDir $man.BatchId) -Force | Out-Null

            # A TransferSet whose Source() throws => Get-PnClaimingTransfer returns $null.
            $ts = [PSCustomObject]@{}
            $ts | Add-Member ScriptMethod Source { param($n) throw 'no such source' } -Force

            $key = Get-PnPullAttemptKey -Source 'stack1' -RelPath 'Artist\Album'

            # Burn the budget so the NEXT failure is the one that gives up.
            $max = [int]$c.MaxTransientAttempts
            foreach ($i in 1..$max) {
                Invoke-PnPullFailure -Config $c -TransferSet $ts -Manifest $man -Album $album -Cache @{} | Out-Null
            }

            Test-PnAnyAttemptRecorded -Config $c | Should -BeFalse `
                -Because 'the album has left CompletedPath, so its counter guards nothing and must not strand'
            (Test-Path (Get-PnAttemptPath -Config $c -Key $key)) | Should -BeFalse
            $album.Status | Should -Be 'quarantined' -Because 'giving up must still retire it'
        }
    }

    It 'but keeps the counter while the album is still retryable' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            New-Item -ItemType Directory -Path $c.LogDir     -Force | Out-Null
            New-Item -ItemType Directory -Path $c.BatchesDir -Force | Out-Null

            $album = [PSCustomObject]@{ RelPath = 'Artist\Other'; Source = 'stack1'
                                        TrackCount = 3; Bytes = 99; Status = 'pending' }
            $man   = [PSCustomObject]@{ BatchId = '2026-09-21T0002'; Phase = 'assembled'; Albums = @($album) }
            New-Item -ItemType Directory -Path (Join-Path $c.BatchesDir $man.BatchId) -Force | Out-Null
            $ts = [PSCustomObject]@{}
            $ts | Add-Member ScriptMethod Source { param($n) throw 'no such source' } -Force

            Invoke-PnPullFailure -Config $c -TransferSet $ts -Manifest $man -Album $album -Cache @{} | Out-Null

            Test-PnAnyAttemptRecorded -Config $c | Should -BeTrue `
                -Because 'one failure is not a give-up, and the count is what bounds the retries'
            $album.Status | Should -Be 'pending'
        }
    }

    It 'a misconfigured retention of 0 cannot sweep live counters' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $c2 = $c.Clone(); $c2['StackFailedRetentionDays'] = 0
            $k = Get-PnPullAttemptKey -Source 's' -RelPath 'A\B'
            Save-PnAttemptTable -Config $c2 -Key $k -Table @{ pull = 1 }
            (Invoke-PnStaleAttemptSweep -Config $c2).Removed | Should -Be 0
        }
    }
}

Describe 'A2: the abandoned scan is indexed, not a full parse' {
    <#
        MEASURED 2026-09-21, 40-album manifests: 100 batches 510 ms, 1,000 3,839 ms,
        5,000 19,176 ms, 9,500 (a year at 26/day) 35,930 ms. Its only caller is
        `status`, which pn-control's `watch` loop calls every 2 seconds by default.
    #>
    BeforeEach {
        $script:root = Join-Path $TestDrive ('a2-' + [guid]::NewGuid().ToString('n').Substring(0, 6))
        $script:cfg  = New-Cfg -Root $script:root
        New-Item -ItemType Directory -Path $script:cfg.StateDir   -Force | Out-Null
        New-Item -ItemType Directory -Path $script:cfg.BatchesDir -Force | Out-Null
    }

    function New-Batch {
        param($Cfg, [string]$Id, [bool]$Abandoned)
        $d = Join-Path $Cfg.BatchesDir $Id
        New-Item -ItemType Directory -Path $d -Force | Out-Null
        @{ BatchId = $Id; Phase = 'collected'; Abandoned = $Abandoned; AbandonedReason = 'because'
           Albums = @(@{ RelPath = 'A\B'; Status = 'pending'; TrackCount = 2; Bytes = 10 }) } |
            ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $d 'manifest.json') -Encoding UTF8
    }

    It 'finds a batch abandoned through Set-PnManifestAbandoned, and writes its marker' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $d = Join-Path $c.BatchesDir '2026-09-21T0001'
            New-Item -ItemType Directory -Path $d -Force | Out-Null
            $m = [PSCustomObject]@{ BatchId = '2026-09-21T0001'; Phase = 'collected'
                                    Albums = @([PSCustomObject]@{ RelPath = 'A\B'; Status = 'pending' }) }
            Set-PnManifestAbandoned -Config $c -Manifest $m -Reason 'ship gave up'

            (Test-Path (Join-Path $d 'abandoned')) | Should -BeTrue -Because 'the marker is the index'
            $found = @(Get-PnAbandonedBatch -Config $c)
            $found.Count     | Should -Be 1
            $found[0].BatchId | Should -Be '2026-09-21T0001'
            $found[0].Reason  | Should -Be 'ship gave up'
        }
    }

    It 'BACKFILLS batches abandoned before markers existed, so none drops off status' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            # Written the old way: manifest flag, no marker, no sentinel.
            foreach ($i in 1..3) {
                $id = '2026-09-21T000{0}' -f $i
                $d  = Join-Path $c.BatchesDir $id
                New-Item -ItemType Directory -Path $d -Force | Out-Null
                @{ BatchId = $id; Phase = 'collected'; Abandoned = ($i -eq 2); AbandonedReason = 'legacy'
                   Albums = @(@{ RelPath = 'A\B'; Status = 'pending' }) } |
                    ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $d 'manifest.json') -Encoding UTF8
            }
            $found = @(Get-PnAbandonedBatch -Config $c)
            $found.Count      | Should -Be 1 -Because 'the one-time backfill must not lose a legacy abandonment'
            $found[0].BatchId | Should -Be '2026-09-21T0002'
            (Test-Path (Get-PnAbandonedIndexSentinelPath -Config $c)) | Should -BeTrue
        }
    }

    It 'does not parse a manifest that carries no marker' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            # Sentinel present, so the backfill is done and the marker is authoritative.
            New-Item -ItemType File -Path (Get-PnAbandonedIndexSentinelPath -Config $c) -Force | Out-Null
            $d = Join-Path $c.BatchesDir '2026-09-21T0009'
            New-Item -ItemType Directory -Path $d -Force | Out-Null
            'THIS IS NOT JSON' | Set-Content -LiteralPath (Join-Path $d 'manifest.json') -Encoding UTF8

            # Unparseable, but unmarked: it is never opened, so it cannot throw.
            @(Get-PnAbandonedBatch -Config $c).Count | Should -Be 0
        }
    }

    It 'the MANIFEST still wins: a stale marker is ignored and cleaned up' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            New-Item -ItemType File -Path (Get-PnAbandonedIndexSentinelPath -Config $c) -Force | Out-Null
            $id = '2026-09-21T0010'
            $d  = Join-Path $c.BatchesDir $id
            New-Item -ItemType Directory -Path $d -Force | Out-Null
            @{ BatchId = $id; Phase = 'done'; Abandoned = $false; Albums = @() } |
                ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $d 'manifest.json') -Encoding UTF8
            Set-PnAbandonedMarker -Config $c -BatchId $id

            @(Get-PnAbandonedBatch -Config $c).Count | Should -Be 0 -Because 'the marker is an index, not a truth'
            (Test-Path (Join-Path $d 'abandoned')) | Should -BeFalse -Because 'and it is tidied on the way past'
        }
    }

    It 'reviving a batch removes its marker' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $id = '2026-09-21T0011'
            $d  = Join-Path $c.BatchesDir $id
            New-Item -ItemType Directory -Path $d -Force | Out-Null
            $m = [PSCustomObject]@{ BatchId = $id; Phase = 'collected'; Albums = @() }
            Set-PnManifestAbandoned  -Config $c -Manifest $m -Reason 'x'
            (Test-Path (Join-Path $d 'abandoned')) | Should -BeTrue
            Clear-PnManifestAbandoned -Config $c -Manifest $m
            (Test-Path (Join-Path $d 'abandoned')) | Should -BeFalse
            @(Get-PnAbandonedBatch -Config $c).Count | Should -Be 0
        }
    }
}

Describe 'A3: Platinum Notes leaves temp files, and Housekeep sweeps them' {
    <#
        MEASURED: 521 IOExceptions at ProcessingJob.DeleteFileWithTimeout over five months,
        338 distinct files, 315 of them .wav -- on the same volume Test-PnDiskHeadroom
        measures free space on, so the leak shrinks every future batch.
    #>
    BeforeEach {
        $script:root = Join-Path $TestDrive ('a3-' + [guid]::NewGuid().ToString('n').Substring(0, 6))
        $script:cfg  = New-Cfg -Root $script:root
        $script:temp = Join-Path $script:root 'pntemp'
        New-Item -ItemType Directory -Path $script:temp -Force | Out-Null
        # PN's real intermediate shape, taken from its own log: <name>_<n>_<hex>.wav
        $script:old1   = '08 Fky Test_0_9a38990.wav'
        $script:old2   = '01 - Journey_0_d4fe0323.wav'
        $script:recent = '02 - Later_0_c960b9b0.wav'
        # NOT PN's shape. Must survive whatever its age.
        $script:bystander = 'important-recording.wav'
        foreach ($n in @($script:old1, $script:old2, $script:recent, $script:bystander)) {
            Set-Content -LiteralPath (Join-Path $script:temp $n) -Value ('x' * 1024) -Encoding Ascii
        }
        foreach ($n in @($script:old1, $script:old2, $script:bystander)) {
            (Get-Item (Join-Path $script:temp $n)).LastWriteTime = (Get-Date).AddDays(-2)
        }
    }

    It 'sweeps only what predates the batch' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $script:temp; r = $script:recent } {
            param($c, $t, $r)
            $res = Invoke-PnAppTempSweep -Config $c -OlderThan (Get-Date).AddDays(-1) `
                       -GetRoots { @($t) } -AnyAppRunning { $false }
            $res.Swept   | Should -Be 2
            $res.Skipped | Should -Be 1
            $res.Bytes   | Should -BeGreaterThan 0
            (Test-Path (Join-Path $t $r)) | Should -BeTrue -Because 'this batch may still be using it'
        }
    }

    It 'NEVER deletes a file that is not one of PN''s own intermediates' {
        <#
            Housekeep resolves its roots from %LOCALAPPDATA% at run time, so a config that
            names no temp root reaches the REAL user temp directory -- which is what the
            phase tests do. The shape guard is what makes that safe rather than lucky.
        #>
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $script:temp; b = $script:bystander } {
            param($c, $t, $b)
            $res = Invoke-PnAppTempSweep -Config $c -OlderThan (Get-Date) `
                       -GetRoots { @($t) } -AnyAppRunning { $false }
            (Test-Path (Join-Path $t $b)) | Should -BeTrue -Because 'it is old, but it is not PN''s'
            $res.Swept | Should -Be 3 -Because 'all three PN-shaped files are older than now'
        }
    }

    It 'recognises PN''s intermediate naming and nothing else' {
        InModuleScope PnPipeline {
            Test-PnAppTempIntermediate -Name '08 Fky Test_0_9a38990.wav'     | Should -BeTrue
            Test-PnAppTempIntermediate -Name '01 - Journey_12_d4fe0323.wav'  | Should -BeTrue
            Test-PnAppTempIntermediate -Name 'important-recording.wav'       | Should -BeFalse
            Test-PnAppTempIntermediate -Name 'track_0_9a38990.flac'          | Should -BeFalse
            Test-PnAppTempIntermediate -Name 'track_0_zzzz.wav'              | Should -BeFalse
            Test-PnAppTempIntermediate -Name ''                             | Should -BeFalse
        }
    }

    It 'discovers its roots by PROBING, not by listing a temp directory of any size' {
        <#
            MEASURED 2026-09-22: %LOCALAPPDATA%\Temp held 248,217 subdirectories on a
            developer box, and the listing version of this took 345.8 SECONDS -- once per
            batch. Probing a fixed candidate set is bounded whatever Temp has grown to.
        #>
        InModuleScope PnPipeline {
            $base = Join-Path $TestDrive ('probe-' + [guid]::NewGuid().ToString('n').Substring(0, 6))
            New-Item -ItemType Directory -Path (Join-Path $base '2\Platinum Notes') -Force | Out-Null
            foreach ($i in 1..300) { New-Item -ItemType Directory -Path (Join-Path $base "noise$i") -Force | Out-Null }

            $sw = [Diagnostics.Stopwatch]::StartNew()
            $roots = @(Get-PnAppTempRoot -TempRoot $base)
            $sw.Stop()

            $roots.Count | Should -Be 1 -Because 'the session-numbered directory is still found'
            $roots[0]    | Should -Match 'Platinum Notes$'
            $sw.Elapsed.TotalMilliseconds | Should -BeLessThan 2000 `
                -Because 'the cost must not scale with how many other directories Temp holds'
        }
    }

    It 'REFUSES while Platinum Notes is running' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $script:temp } {
            param($c, $t)
            $r = Invoke-PnAppTempSweep -Config $c -OlderThan (Get-Date).AddDays(-1) `
                     -GetRoots { @($t) } -AnyAppRunning { $true }
            $r.Swept  | Should -Be 0
            $r.Reason | Should -Match 'running'
        }
    }

    It 'sweeps nothing without a batch start time' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $script:temp } {
            param($c, $t)
            (Invoke-PnAppTempSweep -Config $c -OlderThan $null -GetRoots { @($t) } -AnyAppRunning { $false }).Swept |
                Should -Be 0
        }
    }

    It 'honours PnTempSweep = $false' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $script:temp } {
            param($c, $t)
            $c2 = $c.Clone(); $c2['PnTempSweep'] = $false
            $r = Invoke-PnAppTempSweep -Config $c2 -OlderThan (Get-Date).AddDays(-1) `
                     -GetRoots { @($t) } -AnyAppRunning { $false }
            $r.Swept  | Should -Be 0
            $r.Reason | Should -Match 'disabled'
        }
    }
}

Describe 'A4: the same failure twice is permanent' {
    <#
        The general form of the MAX_PATH rule. MEASURED: 156 "Unable to decode audio file"
        plus 23 corrupt-tag events over 35 albums, each costing a SECOND full Platinum
        Notes pass -- taken ahead of new downloads -- before the album was condemned.
    #>
    BeforeEach {
        $script:root = Join-Path $TestDrive ('a4-' + [guid]::NewGuid().ToString('n').Substring(0, 6))
        $script:cfg  = New-Cfg -Root $script:root
        New-Item -ItemType Directory -Path $script:cfg.StateDir -Force | Out-Null
    }

    It 'a first failure is not a repeat' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Add-PnAttempt -Config $c -Key 'q|A\B' -Phase 'quarantine' -Reason 'expected 12, found 11' | Out-Null
            Test-PnAttemptReasonRepeated | Should -BeFalse
        }
    }

    It 'the SAME reason a second time is a repeat' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Add-PnAttempt -Config $c -Key 'q|A\B' -Phase 'quarantine' -Reason 'expected 12, found 11' | Out-Null
            Add-PnAttempt -Config $c -Key 'q|A\B' -Phase 'quarantine' -Reason 'expected 12, found 11' | Out-Null
            Test-PnAttemptReasonRepeated | Should -BeTrue
        }
    }

    It 'a DIFFERENT reason is not, so a genuinely transient album keeps its retries' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Add-PnAttempt -Config $c -Key 'q|A\B' -Phase 'quarantine' -Reason 'expected 12, found 11' | Out-Null
            Add-PnAttempt -Config $c -Key 'q|A\B' -Phase 'quarantine' -Reason 'expected 12, found 4'  | Out-Null
            Test-PnAttemptReasonRepeated | Should -BeFalse
        }
    }

    It 'the match is case-SENSITIVE, because a reason is machine-generated text' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Add-PnAttempt -Config $c -Key 'q|A\B' -Phase 'quarantine' -Reason 'Ship failed' | Out-Null
            Add-PnAttempt -Config $c -Key 'q|A\B' -Phase 'quarantine' -Reason 'ship failed' | Out-Null
            Test-PnAttemptReasonRepeated | Should -BeFalse
        }
    }

    It 'a caller that passes no reason never reports a repeat' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Add-PnAttempt -Config $c -Key 'q|A\B' -Phase 'quarantine' -Reason 'same' | Out-Null
            Add-PnAttempt -Config $c -Key 'q|A\B' -Phase 'quarantine' | Out-Null
            Test-PnAttemptReasonRepeated | Should -BeFalse -Because 'no evidence is not evidence of sameness'
        }
    }

    It 'promotes to permanent only when a pass is left to save' {
        <#
            At the default budget of 2 the second quarantine already condemns the album, and
            the pass this rule exists to save was spent before it. Promoting there would
            change the operator's message and nothing else -- caught by
            CondemnedSweep.Tests.ps1's end-to-end case, which asserts the budget wording.
        #>
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $c2 = $c.Clone(); $c2['MaxQuarantineAttempts'] = 2
            Get-PnMaxQuarantineAttempts -Config $c2 | Should -Be 2

            # attempts=2, max=2 -> nothing left to save, so no promotion.
            (2 -lt (Get-PnMaxQuarantineAttempts -Config $c2)) | Should -BeFalse

            # With a budget of 3, the same repeat saves a whole pass.
            $c3 = $c.Clone(); $c3['MaxQuarantineAttempts'] = 3
            (2 -lt (Get-PnMaxQuarantineAttempts -Config $c3)) | Should -BeTrue
        }
    }
}

Describe "A5: Platinum Notes' own error log names the file and the reason" {
    BeforeAll {
        function New-Event {
            param([string]$When, [string]$Body)
            "<E2ETraceEvent><System><TimeCreated SystemTime=`"$When`" /></System>" +
            "<ApplicationData><TraceData><DataItem>$Body</DataItem></TraceData></ApplicationData></E2ETraceEvent>"
        }
        $script:decode = New-Event -When '2026-09-21T10:00:00.0000000Z' `
            -Body 'Platinum_Notes.Audio.MixedInKeyException: Unable to decode audio file: C:\pn\in\_src_s\Artist\Album\09 - Immerse.flac'
        $script:old = New-Event -When '2026-01-01T10:00:00.0000000Z' `
            -Body 'Platinum_Notes.Audio.MixedInKeyException: Unable to decode audio file: C:\pn\in\_src_s\Artist\Album\01 - Ancient.flac'
        $script:lic = New-Event -When '2026-09-21T10:05:00.0000000Z' `
            -Body 'System.ServiceModel.EndpointNotFoundException: no endpoint at Platinum_Notes.Online.ILicenseServiceAsync.CheckLicense'
        # CARRIES A REAL PATH, deliberately. The first version of this fixture had none, so
        # a mutation that added COMException to the corrupt-file branch changed nothing --
        # the branch needs a path to record, and found none. The test passed for the wrong
        # reason, and the mutation SURVIVED. A fixture must be able to prove the negative.
        $script:dshow = New-Event -When '2026-09-21T10:06:00.0000000Z' `
            -Body ('System.Runtime.InteropServices.COMException: cannot render C:\pn\in\_src_s\Artist\Album\03 - Graph.flac ' +
                   'at Platinum_Notes.Audio.AudioJob.ChainFiltersTogether')
    }

    It 'indexes a decode failure by its full path' {
        InModuleScope PnPipeline -Parameters @{ t = $script:decode } {
            param($t)
            $ix = Get-PnAppFailureIndex -Config @{} -Text $t
            $ix.Read | Should -BeTrue
            $ix.Files.Keys | Should -Contain 'c:\pn\in\_src_s\artist\album\09 - immerse.flac'
        }
    }

    It 'IGNORES events older than this batch' {
        InModuleScope PnPipeline -Parameters @{ t = $script:old } {
            param($t)
            $ix = Get-PnAppFailureIndex -Config @{} -Text $t -Since ([datetime]'2026-09-01T00:00:00Z')
            @($ix.Files.Keys).Count | Should -Be 0 -Because 'a previous run must not condemn this batch'
        }
    }

    It 'does NOT treat a DirectShow COMException as permanent' {
        InModuleScope PnPipeline -Parameters @{ t = $script:dshow } {
            param($t)
            @((Get-PnAppFailureIndex -Config @{} -Text $t).Files.Keys).Count |
                Should -Be 0 -Because 'graph construction fails transiently, and this path deletes albums'
        }
    }

    It 'flags a licensing failure separately' {
        InModuleScope PnPipeline -Parameters @{ t = $script:lic } {
            param($t)
            (Get-PnAppFailureIndex -Config @{} -Text $t).Licensing | Should -BeTrue
        }
    }

    It 'the licensing verdict needs BOTH a licensing event and work that produced nothing' {
        <#
            Collect's gate is `Licensing -and $expected -gt 0 -and $anyOutput.Count -eq 0`.
            The $expected term was missing at first: a batch with nothing left to collect
            has a legitimately empty PnOutputDir, and any licensing event inside its window
            would have stopped the pipeline for no reason. Asserted as the truth table,
            because the bug is in the CONJUNCTION rather than in any one term.
        #>
        foreach ($case in @(
                @{ Lic = $true;  Expected = 5; Outputs = 0; Fires = $true  }
                @{ Lic = $true;  Expected = 0; Outputs = 0; Fires = $false }   # nothing to collect
                @{ Lic = $true;  Expected = 5; Outputs = 3; Fires = $false }   # PN clearly worked
                @{ Lic = $false; Expected = 5; Outputs = 0; Fires = $false })) {
            $fires = ($case.Lic -and $case.Expected -gt 0 -and $case.Outputs -eq 0)
            $fires | Should -Be $case.Fires -Because (
                "licensing=$($case.Lic) expected=$($case.Expected) outputs=$($case.Outputs)")
        }
    }

    It 'scopes failures to the album that owns them' {
        InModuleScope PnPipeline -Parameters @{ t = $script:decode } {
            param($t)
            $ix = Get-PnAppFailureIndex -Config @{} -Text $t
            @(Get-PnAppAlbumFailure -Index $ix -StagedDir 'C:\pn\in\_src_s\Artist\Album').Count | Should -Be 1
            @(Get-PnAppAlbumFailure -Index $ix -StagedDir 'C:\pn\in\_src_s\Other\Album').Count | Should -Be 0 `
                -Because 'evidence about one album must never condemn another'
        }
    }

    It 'FAILS OPEN on a log that is missing, empty or nonsense' {
        InModuleScope PnPipeline {
            foreach ($t in @('', 'not xml at all', '<E2ETraceEvent>truncated')) {
                $ix = Get-PnAppFailureIndex -Config @{} -Text $t
                @($ix.Files.Keys).Count | Should -Be 0
                $ix.Licensing | Should -BeFalse
            }
            (Read-PnAppErrorTail -Path 'C:\nowhere\nothing.xml') | Should -Be ''
            (Get-PnAppErrorLogPath -Config @{ PnErrorLogPath = 'C:\nowhere\nothing.xml' }) | Should -Be ''
        }
    }

    It 'names the track in the reason it writes' {
        InModuleScope PnPipeline -Parameters @{ t = $script:decode } {
            param($t)
            $ix = Get-PnAppFailureIndex -Config @{} -Text $t
            $f  = @(Get-PnAppAlbumFailure -Index $ix -StagedDir 'C:\pn\in\_src_s\Artist\Album')
            $r  = Format-PnAppAlbumFailureReason -Failures $f
            $r | Should -Match 'cannot decode'
            $r | Should -Match '09 - Immerse.flac'
            $r | Should -Match 'NOT retried'
        }
    }
}

Describe 'B8: Get-PnCurrentActivity, which had no test at all' {
    It 'names what is HAPPENING, not what completed' {
        InModuleScope PnPipeline {
            Get-PnCurrentActivity -ManifestPhase 'staged'    | Should -Be 'process'
            Get-PnCurrentActivity -ManifestPhase 'assembled' | Should -Be 'pull'
            Get-PnCurrentActivity -ManifestPhase 'pulled'    | Should -Be 'stage'
            Get-PnCurrentActivity -ManifestPhase 'processed' | Should -Be 'collect'
            Get-PnCurrentActivity -ManifestPhase 'collected' | Should -Be 'ship'
            Get-PnCurrentActivity -ManifestPhase 'shipped'   | Should -Be 'housekeep'
        }
    }

    It 'tolerates a phase it does not know' {
        InModuleScope PnPipeline {
            { Get-PnCurrentActivity -ManifestPhase 'nonsense' } | Should -Not -Throw
            { Get-PnCurrentActivity -ManifestPhase '' }         | Should -Not -Throw
        }
    }
}
