<#
    The hourly Assemble sweep of this pipeline's ship temporaries (claims spec 6.3).

    It is the ONLY cleanup an abandoned batch ever gets -- Ship's own cleanup runs only at the
    end of a Ship pass -- and until this file nothing tested it at all: not that it runs, not
    that it runs at most hourly (it opens a destination session, and Assemble runs every poll
    while the fleet is idle), not what it is called with, and not that its failure stays a
    WARN instead of failing Assemble.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
    . "$PSScriptRoot\ClaimTestHelpers.ps1"

    function New-SweepFleetConfig {
        param([string]$Root)
        $cfg = @{
            Root = $Root
            BatchesDir = (Join-Path $Root 'batches'); FailedDir = (Join-Path $Root 'failed')
            StateDir = (Join-Path $Root 'state'); LogDir = (Join-Path $Root 'logs')
            PnInputDir = (Join-Path $Root 'in'); PnOutputDir = (Join-Path $Root 'out')
            NtfyUrl = ''; BatchTargetTracks = 500; BatchMaxGB = 60; DiskMarginGB = 0
            MaxTransientAttempts = 3; CleanEmptySourceDirs = $true; MaxAlbumDisambiguation = 20
            PipelineName = 'pnA'; ClaimReleaseMinutes = 30; PullChunkGB = 10; StackFailedRetentionDays = 7
        }
        $stack = Join-Path $Root 'stack1'
        $cfg['Sources'] = @(@{ Name = 'stack1'; CompletedPath = $stack; LocalCompletedRoot = $stack })
        $dest = Join-Path $Root 'dest'
        $cfg['Destination'] = @{ MusicDownloadPath = $dest; LocalMusicDownloadRoot = $dest }
        foreach ($d in @($cfg.BatchesDir, $cfg.FailedDir, $cfg.StateDir, $cfg.LogDir, $cfg.PnInputDir, $cfg.PnOutputDir, $stack, $dest)) {
            New-Item -ItemType Directory -Path $d -Force | Out-Null
        }
        return $cfg
    }

    # -FakeDest replaces only the set's Destination(), which nothing else in Assemble calls.
    function Invoke-SweepAssemble {
        param([hashtable]$Config, [object]$FakeDest)
        InModuleScope PnPipeline -Parameters @{ c = $Config; fd = $FakeDest } {
            param($c, $fd)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            if ($null -ne $fd) {
                $set | Add-Member -MemberType NoteProperty -Name FakeDest -Value $fd
                $set | Add-Member -MemberType ScriptMethod -Name Destination -Value { return $this.FakeDest } -Force
            }
            try { Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date) } finally { $set.Dispose() }
        }
    }

    function New-RecordingDest {
        param([switch]$Throw)
        $d = [PSCustomObject]@{ Calls = (New-Object System.Collections.ArrayList); Throw = [bool]$Throw }
        $d | Add-Member ScriptMethod SweepShipTemps {
            param([string]$PipelineName, [string]$Token)
            [void]$this.Calls.Add([PSCustomObject]@{ Name = $PipelineName; Token = $Token })
            if ($this.Throw) { throw 'destination unreachable' }
            return 0
        }
        return $d
    }

    function Get-SweepLog {
        param([hashtable]$Config)
        $p = Join-Path $Config.LogDir "pipeline-$(Get-Date -f yyyy-MM-dd).log"
        if (Test-Path -LiteralPath $p) { return (Get-Content -LiteralPath $p -Raw) }
        return ''
    }

    function Get-SweepToken {
        param([hashtable]$Config)
        InModuleScope PnPipeline -Parameters @{ c = $Config } { param($c) [string](Get-PnPipelineIdentity -Config $c).Token }
    }
}

Describe 'Assemble sweeps this pipeline''s ship temporaries' {
    BeforeEach {
        $script:root = Join-Path $TestDrive ('w' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $script:cfg  = New-SweepFleetConfig -Root $script:root
        InModuleScope PnPipeline { $script:PnLastShipSweep = [datetime]::MinValue }
    }

    It 'removes this box''s orphaned temps from the real destination, and only those, and says so' {
        $tok8 = (Get-SweepToken -Config $script:cfg).Substring(0, 8)
        $other8 = $(if ($tok8 -eq '00000000') { '11111111' } else { '00000000' })
        $dest = $script:cfg.Destination.LocalMusicDownloadRoot
        $mine = Join-Path $dest "Artist\.pn-ship+pnA+$tok8+OLD+a0001"
        $others = @((Join-Path $dest "Artist\.pn-ship+pnB+$tok8+OLD+a0001"),
                    (Join-Path $dest "Artist\.pn-ship+pnA+$other8+OLD+a0001"))
        foreach ($d in @(@($mine) + $others)) { New-PnTestAlbum -Path $d -Tracks @('01_pn.mp3') }

        $null = Invoke-SweepAssemble -Config $script:cfg

        Test-Path -LiteralPath $mine | Should -BeFalse
        foreach ($o in $others) { Test-Path -LiteralPath $o | Should -BeTrue -Because "$o is not this box's" }
        (Get-SweepLog -Config $script:cfg) | Should -Match 'removed 1 orphaned ship temporar'
    }

    It 'runs at most hourly, with this pipeline''s name and full token' {
        $fake = New-RecordingDest
        $null = Invoke-SweepAssemble -Config $script:cfg -FakeDest $fake
        $null = Invoke-SweepAssemble -Config $script:cfg -FakeDest $fake
        $fake.Calls.Count | Should -Be 1 -Because 'the second Assemble is inside the hour'

        InModuleScope PnPipeline { $script:PnLastShipSweep = (Get-Date).AddMinutes(-61) }
        $null = Invoke-SweepAssemble -Config $script:cfg -FakeDest $fake
        $fake.Calls.Count | Should -Be 2

        $fake.Calls[0].Name  | Should -BeExactly 'pnA'
        $fake.Calls[0].Token | Should -BeExactly (Get-SweepToken -Config $script:cfg)
        (Get-SweepLog -Config $script:cfg) | Should -Not -Match 'orphaned ship temporar' -Because 'removing nothing is not news'
    }

    It 'a failed sweep is a WARN, Assemble still builds its batch, and the hour still starts' {
        New-PnTestAlbum -Path (Join-Path $script:cfg.Sources[0].LocalCompletedRoot 'Artist\Album')
        $fake = New-RecordingDest -Throw

        $r = Invoke-SweepAssemble -Config $script:cfg -FakeDest $fake

        $r.Outcome | Should -Be 'ok'
        @($r.Manifest.Albums).Count | Should -Be 1
        (Get-SweepLog -Config $script:cfg) | Should -Match 'WARN\tassemble\t.*ship temporary sweep failed: .*destination unreachable'
        $last = InModuleScope PnPipeline { $script:PnLastShipSweep }
        ((Get-Date) - $last).TotalMinutes | Should -BeLessThan 5 -Because 'a dead destination is not retried on every poll'
    }
}
