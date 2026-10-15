<#
    Phase D: every status verdict, in-process.

    §4d measured the cost of the old arrangement. Three of ~12 outcomes were covered --
    STUCK, STOPPING, and STOPPED-budget-spent -- by spawning a child `powershell.exe -File`
    against a decoy watcher process, at ~2.23s per test. The other nine were uncovered
    BECAUSE covering them there was too expensive:

        STOPPED (both no-watcher forms), IDLE (disabled), WORKING + liveness,
        NO ACTIVITY, IDLE - claimed, IDLE - nothing to assemble, FAILING and the
        $logNewer precedence, and ENABLED, no batch yet.

    All twelve are here, at ~0.12s. The CLI end-to-end tests are DELIBERATELY KEPT (§9):
    they are the only proof the script wires up under `powershell.exe -File`, which this
    file cannot show.

    THE PROSE IS THE CONTRACT. §5 lists the three stops and their names among the things
    that must survive any change, an operator read `-NoWait` as "force stop" on 2026-08-26,
    and DrainMode.Tests.ps1 matches this text as prose. These assertions are on exact
    strings for that reason, not out of pedantry.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    # A status object with sane defaults; each test overrides only what it is about.
    function New-PnStatus {
        param([hashtable]$With = @{})
        $s = @{
            Enabled = $true; Draining = $false; DrainMode = 'batch'
            BatchId = $null; Phase = $null; Albums = 0; Tracks = 0; Quarantined = 0
            BudgetActive = $false; BudgetRemaining = 0; BudgetAllotted = 0
            AssembleOutcome = ''; AssembleKey = ''; AssembleMessage = ''; AssembleCheckedUtc = ''
        }
        foreach ($k in $With.Keys) { $s[$k] = $With[$k] }
        return [PSCustomObject]$s
    }

    function Get-Verdict {
        param([hashtable]$Case = @{})
        InModuleScope PnPipeline -Parameters @{ a = $Case } {
            param($a)
            $p = @{ Now = [datetime]'2026-09-22T12:00:00Z' }
            foreach ($k in $a.Keys) { $p[$k] = $a[$k] }
            @(Get-PnStatusVerdict @p)
        }
    }
}

Describe 'The headline verdict, all twelve outcomes' {
    It 'STOPPED - no watcher, enabled' {
        $v = Get-Verdict -Case @{ Status = (New-PnStatus); WatcherCount = 0 }
        @($v).Count | Should -Be 1
        $v[0].Kind | Should -Be 'STOPPED'
        $v[0].Message | Should -Be '  STOPPED - enabled but no watcher. Run: .\pn-control.ps1 start'
    }

    It 'STOPPED - no watcher, disabled' {
        $v = Get-Verdict -Case @{ Status = (New-PnStatus @{ Enabled = $false }); WatcherCount = 0 }
        $v[0].Kind | Should -Be 'STOPPED'
        $v[0].Message | Should -Be '  STOPPED - disabled and no watcher.'
    }

    It 'STOPPED - batch budget spent takes precedence over "no watcher"' {
        # Ordering matters: a box that stopped because it was TOLD to must not read as one
        # somebody forgot to start.
        $v = Get-Verdict -Case @{
            Status = (New-PnStatus @{ BudgetActive = $true; BudgetRemaining = 0; BudgetAllotted = 5 })
            WatcherCount = 0 }
        $v[0].Kind | Should -Be 'STOPPED'
        $v[0].Message | Should -Match 'batch budget spent'
        $v[0].Message | Should -Not -Match 'no watcher'
    }

    It 'STOPPING - budget spent while the watcher is still up' {
        $v = Get-Verdict -Case @{
            Status = (New-PnStatus @{ BudgetActive = $true; BudgetRemaining = 0 })
            WatcherCount = 1 }
        $v[0].Kind | Should -Be 'STOPPING'
        $v[0].Message | Should -Be '  STOPPING - batch budget spent; the watcher exits on its next tick'
    }

    It 'IDLE - watcher up but disabled' {
        $v = Get-Verdict -Case @{ Status = (New-PnStatus @{ Enabled = $false }); WatcherCount = 1 }
        $v[0].Kind | Should -Be 'IDLE'
        $v[0].Message | Should -Be '  IDLE - watcher up but disabled; it is sleeping and doing nothing.'
    }

    It 'WORKING - names the ACTIVITY, not just the completed phase' {
        # 'staged' alone reads as "PN is finished" at the moment PN is being driven.
        $v = Get-Verdict -Case @{
            Status = (New-PnStatus @{ BatchId = '2026-09-22T0900'; Phase = 'staged' })
            WatcherCount = 1; Activity = 'process' }
        $v[0].Kind | Should -Be 'WORKING'
        $v[0].Message | Should -Be "  WORKING - batch 2026-09-22T0900 at phase 'staged' (process running)."
    }

    It 'ENABLED, no batch yet - the fallback when nothing else applies' {
        $v = Get-Verdict -Case @{ Status = (New-PnStatus); WatcherCount = 1; PollIntervalSeconds = 300 }
        $v[0].Kind | Should -Be 'ENABLED'
        $v[0].Message | Should -Be '  ENABLED, no batch yet - next tick within 300s.'
    }
}

Describe 'A pending stop is stated IN ADDITION, not instead' {
    It 'STUCK - disabled with a stop pending never exits, and does not say STOPPING' {
        # THE interaction this whole script exists for. DrainMode.Tests.ps1 asserts exactly
        # this pair end-to-end; here it is as a unit.
        $v = Get-Verdict -Case @{
            Status = (New-PnStatus @{ Enabled = $false; Draining = $true; DrainMode = 'batch' })
            WatcherCount = 1 }
        $v[0].Kind | Should -Be 'STUCK'
        $v[0].Message | Should -Match 'STUCK - a batch stop is pending'
        $v[0].Message | Should -Match 'the watcher never reaches the stop check and will not exit'
        ($v | ForEach-Object { $_.Message }) -join ' ' | Should -Not -Match 'STOPPING'
    }

    It 'STUCK does NOT offer re-enabling, because enable CLEARS the stop' {
        $v = Get-Verdict -Case @{
            Status = (New-PnStatus @{ Enabled = $false; Draining = $true })
            WatcherCount = 1 }
        $v[0].Detail[0] | Should -Match 'stop -Now'
        $v[0].Detail[0] | Should -Match 'start \(which CLEARS the stop\), then stop again'
    }

    It 'STUCK is followed by the IDLE verdict, so the line still says what it is doing' {
        $v = Get-Verdict -Case @{
            Status = (New-PnStatus @{ Enabled = $false; Draining = $true })
            WatcherCount = 1 }
        @($v).Count | Should -Be 2 -Because 'an extra line rather than a branch'
        $v[1].Kind | Should -Be 'IDLE'
    }

    It 'STOPPING - a batch stop names the end of the batch, and offers -Phase as sooner' {
        $v = Get-Verdict -Case @{
            Status = (New-PnStatus @{ Draining = $true; DrainMode = 'batch'; BatchId = 'B1'; Phase = 'staged' })
            WatcherCount = 1; Activity = 'process' }
        $v[0].Kind | Should -Be 'STOPPING'
        $v[0].Message | Should -Be '  STOPPING - a batch stop is pending; the watcher exits at the end of the batch in flight.'
        $v[0].Detail[0] | Should -Match 'stop -Phase \(end of this phase\)'
    }

    It 'STOPPING - a PHASE stop names the phase return, and does not offer -Phase' {
        $v = Get-Verdict -Case @{
            Status = (New-PnStatus @{ Draining = $true; DrainMode = 'phase'; BatchId = 'B1'; Phase = 'staged' })
            WatcherCount = 1; Activity = 'process' }
        $v[0].Message | Should -Be '  STOPPING - a phase stop is pending; the watcher exits when the current phase returns.'
        $v[0].Detail[0] | Should -Be '    Sooner:  stop -Now (at once)   Cancel:  start'
    }

    It 'no stop line at all when nothing is draining' {
        $v = Get-Verdict -Case @{ Status = (New-PnStatus); WatcherCount = 1 }
        @($v | Where-Object { $_.Kind -in @('STUCK','STOPPING') }).Count | Should -Be 0
    }

    It 'no stop line when a stop is pending but NO watcher is running' {
        # Nothing is on its way out, so saying so would be false.
        $v = Get-Verdict -Case @{ Status = (New-PnStatus @{ Draining = $true }); WatcherCount = 0 }
        $v[0].Kind | Should -Be 'STOPPED'
    }
}

Describe 'The idle branch, and the $logNewer precedence §4d names' {
    BeforeAll {
        # An Assemble recorded $MinutesAgo before "now" (12:00Z in every case below).
        $script:idleStatus = {
            param([string]$Outcome, [string]$Key, [string]$Message, [int]$MinutesAgo = 10)
            New-PnStatus @{
                AssembleOutcome    = $Outcome
                AssembleKey        = $Key
                AssembleMessage    = $Message
                AssembleCheckedUtc = ([datetime]'2026-09-22T12:00:00Z').AddMinutes(-$MinutesAgo).ToString('o')
            }
        }
    }

    It 'IDLE - claimed names the other pipeline holding the work' {
        $s = & $script:idleStatus 'idle' 'claimed:x' 'another pipeline has not claimed: pnB'
        $v = Get-Verdict -Case @{ Status = $s; WatcherCount = 1; UpFor = [timespan]::FromMinutes(1) }
        $v[0].Kind | Should -Be 'IDLE'
        $v[0].Message | Should -Match 'everything left is claimed by another pipeline'
        $v[0].Detail[0] | Should -Match 'pnB'
    }

    It 'IDLE - nothing to assemble' {
        $s = & $script:idleStatus 'idle' '' 'nothing'
        $v = Get-Verdict -Case @{ Status = $s; WatcherCount = 1; UpFor = [timespan]::FromMinutes(1) }
        $v[0].Kind | Should -Be 'IDLE'
        $v[0].Message | Should -Match 'nothing to assemble at the source \(checked .* ago\)\. Waiting\.'
    }

    It 'FAILING - a failing Assemble says it is retrying, not resting' {
        $s = & $script:idleStatus 'error' '' 'source stack1 refused the listing'
        $v = Get-Verdict -Case @{ Status = $s; WatcherCount = 1; UpFor = [timespan]::FromMinutes(1) }
        $v[0].Kind | Should -Be 'FAILING'
        $v[0].Message | Should -Match 'the last Assemble'
        $v[0].Detail[0] | Should -Match 'It is retrying, not resting'
    }

    It 'a WARN logged AFTER the Assemble check WINS -- the $logNewer rule' {
        # The Assemble said "idle" ten minutes ago; something went wrong one minute ago.
        # Reporting the stale idle here is how a broken pipeline reads as a resting one.
        $s = & $script:idleStatus 'idle' '' 'nothing'
        $v = Get-Verdict -Case @{
            Status = $s; WatcherCount = 1; UpFor = [timespan]::FromMinutes(30)
            LastLogAge = [timespan]::FromMinutes(1); LastLevel = 'ERROR'
            LastEvent = 'pull'; LastMessage = 'stack1 unreachable' }
        $v[0].Kind | Should -Be 'FAILING'
        $v[0].Message | Should -Be '  FAILING - newest log line is ERROR (pull): stack1 unreachable'
    }

    It 'but a WARN OLDER than the Assemble check does NOT win' {
        # The mirror case, and the one that proves the rule is about ORDER and not merely
        # about a WARN existing.
        #
        # The Assemble is the RECENT fact here (1 min) and the ERROR the old one (5 min).
        # Note the log age must also stay inside the NO ACTIVITY grace of two poll
        # intervals, or that branch wins first and the test proves nothing about $logNewer
        # -- which is exactly what the first draft of this test did.
        $s = & $script:idleStatus 'idle' '' 'nothing' 1
        $v = Get-Verdict -Case @{
            Status = $s; WatcherCount = 1; UpFor = [timespan]::FromMinutes(30)
            LastLogAge = [timespan]::FromMinutes(5); LastLevel = 'ERROR'
            LastEvent = 'pull'; LastMessage = 'stack1 unreachable'; PollIntervalSeconds = 300 }
        $v[0].Kind | Should -Be 'IDLE' -Because 'the Assemble outcome is the newer fact'
    }

    It 'an INFO log line never wins, however new' {
        $s = & $script:idleStatus 'idle' '' 'nothing'
        $v = Get-Verdict -Case @{
            Status = $s; WatcherCount = 1; UpFor = [timespan]::FromMinutes(30)
            LastLogAge = [timespan]::FromSeconds(5); LastLevel = 'INFO'
            LastEvent = 'assemble'; LastMessage = 'enumerating' }
        $v[0].Kind | Should -Be 'IDLE' -Because 'enumerating is what the log says on almost every look'
    }

    It 'NO ACTIVITY - up for two poll intervals with no batch and no log line' {
        $v = Get-Verdict -Case @{
            Status = (New-PnStatus); WatcherCount = 1
            UpFor = [timespan]::FromMinutes(30); LastLogAge = $null; PollIntervalSeconds = 300 }
        $v[0].Kind | Should -Be 'NO ACTIVITY'
        $v[0].Message | Should -Match 'watcher has been up .* with no batch and no log line'
        $v[0].Detail[0] | Should -Match 'in over 600s \(two poll intervals\)'
    }

    It 'NOT "no activity" while still inside the grace window' {
        $v = Get-Verdict -Case @{
            Status = (New-PnStatus); WatcherCount = 1
            UpFor = [timespan]::FromSeconds(30); LastLogAge = $null; PollIntervalSeconds = 300 }
        $v[0].Kind | Should -Be 'ENABLED' -Because 'a watcher that just started has not failed yet'
    }

    It 'the pre-2.37.0 fallback: no recorded Assemble, so the log is all there is' {
        $v = Get-Verdict -Case @{
            Status = (New-PnStatus); WatcherCount = 1; UpFor = [timespan]::FromMinutes(1)
            LastLogAge = [timespan]::FromMinutes(2); LastLevel = 'INFO'
            LastEvent = 'assemble'; LastMessage = 'nothing to assemble at the source' }
        $v[0].Kind | Should -Be 'IDLE'
        $v[0].Message | Should -Match 'nothing to assemble at the source as of'
    }
}

Describe 'WORKING composes the liveness leaf' {
    It 'adds a STALLED warning when the process phase has gone quiet' {
        $v = Get-Verdict -Case @{
            Status = (New-PnStatus @{ BatchId = 'B1'; Phase = 'staged' })
            WatcherCount = 1; Activity = 'process'
            LastOutputAge = [timespan]::FromMinutes(90); StallTimeoutSeconds = 600 }
        $v[0].Kind | Should -Be 'WORKING'
        @($v).Count | Should -BeGreaterThan 1
        $v[1].Kind | Should -Be 'STALLED'
        $v[1].Severity | Should -Be 'warn'
    }

    It 'stays quiet when Platinum Notes is producing output' {
        $v = Get-Verdict -Case @{
            Status = (New-PnStatus @{ BatchId = 'B1'; Phase = 'staged' })
            WatcherCount = 1; Activity = 'process'
            LastOutputAge = [timespan]::FromSeconds(5); StallTimeoutSeconds = 600 }
        @($v | Where-Object { $_.Kind -eq 'STALLED' }).Count | Should -Be 0
    }
}

Describe 'Severity drives the renderer, and nothing else does' {
    It 'every verdict carries a severity the CLI switch understands' {
        # The renderer is a three-arm switch; a new severity would fall through to
        # Write-Host and silently lose a warning's visibility.
        $cases = @(
            @{ Status = (New-PnStatus); WatcherCount = 0 }
            @{ Status = (New-PnStatus @{ Enabled = $false; Draining = $true }); WatcherCount = 1 }
            @{ Status = (New-PnStatus @{ BatchId = 'B1'; Phase = 'staged' }); WatcherCount = 1; Activity = 'process' }
            @{ Status = (New-PnStatus); WatcherCount = 1; UpFor = [timespan]::FromMinutes(30) }
        )
        foreach ($c in $cases) {
            foreach ($v in (Get-Verdict -Case $c)) {
                $v.Severity | Should -BeIn @('info','warn','note')
                $v.Message  | Should -Not -BeNullOrEmpty
            }
        }
    }
}

Describe 'the HELD verdict (2.53.0)' {
    It 'says a safety stop holds the pipeline, before the headline, as a warning' {
        $v = InModuleScope PnPipeline {
            $st = [PSCustomObject]@{
                Enabled = $true; Draining = $false; DrainMode = 'batch'; BatchId = 'B1'; Phase = 'staged'
                Albums = 1; Tracks = 1; Quarantined = 0; BudgetActive = $false; BudgetRemaining = 0; BudgetAllotted = 0
                AssembleOutcome = ''; AssembleKey = ''; AssembleMessage = ''; AssembleCheckedUtc = ''
                SafetyKey = 'brake:C:'; SafetySince = '2026-10-14T10:00:00.0000000Z'; SafetyMessage = 'C: is low'
            }
            @(Get-PnStatusVerdict -Status $st -WatcherCount 0 -Now (Get-Date))
        }
        $v[0].Kind     | Should -Be 'HELD'
        $v[0].Severity | Should -Be 'warn'
        $v[0].Message  | Should -Match "HELD - safety stop 'brake:C:' since .*: C: is low"
    }
}
