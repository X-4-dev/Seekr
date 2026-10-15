<#
    Repairing Platinum Notes, as opposed to merely surviving it.

    [[pn-process-handover-lock]] made the pipeline SURVIVE a Platinum Notes crash: a
    resumed batch stops locking and lands on Collect. It did not make it REPAIR one, and
    there were two holes left.

      1. Start-PnApplication is called from exactly ONE place -- the top of ProcessBatch.
         Once the phase is inside Wait-PnOutput nothing looks at Platinum Notes again, so
         a crash at track 2307 of 2485 just froze the output signature, stalled after
         StallTimeoutSeconds, advanced, and quarantined the remaining albums. Platinum
         Notes was never relaunched and the last 7% was never attempted.

      2. The launch guard was `Get-Process -Name 'Platinum Notes'` -- process EXISTENCE,
         not health. A hung Platinum Notes, or one sitting in a WER dialog, or one that
         lost its main window, satisfies it. Start-PnApplication returned immediately,
         Get-PnMainWindow threw 'has no main window', and no code path anywhere in the
         module ever killed it -- so every subsequent batch hit the same wall until a
         human intervened.

    THE SAFETY CONSTRAINT THAT SHAPES ALL OF THIS: never kill a Platinum Notes that might
    be working. Losing in-flight mastering is worse than waiting. So `Responding` does NOT
    authorise a kill -- a WPF app mastering audio can peg its UI thread and read
    Responding = $false while perfectly healthy. The evidence used is a main window handle
    of zero, and even that is vetoed by FRESH OUTPUT ON DISK: Platinum Notes writes
    *_pn.* files itself, so they cannot be faked by a bug in our own reporting. That is
    the same veto device the hung-watcher takeover already uses.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Get-PnApplicationState' {
    It 'reports absent when there is no process at all' {
        $s = InModuleScope PnPipeline {
            Mock Get-Process { $null }
            (Get-PnApplicationState).State
        }
        $s | Should -Be 'absent'
    }

    It 'reports wedged for a process with no main window' {
        # A crashed-but-alive Platinum Notes: the process object exists, so the old
        # existence check said "running" and never relaunched it.
        $s = InModuleScope PnPipeline {
            Mock Get-Process { [PSCustomObject]@{ Id = 42; MainWindowHandle = [IntPtr]::Zero } }
            (Get-PnApplicationState).State
        }
        $s | Should -Be 'wedged'
    }

    It 'reports healthy for a process with a real main window' {
        $s = InModuleScope PnPipeline {
            Mock Get-Process { [PSCustomObject]@{ Id = 42; MainWindowHandle = [IntPtr]1234 } }
            (Get-PnApplicationState).State
        }
        $s | Should -Be 'healthy'
    }
}

Describe 'Test-PnOutputActivity' {
    BeforeEach {
        $script:root = Join-Path $TestDrive 'activity'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }
        $script:cfg = @{
            Root = $script:root; PnOutputDir = (Join-Path $script:root 'processed')
        }
        New-Item -ItemType Directory -Path $script:cfg.PnOutputDir -Force | Out-Null
    }

    It 'is false for an output tree with nothing in it' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Test-PnOutputActivity -Config $c -WithinSeconds 180 -Now (Get-Date)
        }
        $r | Should -BeFalse
    }

    It 'is true when an output was written inside the window' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $f = [System.IO.Path]::Combine($c.PnOutputDir, '01_pn.mp3')
            Set-Content -LiteralPath $f -Value 'x'
            Test-PnOutputActivity -Config $c -WithinSeconds 180 -Now (Get-Date)
        }
        $r | Should -BeTrue
    }

    It 'is false when the only output is older than the window' {
        # The veto has to expire, or a batch that died hours ago would protect a wedged
        # Platinum Notes for ever.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $f = [System.IO.Path]::Combine($c.PnOutputDir, '01_pn.mp3')
            Set-Content -LiteralPath $f -Value 'x'
            (Get-Item -LiteralPath $f).LastWriteTime = (Get-Date).AddHours(-2)
            Test-PnOutputActivity -Config $c -WithinSeconds 180 -Now (Get-Date)
        }
        $r | Should -BeFalse
    }

    It 'ignores files that are not Platinum Notes output' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Set-Content -LiteralPath ([System.IO.Path]::Combine($c.PnOutputDir, 'cover.jpg')) -Value 'x'
            Test-PnOutputActivity -Config $c -WithinSeconds 180 -Now (Get-Date)
        }
        $r | Should -BeFalse
    }
}

Describe 'Get-PnApplicationRecovery' {
    BeforeEach {
        $script:root2 = Join-Path $TestDrive 'recov'
        if (Test-Path $script:root2) { Remove-Item $script:root2 -Recurse -Force }
        $script:cfg2 = @{
            Root                = $script:root2
            LogDir              = (Join-Path $script:root2 'logs')
            PnOutputDir         = (Join-Path $script:root2 'processed')
            StallTimeoutSeconds = 180
        }
        foreach ($k in @('LogDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $script:cfg2[$k] -Force | Out-Null
        }
    }

    It 'does nothing when Platinum Notes is healthy' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg2 } {
            param($c)
            Mock Get-Process { [PSCustomObject]@{ Id = 42; MainWindowHandle = [IntPtr]1234 } }
            Get-PnApplicationRecovery -Config $c -Now (Get-Date)
        }
        $r.Action | Should -Be 'none'
    }

    It 'launches when Platinum Notes is absent' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg2 } {
            param($c)
            Mock Get-Process { $null }
            Get-PnApplicationRecovery -Config $c -Now (Get-Date)
        }
        $r.Action | Should -Be 'launch'
    }

    It 'restarts a wedged Platinum Notes that has produced nothing recently' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg2 } {
            param($c)
            Mock Get-Process { [PSCustomObject]@{ Id = 42; MainWindowHandle = [IntPtr]::Zero } }
            Get-PnApplicationRecovery -Config $c -Now (Get-Date)
        }
        $r.Action | Should -Be 'restart'
        $r.Pid    | Should -Be 42
    }

    It 'REFUSES to restart a wedged Platinum Notes that is still writing output' {
        # The load-bearing test. A window handle of zero is evidence, not proof, and the
        # cost of being wrong is destroying in-flight mastering. Output on disk is written
        # by Platinum Notes itself, so it cannot be faked by a defect in our own reporting.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg2 } {
            param($c)
            Mock Get-Process { [PSCustomObject]@{ Id = 42; MainWindowHandle = [IntPtr]::Zero } }
            Set-Content -LiteralPath ([System.IO.Path]::Combine($c.PnOutputDir, '01_pn.mp3')) -Value 'x'
            Get-PnApplicationRecovery -Config $c -Now (Get-Date)
        }
        $r.Action | Should -Be 'none'
        $r.Reason | Should -Match 'output'
    }
}

Describe 'A stall is classified by whether Platinum Notes survived it' {
    BeforeEach {
        $script:root3 = Join-Path $TestDrive 'stall'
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

    It 'reports AppLost when the stall is because Platinum Notes vanished' {
        # THE GAP THIS CLOSES. Platinum Notes dying at track 2307 of 2485 froze the output
        # signature; Wait-PnOutput called that a stall, the phase advanced, and Collect
        # quarantined the remaining albums -- with nothing ever relaunching PN. A stall
        # with PN GONE is a different event from a stall with PN running, and only the
        # first is worth retrying.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg3 } {
            param($c)
            Mock Start-PnApplication      { }
            Mock Invoke-PnAddFolder       { }
            Mock Invoke-PnStartButton     { }
            Mock Wait-PnProcessingStarted { [PSCustomObject]@{ Started = $true; Attempts = 1 } }
            Mock Wait-PnOutput            { [PSCustomObject]@{ Completed = $false; Reason = 'stalled' } }
            Mock Get-PnApplicationState   { [PSCustomObject]@{ State = 'absent'; Process = $null } }

            $w = New-PnWorker -Config $c -Kind 'Real'
            $w.ProcessBatch($c.PnInputDir, $c.PnOutputDir, [string[]]@((Join-Path $c.PnInputDir 'x.flac')))
        }
        $r.Started | Should -BeTrue
        $r.AppLost | Should -BeTrue
    }

    It 'leaves an ordinary stall alone when Platinum Notes is still healthy' {
        # Unchanged behaviour, and it must stay unchanged: PN running but giving up on
        # some tracks is exactly what Collect's quarantine is for. Retrying that would
        # loop instead of recording the shortfall.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg3 } {
            param($c)
            Mock Start-PnApplication      { }
            Mock Invoke-PnAddFolder       { }
            Mock Invoke-PnStartButton     { }
            Mock Wait-PnProcessingStarted { [PSCustomObject]@{ Started = $true; Attempts = 1 } }
            Mock Wait-PnOutput            { [PSCustomObject]@{ Completed = $false; Reason = 'stalled' } }
            Mock Get-PnApplicationState   { [PSCustomObject]@{ State = 'healthy'; Process = $null } }

            $w = New-PnWorker -Config $c -Kind 'Real'
            $w.ProcessBatch($c.PnInputDir, $c.PnOutputDir, [string[]]@((Join-Path $c.PnInputDir 'x.flac')))
        }
        $r.Started | Should -BeTrue
        $r.Reason  | Should -Be 'stalled'
        [bool]$r.AppLost | Should -BeFalse
    }
}

Describe 'The phase retries a lost Platinum Notes instead of quarantining the remainder' {
    BeforeEach {
        $script:root4 = Join-Path $TestDrive 'phase'
        if (Test-Path $script:root4) { Remove-Item $script:root4 -Recurse -Force }
        $script:cfg4 = @{
            Root                 = $script:root4
            BatchesDir           = (Join-Path $script:root4 'batches')
            FailedDir            = (Join-Path $script:root4 'failed')
            StateDir             = (Join-Path $script:root4 'state')
            LogDir               = (Join-Path $script:root4 'logs')
            PnInputDir           = (Join-Path $script:root4 '2process')
            PnOutputDir          = (Join-Path $script:root4 'processed')
            NtfyUrl              = 'http://127.0.0.1:9/x'
            MaxTransientAttempts = 3
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $script:cfg4[$k] -Force | Out-Null
        }
        $d = Join-Path $script:cfg4.PnInputDir 'Artist\Album'
        New-Item -ItemType Directory -Path $d -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $d '01.flac') -Value 'a'
    }

    It 'holds the batch at staged so the next tick can relaunch and resume' {
        # The next tick calls Start-PnApplication, which now RELAUNCHES rather than
        # short-circuiting, and the resume works because of the warm-tree fall-through.
        # Advancing here instead would quarantine every album PN had not reached.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg4 } {
            param($c)
            Mock Invoke-RestMethod { }
            $w = [PSCustomObject]@{}
            $w | Add-Member -MemberType ScriptMethod -Name ProcessBatch -Value {
                param([string]$InputRoot, [string]$OutputRoot, [string[]]$AudioPaths)
                return [PSCustomObject]@{
                    Success = $false; Started = $true; AppLost = $true
                    Reason  = 'Platinum Notes was absent when the batch stalled'
                }
            }
            $m = New-PnManifest -BatchId 'C1' -Now (Get-Date) -Units @(
                [PSCustomObject]@{
                    Name = 'Artist'; TrackCount = 1; Bytes = [long]1; OldestWrite = (Get-Date)
                    Albums = @([PSCustomObject]@{ RelPath = 'Artist\Album'; TrackCount = 1; Bytes = [long]1 })
                })
            $m.Phase = 'staged'
            Save-PnManifest -Config $c -Manifest $m
            $res = Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $m
            [PSCustomObject]@{
                Outcome = $res.Outcome; Phase = $m.Phase
                Count   = (Get-PnAttempt -Config $c -Key 'C1|process' -Phase 'applost' -Kind 'fault')
            }
        }
        $r.Outcome | Should -Be 'transient'
        $r.Phase   | Should -Be 'staged'
        $r.Count   | Should -Be 1
    }

    It 'gives up and collects what exists once the relaunches are exhausted' {
        # A Platinum Notes that dies on every attempt must not retry for ever. Same
        # landing as an exhausted handover: Collect ships the complete albums and
        # quarantines the rest.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg4 } {
            param($c)
            Mock Invoke-RestMethod { }
            $out = [System.IO.Path]::Combine($c.PnOutputDir, 'Artist\Album')
            New-Item -ItemType Directory -Path $out -Force | Out-Null
            Set-Content -LiteralPath ([System.IO.Path]::Combine($out, '01_pn.mp3')) -Value 'x'

            $w = [PSCustomObject]@{}
            $w | Add-Member -MemberType ScriptMethod -Name ProcessBatch -Value {
                param([string]$InputRoot, [string]$OutputRoot, [string[]]$AudioPaths)
                return [PSCustomObject]@{
                    Success = $false; Started = $true; AppLost = $true
                    Reason  = 'Platinum Notes was absent when the batch stalled'
                }
            }
            $m = New-PnManifest -BatchId 'C2' -Now (Get-Date) -Units @(
                [PSCustomObject]@{
                    Name = 'Artist'; TrackCount = 1; Bytes = [long]1; OldestWrite = (Get-Date)
                    Albums = @([PSCustomObject]@{ RelPath = 'Artist\Album'; TrackCount = 1; Bytes = [long]1 })
                })
            $m.Phase = 'staged'
            Save-PnManifest -Config $c -Manifest $m
            $first = Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $m
            $last  = $first
            foreach ($i in 2..3) { $last = Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $m }
            [PSCustomObject]@{
                FirstOutcome = $first.Outcome; FirstPhase = $first.Manifest.Phase
                Success = $last.Success; Outcome = $last.Outcome; Phase = $m.Phase
            }
        }
        # Non-vacuous: the FIRST attempt must still hold. Without that assertion this test
        # passes on the old code too, which advanced on any result carrying Started = true.
        $r.FirstOutcome | Should -Be 'transient'
        $r.Success      | Should -BeTrue
        $r.Phase        | Should -Be 'processed'
    }

    It 'counts a lost application separately from a failed handover' {
        # Two different faults sharing one counter would let three of each add up to a
        # premature give-up. They share the counter FILE -- so one Clear-PnAttempt and one
        # `retry -Batch` still sweep both -- but not the tally.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg4 } {
            param($c)
            Mock Invoke-RestMethod { }
            $lost = [PSCustomObject]@{}
            $lost | Add-Member -MemberType ScriptMethod -Name ProcessBatch -Value {
                param([string]$InputRoot, [string]$OutputRoot, [string[]]$AudioPaths)
                return [PSCustomObject]@{ Success = $false; Started = $true; AppLost = $true; Reason = 'gone' }
            }
            $cold = [PSCustomObject]@{}
            $cold | Add-Member -MemberType ScriptMethod -Name ProcessBatch -Value {
                param([string]$InputRoot, [string]$OutputRoot, [string[]]$AudioPaths)
                return [PSCustomObject]@{ Success = $false; Started = $false; Reason = 'processing never started' }
            }
            $m = New-PnManifest -BatchId 'C3' -Now (Get-Date) -Units @(
                [PSCustomObject]@{
                    Name = 'Artist'; TrackCount = 1; Bytes = [long]1; OldestWrite = (Get-Date)
                    Albums = @([PSCustomObject]@{ RelPath = 'Artist\Album'; TrackCount = 1; Bytes = [long]1 })
                })
            $m.Phase = 'staged'
            Save-PnManifest -Config $c -Manifest $m
            Invoke-PnProcessPhase -Config $c -Worker $lost -Manifest $m | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $cold -Manifest $m | Out-Null
            [PSCustomObject]@{
                Lost     = (Get-PnAttempt -Config $c -Key 'C3|process' -Phase 'applost'  -Kind 'fault')
                Handover = (Get-PnAttempt -Config $c -Key 'C3|process' -Phase 'handover' -Kind 'fault')
            }
        }
        $r.Lost     | Should -Be 1
        $r.Handover | Should -Be 1
    }
}

Describe 'A process that is still starting is not wedged' {
    BeforeEach {
        $script:root5 = Join-Path $TestDrive 'young'
        if (Test-Path $script:root5) { Remove-Item $script:root5 -Recurse -Force }
        $script:cfg5 = @{
            Root = $script:root5; LogDir = (Join-Path $script:root5 'logs')
            PnOutputDir = (Join-Path $script:root5 'processed'); StallTimeoutSeconds = 180
        }
        foreach ($k in @('LogDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $script:cfg5[$k] -Force | Out-Null
        }
    }

    It 'reports starting for a young process with no window yet' {
        # MainWindowHandle is 0 for the first seconds of ANY process's life. Without this
        # guard, an operator launching Platinum Notes by hand while the watcher happened to
        # be entering its process phase would have it killed a second later: a fresh batch
        # has no recent output, so the veto is empty and nothing else objected.
        $s = InModuleScope PnPipeline {
            Mock Get-Process { [PSCustomObject]@{ Id = 42; MainWindowHandle = [IntPtr]::Zero; StartTime = (Get-Date) } }
            (Get-PnApplicationState -Now (Get-Date)).State
        }
        $s | Should -Be 'starting'
    }

    It 'reports wedged once the process is old enough to have had a window' {
        $s = InModuleScope PnPipeline {
            Mock Get-Process { [PSCustomObject]@{ Id = 42; MainWindowHandle = [IntPtr]::Zero; StartTime = (Get-Date).AddMinutes(-10) } }
            (Get-PnApplicationState -Now (Get-Date)).State
        }
        $s | Should -Be 'wedged'
    }

    It 'waits rather than restarting while it is still starting' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg5 } {
            param($c)
            Mock Get-Process { [PSCustomObject]@{ Id = 42; MainWindowHandle = [IntPtr]::Zero; StartTime = (Get-Date) } }
            Get-PnApplicationRecovery -Config $c -Now (Get-Date)
        }
        $r.Action | Should -Be 'none'
        $r.State  | Should -Be 'starting'
    }

    It 'judges normally when StartTime cannot be read' {
        # StartTime throws AccessDenied for a process owned by another user. Falling through
        # to the ordinary judgement keeps the repair working, and the output veto is still in
        # front of any kill. The opposite choice would let one unreadable property disable
        # recovery permanently.
        $s = InModuleScope PnPipeline {
            $p = [PSCustomObject]@{ Id = 42; MainWindowHandle = [IntPtr]::Zero }
            $p | Add-Member -MemberType ScriptProperty -Name StartTime -Value { throw 'Access is denied' }
            Mock Get-Process { $p }.GetNewClosure()
            (Get-PnApplicationState -Now (Get-Date)).State
        }
        $s | Should -Be 'wedged'
    }
}

Describe 'Start-PnApplication orchestration' {
    BeforeEach {
        $script:root6 = Join-Path $TestDrive 'orch'
        if (Test-Path $script:root6) { Remove-Item $script:root6 -Recurse -Force }
        $script:cfg6 = @{
            Root = $script:root6; LogDir = (Join-Path $script:root6 'logs')
            PnOutputDir = (Join-Path $script:root6 'processed'); StallTimeoutSeconds = 180
            PnExePath = (Join-Path $script:root6 'pn.exe')
        }
        foreach ($k in @('LogDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $script:cfg6[$k] -Force | Out-Null
        }
    }

    It 'neither kills nor launches when Platinum Notes is healthy' {
        $calls = InModuleScope PnPipeline -Parameters @{ c = $script:cfg6 } {
            param($c)
            $script:pnCalls = New-Object System.Collections.ArrayList
            Mock Get-PnApplicationRecovery { [PSCustomObject]@{ Action='none'; State='healthy'; Pid=42; Reason='running' } }
            Mock Stop-Process               { [void]$script:pnCalls.Add('kill') }
            Mock Invoke-PnApplicationLaunch { [void]$script:pnCalls.Add('launch') }
            Start-PnApplication -Config $c
            ,@($script:pnCalls)
        }
        $calls.Count | Should -Be 0
    }

    It 'launches without killing when Platinum Notes is absent' {
        $calls = InModuleScope PnPipeline -Parameters @{ c = $script:cfg6 } {
            param($c)
            $script:pnCalls = New-Object System.Collections.ArrayList
            Mock Get-PnApplicationRecovery { [PSCustomObject]@{ Action='launch'; State='absent'; Pid=0; Reason='not running' } }
            Mock Stop-Process               { [void]$script:pnCalls.Add('kill') }
            Mock Invoke-PnApplicationLaunch { [void]$script:pnCalls.Add('launch') }
            Start-PnApplication -Config $c
            ,@($script:pnCalls)
        }
        @($calls) | Should -Be @('launch')
    }

    It 'kills BEFORE launching when Platinum Notes is wedged' {
        # The ORDER is the assertion. Launching first would hit the mik-pnpipe
        # single-instance guard -- the second process shows "Only one instance..." and
        # exits -- so a launch-then-kill would leave NOTHING running at all.
        $calls = InModuleScope PnPipeline -Parameters @{ c = $script:cfg6 } {
            param($c)
            $script:pnCalls = New-Object System.Collections.ArrayList
            Mock Get-PnApplicationRecovery { [PSCustomObject]@{ Action='restart'; State='wedged'; Pid=42; Reason='no main window' } }
            Mock Stop-Process               { [void]$script:pnCalls.Add("kill:$Id") }
            Mock Get-Process                { $null }
            Mock Invoke-PnApplicationLaunch { [void]$script:pnCalls.Add('launch') }
            Start-PnApplication -Config $c
            ,@($script:pnCalls)
        }
        $calls[0] | Should -Be 'kill:42'
        $calls[1] | Should -Be 'launch'
    }

    It 'waits for the killed process to actually exit before launching' {
        # Stop-Process returns before the process has finished dying, and a half-dead
        # Platinum Notes still holds the named pipe.
        $calls = InModuleScope PnPipeline -Parameters @{ c = $script:cfg6 } {
            param($c)
            $script:pnCalls = New-Object System.Collections.ArrayList
            $dying = [PSCustomObject]@{ Id = 42 }
            $dying | Add-Member -MemberType ScriptMethod -Name WaitForExit -Value {
                param($ms) [void]$script:pnCalls.Add('waited'); return $true
            }
            Mock Get-PnApplicationRecovery { [PSCustomObject]@{ Action='restart'; State='wedged'; Pid=42; Reason='no main window' } }
            Mock Stop-Process               { [void]$script:pnCalls.Add('kill') }
            Mock Get-Process                { $dying }.GetNewClosure()
            Mock Invoke-PnApplicationLaunch { [void]$script:pnCalls.Add('launch') }
            Start-PnApplication -Config $c
            ,@($script:pnCalls)
        }
        @($calls) | Should -Be @('kill','waited','launch')
    }

    It 'does NOT launch when the wedged process could not be killed' {
        # Launching alongside a live wedged Platinum Notes is the worst outcome available:
        # the new process exits on the single-instance guard and the wedged one remains,
        # so the pipeline would have spent its repair and changed nothing.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg6 } {
            param($c)
            $script:pnCalls = New-Object System.Collections.ArrayList
            Mock Get-PnApplicationRecovery { [PSCustomObject]@{ Action='restart'; State='wedged'; Pid=42; Reason='no main window' } }
            Mock Stop-Process               { throw 'Access is denied' }
            Mock Invoke-PnApplicationLaunch { [void]$script:pnCalls.Add('launch') }
            $threw = $false; $msg = ''
            try { Start-PnApplication -Config $c } catch { $threw = $true; $msg = $_.Exception.Message }
            [PSCustomObject]@{ Threw = $threw; Message = $msg; Launched = @($script:pnCalls).Count }
        }
        $r.Threw    | Should -BeTrue
        $r.Message  | Should -Match '42'
        $r.Launched | Should -Be 0
    }
}
