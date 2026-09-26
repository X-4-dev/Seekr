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
    #
    # -Tracks makes each assembled batch hold that many tracks: one number per batch (the last
    # repeats), and 0 means "exactly the target Assemble was handed", i.e. a full batch. Without
    # it a batch holds no albums, as before. -TopUpTracks N adds N to a TRACK budget during the
    # first cycle, as -TopUpOnFirstCycle adds a batch.
    #
    # -Albums gives every batch these albums instead: each @{ Tracks; Status; After }. The cycle
    # then does what the phases do -- loads its OWN copy of the manifest from disk, and sets each
    # album's Status while the manifest's Phase says After (the last phase that finished) -- so
    # the watcher only sees the fates if it reads the manifest back.
    function Invoke-BudgetWatcher {
        param([string]$ConfigPath, [string[]]$Outcomes = @('ok'), [int]$MaxTicks = 6,
              [switch]$Idle, [switch]$TopUpOnFirstCycle, [int[]]$Tracks = @(), [int]$TopUpTracks = 0,
              [object[]]$Albums = @())
        InModuleScope PnPipeline -Parameters @{ p = $ConfigPath; o = $Outcomes; mt = $MaxTicks; idle = [bool]$Idle; top = [bool]$TopUpOnFirstCycle
                                                tr = $Tracks; topT = $TopUpTracks; al = $Albums } {
            param($p, $o, $mt, $idle, $top, $tr, $topT, $al)
            $script:bwAlbums = @($al)
            Mock Invoke-RestMethod { }
            $script:bwCfg = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $script:bwCfg
            Set-PnEnabled -Config $script:bwCfg -Enabled $true
            $script:bw = [PSCustomObject]@{ Assembled = 0; AssembleCalls = 0; Cycles = 0; Alerts = (New-Object System.Collections.ArrayList)
                                            Targets = (New-Object System.Collections.ArrayList) }
            $script:bwOutcomes = @($o); $script:bwIdle = $idle; $script:bwTop = $top
            $script:bwTracks = @($tr); $script:bwTopTracks = $topT

            Mock Add-PnPendingAlert { [void]$script:bw.Alerts.Add($Message) }
            Mock Invoke-PnAssemblePhase {
                $script:bw.AssembleCalls++
                [void]$script:bw.Targets.Add([int]$Config.BatchTargetTracks)
                if ($script:bwIdle) { return (New-PnPhaseResult -Success $false -Outcome 'idle' -Message 'nothing to assemble') }
                $script:bw.Assembled++
                $units = @()
                if ($script:bwAlbums.Count -gt 0) {
                    $i = 0
                    $units = @([PSCustomObject]@{ Albums = @($script:bwAlbums | ForEach-Object {
                        $i++
                        [PSCustomObject]@{ RelPath = "Artist$($script:bw.Assembled)\Album$i"; TrackCount = [int]$_.Tracks; Bytes = [long]1MB } }) })
                }
                elseif ($script:bwTracks.Count -gt 0) {
                    $n = [int]$script:bwTracks[[math]::Min($script:bw.Assembled, $script:bwTracks.Count) - 1]
                    if ($n -eq 0) { $n = [int]$Config.BatchTargetTracks }
                    $units = @([PSCustomObject]@{ Albums = @([PSCustomObject]@{
                        RelPath = "Artist$($script:bw.Assembled)\Album"; TrackCount = $n; Bytes = [long]1MB }) })
                }
                # A DISTINCT id per batch, or the once-per-BatchId guard makes other tests pass by accident.
                $m = New-PnManifest -BatchId ('B{0:D3}' -f $script:bw.Assembled) -Units $units -Now (Get-Date)
                Save-PnManifest -Config $script:bwCfg -Manifest $m
                New-PnPhaseResult -Success $true -Outcome 'ok' -Message 'ok' -Manifest $m
            }
            Mock Invoke-PnBatchCycle {
                $script:bw.Cycles++
                $i = [math]::Min($script:bw.Cycles, $script:bwOutcomes.Count) - 1
                $out = [string]$script:bwOutcomes[$i]
                if ($script:bwTop -and $script:bw.Cycles -eq 1) { $null = Add-PnBatchBudget -Config $script:bwCfg -Batches 1 }
                if ($script:bwTopTracks -gt 0 -and $script:bw.Cycles -eq 1) { $null = Add-PnBatchBudget -Config $script:bwCfg -Tracks $script:bwTopTracks }
                if ($out -eq 'ok' -and $script:bwAlbums.Count -gt 0) {
                    $own = Get-PnManifest -Config $script:bwCfg -BatchId $Manifest.BatchId
                    $i = 0
                    foreach ($spec in $script:bwAlbums) {
                        $i++
                        $own.Phase = [string]$spec.After
                        Set-PnAlbumStatus -Config $script:bwCfg -Manifest $own -RelPath "Artist$($script:bw.Assembled)\Album$i" -Status ([string]$spec.Status)
                    }
                    Set-PnManifestPhase -Config $script:bwCfg -Manifest $own -Phase 'done'
                    return [PSCustomObject]@{ Success = $true; Outcome = 'ok'; Message = 'complete' }
                }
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
                Targets       = @($script:bw.Targets)
                BudgetAlerts  = @($script:bw.Alerts | Where-Object { $_ -match 'budget' }).Count
                Alerts        = @($script:bw.Alerts)
                Budget        = (Get-PnBatchBudget -Config $script:bwCfg)
            }
        }
    }

    function Set-TestBudget {
        param([string]$ConfigPath, [int]$Batches = -1, [int]$Tracks = -1)
        InModuleScope PnPipeline -Parameters @{ p = $ConfigPath; n = $Batches; t = $Tracks } {
            param($p, $n, $t)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            if ($t -ge 0) { $null = Set-PnBatchBudget -Config $c -Tracks $t }
            else          { $null = Set-PnBatchBudget -Config $c -Batches $n }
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

    It 'warns once when only the track count is malformed, and keeps the batch count' {
        $b = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            $script:PnBudgetSpentWarned = $false
            $script:PnBudgetTracksWarned = $false
            $null = Set-PnBatchBudget -Config $c -Tracks 50
            [System.IO.File]::WriteAllText([System.IO.Path]::Combine($c.StateDir, 'batch-budget-spent'),
                '{ "Spent": 4, "Tracks": "lots", "LastBatchId": "B4" }')
            $null = Get-PnBatchBudget -Config $c
            Get-PnBatchBudget -Config $c
        }
        $b.Spent | Should -Be 4
        $b.TracksSpent | Should -Be 0
        $warns = @((Get-BudgetLog -Root $script:cfg.Root) -split "`n" | Where-Object { $_ -match "`tWARN`t" -and $_ -match 'track count' })
        $warns.Count | Should -Be 1
    }

    It 'a bad track count does not silence a later unreadable counter' {
        # Each has its own latch: the next batch rewrites the track count, and the counter
        # going bad after that must still be said once.
        $null = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            $script:PnBudgetSpentWarned = $false
            $script:PnBudgetTracksWarned = $false
            $null = Set-PnBatchBudget -Config $c -Tracks 50
            $spentPath = [System.IO.Path]::Combine($c.StateDir, 'batch-budget-spent')
            [System.IO.File]::WriteAllText($spentPath, '{ "Spent": 4, "Tracks": "lots", "LastBatchId": "B4" }')
            $null = Get-PnBatchBudget -Config $c
            [System.IO.File]::WriteAllText($spentPath, 'garbage')
            $null = Get-PnBatchBudget -Config $c
        }
        $log = @((Get-BudgetLog -Root $script:cfg.Root) -split "`n" | Where-Object { $_ -match "`tWARN`t" })
        @($log | Where-Object { $_ -match 'track count' }).Count | Should -Be 1
        @($log | Where-Object { $_ -match 'batch counter' }).Count | Should -Be 1
    }

    It 'a batch budget''s Used never passes its allotment, and -Add on it still gives N' {
        # A hand-written file without SpentAtSet is measured from zero: { "Granted": 5 } on a
        # lifetime of 7 is spent, and reads "5 of 5", not "7 of 5". Topped up, it gets what
        # was asked for, not what is left after the 2 it was already past.
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            foreach ($i in 1..7) { $null = Add-PnBatchSpent -Config $c -BatchId "B$i" }
            [System.IO.File]::WriteAllText([System.IO.Path]::Combine($c.StateDir, 'batch-budget'), '{ "Granted": 5 }')
            $spent = Get-PnBatchBudget -Config $c
            $topped = Add-PnBatchBudget -Config $c -Batches 2
            [PSCustomObject]@{ Spent = $spent; Topped = $topped; Usage = (Format-PnBudgetUsage -Budget $spent) }
        }
        $r.Spent.Remaining | Should -Be 0
        $r.Spent.Used | Should -Be 5
        $r.Usage | Should -Be '5 of 5'
        $r.Topped.Remaining | Should -Be 2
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

# THE TRACK BUDGET: "process about N files, then stop, however many batches that takes"
# (operator, 2026-09-26: shared servers under fair-use policies may only burst for so long a
# day). The same two files and the same one-writer rule; the budget file names its Unit, and
# the watcher's counter carries a lifetime Tracks beside the lifetime batch count.
Describe 'Track budget state' {
    BeforeEach { $script:cfg = New-BudgetConfig }

    It 'Set -Tracks grants N more tracks from now, however many ran before' {
        $b = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            $null = Add-PnBatchSpent -Config $c -BatchId 'B1' -Tracks 300
            $null = Add-PnBatchSpent -Config $c -BatchId 'B2' -Tracks 250
            Set-PnBatchBudget -Config $c -Tracks 1000
        }
        $b.Active | Should -BeTrue
        $b.Unit | Should -Be 'tracks'
        $b.Spent | Should -Be 2 -Because 'Spent stays the lifetime BATCH count whatever the unit'
        $b.TracksSpent | Should -Be 550
        $b.Remaining | Should -Be 1000
        $b.Allotted | Should -Be 1000
        $b.Used | Should -Be 0
    }

    It 'spends a batch''s tracks when it is counted, once per batch id' {
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            $null = Set-PnBatchBudget -Config $c -Tracks 1000
            $first  = Add-PnBatchSpent -Config $c -BatchId 'B1' -Tracks 400
            $again  = Add-PnBatchSpent -Config $c -BatchId 'B1' -Tracks 400
            [PSCustomObject]@{ First = $first.Budget.Remaining; Again = $again.Counted; After = (Get-PnBatchBudget -Config $c) }
        }
        $r.First | Should -Be 600
        $r.Again | Should -BeFalse
        $r.After.Remaining | Should -Be 600
        $r.After.Used | Should -Be 400
        $r.After.Spent | Should -Be 1
    }

    It 'a batch budget ignores tracks, and every counted batch still adds to the lifetime tracks' {
        $b = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            $null = Set-PnBatchBudget -Config $c -Batches 2
            $null = Add-PnBatchSpent -Config $c -BatchId 'B1' -Tracks 400
            Get-PnBatchBudget -Config $c
        }
        $b.Unit | Should -Be 'batches'
        $b.Remaining | Should -Be 1
        $b.TracksSpent | Should -Be 400
    }

    It 'reports JustSpent when a batch takes the track budget to zero or past it, and Used says how far' {
        # An artist is never split, so the last batch can overshoot. Used is what really ran.
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            $null = Set-PnBatchBudget -Config $c -Tracks 500
            $one = Add-PnBatchSpent -Config $c -BatchId 'B1' -Tracks 450
            $two = Add-PnBatchSpent -Config $c -BatchId 'B2' -Tracks 80
            [PSCustomObject]@{ One = $one.JustSpent; Two = $two.JustSpent; Remaining = $two.Budget.Remaining; Used = $two.Budget.Used }
        }
        $r.One | Should -BeFalse
        $r.Two | Should -BeTrue
        $r.Remaining | Should -Be 0
        $r.Used | Should -Be 530
    }

    It 'Add -Tracks tops up a track budget' {
        $b = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            $null = Set-PnBatchBudget -Config $c -Tracks 500
            $null = Add-PnBatchSpent -Config $c -BatchId 'B1' -Tracks 500
            Add-PnBatchBudget -Config $c -Tracks 300
        }
        $b.Unit | Should -Be 'tracks'
        $b.Remaining | Should -Be 300
        $b.Allotted | Should -Be 800
    }

    It 'Add -Tracks after an overshoot gives N more, not N less the overshoot' {
        $b = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            $null = Set-PnBatchBudget -Config $c -Tracks 500
            $null = Add-PnBatchSpent -Config $c -BatchId 'B1' -Tracks 530
            Add-PnBatchBudget -Config $c -Tracks 300
        }
        $b.Remaining | Should -Be 300 -Because '"top up by N" means N more to run; the 30 over already ran'
        $b.Used | Should -Be 530
        $b.Allotted | Should -Be 830
    }

    It 'one budget at a time: a budget in the other unit is REPLACED, never mixed' {
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            $null = Set-PnBatchBudget -Config $c -Batches 3
            $toTracks = Add-PnBatchBudget -Config $c -Tracks 700
            $toBatches = Set-PnBatchBudget -Config $c -Batches 2
            [PSCustomObject]@{ T = $toTracks; B = $toBatches }
        }
        $r.T.Unit | Should -Be 'tracks'
        $r.T.Remaining | Should -Be 700 -Because 'adding tracks to a BATCH budget cannot mean 3 batches + 700 tracks'
        $r.B.Unit | Should -Be 'batches'
        $r.B.Remaining | Should -Be 2
    }

    It 'reads a budget file written before units existed as a BATCH budget' {
        $b = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            [System.IO.File]::WriteAllText([System.IO.Path]::Combine($c.StateDir, 'batch-budget'), '{ "Granted": 4, "SpentAtSet": 1 }')
            [System.IO.File]::WriteAllText([System.IO.Path]::Combine($c.StateDir, 'batch-budget-spent'), '{ "Spent": 2, "LastBatchId": "OLD" }')
            Get-PnBatchBudget -Config $c
        }
        $b.Active | Should -BeTrue
        $b.Unit | Should -Be 'batches'
        $b.Remaining | Should -Be 2
        $b.TracksSpent | Should -Be 0 -Because 'a counter written before tracks were counted has none'
    }

    It 'reads an unknown unit as UNLIMITED, never as zero, and warns once' {
        $b = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            $script:PnBudgetWarned = $false
            [System.IO.File]::WriteAllText([System.IO.Path]::Combine($c.StateDir, 'batch-budget'), '{ "Unit": "hours", "Granted": 4, "SpentAtSet": 0 }')
            $null = Get-PnBatchBudget -Config $c
            Get-PnBatchBudget -Config $c
        }
        $b.Active | Should -BeFalse
        $warns = @((Get-BudgetLog -Root $script:cfg.Root) -split "`n" | Where-Object { $_ -match "`tWARN`t" -and $_ -match 'budget' })
        $warns.Count | Should -Be 1
    }

    It 'a corrupt counter never lets a track budget run past its allotment' {
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            $null = Add-PnBatchSpent -Config $c -BatchId 'B1' -Tracks 5000
            $null = Set-PnBatchBudget -Config $c -Tracks 300
            [System.IO.File]::WriteAllText([System.IO.Path]::Combine($c.StateDir, 'batch-budget-spent'), 'garbage')
            Get-PnBatchBudget -Config $c
        }
        $r.Remaining | Should -Be 300 -Because 'read as 0 tracks, the grant of 5300 would hand back 5300'
        $r.TracksSpent | Should -Be 5000
    }

    It 'caps the batch at what the track budget has left, never above BatchTargetTracks' {
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            $none = Get-PnBudgetBatchTarget -Config $c
            $null = Set-PnBatchBudget -Config $c -Batches 1
            $batches = Get-PnBudgetBatchTarget -Config $c
            $null = Set-PnBatchBudget -Config $c -Tracks 1200
            $big = Get-PnBudgetBatchTarget -Config $c
            $null = Add-PnBatchSpent -Config $c -BatchId 'B1' -Tracks 1000
            $small = Get-PnBudgetBatchTarget -Config $c
            $null = Add-PnBatchSpent -Config $c -BatchId 'B2' -Tracks 500
            $spent = Get-PnBudgetBatchTarget -Config $c
            @($none, $batches, $big, $small, $spent)
        }
        @($r) | Should -Be @(500, 500, 500, 200, 500) -Because 'a spent budget stops the watcher before Assemble, so the cap is moot there'
    }

    It 'status carries the unit and the lifetime track count' {
        Set-TestBudget -ConfigPath $script:cfg.Path -Tracks 1000
        InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p) $null = Add-PnBatchSpent -Config (Get-PnConfig -Path $p) -BatchId 'B1' -Tracks 350
        }
        $st = Invoke-PnCommand -ConfigPath $script:cfg.Path -Command 'status'
        $st.BudgetUnit | Should -Be 'tracks'
        $st.BudgetRemaining | Should -Be 650
        $st.BudgetUsed | Should -Be 350
        $st.TracksCompleted | Should -Be 350
        $st.BatchesCompleted | Should -Be 1
    }

    It 'a quarantine records the last phase that finished, and nothing else does' {
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            $units = @([PSCustomObject]@{ Albums = @(
                [PSCustomObject]@{ RelPath = 'A\One'; TrackCount = 5; Bytes = 1 },
                [PSCustomObject]@{ RelPath = 'A\Two'; TrackCount = 5; Bytes = 1 }) })
            $m = New-PnManifest -BatchId 'Q1' -Units $units -Now (Get-Date)
            Save-PnManifest -Config $c -Manifest $m
            Set-PnManifestPhase -Config $c -Manifest $m -Phase 'pulled'
            Set-PnAlbumStatus -Config $c -Manifest $m -RelPath 'A\One' -Status 'quarantined'
            Set-PnAlbumStatus -Config $c -Manifest $m -RelPath 'A\Two' -Status 'shipped'
            $back = Get-PnManifest -Config $c -BatchId 'Q1'
            [PSCustomObject]@{
                One = [string]($back.Albums | Where-Object RelPath -eq 'A\One').QuarantinedAfterPhase
                Two = @($back.Albums | Where-Object RelPath -eq 'A\Two')[0].PSObject.Properties['QuarantinedAfterPhase']
            }
        }
        $r.One | Should -Be 'pulled' -Because 'it is on disk, where the watcher reads it back'
        $r.Two | Should -BeNullOrEmpty
    }

    It 'counts only tracks Platinum Notes saw: not ceded albums, not Pull or Stage quarantines' {
        $n = InModuleScope PnPipeline {
            $a = @(
                [PSCustomObject]@{ TrackCount = 10; Status = 'shipped' }
                [PSCustomObject]@{ TrackCount = 5;  Status = 'quarantined'; QuarantinedAfterPhase = 'processed' }   # Collect
                [PSCustomObject]@{ TrackCount = 3;  Status = 'quarantined'; QuarantinedAfterPhase = 'collected' }   # Ship
                [PSCustomObject]@{ TrackCount = 7;  Status = 'quarantined'; QuarantinedAfterPhase = 'pulled' }      # Stage
                [PSCustomObject]@{ TrackCount = 4;  Status = 'quarantined'; QuarantinedAfterPhase = 'assembled' }   # Pull
                [PSCustomObject]@{ TrackCount = 20; Status = 'ceded' }
                [PSCustomObject]@{ TrackCount = 2;  Status = 'quarantined' }   # a pre-2.48 manifest: counted
            )
            Get-PnManifestProcessedTracks -Manifest ([PSCustomObject]@{ Albums = $a })
        }
        $n | Should -Be 20 -Because '10 shipped + 5 + 3 quarantined after mastering + 2 of unknown phase'
    }

    It 'the stopped verdict names the unit that was spent' {
        $v = InModuleScope PnPipeline {
            $st = [PSCustomObject]@{ BudgetActive = $true; BudgetRemaining = 0; BudgetUnit = 'tracks'; Enabled = $true; BatchId = $null
                                     Draining = $false; DrainMode = 'none' }
            @(Get-PnStatusVerdict -Status $st -WatcherCount 0) | ForEach-Object { $_.Message }
        }
        ($v -join "`n") | Should -Match 'STOPPED - track budget spent'
    }
}

Describe 'The watcher honours a track budget' {
    BeforeEach { $script:cfg = New-BudgetConfig }

    It 'spans batches of BatchTargetTracks and sizes the last one to what is left' {
        Set-TestBudget -ConfigPath $script:cfg.Path -Tracks 1200
        $r = Invoke-BudgetWatcher -ConfigPath $script:cfg.Path -Tracks @(0) -MaxTicks 8
        @($r.Targets) | Should -Be @(500, 500, 200)
        $r.Assembled | Should -Be 3
        $r.Budget.Remaining | Should -Be 0
        $r.Budget.Used | Should -Be 1200
        $r.BudgetAlerts | Should -Be 1
        (Get-BudgetLog -Root $script:cfg.Root) | Should -Match 'track budget spent \(1200 of 1200 track\(s\)\), stopping'
    }

    It 'lets a whole artist overshoot the last batch, then stops' {
        Set-TestBudget -ConfigPath $script:cfg.Path -Tracks 100
        $r = Invoke-BudgetWatcher -ConfigPath $script:cfg.Path -Tracks @(145) -MaxTicks 6
        @($r.Targets) | Should -Be @(100)
        $r.Assembled | Should -Be 1
        $r.Budget.Used | Should -Be 145
        (Get-BudgetLog -Root $script:cfg.Root) | Should -Match 'track budget spent \(145 of 100 track\(s\)\), stopping'
    }

    It 'caps a COPY of the config, so a top-up mid-run gets full batches again' {
        # Lowering the running config's BatchTargetTracks would stick: every later batch would
        # be the first cap's size however much was added.
        Set-TestBudget -ConfigPath $script:cfg.Path -Tracks 200
        $r = Invoke-BudgetWatcher -ConfigPath $script:cfg.Path -Tracks @(0) -TopUpTracks 1000 -MaxTicks 8
        @($r.Targets) | Should -Be @(200, 500, 500)
        $r.Budget.Used | Should -Be 1200
    }

    It 'leaves the batch size alone under a batch budget or none' {
        Set-TestBudget -ConfigPath $script:cfg.Path -Batches 2
        $r = Invoke-BudgetWatcher -ConfigPath $script:cfg.Path -Tracks @(0) -MaxTicks 6
        @($r.Targets) | Should -Be @(500, 500)
        $r.Budget.TracksSpent | Should -Be 1000
    }

    It 'spends only the tracks Platinum Notes saw, read back from the manifest on disk' {
        Set-TestBudget -ConfigPath $script:cfg.Path -Tracks 1000
        $r = Invoke-BudgetWatcher -ConfigPath $script:cfg.Path -MaxTicks 1 -Albums @(
            @{ Tracks = 100; Status = 'shipped';     After = 'collected' }
            @{ Tracks = 50;  Status = 'quarantined'; After = 'processed' }
            @{ Tracks = 70;  Status = 'quarantined'; After = 'pulled' }
            @{ Tracks = 30;  Status = 'quarantined'; After = 'assembled' }
            @{ Tracks = 40;  Status = 'ceded';       After = 'assembled' })
        $r.Assembled | Should -Be 1
        $r.Budget.TracksSpent | Should -Be 150
        $r.Budget.Remaining | Should -Be 850
    }

    It 'the alert names the track budget and how to top it up' {
        Set-TestBudget -ConfigPath $script:cfg.Path -Tracks 300
        $r = Invoke-BudgetWatcher -ConfigPath $script:cfg.Path -Tracks @(0) -MaxTicks 6
        ($r.Alerts -join "`n") | Should -Match 'Track budget spent \(300 of 300 track\(s\)\)'
        ($r.Alerts -join "`n") | Should -Match 'budget -Add N'
    }
}

Describe 'A track budget through the REAL phases' {
    # Nothing mocked but the network: real Assemble selection over a Local transfer, the Mock
    # worker for Platinum Notes, real Pull through Housekeep. The other watcher tests prove
    # Assemble is HANDED the cap; this one proves the selection honours it.
    BeforeEach {
        $id = [guid]::NewGuid().ToString('n').Substring(0, 8)
        $script:e2e = Join-Path $TestDrive "e2e$id"
        $script:e2eCompleted = Join-Path $script:e2e 'completed'
        $script:e2eShipped   = Join-Path $script:e2e 'music_download'
        New-Item -ItemType Directory -Path $script:e2eShipped -Force | Out-Null
        $script:e2eCfg = Join-Path $script:e2e 'cfg.psd1'
        @"
@{
    Root                   = '$(Join-Path $script:e2e 'pipe')'
    DownloadSession        = 'x'
    CompletedPath          = '/completed'
    MusicDownloadPath      = '/music_download'
    PnExePath              = 'C:\nope.exe'
    PnInputDir             = '$(Join-Path $script:e2e 'pipe\2process')'
    PnOutputDir            = '$(Join-Path $script:e2e 'pipe\processed')'
    LocalCompletedRoot     = '$script:e2eCompleted'
    LocalMusicDownloadRoot = '$script:e2eShipped'
    NtfyUrl                = 'http://127.0.0.1:9/x'
    PollIntervalSeconds    = 1
    BatchTargetTracks      = 5
    DiskMarginGB           = 0
    StallTimeoutSeconds    = 5
}
"@ | Set-Content -Path $script:e2eCfg -Encoding UTF8

        # Four artists of two tracks each, A oldest, so selection order is A, B, C, D.
        $when = (Get-Date).AddDays(-10)
        foreach ($artist in 'A', 'B', 'C', 'D') {
            $dir = Join-Path $script:e2eCompleted "$artist\Album"
            New-Item -ItemType Directory -Path $dir -Force | Out-Null
            foreach ($n in '01', '02') {
                $f = Join-Path $dir "$n.flac"
                'a' | Set-Content -LiteralPath $f -NoNewline
                (Get-Item -LiteralPath $f).LastWriteTime = $when
            }
            $when = $when.AddHours(1)
        }
    }

    It 'cuts the first batch to the budget, lets the last take one whole artist, then stops' {
        Set-TestBudget -ConfigPath $script:e2eCfg -Tracks 3
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:e2eCfg } {
            param($p)
            Mock Invoke-RestMethod { }
            # Batch ids are NOT mocked: these batches take seconds, so the real ids share a
            # minute, and New-PnBatchId must still hand each its own id or the once-per-id
            # count spends only the first (measured before the fix: all four artists ran
            # against a budget of 3).
            $c = Get-PnConfig -Path $p
            Set-PnEnabled -Config $c -Enabled $true
            Start-PnPipeline -ConfigPath $p -TransferKind 'Local' -WorkerKind 'Mock' -MaxTicks 6
            $batches = @(Get-ChildItem -LiteralPath $c.BatchesDir -Directory | Sort-Object Name |
                ForEach-Object { Get-PnManifest -Config $c -BatchId $_.Name })
            [PSCustomObject]@{
                Albums = @($batches | ForEach-Object { (@($_.Albums | ForEach-Object { $_.RelPath }) -join ',') })
                Phases = @($batches | ForEach-Object { [string]$_.Phase })
                Budget = (Get-PnBatchBudget -Config $c)
            }
        }
        @($r.Phases) | Should -Be @('done', 'done')
        @($r.Albums) | Should -Be @('A\Album', 'B\Album') -Because 'a cap of 3 keeps B (4 tracks with A) out of the first batch'
        $r.Budget.Used | Should -Be 4 -Because 'the last batch took B whole: the one-artist overshoot'
        $r.Budget.Remaining | Should -Be 0
        Test-Path -LiteralPath (Join-Path $script:e2eCompleted 'C\Album') | Should -BeTrue -Because 'the watcher stopped'
        Test-Path -LiteralPath (Join-Path $script:e2eShipped 'B\Album\01_pn.mp3') | Should -BeTrue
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

    It 'sets and tops up a TRACK budget, and prints it in tracks' {
        $set = Invoke-Control -Arguments @('budget', '-Tracks', '1200', '-ConfigPath', $script:cfg.Path)
        $set.ExitCode | Should -Be 0 -Because $set.Text
        $set.Text | Should -Match 'track budget set to 1200'
        $set.Text | Should -Match '1200 of 1200 track\(s\) remaining'

        $add = Invoke-Control -Arguments @('budget', '-Add', '300', '-ConfigPath', $script:cfg.Path)
        $add.ExitCode | Should -Be 0 -Because $add.Text
        $add.Text | Should -Match '1500 of 1500 track\(s\) remaining' -Because '-Add tops up in the unit of the budget that is active'
    }

    It 'refuses to combine -Tracks with -Batches' {
        $r = Invoke-Control -Arguments @('budget', '-Tracks', '100', '-Batches', '1', '-ConfigPath', $script:cfg.Path)
        $r.ExitCode | Should -Not -Be 0
        $r.Text | Should -Match 'cannot be combined'
        Test-Path -LiteralPath $script:budgetFile | Should -BeFalse
    }

    It 'start -Tracks sets a track budget before starting' {
        $r = Invoke-Control -Arguments @('start', '-Tracks', '2000', '-ConfigPath', $script:cfg.Path)
        $r.Text | Should -Match 'track budget set to 2000'
        $r.Text | Should -Match 'Register-PnScheduledTask' -Because 'start carried on to the scheduled task (a bogus one here)'
        $b = InModuleScope PnPipeline -Parameters @{ p = $script:cfg.Path } { param($p) Get-PnBatchBudget -Config (Get-PnConfig -Path $p) }
        $b.Unit | Should -Be 'tracks'
        $b.Remaining | Should -Be 2000
    }

    It 'status shows a spent track budget in tracks' {
        $null = Invoke-Control -Arguments @('budget', '-Tracks', '0', '-ConfigPath', $script:cfg.Path)
        $r = Invoke-Control -Arguments @('status', '-ConfigPath', $script:cfg.Path)
        $r.ExitCode | Should -Be 0 -Because $r.Text
        $r.Text | Should -Match 'Budget\s+SPENT \(0 of 0 track\(s\)\)'
        $r.Text | Should -Match 'STOPPED - track budget spent'
    }
}
