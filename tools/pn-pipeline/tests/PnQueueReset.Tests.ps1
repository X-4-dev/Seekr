<#
    A LIVE PLATINUM NOTES REMEMBERS EVERY PATH IT HAS BEEN GIVEN, AND WILL NOT TAKE ONE
    TWICE. Measured 2026-09-23 across four consecutive real batches on one PN process
    (pid 8592, Platinum Notes 10.5.395.0), driven through the whole pipeline:

      batch 1  queue empty. 18 tracks enqueued, 18 mastered, both albums shipped.
               PN's "Processed Songs" counter: 0 -> 18.

      batch 2  the SAME two albums (so the same staged paths) plus one new album.
               PN enqueued ONLY the new album's 2 tracks. Counter 18 -> 20. No output
               appeared for the other 18 for StallTimeoutSeconds, so the phase reported
               reason=stalled and Collect QUARANTINED BOTH HEALTHY ALBUMS with
               "expected 8 output(s), found 0" and "expected 10 output(s), found 0".

      batch 3  the same two albums again -- but from the RETRY source, which
               Get-PnStageRelPath scopes to `_src_retry\`. New paths, so PN took them:
               18 tracks, reason=complete, both shipped. Counter 20 -> 38. This is why
               a retry can look like a fix; the path changed, nothing was repaired.

      batch 4  batch 2's composition again, every path already in the queue. PN enqueued
               NOTHING. "processing never started" fifteen times over 1 h 46 min, then a
               systemic stop. Counter stayed at 38 for all fifteen attempts, and PN was
               idle, healthy, correctly positioned, with both click points verified on
               their buttons by diagnose-clicks.ps1.

    The watcher is a long-lived process and PN is left running between batches, so this
    reaches production the moment any staged path recurs: a revived batch
    (`pn-pipeline.ps1 retry`), an album re-offered from a source it was never moved off
    (ClaimFlow's release and skip give-up paths both leave it where it was), or a
    re-downloaded release with the same Artist\Album\track names. The two outcomes
    measured above are the two worst available -- a healthy album quarantined toward
    permanence, or a whole batch spent on a retry ladder.

    THE FIX: restart Platinum Notes before a handover, so the queue it deduplicates
    against is empty. Subject to the same veto every other kill in this module honours --
    fresh output on disk means it is working, and losing in-flight mastering is worse
    than a deduplicated handover.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-QueueCfg {
        $root = Join-Path $TestDrive ('q' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $cfg = @{
            Root = $root
            BatchesDir = (Join-Path $root 'batches'); FailedDir = (Join-Path $root 'failed')
            StateDir   = (Join-Path $root 'state');   LogDir    = (Join-Path $root 'logs')
            PnInputDir = (Join-Path $root '2process'); PnOutputDir = (Join-Path $root 'processed')
            NtfyUrl = ''; StallTimeoutSeconds = 180
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $cfg[$k] -Force | Out-Null
        }
        return $cfg
    }
}

Describe 'Reset-PnApplicationQueue' {

    It 'stops a running Platinum Notes, so the relaunch gets an empty queue' {
        $cfg = New-QueueCfg
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $script:killed = @()
            Mock Get-Process { @([PSCustomObject]@{ Id = 4242; MainWindowHandle = [IntPtr]1234 }) }
            Mock Stop-Process { $script:killed += $Id }
            $did = Reset-PnApplicationQueue -Config $c
            [PSCustomObject]@{ Did = $did; Killed = $script:killed }
        }
        $r.Did    | Should -BeTrue
        $r.Killed | Should -Be 4242
    }

    It 'does nothing when Platinum Notes is not running' {
        $cfg = New-QueueCfg
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $script:killed = @()
            Mock Get-Process { @() }
            Mock Stop-Process { $script:killed += $Id }
            [PSCustomObject]@{ Did = (Reset-PnApplicationQueue -Config $c); Killed = @($script:killed).Count }
        }
        $r.Did    | Should -BeFalse
        $r.Killed | Should -Be 0
    }

    It 'NEVER kills a Platinum Notes that is still writing output' {
        # The same veto Get-PnApplicationRecovery honours, and for the same reason: a
        # deduplicated handover costs one batch, destroying in-flight mastering costs
        # every album in it. Fresh *_pn.* files are written by PN itself and cannot be
        # faked by a bug in our own reporting.
        $cfg = New-QueueCfg
        $out = Join-Path $cfg.PnOutputDir 'Artist\Album'
        New-Item -ItemType Directory -Path $out -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $out '01 Track_pn.mp3') -Value 'x'

        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $script:killed = @()
            Mock Get-Process { @([PSCustomObject]@{ Id = 4242; MainWindowHandle = [IntPtr]1234 }) }
            Mock Stop-Process { $script:killed += $Id }
            [PSCustomObject]@{ Did = (Reset-PnApplicationQueue -Config $c); Killed = @($script:killed).Count }
        }
        $r.Did    | Should -BeFalse
        $r.Killed | Should -Be 0 -Because 'it is working; a deduplicated handover is the cheaper failure'
    }

    It 'honours PnRestartEachBatch = $false for a deployment that must opt out' {
        $cfg = New-QueueCfg
        $cfg['PnRestartEachBatch'] = $false
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $script:killed = @()
            Mock Get-Process { @([PSCustomObject]@{ Id = 4242; MainWindowHandle = [IntPtr]1234 }) }
            Mock Stop-Process { $script:killed += $Id }
            [PSCustomObject]@{ Did = (Reset-PnApplicationQueue -Config $c); Killed = @($script:killed).Count }
        }
        $r.Did    | Should -BeFalse
        $r.Killed | Should -Be 0
    }

    It 'says what it did, because a silent restart looks like a crash in the log' {
        $cfg = New-QueueCfg
        InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            Mock Get-Process { @([PSCustomObject]@{ Id = 4242; MainWindowHandle = [IntPtr]1234 }) }
            Mock Stop-Process { }
            Reset-PnApplicationQueue -Config $c | Out-Null
        }
        $log = @(Get-ChildItem -LiteralPath $cfg.LogDir -Filter '*.log' | ForEach-Object { Get-Content $_.FullName })
        ($log -join "`n") | Should -Match 'queue'
        ($log -join "`n") | Should -Match '4242'
    }

    It 'is called BY THE HANDOVER, not merely available to it' {
        # The whole defect lives at the call site: Reset-PnApplicationQueue can be perfect
        # and change nothing if ProcessBatch does not run it. Driven through the real
        # worker with every external seam mocked, asserting the running Platinum Notes was
        # actually stopped before ADD FOLDER.
        $cfg = New-QueueCfg
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $script:killed = @()
            $script:order  = @()
            Mock Get-Process              { @([PSCustomObject]@{ Id = 777; MainWindowHandle = [IntPtr]1234 }) }
            Mock Stop-Process             { $script:killed += $Id; $script:order += 'kill' }
            Mock Start-PnApplication      { $script:order += 'start' }
            Mock Invoke-PnAddFolder       { $script:order += 'addfolder' }
            Mock Invoke-PnStartButton     { }
            Mock Wait-PnProcessingStarted { [PSCustomObject]@{ Started = $true; Attempts = 1 } }
            Mock Wait-PnOutput            { [PSCustomObject]@{ Completed = $true; Reason = 'complete' } }

            $w = New-PnWorker -Config $c -Kind 'Real'
            $w.ProcessBatch($c.PnInputDir, $c.PnOutputDir, [string[]]@((Join-Path $c.PnInputDir 'x.flac'))) | Out-Null
            [PSCustomObject]@{ Killed = $script:killed; Order = ($script:order -join ',') }
        }
        $r.Killed | Should -Be 777 -Because 'the handover must clear the queue it is about to be deduplicated against'
        $r.Order  | Should -Be 'kill,start,addfolder' -Because 'the restart has to precede the launch and the enqueue'
    }

    It 'survives a Platinum Notes that will not die, rather than failing the batch' {
        # A kill that fails must not throw out of the handover: the worst case is the
        # deduplicated handover we already had, which the ladder retries.
        $cfg = New-QueueCfg
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            Mock Get-Process { @([PSCustomObject]@{ Id = 4242; MainWindowHandle = [IntPtr]1234 }) }
            Mock Stop-Process { throw 'access denied' }
            { Reset-PnApplicationQueue -Config $c } | Should -Not -Throw
            Reset-PnApplicationQueue -Config $c
        }
        $r | Should -BeFalse
    }
}
