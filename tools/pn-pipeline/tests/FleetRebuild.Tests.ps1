<#
    $transferSet's lifecycle once the source list comes from Seekr.

    It was built ONCE PER RUN, outside the tick loop, and the comment above it said
    why: the scan sessions are pinned per source and a wedged one must not strand the
    rest. A registry-driven source set breaks that assumption, because the set can now
    change while the watcher runs.

    Three things have to hold at once, and the middle one is the reason this file
    exists rather than a single "it rebuilds" assertion:

      * a fleet that has NOT changed must not rebuild -- rebuilding every tick would
        drop and reopen every SSH session on every pass, which is the exact cost the
        pinning exists to avoid;
      * a config with no SeekrUrl must not read a fleet AT ALL, or every single-host
        deployment gets an empty source list on its first tick;
      * a registry read that FAILED must change nothing, or an in-flight batch loses
        the sources its pending pulls need.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'The transfer set is rebuilt only when the fleet changes' {
    BeforeEach {
        $script:root    = Join-Path $TestDrive 'pipe'
        $script:cfgPath = Join-Path $TestDrive 'cfg.psd1'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }

        # A REGISTRY-DRIVEN config: SeekrUrl set, a Destination, no Sources block.
        @"
@{
    Root                 = '$script:root'
    DownloadSession      = 'x'
    CompletedPath        = '/completed'
    SeekrUrl             = 'http://100.64.10.10:8001'
    SeekrApiKey          = 'k'
    Destination          = @{ MusicDownloadPath = '/music_download' }
    PnExePath            = 'C:\nope.exe'
    PnInputDir           = '$(Join-Path $script:root '2process')'
    PnOutputDir          = '$(Join-Path $script:root 'processed')'
    NtfyUrl              = 'http://127.0.0.1:9/x'
    PollIntervalSeconds  = 1
    MaxTransientAttempts = 3
}
"@ | Set-Content -Path $script:cfgPath -Encoding UTF8

        # The same file WITHOUT SeekrUrl -- the shape every deployment used before
        # chunk 5, and the one that must not acquire a dependency on Seekr.
        $script:legacyPath = Join-Path $TestDrive 'legacy.psd1'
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
"@ | Set-Content -Path $script:legacyPath -Encoding UTF8
    }

    It 'builds ONCE across many ticks when the fleet does not change' {
        # The pinned scan sessions are the point. Steady state must be identical to
        # what it was before the fleet could change at all.
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            Set-PnEnabled -Config $c -Enabled $true

            $script:builds = 0
            Mock New-PnTransferSet {
                $script:builds++
                $o = [PSCustomObject]@{}
                $o | Add-Member -MemberType ScriptMethod -Name SourceNames -Value { @() }
                $o | Add-Member -MemberType ScriptMethod -Name Dispose -Value { }
                $o
            }
            Mock Get-PnFleet {
                [PSCustomObject]@{ Ok = $true; Present = @('s1'); Departed = @()
                    Disabled = @(); FromCache = $false; Error = ''
                    Sources = @(@{ Name='s1'; SshHost='100.64.10.12'; SshPort=22
                                   SshUser='u'; CompletedPath='/completed'
                                   SshHostKeyFingerprint='hk' }) }
            }
            Mock Invoke-PnAssemblePhase {
                New-PnPhaseResult -Success $false -Outcome 'idle' -Message 'nothing to do'
            }

            Start-PnPipeline -ConfigPath $p -TransferKind 'Local' -WorkerKind 'Mock' -MaxTicks 5
            $script:builds
        }
        $r | Should -Be 1
    }

    It 'REBUILDS when a stack address moves, and disposes the old set' {
        # Same stack, same name, different machine. A name-only signature misses this
        # and PN goes on gathering from the old address through a stale pinned
        # session until somebody restarts the watcher.
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            Set-PnEnabled -Config $c -Enabled $true

            $script:builds   = 0
            $script:disposed = 0
            Mock New-PnTransferSet {
                $script:builds++
                $o = [PSCustomObject]@{}
                $o | Add-Member -MemberType ScriptMethod -Name SourceNames -Value { @() }
                $o | Add-Member -MemberType ScriptMethod -Name Dispose `
                                -Value { $script:disposed++ }
                $o
            }
            $script:tick = 0
            Mock Get-PnFleet {
                $script:tick++
                $addr = '100.64.10.12'
                if ($script:tick -ge 3) { $addr = '100.64.0.99' }
                [PSCustomObject]@{ Ok = $true; Present = @('s1'); Departed = @()
                    Disabled = @(); FromCache = $false; Error = ''
                    Sources = @(@{ Name='s1'; SshHost=$addr; SshPort=22
                                   SshUser='u'; CompletedPath='/completed'
                                   SshHostKeyFingerprint='hk' }) }
            }
            Mock Invoke-PnAssemblePhase {
                New-PnPhaseResult -Success $false -Outcome 'idle' -Message 'nothing to do'
            }

            Start-PnPipeline -ConfigPath $p -TransferKind 'Local' -WorkerKind 'Mock' -MaxTicks 4
            [PSCustomObject]@{ Builds = $script:builds; Disposed = $script:disposed }
        }
        $r.Builds | Should -Be 2
        # Once for the superseded set, once for the run's own teardown in `finally`.
        $r.Disposed | Should -Be 2
    }

    It 'KEEPS the working set when the registry read failed' {
        # A read that did not happen supports no change. Tearing the set down here
        # would strand an in-flight batch, whose pending pulls would then fail with
        # "No download source named ..." -- a Seekr outage breaking the component
        # whose whole job is to drain disks no matter what Seekr is doing.
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            Set-PnEnabled -Config $c -Enabled $true

            $script:builds = 0
            Mock New-PnTransferSet {
                $script:builds++
                $o = [PSCustomObject]@{}
                $o | Add-Member -MemberType ScriptMethod -Name SourceNames -Value { @() }
                $o | Add-Member -MemberType ScriptMethod -Name Dispose -Value { }
                $o
            }
            $script:tick = 0
            Mock Get-PnFleet {
                $script:tick++
                if ($script:tick -ge 2) {
                    # Seekr down, no cache: no sources, and no claim about any of them.
                    return [PSCustomObject]@{ Ok = $false; Present = @(); Departed = @()
                        Disabled = @(); Sources = @(); FromCache = $false
                        Error = 'connection refused' }
                }
                [PSCustomObject]@{ Ok = $true; Present = @('s1'); Departed = @()
                    Disabled = @(); FromCache = $false; Error = ''
                    Sources = @(@{ Name='s1'; SshHost='100.64.10.12'; SshPort=22
                                   SshUser='u'; CompletedPath='/completed'
                                   SshHostKeyFingerprint='hk' }) }
            }
            Mock Invoke-PnAssemblePhase {
                New-PnPhaseResult -Success $false -Outcome 'idle' -Message 'nothing to do'
            }

            Start-PnPipeline -ConfigPath $p -TransferKind 'Local' -WorkerKind 'Mock' -MaxTicks 4
            $script:builds
        }
        # Built on tick 1 and never again: the failed reads changed nothing.
        $r | Should -Be 1
    }

    It 'keeps a stack switched to rclone mid-batch until that batch is done' {
        # s1 restarts in [Offload] mode = rclone while a batch holds its claims. Its
        # source must stay for that batch's Pull and commit -- dropped, the claimed
        # albums would sit in s1's .pn-claim for good -- and go once the batch is done.
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            Set-PnEnabled -Config $c -Enabled $true

            $script:built = New-Object System.Collections.ArrayList
            Mock New-PnTransferSet {
                [void]$script:built.Add("$($script:tick):" + (@($Config.Sources | ForEach-Object { $_.Name }) -join ','))
                $o = [PSCustomObject]@{}
                $o | Add-Member -MemberType ScriptMethod -Name SourceNames -Value { @() }
                $o | Add-Member -MemberType ScriptMethod -Name Dispose -Value { }
                $o
            }
            $script:s1 = @{ Name='s1'; SshHost='100.64.10.12'; SshPort=22; SshUser='u'
                     CompletedPath='/completed'; SshHostKeyFingerprint='hk' }
            $script:s2 = @{ Name='s2'; SshHost='100.64.10.13'; SshPort=22; SshUser='u'
                     CompletedPath='/completed'; SshHostKeyFingerprint='hk' }
            $script:tick = 0
            Mock Get-PnFleet {
                $script:tick++
                if ($script:tick -eq 1) {
                    return [PSCustomObject]@{ Ok = $true; Present = @('s1', 's2'); Departed = @()
                        Disabled = @(); Rclone = @(); FromCache = $false; Error = ''
                        Sources = @($script:s1, $script:s2); RcloneSources = @() }
                }
                [PSCustomObject]@{ Ok = $true; Present = @('s2'); Departed = @()
                    Disabled = @(); Rclone = @('s1'); FromCache = $false; Error = ''
                    Sources = @($script:s2); RcloneSources = @($script:s1) }
            }
            # In flight from s1 on ticks 1-3, done from tick 4.
            $script:reads = 0
            Mock Get-PnActiveManifest {
                $script:reads++
                if ($script:reads -ge 4) { return $null }
                [PSCustomObject]@{ BatchId = 'B1'; Phase = 'pulling'; Albums = @(
                    [PSCustomObject]@{ RelPath = 'A'; Source = 's1' }) }
            }
            Mock Invoke-PnBatchCycle {
                [PSCustomObject]@{ Success = $false; Outcome = 'transient'; Message = 'pull pending' }
            }
            Mock Invoke-PnAssemblePhase {
                New-PnPhaseResult -Success $false -Outcome 'idle' -Message 'nothing to do'
            }

            $script:said = New-Object System.Collections.ArrayList
            Mock Write-PnLog { if ($Message -match 'rebuilding') { [void]$script:said.Add($Message) } }

            Start-PnPipeline -ConfigPath $p -TransferKind 'Local' -WorkerKind 'Mock' -MaxTicks 5
            # The fleet did not change at tick 4 -- the batch ended -- and the log says so.
            if (@($script:said | Where-Object { $_ -match 'the fleet changed' }).Count -ne 0) {
                throw "said the fleet changed: $($script:said -join ' | ')"
            }
            @($script:built)
        }
        # Tick 1 builds both. Tick 2 sees s1 gone from the fleet but still named by
        # the batch: the working set is unchanged, so nothing is rebuilt. Tick 4,
        # the batch done, rebuilds without it. Dropped at tick 2, it strands B1.
        $r | Should -Be @('1:s1,s2', '4:s2')
    }

    It 'drops a kept rclone stack when its batch ends on a tick with no registry' {
        # Seekr down and no cache on the tick the batch ends: the set must not stay as
        # it was, or Assemble starts a NEW batch from the rclone stack.
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            Set-PnEnabled -Config $c -Enabled $true

            $script:built = New-Object System.Collections.ArrayList
            Mock New-PnTransferSet {
                [void]$script:built.Add("$($script:tick):" + (@($Config.Sources | ForEach-Object { $_.Name }) -join ','))
                $o = [PSCustomObject]@{}
                $o | Add-Member -MemberType ScriptMethod -Name SourceNames -Value { @() }
                $o | Add-Member -MemberType ScriptMethod -Name Dispose -Value { }
                $o
            }
            $script:s1 = @{ Name='s1'; SshHost='100.64.10.12'; SshPort=22; SshUser='u'
                     CompletedPath='/completed'; SshHostKeyFingerprint='hk' }
            $script:s2 = @{ Name='s2'; SshHost='100.64.10.13'; SshPort=22; SshUser='u'
                     CompletedPath='/completed'; SshHostKeyFingerprint='hk' }
            $script:tick = 0
            Mock Get-PnFleet {
                $script:tick++
                if ($script:tick -eq 1) {
                    return [PSCustomObject]@{ Ok = $true; Present = @('s2'); Departed = @()
                        Disabled = @(); Rclone = @('s1'); FromCache = $false; Error = ''
                        Sources = @($script:s2); RcloneSources = @($script:s1) }
                }
                [PSCustomObject]@{ Ok = $false; Present = @(); Departed = @(); Disabled = @()
                    Rclone = @(); Sources = @(); RcloneSources = @(); FromCache = $false
                    Error = 'down' }
            }
            $script:reads = 0
            Mock Get-PnActiveManifest {
                $script:reads++
                if ($script:reads -ge 2) { return $null }
                [PSCustomObject]@{ BatchId = 'B1'; Phase = 'pulling'; Albums = @(
                    [PSCustomObject]@{ RelPath = 'A'; Source = 's1' }) }
            }
            Mock Invoke-PnBatchCycle {
                [PSCustomObject]@{ Success = $false; Outcome = 'transient'; Message = 'pull pending' }
            }
            $script:assembled = New-Object System.Collections.ArrayList
            Mock Invoke-PnAssemblePhase {
                [void]$script:assembled.Add((@($Config.Sources | ForEach-Object { $_.Name }) -join ','))
                New-PnPhaseResult -Success $false -Outcome 'idle' -Message 'nothing to do'
            }
            Mock Write-PnLog { }

            Start-PnPipeline -ConfigPath $p -TransferKind 'Local' -WorkerKind 'Mock' -MaxTicks 3
            [PSCustomObject]@{ Built = @($script:built); Assembled = @($script:assembled) }
        }
        $r.Built | Should -Be @('1:s2,s1', '2:s2')
        @($r.Assembled | Where-Object { $_ -match 's1' }).Count | Should -Be 0
    }

    It 'a SECOND run in the same session builds its own set' {
        # The signature must not survive the run it describes. The plan called for a
        # module-scoped $script:PnFleetSignature reset "where the other watcher state
        # is reset" -- there is no such place; nothing resets $script:PnLastFaulted
        # either. A module-scoped one would MATCH on the first tick of the next run,
        # skip the build, and leave $transferSet null -- and the very next thing that
        # happens is Assemble being handed it. Two runs in one process is not a
        # contrivance: it is a `pn-control restart`, and it is what this suite does.
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            Set-PnEnabled -Config $c -Enabled $true

            $script:builds = 0
            Mock New-PnTransferSet {
                $script:builds++
                $o = [PSCustomObject]@{}
                $o | Add-Member -MemberType ScriptMethod -Name SourceNames -Value { @() }
                $o | Add-Member -MemberType ScriptMethod -Name Dispose -Value { }
                $o
            }
            Mock Get-PnFleet {
                [PSCustomObject]@{ Ok = $true; Present = @('s1'); Departed = @()
                    Disabled = @(); FromCache = $false; Error = ''
                    Sources = @(@{ Name='s1'; SshHost='100.64.10.12'; SshPort=22
                                   SshUser='u'; CompletedPath='/completed'
                                   SshHostKeyFingerprint='hk' }) }
            }
            # NOT mocked away: the set it is handed is the thing under test, and a
            # null one must surface here rather than being tolerated.
            $script:sawNullSet = $false
            Mock Invoke-PnAssemblePhase {
                if ($null -eq $TransferSet) { $script:sawNullSet = $true }
                New-PnPhaseResult -Success $false -Outcome 'idle' -Message 'nothing to do'
            }

            Start-PnPipeline -ConfigPath $p -TransferKind 'Local' -WorkerKind 'Mock' -MaxTicks 2
            Start-PnPipeline -ConfigPath $p -TransferKind 'Local' -WorkerKind 'Mock' -MaxTicks 2
            [PSCustomObject]@{ Builds = $script:builds; NullSet = $script:sawNullSet }
        }
        # One per run. An inherited signature would make the second run build none.
        $r.Builds  | Should -Be 2
        $r.NullSet | Should -BeFalse
    }

    It 'a config with NO SeekrUrl never reads a fleet, and still builds its set' {
        # The regression that would break every deployment that existed before this
        # work: an unconditional reconcile hands a single-host config an EMPTY source
        # list on its first tick, because Get-PnFleet correctly reports no fleet when
        # there is no registry to read.
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:legacyPath } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            Set-PnEnabled -Config $c -Enabled $true

            $script:builds = 0
            $script:reads  = 0
            Mock New-PnTransferSet {
                $script:builds++
                $o = [PSCustomObject]@{}
                $o | Add-Member -MemberType ScriptMethod -Name SourceNames -Value { @() }
                $o | Add-Member -MemberType ScriptMethod -Name Dispose -Value { }
                $o
            }
            Mock Get-PnFleet { $script:reads++; throw 'Get-PnFleet must not be called' }
            $script:sawFleet = 'unset'
            Mock Invoke-PnAssemblePhase {
                $script:sawFleet = $Fleet
                New-PnPhaseResult -Success $false -Outcome 'idle' -Message 'nothing to do'
            }

            Start-PnPipeline -ConfigPath $p -TransferKind 'Local' -WorkerKind 'Mock' -MaxTicks 3
            [PSCustomObject]@{ Builds = $script:builds; Reads = $script:reads
                               Fleet = $script:sawFleet }
        }
        $r.Builds | Should -Be 1
        $r.Reads  | Should -Be 0
        $r.Fleet  | Should -BeNullOrEmpty
    }
}
