<#
    WHY a box is idle, said once per reason.

    Idle over empty stacks and idle because another pipeline claimed everything are different
    facts, and they used to read identically: "nothing to assemble". MEASURED 2026-09-17, X-4
    said exactly that while WIN-21GIN19L4E0 held all 412 albums on both stacks. The watcher also
    logged idle only when it ENTERED idle, so X-4 -- idle before the claim -- never said anything
    again.

    The Assemble side is in TwoPipeline.Tests.ps1 (c2-c4), against real claims on the Local
    seam. This file holds the summary wording and the watcher's once-per-reason logging.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Get-PnOtherClaimSummary' {

    It 'names each pipeline once, with its albums per stack, summing its batches' {
        $s = InModuleScope PnPipeline {
            $ctx = [PSCustomObject]@{ Others = @{
                s2 = @([PSCustomObject]@{ Pipeline = 'P1'; Batch = 'b1'; Slots = 3 })
                s1 = @([PSCustomObject]@{ Pipeline = 'P1'; Batch = 'b1'; Slots = 2 },
                       [PSCustomObject]@{ Pipeline = 'P1'; Batch = 'b2'; Slots = 1 },
                       [PSCustomObject]@{ Pipeline = 'P2'; Batch = 'b9'; Slots = 5 })
            } }
            Get-PnOtherClaimSummary -Context $ctx
        }
        $s.Text | Should -Be "'P1' holds 3 album(s) on 's1', 3 on 's2'; 'P2' holds 5 album(s) on 's1'"
        $s.Key  | Should -Be 'P1,P2'
    }

    It 'keeps the key when only the counts change' {
        $k = InModuleScope PnPipeline {
            foreach ($n in 170, 9) {
                (Get-PnOtherClaimSummary -Context ([PSCustomObject]@{ Others = @{
                    downloader2 = @([PSCustomObject]@{ Pipeline = 'WIN-21GIN19L4E0'; Batch = 'x'; Slots = $n }) } })).Key
            }
        }
        @($k | Sort-Object -Unique) | Should -Be @('WIN-21GIN19L4E0')
    }

    It 'is empty with no other claims, an empty map, or a context built before the field existed' {
        $r = InModuleScope PnPipeline {
            @((Get-PnOtherClaimSummary -Context ([PSCustomObject]@{ Others = @{ s1 = @() } })).Text,
              (Get-PnOtherClaimSummary -Context ([PSCustomObject]@{ Held = @{} })).Text,
              (Get-PnOtherClaimSummary -Context $null).Text)
        }
        @($r | Where-Object { $_ -ne '' }).Count | Should -Be 0
    }
}

Describe 'The watcher logs idle once per reason' {

    BeforeAll {
        function New-IdleConfig {
            $id   = [guid]::NewGuid().ToString('n').Substring(0, 8)
            $root = Join-Path $TestDrive "i$id"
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

        # Runs the real watcher loop; each tick's Assemble returns the next of -Results.
        function Invoke-IdleWatcher {
            param([string]$ConfigPath, [object[]]$Results)
            InModuleScope PnPipeline -Parameters @{ p = $ConfigPath; r = $Results } {
                param($p, $r)
                Mock Invoke-RestMethod { }
                $c = Get-PnConfig -Path $p
                Initialize-PnDirectories -Config $c
                Set-PnEnabled -Config $c -Enabled $true
                $script:idleResults = @($r); $script:idleTick = 0
                Mock Invoke-PnAssemblePhase {
                    $x = $script:idleResults[$script:idleTick]; $script:idleTick++
                    New-PnPhaseResult -Success $false -Outcome 'idle' -Key $x.Key -Message $x.Message
                }
                Start-PnPipeline -ConfigPath $p -TransferKind 'Local' -WorkerKind 'Mock' -MaxTicks $r.Count
                $dir = $c.LogDir
                [PSCustomObject]@{
                    Lines = @(Get-ChildItem -LiteralPath $dir -Filter 'pipeline-*.log' | ForEach-Object { Get-Content -LiteralPath $_.FullName } |
                              ForEach-Object { ($_ -split "`t")[5] } | Where-Object { $_ -like 'nothing to assemble*' })
                    State = (Read-PnAssembleState -Config $c)
                }
            }
        }
    }

    It 'says empty once, and says it again when the reason changes' {
        $cfg = New-IdleConfig
        $claimed = "nothing to assemble that another pipeline has not claimed: 'WIN-21GIN19L4E0' holds {0} album(s) on 'downloader2'"
        $r = Invoke-IdleWatcher -ConfigPath $cfg.Path -Results @(
            [PSCustomObject]@{ Key = 'empty'; Message = 'nothing to assemble' }
            [PSCustomObject]@{ Key = 'empty'; Message = 'nothing to assemble' }
            [PSCustomObject]@{ Key = 'claimed:WIN-21GIN19L4E0'; Message = ($claimed -f 170) }
            [PSCustomObject]@{ Key = 'empty'; Message = 'nothing to assemble' }
            [PSCustomObject]@{ Key = 'empty'; Message = 'nothing to assemble' }
        )
        $r.Lines | Should -Be @('nothing to assemble', ($claimed -f 170), 'nothing to assemble')
    }

    It 'logs the claimed count on EVERY check, so the log counts the other pipeline down' {
        # Operator's request 2026-09-17: the idle box's log is where the other box's Pull is
        # watched, so each check writes the current figures -- flat ones too. The figures are
        # claimed-and-unpulled albums: they reach zero when that box's Pull ends, not its batch.
        $cfg = New-IdleConfig
        $claimed = "nothing to assemble that another pipeline has not claimed: 'WIN-21GIN19L4E0' holds {0} album(s) on 'downloader2'"
        $r = Invoke-IdleWatcher -ConfigPath $cfg.Path -Results @(
            [PSCustomObject]@{ Key = 'claimed:WIN-21GIN19L4E0'; Message = ($claimed -f 170) }
            [PSCustomObject]@{ Key = 'claimed:WIN-21GIN19L4E0'; Message = ($claimed -f 120) }
            [PSCustomObject]@{ Key = 'claimed:WIN-21GIN19L4E0'; Message = ($claimed -f 120) }
            [PSCustomObject]@{ Key = 'claimed:WIN-21GIN19L4E0'; Message = ($claimed -f 9) }
        )
        $r.Lines | Should -Be @(($claimed -f 170), ($claimed -f 120), ($claimed -f 120), ($claimed -f 9))
    }

    It 'records EVERY tick''s outcome for status and watch, including the ones it does not log' {
        # Empty is logged once; the views still need the time of the latest check.
        $cfg = New-IdleConfig
        $r = Invoke-IdleWatcher -ConfigPath $cfg.Path -Results @(
            [PSCustomObject]@{ Key = 'empty'; Message = 'nothing to assemble' }
            [PSCustomObject]@{ Key = 'empty'; Message = 'nothing to assemble (second)' }
        )
        $r.Lines         | Should -Be @('nothing to assemble')
        $r.State.Outcome | Should -Be 'idle'
        $r.State.Message | Should -Be 'nothing to assemble (second)'
    }
}
