<#
    In-flight progress for the Pull and Ship phases.

    The watcher runs -WindowStyle Hidden, so it has no terminal: anything an operator
    SEES has to be written down by the watcher and read by a second process. That is what
    `state\progress.json` is for, and why the write must be atomic -- `pn-control.ps1
    watch` reads it every couple of seconds and must never catch a half-written file.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Progress file' {

    BeforeEach {
        $script:cfg = @{ StateDir = (Join-Path $TestDrive ('s' + [guid]::NewGuid().ToString('n'))) }
        New-Item -ItemType Directory -Path $script:cfg.StateDir -Force | Out-Null
    }

    It 'round-trips what it was given' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Write-PnProgress -Config $c -BatchId 'B1' -Phase 'pull' `
                -Done 47 -Total 180 -BytesDone 3400000000 -BytesTotal 12400000000

            $p = Read-PnProgress -Config $c
            $p.BatchId    | Should -Be 'B1'
            $p.Phase      | Should -Be 'pull'
            $p.Done       | Should -Be 47
            $p.Total      | Should -Be 180
            $p.BytesDone  | Should -Be 3400000000
            $p.BytesTotal | Should -Be 12400000000
            $p.StartedUtc | Should -Not -BeNullOrEmpty
        }
    }

    It 'keeps StartedUtc stable across updates to the same phase, so elapsed is real' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Write-PnProgress -Config $c -BatchId 'B1' -Phase 'pull' -Done 1 -Total 10 -BytesDone 1 -BytesTotal 100
            $first = (Read-PnProgress -Config $c).StartedUtc
            Start-Sleep -Milliseconds 1100
            Write-PnProgress -Config $c -BatchId 'B1' -Phase 'pull' -Done 2 -Total 10 -BytesDone 2 -BytesTotal 100
            (Read-PnProgress -Config $c).StartedUtc | Should -Be $first
        }
    }

    It 'restarts StartedUtc when the phase changes' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Write-PnProgress -Config $c -BatchId 'B1' -Phase 'pull' -Done 1 -Total 10 -BytesDone 1 -BytesTotal 100
            $first = (Read-PnProgress -Config $c).StartedUtc
            Start-Sleep -Milliseconds 1100
            Write-PnProgress -Config $c -BatchId 'B1' -Phase 'ship' -Done 1 -Total 10 -BytesDone 1 -BytesTotal 100
            (Read-PnProgress -Config $c).StartedUtc | Should -Not -Be $first
        }
    }

    It 'returns $null rather than throwing when there is no file' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Read-PnProgress -Config $c | Should -BeNullOrEmpty
        }
    }

    It 'returns $null rather than throwing on a truncated file' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Write-PnProgress -Config $c -BatchId 'B1' -Phase 'pull' -Done 1 -Total 10 -BytesDone 1 -BytesTotal 100
            $f = [IO.Path]::Combine($c.StateDir, 'progress.json')
            Set-Content -LiteralPath $f -Value '{ "BatchId": "B1", "Pha' -Encoding UTF8
            Read-PnProgress -Config $c | Should -BeNullOrEmpty
        }
    }

    It 'clears' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Write-PnProgress -Config $c -BatchId 'B1' -Phase 'pull' -Done 1 -Total 10 -BytesDone 1 -BytesTotal 100
            Clear-PnProgress -Config $c
            Read-PnProgress -Config $c | Should -BeNullOrEmpty
        }
    }

    It 'never leaves a partial file where the reader can see it' {
        # The write goes to a temp name and is moved into place, so a reader either sees
        # the previous complete file or the new complete file -- never a prefix of one.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $f = [IO.Path]::Combine($c.StateDir, 'progress.json')
            foreach ($i in 1..40) {
                Write-PnProgress -Config $c -BatchId 'B1' -Phase 'pull' -Done $i -Total 40 -BytesDone ($i * 1000) -BytesTotal 40000
                $p = Read-PnProgress -Config $c
                $p | Should -Not -BeNullOrEmpty -Because 'every observation must land on a complete file'
                $p.Done | Should -Be $i
            }
            # And exactly one file: the temp must not be left behind.
            @(Get-ChildItem -LiteralPath $c.StateDir -Filter 'progress*').Count | Should -Be 1
        }
    }
}
