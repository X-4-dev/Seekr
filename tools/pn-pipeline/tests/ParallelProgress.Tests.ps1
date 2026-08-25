<#
    Invoke-PnParallelTransfer runs a pool of workers over a queue of items, then reports
    each one as it lands. It used to collect results with a SEQUENTIAL EndInvoke in
    SUBMISSION order, which meant one slow album hid every fast album queued behind it --
    fine when the only consumer was a summary line at the end, useless for progress.

    It now drains a result queue and reports each item at the moment it finishes, still
    entirely on the calling thread. That matters: all bookkeeping in this pipeline is
    deliberately kept off the workers, because the log and manifest.json are shared files
    that concurrent writers would corrupt.

    Every test here injects a session factory, so none of them needs WinSCP or a server --
    what is under test is the reporting, not the transport. The pool's own session
    behaviour is in WorkerPool.Tests.ps1.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Invoke-PnParallelTransfer progress' {

    BeforeEach {
        $script:cfg = @{ TransferWorkers = 4 }

        # A session that does nothing. The work blocks below ignore it entirely.
        $script:mk = {
            param($ctx)
            $s = [PSCustomObject]@{}
            $s | Add-Member ScriptMethod Dispose { } -PassThru
        }
    }

    It 'reports every item exactly once, and returns one result per item' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; mk = $script:mk } {
            param($c, $mk)
            $items = 1..6 | ForEach-Object { [PSCustomObject]@{ RelPath = "A$_"; Delay = 50 } }
            $work  = { param($session, $item) Start-Sleep -Milliseconds $item.Delay; $true }

            $seen = New-Object System.Collections.ArrayList
            $cb = { param($done, $total, $item, $ok) [void]$seen.Add($item.RelPath) }

            $res = Invoke-PnParallelTransfer -Config $c -Items $items -Work $work -OnItemDone $cb -NewSession $mk
            [PSCustomObject]@{ Results = @($res); Seen = @($seen) }
        }

        @($r.Results).Count | Should -Be 6
        @($r.Seen).Count    | Should -Be 6 -Because 'the callback fires once per item, no more and no less'
        (@($r.Seen) | Sort-Object -Unique).Count | Should -Be 6
        (@($r.Results.RelPath) | Sort-Object) | Should -Be @('A1','A2','A3','A4','A5','A6')
    }

    It 'reports a fast item before a slow one queued ahead of it' {
        # The whole point. SLOW is queued first and finishes last; with the old in-order
        # EndInvoke nothing was reported until it came back.
        $seen = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; mk = $script:mk } {
            param($c, $mk)
            $items = @(
                [PSCustomObject]@{ RelPath = 'SLOW'; Delay = 2500 }
                [PSCustomObject]@{ RelPath = 'fast1'; Delay = 50 }
                [PSCustomObject]@{ RelPath = 'fast2'; Delay = 50 }
            )
            $work = { param($session, $item) Start-Sleep -Milliseconds $item.Delay; $true }

            $seen = New-Object System.Collections.ArrayList
            $cb = { param($done, $total, $item, $ok) [void]$seen.Add($item.RelPath) }
            [void](Invoke-PnParallelTransfer -Config $c -Items $items -Work $work -OnItemDone $cb -NewSession $mk)
            @($seen)
        }

        @($seen).Count | Should -Be 3
        $seen[-1] | Should -Be 'SLOW' -Because 'the slow item must be reported LAST, not block the others'
    }

    It 'counts up monotonically and passes the true total' {
        $calls = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; mk = $script:mk } {
            param($c, $mk)
            $items = 1..5 | ForEach-Object { [PSCustomObject]@{ RelPath = "A$_"; Delay = 30 } }
            $work  = { param($session, $item) Start-Sleep -Milliseconds $item.Delay; $true }
            $calls = New-Object System.Collections.ArrayList
            $cb = { param($done, $total, $item, $ok) [void]$calls.Add([PSCustomObject]@{ Done = $done; Total = $total }) }
            [void](Invoke-PnParallelTransfer -Config $c -Items $items -Work $work -OnItemDone $cb -NewSession $mk)
            @($calls)
        }

        @($calls.Done)  | Should -Be @(1, 2, 3, 4, 5)
        (@($calls.Total) | Sort-Object -Unique) | Should -Be @(5)
    }

    It 'still reports an item whose work failed, with success false' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; mk = $script:mk } {
            param($c, $mk)
            $items = @(
                [PSCustomObject]@{ RelPath = 'good'; Fail = $false }
                [PSCustomObject]@{ RelPath = 'bad';  Fail = $true }
            )
            $work = { param($session, $item) if ($item.Fail) { throw 'nope' }; $true }
            $seen = New-Object System.Collections.ArrayList
            $cb = { param($done, $total, $item, $ok) [void]$seen.Add("$($item.RelPath)=$ok") }
            $res = Invoke-PnParallelTransfer -Config $c -Items $items -Work $work -OnItemDone $cb -NewSession $mk
            [PSCustomObject]@{ Results = @($res); Seen = @($seen) }
        }

        @($r.Seen).Count | Should -Be 2 -Because 'a failure is still progress; it must not stall the display'
        ($r.Seen -join ',') | Should -Match 'bad=False'
        (@($r.Results) | Where-Object { $_.RelPath -eq 'bad'  }).Success | Should -BeFalse
        (@($r.Results) | Where-Object { $_.RelPath -eq 'good' }).Success | Should -BeTrue
    }

    It 'works with no callback at all, so existing callers are unaffected' {
        $res = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; mk = $script:mk } {
            param($c, $mk)
            $items = 1..3 | ForEach-Object { [PSCustomObject]@{ RelPath = "A$_" } }
            $work  = { param($session, $item) $true }
            @(Invoke-PnParallelTransfer -Config $c -Items $items -Work $work -NewSession $mk)
        }
        @($res).Count | Should -Be 3
        @($res | Where-Object { $_.Success }).Count | Should -Be 3
    }

    It 'reports the item object the caller passed in, not a copy of its name' {
        # Pull's callback looks up the album's byte count on the item it is handed. The
        # results come back through a queue keyed by RelPath, so the mapping back to the
        # original object has to survive that round trip.
        $tags = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; mk = $script:mk } {
            param($c, $mk)
            $items = 1..3 | ForEach-Object { [PSCustomObject]@{ RelPath = "A$_"; Tag = "tag$_" } }
            $seen = New-Object System.Collections.ArrayList
            $cb = { param($done, $total, $item, $ok) [void]$seen.Add($item.Tag) }
            [void](Invoke-PnParallelTransfer -Config $c -Items $items `
                -Work { param($session, $item) $true } -OnItemDone $cb -NewSession $mk)
            @($seen)
        }
        (@($tags) | Sort-Object) | Should -Be @('tag1','tag2','tag3')
    }
}
