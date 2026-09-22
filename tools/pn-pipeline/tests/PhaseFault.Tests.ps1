<#
    The 2026-08-26 incident, in two tests.

    A production batch stopped dead at album 229 of 530 with NOTHING in the log. The
    artifacts said exactly where: manifest.json still at 'collected', 228 albums carrying
    Status 'shipped', and 227 `shipped ...GB` lines. Ship's bookkeeping loop saves the
    status BEFORE it measures the album and logs it, so precisely one album with a saved
    status and no line means the throw landed between those two statements -- on the one
    Get-ChildItem in Phases.ps1 that carried no -ErrorAction, called only to put a number
    in a log message.

    Under $ErrorActionPreference = 'Stop' -- which pn-pipeline.ps1 sets -- that is
    terminating. It unwound past Start-PnPipeline's try/finally, out of the script, and
    onto a stderr that -WindowStyle Hidden throws away. The watcher was simply gone, and
    a cosmetic byte count had killed it.

    So both halves are pinned here: the phase must not throw over a directory it cannot
    read, and the cycle above it must survive a phase that throws anyway.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'A phase fault does not kill the watcher' {
    BeforeEach {
        $script:root      = Join-Path $TestDrive 'pipe'
        $script:completed = Join-Path $TestDrive 'completed'
        $script:musicDl   = Join-Path $TestDrive 'music_download'

        foreach ($d in @($script:root, $script:completed, $script:musicDl)) {
            if (Test-Path $d) { Remove-Item $d -Recurse -Force }
        }

        $script:cfg = @{
            Root                   = $script:root
            BatchesDir             = (Join-Path $script:root 'batches')
            FailedDir              = (Join-Path $script:root 'failed')
            StateDir               = (Join-Path $script:root 'state')
            LogDir                 = (Join-Path $script:root 'logs')
            PnInputDir             = (Join-Path $script:root '2process')
            PnOutputDir            = (Join-Path $script:root 'processed')
            LocalCompletedRoot     = $script:completed
            LocalMusicDownloadRoot = $script:musicDl
            BatchTargetTracks      = 500
            BatchMaxGB             = 60
            MaxTransientAttempts   = 5
            DiskMarginGB           = 0
            StallTimeoutSeconds    = 5
            PnBatchCeilingHours    = 1
            LogRetentionDays       = 30
            SummaryTime            = '08:00'
            NtfyUrl                = 'http://127.0.0.1:9/x'
            CleanEmptySourceDirs   = $true
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $script:cfg[$k] -Force | Out-Null
        }
        New-Item -ItemType Directory -Path $script:musicDl -Force | Out-Null

        # Two albums of one artist, so one can be made unreadable and the other must
        # still be accounted for.
        foreach ($name in @('One','Two')) {
            $dir = Join-Path $script:completed "Artist\$name"
            New-Item -ItemType Directory -Path $dir -Force | Out-Null
            'a' | Set-Content (Join-Path $dir '01.flac') -NoNewline
        }
    }

    It 'ships the batch even when an output directory vanishes under the byte count' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }

            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null
            Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest              | Out-Null

            # A transfer that pushes every album successfully -- and leaves one output
            # directory unreadable behind it. Whatever did that on the server (a delete,
            # a scanner holding it), the phase sees the same thing: a path it was handed
            # a moment ago that will not list now.
            $victim = [System.IO.Path]::Combine($c.PnOutputDir, 'Artist\One')
            $fake = [PSCustomObject]@{ Victim = $victim }
            $fake | Add-Member -MemberType ScriptMethod -Name PushAlbums -Value {
                param([object[]]$Items, [scriptblock]$OnItemDone)
                $n = 0
                $out = foreach ($i in @($Items)) {
                    $n++
                    if ($OnItemDone) { & $OnItemDone $n @($Items).Count $i $true }
                    [PSCustomObject]@{ RelPath = $i.RelPath; Success = $true }
                }
                Remove-Item -LiteralPath $this.Victim -Recurse -Force
                return @($out)
            }

            Invoke-PnShipPhase -Config $c -Transfer $fake -Manifest $a.Manifest
        }

        $r.Success | Should -BeTrue
        $r.Outcome | Should -Be 'ok'

        # The phase completed, so the batch can move on to Housekeep. Before the fix the
        # call above threw and this line was never reached.
        $batchId  = (Get-ChildItem (Join-Path $script:root 'batches') -Directory)[0].Name
        $manifest = Get-Content (Join-Path $script:root "batches\$batchId\manifest.json") -Raw | ConvertFrom-Json
        $manifest.Phase | Should -Be 'shipped'

        # Every album reached a terminal status, and every one of them was logged. The
        # production signature was exactly this count being one short.
        @($manifest.Albums | Where-Object { $_.Status -eq 'shipped' }).Count | Should -Be 2
        $log = Get-ChildItem (Join-Path $script:root 'logs') -Filter '*.log' | Select-Object -First 1
        @(Get-Content $log.FullName | Where-Object { $_ -match "`tshipped " }).Count | Should -Be 2
    }

    It 'turns a phase that throws into a logged transient instead of a dead watcher' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            Mock Invoke-PnShipPhase { throw 'the disk went away' }

            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnBatchCycle -Config $c -Transfer $t -Worker $w -Manifest $a.Manifest
        }

        # Returned rather than thrown: the watcher's loop gets to sleep and try again.
        $r.Success | Should -BeFalse
        $r.Outcome | Should -Be 'transient'
        $r.Message | Should -Match 'the disk went away'

        # And it said so. Silence is what made the incident take artifacts to diagnose.
        $log   = Get-ChildItem (Join-Path $script:root 'logs') -Filter '*.log' | Select-Object -First 1
        $lines = @(Get-Content $log.FullName | Where-Object { $_ -match "`tERROR`t" })
        $lines.Count | Should -BeGreaterThan 0
        ($lines -join "`n") | Should -Match 'the disk went away'
        # The phase name, so an operator knows where to look without reading the code.
        ($lines -join "`n") | Should -Match 'ship'

        # The batch is held where it was, not advanced past the phase that failed.
        $batchId  = (Get-ChildItem (Join-Path $script:root 'batches') -Directory)[0].Name
        $manifest = Get-Content (Join-Path $script:root "batches\$batchId\manifest.json") -Raw | ConvertFrom-Json
        $manifest.Phase | Should -Be 'collected'
    }
}
