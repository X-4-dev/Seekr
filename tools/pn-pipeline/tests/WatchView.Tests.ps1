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
