<#
    Spec H: every decision says what happened, what caused it and what happens next, under
    one Event name per mechanism. The helper refuses a decision without its reason.
#>
BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Write-PnDecision' {
    BeforeEach {
        $script:cfg = @{ LogDir = (Join-Path $TestDrive ('l' + [guid]::NewGuid().ToString('n').Substring(0, 6))) }
    }

    It 'writes what; cause: ...; next: ... under its event, with batch and album columns' {
        $rec = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Write-PnDecision -Config $c -Level 'WARN' -Event 'giveup' -Batch 'B1' -Album 'A\B' `
                -What 'gave up on it for this batch' -Cause 'pull failed 3 times: link reset' -Next 'released; not selected before 13:00'
            @(Get-PnDecisionLine -Config $c -Event 'giveup')[0]
        }
        $rec.Level | Should -Be 'WARN'
        $rec.Event | Should -Be 'giveup'
        $rec.Batch | Should -Be 'B1'
        $rec.Album | Should -Be 'A\B'
        $rec.Message | Should -Be 'gave up on it for this batch; cause: pull failed 3 times: link reset; next: released; not selected before 13:00'
    }

    It 'refuses a decision with no <Missing>' -ForEach @(
        @{ Missing = 'cause'; What = 'x'; Cause = '';  Next = 'n' }
        @{ Missing = 'next';  What = 'x'; Cause = 'c'; Next = ' ' }
        @{ Missing = 'what';  What = '';  Cause = 'c'; Next = 'n' }
    ) {
        $c = $script:cfg
        { InModuleScope PnPipeline -Parameters @{ c = $c; w = $What; k = $Cause; n = $Next } {
            param($c, $w, $k, $n) Write-PnDecision -Config $c -Level 'INFO' -Event 'outage' -What $w -Cause $k -Next $n } } |
            Should -Throw "*$Missing*"
    }

    It 'refuses an event outside the spec H list, including the ones the daily summary counts' -ForEach @(
        @{ Event = 'quarantine' }, @{ Event = 'ship' }, @{ Event = 'housekeep' }, @{ Event = 'made-up' }
    ) {
        $c = $script:cfg
        { InModuleScope PnPipeline -Parameters @{ c = $c; e = $Event } {
            param($c, $e) Write-PnDecision -Config $c -Level 'INFO' -Event $e -What 'w' -Cause 'c' -Next 'n' } } |
            Should -Throw '*Event*'
    }

    It 'keeps a multi-line cause on one log line' {
        $msg = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Write-PnDecision -Config $c -Level 'WARN' -Event 'outage' -What 'w' -Cause "Authentication failed.`nServer refused our key" -Next 'n'
            @(Get-PnDecisionLine -Config $c)[0].Message
        }
        $msg | Should -Be 'w; cause: Authentication failed. Server refused our key; next: n'
    }
}
