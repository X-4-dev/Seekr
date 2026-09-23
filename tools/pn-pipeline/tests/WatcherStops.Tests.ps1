<#
    When the watcher's loop is allowed to stop, and when it must not die.

    Two separate defects, both in Start-PnPipeline's `while ($true)`:

    * The loop broke on 'systemic' only. Ship's "retries exhausted" returns 'terminal',
      so a batch that had given up was re-run every PollIntervalSeconds -- re-exhausting,
      re-alerting "Ship gave up for batch X" every five minutes, for ever. Nothing moves
      either way, because Get-PnActiveManifest hands back the same batch on every tick;
      the only difference is whether ntfy is told about it 288 times a day.

    * Only the PHASES were wrapped. Invoke-PnLogPrune, Invoke-PnDailySummaryCheck,
      Get-PnActiveManifest, Invoke-PnAssemblePhase, Send-PnCoalescedAlerts and Write-PnLog
      all ran bare in the loop body, under the $ErrorActionPreference = 'Stop' that
      pn-pipeline.ps1 sets, on a process whose stderr -WindowStyle Hidden discards. Any
      one of them throwing was the same silent death as 2026-08-26, from a different line.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'The watcher loop stops loudly, and only when it should' {
    BeforeEach {
        $script:root    = Join-Path $TestDrive 'pipe'
        $script:cfgPath = Join-Path $TestDrive 'cfg.psd1'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }
        @"
@{
    Root                 = '$script:root'
    DownloadSession      = 'x'
    CompletedPath        = '/completed'
    MusicDownloadPath    = '/music_download'
    PnExePath            = 'C:\nope.exe'
    PnInputDir           = '$(Join-Path $script:root '2process')'
    PnOutputDir          = '$(Join-Path $script:root 'processed')'
    NtfyUrl              = 'http://127.0.0.1:9/x'
    PollIntervalSeconds  = 1
    MaxTransientAttempts = 3
}
"@ | Set-Content -Path $script:cfgPath -Encoding UTF8
    }

    It 'stops on a terminal batch instead of re-alerting it for ever' {
        $calls = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            Mock Invoke-RestMethod { }
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            Set-PnEnabled -Config $c -Enabled $true

            $script:n = 0
            Mock Invoke-PnAssemblePhase {
                $script:n++
                $m = New-PnManifest -BatchId 'B' -Units @() -Now (Get-Date)
                Save-PnManifest -Config $c -Manifest $m
                New-PnPhaseResult -Success $true -Outcome 'ok' -Message 'ok' -Manifest $m
            }
            Mock Invoke-PnBatchCycle {
                [PSCustomObject]@{ Success = $false; Outcome = 'terminal'; Message = 'ship retries exhausted' }
            }

            Start-PnPipeline -ConfigPath $p -TransferKind 'Local' -WorkerKind 'Mock' -MaxTicks 6
            $script:n
        }

        # One tick, then out. Ten ticks would mean it was still spinning on a dead batch.
        $calls | Should -Be 1

        $log = Get-ChildItem (Join-Path $script:root 'logs') -Filter '*.log' | Select-Object -First 1
        $err = @(Get-Content $log.FullName | Where-Object { $_ -match "`tERROR`t" })
        ($err -join "`n") | Should -Match 'ship retries exhausted'
    }

    It 'survives a fault outside the phases and keeps ticking' {
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            Mock Invoke-RestMethod { }
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            Set-PnEnabled -Config $c -Enabled $true

            # Not a phase. This is the top of the tick, before any batch exists -- the
            # region the per-phase catch never covered.
            $script:hits = 0
            Mock Invoke-PnLogPrune { $script:hits++; throw 'the log directory went away' }
            Mock Invoke-PnAssemblePhase {
                New-PnPhaseResult -Success $false -Outcome 'idle' -Message 'nothing to do'
            }

            { Start-PnPipeline -ConfigPath $p -TransferKind 'Local' -WorkerKind 'Mock' -MaxTicks 2 } |
                Should -Not -Throw
            $script:hits
        }

        # It came back for the second tick rather than dying on the first.
        $r | Should -Be 2

        $log = Get-ChildItem (Join-Path $script:root 'logs') -Filter '*.log' | Select-Object -First 1
        $err = @(Get-Content $log.FullName | Where-Object { $_ -match "`tERROR`t" })
        $err.Count | Should -BeGreaterThan 0
        ($err -join "`n") | Should -Match 'the log directory went away'
    }

    It 'gives up on a fault that will not clear, rather than spinning on it' {
        $hits = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            Mock Invoke-RestMethod { }
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            Set-PnEnabled -Config $c -Enabled $true

            $script:hits = 0
            Mock Invoke-PnLogPrune { $script:hits++; throw 'permanently broken' }
            Mock Invoke-PnAssemblePhase {
                New-PnPhaseResult -Success $false -Outcome 'idle' -Message 'nothing to do'
            }

            Start-PnPipeline -ConfigPath $p -TransferKind 'Local' -WorkerKind 'Mock' -MaxTicks 50
            $script:hits
        }

        # MaxTransientAttempts is 3 in this config: three tries, then out. Fifty would
        # mean the backstop had turned a silent death into a silent infinite loop.
        $hits | Should -Be 3
    }
}
