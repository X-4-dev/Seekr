<#
    "Is it stuck?" -- the one question `status` exists to answer.

    It used to answer it from the age of the newest log line alone, against
    StallTimeoutSeconds. That is right for the phases that log per album, and WRONG for
    the process phase, which by design logs one line when Platinum Notes is handed the
    batch and the next one when PN is finished. Everything in between is silence, for as
    long as PnBatchCeilingHours allows.

    Observed 2026-08-25: a batch 1556 tracks into 2345, visibly mastering, reported

        WARNING: No log activity for 88.2 min ago - past StallTimeoutSeconds (180s).

    -- an alarm on a healthy run, next to a progress bar that showed it was healthy.

    The worker itself never had this problem: Wait-PnOutput measures the output files,
    not the log. This makes the operator's view use the same signal the worker does.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Get-PnLivenessVerdict' {

    Context 'the process phase, which is silent in the log by design' {

        It 'is not stalled while tracks are still coming out of Platinum Notes' {
            $v = InModuleScope PnPipeline {
                Get-PnLivenessVerdict -Activity 'process' `
                    -LastLogAge (New-TimeSpan -Minutes 88) `
                    -LastOutputAge (New-TimeSpan -Seconds 30) `
                    -StallTimeoutSeconds 180
            }
            $v.Stalled | Should -BeFalse
            $v.Note    | Should -Match 'no log line|quiet'
        }

        It 'is stalled when no new track has appeared inside the timeout' {
            $v = InModuleScope PnPipeline {
                Get-PnLivenessVerdict -Activity 'process' `
                    -LastLogAge (New-TimeSpan -Minutes 88) `
                    -LastOutputAge (New-TimeSpan -Minutes 20) `
                    -StallTimeoutSeconds 180
            }
            $v.Stalled | Should -BeTrue
            $v.Reason  | Should -Match 'Platinum Notes'
        }

        It 'falls back to the log while nothing has been produced yet at all' {
            # No outputs means PN may never have started, and the "handed to PN" line is
            # then the only clock there is.
            $v = InModuleScope PnPipeline {
                Get-PnLivenessVerdict -Activity 'process' -LastLogAge (New-TimeSpan -Minutes 10) `
                    -LastOutputAge $null -StallTimeoutSeconds 180
            }
            $v.Stalled | Should -BeTrue
            $v.Reason  | Should -Match 'nothing'
        }

        It 'gives Platinum Notes until the timeout to produce its first track' {
            $v = InModuleScope PnPipeline {
                Get-PnLivenessVerdict -Activity 'process' -LastLogAge (New-TimeSpan -Seconds 30) `
                    -LastOutputAge $null -StallTimeoutSeconds 180
            }
            $v.Stalled | Should -BeFalse
        }
    }

    Context 'the phases that do log per album' {

        It 'is stalled when the log has gone quiet past the timeout' {
            $v = InModuleScope PnPipeline {
                Get-PnLivenessVerdict -Activity 'pull' -LastLogAge (New-TimeSpan -Minutes 10) `
                    -LastOutputAge $null -StallTimeoutSeconds 180
            }
            $v.Stalled | Should -BeTrue
            $v.Reason  | Should -Match 'pull'
        }

        It 'is not stalled while the log is moving' {
            $v = InModuleScope PnPipeline {
                Get-PnLivenessVerdict -Activity 'pull' -LastLogAge (New-TimeSpan -Seconds 30) `
                    -LastOutputAge $null -StallTimeoutSeconds 180
            }
            $v.Stalled | Should -BeFalse
        }

        It 'ignores output files, which say nothing about a transfer phase' {
            # A pull that has gone quiet is stuck whatever is still sitting in PN's
            # output directory from the batch before.
            $v = InModuleScope PnPipeline {
                Get-PnLivenessVerdict -Activity 'ship' -LastLogAge (New-TimeSpan -Minutes 10) `
                    -LastOutputAge (New-TimeSpan -Seconds 2) -StallTimeoutSeconds 180
            }
            $v.Stalled | Should -BeTrue
        }
    }

    It 'says nothing when there is no clock to judge by' {
        $v = InModuleScope PnPipeline {
            Get-PnLivenessVerdict -Activity 'pull' -LastLogAge $null -LastOutputAge $null `
                -StallTimeoutSeconds 180
        }
        $v.Stalled | Should -BeFalse
    }

    It 'phrases the age as a duration, not as an instant' {
        # Format-PnAge appends " ago", which read as "No log activity for 88.2 min ago".
        $v = InModuleScope PnPipeline {
            Get-PnLivenessVerdict -Activity 'pull' -LastLogAge (New-TimeSpan -Minutes 10) `
                -LastOutputAge $null -StallTimeoutSeconds 180
        }
        $v.Reason | Should -Not -Match 'for .* ago'
    }
}
