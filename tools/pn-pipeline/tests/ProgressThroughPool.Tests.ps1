<#
    The progress callback, driven through the function that actually calls it.

    Found by running a real batch against a real server on 2026-08-26 and reading the
    error stack the watcher left behind, NOT by any test:

        Cannot convert the "@{RelPath=Golf\Beta EP; LocalDir=...; Bytes=150000; ...}"
        value of type "System.Management.Automation.PSCustomObject" to type "System.Int64".
        from: Private\Phases.ps1:188

    Pull built `$byRel` as RelPath -> BYTES and its callback did `[long]$byRel[...]`.
    Invoke-PnParallelTransfer -- the function that INVOKES that callback -- has its own
    `$byRel`, mapping RelPath -> the ITEM object. PowerShell resolves a variable a
    scriptblock does not define by walking the runtime call stack, not the lexical scope
    it was written in, so the callback found the pool's map and tried to cast an object to
    a long. Every Pull item threw on the callback's FIRST statement, the pool swallowed it
    by design ("a reporting fault must never sink a transfer that is working"), and
    Write-PnProgress was therefore never reached: the pull progress bar has never once
    worked in production. Ship's identical callback was fine only because it happened to
    name its map $shipBytes.

    The whole suite missed it because New-PnLocalTransfer -- what every phase test uses --
    calls $OnItemDone directly. The shadowing frame is only on the stack for the real
    WinScp path. So this test drives the phase through the REAL pool with an injected
    session and work block: no server, but Invoke-PnParallelTransfer genuinely between the
    phase and its own callback.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Pull reports progress when the pool is really in the middle' {
    BeforeEach {
        $script:root      = Join-Path $TestDrive 'pipe'
        $script:completed = Join-Path $TestDrive 'completed'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }

        $script:cfg = @{
            Root                 = $script:root
            BatchesDir           = (Join-Path $script:root 'batches')
            FailedDir            = (Join-Path $script:root 'failed')
            StateDir             = (Join-Path $script:root 'state')
            LogDir               = (Join-Path $script:root 'logs')
            PnInputDir           = (Join-Path $script:root '2process')
            PnOutputDir          = (Join-Path $script:root 'processed')
            LocalCompletedRoot   = $script:completed
            MaxTransientAttempts = 3
            TransferWorkers      = 2
            LogRetentionDays     = 30
            NtfyUrl              = 'http://127.0.0.1:9/x'
            CleanEmptySourceDirs = $false
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $script:cfg[$k] -Force | Out-Null
        }
    }

    It 'writes a pull progress record with real bytes on it' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }

            $manifest = [PSCustomObject]@{
                BatchId    = '2026-01-01T0000'
                Phase      = 'assembled'
                CreatedUtc = (Get-Date).ToUniversalTime().ToString('o')
                Albums     = [object[]]@(
                    [PSCustomObject]@{ RelPath = 'A\One'; TrackCount = 1; Bytes = 111; Status = 'pending' }
                    [PSCustomObject]@{ RelPath = 'A\Two'; TrackCount = 1; Bytes = 222; Status = 'pending' }
                )
            }
            Save-PnManifest -Config $c -Manifest $manifest

            # The real pool, with the session and the byte movement injected. This is the
            # point of the test: Invoke-PnParallelTransfer must be on the call stack when
            # the phase's own callback runs.
            $t = [PSCustomObject]@{ Config = $c }
            $t | Add-Member -MemberType ScriptMethod -Name PullAlbums -Value {
                param([object[]]$Items, [scriptblock]$OnItemDone)
                Invoke-PnParallelTransfer -Config $this.Config -Items $Items -OnItemDone $OnItemDone `
                    -SessionContext @{} -NewSession { param($ctx) 'a session' } -Work {
                        param($Session, $Item)
                        New-Item -ItemType Directory -Path $Item.LocalDir -Force | Out-Null
                        Set-Content -LiteralPath (Join-Path $Item.LocalDir '01.flac') -Value 'xxxxx'
                        return $true
                    }
            }
            $t | Add-Member -MemberType ScriptMethod -Name BeginSourceScan -Value { }
            $t | Add-Member -MemberType ScriptMethod -Name EndSourceScan   -Value { }
            $t | Add-Member -MemberType ScriptMethod -Name RemoveRemoteAlbums -Value {
                param([string[]]$RelPaths)
                $h = @{}; foreach ($r in $RelPaths) { $h[$r] = $true }; return $h
            }

            Invoke-PnPullPhase -Config $c -Transfer $t -Manifest $manifest | Out-Null
        }

        $progressPath = Join-Path $script:cfg.StateDir 'progress.json'
        Test-Path $progressPath | Should -BeTrue -Because 'the callback must survive long enough to write it'

        $p = Get-Content $progressPath -Raw | ConvertFrom-Json
        $p.Phase      | Should -Be 'pull'
        $p.Done       | Should -Be 2
        $p.Total      | Should -Be 2
        # 111 + 222 from the manifest -- proving the callback read the PHASE's byte map and
        # not the pool's item map, which is the whole defect.
        $p.BytesTotal | Should -Be 333
        $p.BytesDone  | Should -Be 333
    }
}
