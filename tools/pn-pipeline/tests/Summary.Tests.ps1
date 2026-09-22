BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Invoke-PnDailySummaryCheck' {
    BeforeEach {
        $script:cfg = @{
            StateDir    = (Join-Path $TestDrive 'state')
            LogDir      = (Join-Path $TestDrive 'logs')
            SummaryTime = '08:00'
            NtfyUrl     = 'http://127.0.0.1:9/x'
        }
        # Each case needs a fresh stamp file and log: TestDrive is per-Describe.
        foreach ($d in @($script:cfg.StateDir, $script:cfg.LogDir)) {
            if (Test-Path $d) { Remove-Item $d -Recurse -Force }
            New-Item -ItemType Directory -Path $d -Force | Out-Null
        }
    }

    It 'does not send before the configured time' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            Invoke-PnDailySummaryCheck -Config $c -Now ([datetime]'2026-01-01T07:00:00')
            Should -Invoke Invoke-RestMethod -Times 0
        }
    }

    It 'sends once at or after the configured time' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            Invoke-PnDailySummaryCheck -Config $c -Now ([datetime]'2026-01-01T08:30:00')
            Invoke-PnDailySummaryCheck -Config $c -Now ([datetime]'2026-01-01T09:00:00')
            Should -Invoke Invoke-RestMethod -Times 1
        }
    }

    It 'sends again the following day' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            Invoke-PnDailySummaryCheck -Config $c -Now ([datetime]'2026-01-01T08:30:00')
            Invoke-PnDailySummaryCheck -Config $c -Now ([datetime]'2026-01-02T08:30:00')
            Should -Invoke Invoke-RestMethod -Times 2
        }
    }

    It 'counts batches, shipped albums and quarantines from the day log' {
        $log = Join-Path $script:cfg.LogDir ("pipeline-{0}.log" -f (Get-Date).ToString('yyyy-MM-dd'))
        # A REAL batch writes a ship ROLLUP line with an empty album field before the
        # per-album ones. Leaving it out of this fixture is what let the summary
        # over-count albums by one per batch go unnoticed.
        @(
            "t`tINFO`tship`tB1`t`t2 album(s), 0.2MB in 0.1s = 2 MB/s",
            "t`tINFO`tship`tB1`tA\One`tshipped 0.1GB",
            "t`tINFO`tship`tB1`tA\Two`tshipped 0.1GB",
            "t`tERROR`tquarantine`tB1`tA\Three`tshort",
            "t`tINFO`thousekeep`tB1`t`tbatch retired"
        ) | Set-Content -LiteralPath $log -Encoding UTF8

        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $script:body = $null
            Mock Invoke-RestMethod { $script:body = $Body }
            Invoke-PnDailySummaryCheck -Config $c -Now (Get-Date).Date.AddHours(9)
            $script:body | Should -Match 'Albums shipped: 2'
            $script:body | Should -Match 'Quarantined: 1'
            $script:body | Should -Match 'Batches: 1'
            $script:body | Should -Match 'GB moved: 0\.2'
        }
    }
}
