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
            # WinSCP's form: WinSCPnet 1.15 REJECTS 'ssh-ed25519 255 SHA256:<digest>'
            # (measured 2026-09-27), which the docs used to suggest, so a stack
            # declaring it must still be gatherable.
            $fleet.Sources[0].SshHostKeyFingerprint |
                Should -Be 'ssh-ed25519 255 AAA'
            $fleet.Sources[0].CompletedPath | Should -Be '/completed'
        }
    }

    It 'keeps a stack host key given in WinSCP form as it is' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod {
                @{ workers = @(
                    @{ name = 'stack1'; base_url = 'http://100.64.10.12:8265'
                       host_key = 'ssh-ed25519 255 AAA'
                       enabled = 1; departed_at = $null }
                ) } }
            (Get-PnFleet -Config $c).Sources[0].SshHostKeyFingerprint |
                Should -Be 'ssh-ed25519 255 AAA'
        }
    }

    It 'bounds the request with a timeout' {
        # Invoke-RestMethod has NO default timeout. A host that accepts the
        # connection and never answers blocks the whole pipeline for ever, and
        # this runs at the top of every Assemble.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            # ASSERTED THROUGH Should -Invoke, not by writing a captured value out of
            # the mock body. `$script:` inside a mock resolves to the mock's own scope,
            # not to the InModuleScope block's, so the captured variable read back as
            # $null here and the test failed against perfectly correct code.
            Mock Invoke-RestMethod { @{ workers = @() } }
            Get-PnFleet -Config $c | Out-Null
            Should -Invoke Invoke-RestMethod -Times 1 -ParameterFilter {
                $TimeoutSec -eq 10 }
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

    It 'does not gather from a stack in offload mode rclone, and says so once' {
        # [Offload] mode = rclone: the stack's own rclone move empties it, and
        # the operator wants PN to leave it alone. A row with no offload_mode
        # comes from a Seekr older than the column and is gathered as before.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $script:PnRcloneLogged = $null
            $script:lines = New-Object System.Collections.ArrayList
            Mock Write-PnLog { [void]$script:lines.Add($Message) }
            Mock Invoke-RestMethod {
                @{ workers = @(
                    @{ name = 'stack1'; base_url = 'http://100.64.10.12:8265'
                       host_key = 'hk'; enabled = 1; departed_at = $null
                       offload_mode = 'rclone' }
                    @{ name = 'stack2'; base_url = 'http://100.64.10.13:8265'
                       host_key = 'hk'; enabled = 1; departed_at = $null
                       offload_mode = 'pn' }
                    @{ name = 'stack3'; base_url = 'http://100.64.10.14:8265'
                       host_key = 'hk'; enabled = 1; departed_at = $null }
                ) } }
            $fleet = Get-PnFleet -Config $c
            Get-PnFleet -Config $c | Out-Null
            @($fleet.Sources | ForEach-Object { $_.Name }) | Should -Be @('stack2', 'stack3')
            $fleet.Present | Should -Not -Contain 'stack1'
            $fleet.Rclone | Should -Be @('stack1')
            @($script:lines | Where-Object { $_ -match 'stack1' }).Count | Should -Be 1
            # Built all the same, and kept aside: a batch already in flight from it
            # still needs it to pull and commit (Get-PnWorkingSources).
            @($fleet.RcloneSources | ForEach-Object { $_.Name }) | Should -Be @('stack1')
            $fleet.RcloneSources[0].SshHost | Should -Be '100.64.10.12'
        }
    }

    It 'does not drain a departed stack in offload mode rclone' {
        # Departed rows are drained, then retired. One in mode = rclone has its
        # own offload, so it is not on the drain list either.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $script:PnRcloneLogged = $null
            Mock Write-PnLog {}
            Mock Invoke-RestMethod {
                @{ workers = @(
                    @{ name = 'stack1'; base_url = 'http://100.64.10.12:8265'
                       host_key = 'hk'; enabled = 1
                       departed_at = '2026-10-19T10:00:00Z'; offload_mode = 'rclone' }
                ) } }
            $fleet = Get-PnFleet -Config $c
            $fleet.Departed | Should -Not -Contain 'stack1'
            @($fleet.Sources).Count | Should -Be 0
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

    It 'skips a worker whose base_url is not empty but cannot be parsed' {
        # THE INPUT THAT DISCRIMINATES THE SECOND GUARD. The empty-base_url test above
        # cannot: with the `IsNullOrWhiteSpace($sshHost)` guard disabled, the
        # `IsNullOrWhiteSpace($baseUrl)` guard still catches '' and the test passes, so a
        # mutation over either one SURVIVED the 2026-09-22 run. The two are individually
        # redundant for an EMPTY value -- which is a virtue on a path that decides where
        # PN connects -- and only a non-empty unparseable value reaches the second alone.
        #
        # MEASURED: '([uri]"not a url").Host' is '' without throwing, so it is the derived
        # SshHost that is empty here, not the base_url.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $script:lines = @()
            Mock Write-PnLog { $script:lines += [string]$Message }
            Mock Invoke-RestMethod {
                @{ workers = @(
                    @{ name = 'bad-url'; base_url = 'not a url'; host_key = 'hk'
                       enabled = 1; departed_at = $null }) } }
            @((Get-PnFleet -Config $c).Sources).Count | Should -Be 0
            ($script:lines -join "`n") | Should -Match 'bad-url'
        }
    }

    It 'an EMPTY fleet round-trips through the cache' {
        # The complementary branch to 'writes a cache on a successful read', which uses a
        # non-empty fleet deliberately and says why. That leaves the empty-list shortcut
        # -- `$json = '[]'` -- untested, and a mutation replacing it with $null survived.
        #
        # It matters because of what the shortcut exists for: `@() | ConvertTo-Json`
        # returns $null, which writes a zero-length file that then THROWS on the way back
        # in. That is the torn-summary-stamp shape, and it would cost the next Seekr
        # outage its fallback -- D17's fail-open failing closed in the one situation it
        # exists for.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Write-PnLog {}
            Mock Invoke-RestMethod { @{ workers = @() } }
            $fleet = Get-PnFleet -Config $c
            @($fleet.Sources).Count | Should -Be 0
            $fleet.Ok | Should -BeTrue -Because 'an empty fleet is a complete answer, not a failure'

            $path = Join-Path $c.StateDir 'fleet-cache.json'
            Test-Path -LiteralPath $path | Should -BeTrue
            $raw = [string](Get-Content -LiteralPath $path -Raw)
            # The literal, and the length: a BOM-only file would compare equal to '[]'
            # under PowerShell's culture-sensitive -eq once trimmed, and this must not
            # be defeated the way the Atomic BOM assertion was.
            $raw.Trim() | Should -Be '[]'
            # And it parses back, which is the thing the next outage depends on.
            #
            # ASSIGNED FIRST, THEN WRAPPED -- and this test got it wrong on the first
            # attempt, which is worth leaving recorded. It is the same trap the cache
            # fallback in Fleet.ps1 carries a paragraph about: ConvertFrom-Json does NOT
            # enumerate, so `@(ConvertFrom-Json ...)` collects ONE item -- the whole array
            # -- and Count reads 1 for an empty fleet. The production code was written
            # this way for exactly that reason; the test has to be too.
            $parsed = ConvertFrom-Json -InputObject $raw
            @($parsed).Count | Should -Be 0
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

    It 'FALLS BACK TO THE CACHE with a fleet of TWO, which is what a fleet is' {
        # THE SINGLE-WORKER FIXTURE ABOVE CANNOT SEE THIS, and that is the point.
        # ConvertTo-Json writes a one-element array as a bare object, which
        # round-trips cleanly. A two-element array stays an array -- and reading it
        # back with an INLINE @(ConvertFrom-Json ...) collects ONE pipeline object,
        # the whole array, so the fleet came back as a single unusable element and
        # every cache fallback threw. That is D17's fail-OPEN failing closed, in
        # exactly the outage it exists for.
        #
        # Measured against the live registry 2026-09-04, with both stacks registered.
        # No unit test in this file caught it, because every fixture had one worker.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Write-PnLog {}
            Mock Invoke-RestMethod {
                @{ workers = @(
                    @{ name = 'stack1'; base_url = 'http://100.64.10.12:8265'
                       host_key = 'hk1'; enabled = 1; departed_at = $null }
                    @{ name = 'stack2'; base_url = 'http://100.64.10.13:8265'
                       host_key = 'hk2'; enabled = 1; departed_at = $null }) } }
            Get-PnFleet -Config $c | Out-Null

            Mock Invoke-RestMethod { throw 'connection refused' }
            $fleet = Get-PnFleet -Config $c
            $fleet.Ok        | Should -BeFalse
            $fleet.FromCache | Should -BeTrue
            @($fleet.Sources).Count | Should -Be 2
            @($fleet.Sources).Name  | Should -Be @('stack1', 'stack2')
            @($fleet.Present).Count | Should -Be 2
            # Each fingerprint survives the round trip on its own source, which is
            # what the collapsed shape destroyed.
            $fleet.Sources[1].SshHostKeyFingerprint | Should -Be 'hk2'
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
            # Assemble runs to its END in the tests whose selection is non-empty --
            # disk headroom, manifest, save -- so it needs somewhere to measure and
            # somewhere to write. Without these the phase throws on fixture shape
            # rather than on anything under test.
            BatchesDir = (Join-Path "$TestDrive" 'batches')
            PnInputDir = (Join-Path "$TestDrive" 'in')
            PnOutputDir = (Join-Path "$TestDrive" 'out')
            DiskMarginGB = 0
        }
        foreach ($d in @($script:cfg.BatchesDir, $script:cfg.PnInputDir, $script:cfg.PnOutputDir)) {
            New-Item -ItemType Directory -Path $d -Force | Out-Null
        }
        # Get-PnBatchSelection is mocked in every test below, so this is only ever
        # the object Invoke-PnAssemblePhase normalises on the way in.
        $script:ts = [PSCustomObject]@{}

        # A REAL unit shape. The plan's fixtures used bare integers, which reach
        # `Measure-Object -Property TrackCount` and fail there on the fixture rather
        # than on anything the test is about.
        $script:unit = [PSCustomObject]@{
            TrackCount = 1; Bytes = 1024
            Albums = @([PSCustomObject]@{ RelPath = 'Artist\Album'; TrackCount = 1
                                          Bytes = 1024; Source = 'stack2' })
        }

        # BUILT OUT HERE AND PASSED IN, not called from inside InModuleScope: a
        # function defined in this file's BeforeAll lives in the TEST session state,
        # and InModuleScope runs in the MODULE's, where it does not exist. The symptom
        # is "The term 'New-FakeFleet' is not recognized", which reads like a typo.
        # Rebuilt per test, because several tests mutate what they are handed.
        $script:fPD   = New-FakeFleet -Present @('stack1') -Departed @('stack2')
        $script:fBoth = New-FakeFleet -Present @('stack1','stack2') -Departed @()
        $script:fP1   = New-FakeFleet -Present @('stack1') -Departed @()
    }

    It 'GATHERS from a departed stack that still has albums' {
        # THE DRAIN. Indistinguishable from ordinary gathering except in what
        # the log says -- and it is the whole reason departure is a state
        # rather than a delete.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; ts = $script:ts
                                                fPD = $script:fPD; fBoth = $script:fBoth
                                                fP1 = $script:fP1; u = $script:unit } {
            param($c, $ts, $fPD, $fBoth, $fP1, $u)
            Mock Write-PnLog {}; Mock Write-PnHeartbeat {}
            Clear-PnRetired
            $script:sawRetired = @('never called')
            Mock Get-PnBatchSelection {
                $script:sawRetired = @($RetiredSources)
                [PSCustomObject]@{ Source='inventory'; Units=@($u,$u)
                    Unstageable=@(); SkippedSources=@(); FaultedSources=@()
                    SkippedReasons=@{}; EmptySources=@(); SourcesAnswered=2
                    AnsweredSources=@("stack1","stack2") } }
            Invoke-PnAssemblePhase -Config $c -TransferSet $ts -Fleet $fPD -Now (Get-Date) | Out-Null
            $script:sawRetired | Should -Not -Contain "stack2"
            (Get-PnRetired).Keys | Should -Not -Contain 'stack2'
        }
    }

    It 'RETIRES a departed stack that answered and was empty' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; ts = $script:ts
                                                fPD = $script:fPD; fBoth = $script:fBoth
                                                fP1 = $script:fP1; u = $script:unit } {
            param($c, $ts, $fPD, $fBoth, $fP1, $u)
            Mock Write-PnLog {}; Mock Write-PnHeartbeat {}
            Clear-PnRetired
            Mock Get-PnBatchSelection {
                [PSCustomObject]@{ Source='inventory'; Units=@()
                    Unstageable=@(); SkippedSources=@(); FaultedSources=@()
                    SkippedReasons=@{}; EmptySources=@("stack2")
                    SourcesAnswered=2; AnsweredSources=@("stack1","stack2") } }
            Invoke-PnAssemblePhase -Config $c -TransferSet $ts -Fleet $fPD -Now (Get-Date) | Out-Null
            (Get-PnRetired)['stack2'] | Should -Be 'drained'
        }
    }

    It 'does NOT retire a departed stack that FAILED to list' {
        # UNREACHABLE IS NOT EMPTY. Reading it as empty retires a stack with
        # albums still on its disk -- the one outcome drain-first exists to
        # prevent, and the only irreversible failure in this design.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; ts = $script:ts
                                                fPD = $script:fPD; fBoth = $script:fBoth
                                                fP1 = $script:fP1; u = $script:unit } {
            param($c, $ts, $fPD, $fBoth, $fP1, $u)
            Mock Write-PnLog {}; Mock Write-PnHeartbeat {}
            Clear-PnRetired
            Mock Get-PnBatchSelection {
                [PSCustomObject]@{ Source='inventory'; Units=@()
                    Unstageable=@(); SkippedSources=@('stack2')
                    FaultedSources=@(); SkippedReasons=@{stack2="refused"}
                    EmptySources=@(); SourcesAnswered=1; AnsweredSources=@("stack1") } }
            Invoke-PnAssemblePhase -Config $c -TransferSet $ts -Fleet $fPD -Now (Get-Date) | Out-Null
            (Get-PnRetired).Keys | Should -Not -Contain 'stack2'
        }
    }

    It 'retires it on the SECOND consecutive failure, as unconfirmed' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; ts = $script:ts
                                                fPD = $script:fPD; fBoth = $script:fBoth
                                                fP1 = $script:fP1; u = $script:unit } {
            param($c, $ts, $fPD, $fBoth, $fP1, $u)
            $script:lines = New-Object System.Collections.ArrayList
            Mock Write-PnLog { [void]$script:lines.Add($Message) }
            Mock Write-PnHeartbeat {}
            Clear-PnRetired
            Mock Get-PnBatchSelection {
                [PSCustomObject]@{ Source='inventory'; Units=@()
                    Unstageable=@(); SkippedSources=@('stack2')
                    FaultedSources=@(); SkippedReasons=@{stack2="refused"}
                    EmptySources=@(); SourcesAnswered=1; AnsweredSources=@("stack1") } }
            $fleet = $fPD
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
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; ts = $script:ts
                                                fPD = $script:fPD; fBoth = $script:fBoth
                                                fP1 = $script:fP1; u = $script:unit } {
            param($c, $ts, $fPD, $fBoth, $fP1, $u)
            Mock Write-PnLog {}; Mock Write-PnHeartbeat {}
            Clear-PnRetired
            $fleet = $fPD
            Mock Get-PnBatchSelection {
                [PSCustomObject]@{ Source='inventory'; Units=@()
                    Unstageable=@(); SkippedSources=@('stack2')
                    FaultedSources=@(); SkippedReasons=@{stack2="x"}
                    EmptySources=@(); SourcesAnswered=1; AnsweredSources=@("stack1") } }
            Invoke-PnAssemblePhase -Config $c -TransferSet $ts -Fleet $fleet -Now (Get-Date) | Out-Null
            Mock Get-PnBatchSelection {
                [PSCustomObject]@{ Source="inventory"; Units=@($u)
                    Unstageable=@(); SkippedSources=@(); FaultedSources=@()
                    SkippedReasons=@{}; EmptySources=@(); SourcesAnswered=2
                    AnsweredSources=@("stack1","stack2") } }
            Invoke-PnAssemblePhase -Config $c -TransferSet $ts -Fleet $fleet -Now (Get-Date) | Out-Null
            Mock Get-PnBatchSelection {
                [PSCustomObject]@{ Source='inventory'; Units=@()
                    Unstageable=@(); SkippedSources=@('stack2')
                    FaultedSources=@(); SkippedReasons=@{stack2="x"}
                    EmptySources=@(); SourcesAnswered=1; AnsweredSources=@("stack1") } }
            Invoke-PnAssemblePhase -Config $c -TransferSet $ts -Fleet $fleet -Now (Get-Date) | Out-Null
            (Get-PnRetired).Keys | Should -Not -Contain 'stack2'
        }
    }

    It 'does NOT retire a departed source that was never VISITED' {
        # The batch filled first and the loop broke. Nothing was learned about
        # it, and "not looked at" must never read as "empty".
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; ts = $script:ts
                                                fPD = $script:fPD; fBoth = $script:fBoth
                                                fP1 = $script:fP1; u = $script:unit } {
            param($c, $ts, $fPD, $fBoth, $fP1, $u)
            Mock Write-PnLog {}; Mock Write-PnHeartbeat {}
            Clear-PnRetired
            Mock Get-PnBatchSelection {
                [PSCustomObject]@{ Source="inventory"; Units=@($u,$u,$u)
                    Unstageable=@(); SkippedSources=@(); FaultedSources=@()
                    SkippedReasons=@{}; EmptySources=@(); SourcesAnswered=1
                    # stack2 is in NEITHER list: the batch filled and the loop
                    # broke before reaching it. Nothing was learned.
                    AnsweredSources=@("stack1") } }
            Invoke-PnAssemblePhase -Config $c -TransferSet $ts -Fleet $fPD -Now (Get-Date) | Out-Null
            (Get-PnRetired).Keys | Should -Not -Contain 'stack2'
        }
    }

    It 'NEVER CONTACTS a retired host again' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; ts = $script:ts
                                                fPD = $script:fPD; fBoth = $script:fBoth
                                                fP1 = $script:fP1; u = $script:unit } {
            param($c, $ts, $fPD, $fBoth, $fP1, $u)
            Mock Write-PnLog {}; Mock Write-PnHeartbeat {}
            Clear-PnRetired
            Set-PnRetired -Name 'stack2' -Reason 'drained'
            $script:sawRetired = @()
            Mock Get-PnBatchSelection {
                $script:sawRetired = @($RetiredSources)
                [PSCustomObject]@{ Source='inventory'; Units=@()
                    Unstageable=@(); SkippedSources=@(); FaultedSources=@()
                    SkippedReasons=@{}; EmptySources=@(); SourcesAnswered=1; AnsweredSources=@("stack1") } }
            Invoke-PnAssemblePhase -Config $c -TransferSet $ts -Fleet $fPD -Now (Get-Date) | Out-Null
            $script:sawRetired | Should -Contain 'stack2'
        }
    }

    It 'UN-RETIRES a stack Seekr reports present again' {
        # The ONE way back in, and it carries an explicit statement from the
        # fleet. Starting the stack is the operator gesture that means "this
        # host is mine again".
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; ts = $script:ts
                                                fPD = $script:fPD; fBoth = $script:fBoth
                                                fP1 = $script:fP1; u = $script:unit } {
            param($c, $ts, $fPD, $fBoth, $fP1, $u)
            Mock Write-PnLog {}; Mock Write-PnHeartbeat {}
            Clear-PnRetired
            Set-PnRetired -Name 'stack2' -Reason 'drained'
            Mock Get-PnBatchSelection {
                [PSCustomObject]@{ Source='inventory'; Units=@()
                    Unstageable=@(); SkippedSources=@(); FaultedSources=@()
                    SkippedReasons=@{}; EmptySources=@(); SourcesAnswered=2; AnsweredSources=@("stack1") } }
            Invoke-PnAssemblePhase -Config $c -TransferSet $ts -Fleet $fBoth -Now (Get-Date) | Out-Null
            (Get-PnRetired).Keys | Should -Not -Contain 'stack2'
        }
    }

    It 'claims NOTHING about the registry when the read failed' {
        # A read that did not happen supports no claim: no source is departed,
        # drained or retired on a tick PN could not read the fleet.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; ts = $script:ts
                                                fPD = $script:fPD; fBoth = $script:fBoth
                                                fP1 = $script:fP1; u = $script:unit } {
            param($c, $ts, $fPD, $fBoth, $fP1, $u)
            Mock Write-PnLog {}; Mock Write-PnHeartbeat {}
            Clear-PnRetired
            Mock Get-PnBatchSelection {
                [PSCustomObject]@{ Source='inventory'; Units=@()
                    Unstageable=@(); SkippedSources=@(); FaultedSources=@()
                    SkippedReasons=@{}; EmptySources=@("stack2")
                    SourcesAnswered=2; AnsweredSources=@("stack1","stack2") } }
            $fleet = $fPD
            $fleet.Ok = $false
            Invoke-PnAssemblePhase -Config $c -TransferSet $ts -Fleet $fleet -Now (Get-Date) | Out-Null
            (Get-PnRetired).Keys | Should -Not -Contain 'stack2'
        }
    }

    It 'names a disabled stack AND says it is still being gathered from' {
        # An operator reading "disabled" beside a source name will assume it
        # was skipped and go looking for albums they think were stranded.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; ts = $script:ts
                                                fPD = $script:fPD; fBoth = $script:fBoth
                                                fP1 = $script:fP1; u = $script:unit } {
            param($c, $ts, $fPD, $fBoth, $fP1, $u)
            $script:lines = New-Object System.Collections.ArrayList
            Mock Write-PnLog { [void]$script:lines.Add($Message) }
            Mock Write-PnHeartbeat {}
            Clear-PnRetired
            Mock Get-PnBatchSelection {
                [PSCustomObject]@{ Source='inventory'; Units=@()
                    Unstageable=@(); SkippedSources=@(); FaultedSources=@()
                    SkippedReasons=@{}; EmptySources=@(); SourcesAnswered=1; AnsweredSources=@("stack1") } }
            $fleet = $fP1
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
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; ts = $script:ts
                                                fPD = $script:fPD; fBoth = $script:fBoth
                                                fP1 = $script:fP1; u = $script:unit } {
            param($c, $ts, $fPD, $fBoth, $fP1, $u)
            Mock Write-PnLog {}; Mock Write-PnHeartbeat {}
            Clear-PnRetired
            $script:sawRetired = @('never called')
            Mock Get-PnBatchSelection {
                $script:sawRetired = @($RetiredSources)
                [PSCustomObject]@{ Source='inventory'; Units=@()
                    Unstageable=@(); SkippedSources=@(); FaultedSources=@()
                    SkippedReasons=@{}; EmptySources=@(); SourcesAnswered=1; AnsweredSources=@("stack1") } }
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
            # A NON-EMPTY fleet, deliberately. With no workers the writer takes its
            # empty-list shortcut and the line that serialises the read is never
            # reached -- so a mutation that appended the retired set to it survived
            # this guard entirely. The guard has to exercise the path it guards.
            Mock Invoke-RestMethod {
                @{ workers = @(
                    @{ name = 'stack1'; base_url = 'http://100.64.10.12:8265'
                       host_key = 'hk'; enabled = 1; departed_at = $null }) } }
            Get-PnFleet -Config $c | Out-Null
            $cache = Get-Content -LiteralPath `
                (Join-Path $c.StateDir 'fleet-cache.json') -Raw
            # The FACTS are there...
            $cache | Should -Match 'stack1'
            # ...and the DECISIONS are not.
            $cache | Should -Not -Match 'stack2'
            $cache | Should -Not -Match 'retired'
            $cache | Should -Not -Match 'drained'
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

Describe 'Get-PnBatchSelection keeps the three states apart' {
    <#
        Against the REAL function, not a mock. The Assemble tests above verify how
        the three states are READ; nothing there could catch Get-PnBatchSelection
        producing them wrongly, because they mock it away entirely -- and it is here
        that "unreachable is not empty" is actually enforced, by a `continue` in the
        catch that keeps a throwing source out of the empty bookkeeping.

        If that distinction is lost HERE, every guard downstream is reading a lie,
        and a stack with albums still on its disk is retired. It is the only
        irreversible outcome in this design.
    #>
    BeforeEach {
        $script:cfg = @{ BatchTargetTracks = 500; BatchMaxGB = 60
                         StateDir = "$TestDrive"; LogDir = "$TestDrive" }
        $script:touched = New-Object System.Collections.ArrayList

        # BUILT OUT HERE and passed in, for the reason recorded above: a helper
        # defined in this file lives in the TEST session state, and InModuleScope
        # runs in the MODULE's.
        $script:mkSet = {
            param([hashtable]$Spec, [System.Collections.ArrayList]$Touched)
            $set = [PSCustomObject]@{ Spec = $Spec; Touched = $Touched }
            $set | Add-Member ScriptMethod SourceNames { @($this.Spec.Keys | Sort-Object) }
            $set | Add-Member ScriptMethod Dispose { }
            $set | Add-Member ScriptMethod Source {
                param([string]$Name)
                if ($null -ne $this.Touched) { [void]$this.Touched.Add($Name) }
                $want = $this.Spec[$Name]
                $t = [PSCustomObject]@{ Want = $want }
                $t | Add-Member ScriptMethod TryGetSourceInventory {
                    if ($this.Want -is [string] -and $this.Want -eq "throw") {
                        throw "connection refused"
                    }
                    return [PSCustomObject]@{ Albums = @($this.Want) }
                }
                return $t
            }
            return $set
        }
    }

    It 'puts a source that THREW in SkippedSources and NOT in EmptySources' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; mk = $script:mkSet } {
            param($c, $mk)
            $set = & $mk @{ dead = "throw"; quiet = @() } $null
            Get-PnBatchSelection -Config $c -TransferSet $set
        }
        @($r.SkippedSources) | Should -Contain 'dead'
        @($r.EmptySources)   | Should -Not -Contain 'dead'
        # ...while the source that genuinely answered with nothing IS empty.
        @($r.EmptySources)   | Should -Contain 'quiet'
        @($r.AnsweredSources) | Should -Be @('quiet')
    }

    It 'does NOT call a source empty when its albums were all UNSTAGEABLE' {
        # THE REGRESSION THIS EXISTS FOR. The host has an album; its name contains a
        # ':', which is legal on the Linux stack and unrepresentable on Windows, so
        # selection drops it and the source contributes no units. Reading that as
        # "empty" retired the stack as DRAINED and told the operator its Seekr row
        # could be deleted -- with the album still on its disk.
        #
        # Unstageable names are PERMANENT until somebody renames them at the source,
        # so this fires hardest on exactly the hosts that can never drain.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; mk = $script:mkSet } {
            param($c, $mk)
            $set = & $mk @{ stuck = @([PSCustomObject]@{
                RelPath = 'Godspeed You! Black Emperor\F#A#: Infinity'
                TrackCount = 8; Bytes = 90000000 }) } $null
            Get-PnBatchSelection -Config $c -TransferSet $set
        }
        @($r.Units).Count       | Should -Be 0            # it contributed nothing...
        @($r.Unstageable).Count | Should -BeGreaterThan 0 # ...because of THIS
        @($r.AnsweredSources)   | Should -Contain 'stuck' # it did answer
        @($r.EmptySources)      | Should -Not -Contain 'stuck'
    }

    It 'does not retire a departed stack whose albums were all unstageable' {
        # The same case carried through to the decision it used to corrupt.
        $retired = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; mk = $script:mkSet } {
            param($c, $mk)
            Clear-PnRetired
            Mock Write-PnLog { }
            $set = & $mk @{ stack2 = @([PSCustomObject]@{
                RelPath = 'Artist\Album: Deluxe'; TrackCount = 8; Bytes = 90000000 }) } $null
            $picked = Get-PnBatchSelection -Config $c -TransferSet $set
            $fleet = [PSCustomObject]@{ Ok = $true; Present = @(); Departed = @('stack2')
                                        Disabled = @(); Sources = @(); FromCache = $false
                                        Error = '' }
            Update-PnFleetDisposition -Config $c -Fleet $fleet -Picked $picked
            (Get-PnRetired)['stack2']
        }
        $retired | Should -BeNullOrEmpty
    }

    It 'reports Listed on BOTH selection routes' {
        # THE CONTRACT GUARD, and it exists because the safe reading of a
        # missing Listed is a SILENT one. Get-PnBatchSelection treats an absent
        # field as "not known to be empty", which is the right direction -- the
        # other one retires hosts that still hold albums -- but it means that
        # if a refactor ever drops Listed, retirement quietly stops happening
        # instead of breaking. Nothing in production would say so.
        #
        # So the field is pinned HERE, on both routes, where dropping it fails
        # loudly in CI. The walk route is the easy one to forget: it carries
        # the count in module state ($script:PnWalkListed) rather than in a
        # return value, exactly like PnWalkUnstageable beside it.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $album = [PSCustomObject]@{ RelPath = 'Artist\Album'; TrackCount = 3; Bytes = 3000 }

            # INVENTORY route: the transfer offers TryGetSourceInventory.
            $inv = [PSCustomObject]@{}
            $inv | Add-Member ScriptMethod TryGetSourceInventory {
                [PSCustomObject]@{ Albums = @($this.A) } } -PassThru |
                Add-Member NoteProperty A $album -PassThru | Out-Null

            # WALK route: no TryGetSourceInventory, so it descends instead.
            $walk = [PSCustomObject]@{ A = $album }
            $walk | Add-Member ScriptMethod BeginSourceScan { }
            $walk | Add-Member ScriptMethod EndSourceScan { }
            $walk | Add-Member ScriptMethod ListUnitNames { @('Artist') }
            $walk | Add-Member ScriptMethod ListUnitAlbums { param($n) @($this.A) }

            [PSCustomObject]@{
                Inventory = Get-PnSourceSelection -Config $c -Transfer $inv -Source 's1'
                Walk      = Get-PnSourceSelection -Config $c -Transfer $walk -Source 's2'
            }
        }
        $r.Inventory.Source | Should -Be 'inventory'
        $r.Walk.Source      | Should -Be 'walk'
        $r.Inventory.PSObject.Properties['Listed'] | Should -Not -BeNullOrEmpty
        $r.Walk.PSObject.Properties['Listed']      | Should -Not -BeNullOrEmpty
        # And it counts what the HOST had, not what survived selection.
        [int]$r.Inventory.Listed | Should -Be 1
        [int]$r.Walk.Listed      | Should -Be 1
    }

    It 'treats a $Picked with NO Listed field as not-known-to-be-empty' {
        # The conservative default. An older fake or an out-of-module caller produces
        # no Listed, and the safe reading is "keep listing it" -- one extra round trip,
        # against a stack retired with albums on it.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Get-PnSourceSelection {
                [PSCustomObject]@{ Source = 'inventory'; Unstageable = @(); Units = @() } }
            $set = [PSCustomObject]@{}
            $set | Add-Member ScriptMethod SourceNames { @('legacy') }
            $set | Add-Member ScriptMethod Source { param($n) [PSCustomObject]@{} }
            $set | Add-Member ScriptMethod Dispose { }
            Get-PnBatchSelection -Config $c -TransferSet $set
        }
        @($r.AnsweredSources) | Should -Contain 'legacy'
        @($r.EmptySources)    | Should -Not -Contain 'legacy'
    }

    It 'puts a source that answered with albums in NEITHER list' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; mk = $script:mkSet } {
            param($c, $mk)
            $set = & $mk @{ busy = @([PSCustomObject]@{ RelPath = 'Artist\Album'
                                                  TrackCount = 3; Bytes = 3000 }) } $null
            Get-PnBatchSelection -Config $c -TransferSet $set
        }
        @($r.EmptySources)    | Should -Not -Contain 'busy'
        @($r.SkippedSources)  | Should -Not -Contain 'busy'
        @($r.AnsweredSources) | Should -Contain 'busy'
        @($r.Units).Count     | Should -BeGreaterThan 0
    }

    It 'never opens a session to a RETIRED source' {
        # The exclusion has to happen before the transfer is asked for anything,
        # not after: a retired host may have withdrawn the key PN would present.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; mk = $script:mkSet } {
            param($c, $mk)
            $touch = New-Object System.Collections.ArrayList
            $set = & $mk @{ gone = @(); here = @() } $touch
            $sel = Get-PnBatchSelection -Config $c -TransferSet $set -RetiredSources @("gone")
            [PSCustomObject]@{ Touched = @($touch)
                               Answered = @($sel.AnsweredSources)
                               Empty = @($sel.EmptySources) }
        }
        $r.Touched  | Should -Not -Contain 'gone'
        # And it is not silently reported as drained either: a source that was never
        # contacted is in none of the three lists.
        $r.Empty    | Should -Not -Contain 'gone'
        $r.Answered | Should -Not -Contain 'gone'
        $r.Touched  | Should -Contain 'here'
    }
}

Describe 'Get-PnWorkingSources' {
    # The fleet's sources, plus any rclone-mode stack an in-flight batch still names.
    # A stack switched to mode = rclone mid-batch must not vanish under that batch's
    # Pull and commit, or its claimed albums are stranded in .pn-claim.
    BeforeAll {
        $script:fleet = [PSCustomObject]@{
            Sources       = @(@{ Name = 'pn1'; SshHost = '100.64.10.13' })
            RcloneSources = @(@{ Name = 'rc1'; SshHost = '100.64.10.12' }
                              @{ Name = 'rc2'; SshHost = '100.64.10.14' })
        }
    }

    It 'is the fleet sources alone with no batch in flight' {
        InModuleScope PnPipeline -Parameters @{ f = $script:fleet } {
            param($f)
            @(Get-PnWorkingSources -Fleet $f -Manifest $null | ForEach-Object { $_.Name }) |
                Should -Be @('pn1')
        }
    }

    It 'keeps an rclone stack the batch in flight still names, and no other' {
        InModuleScope PnPipeline -Parameters @{ f = $script:fleet } {
            param($f)
            $m = [PSCustomObject]@{ BatchId = 'B1'; Albums = @(
                [PSCustomObject]@{ RelPath = 'A'; Source = 'rc1' }
                [PSCustomObject]@{ RelPath = 'A'; Source = 'rc1' }
                [PSCustomObject]@{ RelPath = 'B'; Source = 'pn1' }
                [PSCustomObject]@{ RelPath = 'C'; Source = $script:PnRetrySource }) }
            @(Get-PnWorkingSources -Fleet $f -Manifest $m | ForEach-Object { $_.Name }) |
                Should -Be @('pn1', 'rc1')
        }
    }

    It 'is the fleet sources alone for a fleet result without RcloneSources' {
        InModuleScope PnPipeline {
            $f = [PSCustomObject]@{ Sources = @(@{ Name = 'pn1' }) }
            $m = [PSCustomObject]@{ BatchId = 'B1'; Albums = @(
                [PSCustomObject]@{ RelPath = 'A'; Source = 'rc1' }) }
            @(Get-PnWorkingSources -Fleet $f -Manifest $m | ForEach-Object { $_.Name }) |
                Should -Be @('pn1')
        }
    }

    It 'says why when the batch in flight needs an rclone stack it could not build' {
        # Built quietly otherwise -- an rclone stack may have dropped its PN host key
        # -- but a batch that still needs it would fail its Pull with only "No
        # download source named ..." to go on. Said once per batch, not every tick.
        InModuleScope PnPipeline {
            $script:PnUnbuiltLogged = $null
            $script:lines = New-Object System.Collections.ArrayList
            Mock Write-PnLog { [void]$script:lines.Add($Message) }
            $f = [PSCustomObject]@{ Sources = @(@{ Name = 'pn1' }); Rclone = @('rc3')
                                    RcloneSources = @() }
            $m = [PSCustomObject]@{ BatchId = 'B1'; Albums = @(
                [PSCustomObject]@{ RelPath = 'A\1'; Source = 'rc3' }) }
            $c = @{ LogDir = "$TestDrive" }
            Get-PnWorkingSources -Fleet $f -Manifest $m -Config $c | Out-Null
            Get-PnWorkingSources -Fleet $f -Manifest $m -Config $c | Out-Null
            @($script:lines | Where-Object { $_ -match 'rc3' -and $_ -match 'B1' }).Count |
                Should -Be 1
        }
    }
}

Describe 'New-PnCommandTransferSet' {
    It 'uses the batch it is handed instead of reading it again' {
        InModuleScope PnPipeline {
            Mock Get-PnFleet { [PSCustomObject]@{ Sources = @(); RcloneSources = @() } }
            Mock Get-PnActiveManifest { $null }
            Mock New-PnTransferSet { [PSCustomObject]@{} }
            New-PnCommandTransferSet -Config @{ SeekrUrl = 'http://x' } -Kind Local -Manifest $null |
                Out-Null
            Should -Invoke Get-PnActiveManifest -Times 0
        }
    }
}
