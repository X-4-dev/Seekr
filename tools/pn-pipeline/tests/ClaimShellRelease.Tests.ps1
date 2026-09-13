BeforeDiscovery {
    . "$PSScriptRoot\ClaimTestHelpers.ps1"
    $script:NoBash = ($null -eq (Get-PnTestBash))
}

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
    . "$PSScriptRoot\ClaimTestHelpers.ps1"
    $script:Bash = Get-PnTestBash

    function New-Slot {
        param([string]$Batch, [string]$Slot, [string]$Rel, [string]$Pipeline = 'pnA')
        $c = Join-Path $script:win ".pn-claim\$Pipeline\$Batch"
        New-PnTestAlbum -Path (Join-Path $c $Slot)
        if ($Rel) { [IO.File]::WriteAllText((Join-Path $c "$Slot.rel"), $Rel) }
        return $c
    }
}

Describe 'Release-family commands executed in bash' -Skip:$script:NoBash {
    BeforeEach {
        $script:win  = Join-Path $TestDrive ('r' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $script:root = ConvertTo-PnMsysPath -Path $script:win
        New-Item -ItemType Directory -Path $script:win -Force | Out-Null
        $script:sess = New-PnBashSession -Bash $script:Bash
    }

    It 'releases a slot to its original path, and to (2) when that path is held' {
        $null = New-Slot -Batch 'B1' -Slot 'a0001' -Rel 'Artist/Album'
        $null = New-Slot -Batch 'B1' -Slot 'a0002' -Rel 'Held/Album'
        New-PnTestAlbum -Path (Join-Path $script:win 'Held\Album') -Tracks @('other.mp3')
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root } {
            param($r) Get-PnReleaseCommand -Root $r -Name 'pnA' -BatchId 'B1' -Slots @('a0001', 'a0002', 'a0003') -Cap 5
        }
        $out = $script:sess.ExecuteCommand($cmd).Output
        $out | Should -Match '(^|\n)RELEASED\|1\|(\n|$)'
        $out | Should -Match '(^|\n)RELEASED\|2\| \(2\)(\n|$)'
        $out | Should -Match 'GONE\|3'
        Test-Path -LiteralPath (Join-Path $script:win 'Artist\Album\01.mp3') | Should -BeTrue
        Test-Path -LiteralPath (Join-Path $script:win 'Held\Album (2)\01.mp3') | Should -BeTrue
    }

    It 'sends a slot with no usable .rel to .pn-failed rather than guessing a path' {
        $null = New-Slot -Batch 'B1' -Slot 'a0001' -Rel ''
        $null = New-Slot -Batch 'B1' -Slot 'a0002' -Rel '../../etc'
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root } {
            param($r) Get-PnReleaseCommand -Root $r -Name 'pnA' -BatchId 'B1' -Slots @('a0001', 'a0002') -Cap 5
        }
        $out = $script:sess.ExecuteCommand($cmd).Output
        $out | Should -Match 'NOREL\|1\|\d{4}-\d{2}-\d{2}/pnA\+B1\+a0001'
        $out | Should -Match 'NOREL\|2\|'
        Test-Path -LiteralPath (Join-Path $script:win 'etc') | Should -BeFalse
    }

    It 'moves an unpullable slot to .pn-failed with its .rel' {
        $null = New-Slot -Batch 'B1' -Slot 'a0001' -Rel 'Bad/Album'
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root } {
            param($r) Get-PnFailCommand -Root $r -Name 'pnA' -BatchId 'B1' -Slots @('a0001')
        }
        $out = $script:sess.ExecuteCommand($cmd).Output
        $out | Should -Match 'MOVED\|1\|'
        $entry = @(Get-ChildItem -LiteralPath (Join-Path $script:win '.pn-failed') -Recurse -Filter 'pnA+B1+a0001.rel')
        $entry.Count | Should -Be 1
        [IO.File]::ReadAllText($entry[0].FullName) | Should -Be 'Bad/Album'
    }

    It 'reaps a stale batch: releases slots, frees committed content, keeps tombstones' {
        $c = New-Slot -Batch 'B1' -Slot 'a0001' -Rel 'Artist/Album' -Pipeline 'pnB'
        New-PnTestAlbum -Path (Join-Path $c '.committed\a0002')
        Set-PnTestDirAge -Path $c -Minutes 120
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root } {
            param($r) Get-PnReapCommand -Root $r -Other 'pnB' -BatchId 'B1' -Minutes 30 -ExpireMinutes 210 -Cap 5
        }
        $out = $script:sess.ExecuteCommand($cmd).Output
        $out | Should -Match 'RELEASED\|a0001\|'
        $out | Should -Match 'FREED\|\d+'
        $out | Should -Not -Match 'EXPIRED'
        Test-Path -LiteralPath (Join-Path $script:win 'Artist\Album\01.mp3') | Should -BeTrue
        Test-Path -LiteralPath (Join-Path $c '.committed\a0002') | Should -BeTrue
        @(Get-ChildItem -LiteralPath (Join-Path $c '.committed\a0002') -Force).Count | Should -Be 0
    }

    It 'leaves a freshly touched batch alone, unless forced' {
        $c = New-Slot -Batch 'B1' -Slot 'a0001' -Rel 'Artist/Album' -Pipeline 'pnB'
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root } {
            param($r) Get-PnReapCommand -Root $r -Other 'pnB' -BatchId 'B1' -Minutes 30 -ExpireMinutes 210 -Cap 5
        }
        $script:sess.ExecuteCommand($cmd).Output | Should -Match 'PN_FRESH'
        $forced = InModuleScope PnPipeline -Parameters @{ r = $script:root } {
            param($r) Get-PnReapCommand -Root $r -Other 'pnB' -BatchId 'B1' -Minutes 30 -ExpireMinutes 210 -Cap 5 -Force
        }
        $script:sess.ExecuteCommand($forced).Output | Should -Match 'RELEASED\|a0001'
    }

    It 'expires an empty batch directory only after the expiry window' {
        $c = Join-Path $script:win '.pn-claim\pnB\B1'
        New-Item -ItemType Directory -Path (Join-Path $c '.committed\a0001') -Force | Out-Null
        Set-PnTestDirAge -Path $c -Minutes 300
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root } {
            param($r) Get-PnReapCommand -Root $r -Other 'pnB' -BatchId 'B1' -Minutes 30 -ExpireMinutes 210 -Cap 5
        }
        $script:sess.ExecuteCommand($cmd).Output | Should -Match 'EXPIRED'
        Test-Path -LiteralPath $c | Should -BeFalse
    }

    It 'reconciles its own batches: releases slots, deletes committed content, removes directories' {
        $tok = ('b' * 32)
        New-Item -ItemType Directory -Path (Join-Path $script:win ".pn-claim\pnA\.owner-$tok") -Force | Out-Null
        $c = New-Slot -Batch 'B1' -Slot 'a0001' -Rel 'Artist/Album'
        New-PnTestAlbum -Path (Join-Path $c '.committed\a0002')
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root; t = $tok } {
            param($r, $t) Get-PnReconcileCommand -Root $r -Name 'pnA' -Token $t -Cap 5
        }
        $out = $script:sess.ExecuteCommand($cmd).Output
        $out | Should -Match 'BATCH\|B1'
        $out | Should -Match 'RELEASED\|B1/a0001\|'
        Test-Path -LiteralPath $c | Should -BeFalse
        Test-Path -LiteralPath (Join-Path $script:win ".pn-claim\pnA\.owner-$tok") | Should -BeTrue
    }

    It 'refuses to reconcile a directory another token owns' {
        New-Item -ItemType Directory -Path (Join-Path $script:win ('.pn-claim\pnA\.owner-' + ('c' * 32))) -Force | Out-Null
        $null = New-Slot -Batch 'B1' -Slot 'a0001' -Rel 'Artist/Album'
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root } {
            param($r) Get-PnReconcileCommand -Root $r -Name 'pnA' -Token ('b' * 32) -Cap 5
        }
        $script:sess.ExecuteCommand($cmd).Output | Should -Match 'PN_OWNER'
        Test-Path -LiteralPath (Join-Path $script:win '.pn-claim\pnA\B1\a0001') | Should -BeTrue
    }

    It 'lists batches, owners and failed entries, and the parser reads them' {
        $null = New-Slot -Batch 'B1' -Slot 'a0001' -Rel 'A/B' -Pipeline 'pnB'
        New-PnTestAlbum -Path (Join-Path $script:win '.pn-claim\pnB\B1\.committed\a0002')
        New-Item -ItemType Directory -Path (Join-Path $script:win '.pn-claim\pnB\.owner-abc') -Force | Out-Null
        New-Item -ItemType Directory -Path (Join-Path $script:win '.pn-failed\2026-09-01\pnB+B0+a0001') -Force | Out-Null
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root } { param($r) Get-PnClaimListCommand -Root $r }
        $out = $script:sess.ExecuteCommand($cmd).Output
        $l = InModuleScope PnPipeline -Parameters @{ o = $out } { param($o) ConvertFrom-PnClaimListing -Output $o }
        $l.Status | Should -Be 'ok'
        $l.Now | Should -BeGreaterThan 1700000000
        @($l.Batches).Count | Should -Be 1
        $l.Batches[0].Pipeline | Should -Be 'pnB'
        $l.Batches[0].Slots | Should -Be 1
        $l.Batches[0].Committed | Should -BeTrue
        @($l.Owners).Count | Should -Be 1
        $l.Owners[0].Batches | Should -Be 1
        @($l.Failed).Count | Should -Be 1
        $l.Failed[0].Date | Should -Be '2026-09-01'
    }

    It 'touches a batch directory' {
        $c = New-Slot -Batch 'B1' -Slot 'a0001' -Rel 'A/B'
        Set-PnTestDirAge -Path $c -Minutes 120
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root } { param($r) Get-PnTouchCommand -Root $r -Name 'pnA' -BatchId 'B1' }
        $script:sess.ExecuteCommand($cmd).Output | Should -Match 'PN_TOUCHED'
        ([DateTime]::UtcNow - [IO.Directory]::GetLastWriteTimeUtc($c)).TotalMinutes | Should -BeLessThan 5
    }

    It 'cleans up at the end of Pull: clears tombstones, releases unreferenced slots, keeps pending ones' {
        $c = New-Slot -Batch 'B1' -Slot 'a0003' -Rel 'Stray/Album'
        $null = New-Slot -Batch 'B1' -Slot 'a0004' -Rel 'Pending/Album'
        New-Item -ItemType Directory -Path (Join-Path $c '.committed\a0001') -Force | Out-Null
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root } {
            param($r) Get-PnClaimCleanupCommand -Root $r -Name 'pnA' -BatchId 'B1' -Done @('a0001') -Keep @('a0004') -Cap 5
        }
        $out = $script:sess.ExecuteCommand($cmd).Output
        $out | Should -Match 'CLEARED\|a0001'
        $out | Should -Match 'RELEASED\|a0003\|'
        Test-Path -LiteralPath (Join-Path $c 'a0004') | Should -BeTrue
        Test-Path -LiteralPath (Join-Path $script:win 'Stray\Album\01.mp3') | Should -BeTrue
    }

    It 'cleans up with nothing committed and nothing kept' {
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root } {
            param($r) Get-PnClaimCleanupCommand -Root $r -Name 'pnA' -BatchId 'B1' -Done @() -Keep @() -Cap 5
        }
        $script:sess.ExecuteCommand($cmd).Output | Should -Match 'PN_OK'
    }

    It 'expires .pn-failed entries older than the retention and names what it deletes' {
        $old = Join-Path $script:win '.pn-failed\2020-01-01'
        New-PnTestAlbum -Path (Join-Path $old 'pnA+B0+a0001')
        [IO.File]::WriteAllText((Join-Path $old 'pnA+B0+a0001.rel'), 'Old/Album')
        $today = (Get-Date).ToString('yyyy-MM-dd')
        New-Item -ItemType Directory -Path (Join-Path $script:win ".pn-failed\$today\x") -Force | Out-Null
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root } { param($r) Get-PnExpireFailedCommand -Root $r -Days 7 }
        $out = $script:sess.ExecuteCommand($cmd).Output
        $out | Should -Match 'REL\|2020-01-01\|Old/Album'
        $out | Should -Match 'EXPIRED\|2020-01-01\|1\|\d+'
        Test-Path -LiteralPath $old | Should -BeFalse
        Test-Path -LiteralPath (Join-Path $script:win ".pn-failed\$today") | Should -BeTrue
    }

    It 'expires a stale owner marker with no batches, and not a fresh one' {
        $b = Join-Path $script:win '.pn-claim\pnB'
        New-Item -ItemType Directory -Path (Join-Path $b '.owner-abc') -Force | Out-Null
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root } { param($r) Get-PnExpireOwnerCommand -Root $r -Other 'pnB' -Minutes 210 }
        $script:sess.ExecuteCommand($cmd).Output | Should -Not -Match 'OWNER_EXPIRED'
        Set-PnTestDirAge -Path $b -Minutes 300
        $script:sess.ExecuteCommand($cmd).Output | Should -Match 'OWNER_EXPIRED'
        Test-Path -LiteralPath $b | Should -BeFalse
    }
}
