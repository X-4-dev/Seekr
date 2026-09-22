<#
    `stop` has two meanings, and the operator picks which.

    Until 2.44.0 there was exactly one drain: the watcher stopped when the CURRENT PHASE
    returned. That is the right stop for "I need this box back", and the wrong one for
    "finish what you are doing and then stop" -- which left the batch parked mid-flight,
    its albums already pulled off the stacks and nothing shipped.

    So the drain flag now carries a MODE:

        batch   finish every remaining phase of the batch in flight, then stop before
                assembling another. The default for `pn-control.ps1 stop`.
        phase   stop when the current phase returns, holding the batch where it is.
                `pn-control.ps1 stop -Phase`, and what a plain `stop` used to do.

    `stop -Now` is neither: it kills the watcher and is untouched by any of this.

    Both modes exit at the SAME final gate -- the between-batches check in Start-PnPipeline
    -- which is also why the watchdog's five-minute restart exits again immediately instead
    of assembling.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'The drain flag carries a mode' {
    BeforeEach {
        $script:mroot = Join-Path $TestDrive ('mode' + [guid]::NewGuid().ToString('n').Substring(0, 6))
        $script:mcfg  = @{ StateDir = (Join-Path $script:mroot 'state') }
        New-Item -ItemType Directory -Path $script:mcfg.StateDir -Force | Out-Null
    }

    It 'reports no mode when no stop has been asked for' {
        InModuleScope PnPipeline -Parameters @{ c = $script:mcfg } {
            param($c)
            Get-PnDrainMode -Config $c | Should -Be 'none'
        }
    }

    It 'records the mode it was asked for' {
        InModuleScope PnPipeline -Parameters @{ c = $script:mcfg } {
            param($c)
            Set-PnDrainRequested -Config $c -Requested $true -Mode 'batch'
            Get-PnDrainMode      -Config $c | Should -Be 'batch'
            Get-PnDrainRequested -Config $c | Should -BeTrue

            Set-PnDrainRequested -Config $c -Requested $true -Mode 'phase'
            Get-PnDrainMode -Config $c | Should -Be 'phase'
        }
    }

    It 'reads a drain file written before modes existed as a phase stop' {
        # A file left in StateDir by the version being upgraded FROM holds a bare
        # timestamp. Reading it as 'batch' would silently let a running batch continue
        # for hours after an operator asked for today's stop; 'phase' is what they asked
        # for, so ignorance resolves to the older, sooner meaning.
        InModuleScope PnPipeline -Parameters @{ c = $script:mcfg } {
            param($c)
            Set-Content -LiteralPath (Join-Path $c.StateDir 'drain') `
                -Value (Get-Date).ToString('o') -Encoding UTF8
            Get-PnDrainMode -Config $c | Should -Be 'phase'
        }
    }

    It 'defaults to a phase stop when no mode is named' {
        # Every caller that predates modes -- and every test written against them --
        # means the stop that existed when it was written.
        InModuleScope PnPipeline -Parameters @{ c = $script:mcfg } {
            param($c)
            Set-PnDrainRequested -Config $c -Requested $true
            Get-PnDrainMode -Config $c | Should -Be 'phase'
        }
    }

    It 'replaces the flag without leaving a temp file beside it' {
        # The flag used to say only WHETHER a stop was pending; its contents now decide
        # WHICH stop, so it is written through Write-PnFileAtomic like every other state
        # file in this module, rather than Set-Content's truncate-then-write.
        #
        # HONEST LIMIT: this does not prove atomicity. The tear window is microseconds and
        # a test hammering it passed against the unfixed writer, so there is no test here
        # that can fail for the right reason. What it does hold is the observable part --
        # the replace round-trips and cleans up after itself -- and the atomicity rests on
        # reusing the audited helper rather than on this test.
        InModuleScope PnPipeline -Parameters @{ c = $script:mcfg } {
            param($c)
            Set-PnDrainRequested -Config $c -Requested $true -Mode 'batch'
            Set-PnDrainRequested -Config $c -Requested $true -Mode 'phase'

            Get-PnDrainMode -Config $c | Should -Be 'phase'
            @(Get-ChildItem -LiteralPath $c.StateDir -Filter '*.tmp' -Force).Count |
                Should -Be 0 -Because 'an atomic replace removes its own temp'
        }
    }

    It 'has no mode once it is cleared' {
        InModuleScope PnPipeline -Parameters @{ c = $script:mcfg } {
            param($c)
            Set-PnDrainRequested -Config $c -Requested $true -Mode 'batch'
            Set-PnDrainRequested -Config $c -Requested $false
            Get-PnDrainMode      -Config $c | Should -Be 'none'
            Get-PnDrainRequested -Config $c | Should -BeFalse
        }
    }
}

Describe 'A batch-level stop finishes the batch it is in' {
    BeforeEach {
        $script:root      = Join-Path $TestDrive ('b' + [guid]::NewGuid().ToString('n').Substring(0, 6))
        $script:completed = Join-Path $script:root 'completed'
        $script:musicDl   = Join-Path $script:root 'music_download'
        $script:cfgPath   = Join-Path $script:root 'cfg.psd1'

        $script:cfg = @{
            Root                   = $script:root
            BatchesDir             = (Join-Path $script:root 'batches')
            FailedDir              = (Join-Path $script:root 'failed')
            StateDir               = (Join-Path $script:root 'state')
            LogDir                 = (Join-Path $script:root 'logs')
            PnInputDir             = (Join-Path $script:root '2process')
            PnOutputDir            = (Join-Path $script:root 'processed')
            LocalCompletedRoot     = $script:completed
            LocalMusicDownloadRoot = $script:musicDl
            BatchTargetTracks      = 500
            BatchMaxGB             = 60
            MaxTransientAttempts   = 3
            DiskMarginGB           = 0
            StallTimeoutSeconds    = 5
            PnBatchCeilingHours    = 1
            LogRetentionDays       = 30
            SummaryTime            = '08:00'
            PollIntervalSeconds    = 1
            NtfyUrl                = 'http://127.0.0.1:9/x'
            CleanEmptySourceDirs   = $true
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $script:cfg[$k] -Force | Out-Null
        }
        New-Item -ItemType Directory -Path $script:musicDl -Force | Out-Null
        $dir = Join-Path $script:completed 'Artist\Album'
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
        'a' | Set-Content (Join-Path $dir '01.flac') -NoNewline

        @"
@{
    Root              = '$script:root'
    DownloadSession   = 'x'
    CompletedPath     = '/completed'
    MusicDownloadPath = '/music_download'
    PnExePath         = 'C:\nope.exe'
    PnInputDir        = '$(Join-Path $script:root '2process')'
    PnOutputDir       = '$(Join-Path $script:root 'processed')'
    NtfyUrl           = 'http://127.0.0.1:9/x'
    PollIntervalSeconds = 1
    LocalCompletedRoot     = '$script:completed'
    LocalMusicDownloadRoot = '$script:musicDl'
}
"@ | Set-Content -Path $script:cfgPath -Encoding UTF8
    }

    It 'runs the remaining phases instead of stopping at the next boundary' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase  -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase -Config $c -Manifest $a.Manifest              | Out-Null

            # The same parked-at-'staged' state a phase stop holds. A batch stop runs it out.
            Set-PnDrainRequested -Config $c -Requested $true -Mode 'batch'
            Invoke-PnBatchCycle -Config $c -Transfer $t -Worker $w -Manifest (Get-PnActiveManifest -Config $c)
        }

        $r.Success | Should -BeTrue -Because 'a batch stop never interrupts the batch'
        $r.Outcome | Should -Be 'ok'
    }

    It 'exits the watcher between batches once the batch is done' {
        $phase = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; p = $script:cfgPath } {
            param($c, $p)
            Mock Invoke-RestMethod { }
            # A batch already in flight, parked where a phase stop would hold it.
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase  -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase -Config $c -Manifest $a.Manifest              | Out-Null

            Set-PnEnabled        -Config $c -Enabled $true
            Set-PnDrainRequested -Config $c -Requested $true -Mode 'batch'
            { Start-PnPipeline -ConfigPath $p -TransferKind 'Local' -WorkerKind 'Mock' -MaxTicks 3 } |
                Should -Not -Throw

            $m = Get-Content -LiteralPath (Join-Path $c.BatchesDir "$($a.Manifest.BatchId)\manifest.json") -Raw | ConvertFrom-Json
            [string]$m.Phase
        }

        # The batch RAN: a phase stop would have left it at 'staged' with nothing shipped.
        $phase | Should -Be 'done'
        $log = Get-ChildItem (Join-Path $script:root 'logs') -Filter '*.log' | Select-Object -First 1
        (Get-Content $log.FullName -Raw) | Should -Match 'drained, stopping'
    }

    It 'stops on the spot when no batch is in flight' {
        # There is nothing to finish, so a batch stop is the same stop as any other. This is
        # also the gate the watchdog's five-minute restart lands on, which is what keeps a
        # stopped pipeline stopped.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; p = $script:cfgPath } {
            param($c, $p)
            Mock Invoke-RestMethod { }
            Mock Invoke-PnAssemblePhase { throw 'a stop with no batch must not assemble one' }
            Set-PnEnabled        -Config $c -Enabled $true
            Set-PnDrainRequested -Config $c -Requested $true -Mode 'batch'
            { Start-PnPipeline -ConfigPath $p -TransferKind 'Local' -WorkerKind 'Mock' -MaxTicks 3 } |
                Should -Not -Throw
        }
        $log = Get-ChildItem (Join-Path $script:root 'logs') -Filter '*.log' | Select-Object -First 1
        (Get-Content $log.FullName -Raw) | Should -Match 'drained, stopping'
    }

    It 'holds and retries a batch whose phase fails, rather than taking the failure as its cue to stop' {
        # The operator's decision: "finish the batch" means finish it. A transient verdict
        # is retried on the next tick exactly as it would be without a stop pending, bounded
        # by the same MaxTransientAttempts. Stopping here instead would leave a half-done
        # batch for a reason that has nothing to do with the stop.
        $calls = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; p = $script:cfgPath } {
            param($c, $p)
            Mock Invoke-RestMethod { }
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $null = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)

            Mock Invoke-PnPullPhase { New-PnPhaseResult -Success $false -Outcome 'transient' -Message 'link down' }
            Set-PnEnabled        -Config $c -Enabled $true
            Set-PnDrainRequested -Config $c -Requested $true -Mode 'batch'
            Start-PnPipeline -ConfigPath $p -TransferKind 'Local' -WorkerKind 'Mock' -MaxTicks 2
            Should -Invoke Invoke-PnPullPhase -Times 2 -Exactly
            'checked'
        }
        $calls | Should -Be 'checked'
    }
}

Describe 'The handover ladder tells the two stops apart' {
    BeforeEach {
        $script:lroot = Join-Path $TestDrive ('lad' + [guid]::NewGuid().ToString('n').Substring(0, 6))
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

    It 'waits out the ladder for a batch stop, because re-driving is how the batch finishes' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:lcfg; id = 'LB1' } {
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
            Set-PnDrainRequested -Config $c -Requested $true -Mode 'batch'
            $res = Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $m
            [PSCustomObject]@{ Outcome = $res.Outcome; Calls = $w.Calls }
        }
        $r.Calls | Should -Be 3 -Because 'a batch stop asked for the batch to finish, not for the ladder to be cut short'
    }
}

Describe 'Both front doors name the same two stops' {
    BeforeEach {
        $script:croot = Join-Path $TestDrive ('cmd' + [guid]::NewGuid().ToString('n').Substring(0, 6))
        $script:cpath = Join-Path $script:croot 'cfg.psd1'
        New-Item -ItemType Directory -Path $script:croot -Force | Out-Null
        @"
@{
    Root              = '$script:croot'
    DownloadSession   = 'x'
    CompletedPath     = '/completed'
    MusicDownloadPath = '/music_download'
    PnExePath         = 'C:\nope.exe'
    PnInputDir        = '$(Join-Path $script:croot '2process')'
    PnOutputDir       = '$(Join-Path $script:croot 'processed')'
    NtfyUrl           = 'http://127.0.0.1:9/x'
}
"@ | Set-Content -Path $script:cpath -Encoding UTF8
    }

    It 'drain asks for a batch stop unless told otherwise' {
        Invoke-PnCommand -ConfigPath $script:cpath -Command 'drain' | Out-Null
        InModuleScope PnPipeline -Parameters @{ p = $script:cpath } {
            param($p)
            Get-PnDrainMode -Config (Get-PnConfig -Path $p) | Should -Be 'batch'
        }
    }

    It 'drain -DrainMode phase asks for a phase stop' {
        Invoke-PnCommand -ConfigPath $script:cpath -Command 'drain' -DrainMode 'phase' | Out-Null
        InModuleScope PnPipeline -Parameters @{ p = $script:cpath } {
            param($p)
            Get-PnDrainMode -Config (Get-PnConfig -Path $p) | Should -Be 'phase'
        }
    }

    It 'status reports which stop is pending' {
        $before = Invoke-PnCommand -ConfigPath $script:cpath -Command 'status'
        $before.Draining  | Should -BeFalse
        $before.DrainMode | Should -Be 'none'

        Invoke-PnCommand -ConfigPath $script:cpath -Command 'drain' | Out-Null
        $after = Invoke-PnCommand -ConfigPath $script:cpath -Command 'status'
        $after.Draining  | Should -BeTrue
        $after.DrainMode | Should -Be 'batch'
    }

    It 'enable clears the mode with the flag' {
        Invoke-PnCommand -ConfigPath $script:cpath -Command 'drain' | Out-Null
        Invoke-PnCommand -ConfigPath $script:cpath -Command 'enable' | Out-Null
        (Invoke-PnCommand -ConfigPath $script:cpath -Command 'status').DrainMode | Should -Be 'none'
    }
}

Describe 'pn-control.ps1 stop through powershell.exe -File' {
    <#
        The mapping from flags to mode is only real at the console, so it is tested there:
        a child powershell.exe running the actual script, against a DECOY watcher process
        shaped like the real one (`-File ...\pn-pipeline.ps1 run`), because `stop` refuses
        to request a drain when nothing is running.
    #>
    BeforeAll {
        $script:psExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
        $src = Split-Path -Parent $PSScriptRoot
        $script:ctl = Join-Path $TestDrive 'ctl'
        New-Item -ItemType Directory -Path $script:ctl -Force | Out-Null
        foreach ($item in @('PnPipeline.psd1', 'PnPipeline.psm1', 'pn-control.ps1')) {
            Copy-Item -LiteralPath (Join-Path $src $item) -Destination $script:ctl
        }
        foreach ($dir in @('Private', 'Public')) { Copy-Item -LiteralPath (Join-Path $src $dir) -Destination $script:ctl -Recurse }

        # A process Get-PnWatcherProcess matches and that does nothing at all. Its NAME is
        # the whole point: the shape it looks for is `-File <...>pn-pipeline.ps1 run`.
        $script:decoyDir = Join-Path $TestDrive 'decoy'
        New-Item -ItemType Directory -Path $script:decoyDir -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $script:decoyDir 'pn-pipeline.ps1') `
            -Value 'param($Action) Start-Sleep -Seconds 300' -Encoding UTF8

        function script:Start-DecoyWatcher {
            Start-Process -FilePath $script:psExe -PassThru -WindowStyle Hidden -ArgumentList @(
                '-NoProfile', '-ExecutionPolicy', 'Bypass',
                '-File', (Join-Path $script:decoyDir 'pn-pipeline.ps1'), 'run')
        }

        # A watcher that exits on its own a few seconds in, so a WAITING stop returns
        # promptly and its wait line can be read. The number in that line is the point.
        $script:shortDecoyDir = Join-Path $TestDrive 'decoy-short'
        New-Item -ItemType Directory -Path $script:shortDecoyDir -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $script:shortDecoyDir 'pn-pipeline.ps1') `
            -Value 'param($Action) Start-Sleep -Seconds 4' -Encoding UTF8

        function script:Start-ShortDecoyWatcher {
            Start-Process -FilePath $script:psExe -PassThru -WindowStyle Hidden -ArgumentList @(
                '-NoProfile', '-ExecutionPolicy', 'Bypass',
                '-File', (Join-Path $script:shortDecoyDir 'pn-pipeline.ps1'), 'run')
        }

        function script:Invoke-Control {
            param([string[]]$Arguments)
            $out = Join-Path $TestDrive ('o-' + [guid]::NewGuid().ToString('n') + '.txt')
            $err = Join-Path $TestDrive ('e-' + [guid]::NewGuid().ToString('n') + '.txt')
            $all = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', (Join-Path $script:ctl 'pn-control.ps1')) + $Arguments +
                   @('-ScriptRoot', $script:ctl, '-TaskName', 'PnDrainModeTestNoSuchTask')
            $p = Start-Process -FilePath $script:psExe -ArgumentList $all -PassThru -Wait -NoNewWindow `
                -RedirectStandardOutput $out -RedirectStandardError $err
            $text = ''
            foreach ($f in @($out, $err)) { if (Test-Path -LiteralPath $f) { $text += [string](Get-Content -LiteralPath $f -Raw) } }
            [PSCustomObject]@{ ExitCode = $p.ExitCode; Text = $text }
        }
    }

    BeforeEach {
        $script:sroot = Join-Path $TestDrive ('s' + [guid]::NewGuid().ToString('n').Substring(0, 6))
        $script:spath = Join-Path $script:sroot 'cfg.psd1'
        New-Item -ItemType Directory -Path $script:sroot -Force | Out-Null
        @"
@{
    Root              = '$script:sroot'
    DownloadSession   = 'x'
    CompletedPath     = '/completed'
    MusicDownloadPath = '/music_download'
    PnExePath         = 'C:\nope.exe'
    PnInputDir        = '$(Join-Path $script:sroot '2process')'
    PnOutputDir       = '$(Join-Path $script:sroot 'processed')'
    NtfyUrl           = 'http://127.0.0.1:9/x'
}
"@ | Set-Content -Path $script:spath -Encoding UTF8
        Invoke-PnCommand -ConfigPath $script:spath -Command 'enable' | Out-Null
        $script:decoy = Start-DecoyWatcher
    }

    AfterEach {
        if ($script:decoy) { try { Stop-Process -Id $script:decoy.Id -Force -ErrorAction SilentlyContinue } catch { } }
    }

    function script:Get-Mode {
        InModuleScope PnPipeline -Parameters @{ p = $script:spath } {
            param($p)
            Get-PnDrainMode -Config (Get-PnConfig -Path $p)
        }
    }

    It 'asks for a batch stop by default, and says the batch finishes first' {
        $r = Invoke-Control -Arguments @('stop', '-NoWait', '-ConfigPath', $script:spath)
        $r.ExitCode | Should -Be 0 -Because $r.Text
        Get-Mode | Should -Be 'batch'
        $r.Text | Should -Match 'finishes'
    }

    It 'asks for a phase stop with -Phase' {
        $r = Invoke-Control -Arguments @('stop', '-Phase', '-NoWait', '-ConfigPath', $script:spath)
        $r.ExitCode | Should -Be 0 -Because $r.Text
        Get-Mode | Should -Be 'phase'
    }

    It 'accepts -Stage as the alias of -Phase' {
        $r = Invoke-Control -Arguments @('stop', '-Stage', '-NoWait', '-ConfigPath', $script:spath)
        $r.ExitCode | Should -Be 0 -Because $r.Text
        Get-Mode | Should -Be 'phase'
    }

    It 'says in the status verdict that a stop is pending, and which' {
        # The verdict is the line an operator acts on, and it already calls out a spent
        # budget for the same reason: a watcher that is running but on its way out looks
        # exactly like one that is not, and the difference is hours of work.
        $null = Invoke-Control -Arguments @('stop', '-NoWait', '-ConfigPath', $script:spath)
        $r = Invoke-Control -Arguments @('status', '-ConfigPath', $script:spath)
        $r.ExitCode | Should -Be 0 -Because $r.Text
        $r.Text | Should -Match 'STOPPING - a batch stop is pending'
    }

    It 'says a pending stop cannot complete while the pipeline is disabled' {
        # DISABLED + a pending stop NEVER exits: the loop tests the enabled flag at the top
        # of the tick and never reaches the stop check -- the interaction this script's own
        # header calls the most important one in it. Saying STOPPING here was a confident
        # falsehood, and it contradicted the IDLE line printed underneath it.
        #
        # Re-enabling is NOT a way out, and must not be offered as one: `enable` clears the
        # flag, so it ends the stop rather than letting it complete.
        $null = Invoke-Control -Arguments @('stop', '-NoWait', '-ConfigPath', $script:spath)
        Invoke-PnCommand -ConfigPath $script:spath -Command 'disable' | Out-Null

        $r = Invoke-Control -Arguments @('status', '-ConfigPath', $script:spath)
        $r.ExitCode | Should -Be 0 -Because $r.Text
        $r.Text | Should -Match 'STUCK - a batch stop is pending'
        $r.Text | Should -Not -Match 'STOPPING'
        $r.Text | Should -Match 'stop -Now'
    }

    It 'says how to land a pending batch stop sooner, not only how to cancel it' {
        # After a plain `stop` turns out to mean four more hours, the likelier question is
        # "can I have it sooner" rather than "can I take it back".
        $null = Invoke-Control -Arguments @('stop', '-NoWait', '-ConfigPath', $script:spath)
        $r = Invoke-Control -Arguments @('status', '-ConfigPath', $script:spath)
        $r.Text | Should -Match 'stop -Phase'
    }

    It 'tells a disabled pipeline to re-issue the stop, not merely to re-enable' {
        # The refusal predates the two stops and has the same inaccuracy: `enable` clears
        # the flag, so re-enabling alone leaves a running pipeline with no stop pending.
        Invoke-PnCommand -ConfigPath $script:spath -Command 'disable' | Out-Null
        $r = Invoke-Control -Arguments @('stop', '-NoWait', '-ConfigPath', $script:spath)
        $r.Text | Should -Match 'DISABLED'
        $r.Text | Should -Match 're-issue|then stop again'
        Get-Mode | Should -Be 'none' -Because 'the refusal must not leave a stop pending'
    }

    It 'waits the batch ceiling for a batch stop and the drain wait for a phase stop' {
        # DrainWaitMinutes (60) is sized for one phase returning. A whole batch routinely
        # outlasts it -- Process alone runs for hours -- so a batch stop that waited it out
        # would warn about a pipeline doing exactly what it was told, on every healthy stop.
        Stop-Process -Id $script:decoy.Id -Force -ErrorAction SilentlyContinue
        $script:decoy = Start-ShortDecoyWatcher
        $batch = Invoke-Control -Arguments @('stop', '-ConfigPath', $script:spath)
        $batch.Text | Should -Match 'PnBatchCeilingHours'
        $batch.Text | Should -Match 'watcher exited'

        Invoke-PnCommand -ConfigPath $script:spath -Command 'enable' | Out-Null
        $script:decoy = Start-ShortDecoyWatcher
        $phase = Invoke-Control -Arguments @('stop', '-Phase', '-ConfigPath', $script:spath)
        $phase.Text | Should -Match 'DrainWaitMinutes'
    }
}
