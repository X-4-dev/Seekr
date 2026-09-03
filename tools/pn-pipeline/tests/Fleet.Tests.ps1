<#
    PN reads the fleet from Seekr. Design D11/D12/D14/D17.

    PN holds NO per-stack configuration: every source is built from the registry,
    with SshHost derived from the row's base_url, the fingerprint carried on the row
    and everything else inherited from one top-level connection block.

    Get-PnFleet and friends are PRIVATE, so every call goes through InModuleScope with
    its arguments passed in -- the same convention as Config.Tests.ps1.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    # The Get-PnFleet result shape, for the Assemble tests. Built by hand rather than
    # by calling Get-PnFleet so a change to the HTTP read cannot quietly rewrite what
    # Assemble is being asked about.
    function New-FakeFleet {
        param(
            [string[]]$Present  = @(),
            [string[]]$Departed = @(),
            [string[]]$Disabled = @()
        )
        $sources = @(@($Present) + @($Departed) | ForEach-Object {
            @{ Name = $_; SshHost = '100.64.10.12'; CompletedPath = '/completed'
               SshHostKeyFingerprint = 'ssh-ed25519 255 SHA256:AAAA' }
        })
        return [PSCustomObject]@{
            Ok        = $true
            Present   = @($Present)
            Departed  = @($Departed)
            Disabled  = @($Disabled)
            Sources   = @($sources)
            FromCache = $false
            Error     = ''
        }
    }
}

Describe 'Get-PnFleet' {
    BeforeEach {
        $script:cfg = @{
            SeekrUrl = 'http://100.64.10.10:8001'; SeekrApiKey = 'k'
            SeekrTimeoutSeconds = 10; StateDir = "$TestDrive"
            LogDir = "$TestDrive"
            SshUser = 'seekr'; SshKeyPath = "$TestDrive\id"; SshPort = 22
            CompletedPath = '/completed'
        }
        New-Item -ItemType File -Path "$TestDrive\id" -Force | Out-Null
        $c = Join-Path "$TestDrive" 'fleet-cache.json'
        if (Test-Path -LiteralPath $c) { Remove-Item -LiteralPath $c -Force }
    }

    It 'builds a source per present worker, with the host derived from base_url' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod {
                @{ workers = @(
                    @{ name = 'stack1'; base_url = 'http://100.64.10.12:8265'
                       host_key = 'ssh-ed25519 255 SHA256:AAA'
                       enabled = 1; departed_at = $null }
                ) } }
            $fleet = Get-PnFleet -Config $c
            $fleet.Ok | Should -BeTrue
            $fleet.Sources[0].Name | Should -Be 'stack1'
            $fleet.Sources[0].SshHost | Should -Be '100.64.10.12'
            $fleet.Sources[0].SshHostKeyFingerprint |
                Should -Be 'ssh-ed25519 255 SHA256:AAA'
            $fleet.Sources[0].CompletedPath | Should -Be '/completed'
        }
    }

    It 'bounds the request with a timeout' {
        # Invoke-RestMethod has NO default timeout. A host that accepts the
        # connection and never answers blocks the whole pipeline for ever, and
        # this runs at the top of every Assemble.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $script:sawTimeout = $null
            Mock Invoke-RestMethod {
                $script:sawTimeout = $TimeoutSec
                @{ workers = @() } }
            Get-PnFleet -Config $c | Out-Null
            $script:sawTimeout | Should -Be 10
        }
    }

    It 'includes a DISABLED worker as a present source' {
        # THE WHOLE POINT OF D11. `enabled` is read in db.list_workers and
        # db.upsert_worker and NOWHERE on the claim path -- verified by grep
        # 2026-09-03 -- so it does not stop a stack claiming and downloading.
        # It only stops Seekr polling and commanding it. A disabled, paused or
        # full stack still holds completed albums that ONLY PN can move, and
        # skipping it strands them. Where the disk gate is what closed
        # admission it DEADLOCKS the stack, because the space the gate waits
        # for is the space PN's gather frees.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod {
                @{ workers = @(
                    @{ name = 'stack1'; base_url = 'http://100.64.10.12:8265'
                       host_key = 'hk'; enabled = 0; departed_at = $null }
                ) } }
            $fleet = Get-PnFleet -Config $c
            $fleet.Present | Should -Contain 'stack1'
            @($fleet.Sources).Count | Should -Be 1
            # Reported so Assemble can SAY it is disabled -- and say in the same
            # breath that it is still being gathered from.
            $fleet.Disabled | Should -Contain 'stack1'
        }
    }

    It 'separates departed workers from present ones' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod {
                @{ workers = @(
                    @{ name = 'stack1'; base_url = 'http://100.64.10.12:8265'
                       host_key = 'hk'; enabled = 1; departed_at = $null }
                    @{ name = 'stack2'; base_url = 'http://100.64.10.13:8265'
                       host_key = 'hk'; enabled = 1
                       departed_at = '2026-09-03T10:00:00+00:00' }
                ) } }
            $fleet = Get-PnFleet -Config $c
            $fleet.Present  | Should -Be @('stack1')
            $fleet.Departed | Should -Be @('stack2')
            # A DEPARTED WORKER IS STILL A SOURCE. It must be gatherable --
            # draining it is the whole of D14 -- and only Task 14 decides
            # whether to visit it.
            @($fleet.Sources).Count | Should -Be 2
        }
    }

    It 'skips a worker with no host key, and says why' {
        # Connecting unpinned would defeat the fingerprint check that exists to
        # stop PN's gather being redirected. Skipping is the safe half; the
        # WARN is what makes it fixable.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $script:lines = New-Object System.Collections.ArrayList
            Mock Write-PnLog { [void]$script:lines.Add($Message) }
            Mock Invoke-RestMethod {
                @{ workers = @(
                    @{ name = 'stack1'; base_url = 'http://100.64.10.12:8265'
                       host_key = ''; enabled = 1; departed_at = $null }
                ) } }
            $fleet = Get-PnFleet -Config $c
            @($fleet.Sources).Count | Should -Be 0
            ($script:lines -join "`n") | Should -Match 'stack1'
            ($script:lines -join "`n") | Should -Match 'ssh_host_key_fingerprint'
        }
    }

    It 'skips a worker with an empty base_url' {
        # touch_worker creates such rows for a stack that claimed before
        # registering. They belong on the panel -- an unexpected stack is
        # exactly what an operator needs to see -- but there is no address to
        # derive an SshHost from.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Write-PnLog {}
            Mock Invoke-RestMethod {
                @{ workers = @(
                    @{ name = 'ghost'; base_url = ''; host_key = 'hk'
                       enabled = 1; departed_at = $null }) } }
            @((Get-PnFleet -Config $c).Sources).Count | Should -Be 0
        }
    }

    It 'writes a cache on a successful read' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod {
                @{ workers = @(
                    @{ name = 'stack1'; base_url = 'http://100.64.10.12:8265'
                       host_key = 'hk'; enabled = 1; departed_at = $null }) } }
            Get-PnFleet -Config $c | Out-Null
            Test-Path (Join-Path $c.StateDir 'fleet-cache.json') |
                Should -BeTrue
        }
    }

    It 'FALLS BACK TO THE CACHE when the read fails' {
        # D17. Without this, removing PN's per-stack config turned D11's
        # fail-OPEN into fail-CLOSED: a Seekr outage would stop the pipeline
        # entirely, in the component whose job is to drain disks no matter what
        # Seekr is doing.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Write-PnLog {}
            Mock Invoke-RestMethod {
                @{ workers = @(
                    @{ name = 'stack1'; base_url = 'http://100.64.10.12:8265'
                       host_key = 'hk'; enabled = 1; departed_at = $null }) } }
            Get-PnFleet -Config $c | Out-Null

            Mock Invoke-RestMethod { throw 'connection refused' }
            $fleet = Get-PnFleet -Config $c
            $fleet.Ok        | Should -BeFalse
            $fleet.FromCache | Should -BeTrue
            $fleet.Sources[0].Name | Should -Be 'stack1'
        }
    }

    It 'reports no fleet when the read fails and there is no cache' {
        # A first-ever start with Seekr down. Correct: PN has never been told
        # any host exists, and inventing one would be worse than saying so.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Write-PnLog {}
            Mock Invoke-RestMethod { throw 'connection refused' }
            $fleet = Get-PnFleet -Config $c
            $fleet.Ok | Should -BeFalse
            @($fleet.Sources).Count | Should -Be 0
        }
    }

    It 'inherits the shared connection keys onto every source' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod {
                @{ workers = @(
                    @{ name = 'stack1'; base_url = 'http://100.64.10.12:8265'
                       host_key = 'hk'; enabled = 1; departed_at = $null }) } }
            $s = (Get-PnFleet -Config $c).Sources[0]
            $s.SshUser    | Should -Be 'seekr'
            $s.SshPort    | Should -Be 22
            $s.SshKeyPath | Should -Be "$TestDrive\id"
        }
    }

    It 'a per-stack Sources block OVERRIDES a derived value' {
        # The escape hatch, and the reason it exists: deriving SshHost from
        # base_url couples PN's SSH target to Soularr's API address, which is
        # true on this deployment and breaks behind a reverse proxy.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $c = $c.Clone()
            $c['SourceOverrides'] = @(@{ Name = 'stack1'; SshHost = '10.9.9.9' })
            Mock Invoke-RestMethod {
                @{ workers = @(
                    @{ name = 'stack1'; base_url = 'http://100.64.10.12:8265'
                       host_key = 'hk'; enabled = 1; departed_at = $null }) } }
            (Get-PnFleet -Config $c).Sources[0].SshHost | Should -Be '10.9.9.9'
        }
    }

    It 'a Sources block for a stack Seekr does not report produces NO source' {
        # Sources is an override list, NOT a switch and NOT a filter. The
        # registry decides membership; this only decides details.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $c = $c.Clone()
            $c['SourceOverrides'] = @(@{ Name = 'ghost'; SshHost = '10.9.9.9' })
            Mock Invoke-RestMethod { @{ workers = @() } }
            @((Get-PnFleet -Config $c).Sources).Count | Should -Be 0
        }
    }

    It 'never lets an inherited AcceptAnySshHostKey collide with the row fingerprint' {
        # Assert-PnConnectionConfig refuses a config that states BOTH, and it runs
        # inside New-PnTransferSet -- so an operator who left AcceptAnySshHostKey on
        # at the top level would have every rebuild throw and take the whole watcher
        # down, on a fleet whose fingerprints are perfectly good.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $c = $c.Clone()
            $c['AcceptAnySshHostKey'] = $true
            Mock Invoke-RestMethod {
                @{ workers = @(
                    @{ name = 'stack1'; base_url = 'http://100.64.10.12:8265'
                       host_key = 'hk'; enabled = 1; departed_at = $null }) } }
            $s = (Get-PnFleet -Config $c).Sources[0]
            [bool]$s['AcceptAnySshHostKey'] | Should -BeFalse
        }
    }

    It 'skips a registry name that cannot be a directory name, and keeps the rest' {
        # A Name BECOMES THE STAGING DIRECTORY _src_<name>\. Get-PnStageRelPath
        # replaces \ / : * ? " < > | with '_', which would map two stacks onto ONE
        # staging directory and re-merge the very albums the scoping keeps apart.
        # Refused here -- but SKIPPED rather than thrown, because one stack with a
        # bad worker_name must not stop the rest of the fleet being drained.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $script:lines = New-Object System.Collections.ArrayList
            Mock Write-PnLog { [void]$script:lines.Add($Message) }
            Mock Invoke-RestMethod {
                @{ workers = @(
                    @{ name = 'a/b'; base_url = 'http://100.64.10.12:8265'
                       host_key = 'hk'; enabled = 1; departed_at = $null }
                    @{ name = 'good'; base_url = 'http://100.64.10.13:8265'
                       host_key = 'hk'; enabled = 1; departed_at = $null }) } }
            $fleet = Get-PnFleet -Config $c
            @($fleet.Sources).Name | Should -Be @('good')
            ($script:lines -join "`n") | Should -Match 'directory name'
        }
    }

    It 'skips a registry name that duplicates another only in case' {
        # Windows directories are case-insensitive: 'Stack1' and 'stack1' would
        # share _src_stack1 and merge two stacks' albums into one.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Write-PnLog {}
            Mock Invoke-RestMethod {
                @{ workers = @(
                    @{ name = 'stack1'; base_url = 'http://100.64.10.12:8265'
                       host_key = 'hk'; enabled = 1; departed_at = $null }
                    @{ name = 'STACK1'; base_url = 'http://100.64.10.13:8265'
                       host_key = 'hk'; enabled = 1; departed_at = $null }) } }
            @((Get-PnFleet -Config $c).Sources).Count | Should -Be 1
        }
    }

    It 'skips a worker with no CompletedPath anywhere to inherit' {
        # CompletedPath is inheritable, not optional: without one there is no
        # directory to enumerate, and a source built without it would enumerate
        # whatever the transfer defaulted to.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $c = $c.Clone()
            $c.Remove('CompletedPath')
            $script:lines = New-Object System.Collections.ArrayList
            Mock Write-PnLog { [void]$script:lines.Add($Message) }
            Mock Invoke-RestMethod {
                @{ workers = @(
                    @{ name = 'stack1'; base_url = 'http://100.64.10.12:8265'
                       host_key = 'hk'; enabled = 1; departed_at = $null }) } }
            @((Get-PnFleet -Config $c).Sources).Count | Should -Be 0
            ($script:lines -join "`n") | Should -Match 'CompletedPath'
        }
    }
}

Describe 'Get-PnFleetSignature' {
    It 'changes when a source is added' {
        InModuleScope PnPipeline {
            $a = @(@{ Name='s1'; SshHost='100.64.10.12'; CompletedPath='/c'
                      SshHostKeyFingerprint='hk'; SshPort=22; SshUser='u' })
            $b = @($a[0], @{ Name='s2'; SshHost='100.64.10.13'
                             CompletedPath='/c'; SshHostKeyFingerprint='hk'
                             SshPort=22; SshUser='u' })
            (Get-PnFleetSignature -Sources $a) |
                Should -Not -Be (Get-PnFleetSignature -Sources $b)
        }
    }

    It 'changes when a source ADDRESS moves' {
        # THE CASE A NAME-ONLY SIGNATURE MISSES. The stack is the same and the
        # name is the same, but the transfer must be rebuilt or PN keeps a
        # pinned session to the old address until the watcher restarts.
        InModuleScope PnPipeline {
            $a = @(@{ Name='s1'; SshHost='100.64.10.12'; CompletedPath='/c'
                      SshHostKeyFingerprint='hk'; SshPort=22; SshUser='u' })
            $b = @(@{ Name='s1'; SshHost='100.64.0.99'; CompletedPath='/c'
                      SshHostKeyFingerprint='hk'; SshPort=22; SshUser='u' })
            (Get-PnFleetSignature -Sources $a) |
                Should -Not -Be (Get-PnFleetSignature -Sources $b)
        }
    }

    It 'changes when a FINGERPRINT is rotated' {
        InModuleScope PnPipeline {
            $a = @(@{ Name='s1'; SshHost='100.64.10.12'; CompletedPath='/c'
                      SshHostKeyFingerprint='hk1'; SshPort=22; SshUser='u' })
            $b = @(@{ Name='s1'; SshHost='100.64.10.12'; CompletedPath='/c'
                      SshHostKeyFingerprint='hk2'; SshPort=22; SshUser='u' })
            (Get-PnFleetSignature -Sources $a) |
                Should -Not -Be (Get-PnFleetSignature -Sources $b)
        }
    }

    It 'is stable across ordering' {
        # The registry orders by name, but a cache round-trip need not. An
        # order-sensitive signature would rebuild the whole set for nothing.
        InModuleScope PnPipeline {
            $s1 = @{ Name='s1'; SshHost='100.64.10.12'; CompletedPath='/c'
                     SshHostKeyFingerprint='hk'; SshPort=22; SshUser='u' }
            $s2 = @{ Name='s2'; SshHost='100.64.10.13'; CompletedPath='/c'
                     SshHostKeyFingerprint='hk'; SshPort=22; SshUser='u' }
            (Get-PnFleetSignature -Sources @($s1,$s2)) |
                Should -Be (Get-PnFleetSignature -Sources @($s2,$s1))
        }
    }
}

Describe 'Assemble drains a departed stack, then retires it' {
    BeforeEach {
        $script:cfg = @{
            SeekrUrl = 'http://100.64.10.10:8001'; SeekrApiKey = 'k'
            SeekrTimeoutSeconds = 10; StateDir = "$TestDrive"
            LogDir = "$TestDrive"; BatchTargetTracks = 500; BatchMaxGB = 60
        }
        # Get-PnBatchSelection is mocked in every test below, so this is only ever
        # the object Invoke-PnAssemblePhase normalises on the way in.
        $script:ts = [PSCustomObject]@{}
    }

    It 'GATHERS from a departed stack that still has albums' {
        # THE DRAIN. Indistinguishable from ordinary gathering except in what
        # the log says -- and it is the whole reason departure is a state
        # rather than a delete.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; ts = $script:ts } {
            param($c, $ts)
            Mock Write-PnLog {}; Mock Write-PnHeartbeat {}
            Clear-PnRetired
            $script:sawRetired = @('never called')
            Mock Get-PnBatchSelection {
                $script:sawRetired = @($RetiredSources)
                [PSCustomObject]@{ Source='inventory'; Units=@(1,2)
                    Unstageable=@(); SkippedSources=@(); FaultedSources=@()
                    SkippedReasons=@{}; EmptySources=@(); SourcesAnswered=2 } }
            Invoke-PnAssemblePhase -Config $c -TransferSet $ts -Fleet (New-FakeFleet `
                -Present @('stack1') -Departed @('stack2')) `
                -Now (Get-Date) | Out-Null
            $script:sawRetired | Should -Not -Contain 'stack2'
            (Get-PnRetired).Keys | Should -Not -Contain 'stack2'
        }
    }

    It 'RETIRES a departed stack that answered and was empty' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; ts = $script:ts } {
            param($c, $ts)
            Mock Write-PnLog {}; Mock Write-PnHeartbeat {}
            Clear-PnRetired
            Mock Get-PnBatchSelection {
                [PSCustomObject]@{ Source='inventory'; Units=@()
                    Unstageable=@(); SkippedSources=@(); FaultedSources=@()
                    SkippedReasons=@{}; EmptySources=@('stack2')
                    SourcesAnswered=2 } }
            Invoke-PnAssemblePhase -Config $c -TransferSet $ts -Fleet (New-FakeFleet `
                -Present @('stack1') -Departed @('stack2')) `
                -Now (Get-Date) | Out-Null
            (Get-PnRetired)['stack2'] | Should -Be 'drained'
        }
    }

    It 'does NOT retire a departed stack that FAILED to list' {
        # UNREACHABLE IS NOT EMPTY. Reading it as empty retires a stack with
        # albums still on its disk -- the one outcome drain-first exists to
        # prevent, and the only irreversible failure in this design.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; ts = $script:ts } {
            param($c, $ts)
            Mock Write-PnLog {}; Mock Write-PnHeartbeat {}
            Clear-PnRetired
            Mock Get-PnBatchSelection {
                [PSCustomObject]@{ Source='inventory'; Units=@()
                    Unstageable=@(); SkippedSources=@('stack2')
                    FaultedSources=@(); SkippedReasons=@{stack2='refused'}
                    EmptySources=@(); SourcesAnswered=1 } }
            Invoke-PnAssemblePhase -Config $c -TransferSet $ts -Fleet (New-FakeFleet `
                -Present @('stack1') -Departed @('stack2')) `
                -Now (Get-Date) | Out-Null
            (Get-PnRetired).Keys | Should -Not -Contain 'stack2'
        }
    }

    It 'retires it on the SECOND consecutive failure, as unconfirmed' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; ts = $script:ts } {
            param($c, $ts)
            $script:lines = New-Object System.Collections.ArrayList
            Mock Write-PnLog { [void]$script:lines.Add($Message) }
            Mock Write-PnHeartbeat {}
            Clear-PnRetired
            Mock Get-PnBatchSelection {
                [PSCustomObject]@{ Source='inventory'; Units=@()
                    Unstageable=@(); SkippedSources=@('stack2')
                    FaultedSources=@(); SkippedReasons=@{stack2='refused'}
                    EmptySources=@(); SourcesAnswered=1 } }
            $fleet = New-FakeFleet -Present @('stack1') -Departed @('stack2')
            Invoke-PnAssemblePhase -Config $c -TransferSet $ts -Fleet $fleet -Now (Get-Date) | Out-Null
            (Get-PnRetired).Keys | Should -Not -Contain 'stack2'
            Invoke-PnAssemblePhase -Config $c -TransferSet $ts -Fleet $fleet -Now (Get-Date) | Out-Null
            (Get-PnRetired)['stack2'] | Should -Be 'unconfirmed'
            ($script:lines -join "`n") | Should -Match 'may still hold albums'
        }
    }

    It 'RESETS the failure counter on a successful listing' {
        # Otherwise two failures a week apart, with successful drains between
        # them, retire a healthy host that is still yielding albums.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; ts = $script:ts } {
            param($c, $ts)
            Mock Write-PnLog {}; Mock Write-PnHeartbeat {}
            Clear-PnRetired
            $fleet = New-FakeFleet -Present @('stack1') -Departed @('stack2')
            Mock Get-PnBatchSelection {
                [PSCustomObject]@{ Source='inventory'; Units=@()
                    Unstageable=@(); SkippedSources=@('stack2')
                    FaultedSources=@(); SkippedReasons=@{stack2='x'}
                    EmptySources=@(); SourcesAnswered=1 } }
            Invoke-PnAssemblePhase -Config $c -TransferSet $ts -Fleet $fleet -Now (Get-Date) | Out-Null
            Mock Get-PnBatchSelection {
                [PSCustomObject]@{ Source='inventory'; Units=@(1)
                    Unstageable=@(); SkippedSources=@(); FaultedSources=@()
                    SkippedReasons=@{}; EmptySources=@(); SourcesAnswered=2 } }
            Invoke-PnAssemblePhase -Config $c -TransferSet $ts -Fleet $fleet -Now (Get-Date) | Out-Null
            Mock Get-PnBatchSelection {
                [PSCustomObject]@{ Source='inventory'; Units=@()
                    Unstageable=@(); SkippedSources=@('stack2')
                    FaultedSources=@(); SkippedReasons=@{stack2='x'}
                    EmptySources=@(); SourcesAnswered=1 } }
            Invoke-PnAssemblePhase -Config $c -TransferSet $ts -Fleet $fleet -Now (Get-Date) | Out-Null
            (Get-PnRetired).Keys | Should -Not -Contain 'stack2'
        }
    }

    It 'does NOT retire a departed source that was never VISITED' {
        # The batch filled first and the loop broke. Nothing was learned about
        # it, and "not looked at" must never read as "empty".
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; ts = $script:ts } {
            param($c, $ts)
            Mock Write-PnLog {}; Mock Write-PnHeartbeat {}
            Clear-PnRetired
            Mock Get-PnBatchSelection {
                [PSCustomObject]@{ Source='inventory'; Units=@(1,2,3)
                    Unstageable=@(); SkippedSources=@(); FaultedSources=@()
                    SkippedReasons=@{}; EmptySources=@(); SourcesAnswered=1 } }
            Invoke-PnAssemblePhase -Config $c -TransferSet $ts -Fleet (New-FakeFleet `
                -Present @('stack1') -Departed @('stack2')) `
                -Now (Get-Date) | Out-Null
            (Get-PnRetired).Keys | Should -Not -Contain 'stack2'
        }
    }

    It 'NEVER CONTACTS a retired host again' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; ts = $script:ts } {
            param($c, $ts)
            Mock Write-PnLog {}; Mock Write-PnHeartbeat {}
            Clear-PnRetired
            Set-PnRetired -Name 'stack2' -Reason 'drained'
            $script:sawRetired = @()
            Mock Get-PnBatchSelection {
                $script:sawRetired = @($RetiredSources)
                [PSCustomObject]@{ Source='inventory'; Units=@()
                    Unstageable=@(); SkippedSources=@(); FaultedSources=@()
                    SkippedReasons=@{}; EmptySources=@(); SourcesAnswered=1 } }
            Invoke-PnAssemblePhase -Config $c -TransferSet $ts -Fleet (New-FakeFleet `
                -Present @('stack1') -Departed @('stack2')) `
                -Now (Get-Date) | Out-Null
            $script:sawRetired | Should -Contain 'stack2'
        }
    }

    It 'UN-RETIRES a stack Seekr reports present again' {
        # The ONE way back in, and it carries an explicit statement from the
        # fleet. Starting the stack is the operator gesture that means "this
        # host is mine again".
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; ts = $script:ts } {
            param($c, $ts)
            Mock Write-PnLog {}; Mock Write-PnHeartbeat {}
            Clear-PnRetired
            Set-PnRetired -Name 'stack2' -Reason 'drained'
            Mock Get-PnBatchSelection {
                [PSCustomObject]@{ Source='inventory'; Units=@()
                    Unstageable=@(); SkippedSources=@(); FaultedSources=@()
                    SkippedReasons=@{}; EmptySources=@(); SourcesAnswered=2 } }
            Invoke-PnAssemblePhase -Config $c -TransferSet $ts -Fleet (New-FakeFleet `
                -Present @('stack1','stack2') -Departed @()) `
                -Now (Get-Date) | Out-Null
            (Get-PnRetired).Keys | Should -Not -Contain 'stack2'
        }
    }

    It 'claims NOTHING about the registry when the read failed' {
        # A read that did not happen supports no claim: no source is departed,
        # drained or retired on a tick PN could not read the fleet.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; ts = $script:ts } {
            param($c, $ts)
            Mock Write-PnLog {}; Mock Write-PnHeartbeat {}
            Clear-PnRetired
            Mock Get-PnBatchSelection {
                [PSCustomObject]@{ Source='inventory'; Units=@()
                    Unstageable=@(); SkippedSources=@(); FaultedSources=@()
                    SkippedReasons=@{}; EmptySources=@('stack2')
                    SourcesAnswered=2 } }
            $fleet = New-FakeFleet -Present @('stack1') -Departed @('stack2')
            $fleet.Ok = $false
            Invoke-PnAssemblePhase -Config $c -TransferSet $ts -Fleet $fleet -Now (Get-Date) | Out-Null
            (Get-PnRetired).Keys | Should -Not -Contain 'stack2'
        }
    }

    It 'names a disabled stack AND says it is still being gathered from' {
        # An operator reading "disabled" beside a source name will assume it
        # was skipped and go looking for albums they think were stranded.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; ts = $script:ts } {
            param($c, $ts)
            $script:lines = New-Object System.Collections.ArrayList
            Mock Write-PnLog { [void]$script:lines.Add($Message) }
            Mock Write-PnHeartbeat {}
            Clear-PnRetired
            Mock Get-PnBatchSelection {
                [PSCustomObject]@{ Source='inventory'; Units=@()
                    Unstageable=@(); SkippedSources=@(); FaultedSources=@()
                    SkippedReasons=@{}; EmptySources=@(); SourcesAnswered=1 } }
            $fleet = New-FakeFleet -Present @('stack1') -Departed @()
            $fleet.Disabled = @('stack1')
            Invoke-PnAssemblePhase -Config $c -TransferSet $ts -Fleet $fleet -Now (Get-Date) | Out-Null
            $joined = $script:lines -join "`n"
            $joined | Should -Match 'stack1'
            $joined | Should -Match 'still gathering'
        }
    }

    It 'still assembles when no Fleet is supplied at all' {
        # A single-host config has no registry. Assemble must behave exactly as it
        # did before chunk 5 -- no drain bookkeeping, no retirement, no new lines.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; ts = $script:ts } {
            param($c, $ts)
            Mock Write-PnLog {}; Mock Write-PnHeartbeat {}
            Clear-PnRetired
            $script:sawRetired = @('never called')
            Mock Get-PnBatchSelection {
                $script:sawRetired = @($RetiredSources)
                [PSCustomObject]@{ Source='inventory'; Units=@()
                    Unstageable=@(); SkippedSources=@(); FaultedSources=@()
                    SkippedReasons=@{}; EmptySources=@(); SourcesAnswered=1 } }
            $r = Invoke-PnAssemblePhase -Config $c -TransferSet $ts -Now (Get-Date)
            $r.Outcome | Should -Be 'idle'
            @($script:sawRetired).Count | Should -Be 0
        }
    }
}

Describe 'Regression guards - the shape a revert would take' {
    BeforeEach {
        $script:cfg = @{
            SeekrUrl = 'http://100.64.10.10:8001'; SeekrApiKey = 'k'
            SeekrTimeoutSeconds = 10; StateDir = "$TestDrive"; LogDir = "$TestDrive"
        }
    }

    It 'the retired set is NEVER written to the fleet cache' {
        # D17's line: cache FACTS, never DECISIONS. A persisted retirement
        # outlives the thing it describes -- the control.json hazard in a new
        # place -- and would strand a returning stack silently.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Clear-PnRetired
            Set-PnRetired -Name 'stack2' -Reason 'drained'
            Mock Invoke-RestMethod { @{ workers = @() } }
            Get-PnFleet -Config $c | Out-Null
            $cache = Get-Content -LiteralPath `
                (Join-Path $c.StateDir 'fleet-cache.json') -Raw
            $cache | Should -Not -Match 'stack2'
            $cache | Should -Not -Match 'retired'
        }
    }

    It 'Remove-PnEmptySourceDirectory is NOT filtered by the fleet read' {
        # PN must go on SWEEPING a source it has retired from GATHERING:
        # retirement happens after the albums moved, and empty directories are
        # exactly what is left behind.
        InModuleScope PnPipeline {
            (Get-Command Remove-PnEmptySourceDirectory).Parameters.Keys |
                Should -Not -Contain 'RetiredSources'
        }
    }
}
