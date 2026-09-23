<#
    The beat that matters most, and the one that was hardest to get right.

    The `process` phase is the pipeline's longest and quietest: Platinum Notes masters the
    whole batch while the watcher does nothing but poll for output files, for as long as
    PnBatchCeilingHours allows. It is also where both known hangs happened. So it is
    exactly where a heartbeat has to work -- and exactly where a heartbeat that SILENTLY
    fails is at its most dangerous, because after HeartbeatStaleMinutes the watchdog would
    kill a perfectly healthy watcher in the middle of a batch.

    Two things conspire to make that failure silent:

      * Wait-PnOutput calls the poll callback inside `try { & $OnPoll } catch { }` FROM THE
        SECOND POLL ONWARD, so an exception in it vanishes by design -- reporting must
        never sink the work. **The FIRST call is deliberately unguarded**, which is what
        turns a structurally broken callback into a loud startup failure instead of a
        silent one; see the two tests at the end of this file. That asymmetry was added
        after this docstring was written, and the docstring said "an exception in it
        vanishes" flatly until 2026-09-22 -- when a mutation disabling the unguarded first
        call SURVIVED, because nothing tested it.
      * Phases.ps1 carries a hard-won warning: a scriptblock built with .GetNewClosure() is
        rebound to a FRESH DYNAMIC MODULE where the module's own private functions are
        invisible. Write-PnHeartbeat is private.

    So this test does not check that the callback is wired. It checks that a beat actually
    reaches the disk from inside Wait-PnOutput.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Wait-PnOutput beats while Platinum Notes is working' {
    BeforeEach {
        $script:root = Join-Path $TestDrive 'pipe'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }
        $script:cfg = @{
            Root                  = $script:root
            StateDir              = (Join-Path $script:root 'state')
            LogDir                = (Join-Path $script:root 'logs')
            PnOutputDir           = (Join-Path $script:root 'processed')
            StallTimeoutSeconds   = 60
            PnBatchCeilingHours   = 1
            HeartbeatStaleMinutes = 30
        }
        foreach ($k in @('StateDir','LogDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $script:cfg[$k] -Force | Out-Null
        }
    }

    It 'writes a heartbeat from inside the poll loop' {
        $hb = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            # Exactly the shape New-PnRealWorker builds: a closure capturing the config.
            $cfgForBeat = $c
            $n = 0
            Wait-PnOutput -ExpectedCount 1 -StallTimeoutSeconds 60 -CeilingMinutes 1 `
                -GetNow   { Get-Date } `
                -OnPoll   { Write-PnHeartbeat -Config $cfgForBeat -Activity 'process' } `
                -ListFiles {
                    $script:n++
                    if ($script:n -ge 2) { return @([PSCustomObject]@{ Name = 'a_pn.mp3'; Length = 10 }) }
                    return @()
                }.GetNewClosure() `
                -SettleSeconds 0 | Out-Null
            Read-PnHeartbeat -Config $c
        }

        # If this is $null the closure could not see the module's private Write-PnHeartbeat,
        # the exception was swallowed by the callback's own try/catch, and the watchdog
        # would kill a healthy watcher 30 minutes into every Platinum Notes batch.
        $hb | Should -Not -BeNullOrEmpty -Because 'the process phase must beat, or the watchdog reaps a working watcher'
        $hb.Activity | Should -Be 'process'
    }

    It 'the real worker still passes -OnPoll, and never as a closure' {
        # A source-level guard, which is normally the wrong kind of test -- but this
        # failure is SILENT and structural. Wait-PnOutput swallows callback exceptions by
        # design, so the only symptom of reintroducing .GetNewClosure() here is a watchdog
        # killing healthy watchers half an hour into a batch, on the production box, with
        # no error anywhere. Nothing at runtime would catch that; the shape is the contract.
        $src = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            (New-PnWorker -Config $c -Kind 'Real').PSObject.Methods['ProcessBatch'].Script.ToString()
        }
        # The ARGUMENT, not the comment above it that explains why it is shaped this way.
        $onPollLine = @($src -split "`n" | Where-Object { $_ -match '^\s*-OnPoll\s' })[0]
        $onPollLine | Should -Not -BeNullOrEmpty -Because 'the process phase must report that it is alive'
        $onPollLine | Should -Not -Match 'GetNewClosure' -Because (
            'a closure cannot see the module-private Write-PnHeartbeat, and the failure is silent')
    }

    # THE ASYMMETRY ITSELF. A mutation replacing `if ($polls -eq 1) { & $OnPoll }` with
    # `if ($false) { ... }` -- so every poll including the first goes through the guarded
    # branch -- SURVIVED the 2026-09-22 run. The test above only proves a WORKING beat
    # reaches the disk, which is true either way; nothing asserted what happens to a
    # BROKEN one. That is the defect this whole file exists to catch, so it is worth two
    # tests of its own.

    It 'lets the FIRST poll exception through, so a broken beat fails loudly at startup' {
        # A structural fault -- a closure that cannot see a module-private function --
        # fails on the first call and every call after it. Swallowing it is what hid the
        # original defect: the phase simply never beat, and the watchdog would kill a
        # healthy watcher half an hour into every batch, with no error anywhere.
        $outcome = InModuleScope PnPipeline {
            try {
                $null = Wait-PnOutput -ExpectedCount 1 -StallTimeoutSeconds 60 -CeilingMinutes 1 `
                    -GetNow    { Get-Date } `
                    -OnPoll    { throw 'CommandNotFoundException: Write-PnHeartbeat' } `
                    -ListFiles { @([PSCustomObject]@{ Name = 'a_pn.mp3'; Length = 10 }) } `
                    -SettleSeconds 0
                'completed'
            }
            catch { 'threw' }
        }
        $outcome | Should -Be 'threw' -Because 'a callback that is broken from the outset must not be silent'
    }

    It 'swallows a LATER poll exception, so reporting never sinks a batch that is working' {
        # The other half, and it must hold at the same time: a transient failure on poll
        # 12 -- a state file mid-replace, a directory briefly locked -- must not abort a
        # batch that Platinum Notes is successfully mastering.
        $r = InModuleScope PnPipeline {
            $script:beats = 0
            $script:lists = 0
            $res = Wait-PnOutput -ExpectedCount 1 -StallTimeoutSeconds 60 -CeilingMinutes 1 `
                -GetNow    { Get-Date } `
                -OnPoll    { $script:beats++; if ($script:beats -gt 1) { throw 'transient' } } `
                -ListFiles {
                    $script:lists++
                    if ($script:lists -ge 2) { @([PSCustomObject]@{ Name = 'a_pn.mp3'; Length = 10 }) }
                    else { @() }
                } `
                -SettleSeconds 0
            [PSCustomObject]@{ Completed = $res.Completed; Beats = $script:beats }
        }
        # It reached a later poll (so the throw really happened) and still completed.
        $r.Beats     | Should -BeGreaterThan 1
        $r.Completed | Should -BeTrue -Because 'a transient reporting failure must never sink the work'
    }
}
