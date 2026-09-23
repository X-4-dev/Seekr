BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Send-PnNotification' {
    It 'posts the message body to the configured ntfy url' {
        InModuleScope PnPipeline {
            $script:captured = $null
            Mock Invoke-RestMethod { $script:captured = $Body }
            Send-PnNotification -Config @{ NtfyUrl = 'http://127.0.0.1:9/x' } -Title 'T' -Message 'hello'
            Should -Invoke Invoke-RestMethod -Times 1
            $script:captured | Should -Match 'hello'
        }
    }

    It 'swallows transport errors so the pipeline keeps running' {
        InModuleScope PnPipeline {
            Mock Invoke-RestMethod { throw 'network down' }
            { Send-PnNotification -Config @{ NtfyUrl = 'http://127.0.0.1:9/x' } -Title 'T' -Message 'm' } |
                Should -Not -Throw
        }
    }
}

Describe 'Alert coalescing' {
    It 'sends one digest containing every queued alert' {
        $stateDir = Join-Path $TestDrive 'state'
        New-Item -ItemType Directory -Path $stateDir -Force | Out-Null

        InModuleScope PnPipeline -Parameters @{ s = $stateDir } {
            param($s)
            $cfg = @{ NtfyUrl = 'http://127.0.0.1:9/x'; StateDir = $s }
            $script:body = $null
            Mock Invoke-RestMethod { $script:body = $Body }

            Add-PnPendingAlert -Config $cfg -Message 'album one failed'
            Add-PnPendingAlert -Config $cfg -Message 'album two failed'
            Send-PnCoalescedAlerts -Config $cfg

            Should -Invoke Invoke-RestMethod -Times 1
            $script:body | Should -Match 'album one failed'
            $script:body | Should -Match 'album two failed'
        }
    }

    It 'sends nothing when no alerts are queued' {
        $stateDir = Join-Path $TestDrive 'state2'
        New-Item -ItemType Directory -Path $stateDir -Force | Out-Null
        InModuleScope PnPipeline -Parameters @{ s = $stateDir } {
            param($s)
            Mock Invoke-RestMethod { }
            Send-PnCoalescedAlerts -Config @{ NtfyUrl = 'http://127.0.0.1:9/x'; StateDir = $s }
            Should -Invoke Invoke-RestMethod -Times 0
        }
    }

    It 'clears the queue after sending' {
        $stateDir = Join-Path $TestDrive 'state3'
        New-Item -ItemType Directory -Path $stateDir -Force | Out-Null
        InModuleScope PnPipeline -Parameters @{ s = $stateDir } {
            param($s)
            $cfg = @{ NtfyUrl = 'http://127.0.0.1:9/x'; StateDir = $s }
            Mock Invoke-RestMethod { }
            Add-PnPendingAlert -Config $cfg -Message 'one'
            Send-PnCoalescedAlerts -Config $cfg
            Send-PnCoalescedAlerts -Config $cfg
            Should -Invoke Invoke-RestMethod -Times 1
        }
    }
}

Describe 'Send-PnDailySummary' {
    It 'reports batches, albums, GB moved and quarantine count' {
        InModuleScope PnPipeline {
            $script:summary = $null
            Mock Invoke-RestMethod { $script:summary = $Body }
            Send-PnDailySummary -Config @{ NtfyUrl = 'http://127.0.0.1:9/x' } `
                -Batches 3 -Albums 42 -GBMoved 12.345 -Quarantined 1
            $script:summary | Should -Match '3'
            $script:summary | Should -Match '42'
            $script:summary | Should -Match '12\.34'   # [math]::Round is banker's rounding
            $script:summary | Should -Match 'Quarantined: 1'
        }
    }
}

Describe 'Notification timeouts' {
    It 'gives up on an unreachable ntfy host instead of stalling the pipeline' {
        # Invoke-RestMethod has no default -TimeoutSec, so an ntfy host that drops
        # packets costs ~22s per call and one that accepts but never answers blocks
        # forever. Alerts are raised on the watcher's main path, so that stalls the
        # pipeline -- the exact opposite of "an alert failing must never take the
        # pipeline down with it".
        #
        # 192.0.2.1 is RFC5737 TEST-NET-1: routed nowhere, so SYNs are dropped rather
        # than refused, which is the shape of a firewall or ACL silently discarding it.
        $elapsed = InModuleScope PnPipeline -Parameters @{ d = $TestDrive } {
            param($d)
            $c = @{
                NtfyUrl            = 'http://192.0.2.1/topic'
                NtfyTimeoutSeconds = 2
                StateDir           = $d
            }
            $sw = [System.Diagnostics.Stopwatch]::StartNew()
            Send-PnNotification -Config $c -Title 't' -Message 'm' -WarningAction SilentlyContinue
            return [int]$sw.Elapsed.TotalSeconds
        }
        $elapsed | Should -BeLessThan 10
    }
}
