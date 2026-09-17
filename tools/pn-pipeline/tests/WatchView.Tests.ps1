<#
    The live view rendered by `pn-control.ps1 watch`.

    Kept as a PURE function -- state in, lines out -- so it can be tested without a
    terminal, a watcher or a batch. The loop that clears the screen and redraws lives in
    pn-control.ps1 and does nothing but call this.

    The subtlety it has to get right: a manifest's Phase names what COMPLETED, not what
    is happening. 'staged' means staging finished and Platinum Notes is running NOW.
    Reporting the stored name verbatim would tell an operator the opposite of the truth
    at exactly the moment it matters most.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Format-PnWatchView' {

    It 'says there is no active batch when there is none' {
        $lines = InModuleScope PnPipeline {
            Format-PnWatchView -Status ([PSCustomObject]@{ Enabled = $true; BatchId = $null; Phase = $null }) `
                -Progress $null -Now (Get-Date)
        }
        ($lines -join "`n") | Should -Match 'no active batch'
    }

    It 'with no batch, names the pipeline holding the claims instead of "waiting for work"' {
        # 2026-09-17: X-4 showed "assembling, or waiting for work at the source" while another
        # box held every album on its stacks, because this view only had the newest log line.
        $now = (Get-Date).ToUniversalTime()
        $lines = InModuleScope PnPipeline -Parameters @{ n = $now } {
            param($n)
            Format-PnWatchView -Now $n -Progress $null -LastLog '05:46:06  assemble  scanning: 0 entr(ies) checked' -Status ([PSCustomObject]@{
                Enabled = $true; BatchId = $null; Phase = $null
                AssembleOutcome = 'idle'; AssembleKey = 'claimed:WIN-21GIN19L4E0'
                AssembleMessage = "nothing to assemble that another pipeline has not claimed: 'WIN-21GIN19L4E0' holds 170 album(s) on 'downloader2'"
                AssembleCheckedUtc = $n.AddSeconds(-65).ToString('o') })
        }
        $text = $lines -join "`n"
        $text | Should -Match 'idle - everything left is claimed by another pipeline \(checked 1m05s ago\)'
        $text | Should -Match "'WIN-21GIN19L4E0' holds 170 album\(s\) on 'downloader2'"
        $text | Should -Not -Match 'waiting for work'
    }

    It 'with no batch and empty stacks, says so and when it last looked' {
        $now = (Get-Date).ToUniversalTime()
        $lines = InModuleScope PnPipeline -Parameters @{ n = $now } {
            param($n)
            Format-PnWatchView -Now $n -Progress $null -Status ([PSCustomObject]@{
                Enabled = $true; BatchId = $null; Phase = $null
                AssembleOutcome = 'idle'; AssembleKey = 'empty'; AssembleMessage = 'nothing to assemble'
                AssembleCheckedUtc = $n.AddSeconds(-40).ToString('o') })
        }
        ($lines -join "`n") | Should -Match 'idle - nothing to assemble at the source \(checked 40s ago\)'
    }

    It 'with no batch and a failing Assemble, shows the failure' {
        $now = (Get-Date).ToUniversalTime()
        $lines = InModuleScope PnPipeline -Parameters @{ n = $now } {
            param($n)
            Format-PnWatchView -Now $n -Progress $null -Status ([PSCustomObject]@{
                Enabled = $true; BatchId = $null; Phase = $null
                AssembleOutcome = 'transient'; AssembleKey = ''; AssembleMessage = 'no source could be listed: downloader2'
                AssembleCheckedUtc = $n.ToString('o') })
        }
        ($lines -join "`n") | Should -Match 'assemble FAILING \(checked 0s ago\): no source could be listed: downloader2'
    }

    It 'maps the stored phase to what is happening NOW, not what finished' {
        # 'staged' = staging done, Platinum Notes running. This is the line an operator
        # reads to know PN must be in front.
        $lines = InModuleScope PnPipeline {
            Format-PnWatchView -Status ([PSCustomObject]@{
                Enabled = $true; BatchId = 'B1'; Phase = 'staged'; Albums = 10; Tracks = 100 }) `
                -Progress $null -ProcessDone 42 -ProcessTotal 100 -Now (Get-Date)
        }
        $text = $lines -join "`n"
        $text | Should -Match 'process'
        $text | Should -Match '42/100'
        $text | Should -Match 'Platinum Notes'
    }

    It 'warns that Platinum Notes is next while pulling' {
        $lines = InModuleScope PnPipeline {
            Format-PnWatchView -Status ([PSCustomObject]@{
                Enabled = $true; BatchId = 'B1'; Phase = 'assembled'; Albums = 180; Tracks = 1495 }) `
                -Progress ([PSCustomObject]@{
                    BatchId = 'B1'; Phase = 'pull'; Done = 112; Total = 180
                    BytesDone = 8100000000; BytesTotal = 12400000000
                    StartedUtc = (Get-Date).ToUniversalTime().AddSeconds(-350).ToString('o')
                    UpdatedUtc = (Get-Date).ToUniversalTime().ToString('o') }) `
                -Now (Get-Date)
        }
        $text = $lines -join "`n"
        $text | Should -Match '112/180'
        $text | Should -Match 'next'
        $text | Should -Match 'Platinum Notes'
    }

    It 'draws a bar proportional to bytes moved' {
        $lines = InModuleScope PnPipeline {
            Format-PnWatchView -Status ([PSCustomObject]@{
                Enabled = $true; BatchId = 'B1'; Phase = 'assembled'; Albums = 4; Tracks = 40 }) `
                -Progress ([PSCustomObject]@{
                    BatchId = 'B1'; Phase = 'pull'; Done = 1; Total = 4
                    BytesDone = 5000; BytesTotal = 10000
                    StartedUtc = (Get-Date).ToUniversalTime().AddSeconds(-60).ToString('o')
                    UpdatedUtc = (Get-Date).ToUniversalTime().ToString('o') }) `
                -Now (Get-Date)
        }
        $bar = ($lines | Where-Object { $_ -match '\[' }) -join ''
        $bar | Should -Match '\['
        # half done: filled and unfilled segments both present
        $bar | Should -Match '#'
        $bar | Should -Match '-'
    }

    It 'suppresses the ETA early, when the rate is still meaningless' {
        $lines = InModuleScope PnPipeline {
            Format-PnWatchView -Status ([PSCustomObject]@{
                Enabled = $true; BatchId = 'B1'; Phase = 'assembled'; Albums = 4; Tracks = 40 }) `
                -Progress ([PSCustomObject]@{
                    BatchId = 'B1'; Phase = 'pull'; Done = 1; Total = 4
                    BytesDone = 500; BytesTotal = 10000
                    StartedUtc = (Get-Date).ToUniversalTime().AddSeconds(-5).ToString('o')
                    UpdatedUtc = (Get-Date).ToUniversalTime().ToString('o') }) `
                -Now (Get-Date)
        }
        ($lines -join "`n") | Should -Not -Match 'remaining'
    }

    It 'shows an ETA once there is enough elapsed time to mean something' {
        $lines = InModuleScope PnPipeline {
            Format-PnWatchView -Status ([PSCustomObject]@{
                Enabled = $true; BatchId = 'B1'; Phase = 'assembled'; Albums = 4; Tracks = 40 }) `
                -Progress ([PSCustomObject]@{
                    BatchId = 'B1'; Phase = 'pull'; Done = 2; Total = 4
                    BytesDone = 5000; BytesTotal = 10000
                    StartedUtc = (Get-Date).ToUniversalTime().AddSeconds(-60).ToString('o')
                    UpdatedUtc = (Get-Date).ToUniversalTime().ToString('o') }) `
                -Now (Get-Date)
        }
        ($lines -join "`n") | Should -Match 'remaining'
    }

    It 'ignores a progress file left over from a different batch' {
        $lines = InModuleScope PnPipeline {
            Format-PnWatchView -Status ([PSCustomObject]@{
                Enabled = $true; BatchId = 'B2'; Phase = 'assembled'; Albums = 4; Tracks = 40 }) `
                -Progress ([PSCustomObject]@{
                    BatchId = 'B1'; Phase = 'pull'; Done = 3; Total = 4
                    BytesDone = 9000; BytesTotal = 10000
                    StartedUtc = (Get-Date).ToUniversalTime().AddSeconds(-60).ToString('o')
                    UpdatedUtc = (Get-Date).ToUniversalTime().ToString('o') }) `
                -Now (Get-Date)
        }
        ($lines -join "`n") | Should -Not -Match '3/4'
    }

    It 'drops a progress record belonging to a phase that has already finished' {
        # Observed 2026-08-25: mid-process, status led with
        #   pull: no recent progress (2h11m old) - the phase may have moved on.
        # The phase HAS moved on -- the manifest says so -- and speculating about it in
        # front of the live process bar is noise on the one screen that has to be read
        # quickly. Only a record for the phase that is supposedly running now is news.
        $lines = InModuleScope PnPipeline {
            Format-PnWatchView -Status ([PSCustomObject]@{
                Enabled = $true; BatchId = 'B1'; Phase = 'staged'; Albums = 584; Tracks = 2345 }) `
                -Progress ([PSCustomObject]@{
                    BatchId = 'B1'; Phase = 'pull'; Done = 584; Total = 584
                    BytesDone = 100; BytesTotal = 100
                    StartedUtc = (Get-Date).ToUniversalTime().AddMinutes(-180).ToString('o')
                    UpdatedUtc = (Get-Date).ToUniversalTime().AddMinutes(-131).ToString('o') }) `
                -ProcessDone 1556 -ProcessTotal 2345 -Now (Get-Date)
        }
        $text = $lines -join "`n"
        $text | Should -Not -Match 'no recent progress'
        $text | Should -Match '1556/2345'
    }

    It 'says so when progress information is stale rather than showing a frozen bar' {
        $lines = InModuleScope PnPipeline {
            Format-PnWatchView -Status ([PSCustomObject]@{
                Enabled = $true; BatchId = 'B1'; Phase = 'assembled'; Albums = 4; Tracks = 40 }) `
                -Progress ([PSCustomObject]@{
                    BatchId = 'B1'; Phase = 'pull'; Done = 1; Total = 4
                    BytesDone = 100; BytesTotal = 10000
                    StartedUtc = (Get-Date).ToUniversalTime().AddMinutes(-30).ToString('o')
                    UpdatedUtc = (Get-Date).ToUniversalTime().AddMinutes(-10).ToString('o') }) `
                -Now (Get-Date)
        }
        ($lines -join "`n") | Should -Match 'no recent progress|stale'
    }
}

Describe 'Format-PnWatchView -Compact (the one-shot bar in status)' {

    $script:pullProgress = {
        [PSCustomObject]@{
            BatchId = 'B1'; Phase = 'pull'; Done = 112; Total = 180
            BytesDone = 8100000000; BytesTotal = 12400000000
            StartedUtc = (Get-Date).ToUniversalTime().AddSeconds(-350).ToString('o')
            UpdatedUtc = (Get-Date).ToUniversalTime().ToString('o')
        }
    }

    It 'keeps the bar but drops the header, the next-hint and the log tail' {
        $r = InModuleScope PnPipeline {
            $st = [PSCustomObject]@{ Enabled = $true; BatchId = 'B1'; Phase = 'assembled'; Albums = 180; Tracks = 1495 }
            $pr = [PSCustomObject]@{
                BatchId = 'B1'; Phase = 'pull'; Done = 112; Total = 180
                BytesDone = 8100000000; BytesTotal = 12400000000
                StartedUtc = (Get-Date).ToUniversalTime().AddSeconds(-350).ToString('o')
                UpdatedUtc = (Get-Date).ToUniversalTime().ToString('o')
            }
            [PSCustomObject]@{
                Full    = @(Format-PnWatchView -Status $st -Progress $pr -LastLog 'some log line' -Now (Get-Date))
                Compact = @(Format-PnWatchView -Compact -Status $st -Progress $pr -LastLog 'some log line' -Now (Get-Date))
            }
        }
        $ct = $r.Compact -join "`n"
        $ct | Should -Match '112/180'
        $ct | Should -Match '\['
        $ct | Should -Not -Match 'some log line'
        $ct | Should -Not -Match 'next: process'
        $ct | Should -Not -Match 'batch B1'
        @($r.Compact).Count | Should -BeLessThan @($r.Full).Count
    }

    It 'still shouts that Platinum Notes is being driven' {
        # The one thing status must never omit, however compact it is.
        $compact = InModuleScope PnPipeline {
            Format-PnWatchView -Compact -Status ([PSCustomObject]@{
                Enabled = $true; BatchId = 'B1'; Phase = 'staged'; Albums = 180; Tracks = 1495 }) `
                -Progress $null -ProcessDone 1102 -ProcessTotal 1495 -Now (Get-Date)
        }
        ($compact -join "`n") | Should -Match 'Platinum Notes'
        ($compact -join "`n") | Should -Match '1102/1495'
    }

    It 'returns nothing at all when there is no active batch' {
        $compact = InModuleScope PnPipeline {
            Format-PnWatchView -Compact -Status ([PSCustomObject]@{
                Enabled = $true; BatchId = $null; Phase = $null }) -Progress $null -Now (Get-Date)
        }
        @($compact).Count | Should -Be 0 -Because 'status already says there is no batch; do not repeat it'
    }
}
