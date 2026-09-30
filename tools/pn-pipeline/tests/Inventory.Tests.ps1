<#
    Assemble's cost is round trips, not tree size. The bounded walk descends one top-level
    entry at a time and stops when the batch is full, which bounds it by the BATCH -- but
    it still costs one SFTP round trip per directory it touches, ~0.83s on the deployment
    link, and it had to give up oldest-first ordering to get that bound.

    A shell can answer the same question in ONE round trip -- see
    Get-PnSourceInventoryCommand, whose format is pinned in Aggregate.Tests.ps1. Tracks,
    bytes and modification time per album for the entire source, in one command. That is
    cheaper than a single directory listing, it puts one connection and one exec on the
    server instead of hundreds, and it hands back the whole picture -- so oldest-first
    selection comes back for free.

    It is not always available: an SFTP-only chroot has no shell, and a non-GNU find has no
    -printf. So it is a fast path with the walk still underneath it, and Assemble logs
    which one it used -- a silent fall back to the slow path is exactly the kind of
    regression that hides for months.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Get-PnBatchSelection' {

    BeforeEach {
        $script:root = Join-Path $TestDrive ('sel' + [guid]::NewGuid().ToString('n'))
        New-Item -ItemType Directory -Path (Join-Path $script:root 'state') -Force | Out-Null
        $script:cfg = @{
            StateDir             = (Join-Path $script:root 'state')
            # Selection writes a `cooloff` line when it skips a cooling album (2.51.0).
            LogDir               = (Join-Path $script:root 'logs')
            BatchTargetTracks    = 500
            BatchMaxGB           = 60
            MaxTransientAttempts = 3
        }

        # A transfer offering an inventory, and recording whether the walk was used too.
        # Files = -1 is "the reply did not say", the shape every pre-PN_FILES fake has.
        $script:inv = [PSCustomObject]@{ Walked = 0; Asked = 0; Albums = $null; Fail = $false
                                         Unparsed = 0; Files = -1 }
        $script:inv | Add-Member ScriptMethod BeginSourceScan { }
        $script:inv | Add-Member ScriptMethod EndSourceScan   { }
        $script:inv | Add-Member ScriptMethod TryGetSourceInventory {
            $this.Asked++
            if ($this.Fail) { return $null }
            return [PSCustomObject]@{
                Albums   = @($this.Albums)
                Unparsed = [int]$this.Unparsed
                Files    = [int]$this.Files
            }
        }
        $script:inv | Add-Member ScriptMethod ListUnitNames  { $this.Walked++; return @('W1') }
        $script:inv | Add-Member ScriptMethod ListUnitAlbums {
            param($n)
            return @([PSCustomObject]@{ RelPath = 'W1\Album'; TrackCount = 1
                                        Bytes = [long]1; LastWriteTime = (Get-Date) })
        }
    }

    It 'uses the inventory when the transfer offers one, and never walks' {
        $script:inv.Albums = @(
            [PSCustomObject]@{ RelPath = 'A\One'; TrackCount = 5; Bytes = [long]1GB
                               LastWriteTime = (Get-Date).AddDays(-1) }
        )
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $script:inv } {
            param($c, $t); Get-PnBatchSelection -Config $c -Transfer $t
        }
        $r.Source          | Should -Be 'inventory'
        @($r.Units).Count  | Should -Be 1
        $r.Units[0].Name   | Should -Be 'A'
        $script:inv.Walked | Should -Be 0 -Because 'one command replaced the whole walk'
    }

    It 'selects oldest first, which the bounded walk had to give up' {
        $script:inv.Albums = @(
            [PSCustomObject]@{ RelPath = 'New\Album'; TrackCount = 400; Bytes = [long]1GB
                               LastWriteTime = (Get-Date).AddDays(-1) }
            [PSCustomObject]@{ RelPath = 'Old\Album'; TrackCount = 400; Bytes = [long]1GB
                               LastWriteTime = (Get-Date).AddDays(-30) }
        )
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $script:inv } {
            param($c, $t); Get-PnBatchSelection -Config $c -Transfer $t
        }
        # 400 fits, 800 would exceed the 500 target, so exactly one unit is taken -- and it
        # must be the older of the two.
        @($r.Units).Count | Should -Be 1
        $r.Units[0].Name  | Should -Be 'Old'
    }

    It 'honours the cool-off on the inventory path too' {
        # A cooling unit would otherwise sit at the head of every batch.
        $script:inv.Albums = @(
            [PSCustomObject]@{ RelPath = 'Bad\Album'; TrackCount = 1; Bytes = [long]1
                               LastWriteTime = (Get-Date).AddDays(-30) }
            [PSCustomObject]@{ RelPath = 'Fine\Album'; TrackCount = 1; Bytes = [long]1
                               LastWriteTime = (Get-Date).AddDays(-1) }
        )
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            # Against the RELEASE the fixture holds (1 track, 1 byte). A counter carrying
            # no release fingerprint belongs to no album and quarantines nothing, because
            # `Artist\Album` is not unique over time.
            $rel = Get-PnAlbumRelease -TrackCount 1 -Bytes ([long]1)
            # A give-up (2.51.0): the cool-off, not a spent count, is what excludes it.
            $null = Set-PnPullGiveUp -Config $c -Key 'Bad\Album' -Release $rel
        }
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $script:inv } {
            param($c, $t); Get-PnBatchSelection -Config $c -Transfer $t
        }
        @($r.Units.Name) | Should -Be @('Fine')
    }

    It 'falls back to the walk when the inventory is unavailable' {
        $script:inv.Fail = $true
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $script:inv } {
            param($c, $t); Get-PnBatchSelection -Config $c -Transfer $t
        }
        $r.Source          | Should -Be 'walk'
        $script:inv.Walked | Should -Be 1
        @($r.Units.Name)   | Should -Be @('W1')
    }

    It 'falls back to the walk for a transfer that has no inventory method at all' {
        # The Local seam, and every fake in this suite written before the fast path existed.
        $plain = [PSCustomObject]@{ Walked = 0 }
        $plain | Add-Member ScriptMethod BeginSourceScan { }
        $plain | Add-Member ScriptMethod EndSourceScan   { }
        $plain | Add-Member ScriptMethod ListUnitNames  { $this.Walked++; return @('W1') }
        $plain | Add-Member ScriptMethod ListUnitAlbums {
            param($n)
            return @([PSCustomObject]@{ RelPath = 'W1\Album'; TrackCount = 1
                                        Bytes = [long]1; LastWriteTime = (Get-Date) })
        }
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $plain } {
            param($c, $t); Get-PnBatchSelection -Config $c -Transfer $t
        }
        $r.Source     | Should -Be 'walk'
        $plain.Walked | Should -Be 1
    }

    It 'falls back to the walk when the inventory call throws' {
        $boom = [PSCustomObject]@{ Walked = 0 }
        $boom | Add-Member ScriptMethod BeginSourceScan { }
        $boom | Add-Member ScriptMethod EndSourceScan   { }
        $boom | Add-Member ScriptMethod TryGetSourceInventory { throw 'exec channel refused' }
        $boom | Add-Member ScriptMethod ListUnitNames  { $this.Walked++; return @() }
        $boom | Add-Member ScriptMethod ListUnitAlbums { param($n) return @() }
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $boom } {
            param($c, $t); Get-PnBatchSelection -Config $c -Transfer $t
        }
        $r.Source    | Should -Be 'walk'
        $boom.Walked | Should -Be 1
    }

    It 'drives the real WinSCP seam end to end, from find output to selected units' {
        # The composition the tests above leave open: the parser, the seam method and the
        # selector are each proved against a stand-in for the other two. Production runs
        # all three together, and a shape that drifted between any two of them would pass
        # every test here and fail on the first real batch.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $sess = [PSCustomObject]@{ Commands = (New-Object System.Collections.ArrayList) }
            $sess | Add-Member ScriptMethod ExecuteCommand {
                param($cmd)
                [void]$this.Commands.Add($cmd)
                # Aggregated per album, which is what the server now returns.
                return [PSCustomObject]@{
                    ExitCode = 0; ErrorOutput = ''
                    Output = @(
                        "2|200|1700000000|/completed/Old Artist/Album",
                        "1|200|1755000000|/completed/New Artist/Album [2019]",
                        "PN_OK"
                    ) -join "`n"
                }
            }
            $sess | Add-Member ScriptMethod Dispose { }

            $t = New-PnWinScpTransfer -Config @{
                SshHost = 'h'; SshUser = 'u'; SshPassword = 'p'; AcceptAnySshHostKey = $true
                CompletedPath = '/completed'; MusicDownloadPath = '/music_download' }
            $t | Add-Member ScriptMethod OpenSession { $this.Fake }.GetNewClosure() -Force
            $t | Add-Member NoteProperty Fake $sess

            $sel = Get-PnBatchSelection -Config $c -Transfer $t
            [PSCustomObject]@{ Sel = $sel; Commands = @($sess.Commands) }
        }

        @($r.Commands).Count | Should -Be 1
        $r.Sel.Source        | Should -Be 'inventory'
        @($r.Sel.Units).Count | Should -Be 2
        # Oldest artist first, and the bracketed album survived every layer.
        $r.Sel.Units[0].Name  | Should -Be 'Old Artist'
        $r.Sel.Units[0].TrackCount | Should -Be 2
        (@($r.Sel.Units[1].Albums.RelPath)) | Should -Be @('New Artist\Album [2019]')
    }

    It 'reports an empty source as an empty inventory, not as a reason to walk it' {
        # An inventory that came back with nothing in it is a complete answer: the source
        # is empty. Walking it again would cost a round trip to learn the same thing.
        $script:inv.Albums = @()
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $script:inv } {
            param($c, $t); Get-PnBatchSelection -Config $c -Transfer $t
        }
        $r.Source          | Should -Be 'inventory'
        @($r.Units).Count  | Should -Be 0
        $script:inv.Walked | Should -Be 0
    }

    It 'still calls a genuinely empty source empty when find confirms zero files' {
        # The corroboration must not cost the ordinary drain its verdict: 0 albums and
        # 0 files agree, and this is the ONLY shape that may be read as drained.
        $script:inv.Albums = @()
        $script:inv.Files  = 0
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $script:inv } {
            param($c, $t); Get-PnBatchSelection -Config $c -Transfer $t
        }
        @($r.EmptySources).Count   | Should -Be 1
        @($r.SuspectSources).Count | Should -Be 0
    }

    It 'refuses to call a source empty when find saw files it resolved no album from' {
        # THE 2026-09-07 SHAPE. Every album over 2.147GB was dropped by the parser, so
        # a host holding nothing but box sets answered cleanly with zero albums. Read as
        # empty, that retired three live stacks as 'drained' -- permanently, in one tick.
        $script:inv.Albums = @()
        $script:inv.Files  = 299
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $script:inv } {
            param($c, $t); Get-PnBatchSelection -Config $c -Transfer $t
        }
        @($r.EmptySources).Count   | Should -Be 0 -Because 'a host with 299 files is not drained'
        @($r.SuspectSources).Count | Should -Be 1
        # And it must NOT be reported as unreachable: the host answered.
        @($r.SkippedSources).Count | Should -Be 0
        @($r.FaultedSources).Count | Should -Be 0
        # It still answered, so the fleet's never-visited rule does not apply either.
        @($r.AnsweredSources)      | Should -Be @('default')
    }

    It 'refuses to call a source empty when rows of its reply could not be read' {
        # A wire-format fault fails EVERY row, which produces the healthiest-looking
        # answer the design can receive: no albums, no error, PN_OK.
        $script:inv.Albums   = @()
        $script:inv.Files    = -1
        $script:inv.Unparsed = 5
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $script:inv } {
            param($c, $t); Get-PnBatchSelection -Config $c -Transfer $t
        }
        @($r.EmptySources).Count   | Should -Be 0
        @($r.SuspectSources).Count | Should -Be 1
    }

    It 'says WHY a source is suspect, not just that it is' {
        $script:inv.Albums = @()
        $script:inv.Files  = 299
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $script:inv } {
            param($c, $t); Get-PnBatchSelection -Config $c -Transfer $t
        }
        [string]$r.SkippedReasons['default'] | Should -Match '299 file'
    }
}
