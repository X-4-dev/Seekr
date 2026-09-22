<#
    Two counters that must not share a namespace.

    Album retry counters answer "has this album failed enough to be kept out of a batch",
    and Assemble gates a whole expensive filter on whether ANY of them exist:
    Test-PnAnyAttemptRecorded is one directory listing standing in for an MD5 and a
    Test-Path per album across the WHOLE source, on every poll. It answers "no" for a
    healthy pipeline, which is the answer for all of them.

    The watcher's unhandled-fault counters are a different question entirely -- "has this
    PHASE thrown too many times" -- and they were given keys that flattened to
    `attempts-fault_<batch>_<phase>-<hash>.psd1`, which matches the `attempts-*.psd1` glob.
    One fault anywhere therefore told Assemble that album retry records existed, and it
    ran thousands of hashes per poll to answer "no" every time. Measured: a clean state
    directory reports False; one fault counter flips it to True.

    Correctness was never affected -- a fault key never matches an album key, so the
    per-album filter still answered correctly -- which is exactly why this needed a test
    rather than trust.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Fault counters stay out of the album retry namespace' {
    BeforeEach {
        $script:root = Join-Path $TestDrive 'pipe'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }
        $script:cfg = @{
            Root                 = $script:root
            StateDir             = (Join-Path $script:root 'state')
            LogDir               = (Join-Path $script:root 'logs')
            BatchesDir           = (Join-Path $script:root 'batches')
            MaxTransientAttempts = 3
            NtfyUrl              = 'http://127.0.0.1:9/x'
        }
        foreach ($k in @('StateDir','LogDir','BatchesDir')) {
            New-Item -ItemType Directory -Path $script:cfg[$k] -Force | Out-Null
        }
    }

    It 'does not report album retry records just because a phase faulted' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $clean = Test-PnAnyAttemptRecorded -Config $c
            Add-PnAttempt -Config $c -Key '2026-08-26T0210|ship' -Phase 'fault' -Kind 'fault' | Out-Null
            $afterFault = Test-PnAnyAttemptRecorded -Config $c
            Add-PnAttempt -Config $c -Key 'Artist\Album' -Phase 'pull' | Out-Null
            $afterAlbum = Test-PnAnyAttemptRecorded -Config $c
            [PSCustomObject]@{ Clean = $clean; AfterFault = $afterFault; AfterAlbum = $afterAlbum }
        }

        $r.Clean      | Should -BeFalse
        $r.AfterFault | Should -BeFalse  # a phase fault is not an album retry record
        $r.AfterAlbum | Should -BeTrue   # and a real one still is
    }

    It 'keeps the two counters apart even for identical keys' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Add-PnAttempt -Config $c -Key 'X' -Phase 'ship'              | Out-Null
            Add-PnAttempt -Config $c -Key 'X' -Phase 'ship' -Kind 'fault' | Out-Null
            Add-PnAttempt -Config $c -Key 'X' -Phase 'ship' -Kind 'fault' | Out-Null
            [PSCustomObject]@{
                Album = (Get-PnAttempt -Config $c -Key 'X' -Phase 'ship')
                Fault = (Get-PnAttempt -Config $c -Key 'X' -Phase 'ship' -Kind 'fault')
            }
        }
        $r.Album | Should -Be 1
        $r.Fault | Should -Be 2
    }

    It 'clears one without clearing the other' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Add-PnAttempt -Config $c -Key 'X' -Phase 'ship'              | Out-Null
            Add-PnAttempt -Config $c -Key 'X' -Phase 'ship' -Kind 'fault' | Out-Null
            Clear-PnAttempt -Config $c -Key 'X' -Kind 'fault'
            [PSCustomObject]@{
                Album = (Get-PnAttempt -Config $c -Key 'X' -Phase 'ship')
                Fault = (Get-PnAttempt -Config $c -Key 'X' -Phase 'ship' -Kind 'fault')
            }
        }
        $r.Album | Should -Be 1
        $r.Fault | Should -Be 0
    }

    It 'leaves no fault counter behind once the phase it guards succeeds' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            Mock Invoke-PnPullPhase {
                if (-not $script:tripped) { $script:tripped = $true; throw 'once' }
                Set-PnManifestPhase -Config $c -Manifest $Manifest -Phase 'done'
                New-PnPhaseResult -Success $true -Outcome 'ok' -Message 'ok' -Manifest $Manifest
            }
            $script:tripped = $false
            $m = New-PnManifest -BatchId 'B' -Units @() -Now (Get-Date)
            Save-PnManifest -Config $c -Manifest $m

            Invoke-PnBatchCycle -Config $c -Transfer 'x' -Worker 'x' -Manifest $m | Out-Null   # faults
            $m.Phase = 'assembled'
            Invoke-PnBatchCycle -Config $c -Transfer 'x' -Worker 'x' -Manifest $m | Out-Null   # succeeds
        }

        # A counter file left lying about would be read by nothing, but it accumulates --
        # and until this fix it also slowed Assemble down for the life of the state dir.
        @(Get-ChildItem $script:cfg.StateDir -Filter '*.psd1').Count | Should -Be 0
    }
}
