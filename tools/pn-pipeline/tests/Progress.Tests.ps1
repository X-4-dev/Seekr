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

    It 'keeps the StartedUtc bytes IDENTICAL across updates, on either host' {
        # THE REGRESSION GUARD FOR A HOST-DEPENDENT BUG. The preserve/discard
        # branch used to test `$prev.StartedUtc -is [datetime]`, and
        # ConvertFrom-Json does not agree with itself about that:
        #
        #   Windows PowerShell 5.1 -> System.String    (the deployment host)
        #   PowerShell 7           -> System.DateTime
        #
        # So the guard passed under pwsh and discarded every value under 5.1,
        # re-stamping the clock on each write. Comparing the RAW FILE BYTES,
        # rather than two parsed [datetime]s, is what makes this fail on
        # whichever host has the bug: a re-stamp changes the text even when a
        # parsed comparison might not.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $read = { ([regex]'"StartedUtc":\s*"([^"]+)"').Match(
                        (Get-Content -LiteralPath (Get-PnProgressPath -Config $c) -Raw)).Groups[1].Value }
            Write-PnProgress -Config $c -BatchId 'B1' -Phase 'pull' -Done 1 -Total 10 -BytesDone 1 -BytesTotal 100
            $first = & $read
            Start-Sleep -Milliseconds 1100
            Write-PnProgress -Config $c -BatchId 'B1' -Phase 'pull' -Done 2 -Total 10 -BytesDone 2 -BytesTotal 100
            $second = & $read
            $second | Should -BeExactly $first
            # And it must still be a real marked-UTC value, not merely stable.
            $second | Should -Match '^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+Z$'
        }
    }

    It 'still restarts the clock when the PHASE changes' {
        # The other half of the contract, pinned here because the fix above is
        # about PRESERVING and it must not start preserving across a boundary
        # it should not: a rate carried over from Pull is nonsense in Ship.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Write-PnProgress -Config $c -BatchId 'B1' -Phase 'pull' -Done 1 -Total 10 -BytesDone 1 -BytesTotal 100
            $pull = (Read-PnProgress -Config $c).StartedUtc
            Start-Sleep -Milliseconds 1100
            Write-PnProgress -Config $c -BatchId 'B1' -Phase 'ship' -Done 1 -Total 10 -BytesDone 1 -BytesTotal 100
            (Read-PnProgress -Config $c).StartedUtc | Should -Not -Be $pull
        }
    }

    It 'keeps StartedUtc in ISO-8601 UTC ON DISK across updates' {
        # THE INVARIANT THE TEST ABOVE ONLY CATCHES BY LUCK. It compares two
        # [datetime]s, so it would still pass if a change kept the instant but
        # degraded the stored FORMAT -- and the format is the whole defect.
        #
        # ConvertFrom-Json parses an ISO-8601 value into a [datetime], so the
        # old `[string]$prev.StartedUtc` re-rendered it in the current culture
        # and dropped the 'Z'. The reader then parsed that as LOCAL and added
        # the offset: measured at UTC+2, a 2s-old phase reported 7,203s
        # elapsed, so the watch view's MB/s was out by ~3,600x and its ETA with
        # it. Asserted against the raw file, because that is where the marker
        # is lost.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Write-PnProgress -Config $c -BatchId 'B1' -Phase 'pull' -Done 1 -Total 10 -BytesDone 1 -BytesTotal 100
            Write-PnProgress -Config $c -BatchId 'B1' -Phase 'pull' -Done 2 -Total 10 -BytesDone 2 -BytesTotal 100
            $raw = Get-Content -LiteralPath (Get-PnProgressPath -Config $c) -Raw
            $onDisk = ([regex]'"StartedUtc":\s*"([^"]+)"').Match($raw).Groups[1].Value
            $onDisk | Should -Match '^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+Z$'
        }
    }

    It 'DISCARDS a legacy unmarked StartedUtc instead of propagating it' {
        # A file left by the broken writer, still on disk at upgrade. Its zone
        # is gone and its culture is unknown -- '09/04/2026' could be April or
        # September -- so it cannot be recovered, only guessed at, and a guess
        # here is a second bug on top of the first.
        #
        # The clock restarts instead: one phase reports a short elapsed, once,
        # against keeping a wrong rate and ETA for the life of that phase.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $legacy = [PSCustomObject]@{
                BatchId = 'B1'; Phase = 'pull'; Done = 1; Total = 10
                BytesDone = 1; BytesTotal = 100
                StartedUtc = '09/04/2026 08:00:45'
                UpdatedUtc = (Get-Date).ToUniversalTime().ToString('o')
            } | ConvertTo-Json -Depth 3
            Set-Content -LiteralPath (Get-PnProgressPath -Config $c) -Value $legacy -Encoding UTF8

            Write-PnProgress -Config $c -BatchId 'B1' -Phase 'pull' -Done 2 -Total 10 -BytesDone 2 -BytesTotal 100
            $raw = Get-Content -LiteralPath (Get-PnProgressPath -Config $c) -Raw
            $onDisk = ([regex]'"StartedUtc":\s*"([^"]+)"').Match($raw).Groups[1].Value
            # Re-anchored to now, in the correct format -- not the 2026 value.
            $onDisk | Should -Match '^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+Z$'
            $age = ((Get-Date).ToUniversalTime() - ([datetime]$onDisk).ToUniversalTime()).TotalSeconds
            [math]::Abs($age) | Should -BeLessThan 60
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
