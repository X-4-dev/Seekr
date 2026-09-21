<#
    THE TWO CLAIM SEAMS MUST AGREE, not merely both exist.

    Every one of the 13 claim methods is implemented TWICE -- once on the Local seam
    (Private/ClaimsLocal.ps1) and once on the WinSCP seam (Private/ClaimsRemote.ps1, as
    shell commands built in Private/Claims.ps1) -- and they are kept in step by hand. The
    suite drives the Local one overwhelmingly: 21 uses of `-TransferKind 'Local'` against
    one of `'WinScp'`. So a divergence between them is invisible by construction: the
    tests pass and production behaves differently.

    `ClaimContract.Tests.ps1` guards the other half of this and is still worth keeping --
    it proves the 14 method NAMES are present on both seams, which catches a seam that
    lost them and would gather without claiming, duplicating everything. But
    `Should -Not -BeNullOrEmpty` says nothing about what they return. A WinSCP
    `CommitAlbums` answering 'DONE' where Local answers 'COMMITTED' passes it.

    THE CONTRACT IS WRITTEN ONCE HERE, in $script:Contract, and applied to each seam in
    turn. Adding an expectation adds it to both.

    The WinSCP half needs a shell and so is bash-gated, like every other test of the real
    claim commands. That is not a gap this file can close -- you cannot exercise shell
    commands without a shell -- which is exactly why Get-PnTestBash now WARNS rather than
    skipping in silence, and why DEPLOY.md asks for Git for Windows.
#>

BeforeDiscovery {
    . "$PSScriptRoot\ClaimTestHelpers.ps1"
    $script:NoBash = ($null -eq (Get-PnTestBash))
}

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
    . "$PSScriptRoot\ClaimTestHelpers.ps1"
    $script:Bash = Get-PnTestBash

    # The albums every run starts from.
    function Initialize-ParityRoot {
        param([string]$Root)
        New-Item -ItemType Directory -Path $Root -Force | Out-Null
        foreach ($rel in @('Artist\One', 'Artist\Two')) {
            $d = Join-Path $Root $rel
            New-Item -ItemType Directory -Path $d -Force | Out-Null
            Set-Content -LiteralPath (Join-Path $d '01.mp3') -Value 'x' -NoNewline
        }
    }

    # ONE description of correct behaviour, run against whichever seam it is handed.
    # Returns the observations; the It blocks assert on them, so a divergence reports as a
    # value mismatch rather than as "the WinSCP test failed".
    $script:Contract = {
        param($Transfer, [string]$Token)

        $items = @(
            [PSCustomObject]@{ Slot = 'a0001'; RelPath = 'Artist\One' },
            [PSCustomObject]@{ Slot = 'a0002'; RelPath = 'Artist\Two' })

        $supports = $Transfer.SupportsClaims()
        $claim    = $Transfer.ClaimAlbums('pnA', $Token, 'B1', $items)
        $states   = $Transfer.SlotStates('pnA', 'B1', $items)

        # A SECOND pipeline, same albums: it must be refused, not served.
        $rival = $Transfer.ClaimAlbums('pnB', ('c' * 32), 'B2', $items)

        # TWO BOXES WRONGLY SHARING A PIPELINE NAME. They carry different tokens, and each
        # must refuse the other's claim directory rather than trample it -- the guard
        # Get-PnPipelineIdentity exists for. A mutation blinding the foreign-owner check
        # survived the first version of this contract, which never produced a collision.
        $twin = $Transfer.ClaimAlbums('pnA', ('d' * 32), 'B1',
                    @([PSCustomObject]@{ Slot = 'a0003'; RelPath = 'Artist\Two' }))
        # And the marker comparison is case-SENSITIVE, so a token differing only in case is
        # still a different owner.
        $twinCase = $Transfer.ClaimAlbums('pnA', ([string]$Token).ToUpperInvariant(), 'B1',
                        @([PSCustomObject]@{ Slot = 'a0004'; RelPath = 'Artist\Two' }))

        $commit    = $Transfer.CommitAlbums('pnA', 'B1', @('a0001'))
        $afterComm = $Transfer.SlotStates('pnA', 'B1', $items)
        $list      = $Transfer.ListClaims()
        $fail      = $Transfer.FailAlbums('pnA', 'B1', @('a0002'))

        [PSCustomObject]@{
            Supports        = [bool]$supports
            ClaimStatus     = [string]$claim.Status
            ClaimWon1       = [string]$claim.Verdicts['a0001']
            ClaimWon2       = [string]$claim.Verdicts['a0002']
            StateHeld       = [string]$states['a0001']
            RivalRefused1   = [string]$rival.Verdicts['a0001']
            TwinStatus      = [string]$twin.Status
            TwinNamesOwner  = [bool]([string]$twin.Detail -match '^\.owner-')
            TwinCaseStatus  = [string]$twinCase.Status
            CommitVerdict   = [string]$commit.Verdicts['a0001']
            StateAfterCommit= [string]$afterComm['a0001']
            ListedBatches   = @($list.Batches).Count
            # SORTED, so the comparison cannot be defeated by the two seams listing in a
            # different order -- and a genuine difference in the COUNTS still shows.
            ListedSlots     = ((@($list.Batches) | ForEach-Object { [int]$_.Slots } | Sort-Object) -join ',')
            FailVerdict     = [string]$fail.Verdicts['a0002'].Verdict
        }
    }
}

Describe 'Claim seam parity' {

    Context 'the Local seam' {
        BeforeAll {
            $script:localRoot = Join-Path $TestDrive ('loc-' + [guid]::NewGuid().ToString('n').Substring(0, 6))
            Initialize-ParityRoot -Root $script:localRoot
            $script:localOut = InModuleScope PnPipeline -Parameters @{ r = $script:localRoot; c = $script:Contract } {
                param($r, $c)
                $t = New-PnLocalTransfer -Config @{ LocalCompletedRoot = $r }
                & $c $t ('b' * 32)
            }
        }

        It 'answers the claim lifecycle as the contract describes' {
            $script:localOut.Supports         | Should -BeTrue
            $script:localOut.ClaimStatus      | Should -Be 'ok'
            $script:localOut.ClaimWon1        | Should -Be 'WON'
            $script:localOut.ClaimWon2        | Should -Be 'WON'
            $script:localOut.StateHeld        | Should -Be 'SLOT'
            $script:localOut.CommitVerdict    | Should -Be 'COMMITTED'
            $script:localOut.StateAfterCommit | Should -Be 'TOMB'
            $script:localOut.ListedBatches    | Should -Be 2 -Because "the refused rival still registers its own batch directory"
            $script:localOut.FailVerdict      | Should -Be 'MOVED'
        }

        It 'refuses a rival pipeline the albums it already holds' {
            $script:localOut.RivalRefused1 | Should -Not -Be 'WON' `
                -Because 'two pipelines winning the same album is the duplicate-download bug claims exist to stop'
        }

        It 'refuses a TWIN of itself: same name, different token' {
            $script:localOut.TwinStatus     | Should -Be 'owner'
            $script:localOut.TwinNamesOwner | Should -BeTrue -Because 'the detail must name the marker that refused it'
            $script:localOut.TwinCaseStatus | Should -Be 'owner' -Because 'the marker comparison is case-SENSITIVE'
        }
    }

    Context 'the WinSCP seam' -Skip:$script:NoBash {
        BeforeAll {
            $script:winRoot = Join-Path $TestDrive ('win-' + [guid]::NewGuid().ToString('n').Substring(0, 6))
            Initialize-ParityRoot -Root $script:winRoot
            $script:sess = New-PnBashSession -Bash $script:Bash
            $script:winOut = InModuleScope PnPipeline -Parameters @{
                    r = (ConvertTo-PnMsysPath -Path $script:winRoot); s = $script:sess; c = $script:Contract } {
                param($r, $s, $c)
                $t = New-PnWinScpTransfer -Config @{
                        SshHost = 'h'; SshUser = 'u'; SshPassword = 'p'; AcceptAnySshHostKey = $true
                        CompletedPath = $r; MusicDownloadPath = '/music_download' }
                $t | Add-Member NoteProperty FakeSess $s -Force
                $t | Add-Member ScriptMethod OpenSession { return $this.FakeSess } -Force
                & $c $t ('b' * 32)
            }
        }

        It 'answers the claim lifecycle as the contract describes' {
            $script:winOut.Supports         | Should -BeTrue
            $script:winOut.ClaimStatus      | Should -Be 'ok'
            $script:winOut.ClaimWon1        | Should -Be 'WON'
            $script:winOut.ClaimWon2        | Should -Be 'WON'
            $script:winOut.StateHeld        | Should -Be 'SLOT'
            $script:winOut.CommitVerdict    | Should -Be 'COMMITTED'
            $script:winOut.StateAfterCommit | Should -Be 'TOMB'
            $script:winOut.ListedBatches    | Should -Be 2
            $script:winOut.FailVerdict      | Should -Be 'MOVED'
        }

        It 'refuses a rival pipeline the albums it already holds' {
            $script:winOut.RivalRefused1 | Should -Not -Be 'WON'
        }

        It 'refuses a TWIN of itself: same name, different token' {
            $script:winOut.TwinStatus     | Should -Be 'owner'
            $script:winOut.TwinNamesOwner | Should -BeTrue
            $script:winOut.TwinCaseStatus | Should -Be 'owner'
        }
    }

    Context 'the two seams against each other' -Skip:$script:NoBash {
        It 'agree on EVERY value the contract observes' {
            <#
                The assertion the presence check in ClaimContract.Tests.ps1 cannot make.
                Compared field by field so a divergence names the field that diverged.
            #>
            foreach ($p in @($script:localOut.PSObject.Properties.Name)) {
                $script:winOut.$p | Should -Be $script:localOut.$p -Because "the seams must agree on '$p'"
            }
        }
    }
}
