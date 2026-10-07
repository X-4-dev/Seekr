<#
    A batch Platinum Notes never starts on is not held for ever.

    THE INCIDENT (2026-09-29, batch 2026-09-29T034611, one album, 16 tracks).
    `Johnny Dodds\Great Original Performances 1923-1929` arrived hard-clipped at the source:
    valid MP3 frames around a full-scale square wave. Platinum Notes errored on every track.
    In its first batch it was the one album of 43 with no output, and Collect quarantined it.
    The track budget then left room for 23 tracks, so the retry source offered it ALONE.

    A batch where Platinum Notes masters nothing reads as "Platinum Notes is broken", never
    as "these albums are bad". So the spent ladder returned 'systemic', the watcher stopped,
    the watchdog restarted it, and Get-PnActiveManifest handed back the same staged batch.
    The cycle took 1 h 50 min, restarted Platinum Notes every 7 minutes, and nothing bounded it.
    The per-batch handover counter was being written (it read 2) and never read.

    Operator's ruling: do not hold the batch for an album failure like this. The albums get
    their retries and are then deleted, and the batch moves on. So:

      * a batch made ONLY of retried albums is quarantined on its first spent ladder. Each
        was already quarantined once, which is evidence against the album that a fresh
        batch lacks. The quarantine budget (MaxQuarantineAttempts) then condemns and
        deletes them exactly as it does for any other twice-failed album;
      * any other batch is quarantined once it has spent MaxHandoverLadders ladders, counted
        across watcher restarts. Below that it still stops 'systemic', because a fresh batch
        that never starts is far more likely an outage than 500 bad albums.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-NsConfig {
        $root = Join-Path $TestDrive ('ns' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $cfg = @{
            Root                  = $root
            BatchesDir            = (Join-Path $root 'batches')
            FailedDir             = (Join-Path $root 'failed')
            StateDir              = (Join-Path $root 'state')
            LogDir                = (Join-Path $root 'logs')
            PnInputDir            = (Join-Path $root '2process')
            PnOutputDir           = (Join-Path $root 'processed')
            NtfyUrl               = 'http://127.0.0.1:9/x'
            MaxTransientAttempts  = 5
            MaxQuarantineAttempts = 2
            MaxHandoverLadders    = 3
            # One attempt per ladder, no waiting: these tests are about what happens when a
            # ladder is spent, not about the ladder.
            HandoverRetrySeconds  = 0
            HandoverRetryMinutes  = 0
            # Never the real PN log on this box (PN is installed here): a licensing event in
            # it would hold the batch and flip these tests.
            PnErrorLogPath        = (Join-Path $root 'no-pn-log.xml')
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $cfg[$k] -Force | Out-Null
        }
        return $cfg
    }

    # Stages each album where the pipeline would -- _src_<source>\ unless 'default' -- and
    # returns a staged manifest holding them. Albums are @{ RelPath; Source }.
    function New-NsBatch {
        param([hashtable]$Config, [string]$BatchId, [object[]]$Albums)
        return (InModuleScope PnPipeline -Parameters @{ c = $Config; id = $BatchId; albums = $Albums } {
            param($c, $id, $albums)
            $list = foreach ($a in $albums) {
                $stage = [System.IO.Path]::Combine($c.PnInputDir, (Get-PnStageRelPath -Source $a.Source -RelPath $a.RelPath))
                New-Item -ItemType Directory -Path $stage -Force | Out-Null
                Set-Content -LiteralPath ([System.IO.Path]::Combine($stage, '01.mp3')) -Value 'a'
                [PSCustomObject]@{ RelPath = $a.RelPath; TrackCount = 1; Bytes = [long]1; Source = $a.Source }
            }
            $m = New-PnManifest -BatchId $id -Now (Get-Date) -Units @(
                [PSCustomObject]@{ Name = 'Artist'; TrackCount = @($list).Count; Bytes = [long]@($list).Count
                                   OldestWrite = (Get-Date); Albums = @($list) })
            $m.Phase = 'staged'
            Save-PnManifest -Config $c -Manifest $m
            $m
        })
    }

    # One Process phase against a Platinum Notes that never produces anything. -Lost makes
    # it one that starts and then dies every time instead (AppLost), still mastering nothing.
    function Invoke-NsProcess {
        param([hashtable]$Config, [object]$Manifest, [switch]$Lost, [string]$Reason = 'processing never started')
        return (InModuleScope PnPipeline -Parameters @{ c = $Config; m = $Manifest; lost = [bool]$Lost; why = $Reason } {
            param($c, $m, $lost, $why)
            Mock Invoke-RestMethod { }
            $w = [PSCustomObject]@{ Lost = $lost; Why = $why }
            $w | Add-Member -MemberType ScriptMethod -Name ProcessBatch -Value {
                param([string]$InputRoot, [string]$OutputRoot, [string[]]$AudioPaths)
                if ($this.Lost) {
                    return [PSCustomObject]@{ Success = $false; Started = $true; AppLost = $true
                                              Reason = 'Platinum Notes was absent when the batch stalled' }
                }
                return [PSCustomObject]@{ Success = $false; Started = $false; Reason = $this.Why }
            }
            $m.Phase = 'staged'
            $res = Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $m
            [PSCustomObject]@{
                Success  = $res.Success
                Outcome  = $res.Outcome
                Phase    = $m.Phase
                Statuses = @(@($m.Albums) | ForEach-Object { [string]$_.Status })
                Ladders  = (Get-PnAttempt -Config $c -Key "$($m.BatchId)|process" -Phase 'handover' -Kind 'fault')
                Lost     = (Get-PnAttempt -Config $c -Key "$($m.BatchId)|process" -Phase 'applost' -Kind 'fault')
            }
        })
    }

    function Get-NsQuarantineCount {
        param([hashtable]$Config, [string]$RelPath)
        return (InModuleScope PnPipeline -Parameters @{ c = $Config; rel = $RelPath } {
            param($c, $rel)
            Get-PnAttempt -Config $c -Key (Get-PnQuarantineAttemptKey -RelPath $rel) -Phase 'quarantine' `
                          -Release (Get-PnAlbumRelease -TrackCount 1 -Bytes 1)
        })
    }

    function Get-NsLog {
        param([hashtable]$Config)
        return (@(Get-ChildItem -LiteralPath $Config.LogDir -Filter '*.log' |
                  ForEach-Object { Get-Content -LiteralPath $_.FullName -Raw }) -join "`n")
    }
}

Describe 'Get-PnMaxHandoverLadders' {
    It 'defaults to 3, reads anything below 1 as the default, and honours the rest' {
        # Same rule as Get-PnMaxQuarantineAttempts: 0 is not "never hold", it is unset.
        $r = InModuleScope PnPipeline {
            @((Get-PnMaxHandoverLadders -Config @{}),
              (Get-PnMaxHandoverLadders -Config @{ MaxHandoverLadders = 0 }),
              (Get-PnMaxHandoverLadders -Config @{ MaxHandoverLadders = 1 }),
              (Get-PnMaxHandoverLadders -Config @{ MaxHandoverLadders = 7 }))
        }
        $r | Should -Be @(3, 3, 1, 7)
    }

    It 'is a default of Get-PnConfig and reloads live' {
        $r = InModuleScope PnPipeline {
            [PSCustomObject]@{
                Live = ($script:PnLiveConfigKeys -contains 'MaxHandoverLadders')
            }
        }
        $r.Live | Should -BeTrue
    }
}

Describe 'A batch of retried albums Platinum Notes never starts on' {
    It 'is quarantined on its first spent ladder, and the batch moves on' {
        $cfg = New-NsConfig
        $m = New-NsBatch -Config $cfg -BatchId 'R1' -Albums @(@{ RelPath = 'Johnny Dodds\Great'; Source = 'retry' })

        $r = Invoke-NsProcess -Config $cfg -Manifest $m

        $r.Success  | Should -BeTrue
        $r.Outcome  | Should -Be 'ok' -Because 'holding it is the loop: systemic, watchdog restart, same batch'
        $r.Phase    | Should -Be 'processed'
        $r.Statuses | Should -Be @('quarantined')
        $r.Ladders  | Should -Be 0 -Because 'the batch left the phase, so its handover counter is spent'
        # Its second quarantine: the retry source is the record of the first, and the
        # default budget of 2 is now reached, so the next Housekeep condemns it.
        Get-NsQuarantineCount -Config $cfg -RelPath 'Johnny Dodds\Great' | Should -Be 2
        Test-Path -LiteralPath (Join-Path $cfg.FailedDir 'R1\_src_retry\Johnny Dodds\Great\input\01.mp3') |
            Should -BeTrue -Because 'the input half is saved, as every quarantine saves it'
        Get-NsLog -Config $cfg | Should -Match 'every album in it was already quarantined once'
    }

    It 'is not quarantined early when a fresh album rides along' {
        # A fresh album has no evidence against it, so the batch is judged by the ladder
        # count like any other.
        $cfg = New-NsConfig
        $m = New-NsBatch -Config $cfg -BatchId 'R2' -Albums @(
            @{ RelPath = 'Johnny Dodds\Great'; Source = 'retry' }
            @{ RelPath = 'Someone\Fresh';      Source = 'stack1' })

        $r = Invoke-NsProcess -Config $cfg -Manifest $m

        $r.Outcome  | Should -Be 'systemic'
        $r.Phase    | Should -Be 'staged'
        $r.Statuses | Should -Be @('pending', 'pending')
        $r.Ladders  | Should -Be 1
    }
}

Describe 'A batch Platinum Notes never starts on because it is unlicensed' {
    It 'is held, not quarantined, even when every album is a retry' {
        # Collect's rule, applied where this path judges instead of Collect: a licence
        # failure masters nothing, and that is the box, not the albums.
        $cfg = New-NsConfig
        $log = Join-Path $cfg.Root 'PlatinumNotesErrorLog.xml'
        $cfg.PnErrorLogPath = $log
        $m = New-NsBatch -Config $cfg -BatchId 'L1' -Albums @(@{ RelPath = 'Johnny Dodds\Great'; Source = 'retry' })
        $when = (Get-Date).ToUniversalTime().AddMinutes(1).ToString('o')
        Set-Content -LiteralPath $log -Value ("<E2ETraceEvent><System><TimeCreated SystemTime=`"$when`" /></System>" +
            "<ApplicationData><TraceData><DataItem>System.ServiceModel.EndpointNotFoundException: no endpoint at " +
            "Platinum_Notes.Online.ILicenseServiceAsync.CheckLicense</DataItem></TraceData></ApplicationData></E2ETraceEvent>")

        $r = Invoke-NsProcess -Config $cfg -Manifest $m

        $r.Outcome  | Should -Be 'systemic'
        $r.Phase    | Should -Be 'staged'
        $r.Statuses | Should -Be @('pending')
        Get-NsLog -Config $cfg | Should -Match 'LICENSING failure'
    }
}

Describe 'A fresh batch Platinum Notes never starts on' {
    It 'is held for its first MaxHandoverLadders - 1 ladders, as an outage' {
        $cfg = New-NsConfig
        $m = New-NsBatch -Config $cfg -BatchId 'F1' -Albums @(@{ RelPath = 'Artist\Album'; Source = 'stack1' })

        $one = Invoke-NsProcess -Config $cfg -Manifest $m
        $two = Invoke-NsProcess -Config $cfg -Manifest $m

        foreach ($r in @($one, $two)) {
            $r.Outcome  | Should -Be 'systemic'
            $r.Phase    | Should -Be 'staged'
            $r.Statuses | Should -Be @('pending')
        }
        $two.Ladders | Should -Be 2
        Get-NsLog -Config $cfg | Should -Match 'ladder 2 of 3'
    }

    It 'is quarantined on ladder MaxHandoverLadders, across watcher restarts, and moves on' {
        $cfg = New-NsConfig
        $m = New-NsBatch -Config $cfg -BatchId 'F2' -Albums @(
            @{ RelPath = 'Artist\Album'; Source = 'stack1' }
            @{ RelPath = 'Artist\Other'; Source = 'stack1' })
        # Two ladders spent by earlier watcher runs: the counter is what survives a restart.
        InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            foreach ($i in 1..2) { $null = Add-PnAttempt -Config $c -Key 'F2|process' -Phase 'handover' -Kind 'fault' }
        }

        $r = Invoke-NsProcess -Config $cfg -Manifest $m

        $r.Success  | Should -BeTrue
        $r.Outcome  | Should -Be 'ok'
        $r.Phase    | Should -Be 'processed'
        $r.Statuses | Should -Be @('quarantined', 'quarantined')
        $r.Ladders  | Should -Be 0
        # FIRST quarantine each: a fresh album keeps its one retry.
        Get-NsQuarantineCount -Config $cfg -RelPath 'Artist\Album' | Should -Be 1
        Get-NsLog -Config $cfg | Should -Match '3 handover ladder\(s\)'
    }

    It 'honours a raised MaxHandoverLadders' {
        $cfg = New-NsConfig
        $cfg.MaxHandoverLadders = 5
        $m = New-NsBatch -Config $cfg -BatchId 'F3' -Albums @(@{ RelPath = 'Artist\Album'; Source = 'stack1' })
        InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            foreach ($i in 1..2) { $null = Add-PnAttempt -Config $c -Key 'F3|process' -Phase 'handover' -Kind 'fault' }
        }

        $r = Invoke-NsProcess -Config $cfg -Manifest $m

        $r.Outcome | Should -Be 'systemic'
        $r.Ladders | Should -Be 3
    }
}

Describe 'A batch Platinum Notes keeps dying on, having mastered nothing' {
    <#
        The same loop through the AppLost door. Each tick relaunches Platinum Notes; once
        MaxTransientAttempts relaunches are spent with nothing mastered, the phase stops
        'systemic' and the watchdog restarts into the same batch.

        Until 2.52.0 each such stop counted as a ladder and the batch was quarantined at
        MaxHandoverLadders, a retry-only batch at its first. Operator, 2026-10-07: a PN that
        vanishes is an outage, and an outage stops the pipeline. It never quarantines,
        copies or deletes, however many stops it costs.
    #>

    It 'holds a fresh batch through its relaunches, then stops on every restart and never quarantines' {
        $cfg = New-NsConfig
        $cfg.MaxTransientAttempts = 2
        $m = New-NsBatch -Config $cfg -BatchId 'A1' -Albums @(@{ RelPath = 'Artist\Album'; Source = 'stack1' })

        $seen = foreach ($i in 1..4) { Invoke-NsProcess -Config $cfg -Manifest $m -Lost }

        @($seen | ForEach-Object { $_.Outcome }) | Should -Be @('transient', 'systemic', 'systemic', 'systemic') `
            -Because 'one relaunch, then a stop on every watchdog restart, past what MaxHandoverLadders used to allow'
        $seen[3].Statuses | Should -Be @('pending')
        $seen[3].Phase    | Should -Be 'staged'
        Get-NsQuarantineCount -Config $cfg -RelPath 'Artist\Album' | Should -Be 0
        Get-NsLog -Config $cfg | Should -Match 'outage is never charged to the albums'
    }

    It 'stops a retry-only batch too, and does not spend its last strike' {
        $cfg = New-NsConfig
        $cfg.MaxTransientAttempts = 2
        $m = New-NsBatch -Config $cfg -BatchId 'A2' -Albums @(@{ RelPath = 'Johnny Dodds\Great'; Source = 'retry' })

        $one = Invoke-NsProcess -Config $cfg -Manifest $m -Lost
        $two = Invoke-NsProcess -Config $cfg -Manifest $m -Lost

        $one.Outcome  | Should -Be 'transient' -Because 'a relaunch is still owed before anything is decided'
        $two.Outcome  | Should -Be 'systemic'
        $two.Statuses | Should -Be @('pending')
        Get-NsQuarantineCount -Config $cfg -RelPath 'Johnny Dodds\Great' | Should -Be 0
    }
}

Describe 'End to end: the 2026-09-29 loop' {
    It 'condemns a retried album Platinum Notes never starts on, and retires its batch' {
        $root = Join-Path $TestDrive ('e2e' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $src  = Join-Path $root 'stack1'
        $dest = Join-Path $root 'music_download'
        $cfg = @{
            Root = $root
            BatchesDir = (Join-Path $root 'batches'); FailedDir = (Join-Path $root 'failed')
            StateDir   = (Join-Path $root 'state');   LogDir    = (Join-Path $root 'logs')
            PnInputDir = (Join-Path $root '2process'); PnOutputDir = (Join-Path $root 'processed')
            NtfyUrl = ''; BatchTargetTracks = 500; BatchMaxGB = 60
            MaxTransientAttempts = 3; MaxQuarantineAttempts = 2; MaxHandoverLadders = 3
            HandoverRetrySeconds = 0; HandoverRetryMinutes = 0
            CleanEmptySourceDirs = $true; MaxAlbumDisambiguation = 20
            MaxOutputPathLength = 0; LogRetentionDays = 30; DiskMarginGB = 0
            Sources = @(@{ Name = 'stack1'; CompletedPath = $src; LocalCompletedRoot = $src })
            Destination = @{ MusicDownloadPath = $dest; LocalMusicDownloadRoot = $dest }
        }
        foreach ($d in @($cfg.BatchesDir, $cfg.FailedDir, $cfg.StateDir, $cfg.LogDir,
                         $cfg.PnInputDir, $cfg.PnOutputDir, $src, $dest)) {
            New-Item -ItemType Directory -Path $d -Force | Out-Null
        }
        # Batch 1 as it happened: the bad album and a good companion. PN masters the
        # companion and nothing of the other, so Collect quarantines it (1 of 2).
        foreach ($n in @('Great', 'Keep')) {
            $alb = Join-Path $src "Johnny Dodds\$n"
            New-Item -ItemType Directory -Path $alb -Force | Out-Null
            Set-Content -LiteralPath (Join-Path $alb '01.flac') -Value ('x' * 10) -NoNewline
        }

        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $w1 = New-PnWorker -Config $c -Kind 'Mock'
                $w1.DropRelPaths = @('_src_stack1\Johnny Dodds\Great')
                $a1 = Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)
                Invoke-PnBatchCycle -Config $c -TransferSet $set -Worker $w1 -Manifest $a1.Manifest | Out-Null

                # Batch 2: the retry source offers it ALONE, and PN never starts on it.
                $w2 = [PSCustomObject]@{ Calls = 0 }
                $w2 | Add-Member -MemberType ScriptMethod -Name ProcessBatch -Value {
                    param([string]$InputRoot, [string]$OutputRoot, [string[]]$AudioPaths)
                    $this.Calls++
                    return [PSCustomObject]@{ Success = $false; Started = $false; Reason = 'processing never started' }
                }
                $a2 = Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date).AddSeconds(5)
                $only = @(@($a2.Manifest.Albums) | ForEach-Object { "$($_.Source)|$($_.RelPath)" })
                $cycle = Invoke-PnBatchCycle -Config $c -TransferSet $set -Worker $w2 -Manifest $a2.Manifest

                [PSCustomObject]@{
                    Only    = $only
                    Success = $cycle.Success
                    Outcome = $cycle.Outcome
                    Phase   = (Get-PnManifest -Config $c -BatchId $a2.Manifest.BatchId).Phase
                    Calls   = $w2.Calls
                    Entries = @(Get-PnQuarantineEntry -Config $c).Count
                }
            }
            finally { $set.Dispose() }
        }

        $r.Only    | Should -Be @('retry|Johnny Dodds\Great') -Because 'this is the incident shape'
        $r.Calls   | Should -Be 1 -Because 'one ladder, then the album is judged'
        $r.Success | Should -BeTrue
        $r.Outcome | Should -Not -Be 'systemic'
        $r.Phase   | Should -Be 'done' -Because 'the batch retired instead of being handed back'
        $r.Entries | Should -Be 0 -Because 'its second quarantine spent the budget, and Housekeep condemned it'
        Get-NsLog -Config $cfg | Should -Match "Johnny Dodds\\Great\tcondemned and DELETED[^\n]*2 quarantine\(s\) against a budget of 2"
    }
}

Describe 'A Platinum Notes outage stops the pipeline and touches nothing (2.52.0)' {
    <#
        2026-10-05 to 10-07: PN came up zoomed but short of full screen, every ADD FOLDER
        click missed, and the MaxHandoverLadders rule quarantined two whole batches (466 and
        620 albums). Operator: "PN outages should just stop the pipeline. It shouldn't be
        copying data or deleting it." One or two albums still go through retry and deletion.
    #>

    It 'stops a fresh batch PN cannot be driven on, past MaxHandoverLadders, and moves nothing' {
        $cfg = New-NsConfig
        $m = New-NsBatch -Config $cfg -BatchId 'O1' -Albums @(
            @{ RelPath = 'Artist\One'; Source = 'stack1' }, @{ RelPath = 'Artist\Two'; Source = 'stack1' })
        $why = 'pn control failed: ADD FOLDER did not open the Browse For Folder dialog.'

        $seen = foreach ($i in 1..5) { Invoke-NsProcess -Config $cfg -Manifest $m -Reason $why }

        @($seen | ForEach-Object { $_.Outcome }) | Should -Be @('systemic', 'systemic', 'systemic', 'systemic', 'systemic')
        $seen[4].Statuses | Should -Be @('pending', 'pending')
        $seen[4].Phase    | Should -Be 'staged'
        @(Get-ChildItem -LiteralPath $cfg.FailedDir -Recurse -Force).Count | Should -Be 0 -Because 'nothing is copied to failed\'
        Get-NsQuarantineCount -Config $cfg -RelPath 'Artist\One' | Should -Be 0 -Because 'an outage spends no strike'
        Get-NsLog -Config $cfg | Should -Match 'outage is never charged to the albums'
    }

    It 'stops a retry-only batch PN cannot be driven on, instead of judging it at its first ladder' {
        $cfg = New-NsConfig
        $m = New-NsBatch -Config $cfg -BatchId 'O2' -Albums @(@{ RelPath = 'Johnny Dodds\Great'; Source = 'retry' })

        $r = Invoke-NsProcess -Config $cfg -Manifest $m -Reason 'pn control failed: Timed out waiting for the mik-pnpipe named pipe.'

        $r.Outcome  | Should -Be 'systemic'
        $r.Statuses | Should -Be @('pending') -Because 'its last strike would delete the only copy'
    }

    It 'stops instead of quarantining when more than MaxBatchQuarantines never started' {
        $cfg = New-NsConfig
        $albums = foreach ($i in 1..11) { @{ RelPath = "Artist\Album $i"; Source = 'stack1' } }
        $m = New-NsBatch -Config $cfg -BatchId 'O3' -Albums $albums

        $seen = foreach ($i in 1..4) { Invoke-NsProcess -Config $cfg -Manifest $m }

        @($seen | ForEach-Object { $_.Outcome }) | Should -Be @('systemic', 'systemic', 'systemic', 'systemic')
        @($seen[3].Statuses | Select-Object -Unique) | Should -Be @('pending')
        @(Get-ChildItem -LiteralPath $cfg.FailedDir -Recurse -Force).Count | Should -Be 0
        Get-NsLog -Config $cfg | Should -Match 'More than MaxBatchQuarantines \(10\)'
    }

    It 'still judges a few albums that never started, at MaxHandoverLadders (the 2026-09-29 ruling)' {
        $cfg = New-NsConfig
        $m = New-NsBatch -Config $cfg -BatchId 'O4' -Albums @(@{ RelPath = 'Artist\Clipped'; Source = 'stack1' })

        $seen = foreach ($i in 1..3) { Invoke-NsProcess -Config $cfg -Manifest $m }

        @($seen | ForEach-Object { $_.Outcome }) | Should -Be @('systemic', 'systemic', 'ok')
        $seen[2].Statuses | Should -Be @('quarantined')
    }

    It 'judges a batch of two that never started, but stops a batch of three (a whole batch)' {
        # "A single album should be deleted as before, but it shouldn't be applied to the
        # entire batch." Up to two albums are judged; a whole batch above that is a pipeline
        # failure even when MaxBatchQuarantines would allow it.
        $cfg = New-NsConfig
        $cfg.MaxBatchQuarantines = 20
        $two   = New-NsBatch -Config $cfg -BatchId 'O5' -Albums @(
            @{ RelPath = 'Artist\One'; Source = 'stack1' }, @{ RelPath = 'Artist\Two'; Source = 'stack1' })
        $three = New-NsBatch -Config $cfg -BatchId 'O6' -Albums @(
            @{ RelPath = 'Band\One'; Source = 'stack1' }, @{ RelPath = 'Band\Two'; Source = 'stack1' },
            @{ RelPath = 'Band\Three'; Source = 'stack1' })

        $a = foreach ($i in 1..3) { Invoke-NsProcess -Config $cfg -Manifest $two }
        $b = foreach ($i in 1..3) { Invoke-NsProcess -Config $cfg -Manifest $three }

        $a[2].Outcome | Should -Be 'ok'
        @($a[2].Statuses | Select-Object -Unique) | Should -Be @('quarantined')
        $b[2].Outcome | Should -Be 'systemic'
        @($b[2].Statuses | Select-Object -Unique) | Should -Be @('pending')
    }
}
