<#
    The batch budget: "run N batches, then stop" (hand-off 2026-09-13-pn-batch-budget-handoff.md).

    Two files, one writer each, so a top-up can never race the watcher's count:
      StateDir\batch-budget        the operator's  { Granted, SpentAtSet, SetUtc }; absent = unlimited
      StateDir\batch-budget-spent  the watcher's   { Spent, LastBatchId, UpdatedUtc }; a LIFETIME counter

    SpentAtSet is not in the hand-off's file shape. Without it nothing can say "1 of 1" --
    Spent is lifetime, so a budget set after 50 batches would read "51 of 51" -- and the
    hand-off's own log line, status line and refusal all say "N of N". Only the operator's
    side writes it, so the one-writer rule holds.

    Watcher tests follow WatcherStops.Tests.ps1: the phases are mocked, Start-PnPipeline is not.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-BudgetConfig {
        $id   = [guid]::NewGuid().ToString('n').Substring(0, 8)
        $root = Join-Path $TestDrive "b$id"
        $path = Join-Path $TestDrive "cfg-$id.psd1"
        @"
@{
    Root                 = '$root'
    DownloadSession      = 'x'
    CompletedPath        = '/completed'
    MusicDownloadPath    = '/music_download'
    PnExePath            = 'C:\nope.exe'
    PnInputDir           = '$(Join-Path $root '2process')'
    PnOutputDir          = '$(Join-Path $root 'processed')'
    NtfyUrl              = 'http://127.0.0.1:9/x'
    PollIntervalSeconds  = 1
    MaxTransientAttempts = 3
}
"@ | Set-Content -Path $path -Encoding UTF8
        return [PSCustomObject]@{ Root = $root; Path = $path }
    }

    function Get-BudgetLog {
        param([string]$Root)
        $dir = Join-Path $Root 'logs'
        if (-not (Test-Path -LiteralPath $dir)) { return '' }
        return ((Get-ChildItem -LiteralPath $dir -Filter '*.log' | ForEach-Object { Get-Content -LiteralPath $_.FullName -Raw }) -join "`n")
    }

    # Runs the real watcher loop over mocked phases. -Outcomes is what each successive
    # Invoke-PnBatchCycle call returns (the last one repeats); 'ok' marks the batch done.
    function Invoke-BudgetWatcher {
        param([string]$ConfigPath, [string[]]$Outcomes = @('ok'), [int]$MaxTicks = 6,
              [switch]$Idle, [switch]$TopUpOnFirstCycle)
        InModuleScope PnPipeline -Parameters @{ p = $ConfigPath; o = $Outcomes; mt = $MaxTicks; idle = [bool]$Idle; top = [bool]$TopUpOnFirstCycle } {
            param($p, $o, $mt, $idle, $top)
            Mock Invoke-RestMethod { }
            $script:bwCfg = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $script:bwCfg
            Set-PnEnabled -Config $script:bwCfg -Enabled $true
            $script:bw = [PSCustomObject]@{ Assembled = 0; AssembleCalls = 0; Cycles = 0; Alerts = (New-Object System.Collections.ArrayList) }
            $script:bwOutcomes = @($o); $script:bwIdle = $idle; $script:bwTop = $top

            Mock Add-PnPendingAlert { [void]$script:bw.Alerts.Add($Message) }
            Mock Invoke-PnAssemblePhase {
                $script:bw.AssembleCalls++
                if ($script:bwIdle) { return (New-PnPhaseResult -Success $false -Outcome 'idle' -Message 'nothing to assemble') }
                $script:bw.Assembled++
                # A DISTINCT id per batch, or the once-per-BatchId guard makes other tests pass by accident.
                $m = New-PnManifest -BatchId ('B{0:D3}' -f $script:bw.Assembled) -Units @() -Now (Get-Date)
                Save-PnManifest -Config $script:bwCfg -Manifest $m
                New-PnPhaseResult -Success $true -Outcome 'ok' -Message 'ok' -Manifest $m
            }
            Mock Invoke-PnBatchCycle {
                $script:bw.Cycles++
                $i = [math]::Min($script:bw.Cycles, $script:bwOutcomes.Count) - 1
                $out = [string]$script:bwOutcomes[$i]
                if ($script:bwTop -and $script:bw.Cycles -eq 1) { $null = Add-PnBatchBudget -Config $script:bwCfg -Batches 1 }
                if ($out -eq 'ok') {
                    Set-PnManifestPhase -Config $script:bwCfg -Manifest $Manifest -Phase 'done'
                    return [PSCustomObject]@{ Success = $true; Outcome = 'ok'; Message = 'complete' }
                }
                return [PSCustomObject]@{ Success = $false; Outcome = $out; Message = "the cycle said $out" }
            }

            Start-PnPipeline -ConfigPath $p -TransferKind 'Local' -WorkerKind 'Mock' -MaxTicks $mt
            [PSCustomObject]@{
                Assembled     = $script:bw.Assembled
                AssembleCalls = $script:bw.AssembleCalls
                Cycles        = $script:bw.Cycles
                BudgetAlerts  = @($script:bw.Alerts | Where-Object { $_ -match 'budget' }).Count
                Budget        = (Get-PnBatchBudget -Config $script:bwCfg)
            }
        }
    }

    function Set-TestBudget {
        param([string]$ConfigPath, [int]$Batches)
        InModuleScope PnPipeline -Parameters @{ p = $ConfigPath; n = $Batches } {
            param($p, $n)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            $null = Set-PnBatchBudget -Config $c -Batches $n
        }
    }
}

Describe 'Batch budget state' {
    BeforeEach { $script:cfg = New-BudgetConfig }

    It 'is unlimited when no budget has been set' {
        $b = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p) Get-PnBatchBudget -Config (Get-PnConfig -Path $p)
        }
        $b.Active | Should -BeFalse
        $b.Granted | Should -BeNullOrEmpty
        $b.Remaining | Should -BeNullOrEmpty
        $b.Spent | Should -Be 0
    }

    It 'Set grants N more batches from now, however many ran before' {
        $b = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            foreach ($id in 'B1', 'B2', 'B3', 'B4', 'B5') { $null = Add-PnBatchSpent -Config $c -BatchId $id }
            Set-PnBatchBudget -Config $c -Batches 2
        }
        $b.Active | Should -BeTrue
        $b.Spent | Should -Be 5
        $b.Granted | Should -Be 7
        $b.Remaining | Should -Be 2
        $b.Allotted | Should -Be 2
    }

    It 'counts the same batch once, so a crash-restart cannot spend it twice' {
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            $first  = Add-PnBatchSpent -Config $c -BatchId 'B1'
            $second = Add-PnBatchSpent -Config $c -BatchId 'B1'
            [PSCustomObject]@{ First = $first.Counted; Second = $second.Counted; Spent = (Get-PnBatchBudget -Config $c).Spent }
        }
        $r.First | Should -BeTrue
        $r.Second | Should -BeFalse
        $r.Spent | Should -Be 1
    }

    It 'Add tops up an active budget, and sets one when there is none' {
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            $null = Add-PnBatchSpent -Config $c -BatchId 'OLD'
            $set = Add-PnBatchBudget -Config $c -Batches 3
            $null = Add-PnBatchSpent -Config $c -BatchId 'B1'
            $topped = Add-PnBatchBudget -Config $c -Batches 2
            [PSCustomObject]@{ SetRemaining = $set.Remaining; Remaining = $topped.Remaining; Allotted = $topped.Allotted }
        }
        $r.SetRemaining | Should -Be 3 -Because 'Add with no budget is Set, measured from now, not from the lifetime count'
        $r.Remaining | Should -Be 4
        $r.Allotted | Should -Be 5
    }

    It 'reports JustSpent only on the spend that takes the remaining count to zero' {
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            $null = Set-PnBatchBudget -Config $c -Batches 2
            @((Add-PnBatchSpent -Config $c -BatchId 'B1').JustSpent,
              (Add-PnBatchSpent -Config $c -BatchId 'B2').JustSpent,
              (Add-PnBatchSpent -Config $c -BatchId 'B2').JustSpent)
        }
        @($r) | Should -Be @($false, $true, $false)
    }

    It 'never reports JustSpent for a budget that was already at zero (-Batches 0 is the operator''s own stop)' {
        # Hand-off 4.2: alert when THIS count made Remaining reach 0. After -Batches 0 it was
        # already 0; the operator asked for the stop, exactly as `stop` does, which never alerts.
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            $null = Set-PnBatchBudget -Config $c -Batches 0
            (Add-PnBatchSpent -Config $c -BatchId 'INFLIGHT').JustSpent
        }
        $r | Should -BeFalse
    }

    It 'a corrupt counter never lets an active budget run past its allotment' {
        # Granted is lifetime + N. Reading a corrupt counter as 0 turned "-Batches 1 after 500
        # batches" into 501 more. Floored at SpentAtSet, the worst case is the allotment again.
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            foreach ($id in 'B1', 'B2', 'B3', 'B4', 'B5') { $null = Add-PnBatchSpent -Config $c -BatchId $id }
            $null = Set-PnBatchBudget -Config $c -Batches 1
            [System.IO.File]::WriteAllText([System.IO.Path]::Combine($c.StateDir, 'batch-budget-spent'), 'garbage')
            $during = Get-PnBatchBudget -Config $c
            $after  = (Add-PnBatchSpent -Config $c -BatchId 'B6').Budget
            [PSCustomObject]@{ Remaining = $during.Remaining; Spent = $during.Spent; AfterRemaining = $after.Remaining }
        }
        $r.Remaining | Should -Be 1 -Because 'the allotment was 1, whatever the lifetime count was'
        $r.Spent | Should -Be 5
        $r.AfterRemaining | Should -Be 0
    }

    It 'never reports JustSpent without a budget' {
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p) (Add-PnBatchSpent -Config (Get-PnConfig -Path $p) -BatchId 'B1').JustSpent
        }
        $r | Should -BeFalse
    }

    It 'Clear restores unlimited and keeps the lifetime count' {
        $b = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            $null = Set-PnBatchBudget -Config $c -Batches 2
            $null = Add-PnBatchSpent -Config $c -BatchId 'B1'
            Clear-PnBatchBudget -Config $c
        }
        $b.Active | Should -BeFalse
        $b.Spent | Should -Be 1
    }

    It 'reads a malformed budget file as UNLIMITED, never as zero, and warns once' {
        $b = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            $script:PnBudgetWarned = $false
            [System.IO.File]::WriteAllText([System.IO.Path]::Combine($c.StateDir, 'batch-budget'), '{ "Granted": ')
            $null = Get-PnBatchBudget -Config $c
            Get-PnBatchBudget -Config $c
        }
        $b.Active | Should -BeFalse -Because 'a corrupt file must not silently stop a production pipeline'
        $warns = @((Get-BudgetLog -Root $script:cfg.Root) -split "`n" | Where-Object { $_ -match "`tWARN`t" -and $_ -match 'budget' })
        $warns.Count | Should -Be 1
    }

    It 'reads a negative or fractional grant as unlimited' {
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            $f = [System.IO.Path]::Combine($c.StateDir, 'batch-budget')
            [System.IO.File]::WriteAllText($f, '{ "Granted": -3 }')
            $neg = (Get-PnBatchBudget -Config $c).Active
            [System.IO.File]::WriteAllText($f, '{ "Granted": 2.5 }')
            @($neg, (Get-PnBatchBudget -Config $c).Active)
        }
        @($r) | Should -Be @($false, $false)
    }

    It 'reads a malformed spent counter as zero, and warns once' {
        $b = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            $script:PnBudgetSpentWarned = $false
            $null = Set-PnBatchBudget -Config $c -Batches 2
            [System.IO.File]::WriteAllText([System.IO.Path]::Combine($c.StateDir, 'batch-budget-spent'), 'garbage')
            $null = Get-PnBatchBudget -Config $c
            Get-PnBatchBudget -Config $c
        }
        $b.Spent | Should -Be 0
        $b.Active | Should -BeTrue
        $warns = @((Get-BudgetLog -Root $script:cfg.Root) -split "`n" | Where-Object { $_ -match "`tWARN`t" -and $_ -match 'budget' })
        $warns.Count | Should -Be 1
    }

    It 'status carries the budget, and enable leaves it alone' {
        Set-TestBudget -ConfigPath $script:cfg.Path -Batches 3
        InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p) $null = Add-PnBatchSpent -Config (Get-PnConfig -Path $p) -BatchId 'B1'
        }
        $st = Invoke-PnCommand -ConfigPath $script:cfg.Path -Command 'status'
        $st.BudgetActive | Should -BeTrue
        $st.BudgetGranted | Should -Be 3
        $st.BudgetAllotted | Should -Be 3
        $st.BudgetRemaining | Should -Be 2
        $st.BatchesCompleted | Should -Be 1

        Invoke-PnCommand -ConfigPath $script:cfg.Path -Command 'enable' | Out-Null
        $after = Invoke-PnCommand -ConfigPath $script:cfg.Path -Command 'status'
        $after.BudgetActive | Should -BeTrue -Because '`start` calls enable, and must not wipe the budget'
        $after.BudgetRemaining | Should -Be 2
    }

    It 'status reports no budget as inactive with null numbers' {
        $st = Invoke-PnCommand -ConfigPath $script:cfg.Path -Command 'status'
        $st.BudgetActive | Should -BeFalse
        $st.BudgetRemaining | Should -BeNullOrEmpty
        $st.BatchesCompleted | Should -Be 0
    }
}

Describe 'The watcher honours the batch budget' {
    BeforeEach { $script:cfg = New-BudgetConfig }

    It 'with a budget of 1, assembles exactly one batch and stops' {
        Set-TestBudget -ConfigPath $script:cfg.Path -Batches 1
        $r = Invoke-BudgetWatcher -ConfigPath $script:cfg.Path -MaxTicks 6
        $r.Assembled | Should -Be 1
        $r.Budget.Remaining | Should -Be 0
        (Get-BudgetLog -Root $script:cfg.Root) | Should -Match 'batch budget spent \(1 of 1\), stopping'
        (Get-BudgetLog -Root $script:cfg.Root) | Should -Match 'batch budget spent after batch B001'
    }

    It 'without a budget keeps assembling, and still counts every batch' {
        $r = Invoke-BudgetWatcher -ConfigPath $script:cfg.Path -MaxTicks 3
        $r.Assembled | Should -Be 3
        $r.Budget.Active | Should -BeFalse
        $r.Budget.Spent | Should -Be 3 -Because 'Spent is lifetime, so a budget set later is measured from that moment'
    }

    It 'spends nothing on an idle tick' {
        Set-TestBudget -ConfigPath $script:cfg.Path -Batches 1
        $r = Invoke-BudgetWatcher -ConfigPath $script:cfg.Path -MaxTicks 3 -Idle
        $r.AssembleCalls | Should -Be 3
        $r.Budget.Spent | Should -Be 0
        $r.Budget.Remaining | Should -Be 1
    }

    It 'spends nothing on a transient cycle, and counts the batch once it reaches done' {
        Set-TestBudget -ConfigPath $script:cfg.Path -Batches 1
        $r = Invoke-BudgetWatcher -ConfigPath $script:cfg.Path -Outcomes @('transient', 'ok') -MaxTicks 6
        $r.Assembled | Should -Be 1 -Because 'the retry is the same batch'
        $r.Cycles | Should -Be 2
        $r.Budget.Spent | Should -Be 1
        (Get-BudgetLog -Root $script:cfg.Root) | Should -Match 'batch budget spent \(1 of 1\), stopping'
    }

    It 'spends nothing on a terminal (abandoned) batch, and still stops on terminal' {
        Set-TestBudget -ConfigPath $script:cfg.Path -Batches 1
        $r = Invoke-BudgetWatcher -ConfigPath $script:cfg.Path -Outcomes @('terminal') -MaxTicks 6
        $r.Assembled | Should -Be 1
        $r.Cycles | Should -Be 1
        $r.Budget.Spent | Should -Be 0
        $r.Budget.Remaining | Should -Be 1
    }

    It 'queues one alert when the budget runs out, and none when a restart finds it spent' {
        Set-TestBudget -ConfigPath $script:cfg.Path -Batches 1
        $first  = Invoke-BudgetWatcher -ConfigPath $script:cfg.Path -MaxTicks 6
        $second = Invoke-BudgetWatcher -ConfigPath $script:cfg.Path -MaxTicks 6
        $first.BudgetAlerts | Should -Be 1
        $second.Assembled | Should -Be 0 -Because 'the restart exits on its first tick without assembling'
        $second.BudgetAlerts | Should -Be 0 -Because 'an alert every watchdog tick is the noise decision 2 accepted for the LOG only'
        @((Get-BudgetLog -Root $script:cfg.Root) -split "`n" | Where-Object { $_ -match 'stopping' }).Count | Should -Be 2
    }

    It 'honours a top-up written while a batch is running' {
        Set-TestBudget -ConfigPath $script:cfg.Path -Batches 1
        $r = Invoke-BudgetWatcher -ConfigPath $script:cfg.Path -TopUpOnFirstCycle -MaxTicks 8
        $r.Assembled | Should -Be 2
        $r.Budget.Remaining | Should -Be 0
    }

    It 'with -Batches 0, lets the in-flight batch finish and starts no other' {
        InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            Save-PnManifest -Config $c -Manifest (New-PnManifest -BatchId 'INFLIGHT' -Units @() -Now (Get-Date))
        }
        Set-TestBudget -ConfigPath $script:cfg.Path -Batches 0
        $r = Invoke-BudgetWatcher -ConfigPath $script:cfg.Path -MaxTicks 6
        $r.Cycles | Should -Be 1 -Because 'the in-flight batch always finishes'
        $r.Assembled | Should -Be 0
        $r.Budget.Spent | Should -Be 1
        $r.Budget.Remaining | Should -Be 0
        $r.BudgetAlerts | Should -Be 0 -Because 'the operator asked for this stop'
    }
}

Describe 'pn-control.ps1 budget through powershell.exe -File' {
    BeforeAll {
        $script:psExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
        $src = Split-Path -Parent $PSScriptRoot
        # A COPY: a failing run can write crash.log beside the script.
        $script:ctl = Join-Path $TestDrive 'ctl'
        New-Item -ItemType Directory -Path $script:ctl -Force | Out-Null
        foreach ($item in @('PnPipeline.psd1', 'PnPipeline.psm1', 'pn-control.ps1')) {
            Copy-Item -LiteralPath (Join-Path $src $item) -Destination $script:ctl
        }
        foreach ($dir in @('Private', 'Public')) { Copy-Item -LiteralPath (Join-Path $src $dir) -Destination $script:ctl -Recurse }

        function script:Invoke-Control {
            param([string[]]$Arguments)
            $out = Join-Path $TestDrive ('o-' + [guid]::NewGuid().ToString('n') + '.txt')
            $err = Join-Path $TestDrive ('e-' + [guid]::NewGuid().ToString('n') + '.txt')
            $all = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', (Join-Path $script:ctl 'pn-control.ps1')) + $Arguments +
                   @('-ScriptRoot', $script:ctl, '-TaskName', 'PnBudgetTestNoSuchTask')
            $p = Start-Process -FilePath $script:psExe -ArgumentList $all -PassThru -Wait -NoNewWindow `
                -RedirectStandardOutput $out -RedirectStandardError $err
            $text = ''
            foreach ($f in @($out, $err)) { if (Test-Path -LiteralPath $f) { $text += [string](Get-Content -LiteralPath $f -Raw) } }
            [PSCustomObject]@{ ExitCode = $p.ExitCode; Text = $text }
        }
    }

    BeforeEach {
        $script:cfg = New-BudgetConfig
        $script:budgetFile = Join-Path $script:cfg.Root 'state\batch-budget'
    }

    It 'sets, tops up and clears the budget, and prints the result' {
        $set = Invoke-Control -Arguments @('budget', '-Batches', '2', '-ConfigPath', $script:cfg.Path)
        $set.ExitCode | Should -Be 0 -Because $set.Text
        $set.Text | Should -Match '2 of 2 batch\(es\) remaining'
        Test-Path -LiteralPath $script:budgetFile | Should -BeTrue

        $add = Invoke-Control -Arguments @('budget', '-Add', '1', '-ConfigPath', $script:cfg.Path)
        $add.ExitCode | Should -Be 0 -Because $add.Text
        $add.Text | Should -Match '3 of 3 batch\(es\) remaining'

        $clear = Invoke-Control -Arguments @('budget', '-Clear', '-ConfigPath', $script:cfg.Path)
        $clear.ExitCode | Should -Be 0 -Because $clear.Text
        $clear.Text | Should -Match 'unlimited'
        Test-Path -LiteralPath $script:budgetFile | Should -BeFalse
    }

    It 'refuses to combine -Batches, -Add and -Clear' {
        $r = Invoke-Control -Arguments @('budget', '-Batches', '1', '-Clear', '-ConfigPath', $script:cfg.Path)
        $r.ExitCode | Should -Not -Be 0
        $r.Text | Should -Match 'cannot be combined'
        Test-Path -LiteralPath $script:budgetFile | Should -BeFalse
    }

    It 'status shows a spent budget and says why nothing is running' {
        $null = Invoke-Control -Arguments @('budget', '-Batches', '0', '-ConfigPath', $script:cfg.Path)
        $r = Invoke-Control -Arguments @('status', '-ConfigPath', $script:cfg.Path)
        $r.ExitCode | Should -Be 0 -Because $r.Text
        $r.Text | Should -Match 'Budget\s+SPENT \(0 of 0\)'
        $r.Text | Should -Match 'STOPPED - batch budget spent'
    }

    It 'start with no -Batches clears a SPENT budget and starts without a limit' {
        # Operator, 2026-09-14: "it should stop after n batches, but it should then be able to
        # immediately start without a batch count rather than hanging up on an exhausted
        # budget". start used to refuse, and the way on was two commands (budget -Clear, start).
        $null = Invoke-Control -Arguments @('budget', '-Batches', '0', '-ConfigPath', $script:cfg.Path)
        $r = Invoke-Control -Arguments @('start', '-ConfigPath', $script:cfg.Path)
        $r.Text | Should -Match 'budget .*cleared'
        Test-Path -LiteralPath $script:budgetFile | Should -BeFalse -Because 'unlimited is the absence of the budget file'
        $r.Text | Should -Match 'Register-PnScheduledTask' -Because 'start carried on to the scheduled task (a bogus one here)'
        (Invoke-PnCommand -ConfigPath $script:cfg.Path -Command 'status').Enabled | Should -BeTrue
    }

    It 'start with no -Batches keeps a budget that still has batches left' {
        $null = Invoke-Control -Arguments @('budget', '-Batches', '2', '-ConfigPath', $script:cfg.Path)
        $r = Invoke-Control -Arguments @('start', '-ConfigPath', $script:cfg.Path)
        $r.Text | Should -Not -Match 'budget .*cleared'
        $left = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } { param($p) Get-PnBatchBudget -Config (Get-PnConfig -Path $p) }
        $left.Active | Should -BeTrue
        $left.Remaining | Should -Be 2
    }
}
