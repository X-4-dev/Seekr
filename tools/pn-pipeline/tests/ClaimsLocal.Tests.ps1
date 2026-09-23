BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
    . "$PSScriptRoot\ClaimTestHelpers.ps1"
}

Describe 'Local claim seam' {
    BeforeEach {
        $script:win = Join-Path $TestDrive ('l' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        New-PnTestAlbum -Path (Join-Path $script:win 'Artist\One')
        New-PnTestAlbum -Path (Join-Path $script:win 'Artist\Two')
        $script:t = InModuleScope PnPipeline -Parameters @{ w = $script:win } { param($w) New-PnLocalTransfer -Config @{ LocalCompletedRoot = $w } }
        $script:tok = ('a' * 32)
        $script:items = @(
            [PSCustomObject]@{ Slot = 'a0001'; RelPath = 'Artist\One' },
            [PSCustomObject]@{ Slot = 'a0002'; RelPath = 'Artist\Two' },
            [PSCustomObject]@{ Slot = 'a0003'; RelPath = 'Nobody\Here' })
    }

    It 'reads the owner marker CASE-SENSITIVELY' {
        <#
            Tested at the unit, because it does not survive three layers: a mutation turning
            the `-cne` in Test-PnLocalOwner into `-ne` still produced an 'owner' status at
            the ClaimAlbums level, so an end-to-end assertion could not see it (2026-09-22).

            It matters because the token is what separates two boxes that wrongly share a
            PipelineName (Get-PnPipelineIdentity). Matching markers case-insensitively would
            have a box treat a DIFFERENT box's marker as its own -- and then trample its
            live claims, which is the one thing the owner marker exists to prevent.
        #>
        InModuleScope PnPipeline -Parameters @{ w = $script:win } {
            param($w)
            $dir = Join-Path $w '.pn-claim\pnA'
            New-Item -ItemType Directory -Path (Join-Path $dir ('.owner-' + ('a' * 32))) -Force | Out-Null

            $same = Test-PnLocalOwner -PipelineDir $dir -Token ('a' * 32)
            $same.Mine    | Should -BeTrue
            $same.Foreign | Should -BeNullOrEmpty

            $upper = Test-PnLocalOwner -PipelineDir $dir -Token ('A' * 32)
            $upper.Mine    | Should -BeFalse  -Because 'a token differing only in case is a DIFFERENT owner'
            $upper.Foreign | Should -Be ('.owner-' + ('a' * 32)) -Because 'and the marker that refused it must be named'
        }
    }

    It 'claims with .rel files and an owner marker' {
        $r = $script:t.ClaimAlbums('pnA', $script:tok, 'B1', $script:items)
        $r.Status | Should -Be 'ok'
        $r.Verdicts['a0001'] | Should -Be 'WON'
        $r.Verdicts['a0003'] | Should -Be 'LOST'
        [IO.File]::ReadAllText((Join-Path $script:win '.pn-claim\pnA\B1\a0001.rel')) | Should -Be 'Artist/One'
        Test-Path -LiteralPath (Join-Path $script:win ".pn-claim\pnA\.owner-$($script:tok)") | Should -BeTrue
    }

    It 'refuses a foreign owner' {
        New-Item -ItemType Directory -Path (Join-Path $script:win ('.pn-claim\pnA\.owner-' + ('f' * 32))) -Force | Out-Null
        $r = $script:t.ClaimAlbums('pnA', $script:tok, 'B1', $script:items)
        $r.Status | Should -Be 'owner'
        Test-Path -LiteralPath (Join-Path $script:win 'Artist\One') | Should -BeTrue
    }

    It 'reports NESTED, and never overwrites an existing slot' {
        New-PnTestAlbum -Path (Join-Path $script:win 'Artist\One\Live')
        $n = $script:t.ClaimAlbums('pnA', $script:tok, 'B1', @($script:items[0]))
        $n.Verdicts['a0001'] | Should -Be 'NESTED'
        New-Item -ItemType Directory -Path (Join-Path $script:win '.pn-claim\pnA\B1\a0002') -Force | Out-Null
        $f = $script:t.ClaimAlbums('pnA', $script:tok, 'B1', @($script:items[1]))
        $f.Verdicts['a0002'] | Should -Be 'FAILED'
    }

    It 'slot states, commit, and the three commit answers' {
        $null = $script:t.ClaimAlbums('pnA', $script:tok, 'B1', $script:items)
        $s = $script:t.SlotStates('pnA', 'B1', $script:items)
        $s['a0001'] | Should -Be 'SLOT'
        $s['a0003'] | Should -Be 'NONE'
        $c = $script:t.CommitAlbums('pnA', 'B1', @('a0001', 'a0004'))
        $c.Verdicts['a0001'] | Should -Be 'COMMITTED'
        $c.Verdicts['a0004'] | Should -Be 'CEDED'
        $again = $script:t.CommitAlbums('pnA', 'B1', @('a0001'))
        $again.Verdicts['a0001'] | Should -Be 'ALREADY'
        $script:t.SlotStates('pnA', 'B1', @($script:items[0]))['a0001'] | Should -Be 'TOMB'
    }

    It 'commits several slots side by side, each into its own tombstone' {
        # PowerShell variables are case-insensitive: a $K for .committed and a $k for one
        # tombstone are ONE variable, and the second slot then commits INSIDE the first
        # tombstone -- where the next clear of that tombstone deletes it. Every other test
        # here commits at most one real slot per call, which is how that went unseen.
        $null = $script:t.ClaimAlbums('pnA', $script:tok, 'B1', @($script:items[0], $script:items[1]))
        $c = $script:t.CommitAlbums('pnA', 'B1', @('a0001', 'a0002'))
        $c.Verdicts['a0001'] | Should -Be 'COMMITTED'
        $c.Verdicts['a0002'] | Should -Be 'COMMITTED'
        $k = Join-Path $script:win '.pn-claim\pnA\B1\.committed'
        @([IO.Directory]::GetDirectories($k) | ForEach-Object { [IO.Path]::GetFileName($_) } | Sort-Object) |
            Should -Be @('a0001', 'a0002')
        @(Get-ChildItem -LiteralPath (Join-Path $k 'a0001') -Force).Count | Should -Be 0
    }

    It 'releases to the original path, to (2) when held, and through an empty directory' {
        $null = $script:t.ClaimAlbums('pnA', $script:tok, 'B1', @($script:items[0], $script:items[1]))
        New-PnTestAlbum -Path (Join-Path $script:win 'Artist\One') -Tracks @('other.mp3')
        New-Item -ItemType Directory -Path (Join-Path $script:win 'Artist\Two') -Force | Out-Null
        $r = $script:t.ReleaseAlbums('pnA', 'B1', @('a0001', 'a0002'), 5)
        $r.Verdicts['a0001'].Verdict | Should -Be 'RELEASED'
        $r.Verdicts['a0001'].Extra   | Should -Be ' (2)'
        $r.Verdicts['a0002'].Extra   | Should -Be ''
        Test-Path -LiteralPath (Join-Path $script:win 'Artist\Two\01.mp3') | Should -BeTrue
    }

    It 'fails an album to .pn-failed and expires old entries' {
        $null = $script:t.ClaimAlbums('pnA', $script:tok, 'B1', @($script:items[0]))
        $f = $script:t.FailAlbums('pnA', 'B1', @('a0001'))
        $f.Verdicts['a0001'].Verdict | Should -Be 'MOVED'
        $old = Join-Path $script:win '.pn-failed\2020-01-01'
        New-PnTestAlbum -Path (Join-Path $old 'pnA+B0+a0001')
        [IO.File]::WriteAllText((Join-Path $old 'pnA+B0+a0001.rel'), 'Old/Album')
        $e = $script:t.ExpireFailed(7)
        @($e.Expired).Count | Should -Be 1
        @($e.Expired[0].RelPaths) | Should -Be @('Old/Album')
        Test-Path -LiteralPath $old | Should -BeFalse
        @(Get-ChildItem -LiteralPath (Join-Path $script:win '.pn-failed') -Directory).Count | Should -Be 1
    }

    It 'lists, reaps a stale batch keeping tombstones, and leaves a fresh one' {
        $null = $script:t.ClaimAlbums('pnB', ('b' * 32), 'B9', @($script:items[0], $script:items[1]))
        $null = $script:t.CommitAlbums('pnB', 'B9', @('a0002'))
        $c = Join-Path $script:win '.pn-claim\pnB\B9'
        $l = $script:t.ListClaims()
        $l.Batches[0].Slots | Should -Be 1
        $script:t.ReapBatch('pnB', 'B9', 30, 210, 5, $false).Status | Should -Be 'fresh'
        Set-PnTestDirAge -Path $c -Minutes 120
        $r = $script:t.ReapBatch('pnB', 'B9', 30, 210, 5, $false)
        $r.Status | Should -Be 'ok'
        @($r.Released | Where-Object Verdict -eq 'RELEASED').Count | Should -Be 1
        Test-Path -LiteralPath (Join-Path $c '.committed\a0002') | Should -BeTrue
        Test-Path -LiteralPath (Join-Path $script:win 'Artist\One\01.mp3') | Should -BeTrue
    }

    It 'reconciles its own batches and refuses a foreign owner' {
        $null = $script:t.ClaimAlbums('pnA', $script:tok, 'B1', @($script:items[0]))
        $own = $script:t.ReconcileOwn('pnA', $script:tok, 5)
        @($own.Batches) | Should -Be @('B1')
        Test-Path -LiteralPath (Join-Path $script:win 'Artist\One\01.mp3') | Should -BeTrue
        $script:t.ReconcileOwn('pnA', ('9' * 32), 5).Status | Should -Be 'owner'
    }

    It 'touches, cleans a batch, and expires a stale owner marker' {
        $null = $script:t.ClaimAlbums('pnA', $script:tok, 'B1', @($script:items[0], $script:items[1]))
        $null = $script:t.CommitAlbums('pnA', 'B1', @('a0001'))
        $c = Join-Path $script:win '.pn-claim\pnA\B1'
        Set-PnTestDirAge -Path $c -Minutes 120
        $script:t.TouchClaim('pnA', 'B1') | Should -BeTrue
        ([DateTime]::UtcNow - [IO.Directory]::GetLastWriteTimeUtc($c)).TotalMinutes | Should -BeLessThan 5
        $clean = $script:t.CleanClaimBatch('pnA', 'B1', @('a0001'), @(), 5)
        @($clean.Cleared) | Should -Be @('a0001')
        $clean.Removed | Should -BeTrue
        $b = Join-Path $script:win '.pn-claim\pnA'
        Set-PnTestDirAge -Path $b -Minutes 300
        $script:t.ExpireOwner('pnA', 210, $false) | Should -BeTrue
        Test-Path -LiteralPath $b | Should -BeFalse
    }
}

Describe 'Local claims under real concurrency (separate processes)' {
    BeforeAll {
        $script:module = (Resolve-Path "$PSScriptRoot\..\PnPipeline.psd1").Path
        $script:job = {
            param($ModulePath, $Gate, $Op, $Root, $Name, $Token, $Items)
            Import-Module $ModulePath -Force
            # Keyed by Op AND Name: the committer and the reaper both run as pnA, and one
            # shared ready file would leave Start-Pair waiting out its whole deadline.
            [IO.File]::WriteAllText("$Gate.ready-$Op-$Name", '')
            while (-not (Test-Path -LiteralPath "$Gate.go")) { Start-Sleep -Milliseconds 20 }
            $m = Get-Module PnPipeline
            if ($Op -eq 'claim') {
                $r = & $m { param($r, $n, $t, $i) Invoke-PnLocalClaim -Root $r -Name $n -Token $t -BatchId 'B1' -Items $i } $Root $Name $Token $Items
                return @($r.Verdicts.GetEnumerator() | Where-Object { $_.Value -eq 'WON' } | ForEach-Object { [string]$_.Key })
            }
            if ($Op -eq 'commit') {
                $slots = [string[]]@($Items | ForEach-Object { $_.Slot })
                $r = & $m { param($r, $n, $s) Invoke-PnLocalCommit -Root $r -Name $n -BatchId 'B1' -Slots $s } $Root $Name $slots
                return @($r.Verdicts.GetEnumerator() | ForEach-Object { "$($_.Key)=$($_.Value)" })
            }
            $r = & $m { param($r, $n) Invoke-PnLocalReap -Root $r -Other $n -BatchId 'B1' -Minutes 0 -ExpireMinutes 100000 -Cap 5 -Force } $Root $Name
            return @($r.Released | ForEach-Object { "$($_.Key)=$($_.Verdict)" })
        }

        function Start-Pair {
            param([string]$Gate, [object[]]$A, [object[]]$B)
            $j1 = Start-Job -ScriptBlock $script:job -ArgumentList (@($script:module, $Gate) + $A)
            $j2 = Start-Job -ScriptBlock $script:job -ArgumentList (@($script:module, $Gate) + $B)
            $deadline = (Get-Date).AddMinutes(2)
            while (@(Get-ChildItem -Path "$Gate.ready-*" -ErrorAction SilentlyContinue).Count -lt 2 -and (Get-Date) -lt $deadline) {
                Start-Sleep -Milliseconds 50
            }
            [IO.File]::WriteAllText("$Gate.go", '')
            $r1 = Receive-Job -Job $j1 -Wait -AutoRemoveJob
            $r2 = Receive-Job -Job $j2 -Wait -AutoRemoveJob
            return [PSCustomObject]@{ A = @($r1); B = @($r2) }
        }
    }

    It 'two claimers on the same 300 albums: each album is won exactly once and none is lost' {
        $win = Join-Path $TestDrive 'race1'
        $items = 1..300 | ForEach-Object {
            New-PnTestAlbum -Path (Join-Path $win "Artist$_\Album") -Tracks @('01.mp3') -Size 10
            [PSCustomObject]@{ Slot = ('a{0:D4}' -f $_); RelPath = "Artist$_\Album" }
        }
        $gate = Join-Path $TestDrive 'gate1'
        $r = Start-Pair -Gate $gate -A @('claim', $win, 'pnA', ('a' * 32), $items) -B @('claim', $win, 'pnB', ('b' * 32), $items)
        ($r.A.Count + $r.B.Count) | Should -Be 300
        @($r.A | Where-Object { $r.B -contains $_ }).Count | Should -Be 0
        $onDisk = @(Get-ChildItem -LiteralPath (Join-Path $win '.pn-claim') -Recurse -Filter '01.mp3').Count
        $onDisk | Should -Be 300
    }

    It 'a committer against a reaper on the same 300 slots: each slot ends committed XOR released' {
        $win = Join-Path $TestDrive 'race2'
        $items = 1..300 | ForEach-Object {
            New-PnTestAlbum -Path (Join-Path $win "Artist$_\Album") -Tracks @('01.mp3') -Size 10
            [PSCustomObject]@{ Slot = ('a{0:D4}' -f $_); RelPath = "Artist$_\Album" }
        }
        $null = InModuleScope PnPipeline -Parameters @{ w = $win; i = $items } {
            param($w, $i) Invoke-PnLocalClaim -Root $w -Name 'pnA' -Token ('a' * 32) -BatchId 'B1' -Items $i
        }
        $gate = Join-Path $TestDrive 'gate2'
        $r = Start-Pair -Gate $gate -A @('commit', $win, 'pnA', ('a' * 32), $items) -B @('reap', $win, 'pnA', ('a' * 32), $items)
        # The XOR below cannot see a committer that DIED part-way -- the reaper just releases
        # what it left -- and measured, one did (a Remove-Item on a .rel the reaper had moved).
        @($r.A).Count | Should -Be 300 -Because 'the committer must answer for every slot, not stop part-way'
        foreach ($i in $items) {
            $committed = Test-Path -LiteralPath (Join-Path $win ".pn-claim\pnA\B1\.committed\$($i.Slot)")
            $released  = Test-Path -LiteralPath (Join-Path $win "$($i.RelPath)\01.mp3")
            ($committed -xor $released) | Should -BeTrue -Because "$($i.Slot) must end in exactly one place"
        }
    }
}
