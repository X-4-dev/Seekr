<#
    Invoke-PnParallelTransfer fans every item out to a runspace pool, then collects the
    results. It used to collect them with a SEQUENTIAL EndInvoke in SUBMISSION order,
    which meant one slow album hid every fast album queued behind it -- fine when the only
    consumer was a summary line at the end, useless for progress.

    It now polls for completion instead and reports each item as it lands, still entirely
    on the calling thread. That matters: all bookkeeping in this pipeline is deliberately
    kept off the workers, because the log and manifest.json are shared files that
    concurrent writers would corrupt.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Invoke-PnParallelTransfer progress' {

    BeforeEach {
        # Enough config for the WinSCP dll/session resolution the function does up front.
        $script:cfg = @{ TransferWorkers = 4; DownloadSession = 'unused-in-this-test' }
    }

    It 'reports every item exactly once, and returns one result per item' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $items = 1..6 | ForEach-Object { [PSCustomObject]@{ RelPath = "A$_"; Delay = 50 } }
            $work  = { param($dll, $spec, $item) Start-Sleep -Milliseconds $item.Delay; $true }

            $seen = New-Object System.Collections.ArrayList
            $cb = { param($done, $total, $item, $ok) [void]$seen.Add($item.RelPath) }

            $res = Invoke-PnParallelTransfer -Config $c -Items $items -Work $work -OnItemDone $cb
            [PSCustomObject]@{ Results = @($res); Seen = @($seen) }
        }

        @($r.Results).Count | Should -Be 6
        @($r.Seen).Count    | Should -Be 6 -Because 'the callback fires once per item, no more and no less'
        (@($r.Seen) | Sort-Object -Unique).Count | Should -Be 6
        (@($r.Results.RelPath) | Sort-Object) | Should -Be @('A1','A2','A3','A4','A5','A6')
    }

    It 'reports a fast item before a slow one submitted ahead of it' {
        # The whole point. A1 is submitted first and finishes last; with the old in-order
        # EndInvoke nothing was reported until A1 came back.
        $seen = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $items = @(
                [PSCustomObject]@{ RelPath = 'SLOW'; Delay = 2500 }
                [PSCustomObject]@{ RelPath = 'fast1'; Delay = 50 }
                [PSCustomObject]@{ RelPath = 'fast2'; Delay = 50 }
            )
            $work = { param($dll, $spec, $item) Start-Sleep -Milliseconds $item.Delay; $true }

            $seen = New-Object System.Collections.ArrayList
            $cb = { param($done, $total, $item, $ok) [void]$seen.Add($item.RelPath) }
            [void](Invoke-PnParallelTransfer -Config $c -Items $items -Work $work -OnItemDone $cb)
            @($seen)
        }

        @($seen).Count | Should -Be 3
        $seen[-1] | Should -Be 'SLOW' -Because 'the slow item must be reported LAST, not block the others'
    }

    It 'counts up monotonically and passes the true total' {
        $calls = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $items = 1..5 | ForEach-Object { [PSCustomObject]@{ RelPath = "A$_"; Delay = 30 } }
            $work  = { param($dll, $spec, $item) Start-Sleep -Milliseconds $item.Delay; $true }
            $calls = New-Object System.Collections.ArrayList
            $cb = { param($done, $total, $item, $ok) [void]$calls.Add([PSCustomObject]@{ Done = $done; Total = $total }) }
            [void](Invoke-PnParallelTransfer -Config $c -Items $items -Work $work -OnItemDone $cb)
            @($calls)
        }

        @($calls.Done)  | Should -Be @(1, 2, 3, 4, 5)
        (@($calls.Total) | Sort-Object -Unique) | Should -Be @(5)
    }

    It 'still reports an item whose work failed, with success false' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $items = @(
                [PSCustomObject]@{ RelPath = 'good'; Fail = $false }
                [PSCustomObject]@{ RelPath = 'bad';  Fail = $true }
            )
            $work = { param($dll, $spec, $item) if ($item.Fail) { throw 'nope' }; $true }
            $seen = New-Object System.Collections.ArrayList
            $cb = { param($done, $total, $item, $ok) [void]$seen.Add("$($item.RelPath)=$ok") }
            $res = Invoke-PnParallelTransfer -Config $c -Items $items -Work $work -OnItemDone $cb
            [PSCustomObject]@{ Results = @($res); Seen = @($seen) }
        }

        @($r.Seen).Count | Should -Be 2 -Because 'a failure is still progress; it must not stall the display'
        ($r.Seen -join ',') | Should -Match 'bad=False'
        (@($r.Results) | Where-Object { $_.RelPath -eq 'bad'  }).Success | Should -BeFalse
        (@($r.Results) | Where-Object { $_.RelPath -eq 'good' }).Success | Should -BeTrue
    }

    It 'works with no callback at all, so existing callers are unaffected' {
        $res = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $items = 1..3 | ForEach-Object { [PSCustomObject]@{ RelPath = "A$_" } }
            $work  = { param($dll, $spec, $item) $true }
            @(Invoke-PnParallelTransfer -Config $c -Items $items -Work $work)
        }
        @($res).Count | Should -Be 3
        @($res | Where-Object { $_.Success }).Count | Should -Be 3
    }
}
