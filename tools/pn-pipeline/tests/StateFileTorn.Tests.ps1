<#
    The state files whose CONTENT is read, and what a torn one does.

    manifest.json and progress.json were moved to Write-PnFileAtomic on 2026-08-25 because
    a reader in another process could catch a half-written file. Two files that are read
    back were left behind on plain Set-Content, and one of them is fatal:

      state\last-summary   Invoke-PnDailySummaryCheck does
                           `(Get-Content -Raw).Trim()`. Get-Content -Raw returns $null for
                           a ZERO-LENGTH file, and calling .Trim() on it throws
                           "You cannot call a method on a null-valued expression."
                           That runs at the top of EVERY tick, before anything else, and
                           outside the per-phase catch -- so an empty stamp is a watcher
                           that dies instantly on every start, for ever, in silence.

      state\attempts-*.psd1  read through Import-PowerShellDataFile inside a try/catch, so
                           a torn one is not fatal -- it silently reports zero attempts
                           and resets a retry budget that was counting up to a quarantine.

    Neither file is large enough to make a torn write likely. Neither was manifest.json.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'A torn state file does not kill the watcher' {
    BeforeEach {
        $script:root = Join-Path $TestDrive 'pipe'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }
        $script:cfg = @{
            Root               = $script:root
            StateDir           = (Join-Path $script:root 'state')
            LogDir             = (Join-Path $script:root 'logs')
            SummaryTime        = '08:00'
            NtfyUrl            = 'http://127.0.0.1:9/x'
            NtfyTimeoutSeconds = 10
        }
        foreach ($k in @('StateDir','LogDir')) {
            New-Item -ItemType Directory -Path $script:cfg[$k] -Force | Out-Null
        }
    }

    It 'survives a zero-length last-summary stamp and still sends the summary' {
        $sent = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $script:calls = 0
            Mock Send-PnDailySummary { $script:calls++ }

            # Exactly what a write interrupted between truncate and content leaves.
            Set-Content -LiteralPath (Join-Path $c.StateDir 'last-summary') -Value '' -NoNewline

            Invoke-PnDailySummaryCheck -Config $c -Now ([datetime]'2026-08-26 09:00')
            $script:calls
        }

        # Empty is not today's date, so the summary is still due and must go out.
        $sent | Should -Be 1
        # And the stamp is rewritten, so it does not go out twice.
        (Get-Content (Join-Path $script:cfg.StateDir 'last-summary') -Raw).Trim() | Should -Be '2026-08-26'
    }

    It 'does not send twice on the same day once the stamp is written' {
        $sent = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $script:calls = 0
            Mock Send-PnDailySummary { $script:calls++ }
            Invoke-PnDailySummaryCheck -Config $c -Now ([datetime]'2026-08-26 09:00')
            Invoke-PnDailySummaryCheck -Config $c -Now ([datetime]'2026-08-26 09:05')
            $script:calls
        }
        $sent | Should -Be 1
    }

    It 'defers the summary rather than dying, or lying, when its log is locked' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $script:calls = 0
            $script:last  = $null
            Mock Send-PnDailySummary { $script:calls++; $script:last = $Batches }

            $logFile = [System.IO.Path]::Combine($c.LogDir, 'pipeline-2026-08-26.log')
            Set-Content -LiteralPath $logFile -Value "x`tINFO`thousekeep`tb`t`tretired" -Encoding UTF8

            # `watch` and `status` both tail this file, and a holder that shares nothing is
            # ordinary on Windows. Nothing can read it while that handle is open -- so the
            # only question is what the watcher does about it. Dying is one answer. Sending
            # a summary counted from zero lines is a worse one: "0 batches" is indis-
            # tinguishable from a quiet day, and the stamp would make it the day's final
            # word. Defer, and let the next tick send a true one.
            $fs = [System.IO.File]::Open($logFile, 'Open', 'Read', 'None')
            try { Invoke-PnDailySummaryCheck -Config $c -Now ([datetime]'2026-08-26 09:00') }
            finally { $fs.Dispose() }

            $duringLock = $script:calls
            $stamped    = Test-Path -LiteralPath ([System.IO.Path]::Combine($c.StateDir, 'last-summary'))

            Invoke-PnDailySummaryCheck -Config $c -Now ([datetime]'2026-08-26 09:05')

            [PSCustomObject]@{
                DuringLock = $duringLock; Stamped = $stamped
                AfterLock  = $script:calls; Batches = $script:last
            }
        }

        $r.DuringLock | Should -Be 0      # did not throw, and did not lie
        $r.Stamped    | Should -BeFalse   # the day is not spent
        $r.AfterLock  | Should -Be 1      # and it goes out once the handle closes
        $r.Batches    | Should -Be 1      # with the real count, not zero
    }

    It 'round-trips an attempt table through the atomic writer' {
        $n = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Add-PnAttempt -Config $c -Key 'Artist\Album' -Phase 'ship' | Out-Null
            Add-PnAttempt -Config $c -Key 'Artist\Album' -Phase 'ship' | Out-Null
            Get-PnAttempt -Config $c -Key 'Artist\Album' -Phase 'ship'
        }
        $n | Should -Be 2
        # No writer's temp file left lying next to it.
        @(Get-ChildItem $script:cfg.StateDir -Filter '*.tmp').Count | Should -Be 0
    }
}
