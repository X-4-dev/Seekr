<#
    The Platinum Notes temp sweep, in THE STATE HOUSEKEEP ACTUALLY RUNS IN.

    MEASURED 2026-09-23, by the first live drive (handoff-2026-09-22-pn-live-drive.md,
    §13 item 3). A clean two-album batch through real Platinum Notes produced no
    `swept N abandoned Platinum Notes temp file(s)` line -- and the reason was not that
    there was nothing to sweep.

        Invoke-PnAppTempSweep refused outright while any Platinum Notes process was
        alive. Housekeep is the only caller, and it runs while PN IS alive: the worker
        launches PN and deliberately leaves it running between batches, killing it only
        when it is wedged. So the sweep returned Reason = 'Platinum Notes is running',
        swept nothing, and -- because Housekeep logged only when Swept or Skipped was
        non-zero -- said nothing about it.

    The feature could not execute in production. That is §14g's defect a second time, in
    a different file, and again found only by running the thing.

    AND THE WHOLE SUITE AGREED WITH IT. Every pre-existing test passed
    `-AnyAppRunning { $false }`, a state Housekeep is never in, and one of them asserted
    the refusal outright. A mutation over the gate was killed by that test. This is the
    §14q point: a mutation proves a test can fail, never that it fails for the right
    reason.

    WHY THE GATE WAS WRONG, not merely inconvenient. Its stated reason was "a file being
    written right now looks exactly like one abandoned an hour ago". It does not. The
    -OlderThan window is the batch's own start time, and a file PN is writing right now
    has a LastWriteTime at or after that, so it is already excluded -- by the guard that
    was there first and is exact. A file PN still holds but has not written since before
    the batch began fails Remove-Item with a sharing violation and is counted Skipped.
    The process check added nothing to those two and cost the entire feature.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-TempSweepConfig {
        $root = Join-Path $TestDrive ('ts' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $cfg = @{
            Root = $root
            BatchesDir = (Join-Path $root 'batches'); FailedDir = (Join-Path $root 'failed')
            StateDir   = (Join-Path $root 'state');   LogDir    = (Join-Path $root 'logs')
            PnInputDir = (Join-Path $root '2process'); PnOutputDir = (Join-Path $root 'processed')
            NtfyUrl = ''; LogRetentionDays = 30
            MaxTransientAttempts = 5; MaxQuarantineAttempts = 2
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $cfg[$k] -Force | Out-Null
        }
        return $cfg
    }
}

Describe 'The temp sweep runs while Platinum Notes is running, because that is the only state it is ever called in' {

    BeforeEach {
        $script:cfg  = New-TempSweepConfig
        $script:temp = Join-Path $script:cfg.Root 'pntemp'
        New-Item -ItemType Directory -Path $script:temp -Force | Out-Null
        # PN's own intermediate shape, from its error log: <name>_<n>_<hex>.wav
        $script:stale   = '08 Fky Test_0_9a38990.wav'
        $script:current = '02 - Later_0_c960b9b0.wav'
        $script:notPns  = 'important-recording.wav'
        foreach ($n in @($script:stale, $script:current, $script:notPns)) {
            Set-Content -LiteralPath (Join-Path $script:temp $n) -Value ('x' * 1024) -Encoding Ascii
        }
        foreach ($n in @($script:stale, $script:notPns)) {
            (Get-Item (Join-Path $script:temp $n)).LastWriteTime = (Get-Date).AddDays(-2)
        }
    }

    It 'sweeps a stale intermediate even though Platinum Notes is alive' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $script:temp; s = $script:stale } {
            param($c, $t, $s)
            $r = Invoke-PnAppTempSweep -Config $c -OlderThan (Get-Date).AddDays(-1) -GetRoots { @($t) }
            $r.Swept  | Should -Be 1
            $r.Reason | Should -Be ''
            (Test-Path (Join-Path $t $s)) | Should -BeFalse
        }
    }

    It 'still never touches a file written during this batch -- the guard that was always the real one' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $script:temp; n = $script:current } {
            param($c, $t, $n)
            $r = Invoke-PnAppTempSweep -Config $c -OlderThan (Get-Date).AddDays(-1) -GetRoots { @($t) }
            (Test-Path (Join-Path $t $n)) | Should -BeTrue -Because 'PN may still be using it'
            $r.Skipped | Should -Be 1
        }
    }

    It 'still never touches a file that is not one of PN''s intermediates, however old' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $script:temp; b = $script:notPns } {
            param($c, $t, $b)
            Invoke-PnAppTempSweep -Config $c -OlderThan (Get-Date) -GetRoots { @($t) } | Out-Null
            (Test-Path (Join-Path $t $b)) | Should -BeTrue
        }
    }

    It 'leaves a file another process is holding, and counts it Skipped rather than failing' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $script:temp; s = $script:stale } {
            param($c, $t, $s)
            $held = [System.IO.File]::Open((Join-Path $t $s), [System.IO.FileMode]::Open,
                                           [System.IO.FileAccess]::Read, [System.IO.FileShare]::None)
            try { $r = Invoke-PnAppTempSweep -Config $c -OlderThan (Get-Date).AddDays(-1) -GetRoots { @($t) } }
            finally { $held.Dispose() }
            $r.Swept   | Should -Be 0
            $r.Skipped | Should -BeGreaterThan 0
            (Test-Path (Join-Path $t $s)) | Should -BeTrue -Because 'a held file is the one case the old gate was really about'
        }
    }

    It 'still sweeps nothing without a batch start time' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $script:temp } {
            param($c, $t)
            $r = Invoke-PnAppTempSweep -Config $c -OlderThan $null -GetRoots { @($t) }
            $r.Swept  | Should -Be 0
            $r.Reason | Should -Match 'provably stale'
        }
    }
}

Describe 'A sweep that declines says so in the log -- silence is what hid this for months' {

    It 'records the reason when PnTempSweep is off' {
        $cfg = New-TempSweepConfig
        $cfg['PnTempSweep'] = $false
        InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $units = @([PSCustomObject]@{ Name = 'Z'; TrackCount = 0; Bytes = 0; Albums = @() })
            $m = New-PnManifest -BatchId 'T1' -Units $units -Now (Get-Date)
            Save-PnManifest -Config $c -Manifest $m
            (Invoke-PnHousekeepPhase -Config $c -Manifest $m).Success | Should -BeTrue
        }
        $log = @(Get-ChildItem -LiteralPath $cfg.LogDir -Filter '*.log' | ForEach-Object { Get-Content $_.FullName })
        ($log -join "`n") | Should -Match 'temp sweep skipped: disabled by PnTempSweep'
    }

    It 'says nothing extra when the sweep ran and simply found nothing' {
        $cfg = New-TempSweepConfig
        $empty = Join-Path $cfg.Root 'emptytemp'
        New-Item -ItemType Directory -Path $empty -Force | Out-Null
        $cfg['PnTempRoot'] = $empty
        InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            Mock Get-PnAppTempRoot { @($c['PnTempRoot']) }
            $units = @([PSCustomObject]@{ Name = 'Z'; TrackCount = 0; Bytes = 0; Albums = @() })
            $m = New-PnManifest -BatchId 'T2' -Units $units -Now (Get-Date)
            Save-PnManifest -Config $c -Manifest $m
            (Invoke-PnHousekeepPhase -Config $c -Manifest $m).Success | Should -BeTrue
        }
        $log = @(Get-ChildItem -LiteralPath $cfg.LogDir -Filter '*.log' | ForEach-Object { Get-Content $_.FullName })
        # No reason line means the sweep RAN. That is the distinction -Report could not
        # draw on 2026-09-23, and the only reason the defect needed a filesystem probe
        # to diagnose rather than a log line.
        ($log -join "`n") | Should -Not -Match 'temp sweep skipped'
    }
}
