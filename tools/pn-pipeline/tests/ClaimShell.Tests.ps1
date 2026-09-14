<#
    The claim commands RUN, in Git Bash, against a real directory tree. String tests say a
    command contains the right words; only running it says the words do the right thing --
    a missing `;` in a joined one-liner is invisible to every string test and fatal on a
    server. MSYS rename semantics are not Linux's (verify-claims.ps1 is the authority for
    that), but syntax, quoting, sentinels and verdict flow are identical.
#>

BeforeDiscovery {
    . "$PSScriptRoot\ClaimTestHelpers.ps1"
    $script:NoBash = ($null -eq (Get-PnTestBash))
}

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
    . "$PSScriptRoot\ClaimTestHelpers.ps1"
    $script:Bash = Get-PnTestBash
}

Describe 'Claim commands executed in bash' -Skip:$script:NoBash {
    BeforeEach {
        $script:win  = Join-Path $TestDrive ('r' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $script:root = ConvertTo-PnMsysPath -Path $script:win
        New-Item -ItemType Directory -Path $script:win -Force | Out-Null
        $script:sess = New-PnBashSession -Bash $script:Bash
        $script:tok  = ('b' * 32)
    }

    It 'passes the capability probe' {
        $cmd = InModuleScope PnPipeline { Get-PnClaimCapabilityCommand }
        $script:sess.ExecuteCommand($cmd).Output | Should -Match 'PN_CLAIM_CAP_OK'
    }

    It 'claims albums into numbered slots with their .rel, and reports LOST for a missing one' {
        New-PnTestAlbum -Path (Join-Path $script:win 'Artist\One')
        New-PnTestAlbum -Path (Join-Path $script:win "Guns N' Roses\Appetite")
        $items = @(
            [PSCustomObject]@{ Slot = 'a0001'; RelPath = 'Artist\One' },
            [PSCustomObject]@{ Slot = 'a0002'; RelPath = "Guns N' Roses\Appetite" },
            [PSCustomObject]@{ Slot = 'a0003'; RelPath = 'Nobody\Here' })
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root; t = $script:tok; i = $items } {
            param($r, $t, $i) Get-PnClaimCommand -Root $r -Name 'pnA' -Token $t -BatchId 'B1' -Items $i
        }
        $out = $script:sess.ExecuteCommand($cmd).Output
        $out | Should -Match '(^|\n)WON\|1(\n|$)'
        $out | Should -Match '(^|\n)WON\|2(\n|$)'
        $out | Should -Match '(^|\n)LOST\|3(\n|$)'
        $out | Should -Match 'PN_OK'
        $c = Join-Path $script:win '.pn-claim\pnA\B1'
        Test-Path -LiteralPath (Join-Path $c 'a0001\01.mp3') | Should -BeTrue
        [IO.File]::ReadAllText((Join-Path $c 'a0002.rel')) | Should -Be "Guns N' Roses/Appetite"
        Test-Path -LiteralPath (Join-Path $script:win 'Artist\One') | Should -BeFalse
        Test-Path -LiteralPath (Join-Path $script:win ".pn-claim\pnA\.owner-$($script:tok)") | Should -BeTrue
    }

    It 'refuses to claim for a pipeline directory owned by another token' {
        New-PnTestAlbum -Path (Join-Path $script:win 'Artist\One')
        New-Item -ItemType Directory -Path (Join-Path $script:win ('.pn-claim\pnA\.owner-' + ('c' * 32))) -Force | Out-Null
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root; t = $script:tok } {
            param($r, $t)
            Get-PnClaimCommand -Root $r -Name 'pnA' -Token $t -BatchId 'B1' -Items @([PSCustomObject]@{ Slot = 'a0001'; RelPath = 'Artist\One' })
        }
        $out = $script:sess.ExecuteCommand($cmd).Output
        $out | Should -Match ('PN_OWNER\|\.owner-' + ('c' * 32))
        Test-Path -LiteralPath (Join-Path $script:win 'Artist\One') | Should -BeTrue
    }

    It 'recreates an owner marker a reaper expired' {
        New-PnTestAlbum -Path (Join-Path $script:win 'Artist\One')
        New-Item -ItemType Directory -Path (Join-Path $script:win '.pn-claim\pnA') -Force | Out-Null
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root; t = $script:tok } {
            param($r, $t)
            Get-PnClaimCommand -Root $r -Name 'pnA' -Token $t -BatchId 'B1' -Items @([PSCustomObject]@{ Slot = 'a0001'; RelPath = 'Artist\One' })
        }
        $script:sess.ExecuteCommand($cmd).Output | Should -Match 'WON\|1'
    }

    It 'reports NESTED for a directory that still holds an album beneath it' {
        New-PnTestAlbum -Path (Join-Path $script:win 'Solo')
        New-PnTestAlbum -Path (Join-Path $script:win 'Solo\Live')
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root; t = $script:tok } {
            param($r, $t)
            Get-PnClaimCommand -Root $r -Name 'pnA' -Token $t -BatchId 'B1' -Items @([PSCustomObject]@{ Slot = 'a0001'; RelPath = 'Solo' })
        }
        $script:sess.ExecuteCommand($cmd).Output | Should -Match 'NESTED\|1'
        Test-Path -LiteralPath (Join-Path $script:win 'Solo\Live\01.mp3') | Should -BeTrue
    }

    It 'claims a flat parent once its in-batch child has been claimed first' {
        New-PnTestAlbum -Path (Join-Path $script:win 'Solo')
        New-PnTestAlbum -Path (Join-Path $script:win 'Solo\Live')
        $items = @(
            [PSCustomObject]@{ Slot = 'a0001'; RelPath = 'Solo\Live' },
            [PSCustomObject]@{ Slot = 'a0002'; RelPath = 'Solo' })
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root; t = $script:tok; i = $items } {
            param($r, $t, $i) Get-PnClaimCommand -Root $r -Name 'pnA' -Token $t -BatchId 'B1' -Items $i
        }
        $out = $script:sess.ExecuteCommand($cmd).Output
        $out | Should -Match 'WON\|1'
        $out | Should -Match 'WON\|2'
    }

    It 'never overwrites an existing slot or its .rel' {
        New-PnTestAlbum -Path (Join-Path $script:win 'Artist\One')
        $c = Join-Path $script:win '.pn-claim\pnA\B1'
        New-Item -ItemType Directory -Path (Join-Path $c 'a0001') -Force | Out-Null
        [IO.File]::WriteAllText((Join-Path $c 'a0001.rel'), 'Keep/This')
        New-Item -ItemType Directory -Path (Join-Path $script:win ".pn-claim\pnA\.owner-$($script:tok)") -Force | Out-Null
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root; t = $script:tok } {
            param($r, $t)
            Get-PnClaimCommand -Root $r -Name 'pnA' -Token $t -BatchId 'B1' -Items @([PSCustomObject]@{ Slot = 'a0001'; RelPath = 'Artist\One' })
        }
        $script:sess.ExecuteCommand($cmd).Output | Should -Match 'FAILED\|1'
        [IO.File]::ReadAllText((Join-Path $c 'a0001.rel')) | Should -Be 'Keep/This'
    }

    It 'reports slot states' {
        New-PnTestAlbum -Path (Join-Path $script:win 'Origin\Album')
        $c = Join-Path $script:win '.pn-claim\pnA\B1'
        New-Item -ItemType Directory -Path (Join-Path $c 'a0001') -Force | Out-Null
        New-Item -ItemType Directory -Path (Join-Path $c '.committed\a0002') -Force | Out-Null
        $items = @(
            [PSCustomObject]@{ Slot = 'a0001'; RelPath = 'X\Y' },
            [PSCustomObject]@{ Slot = 'a0002'; RelPath = 'X\Z' },
            [PSCustomObject]@{ Slot = 'a0003'; RelPath = 'Origin\Album' },
            [PSCustomObject]@{ Slot = 'a0004'; RelPath = 'Gone\Away' })
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root; i = $items } {
            param($r, $i) Get-PnSlotStateCommand -Root $r -Name 'pnA' -BatchId 'B1' -Items $i
        }
        $out = $script:sess.ExecuteCommand($cmd).Output
        $out | Should -Match 'SLOT\|1'
        $out | Should -Match 'TOMB\|2'
        $out | Should -Match 'ORIGIN\|3'
        $out | Should -Match 'NONE\|4'
    }

    It 'commits: moves to .committed, empties it, and answers ALREADY and CEDED' {
        $c = Join-Path $script:win '.pn-claim\pnA\B1'
        New-PnTestAlbum -Path (Join-Path $c 'a0001')
        [IO.File]::WriteAllText((Join-Path $c 'a0001.rel'), 'A/B')
        New-Item -ItemType Directory -Path (Join-Path $c '.committed\a0002') -Force | Out-Null
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root } {
            param($r) Get-PnCommitCommand -Root $r -Name 'pnA' -BatchId 'B1' -Slots @('a0001', 'a0002', 'a0003')
        }
        $out = $script:sess.ExecuteCommand($cmd).Output
        $out | Should -Match 'COMMITTED\|1'
        $out | Should -Match 'ALREADY\|2'
        $out | Should -Match 'CEDED\|3'
        Test-Path -LiteralPath (Join-Path $c '.committed\a0001') | Should -BeTrue
        @(Get-ChildItem -LiteralPath (Join-Path $c '.committed\a0001') -Force).Count | Should -Be 0
        Test-Path -LiteralPath (Join-Path $c 'a0001.rel') | Should -BeFalse
    }
}
