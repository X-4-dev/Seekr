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
        param([string]$RelPath, [int]$Tracks = 5, [long]$Bytes = 10)
        return [PSCustomObject]@{ RelPath = $RelPath; TrackCount = $Tracks; Bytes = $Bytes
                                  LastWriteTime = (Get-Date) }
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

    It 'does not open a session to a source the batch has no room for' {
        # The laziness that makes a dead stack cost nothing when the batch is full.
        $big = @(1..60 | ForEach-Object { New-PnAlbumRow -RelPath "A/$_" -Tracks 10 -Bytes 10 })
        $dead = New-PnFakeSource -Name 'stack2' -Unreachable
        $set = New-PnFakeSet -Sources ([ordered]@{
            stack1 = (New-PnFakeSource -Name 'stack1' -Units @{ 'A' = $big })
            stack2 = $dead
        })
        $sel = Invoke-PnSelect -Config $script:SelCfg -Set $set
        # Never reached, so never reported as skipped either.
        @($sel.SkippedSources).Count | Should -Be 0
    }
}

Describe 'A later source cannot push the batch past its limits' {
    <#
        "Always take at least one unit" exists so an artist bigger than the whole batch is
        processed on its own rather than never. It is a rule about an EMPTY BATCH.

        It was applied PER SOURCE: every source's first unit was taken whole, however little
        room the earlier sources had left. MEASURED 2026-09-17, reproduced here: with a
        100-track target, one stack brought 90 tracks and the next stack's first unit came
        in whole, for a 4,090-track, 100GB batch. The comment in Get-PnBoundedBatchUnit
        claimed that unit "cannot be the unit that overflows it by itself". It could.

        A single source has always stopped at the first unit that does not fit, which can
        make a small batch. After the fix, several sources behave the same way.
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

    It 'the inventory route leaves out a later source''s first unit when it does not fit (tracks)' {
        $set = New-PnFakeSet -Sources ([ordered]@{
            stack1 = (New-PnFakeInventorySource -Albums @((New-PnAgedRow 'Small\Album' 90 2GB 10)))
            stack2 = (New-PnFakeInventorySource -Albums @(
                (New-PnAgedRow 'Huge\Album 1' 2000 50GB 30), (New-PnAgedRow 'Huge\Album 2' 2000 48GB 30)))
        })
        $t = Get-PnSelTotals (Invoke-PnSelect -Config $script:Cap100 -Set $set)
        $t.Tracks | Should -BeLessOrEqual 100
        $t.Paths  | Should -Be @('Small\Album')
    }

    It 'the walk route leaves out a later source''s first unit when it does not fit (tracks)' {
        $set = New-PnFakeSet -Sources ([ordered]@{
            stack1 = (New-PnFakeSource -Name 'stack1' -Units @{ 'Small' = @((New-PnAlbumRow -RelPath 'Small/Album' -Tracks 90 -Bytes 2GB)) })
            stack2 = (New-PnFakeSource -Name 'stack2' -Units @{ 'Huge' = @((New-PnAlbumRow -RelPath 'Huge/Album' -Tracks 4000 -Bytes 98GB)) })
        })
        $t = Get-PnSelTotals (Invoke-PnSelect -Config $script:Cap100 -Set $set)
        $t.Tracks | Should -BeLessOrEqual 100
        $t.Paths  | Should -Be @('Small/Album')
    }

    It 'leaves out a later source''s first unit when it does not fit (GB)' {
        $set = New-PnFakeSet -Sources ([ordered]@{
            stack1 = (New-PnFakeInventorySource -Albums @((New-PnAgedRow 'Small\Album' 10 100GB 10)))
            stack2 = (New-PnFakeInventorySource -Albums @((New-PnAgedRow 'Heavy\Album' 10 60GB 30)))
        })
        $t = Get-PnSelTotals (Invoke-PnSelect -Config $script:Cap100 -Set $set)
        $t.Bytes | Should -BeLessOrEqual ([long]140GB)
        $t.Paths | Should -Be @('Small\Album')
    }

    It 'still takes an oversized unit on its own when the batch is empty, whichever source it is on' {
        # The rule the fix must keep: an artist bigger than the batch is still processed.
        # stack1 has nothing, so stack2's unit is the first thing in the batch.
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
