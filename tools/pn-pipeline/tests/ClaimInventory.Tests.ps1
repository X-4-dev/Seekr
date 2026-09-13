<#
    Claimed albums are invisible to every reader PN has (spec I3). The sweep is the trap:
    `-prune` is IGNORED when -depth is in effect and -delete implies -depth, so a pruned
    sweep would still descend into .pn-claim and delete slot scaffolding out from under
    another box's claim command.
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

Describe 'Command strings' {
    It 'the inventory prunes .pn-* before it tags files' {
        $cmd = InModuleScope PnPipeline { Get-PnSourceInventoryCommand -Root '/completed' }
        $cmd | Should -Match ([regex]::Escape("-path '/completed/.pn-*' -prune -o"))
    }

    It 'the sweep excludes .pn-* by path test, NOT by -prune' {
        $cmd = InModuleScope PnPipeline { Get-PnSweepCommand -Root '/completed' }
        $cmd | Should -Match ([regex]::Escape("! -path '/completed/.pn-*' ! -path '/completed/.pn-*/*'"))
        $cmd | Should -Not -Match '-prune'
    }
}

Describe 'Executed in bash' -Skip:$script:NoBash {
    BeforeEach {
        $script:win  = Join-Path $TestDrive ('r' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $script:root = ConvertTo-PnMsysPath -Path $script:win
        New-PnTestAlbum -Path (Join-Path $script:win 'Artist\Album')
        New-PnTestAlbum -Path (Join-Path $script:win '.pn-claim\pnA\B1\a0001')
        New-PnTestAlbum -Path (Join-Path $script:win '.pn-failed\2026-09-13\pnA+B1+a0002')
        New-Item -ItemType Directory -Path (Join-Path $script:win '.pn-claim\pnA\B1\.committed\a0003') -Force | Out-Null
        New-Item -ItemType Directory -Path (Join-Path $script:win 'Empty\Shell') -Force | Out-Null
        $script:sess = New-PnBashSession -Bash $script:Bash
    }

    It 'lists only the unclaimed album, and counts no claimed files' {
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root } { param($r) Get-PnSourceInventoryCommand -Root $r }
        $out = $script:sess.ExecuteCommand($cmd).Output
        $albums = @(InModuleScope PnPipeline -Parameters @{ o = $out; r = $script:root } {
            param($o, $r) ConvertFrom-PnFindAggregate -Output $o -Root $r })
        @($albums).Count | Should -Be 1
        $albums[0].RelPath | Should -Be 'Artist\Album'
        $out | Should -Match 'PN_FILES 2'
    }

    It 'sweeps empty directories everywhere except under .pn-*' {
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root } { param($r) Get-PnSweepCommand -Root $r }
        $null = $script:sess.ExecuteCommand($cmd)
        Test-Path -LiteralPath (Join-Path $script:win 'Empty') | Should -BeFalse
        Test-Path -LiteralPath (Join-Path $script:win '.pn-claim\pnA\B1\.committed\a0003') | Should -BeTrue
    }
}

Describe 'ListUnitNames skips .pn-*' {
    It 'on the Local seam' {
        $win = Join-Path $TestDrive 'local'
        New-PnTestAlbum -Path (Join-Path $win 'Artist\Album')
        New-PnTestAlbum -Path (Join-Path $win '.pn-claim\pnA\B1\a0001')
        New-Item -ItemType Directory -Path (Join-Path $win '.pn-failed') -Force | Out-Null
        $names = InModuleScope PnPipeline -Parameters @{ w = $win } {
            param($w) (New-PnLocalTransfer -Config @{ LocalCompletedRoot = $w }).ListUnitNames()
        }
        @($names) | Should -Be @('Artist')
    }

    It 'on the WinSCP seam' {
        $names = InModuleScope PnPipeline {
            $t = New-PnWinScpTransfer -Config @{
                SshHost = 'h'; SshUser = 'u'; SshPassword = 'p'; AcceptAnySshHostKey = $true
                CompletedPath = '/completed'; MusicDownloadPath = '/music_download' }
            $sess = [PSCustomObject]@{}
            $sess | Add-Member ScriptMethod ListDirectory {
                param($p)
                [PSCustomObject]@{ Files = @(
                    [PSCustomObject]@{ Name = '.';         IsDirectory = $true },
                    [PSCustomObject]@{ Name = 'Artist';    IsDirectory = $true },
                    [PSCustomObject]@{ Name = '.pn-claim'; IsDirectory = $true },
                    [PSCustomObject]@{ Name = '.pn-failed'; IsDirectory = $true }) }
            }
            $sess | Add-Member ScriptMethod Dispose { }
            $t | Add-Member NoteProperty FakeSess $sess
            $t | Add-Member ScriptMethod OpenSession { return $this.FakeSess } -Force
            $t.ListUnitNames()
        }
        @($names) | Should -Be @('Artist')
    }
}
