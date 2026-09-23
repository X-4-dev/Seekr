<#
    Telling a hung watcher from a busy one.

    Everything else recovers now: a crash leaves crash.log and the watchdog trigger starts
    a new watcher within RepeatMinutes; a phase fault is logged, retried and bounded. A
    HANG recovers from nothing. MultipleInstances=IgnoreNew means the watchdog's tick is
    discarded while the hung process is still alive, so it sits there for ever, silent.

    So the watcher writes a heartbeat, and the next watchdog tick reads it: if the mutex is
    held but the heartbeat is stale, the holder is hung rather than working, and the new
    instance takes over.

    The threshold has to clear the longest thing a HEALTHY watcher does between beats.
    Every long-running loop writes one -- the tick top, the transfer pool's drain loop, and
    Wait-PnOutput while Platinum Notes masters a batch -- so the gaps that remain are
    whole-phase operations with no loop of their own: Assemble's enumeration (measured up
    to 113s before the one-command path) and Housekeep deleting tens of GB. 30 minutes
    clears those by a wide margin and still catches a hang, which lasts for ever.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'The heartbeat' {
    BeforeEach {
        $script:root = Join-Path $TestDrive 'pipe'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }
        $script:cfg = @{
            Root                  = $script:root
            StateDir              = (Join-Path $script:root 'state')
            LogDir                = (Join-Path $script:root 'logs')
            HeartbeatStaleMinutes = 30
        }
        foreach ($k in @('StateDir','LogDir')) {
            New-Item -ItemType Directory -Path $script:cfg[$k] -Force | Out-Null
        }
    }

    It 'records this process and what it is doing' {
        $hb = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Write-PnHeartbeat -Config $c -Activity 'pull' -Force
            Read-PnHeartbeat -Config $c
        }
        $hb            | Should -Not -BeNullOrEmpty
        $hb.Activity   | Should -Be 'pull'
        [int]$hb.Pid   | Should -Be $PID
        $hb.UpdatedUtc | Should -Not -BeNullOrEmpty
    }

    It 'throttles, so a hot loop can call it every iteration' {
        $n = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Write-PnHeartbeat -Config $c -Activity 'ship' -Force
            $first = (Read-PnHeartbeat -Config $c).UpdatedUtc
            1..50 | ForEach-Object { Write-PnHeartbeat -Config $c -Activity 'ship' }
            $after = (Read-PnHeartbeat -Config $c).UpdatedUtc
            [PSCustomObject]@{ First = $first; After = $after }
        }
        # 50 unforced calls in well under the throttle window must not rewrite the file.
        $n.After | Should -Be $n.First
    }

    It 'reads back as absent rather than throwing when there is none' {
        $hb = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c) Read-PnHeartbeat -Config $c
        }
        $hb | Should -BeNullOrEmpty
    }

    It 'calls a fresh beat healthy and an old one stale' {
        $r = InModuleScope PnPipeline {
            $now = [datetime]'2026-08-26 12:00:00'
            $fresh = [PSCustomObject]@{ Pid = 111; Activity = 'ship'; UpdatedUtc = $now.AddMinutes(-2).ToUniversalTime().ToString('o') }
            $old   = [PSCustomObject]@{ Pid = 222; Activity = 'ship'; UpdatedUtc = $now.AddMinutes(-45).ToUniversalTime().ToString('o') }
            [PSCustomObject]@{
                Fresh   = (Get-PnHeartbeatVerdict -Heartbeat $fresh -Now $now -StaleMinutes 30)
                Old     = (Get-PnHeartbeatVerdict -Heartbeat $old   -Now $now -StaleMinutes 30)
                Missing = (Get-PnHeartbeatVerdict -Heartbeat $null  -Now $now -StaleMinutes 30)
            }
        }
        $r.Fresh.Stale | Should -BeFalse
        $r.Old.Stale   | Should -BeTrue
        [int]$r.Old.Pid | Should -Be 222
        $r.Old.Reason  | Should -Match 'ship'
        # No heartbeat at all is NOT a hang: an older watcher, or one that never started.
        # Killing on that reading would be killing on ignorance.
        $r.Missing.Stale | Should -BeFalse
    }

    It 'never treats a disabled staleness check as stale' {
        $r = InModuleScope PnPipeline {
            $now = [datetime]'2026-08-26 12:00:00'
            $old = [PSCustomObject]@{ Pid = 1; Activity = 'x'; UpdatedUtc = $now.AddDays(-3).ToUniversalTime().ToString('o') }
            Get-PnHeartbeatVerdict -Heartbeat $old -Now $now -StaleMinutes 0
        }
        $r.Stale | Should -BeFalse
    }

    It 'is cleared when the watcher stops, so a stopped one never reads as hung' {
        $hb = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Write-PnHeartbeat -Config $c -Activity 'tick' -Force
            Clear-PnHeartbeat -Config $c
            Read-PnHeartbeat -Config $c
        }
        $hb | Should -BeNullOrEmpty
    }
}

Describe 'A hung watcher is taken over, a working one is not' {
    BeforeEach {
        $script:root    = Join-Path $TestDrive 'pipe2'
        $script:cfgPath = Join-Path $TestDrive 'cfg2.psd1'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }
        @"
@{
    Root                  = '$script:root'
    DownloadSession       = 'x'
    CompletedPath         = '/completed'
    MusicDownloadPath     = '/music_download'
    PnExePath             = 'C:\nope.exe'
    PnInputDir            = '$(Join-Path $script:root '2process')'
    PnOutputDir           = '$(Join-Path $script:root 'processed')'
    NtfyUrl               = 'http://127.0.0.1:9/x'
    PollIntervalSeconds   = 1
    HeartbeatStaleMinutes = 30
}
"@ | Set-Content -Path $script:cfgPath -Encoding UTF8
    }

    It 'stands aside when the holder is beating' {
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            Write-PnHeartbeat -Config $c -Activity 'process' -Force

            # A live process that is NOT this one, beating normally.
            Test-PnWatcherTakeover -Config $c -Now (Get-Date)
        }
        $r.Takeover | Should -BeFalse
    }

    It 'refuses to kill a live pid that is not a watcher, however stale the beat' {
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            $stale = (Get-Date).AddHours(-3).ToUniversalTime().ToString('o')

            # pid 4 is System: it exists, so the check cannot pass by the process merely
            # being absent -- the SHAPE is what has to reject it. Pids get reused, and a
            # heartbeat can name one that died and was handed to something else.
            Write-PnFileAtomic -Path (Get-PnHeartbeatPath -Config $c) `
                -Content ([PSCustomObject]@{ Pid = 4; Activity = 'ship'; UpdatedUtc = $stale } | ConvertTo-Json)

            Test-PnWatcherTakeover -Config $c -Now (Get-Date)
        }
        $r.Takeover | Should -BeFalse
        $r.Reason   | Should -Match 'not a watcher|no longer running'
    }

    It 'refuses to kill on its own heartbeat' {
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            $stale = (Get-Date).AddHours(-3).ToUniversalTime().ToString('o')
            Write-PnFileAtomic -Path (Get-PnHeartbeatPath -Config $c) `
                -Content ([PSCustomObject]@{ Pid = $PID; Activity = 'ship'; UpdatedUtc = $stale } | ConvertTo-Json)
            Test-PnWatcherTakeover -Config $c -Now (Get-Date) -IsWatcher { param($id) $true }
        }
        $r.Takeover | Should -BeFalse
        $r.Reason   | Should -Match 'our own'
    }

    It 'stands aside when Platinum Notes is visibly still producing output' {
        # The costliest false positive: a bug in OUR heartbeat code makes a watcher that is
        # mastering a batch look dead, and killing it throws away hours of Platinum Notes
        # work. Output files are produced by PN, not by us, so they cannot be faked by a
        # reporting bug -- exactly why Get-PnLivenessVerdict judges `process` on them too.
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            $stale = (Get-Date).AddHours(-3).ToUniversalTime().ToString('o')
            Write-PnFileAtomic -Path (Get-PnHeartbeatPath -Config $c) `
                -Content ([PSCustomObject]@{ Pid = 4242; Activity = 'process'; UpdatedUtc = $stale } | ConvertTo-Json)

            $alb = [System.IO.Path]::Combine($c.PnOutputDir, 'Artist\Album')
            New-Item -ItemType Directory -Path $alb -Force | Out-Null
            Set-Content -LiteralPath ([System.IO.Path]::Combine($alb, '01_pn.mp3')) -Value 'just mastered'

            Test-PnWatcherTakeover -Config $c -Now (Get-Date) -IsWatcher { param($id) $true }
        }
        $r.Takeover | Should -BeFalse
        $r.Reason   | Should -Match 'Platinum Notes produced output'
    }

    It 'reports a takeover for a stale beat from a real watcher-shaped process' {
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            $stale = (Get-Date).AddHours(-3).ToUniversalTime().ToString('o')
            Write-PnFileAtomic -Path (Get-PnHeartbeatPath -Config $c) `
                -Content ([PSCustomObject]@{ Pid = 4242; Activity = 'ship'; UpdatedUtc = $stale } | ConvertTo-Json)

            # The shape check is injected so the decision can be tested without starting a
            # real watcher; Start-PnPipeline passes the real one.
            Test-PnWatcherTakeover -Config $c -Now (Get-Date) -IsWatcher { param($id) $true }
        }
        $r.Takeover | Should -BeTrue
        [int]$r.Pid | Should -Be 4242
        $r.Reason   | Should -Match 'stale'
    }
}
