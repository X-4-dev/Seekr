<#
    Recovering the process phase after Platinum Notes crashes mid-batch.

    THE INCIDENT (2026-09-06, batch 2026-09-06T1628, 2485 tracks / 328 albums).
    Platinum Notes crashed ~100 minutes into the phase and took the watcher with it.
    2307 of the 2485 outputs -- 92.8% of the work -- were already on disk. The manifest
    still said 'staged', because the phase never returned, so the restarted watcher
    re-entered Process and handed Platinum Notes the WHOLE staging root again.

    Two independent defects then made that unrecoverable:

      1. Wait-PnProcessingStarted's signal is "the recursive count of *_pn.* under
         PnOutputDir went UP". On a resumed batch most of the outputs already exist, so
         Platinum Notes produces nothing new and the gate reports Started = $false --
         about a Platinum Notes that is running, responding and perfectly healthy. The
         6.2-minute cycle in the log is this gate exactly: 2 attempts x 180s, plus the
         ADD FOLDER click and the 5s poll granularity.

      2. Invoke-PnProcessPhase turns Started = $false into Outcome 'transient' and holds
         the batch at 'staged' -- WITHOUT counting the attempt. Invoke-PnBatchCycle only
         counts attempts inside its catch, i.e. for THROWN faults, so a phase-RETURNED
         transient was counted nowhere. Every other retry in this pipeline is bounded;
         this one was not. Get-PnActiveManifest hands the same batch back every tick, so
         it retried every PollIntervalSeconds for ever, alerted every time, and no other
         batch could run.

    The hold itself is right and stays: on a COLD batch nothing was enqueued, and
    advancing would send Collect looking for outputs that cannot exist. What was missing
    is that "nothing was enqueued" and "nothing NEW was enqueued because most of it is
    already done" are different states, and only the first justifies holding.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Get-PnBatchOutputCount' {
    BeforeEach {
        $script:root = Join-Path $TestDrive 'count'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }
        $script:cfg = @{
            Root        = $script:root
            BatchesDir  = (Join-Path $script:root 'batches')
            FailedDir   = (Join-Path $script:root 'failed')
            StateDir    = (Join-Path $script:root 'state')
            LogDir      = (Join-Path $script:root 'logs')
            PnInputDir  = (Join-Path $script:root '2process')
            PnOutputDir = (Join-Path $script:root 'processed')
            NtfyUrl     = 'http://127.0.0.1:9/x'
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $script:cfg[$k] -Force | Out-Null
        }
    }

    It 'counts only the outputs of this batch pending albums, scoped by source' {
        # A fleet album stages under _src_<source>\, and its outputs mirror that path.
        # Asking PnOutputDir as a whole would answer for albums this batch never owned;
        # asking the plain RelPath would miss every fleet album -- the 2026-09-01 defect.
        $n = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            foreach ($rel in @('Artist\Album', '_src_stack2\Other\Record', 'Gone\Away')) {
                $d = [System.IO.Path]::Combine($c.PnOutputDir, $rel)
                New-Item -ItemType Directory -Path $d -Force | Out-Null
                Set-Content -LiteralPath ([System.IO.Path]::Combine($d, '01_pn.mp3')) -Value 'x'
            }
            # A stray non-output file must not be counted.
            Set-Content -LiteralPath ([System.IO.Path]::Combine($c.PnOutputDir, 'Artist\Album', 'cover.jpg')) -Value 'x'

            $m = [PSCustomObject]@{
                BatchId = 'B1'
                Albums  = @(
                    [PSCustomObject]@{ RelPath = 'Artist\Album';  TrackCount = 1; Status = 'pending' }
                    [PSCustomObject]@{ RelPath = 'Other\Record';  TrackCount = 1; Status = 'pending'; Source = 'stack2' }
                    # Already quarantined: not this phase's work any more.
                    [PSCustomObject]@{ RelPath = 'Gone\Away';     TrackCount = 1; Status = 'failed' }
                )
            }
            Get-PnBatchOutputCount -Config $c -Manifest $m
        }
        $n | Should -Be 2
    }

    It 'is zero for a batch nothing has been mastered for' {
        $n = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $m = [PSCustomObject]@{
                BatchId = 'B1'
                Albums  = @([PSCustomObject]@{ RelPath = 'Artist\Album'; TrackCount = 1; Status = 'pending' })
            }
            Get-PnBatchOutputCount -Config $c -Manifest $m
        }
        $n | Should -Be 0
    }
}

Describe 'A failed handover is bounded and recovers' {
    BeforeEach {
        $script:root2 = Join-Path $TestDrive 'recover'
        if (Test-Path $script:root2) { Remove-Item $script:root2 -Recurse -Force }
        $script:cfg2 = @{
            Root                 = $script:root2
            BatchesDir           = (Join-Path $script:root2 'batches')
            FailedDir            = (Join-Path $script:root2 'failed')
            StateDir             = (Join-Path $script:root2 'state')
            LogDir               = (Join-Path $script:root2 'logs')
            PnInputDir           = (Join-Path $script:root2 '2process')
            PnOutputDir          = (Join-Path $script:root2 'processed')
            NtfyUrl              = 'http://127.0.0.1:9/x'
            MaxTransientAttempts = 3
            # ONE attempt, no waiting: these tests are about what happens when the ladder is
            # spent. The ladder itself is covered in its own Describe below. Without these,
            # every test here would re-drive for the real 15 minutes.
            HandoverRetrySeconds = 0
            HandoverRetryMinutes = 0
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $script:cfg2[$k] -Force | Out-Null
        }
        $d = Join-Path $script:cfg2.PnInputDir 'Artist\Album'
        New-Item -ItemType Directory -Path $d -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $d '01.flac') -Value 'a'
    }

    It 'counts the failure and holds the batch at staged' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg2 } {
            param($c)
            Mock Invoke-RestMethod { }
            $w = [PSCustomObject]@{}
            $w | Add-Member -MemberType ScriptMethod -Name ProcessBatch -Value {
                param([string]$InputRoot, [string]$OutputRoot, [string[]]$AudioPaths)
                return [PSCustomObject]@{ Success = $false; Started = $false; Reason = 'processing never started' }
            }
            $m = New-PnManifest -BatchId 'B2' -Now (Get-Date) -Units @(
                [PSCustomObject]@{
                    Name = 'Artist'; TrackCount = 1; Bytes = [long]1; OldestWrite = (Get-Date)
                    Albums = @([PSCustomObject]@{ RelPath = 'Artist\Album'; TrackCount = 1; Bytes = [long]1 })
                })
            $m.Phase = 'staged'
            Save-PnManifest -Config $c -Manifest $m
            $res = Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $m
            [PSCustomObject]@{
                Outcome = $res.Outcome; Phase = $m.Phase
                Count   = (Get-PnAttempt -Config $c -Key 'B2|process' -Phase 'handover' -Kind 'fault')
            }
        }
        # Cold, and the ladder is one attempt here, so it is spent: the phase decides now
        # rather than holding for the watcher's next tick. The batch still stays at 'staged'
        # for `retry -Batch`, which is what matters.
        $r.Outcome | Should -Be 'systemic'
        $r.Phase   | Should -Be 'staged'
        $r.Count   | Should -Be 1
    }

    It 'stops systemically once the retries are exhausted and nothing was ever mastered' {
        # COLD. Nothing is on disk, so there is nothing for Collect to adjudicate and
        # advancing would be the "outputs that cannot exist" failure the hold prevents.
        # 'systemic' and NOT 'terminal': the environment is wrong -- Platinum Notes is
        # down, or the desktop is not rendering -- and abandoning would throw away a
        # whole good batch for an outage.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg2 } {
            param($c)
            Mock Invoke-RestMethod { }
            $w = [PSCustomObject]@{}
            $w | Add-Member -MemberType ScriptMethod -Name ProcessBatch -Value {
                param([string]$InputRoot, [string]$OutputRoot, [string[]]$AudioPaths)
                return [PSCustomObject]@{ Success = $false; Started = $false; Reason = 'processing never started' }
            }
            $m = New-PnManifest -BatchId 'B3' -Now (Get-Date) -Units @(
                [PSCustomObject]@{
                    Name = 'Artist'; TrackCount = 1; Bytes = [long]1; OldestWrite = (Get-Date)
                    Albums = @([PSCustomObject]@{ RelPath = 'Artist\Album'; TrackCount = 1; Bytes = [long]1 })
                })
            $m.Phase = 'staged'
            Save-PnManifest -Config $c -Manifest $m
            $last = Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $m
            [PSCustomObject]@{ Outcome = $last.Outcome; Phase = $m.Phase }
        }
        $r.Outcome | Should -Be 'systemic'
        $r.Phase   | Should -Be 'staged'
    }

    It 'advances to processed once the retries are exhausted and outputs already exist' {
        # WARM, and the whole point. Platinum Notes demonstrably ran: the handover gate's
        # question is answered by the work on disk. Collect is the right adjudicator from
        # here -- it ships the albums whose output is complete and quarantines the short
        # ones with both halves saved, which is exactly what the 'stalled' path does.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg2 } {
            param($c)
            Mock Invoke-RestMethod { }
            $out = [System.IO.Path]::Combine($c.PnOutputDir, 'Artist\Album')
            New-Item -ItemType Directory -Path $out -Force | Out-Null
            Set-Content -LiteralPath ([System.IO.Path]::Combine($out, '01_pn.mp3')) -Value 'x'

            $w = [PSCustomObject]@{}
            $w | Add-Member -MemberType ScriptMethod -Name ProcessBatch -Value {
                param([string]$InputRoot, [string]$OutputRoot, [string[]]$AudioPaths)
                return [PSCustomObject]@{ Success = $false; Started = $false; Reason = 'processing never started' }
            }
            $m = New-PnManifest -BatchId 'B4' -Now (Get-Date) -Units @(
                [PSCustomObject]@{
                    Name = 'Artist'; TrackCount = 1; Bytes = [long]1; OldestWrite = (Get-Date)
                    Albums = @([PSCustomObject]@{ RelPath = 'Artist\Album'; TrackCount = 1; Bytes = [long]1 })
                })
            $m.Phase = 'staged'
            Save-PnManifest -Config $c -Manifest $m
            $last = Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $m
            [PSCustomObject]@{ Success = $last.Success; Outcome = $last.Outcome; Phase = $m.Phase }
        }
        $r.Success | Should -BeTrue
        $r.Outcome | Should -Be 'ok'
        $r.Phase   | Should -Be 'processed'
    }

    It 'forgets the failures once a handover succeeds' {
        # Self-healing, and it is what keeps a transient Platinum Notes wobble from
        # accumulating across hours into a stop. The counter shares the key
        # Invoke-PnBatchCycle already clears after a successful phase, and the key
        # `retry -Batch` already sweeps -- so no new operator surface exists to forget.
        $n = InModuleScope PnPipeline -Parameters @{ c = $script:cfg2 } {
            param($c)
            Mock Invoke-RestMethod { }
            $bad = [PSCustomObject]@{}
            $bad | Add-Member -MemberType ScriptMethod -Name ProcessBatch -Value {
                param([string]$InputRoot, [string]$OutputRoot, [string[]]$AudioPaths)
                return [PSCustomObject]@{ Success = $false; Started = $false; Reason = 'processing never started' }
            }
            $m = New-PnManifest -BatchId 'B5' -Now (Get-Date) -Units @(
                [PSCustomObject]@{
                    Name = 'Artist'; TrackCount = 1; Bytes = [long]1; OldestWrite = (Get-Date)
                    Albums = @([PSCustomObject]@{ RelPath = 'Artist\Album'; TrackCount = 1; Bytes = [long]1 })
                })
            $m.Phase = 'staged'
            Save-PnManifest -Config $c -Manifest $m
            Invoke-PnProcessPhase -Config $c -Worker $bad -Manifest $m | Out-Null

            $m.Phase = 'staged'
            $ok = [PSCustomObject]@{}
            $ok | Add-Member -MemberType ScriptMethod -Name ProcessBatch -Value {
                param([string]$InputRoot, [string]$OutputRoot, [string[]]$AudioPaths)
                return [PSCustomObject]@{ Success = $true; Started = $true; Reason = 'complete' }
            }
            Invoke-PnProcessPhase -Config $c -Worker $ok -Manifest $m | Out-Null
            Get-PnAttempt -Config $c -Key 'B5|process' -Phase 'handover' -Kind 'fault'
        }
        $n | Should -Be 0
    }
}

Describe 'The handover retry ladder' {
    <#
        Operator's cadence (2026-09-17): two clicks per attempt -- Invoke-PnAddFolder already
        clicks twice -- an attempt a minute, for fifteen minutes. It used to retry on the
        watcher's own cadence instead, once per PollIntervalSeconds, which left a 1006-track
        batch waiting 15 minutes over three attempts with the desktop already fine.
    #>

    BeforeEach {
        $script:lroot = Join-Path $TestDrive ('ladder' + [guid]::NewGuid().ToString('n').Substring(0, 6))
        $script:lcfg = @{
            Root = $script:lroot
            BatchesDir = (Join-Path $script:lroot 'batches'); FailedDir = (Join-Path $script:lroot 'failed')
            StateDir = (Join-Path $script:lroot 'state');     LogDir    = (Join-Path $script:lroot 'logs')
            PnInputDir = (Join-Path $script:lroot '2process'); PnOutputDir = (Join-Path $script:lroot 'processed')
            NtfyUrl = 'http://127.0.0.1:9/x'; MaxTransientAttempts = 3
            HandoverRetrySeconds = 1; HandoverRetryMinutes = 0.05      # 3 attempts, 1s apart
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $script:lcfg[$k] -Force | Out-Null
        }
        $d = Join-Path $script:lcfg.PnInputDir 'Artist\Album'
        New-Item -ItemType Directory -Path $d -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $d '01.flac') -Value 'a'
    }

    It 'reads "every 60s for 15 minutes" as fifteen attempts' {
        $p = InModuleScope PnPipeline {
            Get-PnHandoverRetryPlan -Config @{ HandoverRetrySeconds = 60; HandoverRetryMinutes = 15 }
        }
        $p.MaxAttempts     | Should -Be 15
        $p.IntervalSeconds | Should -Be 60
    }

    It 'takes one attempt and no waiting when either setting is 0' {
        $p = InModuleScope PnPipeline {
            @((Get-PnHandoverRetryPlan -Config @{ HandoverRetrySeconds = 0;  HandoverRetryMinutes = 15 }).MaxAttempts,
              (Get-PnHandoverRetryPlan -Config @{ HandoverRetrySeconds = 60; HandoverRetryMinutes = 0 }).MaxAttempts,
              (Get-PnHandoverRetryPlan -Config @{ HandoverRetrySeconds = -5; HandoverRetryMinutes = -5 }).MaxAttempts)
        }
        $p | Should -Be @(1, 1, 1)
    }

    It 're-drives within the same phase instead of waiting for the next tick' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:lcfg; fail = 2; id = 'L1' } {
            param($c, $fail, $id)
            Mock Invoke-RestMethod { }
            # Fails its handover $fail times, then succeeds.
            $w = [PSCustomObject]@{ Calls = 0; FailTimes = $fail }
            $w | Add-Member -MemberType ScriptMethod -Name ProcessBatch -Value {
                param([string]$InputRoot, [string]$OutputRoot, [string[]]$AudioPaths)
                $this.Calls++
                if ($this.Calls -le $this.FailTimes) {
                    return [PSCustomObject]@{ Success = $false; Started = $false
                        Reason = 'pn control failed: ADD FOLDER did not open the Browse For Folder dialog.' }
                }
                return [PSCustomObject]@{ Success = $true; Started = $true; Reason = 'complete' }
            }
            $m = New-PnManifest -BatchId $id -Now (Get-Date) -Units @(
                [PSCustomObject]@{ Name = 'Artist'; TrackCount = 1; Bytes = [long]1; OldestWrite = (Get-Date)
                    Albums = @([PSCustomObject]@{ RelPath = 'Artist\Album'; TrackCount = 1; Bytes = [long]1 }) })
            $m.Phase = 'staged'
            Save-PnManifest -Config $c -Manifest $m
            $res = Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $m
            [PSCustomObject]@{ Outcome = $res.Outcome; Calls = $w.Calls; Phase = $m.Phase
                               Log = (Get-Content -LiteralPath (Join-Path $c.LogDir "pipeline-$(Get-Date -f yyyy-MM-dd).log") -Raw) }
        }
        $r.Calls   | Should -Be 3 -Because 'it clicked again a second and a third time on its own'
        $r.Outcome | Should -Be 'ok'
        $r.Phase   | Should -Be 'processed'
        $r.Log     | Should -Match 'handover attempt 1 of 3 failed .*re-driving in 1s'
    }

    It 'stops the moment the handover works, or the batch would be enqueued twice' {
        # Re-driving after a SUCCESS would hand Platinum Notes the same tracks again. A stall
        # (Started, not Success) leaves at once too: Platinum Notes ran, so the click is not
        # the problem and Collect is the adjudicator.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:lcfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $calls = @{}
            foreach ($case in @(
                @{ Id = 'L4'; Result = [PSCustomObject]@{ Success = $true;  Started = $true; Reason = 'complete' } }
                @{ Id = 'L5'; Result = [PSCustomObject]@{ Success = $false; Started = $true; Reason = 'stalled' } }
            )) {
                $w = [PSCustomObject]@{ Calls = 0; Answer = $case.Result }
                $w | Add-Member -MemberType ScriptMethod -Name ProcessBatch -Value {
                    param([string]$InputRoot, [string]$OutputRoot, [string[]]$AudioPaths)
                    $this.Calls++
                    return $this.Answer
                }
                $m = New-PnManifest -BatchId $case.Id -Now (Get-Date) -Units @(
                    [PSCustomObject]@{ Name = 'Artist'; TrackCount = 1; Bytes = [long]1; OldestWrite = (Get-Date)
                        Albums = @([PSCustomObject]@{ RelPath = 'Artist\Album'; TrackCount = 1; Bytes = [long]1 }) })
                $m.Phase = 'staged'
                Save-PnManifest -Config $c -Manifest $m
                $null = Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $m
                $calls[$case.Id] = $w.Calls
            }
            $calls
        }
        $r['L4'] | Should -Be 1 -Because 'a successful handover must never be re-driven'
        $r['L5'] | Should -Be 1 -Because 'a stall means Platinum Notes ran; clicking again cannot help'
    }

    It 'gives up when the ladder is spent, without holding for another tick' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:lcfg; id = 'L2' } {
            param($c, $id)
            Mock Invoke-RestMethod { }
            $w = [PSCustomObject]@{ Calls = 0 }
            $w | Add-Member -MemberType ScriptMethod -Name ProcessBatch -Value {
                param([string]$InputRoot, [string]$OutputRoot, [string[]]$AudioPaths)
                $this.Calls++
                return [PSCustomObject]@{ Success = $false; Started = $false
                    Reason = 'pn control failed: ADD FOLDER did not open the Browse For Folder dialog.' }
            }
            $m = New-PnManifest -BatchId $id -Now (Get-Date) -Units @(
                [PSCustomObject]@{ Name = 'Artist'; TrackCount = 1; Bytes = [long]1; OldestWrite = (Get-Date)
                    Albums = @([PSCustomObject]@{ RelPath = 'Artist\Album'; TrackCount = 1; Bytes = [long]1 }) })
            $m.Phase = 'staged'
            Save-PnManifest -Config $c -Manifest $m
            $res = Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $m
            [PSCustomObject]@{ Outcome = $res.Outcome; Calls = $w.Calls; Phase = $m.Phase
                               Log = (Get-Content -LiteralPath (Join-Path $c.LogDir "pipeline-$(Get-Date -f yyyy-MM-dd).log") -Raw) }
        }
        $r.Calls   | Should -Be 3
        $r.Outcome | Should -Be 'systemic'
        $r.Phase   | Should -Be 'staged'
        $r.Log     | Should -Match 'handover to Platinum Notes failed 3 time\(s\)'
    }

    It 'runs the ladder once, not in full, after this batch has already spent its ladders' {
        # The ladder is for a cause that clears -- a desktop that comes back. Once a batch has
        # burned MaxTransientAttempts of them, Platinum Notes is broken rather than busy, and
        # a watchdog restart every 5 minutes would otherwise spend a quarter of an hour each
        # time clicking at it. The first ladders keep the operator's full 15 minutes.
        #
        # Since 2.50.0 a batch that reaches MaxHandoverLadders (default 3) is quarantined
        # instead, so the cap only applies while MaxHandoverLadders is ABOVE
        # MaxTransientAttempts. That is the configuration this pins.
        $script:lcfg.MaxHandoverLadders = 10
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:lcfg; id = 'L6' } {
            param($c, $id)
            Mock Invoke-RestMethod { }
            $w = [PSCustomObject]@{ Calls = 0 }
            $w | Add-Member -MemberType ScriptMethod -Name ProcessBatch -Value {
                param([string]$InputRoot, [string]$OutputRoot, [string[]]$AudioPaths)
                $this.Calls++
                return [PSCustomObject]@{ Success = $false; Started = $false
                    Reason = 'pn control failed: ADD FOLDER did not open the Browse For Folder dialog.' }
            }
            $m = New-PnManifest -BatchId $id -Now (Get-Date) -Units @(
                [PSCustomObject]@{ Name = 'Artist'; TrackCount = 1; Bytes = [long]1; OldestWrite = (Get-Date)
                    Albums = @([PSCustomObject]@{ RelPath = 'Artist\Album'; TrackCount = 1; Bytes = [long]1 }) })
            $m.Phase = 'staged'
            Save-PnManifest -Config $c -Manifest $m
            # Three ladders already spent on this batch (MaxTransientAttempts = 3).
            foreach ($i in 1..3) { $null = Add-PnAttempt -Config $c -Key "$id|process" -Phase 'handover' -Kind 'fault' }
            $res = Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $m
            [PSCustomObject]@{ Outcome = $res.Outcome; Calls = $w.Calls
                               Log = (Get-Content -LiteralPath (Join-Path $c.LogDir "pipeline-$(Get-Date -f yyyy-MM-dd).log") -Raw) }
        }
        $r.Calls   | Should -Be 1 -Because 'the ladder is capped once the batch has spent them'
        $r.Outcome | Should -Be 'systemic'
        $r.Log     | Should -Match 're-driving once'
    }

    It 'stops the ladder when a drain is requested, and holds the batch' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:lcfg; id = 'L3' } {
            param($c, $id)
            Mock Invoke-RestMethod { }
            $w = [PSCustomObject]@{ Calls = 0 }
            $w | Add-Member -MemberType ScriptMethod -Name ProcessBatch -Value {
                param([string]$InputRoot, [string]$OutputRoot, [string[]]$AudioPaths)
                $this.Calls++
                return [PSCustomObject]@{ Success = $false; Started = $false
                    Reason = 'pn control failed: ADD FOLDER did not open the Browse For Folder dialog.' }
            }
            $m = New-PnManifest -BatchId $id -Now (Get-Date) -Units @(
                [PSCustomObject]@{ Name = 'Artist'; TrackCount = 1; Bytes = [long]1; OldestWrite = (Get-Date)
                    Albums = @([PSCustomObject]@{ RelPath = 'Artist\Album'; TrackCount = 1; Bytes = [long]1 }) })
            $m.Phase = 'staged'
            Save-PnManifest -Config $c -Manifest $m
            Set-PnDrainRequested -Config $c -Requested $true
            $res = Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $m
            [PSCustomObject]@{ Outcome = $res.Outcome; Calls = $w.Calls; Phase = $m.Phase }
        }
        $r.Calls   | Should -Be 1 -Because 'a stop must not wait out the ladder'
        $r.Outcome | Should -Be 'transient'
        $r.Phase   | Should -Be 'staged'
    }
}

Describe 'The real worker started-gate on a resumed batch' {
    BeforeEach {
        $script:root3 = Join-Path $TestDrive 'gate'
        if (Test-Path $script:root3) { Remove-Item $script:root3 -Recurse -Force }
        $script:cfg3 = @{
            Root                = $script:root3
            StateDir            = (Join-Path $script:root3 'state')
            LogDir              = (Join-Path $script:root3 'logs')
            PnInputDir          = (Join-Path $script:root3 '2process')
            PnOutputDir         = (Join-Path $script:root3 'processed')
            StallTimeoutSeconds = 60
            PnBatchCeilingHours = 1
        }
        foreach ($k in @('StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $script:cfg3[$k] -Force | Out-Null
        }
    }

    It 'gives up when the gate says no and the output tree is empty' {
        # COLD is unchanged: no output anywhere, twice, is a control failure and must not
        # be allowed to quarantine a whole batch of good albums at Collect.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg3 } {
            param($c)
            Mock Start-PnApplication      { }
            Mock Invoke-PnAddFolder       { }
            Mock Invoke-PnStartButton     { }
            Mock Wait-PnProcessingStarted { [PSCustomObject]@{ Started = $false; Attempts = 2 } }
            Mock Wait-PnOutput            { [PSCustomObject]@{ Completed = $true; Reason = 'complete' } }

            $w = New-PnWorker -Config $c -Kind 'Real'
            $w.ProcessBatch($c.PnInputDir, $c.PnOutputDir, [string[]]@((Join-Path $c.PnInputDir 'x.flac')))
        }
        $r.Started | Should -BeFalse
        $r.Reason  | Should -Be 'processing never started'
    }

    It 'falls through to Wait-PnOutput when outputs already exist' {
        # WARM. The gate's negative is not evidence here: Platinum Notes skips a track
        # whose output is already on disk, so on a resume it can legitimately produce no
        # NEW file inside the gate's 2x180s. Wait-PnOutput's stall detector is the right
        # instrument from this point -- it returns 'stalled', Collect adjudicates, and the
        # batch moves. The gate still RUNS, because its -Retry re-clicks START and that
        # is worth keeping; only its negative stops being fatal.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg3 } {
            param($c)
            $d = [System.IO.Path]::Combine($c.PnOutputDir, 'Artist\Album')
            New-Item -ItemType Directory -Path $d -Force | Out-Null
            Set-Content -LiteralPath ([System.IO.Path]::Combine($d, '01_pn.mp3')) -Value 'x'

            Mock Start-PnApplication      { }
            Mock Invoke-PnAddFolder       { }
            Mock Invoke-PnStartButton     { }
            Mock Wait-PnProcessingStarted { [PSCustomObject]@{ Started = $false; Attempts = 2 } }
            Mock Wait-PnOutput            { [PSCustomObject]@{ Completed = $false; Reason = 'stalled' } }
            # Pinned: with Platinum Notes genuinely absent -- which it is on any machine
            # running this suite -- the stall is classified as AppLost instead, which is
            # the case below. This one isolates the gate's fall-through.
            Mock Get-PnApplicationState   { [PSCustomObject]@{ State = 'healthy'; Process = $null } }

            $w = New-PnWorker -Config $c -Kind 'Real'
            $w.ProcessBatch($c.PnInputDir, $c.PnOutputDir, [string[]]@((Join-Path $c.PnInputDir 'x.flac')))
        }
        # Started = true is the load-bearing half: it is what stops Invoke-PnProcessPhase
        # holding the batch, and what lets Collect ship the 92.8% that was already done.
        $r.Started | Should -BeTrue
        $r.Reason  | Should -Be 'stalled'
    }

    It 'asks for a relaunch when the resume stalls and Platinum Notes is gone' {
        # THE PRODUCTION SHAPE, end to end: a warm tree, a gate that cannot be satisfied,
        # a stall -- and Platinum Notes no longer there. Before the restart work this
        # advanced to Collect and quarantined every album PN had not reached. Now it comes
        # back AppLost, so the phase holds, the next tick relaunches PN, and the batch
        # resumes where it stopped.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg3 } {
            param($c)
            $d = [System.IO.Path]::Combine($c.PnOutputDir, 'Artist\Album')
            New-Item -ItemType Directory -Path $d -Force | Out-Null
            Set-Content -LiteralPath ([System.IO.Path]::Combine($d, '01_pn.mp3')) -Value 'x'

            Mock Start-PnApplication      { }
            Mock Invoke-PnAddFolder       { }
            Mock Invoke-PnStartButton     { }
            Mock Wait-PnProcessingStarted { [PSCustomObject]@{ Started = $false; Attempts = 2 } }
            Mock Wait-PnOutput            { [PSCustomObject]@{ Completed = $false; Reason = 'stalled' } }
            Mock Get-PnApplicationState   { [PSCustomObject]@{ State = 'absent'; Process = $null } }

            $w = New-PnWorker -Config $c -Kind 'Real'
            $w.ProcessBatch($c.PnInputDir, $c.PnOutputDir, [string[]]@((Join-Path $c.PnInputDir 'x.flac')))
        }
        $r.Started | Should -BeTrue
        $r.AppLost | Should -BeTrue
    }
}
