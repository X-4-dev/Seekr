<#
    ONE KIND OF STOP (2.53.0, spec 3.5). A rule that cannot vouch for the staging trees, the
    disk or a delete holds the batch where it is and returns outcome 'safety'. The watcher
    exits; the watchdog restarts it every five minutes, and each restart asks again.

    The restart loop is why the alert has a memory: before this, a stop that persisted
    queued the same alert on every restart.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-SafetyConfig {
        $root = Join-Path $TestDrive ('f' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $cfg = @{
            Root = $root
            BatchesDir = (Join-Path $root 'batches'); FailedDir = (Join-Path $root 'failed')
            StateDir   = (Join-Path $root 'state');   LogDir    = (Join-Path $root 'logs')
            PnInputDir = (Join-Path $root 'in');      PnOutputDir = (Join-Path $root 'out')
            NtfyUrl = 'http://127.0.0.1:9/x'; LogRetentionDays = 30
            MaxTransientAttempts = 5; MaxQuarantineAttempts = 2
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $cfg[$k] -Force | Out-Null
        }
        return $cfg
    }

    function Get-Alerts {
        param([hashtable]$Config)
        $p = Join-Path $Config.StateDir 'pending-alerts.txt'
        if (-not (Test-Path -LiteralPath $p)) { return @() }
        return @(Get-Content -LiteralPath $p)
    }

    function New-EmptyManifest {
        param([string]$Phase = 'pulled')
        [PSCustomObject]@{ BatchId = 'B1'; Phase = $Phase; CreatedUtc = [datetime]::UtcNow.ToString('o')
                           Albums = @(); SourceDown = @() }
    }
}

Describe 'Set-PnSafetyStop' {
    It 'alerts once for a new key, not again on a restart, and reminds after an hour' {
        $c = New-SafetyConfig
        $r = InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            $t0 = [datetime]::new(2026, 10, 14, 10, 0, 0, [DateTimeKind]::Utc)
            [PSCustomObject]@{
                A1 = Set-PnSafetyStop -Config $c -Key 'strays:C:\pn\in\X' -Message 'one' -Now $t0
                A2 = Set-PnSafetyStop -Config $c -Key 'strays:C:\pn\in\X' -Message 'one' -Now $t0.AddMinutes(5)
                A3 = Set-PnSafetyStop -Config $c -Key 'strays:C:\pn\in\X' -Message 'one' -Now $t0.AddMinutes(61)
                Key = (Get-PnSafetyStop -Config $c).Key
            }
        }
        $r.A1 | Should -BeTrue
        $r.A2 | Should -BeFalse -Because 'a restart five minutes later is the same stop'
        $r.A3 | Should -BeTrue  -Because 'an hour on, the operator is reminded'
        $r.Key | Should -Be 'strays:C:\pn\in\X'
        $alerts = @(Get-Alerts -Config $c)
        $alerts.Count | Should -Be 2
        $alerts[1] | Should -Match 'Still stopped since'
        # Since is the FIRST stop, kept across the reminder, in round-trip form.
        (Get-Content -Raw (Join-Path $c.StateDir 'safety-stop.json')) |
            Should -Match '"Since":\s*"2026-10-14T10:00:00\.0000000Z"'
    }

    It 'alerts at once when a different key starts' {
        $c = New-SafetyConfig
        InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            $t0 = [datetime]::new(2026, 10, 14, 10, 0, 0, [DateTimeKind]::Utc)
            $null = Set-PnSafetyStop -Config $c -Key 'brake:C:' -Message 'low' -Now $t0
            $null = Set-PnSafetyStop -Config $c -Key 'strays:C:\pn\in\X' -Message 'strays' -Now $t0.AddMinutes(1)
        }
        @(Get-Alerts -Config $c).Count | Should -Be 2
    }
}

Describe 'Clear-PnSafetyStop' {
    It 'clears only a key with one of the given prefixes, and says so once' {
        $c = New-SafetyConfig
        $r = InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            $null = Set-PnSafetyStop -Config $c -Key 'brake:C:' -Message 'C: is low'
            [PSCustomObject]@{
                Wrong = Clear-PnSafetyStop -Config $c -Prefix @('strays:')
                Right = Clear-PnSafetyStop -Config $c -Prefix @('brake:', 'strays:')
                Again = Clear-PnSafetyStop -Config $c -Prefix @('brake:')
                Left  = Get-PnSafetyStop -Config $c
            }
        }
        $r.Wrong | Should -BeFalse
        $r.Right | Should -BeTrue
        $r.Again | Should -BeFalse
        $r.Left  | Should -BeNullOrEmpty
        @(Get-Alerts -Config $c)[-1] | Should -Match '^Cleared, resuming: C: is low'
    }
}

Describe 'ConvertFrom-PnSafetyError' {
    It 'reads the key and the message, even with a bar in the message' {
        $r = InModuleScope PnPipeline {
            $e = $null
            try { throw (New-PnSafetyException -Key 'delete:Shipped' -Message 'a | b') } catch { $e = $_ }
            ConvertFrom-PnSafetyError -ErrorRecord $e
        }
        $r.Key     | Should -Be 'delete:Shipped'
        $r.Message | Should -Be 'a | b'
    }

    It 'reads one thrown from a ScriptMethod, which arrives wrapped' {
        $r = InModuleScope PnPipeline {
            $o = [PSCustomObject]@{}
            $o | Add-Member -MemberType ScriptMethod -Name Boom -Value {
                throw (New-PnSafetyException -Key 'delete:Duplicate' -Message 'kept copy short')
            }
            $e = $null
            try { $o.Boom() } catch { $e = $_ }
            ConvertFrom-PnSafetyError -ErrorRecord $e
        }
        $r.Key     | Should -Be 'delete:Duplicate'
        $r.Message | Should -Be 'kept copy short' -Because 'the innermost message, without the wrapper''s quote'
    }

    It 'returns nothing for an ordinary error' {
        $r = InModuleScope PnPipeline {
            $e = $null
            try { throw 'disk on fire' } catch { $e = $_ }
            ConvertFrom-PnSafetyError -ErrorRecord $e
        }
        $r | Should -BeNullOrEmpty
    }
}

Describe 'Invoke-PnBatchCycle and a safety stop' {
    It 'holds the batch on a PN-SAFETY throw, without counting a fault' {
        $c = New-SafetyConfig
        $r = InModuleScope PnPipeline -Parameters @{ c = $c; m = (New-EmptyManifest) } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            Mock Invoke-PnStagePhase { throw (New-PnSafetyException -Key 'delete:Shipped' -Message 'refused') }
            $res = Invoke-PnBatchCycle -Config $c -TransferSet ([PSCustomObject]@{}) -Worker ([PSCustomObject]@{}) -Manifest $m
            [PSCustomObject]@{ Res = $res; Stop = (Get-PnSafetyStop -Config $c); Phase = $m.Phase }
        }
        $r.Res.Outcome | Should -Be 'safety'
        $r.Res.Message | Should -Be 'refused'
        $r.Stop.Key    | Should -Be 'delete:Shipped'
        $r.Phase       | Should -Be 'pulled'
        @(Get-ChildItem -LiteralPath $c.StateDir -Filter 'faults-*').Count | Should -Be 0 -Because 'a hold is not a fault'
    }

    It 'holds the batch when a phase returns a safety result' {
        $c = New-SafetyConfig
        $r = InModuleScope PnPipeline -Parameters @{ c = $c; m = (New-EmptyManifest) } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            Mock Invoke-PnStagePhase { New-PnSafetyResult -Key 'count:B1' -Message 'held in stage' }
            $res = Invoke-PnBatchCycle -Config $c -TransferSet ([PSCustomObject]@{}) -Worker ([PSCustomObject]@{}) -Manifest $m
            [PSCustomObject]@{ Res = $res; Stop = (Get-PnSafetyStop -Config $c) }
        }
        $r.Res.Outcome | Should -Be 'safety'
        $r.Stop.Key    | Should -Be 'count:B1'
    }

    It 'clears a stop raised inside a phase once a phase completes' {
        $c = New-SafetyConfig
        $r = InModuleScope PnPipeline -Parameters @{ c = $c; m = (New-EmptyManifest) } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            $null = Set-PnSafetyStop -Config $c -Key 'count:B1' -Message 'held in stage'
            Mock Invoke-PnStagePhase { $Manifest.Phase = 'done'; New-PnPhaseResult -Success $true -Outcome 'ok' -Message 'ok' }
            $res = Invoke-PnBatchCycle -Config $c -TransferSet ([PSCustomObject]@{}) -Worker ([PSCustomObject]@{}) -Manifest $m
            [PSCustomObject]@{ Res = $res; Stop = (Get-PnSafetyStop -Config $c) }
        }
        $r.Res.Success | Should -BeTrue
        $r.Stop        | Should -BeNullOrEmpty
        @(Get-Alerts -Config $c)[-1] | Should -Match '^Cleared, resuming'
    }
}

Describe 'Start-PnPipeline and a safety stop' {
    It 'records the stop and exits after one Assemble' {
        $root = Join-Path $TestDrive 'pipe-safety'
        $p    = Join-Path $TestDrive 'cfg-safety.psd1'
        @"
@{
    Root              = '$root'
    DownloadSession   = 'x'
    CompletedPath     = '/completed'
    MusicDownloadPath = '/music_download'
    PnExePath         = 'C:\nope.exe'
    PnInputDir        = '$(Join-Path $root 'in')'
    PnOutputDir       = '$(Join-Path $root 'out')'
    NtfyUrl           = 'http://127.0.0.1:9/x'
    DiskBrakeGB       = 0
}
"@ | Set-Content -Path $p -Encoding UTF8
        $stop = InModuleScope PnPipeline -Parameters @{ p = $p } {
            param($p)
            Mock Invoke-RestMethod { }
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            Set-PnEnabled -Config $c -Enabled $true
            Mock Invoke-PnAssemblePhase { New-PnSafetyResult -Key 'strays:X' -Message 'held at assemble' }
            Start-PnPipeline -ConfigPath $p -TransferKind 'Local' -WorkerKind 'Mock' -MaxTicks 3
            Should -Invoke Invoke-PnAssemblePhase -Times 1 -Exactly
            Get-PnSafetyStop -Config $c
        }
        $stop.Key | Should -Be 'strays:X'
    }
}
