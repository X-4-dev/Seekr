<#
    The 2026-08-27 incident: batch 2026-08-27T0728 re-uploaded 699MB ten times in 50
    minutes and could neither succeed nor stop.

    Soularr delivered two different releases of `Alex M.O.R.P.H_\Phoenix Flying` (44,447,121
    bytes at 07:25, 27,531,807 at 07:28). `Artist\Album` is the key for the staging tree,
    the output tree AND the remote destination, so the second landed on top of the first
    and Get-PnPushWork's whole-directory equality check could never pass again.

    Four defects made an unshippable album into an unrecoverable pipeline, and each one is
    a Describe below:

      1. Ship returned on the FIRST failed album, so the albums that DID ship were never
         marked -- 686MB of Future Sound of Egypt re-sent on all ten attempts.
      2. 'terminal' lived only in memory. The watcher broke its loop and exited; the
         5-minute watchdog trigger restarted it; Get-PnActiveManifest handed back the same
         batch. The attempt counter reaching 10 against a threshold of 3 is the proof --
         that cannot happen inside one process.
      3. `retry` clears an ALBUM key; Ship counts against the BATCH id. No operator command
         could clear it.
      4. Get-PnPushWork has six bare `return $false` paths. Ten failures, fifty minutes,
         6.8GB of traffic, and the log's entire contribution was "ship failed (attempt N)".
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

# A file-scope `function` is NOT visible from a BeforeEach: Pester 5 runs those in their
# own scope and only what a BeforeAll defines reaches them. Hence the definition here.
function New-PnCollisionConfig {
    param([string]$Root, [int]$MaxAttempts = 5)

    $completed = Join-Path $Root 'completed'
    $musicDl   = Join-Path $Root 'music_download'

    $cfg = @{
        Root                   = $Root
        BatchesDir             = (Join-Path $Root 'batches')
        FailedDir              = (Join-Path $Root 'failed')
        StateDir               = (Join-Path $Root 'state')
        LogDir                 = (Join-Path $Root 'logs')
        PnInputDir             = (Join-Path $Root '2process')
        PnOutputDir            = (Join-Path $Root 'processed')
        LocalCompletedRoot     = $completed
        LocalMusicDownloadRoot = $musicDl
        BatchTargetTracks      = 500
        BatchMaxGB             = 60
        MaxTransientAttempts   = $MaxAttempts
        DiskMarginGB           = 0
        StallTimeoutSeconds    = 5
        PnBatchCeilingHours    = 1
        LogRetentionDays       = 30
        SummaryTime            = '08:00'
        NtfyUrl                = 'http://127.0.0.1:9/x'
        CleanEmptySourceDirs   = $true
        OutputRecheckMs        = 50
        PollIntervalSeconds    = 1
    }
    foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
        New-Item -ItemType Directory -Path $cfg[$k] -Force | Out-Null
    }
    New-Item -ItemType Directory -Path $musicDl -Force | Out-Null

    # 'Bad' sorts before 'Good', so the failing album is FIRST in the manifest -- which is
    # exactly where Phoenix Flying sat, and the whole reason the successes were lost.
    foreach ($name in @('Bad', 'Good')) {
        $dir = Join-Path $completed "Artist\$name"
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
        'a' | Set-Content (Join-Path $dir '01.flac') -NoNewline
    }
    return $cfg
}
}

Describe 'Ship keeps the verdicts of the albums that did ship' {
    BeforeEach {
        $script:root = Join-Path $TestDrive 'keep'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }
        $script:cfg = New-PnCollisionConfig -Root $script:root
    }

    It 'marks the good album shipped even though an earlier album failed' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }

            $t = New-PnTransfer -Config $c -Kind 'Local'
            $t | Add-Member -MemberType ScriptMethod -Name PushAlbums -Force -Value {
                param([object[]]$Items, [scriptblock]$OnItemDone)
                $out = New-Object System.Collections.ArrayList
                $n = 0; $total = @($Items).Count
                foreach ($i in @($Items)) {
                    $ok = ($i.RelPath -ne 'Artist\Bad')
                    [void]$out.Add([PSCustomObject]@{
                        RelPath = $i.RelPath; Success = $ok
                        Reason  = $(if ($ok) { '' } else { 'remote holds 2 file(s), local has 1' })
                    })
                    $n++
                    if ($OnItemDone) { & $OnItemDone $n $total $i $ok }
                }
                return @($out)
            }

            $w = New-PnWorker -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null
            Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest              | Out-Null

            Invoke-PnShipPhase -Config $c -Transfer $t -Manifest $a.Manifest
        }

        $r.Success | Should -BeFalse
        $r.Outcome | Should -Be 'transient'

        $batchId  = (Get-ChildItem (Join-Path $script:root 'batches') -Directory)[0].Name
        $manifest = Get-Content (Join-Path $script:root "batches\$batchId\manifest.json") -Raw | ConvertFrom-Json

        @($manifest.Albums | Where-Object { $_.RelPath -eq 'Artist\Good' })[0].Status | Should -Be 'shipped'
        @($manifest.Albums | Where-Object { $_.RelPath -eq 'Artist\Bad'  })[0].Status | Should -Be 'pending'
    }

    It 'does not re-send an album it already shipped' {
        $sent = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }

            $script:pushed = New-Object System.Collections.ArrayList
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $t | Add-Member -MemberType ScriptMethod -Name PushAlbums -Force -Value {
                param([object[]]$Items, [scriptblock]$OnItemDone)
                $out = New-Object System.Collections.ArrayList
                $n = 0; $total = @($Items).Count
                foreach ($i in @($Items)) {
                    [void]$script:pushed.Add([string]$i.RelPath)
                    $ok = ($i.RelPath -ne 'Artist\Bad')
                    [void]$out.Add([PSCustomObject]@{ RelPath = $i.RelPath; Success = $ok; Reason = 'nope' })
                    $n++
                    if ($OnItemDone) { & $OnItemDone $n $total $i $ok }
                }
                return @($out)
            }

            $w = New-PnWorker -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null
            Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest              | Out-Null

            Invoke-PnShipPhase -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            $script:pushed.Clear()
            Invoke-PnShipPhase -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null

            return @($script:pushed)
        }

        # The second pass carries the failure and nothing else. Ten passes over 686MB of
        # Future Sound of Egypt is what this assertion exists to prevent.
        @($sent) | Should -Be @('Artist\Bad')
    }

    It 'does not let a batch that is still making progress exhaust its retries' {
        # The budget is keyed on the BATCH, and before this change no album was ever marked
        # mid-batch so the distinction could not arise. Now that a pass can ship some and
        # fail others, an accumulating counter would abandon a large batch that was working
        # steadily through itself -- a new way to lose a batch, introduced by the fix for
        # losing the albums. The budget must mean CONSECUTIVE FRUITLESS passes.
        #
        # Three albums; each pass ships exactly one more and fails the rest. Without the
        # reset the counter reaches 3 and the batch is abandoned while it is still working.
        $counts = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }

            $third = Join-Path $c.LocalCompletedRoot 'Artist\Later'
            New-Item -ItemType Directory -Path $third -Force | Out-Null
            'a' | Set-Content (Join-Path $third '01.flac') -NoNewline

            # Ships one more album on each successive pass.
            $script:allowed = 0
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $t | Add-Member -MemberType ScriptMethod -Name PushAlbums -Force -Value {
                param([object[]]$Items, [scriptblock]$OnItemDone)
                $script:allowed++
                $out = New-Object System.Collections.ArrayList
                $n = 0
                foreach ($i in @($Items)) {
                    $n++
                    $ok = ($n -le 1)   # exactly one succeeds per pass
                    [void]$out.Add([PSCustomObject]@{ RelPath = $i.RelPath; Success = $ok; Reason = 'not yet' })
                }
                return @($out)
            }

            $w = New-PnWorker -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null
            Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest              | Out-Null

            $seen = New-Object System.Collections.ArrayList
            # Pass 1 ships 1 of 3, pass 2 ships 1 of the remaining 2. Both made progress.
            Invoke-PnShipPhase -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            [void]$seen.Add((Get-PnAttempt -Config $c -Key $a.Manifest.BatchId -Phase 'ship'))
            Invoke-PnShipPhase -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            [void]$seen.Add((Get-PnAttempt -Config $c -Key $a.Manifest.BatchId -Phase 'ship'))
            return @($seen)
        }

        # 1 and 1 -- not 1 and 2. The productive second pass reset what the first spent.
        @($counts) | Should -Be @(1, 1)
    }

    It 'counts one ship attempt per pass, not one per failed album' {
        $n = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }

            $t = New-PnTransfer -Config $c -Kind 'Local'
            $t | Add-Member -MemberType ScriptMethod -Name PushAlbums -Force -Value {
                param([object[]]$Items, [scriptblock]$OnItemDone)
                $out = New-Object System.Collections.ArrayList
                $n = 0; $total = @($Items).Count
                foreach ($i in @($Items)) {
                    [void]$out.Add([PSCustomObject]@{ RelPath = $i.RelPath; Success = $false; Reason = 'both fail' })
                    $n++
                    if ($OnItemDone) { & $OnItemDone $n $total $i $false }
                }
                return @($out)
            }

            $w = New-PnWorker -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null
            Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnShipPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null

            return (Get-PnAttempt -Config $c -Key $a.Manifest.BatchId -Phase 'ship')
        }

        $n | Should -Be 1
    }
}

Describe 'Ship says WHY a push failed' {
    BeforeEach {
        $script:root = Join-Path $TestDrive 'why'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }
        $script:cfg = New-PnCollisionConfig -Root $script:root
    }

    It 'writes the transfer reason into the log line' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }

            $t = New-PnTransfer -Config $c -Kind 'Local'
            $t | Add-Member -MemberType ScriptMethod -Name PushAlbums -Force -Value {
                param([object[]]$Items, [scriptblock]$OnItemDone)
                $out = New-Object System.Collections.ArrayList
                $n = 0; $total = @($Items).Count
                foreach ($i in @($Items)) {
                    $ok = ($i.RelPath -ne 'Artist\Bad')
                    [void]$out.Add([PSCustomObject]@{
                        RelPath = $i.RelPath; Success = $ok
                        Reason  = $(if ($ok) { '' } else { 'remote has 2 file(s), local has 1' })
                    })
                    $n++
                    if ($OnItemDone) { & $OnItemDone $n $total $i $ok }
                }
                return @($out)
            }

            $w = New-PnWorker -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null
            Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnShipPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
        }

        $log = Get-ChildItem (Join-Path $script:root 'logs') -Filter 'pipeline-*.log' |
               Select-Object -First 1
        $text = Get-Content $log.FullName -Raw
        $text | Should -Match 'ship failed \(attempt 1\)'
        $text | Should -Match 'remote has 2 file\(s\), local has 1'
    }
}

Describe 'The parallel pool carries a reason back from the worker runspace' {
    BeforeEach {
        $script:cfg = @{ TransferWorkers = 2; TransferCeilingMinutes = 1; StateDir = (Join-Path $TestDrive 'st') }
        New-Item -ItemType Directory -Path $script:cfg.StateDir -Force | Out-Null
    }

    It 'reports the reason a work block returned' {
        $res = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $items = @([PSCustomObject]@{ RelPath = 'A\1' })
            @(Invoke-PnParallelTransfer -Config $c -Items $items `
                -NewSession { param($ctx) 'session' } -SessionContext @{} `
                -Work { param($session, $item)
                        [PSCustomObject]@{ Success = $false; Reason = 'remote count 2 != local 1' } })
        }
        $res[0].Success | Should -BeFalse
        $res[0].Reason  | Should -Be 'remote count 2 != local 1'
    }

    It 'reports the exception when a work block throws' {
        $res = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $items = @([PSCustomObject]@{ RelPath = 'A\1' })
            @(Invoke-PnParallelTransfer -Config $c -Items $items `
                -NewSession { param($ctx) 'session' } -SessionContext @{} `
                -Work { param($session, $item) throw 'the session went away' })
        }
        $res[0].Success | Should -BeFalse
        # Previously this was swallowed whole and became a bare $false.
        $res[0].Reason  | Should -Match 'the session went away'
    }

    It 'still understands a work block that returns a plain boolean' {
        $res = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $items = @([PSCustomObject]@{ RelPath = 'A\1' }, [PSCustomObject]@{ RelPath = 'A\2' })
            @(Invoke-PnParallelTransfer -Config $c -Items $items `
                -NewSession { param($ctx) 'session' } -SessionContext @{} `
                -Work { param($session, $item) $item.RelPath -eq 'A\1' })
        }
        @($res | Where-Object { $_.Success }).Count | Should -Be 1
    }
}

Describe 'Ship gives up on an ALBUM, not on the batch' {
    BeforeEach {
        $script:root = Join-Path $TestDrive 'giveup'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }
        # Two attempts, so the second pass exhausts.
        $script:cfg = New-PnCollisionConfig -Root $script:root -MaxAttempts 2
    }

    It 'quarantines the stubborn album and lets the batch finish' {
        # Ship used to return 'terminal' here, which abandoned the whole batch to keep its
        # outputs for `retry -Batch`. MEASURED 2026-08-27: the NEXT batch's Stage finds the
        # abandoned batch's outputs in PnOutputDir, correctly refuses to merge them, and
        # quarantines the lot -- so `retry -Batch` resumed with nothing to ship. The escape
        # hatch survived only until the next batch ran.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }

            $t = New-PnTransfer -Config $c -Kind 'Local'
            $t | Add-Member -MemberType ScriptMethod -Name PushAlbums -Force -Value {
                param([object[]]$Items, [scriptblock]$OnItemDone)
                $out = New-Object System.Collections.ArrayList
                foreach ($i in @($Items)) {
                    $ok = ($i.RelPath -ne 'Artist\Bad')
                    [void]$out.Add([PSCustomObject]@{
                        RelPath = $i.RelPath; Success = $ok
                        Reason  = $(if ($ok) { '' } else { 'the far end will not have it' }) })
                }
                return @($out)
            }

            $w = New-PnWorker -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null
            Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest              | Out-Null

            Invoke-PnShipPhase -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null   # attempt 1
            Invoke-PnShipPhase -Config $c -Transfer $t -Manifest $a.Manifest              # attempt 2: gives up
        }

        # The PHASE succeeds, so the batch retires and Housekeep runs.
        $r.Success | Should -BeTrue
        $r.Outcome | Should -Be 'ok'

        $batchId  = (Get-ChildItem (Join-Path $script:root 'batches') -Directory)[0].Name
        $manifest = Get-Content (Join-Path $script:root "batches\$batchId\manifest.json") -Raw | ConvertFrom-Json
        @($manifest.Albums | Where-Object { $_.RelPath -eq 'Artist\Good' })[0].Status | Should -Be 'shipped'
        @($manifest.Albums | Where-Object { $_.RelPath -eq 'Artist\Bad'  })[0].Status | Should -Be 'quarantined'
        $manifest.Abandoned | Should -BeFalse -Because 'a stubborn album must not strand the batch'
    }

    It 'saves BOTH halves so retry -Album can bring it back' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $t | Add-Member -MemberType ScriptMethod -Name PushAlbums -Force -Value {
                param([object[]]$Items, [scriptblock]$OnItemDone)
                $out = New-Object System.Collections.ArrayList
                foreach ($i in @($Items)) {
                    [void]$out.Add([PSCustomObject]@{ RelPath = $i.RelPath; Success = $false; Reason = 'no' })
                }
                return @($out)
            }
            $w = New-PnWorker -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null
            Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnShipPhase -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnShipPhase -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            # Housekeep is what would destroy the staging trees; the saved copies must
            # already be out of their way.
            Invoke-PnHousekeepPhase -Config $c -Manifest $a.Manifest | Out-Null
        }

        $saved = @(Get-ChildItem (Join-Path $script:root 'failed') -Recurse -Directory |
                   Where-Object { $_.Name -eq 'input' -and $_.FullName -like '*Artist\Bad\input' })
        $saved.Count | Should -BeGreaterThan 0 -Because 'retry -Album restores from the saved input half'
        @(Get-ChildItem $saved[0].FullName -File).Count | Should -BeGreaterThan 0
    }
}

Describe 'A batch abandoned by a terminal verdict stays abandoned across a restart' {
    # Ship no longer returns 'terminal' -- it quarantines the album instead -- so nothing
    # reaches this path today. The machinery stays as the guard it was written to be: if
    # any phase ever returns 'terminal' again, the 5-minute watchdog must not resurrect
    # that batch for ever, which is what it did ten times over 699MB on 2026-08-27.
    #
    # Driven by mocking the PHASE RESULT rather than by routing through Ship's internals,
    # which is what these tests are actually about.
    BeforeEach {
        $script:root = Join-Path $TestDrive 'abandon'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }
        $script:cfg = New-PnCollisionConfig -Root $script:root -MaxAttempts 2
    }

    It 'stops being the active manifest once the batch cycle abandons it' {
        $out = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }

            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null
            Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest              | Out-Null

            Mock Invoke-PnShipPhase {
                New-PnPhaseResult -Success $false -Outcome 'terminal' -Message 'simulated terminal verdict'
            }

            $cyc = Invoke-PnBatchCycle -Config $c -Transfer $t -Worker $w -Manifest (Get-PnActiveManifest -Config $c)

            return [PSCustomObject]@{
                Outcome = $cyc.Outcome
                BatchId = $a.Manifest.BatchId
                # THE assertion. Get-PnActiveManifest handing this batch back on the next
                # tick is what the 5-minute watchdog turned into ten uploads of 699MB.
                Active  = (Get-PnActiveManifest -Config $c)
            }
        }

        $out.Outcome | Should -Be 'terminal'
        $out.Active  | Should -BeNullOrEmpty
    }

    It 'records the abandonment in the manifest so a fresh process can see it' {
        $batchId = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }

            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Manifest $a.Manifest -Worker $w   | Out-Null
            Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest              | Out-Null

            Mock Invoke-PnShipPhase {
                New-PnPhaseResult -Success $false -Outcome 'terminal' -Message 'simulated terminal verdict'
            }
            Invoke-PnBatchCycle -Config $c -Transfer $t -Worker $w -Manifest (Get-PnActiveManifest -Config $c) | Out-Null
            return $a.Manifest.BatchId
        }

        # Read it off DISK, not out of memory: the in-memory verdict is exactly what the
        # watchdog restart threw away.
        $json = Get-Content (Join-Path $script:root "batches\$batchId\manifest.json") -Raw | ConvertFrom-Json
        $json.Abandoned | Should -BeTrue
        $json.AbandonedReason | Should -Not -BeNullOrEmpty
        # The phase is untouched, so a retry resumes exactly where it stopped.
        $json.Phase | Should -Be 'collected'
    }
}

Describe 'retry can revive a batch whose ship gave up' {
    BeforeEach {
        $script:root = Join-Path $TestDrive 'revive'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }
        $script:cfg = New-PnCollisionConfig -Root $script:root -MaxAttempts 2
        $script:cfgPath = Join-Path $script:root 'config.psd1'

        # Invoke-PnCommand loads its own config from a PATH, not a hashtable, so the
        # fixture needs a real file -- and Get-PnConfig enforces its required keys, which
        # the in-memory fixture never had to supply.
        $script:cfg['CompletedPath']     = '/mnt/data/soularr_downloads/completed'
        $script:cfg['MusicDownloadPath'] = '/mnt/data/music_download'
        $script:cfg['PnExePath']         = 'C:\pn\pn.exe'

        $lines = @('@{')
        foreach ($k in ($script:cfg.Keys | Sort-Object)) {
            $v = $script:cfg[$k]
            if ($v -is [int])  { $lines += "    $k = $v" }
            elseif ($v -is [bool]) { $lines += "    $k = `$$($v.ToString().ToLower())" }
            else { $lines += "    $k = '$v'" }
        }
        $lines += '}'
        Set-Content -LiteralPath $script:cfgPath -Value ($lines -join "`r`n") -Encoding UTF8
    }

    It 'clears the batch-keyed ship counter and un-abandons the manifest' {
        $batchId = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }

            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null
            Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest              | Out-Null

            # Ship quarantines rather than returning 'terminal' now, so the abandonment
            # this command undoes is driven from the phase result directly.
            Mock Invoke-PnShipPhase {
                New-PnPhaseResult -Success $false -Outcome 'terminal' -Message 'simulated terminal verdict'
            }
            Invoke-PnBatchCycle -Config $c -Transfer $t -Worker $w -Manifest (Get-PnActiveManifest -Config $c) | Out-Null
            return $a.Manifest.BatchId
        }

        # Nothing to pick up: this is the state the operator was stuck in.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c) Get-PnActiveManifest -Config $c
        } | Should -BeNullOrEmpty

        Invoke-PnCommand -ConfigPath $script:cfgPath -Command 'retry' -Batch $batchId | Out-Null

        $revived = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; b = $batchId } {
            param($c, $b)
            [PSCustomObject]@{
                Active   = (Get-PnActiveManifest -Config $c)
                Attempts = (Get-PnAttempt -Config $c -Key $b -Phase 'ship')
            }
        }

        $revived.Active.BatchId | Should -Be $batchId
        $revived.Attempts       | Should -Be 0
    }

    It 'refuses a batch id that does not exist rather than inventing one' {
        { Invoke-PnCommand -ConfigPath $script:cfgPath -Command 'retry' -Batch 'nope' } |
            Should -Throw '*nope*'
    }

    It 'reports the abandoned batch in status, with the reason and the id retry needs' {
        # Abandonment removes the batch from Get-PnActiveManifest by design. If status did
        # not name it, the albums in it would be invisible rather than merely stopped --
        # a worse failure than the loop this whole change removes.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }

            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null
            Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest              | Out-Null

            Mock Invoke-PnShipPhase {
                New-PnPhaseResult -Success $false -Outcome 'terminal' -Message 'simulated terminal verdict'
            }
            Invoke-PnBatchCycle -Config $c -Transfer $t -Worker $w -Manifest (Get-PnActiveManifest -Config $c) | Out-Null
        }

        $st = Invoke-PnCommand -ConfigPath $script:cfgPath -Command 'status'

        $st.BatchId   | Should -BeNullOrEmpty -Because 'an abandoned batch is not the active one'
        $st.Abandoned | Should -Be 1
        @($st.AbandonedBatches)[0].Phase   | Should -Be 'collected'
        @($st.AbandonedBatches)[0].Pending | Should -Be 2
        @($st.AbandonedBatches)[0].Reason  | Should -Match 'simulated terminal verdict'
    }
}
