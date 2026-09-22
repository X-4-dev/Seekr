<#
    The transfer pool's drain loop had no clock in it.

    It exits only when every worker runspace completes, so a worker that never returns
    parked Pull or Ship for ever. Every call inside the work block is WinSCP and WinSCP
    bounds its own waits -- measured off the assembly the pipeline loads:
    SessionOptions.Timeout 15s (the pipeline sets 30s from SshTimeoutSeconds),
    Session.Timeout 60s, Session.ReconnectTime 2 min -- so this was never a known live
    hang. It is the shape that matters: 2.14.0's watchdog restarts a watcher that DIED,
    and MultipleInstances=IgnoreNew means it can do nothing at all for one that is hung but
    alive. A hang is the one failure with no recovery, so the loop gets a last-resort
    ceiling.

    A wall clock, deliberately, and not a no-progress detector: one large album on a
    degraded link can legitimately run for hours with no result landing, and no per-file
    progress reaches this loop to tell that apart from a wedge. Measured real phases are
    28.2 min (pull, 74.85GB) and 11.2 min (ship, 26.99GB), so the 12-hour default sits
    ~25x above the worst observed.

    The teardown is the subtle half. MEASURED against a runspace blocked in a native call:
        PowerShell.Stop()    : STILL BLOCKED after 6013 ms
        RunspacePool.Close() : returned after 48 ms
    So a straggler must be left with BeginStop and never Stop, EndInvoke must be called
    only on handles that completed, and the pool may be closed safely.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'The transfer pool cannot spin for ever' {
    BeforeEach {
        $script:root = Join-Path $TestDrive 'pipe'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }
        $script:cfg = @{
            Root                    = $script:root
            StateDir                = (Join-Path $script:root 'state')
            LogDir                  = (Join-Path $script:root 'logs')
            TransferWorkers         = 2
            PnBatchCeilingHours     = 12
            TransferCeilingMinutes  = 0.05      # 3 seconds, for the test only
            LogRetentionDays        = 30
            NtfyUrl                 = 'http://127.0.0.1:9/x'
        }
        foreach ($k in @('StateDir','LogDir')) {
            New-Item -ItemType Directory -Path $script:cfg[$k] -Force | Out-Null
        }
    }

    It 'gives up on workers that never return, and reports their items as failed' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $items = @(
                [PSCustomObject]@{ RelPath = 'A\One'; Bytes = 1 }
                [PSCustomObject]@{ RelPath = 'A\Two'; Bytes = 1 }
            )
            # A native block: uninterruptible, exactly like a wedged WinSCP call.
            $sw = [System.Diagnostics.Stopwatch]::StartNew()
            $out = Invoke-PnParallelTransfer -Config $c -Items $items `
                -SessionContext @{} -NewSession { param($ctx) 'session' } -Work {
                    param($Session, $Item)
                    Add-Type -Namespace 'PnT' -Name 'K' -MemberDefinition '[System.Runtime.InteropServices.DllImport("kernel32.dll")] public static extern void Sleep(uint ms);'
                    [PnT.K]::Sleep(90000)
                    return $true
                }
            $sw.Stop()
            [PSCustomObject]@{ Results = @($out); Seconds = $sw.Elapsed.TotalSeconds }
        }

        # It came back at all -- before the ceiling this call never returned.
        $r.Seconds | Should -BeLessThan 60
        # And the contract Pull's delete decision rests on is intact: one result per item.
        @($r.Results).Count | Should -Be 2
        @($r.Results | Where-Object { $_.Success }).Count | Should -Be 0

        $log = Get-ChildItem (Join-Path $script:root 'logs') -Filter '*.log' -EA SilentlyContinue | Select-Object -First 1
        $log | Should -Not -BeNullOrEmpty
        @(Get-Content $log.FullName | Where-Object { $_ -match "`tERROR`t" -and $_ -match 'abandoned' }).Count |
            Should -BeGreaterThan 0
    }

    It 'does not interfere with a pool that finishes normally' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $c2 = @{} + $c
            $c2['TransferCeilingMinutes'] = 10
            $items = 1..6 | ForEach-Object { [PSCustomObject]@{ RelPath = "A\$_"; Bytes = 1 } }
            @(Invoke-PnParallelTransfer -Config $c2 -Items @($items) `
                -SessionContext @{} -NewSession { param($ctx) 'session' } -Work {
                    param($Session, $Item) return $true
                })
        }
        @($r).Count | Should -Be 6
        @($r | Where-Object { $_.Success }).Count | Should -Be 6
    }
}
