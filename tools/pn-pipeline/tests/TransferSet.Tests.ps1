<#
    Every connection one batch needs: a transfer per source, plus one for the
    destination.

    Each is the EXISTING transfer object built over a per-endpoint projection of the
    config, so `$this.Config.CompletedPath` inside a transfer already means "this
    endpoint's" and not one transfer method signature changes. That is what keeps
    every fake transfer in the rest of this suite valid.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    # A fleet config, already normalised, pointed at the Local seam so no WinSCP and
    # no server are involved. The Local transfer reads LocalCompletedRoot rather than
    # a remote CompletedPath, so each source carries its own.
    function New-PnFleetConfig {
        $root = Join-Path $TestDrive ('set' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        return @{
            Root                   = $root
            PnInputDir             = (Join-Path $root 'in')
            MaxAlbumDisambiguation = 20
            Sources = @(
                @{ Name = 'stack1'; CompletedPath = '/completed'
                   LocalCompletedRoot = (Join-Path $root 'src1') }
                @{ Name = 'stack2'; CompletedPath = '/completed2'
                   LocalCompletedRoot = (Join-Path $root 'src2') }
            )
            Destination = @{
                MusicDownloadPath      = '/music_download'
                LocalMusicDownloadRoot = (Join-Path $root 'dest')
            }
        }
    }
}

Describe 'New-PnTransferSet' {

    BeforeEach { $script:Cfg = New-PnFleetConfig }

    It 'offers the reserved retry source first, then its configured sources in order' {
        # RETRY FIRST. A batch fills from the oldest quarantine forward, so clearing the
        # residue cannot be starved by a large backlog on the stacks -- and it is that
        # residue, on Root's volume, that lowers the ceiling for every batch. It is
        # subject to the same union-wide budget as any stack, so it cannot monopolise
        # a batch either.
        $names = InModuleScope PnPipeline -Parameters @{ c = $script:Cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try { @($set.SourceNames()) } finally { $set.Dispose() }
        }
        @($names) | Should -Be @('retry', 'stack1', 'stack2')
    }

    It 'backs the retry source with failed/, not with a remote stack' {
        # Local-backed whatever Kind the set was built with: failed\ is on this box.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:Cfg } {
            param($c)
            $c2 = @{} ; foreach ($k in $c.Keys) { $c2[$k] = $c[$k] }
            $c2['FailedDir'] = (Join-Path $c.Root 'failed')
            $c2['StateDir']  = (Join-Path $c.Root 'state')
            $set = New-PnTransferSet -Config $c2 -Kind 'Local'
            try { @($set.Source('retry').PSObject.Methods['TryGetSourceInventory']).Count }
            finally { $set.Dispose() }
        }
        $r | Should -Be 1
    }

    It 'refuses to push when the destination root is not an absolute path' {
        <#
            Path.Combine($null, 'Artist\Album') does not throw and does not return null --
            it returns 'Artist\Album'. So an unset LocalMusicDownloadRoot had the Local
            seam copy the album relative to the process's working directory, VERIFY IT
            THERE, and report success; Housekeep then deleted the staging copies.

            This is not hypothetical. On 2026-09-12 a mutation that broke
            Get-PnEndpointConfig's projection emptied that key, and three albums were
            written into tools\pn-pipeline\Artist\ and committed by accident. Every step of
            the seam succeeded, so nothing anywhere reported a problem.
        #>
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:Cfg } {
            param($c)
            $src = Join-Path $c.Root 'stage\Artist\Album'
            New-Item -ItemType Directory -Path $src -Force | Out-Null
            Set-Content -LiteralPath (Join-Path $src '01.flac') -Value 'x' -NoNewline

            # THE TEST OWNS THE WORKING DIRECTORY, because the working directory is where
            # the failure lands. Every write on this path goes through a PowerShell cmdlet,
            # so it follows Push-Location -- and without that, a run with the guard removed
            # writes into the module directory. Which is exactly how it reached a commit.
            $sandbox = Join-Path $c.Root 'cwd'
            New-Item -ItemType Directory -Path $sandbox -Force | Out-Null
            Push-Location -LiteralPath $sandbox
            try {
                $t = New-PnLocalTransfer -Config @{ LocalMusicDownloadRoot = ''
                                                    MaxAlbumDisambiguation = 20 }
                $res = $t.PushAlbum($src, 'Artist\Album')
            }
            finally { Pop-Location }

            [PSCustomObject]@{ Success = $res.Success; Reason = $res.Reason
                               Landed  = (Test-Path -LiteralPath (Join-Path $sandbox 'Artist\Album')) }
        }
        $r.Success | Should -BeFalse
        $r.Reason  | Should -Match 'absolute path'
        $r.Landed  | Should -BeFalse   # and nothing was written relative to the CWD
    }

    It 'hands each source a transfer scoped to that source' {
        $roots = InModuleScope PnPipeline -Parameters @{ c = $script:Cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                @($set.Source('stack1').Config.LocalCompletedRoot,
                  $set.Source('stack2').Config.LocalCompletedRoot)
            }
            finally { $set.Dispose() }
        }
        $roots[0] | Should -Not -Be $roots[1]
    }

    It 'scopes CompletedPath per source without touching any transfer method' {
        # The whole design in one assertion: the transfer reads
        # $this.Config.CompletedPath exactly as it always has, and gets this
        # source's because the config it holds IS this source's.
        $paths = InModuleScope PnPipeline -Parameters @{ c = $script:Cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                @($set.Source('stack1').Config.CompletedPath,
                  $set.Source('stack2').Config.CompletedPath)
            }
            finally { $set.Dispose() }
        }
        $paths | Should -Be @('/completed', '/completed2')
    }

    It 'builds a source transfer once and reuses it' {
        # Building is what opens the SSH session on the WinSCP seam. A fresh object
        # per call would pay a full handshake for every album Pull takes.
        $same = InModuleScope PnPipeline -Parameters @{ c = $script:Cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try { [object]::ReferenceEquals($set.Source('stack1'), $set.Source('stack1')) }
            finally { $set.Dispose() }
        }
        $same | Should -BeTrue
    }

    It 'does not build a transfer until it is asked for' {
        # Lazy: a batch that never touches stack2 must not open a session to it, or
        # an unreachable stack2 fails a batch that had no work there anyway.
        $counts = InModuleScope PnPipeline -Parameters @{ c = $script:Cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $before = $set.Built()
                $null = $set.Source('stack1')
                @($before, $set.Built())
            }
            finally { $set.Dispose() }
        }
        $counts | Should -Be @(0, 1)
    }

    It 'gives the destination a transfer of its own' {
        $p = InModuleScope PnPipeline -Parameters @{ c = $script:Cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try { $set.Destination().Config.MusicDownloadPath } finally { $set.Dispose() }
        }
        $p | Should -Be '/music_download'
    }

    It 'throws on an unknown source name rather than returning nothing' {
        # A manifest naming a source the config no longer has is a real state -- an
        # operator removed a stack mid-batch. Returning $null would surface it as a
        # null-reference deep inside Pull.
        {
            InModuleScope PnPipeline -Parameters @{ c = $script:Cfg } {
                param($c)
                $set = New-PnTransferSet -Config $c -Kind 'Local'
                try { $null = $set.Source('gone') } finally { $set.Dispose() }
            }
        } | Should -Throw -ExpectedMessage '*gone*'
    }

    It 'names the sources it does know when one is missing' {
        # So the operator can see the typo without opening the config.
        {
            InModuleScope PnPipeline -Parameters @{ c = $script:Cfg } {
                param($c)
                $set = New-PnTransferSet -Config $c -Kind 'Local'
                try { $null = $set.Source('gone') } finally { $set.Dispose() }
            }
        } | Should -Throw -ExpectedMessage '*stack1*'
    }

    It 'disposes every built transfer, and tolerates being disposed twice' {
        <#
            THE FIRST HALF OF THAT NAME USED TO BE ASSERTED BY NOTHING. This test only
            checked that two Dispose() calls did not throw, which is true of a Dispose that
            does nothing whatever -- mutation testing could not kill it, because there was
            no behaviour under observation.

            EndSourceScan is a no-op on the Local seam, so it leaves no trace to assert
            against. The RETRY transfer's is observable: it drops the scan index. So the
            set is asked for that one, given an index, and disposed -- and the index going
            away is the proof that Dispose actually reached the transfer it had built.
            Built() going back to zero is the proof it let go of it.
        #>
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:Cfg } {
            param($c)
            $c2 = @{} ; foreach ($k in $c.Keys) { $c2[$k] = $c[$k] }
            $c2['FailedDir'] = (Join-Path $c.Root 'failed')
            $c2['StateDir']  = (Join-Path $c.Root 'state')

            $set = New-PnTransferSet -Config $c2 -Kind 'Local'
            # Held across the Dispose: the cache is cleared, so asking the set again
            # afterwards would build a second object and prove nothing about the first.
            $t = $set.Source('retry')
            $t.BeginSourceScan()

            $before = [PSCustomObject]@{ Index = ($null -ne $t.Index); Built = $set.Built() }
            $set.Dispose()
            $after  = [PSCustomObject]@{ Index = ($null -ne $t.Index); Built = $set.Built() }
            $twice  = $true
            try { $set.Dispose() } catch { $twice = $false }

            [PSCustomObject]@{
                IndexBefore = $before.Index; BuiltBefore = $before.Built
                IndexAfter  = $after.Index;  BuiltAfter  = $after.Built
                SurvivedSecondDispose = $twice
            }
        }
        $r.IndexBefore           | Should -BeTrue    # the transfer really had a scan open
        $r.BuiltBefore           | Should -Be 1
        $r.IndexAfter            | Should -BeFalse   # Dispose reached it and ended the scan
        $r.BuiltAfter            | Should -Be 0      # and let go of it
        $r.SurvivedSecondDispose | Should -BeTrue
    }
}
