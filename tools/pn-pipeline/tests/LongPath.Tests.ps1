<#
    Platinum Notes silently skips any track whose path reaches MAX_PATH.

    MEASURED from PlatinumNotesErrorLog.xml, 2026-03-24 to 2026-08-27: 898 events of
    `AnalysisStep.AddFilePropertiesToState` -> `FileInfo.get_Length()` ->
    FileNotFoundException, over 882 distinct paths. **882 of 882 were >= 260 characters,
    and the shortest was exactly 260.** 130 distinct albums affected. PN 10.5.395.0 is a
    .NET Framework app with no long-path support, so the stat throws and the track is
    dropped without PN reporting anything against the album.

    The pipeline only ever saw the consequence: Collect counting fewer `*_pn.*` outputs
    than tracks and quarantining the album with "expected 8 output(s), found 4" -- a true
    statement that names none of the cause, and that a `retry -Album` reproduces exactly.

    Stage now says so up front, before an hour of Platinum Notes is spent on an album that
    cannot finish. It measures the OUTPUT path, because that is the longer one: PN writes
    `<name>_pn.<ext>`, three characters more than it read.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'The path-length rule' {
    It 'measures the OUTPUT path, which is three characters longer than the input' {
        $n = InModuleScope PnPipeline {
            Get-PnProspectiveOutputLength -OutputRoot 'D:\out' -RelPath 'A\B' -FileName '01 Track.flac'
        }
        # D:\out\A\B\01 Track_pn.flac
        $n | Should -Be ('D:\out\A\B\01 Track_pn.flac'.Length)
    }

    It 'finds the tracks Platinum Notes would silently skip' {
        $bad = InModuleScope PnPipeline {
            # 'D:\out\Artist\Album\' is 20 chars and '_pn' adds 3, so the name itself has
            # to carry the rest of the 260.
            $long = ('x' * 250) + '.flac'
            Get-PnOverlongTrack -OutputRoot 'D:\out' -RelPath 'Artist\Album' `
                -FileName @('short.flac', $long) -Limit 260
        }
        @($bad).Count | Should -Be 1
        @($bad)[0].Name | Should -Match '^x+\.flac$'
        @($bad)[0].Length | Should -BeGreaterThan 259
    }

    It 'passes an album that fits' {
        $bad = InModuleScope PnPipeline {
            Get-PnOverlongTrack -OutputRoot 'D:\out' -RelPath 'Artist\Album' `
                -FileName @('01.flac', '02.flac') -Limit 260
        }
        @($bad).Count | Should -Be 0
    }

    It 'treats exactly 260 as too long -- the measured minimum was 260' {
        $bad = InModuleScope PnPipeline {
            # Build a name that lands the output path on exactly 260.
            $root = 'D:\out'; $rel = 'A\B'
            $fixed = (Get-PnProspectiveOutputLength -OutputRoot $root -RelPath $rel -FileName '.flac')
            $pad   = 260 - $fixed
            Get-PnOverlongTrack -OutputRoot $root -RelPath $rel -FileName @((('y' * $pad) + '.flac')) -Limit 260
        }
        @($bad).Count | Should -Be 1
        @($bad)[0].Length | Should -Be 260
    }
}

Describe 'Stage refuses an album Platinum Notes could never finish' {
    BeforeEach {
        $script:root      = Join-Path $TestDrive 'lp'
        $script:completed = Join-Path $script:root 'completed'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }

        $script:cfg = @{
            Root = $script:root
            BatchesDir = (Join-Path $script:root 'batches'); FailedDir = (Join-Path $script:root 'failed')
            StateDir = (Join-Path $script:root 'state');     LogDir    = (Join-Path $script:root 'logs')
            PnInputDir = (Join-Path $script:root '2process'); PnOutputDir = (Join-Path $script:root 'processed')
            LocalCompletedRoot = $script:completed
            LocalMusicDownloadRoot = (Join-Path $script:root 'music_download')
            BatchTargetTracks = 500; BatchMaxGB = 60; MaxTransientAttempts = 5
            DiskMarginGB = 0; StallTimeoutSeconds = 5; PnBatchCeilingHours = 1
            LogRetentionDays = 30; SummaryTime = '08:00'; NtfyUrl = 'http://127.0.0.1:9/x'
            CleanEmptySourceDirs = $true; OutputRecheckMs = 20
            # A small limit keeps the fixture off the real filesystem's own MAX_PATH,
            # which would stop the test creating its own files.
            MaxOutputPathLength = 90
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir','LocalCompletedRoot','LocalMusicDownloadRoot')) {
            New-Item -ItemType Directory -Path $script:cfg[$k] -Force | Out-Null
        }
    }

    It 'quarantines the long album, keeps the short one, and names the offending track' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }

            foreach ($n in @('Fits', 'TooLong')) {
                $d = Join-Path $c.LocalCompletedRoot "A\$n"
                New-Item -ItemType Directory -Path $d -Force | Out-Null
                'a' | Set-Content (Join-Path $d '01.flac') -NoNewline
            }
            # One track in TooLong whose OUTPUT path passes the configured limit.
            'a' | Set-Content (Join-Path (Join-Path $c.LocalCompletedRoot 'A\TooLong') (('z' * 60) + '.flac')) -NoNewline

            $t = New-PnTransfer -Config $c -Kind 'Local'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase  -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase -Config $c -Manifest $a.Manifest              | Out-Null
        }

        $batchId  = (Get-ChildItem (Join-Path $script:root 'batches') -Directory)[0].Name
        $manifest = Get-Content (Join-Path $script:root "batches\$batchId\manifest.json") -Raw | ConvertFrom-Json

        @($manifest.Albums | Where-Object { $_.RelPath -eq 'A\TooLong' })[0].Status | Should -Be 'quarantined'
        @($manifest.Albums | Where-Object { $_.RelPath -eq 'A\Fits'    })[0].Status | Should -Be 'pending'
        # A STAGE quarantine: Platinum Notes never saw it, so a track budget must not spend it.
        @($manifest.Albums | Where-Object { $_.RelPath -eq 'A\TooLong' })[0].QuarantinedAfterPhase | Should -Be 'pulled'

        $log = Get-ChildItem (Join-Path $script:root 'logs') -Filter 'pipeline-*.log' | Select-Object -First 1
        $text = Get-Content $log.FullName -Raw
        $text | Should -Match 'Platinum Notes cannot open'
        $text | Should -Match 'zzz'          # the offending track is named
    }

    It 'leaves every album alone when the limit is disabled' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $c['MaxOutputPathLength'] = 0     # 0 disables the check entirely

            $d = Join-Path $c.LocalCompletedRoot 'A\TooLong'
            New-Item -ItemType Directory -Path $d -Force | Out-Null
            'a' | Set-Content (Join-Path $d (('z' * 60) + '.flac')) -NoNewline

            $t = New-PnTransfer -Config $c -Kind 'Local'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase  -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase -Config $c -Manifest $a.Manifest              | Out-Null
        }

        $batchId  = (Get-ChildItem (Join-Path $script:root 'batches') -Directory)[0].Name
        $manifest = Get-Content (Join-Path $script:root "batches\$batchId\manifest.json") -Raw | ConvertFrom-Json
        @($manifest.Albums | Where-Object { $_.RelPath -eq 'A\TooLong' })[0].Status | Should -Be 'pending'
    }
}
