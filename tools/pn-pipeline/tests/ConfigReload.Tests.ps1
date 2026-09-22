<#
    config.psd1 edits reach a RUNNING watcher.

    The watcher read the file once, at start. On 2026-09-17 WIN-21GIN19L4E0's config said
    BatchTargetTracks = 100 while the watcher, started before the edit, went on using 5000
    and claimed every album on both stacks.

    Operator's rule (2026-09-17): anything BUILT AT STARTUP stays restart-only -- connections
    and the transfers made from them, the worker, Root and its directories, the pipeline's
    identity. Every other setting is read where it is used, so it reloads: checked at the top
    of every tick, applied there, and logged with old and new values. A restart-only change
    is named in a WARN and an alert, and a file that does not load leaves the running config
    exactly as it was.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-ReloadConfigFile {
        param([string]$Extra = '', [string]$Root)
        if (-not $Root) { $Root = Join-Path $TestDrive ('r' + [guid]::NewGuid().ToString('n').Substring(0, 8)) }
        $path = Join-Path $TestDrive ('cfg' + [guid]::NewGuid().ToString('n').Substring(0, 8) + '.psd1')
        Set-ReloadConfigFile -Path $path -Root $Root -Extra $Extra
        return [PSCustomObject]@{ Path = $path; Root = $Root }
    }

    function Set-ReloadConfigFile {
        param([string]$Path, [string]$Root, [string]$Extra = '')
        Get-ReloadConfigText -Root $Root -Extra $Extra | Set-Content -LiteralPath $Path -Encoding UTF8
    }

    function Get-ReloadConfigText {
        param([string]$Root, [string]$Extra = '')
        @"
@{
    Root              = '$Root'
    DownloadSession   = 'x'
    CompletedPath     = '/completed'
    MusicDownloadPath = '/music_download'
    PnExePath         = 'C:\nope.exe'
    PnInputDir        = '$(Join-Path $Root 'in')'
    PnOutputDir       = '$(Join-Path $Root 'out')'
    NtfyUrl           = 'http://127.0.0.1:9/secret-topic'
$Extra
}
"@
    }

    # Loads the file the way the watcher does, then runs one reload check after -Edit.
    function Invoke-Reload {
        param([object]$File, [scriptblock]$Edit, [object]$TransferSet = $null, [scriptblock]$Before = $null)
        InModuleScope PnPipeline -Parameters @{ f = $File; e = $Edit; t = $TransferSet; b = $Before } {
            param($f, $e, $t, $b)
            $script:reloadAlerts = New-Object System.Collections.ArrayList
            Mock Add-PnPendingAlert { [void]$script:reloadAlerts.Add($Message) }
            $state = New-PnConfigReloadState -ConfigPath $f.Path
            $c = Get-PnConfig -Path $f.Path
            Initialize-PnDirectories -Config $c
            if ($b) { & $b $c }
            & $e
            $r = Invoke-PnConfigReload -ConfigPath $f.Path -Config $c -TransferSet $t -State $state
            $log = @(Get-ChildItem -LiteralPath $c.LogDir -Filter 'pipeline-*.log' -ErrorAction SilentlyContinue |
                     ForEach-Object { Get-Content -LiteralPath $_.FullName })
            [PSCustomObject]@{ Config = $c; Result = $r; State = $state; Log = $log; Alerts = @($script:reloadAlerts) }
        }
    }
}

Describe 'Invoke-PnConfigReload' {

    It 'does nothing when the file has not changed' {
        $f = New-ReloadConfigFile -Extra '    BatchTargetTracks = 5000'
        $r = Invoke-Reload -File $f -Edit { }
        @($r.Result.Applied).Count | Should -Be 0
        @($r.Log).Count            | Should -Be 0
    }

    It 'applies a changed setting to the running config and logs old and new' {
        $f = New-ReloadConfigFile -Extra '    BatchTargetTracks = 5000'
        $r = Invoke-Reload -File $f -Edit { Set-ReloadConfigFile -Path $f.Path -Root $f.Root -Extra '    BatchTargetTracks = 100' }
        $r.Config.BatchTargetTracks | Should -Be 100
        @($r.Result.Applied)        | Should -Be @('BatchTargetTracks')
        ($r.Log -join "`n")         | Should -Match 'config reloaded: BatchTargetTracks 5000 -> 100'
    }

    It 'reaches the copies transfers already built from the config' {
        # Transfers take a per-endpoint COPY; Ship reads MaxAlbumDisambiguation from the
        # destination transfer's copy, so updating only the watcher's config would miss it.
        $f = New-ReloadConfigFile
        $built = [PSCustomObject]@{ Config = @{ MaxAlbumDisambiguation = 20; SshUser = 'old' } }
        $set = [PSCustomObject]@{ Cache = @{ destination = $built } }
        $r = Invoke-Reload -File $f -TransferSet $set -Edit {
            Set-ReloadConfigFile -Path $f.Path -Root $f.Root -Extra '    MaxAlbumDisambiguation = 5' }
        $r.Config.MaxAlbumDisambiguation      | Should -Be 5
        $built.Config.MaxAlbumDisambiguation  | Should -Be 5
        $built.Config.SshUser                 | Should -Be 'old' -Because 'only the changed live key is written'
    }

    It 'names a restart-only change, leaves it alone, and still applies the live ones' {
        $f = New-ReloadConfigFile -Extra '    BatchMaxGB = 60'
        $newRoot = Join-Path $TestDrive 'elsewhere'
        $r = Invoke-Reload -File $f -Edit { Set-ReloadConfigFile -Path $f.Path -Root $newRoot -Extra '    BatchMaxGB = 140' }
        $r.Config.BatchMaxGB | Should -Be 140
        $r.Config.Root       | Should -Be $f.Root
        $r.Config.PnInputDir | Should -Be (Join-Path $f.Root 'in')
        @($r.Result.NeedsRestart) | Should -Be @('PnInputDir', 'PnOutputDir', 'Root')
        $text = $r.Log -join "`n"
        $text | Should -Match 'WARN'
        $text | Should -Match 'only take effect when the watcher restarts: PnInputDir, PnOutputDir, Root'
        @($r.Alerts | Where-Object { $_ -match 'restart' }).Count | Should -Be 1
    }

    It 'keeps the running config when the edited file does not load, says so once, and applies the fix' {
        $f = New-ReloadConfigFile -Extra '    BatchTargetTracks = 5000'
        # Built HERE, where the test's helpers are visible; InModuleScope cannot see them.
        $fixed = Get-ReloadConfigText -Root $f.Root -Extra '    BatchTargetTracks = 100'
        $r = InModuleScope PnPipeline -Parameters @{ f = $f; fixedText = $fixed } {
            param($f, $fixedText)
            $script:reloadAlerts = New-Object System.Collections.ArrayList
            Mock Add-PnPendingAlert { [void]$script:reloadAlerts.Add($Message) }
            $state = New-PnConfigReloadState -ConfigPath $f.Path
            $c = Get-PnConfig -Path $f.Path
            Initialize-PnDirectories -Config $c

            Set-Content -LiteralPath $f.Path -Value "@{ Root = '$($f.Root)'; BatchTargetTracks = 100 " -Encoding UTF8   # half-saved
            $broken1 = Invoke-PnConfigReload -ConfigPath $f.Path -Config $c -State $state
            $afterBroken = $c.BatchTargetTracks
            $broken2 = Invoke-PnConfigReload -ConfigPath $f.Path -Config $c -State $state

            Set-Content -LiteralPath $f.Path -Value $fixedText -Encoding UTF8
            $fixed = Invoke-PnConfigReload -ConfigPath $f.Path -Config $c -State $state

            $log = @(Get-ChildItem -LiteralPath $c.LogDir -Filter 'pipeline-*.log' | ForEach-Object { Get-Content -LiteralPath $_.FullName })
            [PSCustomObject]@{ B1 = $broken1; B2 = $broken2; AfterBroken = $afterBroken; Final = $c.BatchTargetTracks
                               Log = $log; Alerts = @($script:reloadAlerts) }
        }
        $r.B1.Rejected   | Should -BeTrue
        $r.AfterBroken   | Should -Be 5000
        $r.B2.Rejected   | Should -BeFalse -Because 'the same broken bytes are reported once'
        $r.Final         | Should -Be 100
        @($r.Log | Where-Object { $_ -match 'ERROR' -and $_ -match 'does not load' }).Count | Should -Be 1
        # The reason, not "You cannot call a method on a null-valued expression".
        ($r.Log -join "`n") | Should -Match 'could not be parsed as a PowerShell Data File'
        @($r.Alerts | Where-Object { $_ -match 'does not load' }).Count | Should -Be 1
    }

    It 'does not write secrets into the log' {
        $f = New-ReloadConfigFile
        $r = Invoke-Reload -File $f -Edit {
            (Get-Content -LiteralPath $f.Path -Raw).Replace('secret-topic', 'other-topic') | Set-Content -LiteralPath $f.Path -Encoding UTF8 }
        @($r.Result.Applied) | Should -Be @('NtfyUrl')
        $text = $r.Log -join "`n"
        $text | Should -Match 'NtfyUrl \(changed\)'
        $text | Should -Not -Match 'topic'
    }

    It 'reverts a removed setting to its default' {
        $f = New-ReloadConfigFile -Extra '    PollIntervalSeconds = 60'
        $r = Invoke-Reload -File $f -Edit { Set-ReloadConfigFile -Path $f.Path -Root $f.Root }
        $r.Config.PollIntervalSeconds | Should -Be 300
    }

    It 'does not report the fleet''s runtime source list as a config change' {
        # With SeekrUrl set the watcher fills Config.Sources from the registry every tick.
        $root = Join-Path $TestDrive ('f' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $fleetExtra = @"
    SeekrUrl = 'http://100.64.10.10:8001'
    SshHost = 'h'; SshUser = 'u'; SshPassword = 'p'; AcceptAnySshHostKey = `$true
    Destination = @{ SshHost = 'store'; MusicDownloadPath = '/music_download' }
"@
        $f = New-ReloadConfigFile -Root $root -Extra ($fleetExtra + "`n    BatchMaxGB = 60")
        $r = Invoke-Reload -File $f `
            -Before { param($c) $c['Sources'] = @(@{ Name = 'downloader2'; SshHost = '100.64.10.12'; CompletedPath = '/completed' }) } `
            -Edit { Set-ReloadConfigFile -Path $f.Path -Root $root -Extra ($fleetExtra + "`n    BatchMaxGB = 140") }
        @($r.Result.Applied)      | Should -Be @('BatchMaxGB')
        @($r.Result.NeedsRestart) | Should -Be @()
        @($r.Config.Sources).Count | Should -Be 1
    }
}

Describe 'The watcher reloads at the top of every tick' {

    It 'uses an edit on the very next tick, without a restart' {
        $root = Join-Path $TestDrive ('w' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $f = New-ReloadConfigFile -Root $root -Extra "    BatchTargetTracks = 5000`n    PollIntervalSeconds = 1"
        $editText = Get-ReloadConfigText -Root $f.Root -Extra "    BatchTargetTracks = 100`n    PollIntervalSeconds = 1"
        $seen = InModuleScope PnPipeline -Parameters @{ f = $f; editText = $editText } {
            param($f, $editText)
            Mock Invoke-RestMethod { }
            $c = Get-PnConfig -Path $f.Path
            Initialize-PnDirectories -Config $c
            Set-PnEnabled -Config $c -Enabled $true
            $script:seenTargets = New-Object System.Collections.ArrayList
            $script:reloadFile = $f; $script:reloadText = $editText
            Mock Invoke-PnAssemblePhase {
                [void]$script:seenTargets.Add([int]$Config.BatchTargetTracks)
                # The operator's edit, landing while the watcher is between checks.
                if ($script:seenTargets.Count -eq 1) {
                    Set-Content -LiteralPath $script:reloadFile.Path -Value $script:reloadText -Encoding UTF8
                }
                New-PnPhaseResult -Success $false -Outcome 'idle' -Key 'empty' -Message 'nothing to assemble'
            }
            Start-PnPipeline -ConfigPath $f.Path -TransferKind 'Local' -WorkerKind 'Mock' -MaxTicks 2
            @($script:seenTargets)
        }
        $seen | Should -Be @(5000, 100)
    }

    It 'uses an edit made mid-batch at the next PHASE boundary, not when the batch ends' {
        # One tick runs a whole batch -- every phase in one Invoke-PnBatchCycle call -- so a
        # check at the top of the tick alone left an edit made during Pull waiting hours,
        # through Process, for the batch to finish.
        $root = Join-Path $TestDrive ('p' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $f = New-ReloadConfigFile -Root $root -Extra "    StallTimeoutSeconds = 180`n    PollIntervalSeconds = 1"
        $editText = Get-ReloadConfigText -Root $f.Root -Extra "    StallTimeoutSeconds = 900`n    PollIntervalSeconds = 1"
        $seen = InModuleScope PnPipeline -Parameters @{ f = $f; editText = $editText } {
            param($f, $editText)
            Mock Invoke-RestMethod { }
            $c = Get-PnConfig -Path $f.Path
            Initialize-PnDirectories -Config $c
            Set-PnEnabled -Config $c -Enabled $true
            $script:phaseSeen = New-Object System.Collections.ArrayList
            $script:phaseFile = $f; $script:phaseText = $editText; $script:phaseCfg = $c
            Mock Invoke-PnAssemblePhase {
                $m = New-PnManifest -BatchId 'B001' -Units @() -Now (Get-Date)
                Save-PnManifest -Config $script:phaseCfg -Manifest $m
                New-PnPhaseResult -Success $true -Outcome 'ok' -Message 'ok' -Manifest $m
            }
            Mock Invoke-PnPullPhase {
                [void]$script:phaseSeen.Add("pull:$($Config.StallTimeoutSeconds)")
                # The operator's edit, landing while Pull runs.
                Set-Content -LiteralPath $script:phaseFile.Path -Value $script:phaseText -Encoding UTF8
                Set-PnManifestPhase -Config $Config -Manifest $Manifest -Phase 'pulled'
                [PSCustomObject]@{ Success = $true; Outcome = 'ok'; Message = 'pulled' }
            }
            Mock Invoke-PnStagePhase {
                [void]$script:phaseSeen.Add("stage:$($Config.StallTimeoutSeconds)")
                Set-PnManifestPhase -Config $Config -Manifest $Manifest -Phase 'done'
                [PSCustomObject]@{ Success = $true; Outcome = 'ok'; Message = 'done' }
            }
            Start-PnPipeline -ConfigPath $f.Path -TransferKind 'Local' -WorkerKind 'Mock' -MaxTicks 1
            @($script:phaseSeen)
        }
        $seen | Should -Be @('pull:180', 'stage:900')
    }
}
