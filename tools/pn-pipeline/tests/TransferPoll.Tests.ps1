BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
    . "$PSScriptRoot\ClaimTestHelpers.ps1"
}

Describe 'Invoke-PnParallelTransfer -OnPoll' {
    BeforeAll {
        $script:mk = { param($ctx) $s = [PSCustomObject]@{}; $s | Add-Member ScriptMethod Dispose { }; return $s }
    }

    It 'polls on the calling thread while the workers run' {
        $n = InModuleScope PnPipeline -Parameters @{ mk = $script:mk } {
            param($mk)
            $items = 1..2 | ForEach-Object { [PSCustomObject]@{ RelPath = "A$_" } }
            $pnPollProbe = @{ Count = 0 }
            $poll = { $pnPollProbe.Count++ }
            $null = Invoke-PnParallelTransfer -Config @{ TransferWorkers = 2 } -Items $items -NewSession $mk `
                        -Work { param($s, $i) Start-Sleep -Milliseconds 400; $true } -OnPoll $poll
            $pnPollProbe.Count
        }
        $n | Should -BeGreaterThan 1
    }

    It 'lets a structurally broken poll callback fail loudly on its first call' {
        {
            InModuleScope PnPipeline -Parameters @{ mk = $script:mk } {
                param($mk)
                $null = Invoke-PnParallelTransfer -Config @{ TransferWorkers = 1 } -NewSession $mk `
                            -Items @([PSCustomObject]@{ RelPath = 'A' }) `
                            -Work { param($s, $i) Start-Sleep -Milliseconds 300; $true } -OnPoll { throw 'broken' }
            }
        } | Should -Throw '*broken*'
    }

    It 'swallows a later poll failure and still returns every result' {
        $r = InModuleScope PnPipeline -Parameters @{ mk = $script:mk } {
            param($mk)
            $pnPollProbe = @{ Count = 0 }
            $poll = { $pnPollProbe.Count++; if ($pnPollProbe.Count -gt 1) { throw 'flaky' } }
            @(Invoke-PnParallelTransfer -Config @{ TransferWorkers = 1 } -NewSession $mk `
                -Items @([PSCustomObject]@{ RelPath = 'A' }, [PSCustomObject]@{ RelPath = 'B' }) `
                -Work { param($s, $i) Start-Sleep -Milliseconds 300; $true } -OnPoll $poll)
        }
        @($r).Count | Should -Be 2
    }
}

Describe 'Local PullAlbums' {
    It 'reads from RemoteRelPath, keys the result on RelPath, and polls per item' {
        $win = Join-Path $TestDrive 'pollsrc'
        New-PnTestAlbum -Path (Join-Path $win '.pn-claim\pnA\B1\a0001')
        $local = Join-Path $TestDrive 'pollin\Artist\Album'
        $r = InModuleScope PnPipeline -Parameters @{ w = $win; l = $local } {
            param($w, $l)
            $t = New-PnLocalTransfer -Config @{ LocalCompletedRoot = $w }
            $pnPollProbe = @{ Count = 0 }
            $items = @([PSCustomObject]@{ RelPath = 'Artist\Album'; LocalDir = $l; RemoteRelPath = '.pn-claim/pnA/B1/a0001' })
            $res = @($t.PullAlbums($items, $null, { $pnPollProbe.Count++ }))
            [PSCustomObject]@{ Res = $res; Polls = $pnPollProbe.Count }
        }
        $r.Res[0].Success | Should -BeTrue
        $r.Res[0].RelPath | Should -Be 'Artist\Album'
        $r.Polls | Should -BeGreaterOrEqual 1
        Test-Path -LiteralPath (Join-Path $local '01.mp3') | Should -BeTrue
    }
}
