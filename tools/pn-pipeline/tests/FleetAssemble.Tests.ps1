<#
    Assemble gathers across every source, and Prune sweeps each with its own roots.

    The rule that matters most here is the design's 10.3: AN UNREACHABLE SOURCE IS
    SKIPPED, NOT EMPTY. An empty listing from a dead host is indistinguishable from a
    host with nothing to give, so a stack that quietly stops answering would halve the
    fleet's gather while every batch still looked healthy.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    # A source that lists albums, or refuses to.
    function New-PnFakeSource {
        param([string]$Name, [hashtable]$Units = @{}, [switch]$Unreachable)
        $t = [PSCustomObject]@{ Name = $Name; Units = $Units; Unreachable = [bool]$Unreachable
                                Seen = (New-Object System.Collections.ArrayList) }
        $t | Add-Member ScriptMethod BeginSourceScan { }
        $t | Add-Member ScriptMethod EndSourceScan { }
        $t | Add-Member ScriptMethod ListUnitNames {
            if ($this.Unreachable) { throw "connection refused to $($this.Name)" }
            return @($this.Units.Keys)
        }
        $t | Add-Member ScriptMethod ListUnitAlbums {
            param($n)
            if ($this.Unreachable) { throw "connection refused to $($this.Name)" }
            return @($this.Units[$n])
        }
        $t | Add-Member ScriptMethod ListRemoteChildren { param($p) [void]$this.Seen.Add($p); return @() }
        $t | Add-Member ScriptMethod RemoveRemoteDirectory { param($p) return $true }
        return $t
    }

    function New-PnFakeSet {
        param([System.Collections.Specialized.OrderedDictionary]$Sources)
        $s = [PSCustomObject]@{ Map = $Sources }
        $s | Add-Member ScriptMethod SourceNames { return @($this.Map.Keys) }
        $s | Add-Member ScriptMethod Source {
            param($n)
            if (-not $this.Map.Contains($n)) { throw "no source '$n'" }
            return $this.Map[$n]
        }
        $s | Add-Member ScriptMethod Destination { return $null }
        $s | Add-Member ScriptMethod Dispose { }
        return $s
    }

    function Invoke-PnSelect {
        param([hashtable]$Config, [object]$Set)
        return (InModuleScope PnPipeline -Parameters @{ c = $Config; s = $Set } {
            param($c, $s) Get-PnBatchSelection -Config $c -TransferSet $s
        })
    }

    $script:SelCfg = @{ BatchTargetTracks = 500; BatchMaxGB = 60; StateDir = $env:TEMP }

    function New-PnAlbumRow {
        param([string]$RelPath, [int]$Tracks = 5, [long]$Bytes = 10, [int]$DaysOld = 0)
        return [PSCustomObject]@{ RelPath = $RelPath; TrackCount = $Tracks; Bytes = $Bytes
                                  LastWriteTime = (Get-Date).AddDays(-$DaysOld) }
    }
}

Describe 'Assemble gathers from every source' {

    It 'takes albums from both sources into one batch' {
        $set = New-PnFakeSet -Sources ([ordered]@{
            stack1 = (New-PnFakeSource -Name 'stack1' -Units @{ 'A' = @((New-PnAlbumRow -RelPath 'A/One')) })
            stack2 = (New-PnFakeSource -Name 'stack2' -Units @{ 'B' = @((New-PnAlbumRow -RelPath 'B/Two')) })
        })
        $sel = Invoke-PnSelect -Config $script:SelCfg -Set $set
        $paths = @(@($sel.Units).Albums.RelPath)
        $paths | Should -Contain 'A/One'
        $paths | Should -Contain 'B/Two'
    }

    It 'tags every album with the source it came from' {
        $set = New-PnFakeSet -Sources ([ordered]@{
            stack1 = (New-PnFakeSource -Name 'stack1' -Units @{ 'A' = @((New-PnAlbumRow -RelPath 'A/One')) })
        })
        $sel = Invoke-PnSelect -Config $script:SelCfg -Set $set
        @(@($sel.Units).Albums)[0].Source | Should -Be 'stack1'
    }

    It 'SKIPS an unreachable source rather than reading it as empty' {
        $set = New-PnFakeSet -Sources ([ordered]@{
            stack1 = (New-PnFakeSource -Name 'stack1' -Units @{ 'A' = @((New-PnAlbumRow -RelPath 'A/One')) })
            stack2 = (New-PnFakeSource -Name 'stack2' -Unreachable)
        })
        $sel = Invoke-PnSelect -Config $script:SelCfg -Set $set
        @($sel.SkippedSources) | Should -Be @('stack2')
    }

    It 'still produces a batch when one source is down' {
        # A dead stack must not stop the live one's albums moving.
        $set = New-PnFakeSet -Sources ([ordered]@{
            stack1 = (New-PnFakeSource -Name 'stack1' -Units @{ 'A' = @((New-PnAlbumRow -RelPath 'A/One')) })
            stack2 = (New-PnFakeSource -Name 'stack2' -Unreachable)
        })
        $sel = Invoke-PnSelect -Config $script:SelCfg -Set $set
        @(@($sel.Units).Albums.RelPath) | Should -Contain 'A/One'
    }

    It 'reports every source down as skipped, with no units' {
        $set = New-PnFakeSet -Sources ([ordered]@{
            stack1 = (New-PnFakeSource -Name 'stack1' -Unreachable)
            stack2 = (New-PnFakeSource -Name 'stack2' -Unreachable)
        })
        $sel = Invoke-PnSelect -Config $script:SelCfg -Set $set
        @($sel.SkippedSources).Count | Should -Be 2
        @($sel.Units).Count          | Should -Be 0
    }

    It 'stops at the batch target across the union, not per source' {
        # The targets bound one PN run, which processes the whole batch regardless of
        # how many hosts it came from. Applying them per source would make a two-stack
        # fleet assemble twice the batch it was configured for.
        $big = @(1..60 | ForEach-Object { New-PnAlbumRow -RelPath "A/$_" -Tracks 10 -Bytes 10 })
        $set = New-PnFakeSet -Sources ([ordered]@{
            stack1 = (New-PnFakeSource -Name 'stack1' -Units @{ 'A' = $big })
            stack2 = (New-PnFakeSource -Name 'stack2' -Units @{ 'B' = $big })
        })
        $sel = Invoke-PnSelect -Config $script:SelCfg -Set $set
        $tracks = (@(@($sel.Units).Albums) | Measure-Object -Property TrackCount -Sum).Sum
        # One oversized unit is allowed by the existing rule; two batches' worth is not.
        $tracks | Should -BeLessOrEqual 1000
    }

    It 'tells a FAULTED source apart from an unreachable one' {
        # Every exception used to read as "unreachable", so a defect in the
        # pipeline presented as a dead stack -- for ever, since the operator's
        # response to a dead stack is to go and look at the host. The fleet is
        # still not stopped by it (one bad source must not halt the others), but
        # it is reported separately and at ERROR.
        $bug = New-PnFakeSource -Name 'stack2'
        $bug | Add-Member ScriptMethod ListUnitNames {
            throw (New-Object System.NullReferenceException 'boom')
        } -Force
        $set = New-PnFakeSet -Sources ([ordered]@{
            stack1 = (New-PnFakeSource -Name 'stack1' -Units @{ 'A' = @((New-PnAlbumRow -RelPath 'A/One')) })
            stack2 = $bug
        })
        $sel = Invoke-PnSelect -Config $script:SelCfg -Set $set
        @($sel.FaultedSources) | Should -Contain 'stack2'
        @($sel.SkippedSources) | Should -Not -Contain 'stack2'
        # and the live source still produced a batch
        @(@($sel.Units).Albums).Count | Should -Be 1
    }

    It 'still calls a genuinely unreachable source SKIPPED, not faulted' {
        $set = New-PnFakeSet -Sources ([ordered]@{
            stack1 = (New-PnFakeSource -Name 'stack1' -Units @{ 'A' = @((New-PnAlbumRow -RelPath 'A/One')) })
            stack2 = (New-PnFakeSource -Name 'stack2' -Unreachable)
        })
        $sel = Invoke-PnSelect -Config $script:SelCfg -Set $set
        @($sel.SkippedSources) | Should -Contain 'stack2'
        @($sel.FaultedSources) | Should -Not -Contain 'stack2'
    }

    It 'counts what earlier sources contributed against the LATER source budget' {
        # The sharper version of the test above, which only ever exercised the case where
        # source 1 fills the batch on its own and source 2 is never asked.
        #
        # Get-PnBoundedBatchUnit ASSIGNED the running total at the first unit of each
        # source instead of adding to it, so every source after the first measured a
        # fresh budget of its own. Here stack1 brings 300 of a 500-track target and
        # stack2 could then bring 400 more.
        $script:SelCfg2 = @{ BatchTargetTracks = 500; BatchMaxGB = 60; StateDir = $env:TEMP }
        $set = New-PnFakeSet -Sources ([ordered]@{
            stack1 = (New-PnFakeSource -Name 'stack1' -Units @{
                'A' = @(1..3 | ForEach-Object { New-PnAlbumRow -RelPath "A/$_" -Tracks 100 -Bytes 10 }) })
            stack2 = (New-PnFakeSource -Name 'stack2' -Units @{
                'B' = @((New-PnAlbumRow -RelPath 'B/1' -Tracks 100 -Bytes 10))
                'C' = @((New-PnAlbumRow -RelPath 'C/1' -Tracks 100 -Bytes 10))
                'D' = @((New-PnAlbumRow -RelPath 'D/1' -Tracks 100 -Bytes 10))
                'E' = @((New-PnAlbumRow -RelPath 'E/1' -Tracks 100 -Bytes 10)) })
        })
        $sel = Invoke-PnSelect -Config $script:SelCfg2 -Set $set
        $tracks = (@(@($sel.Units).Albums) | Measure-Object -Property TrackCount -Sum).Sum
        $tracks | Should -BeLessOrEqual 500
    }

    It 'lists every source even when the first could fill the batch on its own' {
        # It used to stop listing once the batch looked full, so a dead stack after a full
        # one cost nothing. Selection is oldest first across EVERY source now, and a later
        # source's older unit can displace the first one's, so every source is asked -- and
        # a dead one is still reported skipped rather than silently absent.
        $big = @(1..60 | ForEach-Object { New-PnAlbumRow -RelPath "A/$_" -Tracks 10 -Bytes 10 })
        $dead = New-PnFakeSource -Name 'stack2' -Unreachable
        $set = New-PnFakeSet -Sources ([ordered]@{
            stack1 = (New-PnFakeSource -Name 'stack1' -Units @{ 'A' = $big })
            stack2 = $dead
        })
        $sel = Invoke-PnSelect -Config $script:SelCfg -Set $set
        @($sel.SkippedSources) | Should -Be @('stack2')
        @(@($sel.Units).Albums).Count | Should -Be 60
    }
}

Describe 'Selection is oldest first across every source, and never overshoots' {
    <#
        One batch is filled from EVERY source's candidates merged and sorted by age, with
        the single-source rules applied once: an oversized unit only into an empty batch,
        and stop at the first unit that does not fit.

        Both source-by-source versions failed, MEASURED 2026-09-17:
          - Each source's first unit taken whole: one stack brought 90 tracks and the next
            stack's 4,000-track first unit came in anyway -- 4,090 tracks, 100GB, against
            a 100-track target.
          - Only the first source allowed to overflow: the registry sorts stacks by name,
            so a trickle of fresh albums on the first stack kept a later stack's oversized
            oldest unit, and everything queued behind it, out of batch after batch.
    #>

    BeforeAll {
        # The route production takes: one command lists the whole source.
        function New-PnFakeInventorySource {
            param([object[]]$Albums = @())
            $t = [PSCustomObject]@{ Albums = $Albums }
            $t | Add-Member ScriptMethod BeginSourceScan { }
            $t | Add-Member ScriptMethod EndSourceScan { }
            $t | Add-Member ScriptMethod TryGetSourceInventory {
                return [PSCustomObject]@{ Albums = @($this.Albums); Unparsed = 0; Files = @($this.Albums).Count }
            }
            return $t
        }
        function New-PnAgedRow {
            param([string]$RelPath, [int]$Tracks, [long]$Bytes, [int]$DaysOld)
            return [PSCustomObject]@{ RelPath = $RelPath; TrackCount = $Tracks; Bytes = $Bytes
                                      LastWriteTime = (Get-Date).AddDays(-$DaysOld) }
        }
        function Get-PnSelTotals {
            param([object]$Sel)
            $albums = @(@($Sel.Units) | ForEach-Object { @($_.Albums) })
            return [PSCustomObject]@{
                Tracks = [int](($albums | Measure-Object -Property TrackCount -Sum).Sum)
                Bytes  = [long](($albums | Measure-Object -Property Bytes -Sum).Sum)
                Paths  = @($albums | ForEach-Object { $_.RelPath })
            }
        }
        $script:Cap100 = @{ BatchTargetTracks = 100; BatchMaxGB = 140; StateDir = (Join-Path $env:TEMP 'pn-no-state-overflow') }
    }

    It 'does not add a unit that does not fit on top of an older one (tracks, inventory route)' {
        $set = New-PnFakeSet -Sources ([ordered]@{
            stack1 = (New-PnFakeInventorySource -Albums @((New-PnAgedRow 'Small\Album' 90 2GB 30)))
            stack2 = (New-PnFakeInventorySource -Albums @(
                (New-PnAgedRow 'Huge\Album 1' 2000 50GB 10), (New-PnAgedRow 'Huge\Album 2' 2000 48GB 10)))
        })
        $t = Get-PnSelTotals (Invoke-PnSelect -Config $script:Cap100 -Set $set)
        $t.Tracks | Should -BeLessOrEqual 100
        $t.Paths  | Should -Be @('Small\Album')
    }

    It 'does not add a unit that does not fit on top of an older one (tracks, walk route)' {
        $set = New-PnFakeSet -Sources ([ordered]@{
            stack1 = (New-PnFakeSource -Name 'stack1' -Units @{ 'Small' = @((New-PnAlbumRow -RelPath 'Small/Album' -Tracks 90 -Bytes 2GB -DaysOld 30)) })
            stack2 = (New-PnFakeSource -Name 'stack2' -Units @{ 'Huge' = @((New-PnAlbumRow -RelPath 'Huge/Album' -Tracks 4000 -Bytes 98GB -DaysOld 10)) })
        })
        $t = Get-PnSelTotals (Invoke-PnSelect -Config $script:Cap100 -Set $set)
        $t.Tracks | Should -BeLessOrEqual 100
        $t.Paths  | Should -Be @('Small/Album')
    }

    It 'does not add a unit that does not fit on top of an older one (GB)' {
        $set = New-PnFakeSet -Sources ([ordered]@{
            stack1 = (New-PnFakeInventorySource -Albums @((New-PnAgedRow 'Small\Album' 10 100GB 30)))
            stack2 = (New-PnFakeInventorySource -Albums @((New-PnAgedRow 'Heavy\Album' 10 60GB 10)))
        })
        $t = Get-PnSelTotals (Invoke-PnSelect -Config $script:Cap100 -Set $set)
        $t.Bytes | Should -BeLessOrEqual ([long]140GB)
        $t.Paths | Should -Be @('Small\Album')
    }

    It 'takes the OLDEST unit first whichever source it is on, alone if it is oversized' {
        # Source order used to win: stack1's newer 90 tracks went first and stack2's older
        # 4,000-track unit waited -- or, per source, came in on top.
        $set = New-PnFakeSet -Sources ([ordered]@{
            stack1 = (New-PnFakeInventorySource -Albums @((New-PnAgedRow 'Small\Album' 90 2GB 10)))
            stack2 = (New-PnFakeInventorySource -Albums @((New-PnAgedRow 'Huge\Album' 4000 98GB 30)))
        })
        $t = Get-PnSelTotals (Invoke-PnSelect -Config $script:Cap100 -Set $set)
        $t.Paths | Should -Be @('Huge\Album')
    }

    It 'a trickle on the first stack cannot starve a later stack' {
        # The simulation that sank the source-by-source fix: a fresh 12-track album on
        # downloader2 every batch, and a 165-track oldest unit on downloader3 with small
        # units behind it. Source by source, downloader3 contributed nothing, every time.
        $d3 = @((New-PnAgedRow 'Ahmad Jamal\Box' 165 4GB 30),
                (New-PnAgedRow 'Small A\Album' 10 1GB 20),
                (New-PnAgedRow 'Small B\Album' 10 1GB 19))
        $first = Get-PnSelTotals (Invoke-PnSelect -Config $script:Cap100 -Set (New-PnFakeSet -Sources ([ordered]@{
            downloader2 = (New-PnFakeInventorySource -Albums @((New-PnAgedRow 'Fresh 1\Album' 12 1GB 0)))
            downloader3 = (New-PnFakeInventorySource -Albums $d3)
        })))
        $first.Paths | Should -Be @('Ahmad Jamal\Box')

        # Ahmad Jamal pulled; the next batch takes what is left, oldest first across both.
        $second = Get-PnSelTotals (Invoke-PnSelect -Config $script:Cap100 -Set (New-PnFakeSet -Sources ([ordered]@{
            downloader2 = (New-PnFakeInventorySource -Albums @((New-PnAgedRow 'Fresh 2\Album' 12 1GB 0)))
            downloader3 = (New-PnFakeInventorySource -Albums @($d3[1], $d3[2]))
        })))
        $second.Paths | Should -Be @('Small A\Album', 'Small B\Album', 'Fresh 2\Album')
    }

    It 'interleaves sources by age rather than taking one source at a time' {
        $set = New-PnFakeSet -Sources ([ordered]@{
            stack1 = (New-PnFakeInventorySource -Albums @(
                (New-PnAgedRow 'S1 new\Album' 30 1GB 10), (New-PnAgedRow 'S1 old\Album' 30 1GB 30)))
            stack2 = (New-PnFakeInventorySource -Albums @(
                (New-PnAgedRow 'S2 new\Album' 30 1GB 20), (New-PnAgedRow 'S2 old\Album' 30 1GB 40)))
        })
        $t = Get-PnSelTotals (Invoke-PnSelect -Config $script:Cap100 -Set $set)
        # 40, 30, 20 days old = 90 tracks; the 10-day-old unit would make 120.
        $t.Paths | Should -Be @('S2 old\Album', 'S1 old\Album', 'S2 new\Album')
    }

    It 'keeps the retry source ahead of older stack units' {
        # A quarantined album's retry must not wait behind a backlog. It stays first when
        # everything else is sorted by age, as it was first in the source order before.
        $set = New-PnFakeSet -Sources ([ordered]@{
            retry  = (New-PnFakeInventorySource -Albums @((New-PnAgedRow 'Retried\Album' 10 1GB 0)))
            stack1 = (New-PnFakeInventorySource -Albums @((New-PnAgedRow 'Old\Album' 95 2GB 30)))
        })
        $t = Get-PnSelTotals (Invoke-PnSelect -Config $script:Cap100 -Set $set)
        $t.Paths | Should -Be @('Retried\Album')
    }

    It 'still takes an oversized unit on its own when the batch is empty' {
        $set = New-PnFakeSet -Sources ([ordered]@{
            stack1 = (New-PnFakeInventorySource -Albums @())
            stack2 = (New-PnFakeInventorySource -Albums @((New-PnAgedRow 'Huge\Album' 4000 98GB 30)))
        })
        $t = Get-PnSelTotals (Invoke-PnSelect -Config $script:Cap100 -Set $set)
        $t.Paths | Should -Be @('Huge\Album')
    }

    It 'a refill round does not take an oversized unit on top of what the first round won' {
        # Invoke-PnAssembleRefill passes what round one won as TracksSoFar/BytesSoFar, so
        # the batch is NOT empty and nothing may overflow it.
        $set = New-PnFakeSet -Sources ([ordered]@{
            stack1 = (New-PnFakeInventorySource -Albums @((New-PnAgedRow 'Huge\Album' 4000 98GB 30)))
        })
        $sel = InModuleScope PnPipeline -Parameters @{ c = $script:Cap100; s = $set } {
            param($c, $s) Get-PnBatchSelection -Config $c -TransferSet $s -TracksSoFar 50 -BytesSoFar ([long]1GB)
        }
        @($sel.Units).Count | Should -Be 0
    }

    It 'a refill round does not count an album the first round already won a second time' {
        # The retry source is not claimed, so a refill lists round one's retry album again.
        # It sorts first and is already inside TracksSoFar: left in, 60 won + 60 re-listed
        # does not fit 100, and the refill stopped there with room for the 30-track album.
        $set = New-PnFakeSet -Sources ([ordered]@{
            retry  = (New-PnFakeInventorySource -Albums @((New-PnAgedRow 'Retried\Album' 60 1GB 0)))
            stack1 = (New-PnFakeInventorySource -Albums @((New-PnAgedRow 'Fits\Album' 30 1GB 30)))
        })
        $sel = InModuleScope PnPipeline -Parameters @{ c = $script:Cap100; s = $set } {
            param($c, $s)
            $won = @{ (Get-PnAlbumIdentity -Source 'retry' -RelPath 'Retried\Album') = $true }
            Get-PnBatchSelection -Config $c -TransferSet $s -TracksSoFar 60 -BytesSoFar ([long]1GB) -ExcludeAlbums $won
        }
        $t = Get-PnSelTotals $sel
        $t.Paths | Should -Be @('Fits\Album')
    }

    It 'Invoke-PnAssembleRefill hands selection the albums round one won' {
        # The wiring, not just the parameter: without -ExcludeAlbums the refill above stalls.
        $set = New-PnFakeSet -Sources ([ordered]@{
            retry  = (New-PnFakeInventorySource -Albums @((New-PnAgedRow 'Retried\Album' 60 1GB 0)))
            stack1 = (New-PnFakeInventorySource -Albums @((New-PnAgedRow 'Fits\Album' 30 1GB 30)))
        })
        $paths = InModuleScope PnPipeline -Parameters @{ c = $script:Cap100; s = $set } {
            param($c, $s)
            Mock Write-PnLog { }
            Mock Test-PnDiskHeadroom { $true }
            # Every candidate wins: this test is about what is OFFERED, not the claim race.
            Mock Invoke-PnAssembleClaims { [PSCustomObject]@{ Units = @($Units); Lost = 0; Nested = 0; Refused = 0; NextSlot = $NextSlot } }
            $wonAlbum = [PSCustomObject]@{ RelPath = 'Retried\Album'; TrackCount = 60; Bytes = [long]1GB; Source = 'retry' }
            $won = @([PSCustomObject]@{ Name = 'Retried'; Albums = @($wonAlbum); TrackCount = 60; Bytes = [long]1GB; OldestWrite = (Get-Date) })
            $ctx = [PSCustomObject]@{ Held = @{}; Refused = @{} }
            $out = Invoke-PnAssembleRefill -Config $c -TransferSet $s -Won $won -BatchId 'B1' -Context $ctx -NextSlot 2 -FirstLost 1
            @(@($out) | ForEach-Object { @($_.Albums) } | ForEach-Object { $_.RelPath })
        }
        $paths | Should -Be @('Retried\Album', 'Fits\Album')
    }

    It 'Invoke-PnAssembleRefill reports its re-listing through the progress callback it is given' {
        # MEASURED 2026-09-30: a refill re-listed two storageboxes directory by directory for
        # 19 minutes with no log line and no heartbeat, because selection was called without
        # -OnProgress. Every other listing Assemble does reports every 30s and beats.
        $set = New-PnFakeSet -Sources ([ordered]@{
            stack1 = (New-PnFakeInventorySource -Albums @((New-PnAgedRow 'Fits\Album' 30 1GB 30)))
        })
        $calls = InModuleScope PnPipeline -Parameters @{ c = $script:Cap100; s = $set } {
            param($c, $s)
            Mock Write-PnLog { }
            Mock Test-PnDiskHeadroom { $true }
            Mock Invoke-PnAssembleClaims { [PSCustomObject]@{ Units = @($Units); Lost = 0; Nested = 0; Refused = 0; NextSlot = $NextSlot } }
            $script:progressCalls = 0
            $ctx = [PSCustomObject]@{ Held = @{}; Refused = @{} }
            $null = Invoke-PnAssembleRefill -Config $c -TransferSet $s -Won @() -BatchId 'B1' -Context $ctx -NextSlot 1 -FirstLost 1 `
                        -OnProgress { $script:progressCalls++ }
            $script:progressCalls
        }
        $calls | Should -BeGreaterThan 0
    }

    It 'Assemble hands the refill the same progress callback as its first listing' {
        $called = InModuleScope PnPipeline {
            $cfg = @{ BatchTargetTracks = 100; BatchMaxGB = 60; DiskMarginGB = 0; StateDir = $TestDrive; LogDir = $TestDrive }
            Mock Write-PnLog { }
            Mock Invoke-PnClaimMaintenance { [PSCustomObject]@{ Identity = $null; Capable = @{}; Refused = @{}; Held = @{}; Checked = @{}; RefusedClass = @{}; Others = @{} } }
            Mock Get-PnBatchSelection { [PSCustomObject]@{ Units = @([PSCustomObject]@{ Name = 'A'; TrackCount = 10; Bytes = [long]1MB
                                                                    Albums = @([PSCustomObject]@{ RelPath = 'A\B'; TrackCount = 10; Bytes = [long]1MB; Source = 's' }) })
                                                           SkippedSources = @(); Unstageable = @(); Source = 'inventory'; SourcesAnswered = 1 } }
            Mock Update-PnFleetDisposition { }
            Mock Test-PnDiskHeadroom { $true }
            Mock Invoke-PnAssembleClaims { [PSCustomObject]@{ Units = @(); Lost = 1; Nested = 0; Refused = 0; NextSlot = 2 } }
            Mock Invoke-PnAssembleRefill { @() }
            Mock Write-PnClaimRefusals { }
            Mock Remove-PnUnusedClaimBatch { }
            $script:PnLastShipSweep = Get-Date
            $set = [PSCustomObject]@{}
            $set | Add-Member ScriptMethod SourceNames { @('s') }
            $set | Add-Member ScriptMethod Source { param($n) [PSCustomObject]@{ Name = $n } }
            $set | Add-Member ScriptMethod Destination { $null }
            $null = Invoke-PnAssemblePhase -Config $cfg -TransferSet $set -Now (Get-Date)
            Should -Invoke Invoke-PnAssembleRefill -Times 1 -Exactly -ParameterFilter { $null -ne $OnProgress }
            $true
        }
        $called | Should -BeTrue
    }
}

Describe 'Attempt counters stay keyed on the path, not the source' {

    It 'two sources delivering one release share a counter' {
        <#
            Spec 8.5, and deliberate rather than an oversight to fix. The counter key is
            RelPath and the fingerprint is (track count + total bytes), so two stacks
            holding the SAME release produce the same key and the same fingerprint --
            which is correct: that is the duplication case, and an album failing to pull
            from one stack should not get a fresh budget of attempts merely because a
            second stack also has it.

            Keying counters on (Source, RelPath) would give an unpullable album N times
            the attempts on an N-stack fleet, which is exactly the retry amplification
            the counters exist to bound.
        #>
        $a = InModuleScope PnPipeline { Get-PnAlbumRelease -TrackCount 12 -Bytes 100 }
        $b = InModuleScope PnPipeline { Get-PnAlbumRelease -TrackCount 12 -Bytes 100 }
        $a | Should -Be $b
    }

    It 'two sources delivering DIFFERENT releases of one path do not share a counter' {
        # The other half: same path, different content, so the fingerprint differs and
        # one release's exhausted counter cannot hide the other for ever.
        $a = InModuleScope PnPipeline { Get-PnAlbumRelease -TrackCount 12 -Bytes 100 }
        $b = InModuleScope PnPipeline { Get-PnAlbumRelease -TrackCount 9  -Bytes 80 }
        $a | Should -Not -Be $b
    }
}

Describe 'Prune sweeps each source with its own roots' {

    It 'descends only the roots that source actually contributed' {
        # DeepRoots was one flat list. Handing stack2's roots to stack1 makes the sweep
        # descend directories that stack never had.
        $one = New-PnFakeSource -Name 'stack1' -Units @{ 'A' = @(); 'B' = @() }
        $two = New-PnFakeSource -Name 'stack2' -Units @{ 'A' = @(); 'B' = @() }
        $set = New-PnFakeSet -Sources ([ordered]@{ stack1 = $one; stack2 = $two })

        $null = InModuleScope PnPipeline -Parameters @{ s = $set } {
            param($s)
            Remove-PnEmptySourceDirectory -TransferSet $s -DeepRoots @{ stack1 = @('A'); stack2 = @('B') }
        }
        @($one.Seen) | Should -Contain 'A'
        @($two.Seen) | Should -Contain 'B'
    }

    It 'skips an unreachable source instead of failing the sweep' {
        # Housekeeping must never be the thing that fails a batch whose albums all
        # shipped. Same rule as Assemble: skipped, and said out loud.
        $one = New-PnFakeSource -Name 'stack1' -Units @{ 'A' = @() }
        $two = New-PnFakeSource -Name 'stack2' -Unreachable
        $set = New-PnFakeSet -Sources ([ordered]@{ stack1 = $one; stack2 = $two })

        $r = InModuleScope PnPipeline -Parameters @{ s = $set } {
            param($s)
            Remove-PnEmptySourceDirectory -TransferSet $s -DeepRoots @{ stack1 = @('A') }
        }
        @($r.Skipped) | Should -Be @('stack2')
        $r.Removed    | Should -Be 1
    }

    It 'sums what every source reclaimed' {
        $one = New-PnFakeSource -Name 'stack1' -Units @{ 'A' = @() }
        $two = New-PnFakeSource -Name 'stack2' -Units @{ 'B' = @() }
        $set = New-PnFakeSet -Sources ([ordered]@{ stack1 = $one; stack2 = $two })

        $r = InModuleScope PnPipeline -Parameters @{ s = $set } {
            param($s)
            Remove-PnEmptySourceDirectory -TransferSet $s -DeepRoots @{ stack1 = @('A'); stack2 = @('B') }
        }
        $r.Removed | Should -Be 2
    }
}
