BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Pipeline phases' {
    BeforeEach {
        $script:root      = Join-Path $TestDrive 'pipe'
        $script:completed = Join-Path $TestDrive 'completed'
        $script:musicDl   = Join-Path $TestDrive 'music_download'

        # TestDrive is per-Describe: every phase test needs a clean world, or a batch
        # left behind by the test before it changes what Assemble sees.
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
            MaxTransientAttempts   = 3
            DiskMarginGB           = 0
            StallTimeoutSeconds    = 5
            PnBatchCeilingHours    = 1
            LogRetentionDays       = 30
            NtfyUrl                = 'http://127.0.0.1:9/x'
            CleanEmptySourceDirs   = $true
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $script:cfg[$k] -Force | Out-Null
        }
        New-Item -ItemType Directory -Path $script:musicDl -Force | Out-Null

        # Two albums by one artist, plus artwork that must NOT ride along.
        foreach ($name in @('One', 'Two')) {
            $dir = Join-Path $script:completed "Artist\$name"
            New-Item -ItemType Directory -Path $dir -Force | Out-Null
            'a' | Set-Content (Join-Path $dir '01.flac') -NoNewline
            'b' | Set-Content (Join-Path $dir '02.flac') -NoNewline
        }
        'art' | Set-Content (Join-Path $script:completed 'Artist\One\cover.jpg') -NoNewline

        Get-ChildItem -LiteralPath $script:completed -Recurse | ForEach-Object {
            $_.LastWriteTime = (Get-Date).AddHours(-3)
        }
    }

    It 'assembles a batch holding the whole artist' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $t = New-PnTransfer -Config $c -Kind 'Local'
            Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
        }
        $r.Success | Should -BeTrue
        @($r.Manifest.Albums).Count | Should -Be 2
        $r.Manifest.Phase | Should -Be 'assembled'
    }

    It 'gives the batch a fresh id when the previous batch took this second' {
        # A batch can finish in the second it started (every album ceded at Pull). Reusing
        # its id would overwrite its manifest and skip the next batch in the budget count.
        $when = [datetime]'2026-09-26T14:05:12'
        New-Item -ItemType Directory -Path (Join-Path $script:cfg.BatchesDir '2026-09-26T140512') -Force | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; when = $when } {
            param($c, $when)
            $t = New-PnTransfer -Config $c -Kind 'Local'
            Invoke-PnAssemblePhase -Config $c -Transfer $t -Now $when
        }
        $r.Success | Should -BeTrue
        $r.Manifest.BatchId | Should -Be '2026-09-26T140513'
    }

    It 'assembles immediately even when every album was written a moment ago' {
        # There is no quiet period any more: beets only moves an album into /completed
        # once it is finished, so a fresh timestamp carries no information about whether
        # the album is still arriving.
        Get-ChildItem -LiteralPath $script:completed -Recurse | ForEach-Object {
            $_.LastWriteTime = (Get-Date)
        }
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $t = New-PnTransfer -Config $c -Kind 'Local'
            Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
        }
        $r.Success | Should -BeTrue
        $r.Outcome | Should -Be 'ok'
    }

    It 'pulls the batch and deletes each album from completed' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase -Config $c -Transfer $t -Manifest $a.Manifest
        }
        $r.Success | Should -BeTrue
        Test-Path (Join-Path $script:cfg.PnInputDir 'Artist\One\01.flac') | Should -BeTrue
        Test-Path (Join-Path $script:completed 'Artist\One')              | Should -BeFalse
    }

    It 'leaves no empty artist directory behind in the source' {
        # Pull deletes the album it took, not the artist directory above it, so a consumed
        # unit used to stay in CompletedPath forever as an empty shell -- and every later
        # Assemble paid a round trip to list it.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase -Config $c -Transfer $t -Manifest $a.Manifest
        } | Out-Null
        Test-Path (Join-Path $script:completed 'Artist') | Should -BeFalse
    }

    It 'keeps a source directory that holds files the pipeline never takes' {
        # No audio, so Assemble never selects it -- and the sweep must still leave it
        # alone, because it is not empty. Only empty directories go.
        $keep = Join-Path $script:completed 'Other\Album'
        New-Item -ItemType Directory -Path $keep -Force | Out-Null
        'art' | Set-Content (Join-Path $keep 'cover.jpg') -NoNewline

        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase -Config $c -Transfer $t -Manifest $a.Manifest
        } | Out-Null
        Test-Path (Join-Path $keep 'cover.jpg') | Should -BeTrue
    }

    It 'leaves the source alone when CleanEmptySourceDirs is off' {
        $script:cfg.CleanEmptySourceDirs = $false
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase -Config $c -Transfer $t -Manifest $a.Manifest
        } | Out-Null
        Test-Path (Join-Path $script:completed 'Artist') | Should -BeTrue
    }

    It 'refuses to stage when the output folder is dirty and quarantines the orphan' {
        'junk' | Set-Content (Join-Path $script:cfg.PnOutputDir 'stray_pn.mp3')
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnStagePhase -Config $c -Manifest $a.Manifest
        }
        $r.Success | Should -BeTrue      # recovered, not fatal
        (Get-ChildItem $script:cfg.PnOutputDir -File).Count | Should -Be 0
        (Get-ChildItem $script:cfg.FailedDir -Recurse -Filter 'stray_pn.mp3').Count | Should -Be 1
    }

    It 'names the album directories an orphan holds, since nothing else ever will' {
        # orphaned-output-* has no album identity and the next sweep deletes it. Before
        # 2.49.1 neither log line said what was inside, so nothing did once it was gone.
        $d = Join-Path $script:cfg.PnOutputDir 'Old Artist\Old Album'
        New-Item -ItemType Directory -Path $d -Force | Out-Null
        'junk' | Set-Content (Join-Path $d '01_pn.mp3')
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnStagePhase -Config $c -Manifest $a.Manifest | Out-Null
        }
        $lines = @(Get-ChildItem $script:cfg.LogDir -Filter 'pipeline-*.log' |
                   ForEach-Object { Get-Content -LiteralPath $_.FullName } |
                   Where-Object { $_ -match 'orphaned output moved to' })
        $lines[-1] | Should -Match ([regex]::Escape("it holds 'Old Artist\Old Album'"))
    }

    It 'collects complete albums and leaves their artwork behind' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null
            Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest
        }
        $r.Success | Should -BeTrue
        Test-Path (Join-Path $script:cfg.PnOutputDir 'Artist\One\01_pn.mp3') | Should -BeTrue
        # An audio pipeline: only mastered tracks ship. Nothing non-audio rides along.
        Test-Path (Join-Path $script:cfg.PnOutputDir 'Artist\One\cover.jpg') | Should -BeFalse
    }

    It 'quarantines only the short album and keeps both of its halves' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $w.DropRelPaths = @('Artist\Two')
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null
            Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest              | Out-Null
        }
        # The input survives in quarantine: /completed no longer has it.
        (Get-ChildItem $script:cfg.FailedDir -Recurse -Filter '01.flac').Count | Should -BeGreaterThan 0
        # And the reason names the tracks that produced nothing, not just the count.
        $v = Get-ChildItem $script:cfg.FailedDir -Recurse -Filter 'verdict.json' | Select-Object -First 1
        (Get-Content -LiteralPath $v.FullName -Raw | ConvertFrom-Json).Reason |
            Should -Be "expected 2 output(s), found 0; no output for '01.flac', '02.flac'"
    }

    It 'ships only the pending albums and marks them shipped' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $w.DropRelPaths = @('Artist\Two')
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null
            Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnShipPhase    -Config $c -Transfer $t -Manifest $a.Manifest
        }
        $r.Success | Should -BeTrue
        Test-Path (Join-Path $script:musicDl 'Artist\One\01_pn.mp3') | Should -BeTrue
        Test-Path (Join-Path $script:musicDl 'Artist\Two')           | Should -BeFalse
    }

    It 'housekeeps both staging trees empty and leaves quarantine alone' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $w.DropRelPaths = @('Artist\Two')
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase      -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase     -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase   -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null
            Invoke-PnCollectPhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnShipPhase      -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnHousekeepPhase -Config $c -Manifest $a.Manifest              | Out-Null
        }
        @(Get-ChildItem $script:cfg.PnInputDir  -Recurse -File).Count | Should -Be 0
        @(Get-ChildItem $script:cfg.PnOutputDir -Recurse -File).Count | Should -Be 0
        # The quarantined album survives housekeeping.
        (Get-ChildItem $script:cfg.FailedDir -Recurse -Filter '01.flac').Count | Should -BeGreaterThan 0
    }

    It 'keeps a resumed pull from transferring the same album twice' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            # /completed is now empty; a re-run must reconcile what is on disk, not fail.
            Invoke-PnPullPhase -Config $c -Transfer $t -Manifest $a.Manifest
        }
        $r.Success | Should -BeTrue
        @(Get-ChildItem (Join-Path $script:cfg.PnInputDir 'Artist\One') -File).Count | Should -Be 3
    }

    It 'survives an album whose name contains glob characters end to end' {
        $odd = Join-Path $script:completed 'Artist\Album [2019] [FLAC]'
        New-Item -ItemType Directory -Path $odd -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $odd '01.flac') -Value 'a' -NoNewline
        Get-ChildItem -LiteralPath $odd -Recurse | ForEach-Object {
            $_.LastWriteTime = (Get-Date).AddHours(-3)
        }

        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null
            Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnShipPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
        }
        Test-Path -LiteralPath (Join-Path $script:musicDl 'Artist\Album [2019] [FLAC]\01_pn.mp3') |
            Should -BeTrue
    }
}

Describe 'Pull when the remote delete fails' {
    BeforeEach {
        $script:root2 = Join-Path $TestDrive 'delfail'
        if (Test-Path $script:root2) { Remove-Item $script:root2 -Recurse -Force }
        $script:cfg2 = @{
            Root                 = $script:root2
            BatchesDir           = (Join-Path $script:root2 'batches')
            FailedDir            = (Join-Path $script:root2 'failed')
            StateDir             = (Join-Path $script:root2 'state')
            LogDir               = (Join-Path $script:root2 'logs')
            PnInputDir           = (Join-Path $script:root2 '2process')
            PnOutputDir          = (Join-Path $script:root2 'processed')
            MaxTransientAttempts = 3
            NtfyUrl              = 'http://127.0.0.1:9/x'
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $script:cfg2[$k] -Force | Out-Null
        }
    }

    It 'records the failure instead of ignoring it' {
        # A delete that fails leaves the album in /completed, so the very next Assemble
        # finds it again: the album is pulled, mastered, shipped and then rediscovered,
        # forever, re-shipping over itself each time. Measured against a real server --
        # RemoveFiles takes a MASK, so a bracketed album name deleted nothing at all.
        # Discarding the result made that completely silent.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg2 } {
            param($c)
            Mock Invoke-RestMethod { }

            # Pull pins a scan session for its delete loop, so a stand-in transfer has to
            # answer the same four-method contract the sweep already relies on.
            $t = [PSCustomObject]@{}
            $t | Add-Member -MemberType ScriptMethod -Name BeginSourceScan -Value { }
            $t | Add-Member -MemberType ScriptMethod -Name EndSourceScan   -Value { }
            $t | Add-Member -MemberType ScriptMethod -Name PullAlbums -Value {
                param([object[]]$Items)
                $out = @()
                foreach ($i in @($Items)) {
                    New-Item -ItemType Directory -Path $i.LocalDir -Force | Out-Null
                    Set-Content -LiteralPath ([IO.Path]::Combine($i.LocalDir, '01.flac')) -Value 'a'
                    $out += [PSCustomObject]@{ RelPath = $i.RelPath; Success = $true }
                }
                return $out
            }
            $t | Add-Member -MemberType ScriptMethod -Name RemoveRemoteAlbum -Value {
                param([string]$RelPath)
                return $false          # the delete did not take
            }

            $m = New-PnManifest -BatchId 'B1' -Now (Get-Date) -Units @(
                [PSCustomObject]@{
                    Name = 'Artist'; TrackCount = 1; Bytes = [long]1; OldestWrite = (Get-Date)
                    Albums = @([PSCustomObject]@{ RelPath = 'Artist\Album [2019]'; TrackCount = 1; Bytes = [long]1 })
                })
            Save-PnManifest -Config $c -Manifest $m
            Invoke-PnPullPhase -Config $c -Transfer $t -Manifest $m | Out-Null
        }

        $log = @(Get-ChildItem -LiteralPath $script:cfg2.LogDir -Filter '*.log' |
                 ForEach-Object { Get-Content -LiteralPath $_.FullName })
        ($log -join "`n") | Should -Match 'ERROR'
        ($log -join "`n") | Should -Match 'Album \[2019\]'

        $alerts = Join-Path $script:cfg2.StateDir 'pending-alerts.txt'
        Test-Path -LiteralPath $alerts | Should -BeTrue
    }
}

Describe 'Pull pins one session for the deletes it makes' {
    BeforeEach {
        $script:root3 = Join-Path $TestDrive 'delpin'
        if (Test-Path $script:root3) { Remove-Item $script:root3 -Recurse -Force }
        $script:cfg3 = @{
            Root                 = $script:root3
            BatchesDir           = (Join-Path $script:root3 'batches')
            FailedDir            = (Join-Path $script:root3 'failed')
            StateDir             = (Join-Path $script:root3 'state')
            LogDir               = (Join-Path $script:root3 'logs')
            PnInputDir           = (Join-Path $script:root3 '2process')
            PnOutputDir          = (Join-Path $script:root3 'processed')
            MaxTransientAttempts = 3
            NtfyUrl              = 'http://127.0.0.1:9/x'
            CleanEmptySourceDirs = $false     # the sweep pins its own session; not under test
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $script:cfg3[$k] -Force | Out-Null
        }

        # A transfer that counts the pin rather than the bytes.
        $script:delSpy = [PSCustomObject]@{
            Began = 0; Ended = 0; Deleted = (New-Object System.Collections.ArrayList)
        }
        $script:delSpy | Add-Member -MemberType ScriptMethod -Name BeginSourceScan -Value { $this.Began++ }
        $script:delSpy | Add-Member -MemberType ScriptMethod -Name EndSourceScan   -Value { $this.Ended++ }
        $script:delSpy | Add-Member -MemberType ScriptMethod -Name PullAlbums -Value {
            param([object[]]$Items, [scriptblock]$OnItemDone)
            $out = @()
            foreach ($i in @($Items)) {
                New-Item -ItemType Directory -Path $i.LocalDir -Force | Out-Null
                Set-Content -LiteralPath ([IO.Path]::Combine($i.LocalDir, '01.flac')) -Value 'a' -NoNewline
                $out += [PSCustomObject]@{ RelPath = $i.RelPath; Success = $true }
            }
            return $out
        }
        $script:delSpy | Add-Member -MemberType ScriptMethod -Name RemoveRemoteAlbum -Value {
            param([string]$RelPath)
            [void]$this.Deleted.Add($RelPath)
            return $true
        }

        $script:delUnits = @([PSCustomObject]@{
            Name = 'Artist'; TrackCount = 3; Bytes = [long]3; OldestWrite = (Get-Date)
            Albums = @(
                [PSCustomObject]@{ RelPath = 'Artist\One';   TrackCount = 1; Bytes = [long]1 },
                [PSCustomObject]@{ RelPath = 'Artist\Two';   TrackCount = 1; Bytes = [long]1 },
                [PSCustomObject]@{ RelPath = 'Artist\Three'; TrackCount = 1; Bytes = [long]1 }
            )
        })
    }

    It 'opens one scan session for the whole delete loop, not one per album' {
        # RemoveRemoteAlbum opened its own session, and Pull calls it once per album,
        # sequentially, on this thread -- after the bytes have already landed. A 180-album
        # batch therefore paid 180 full SSH handshakes with nothing on the progress bar.
        # A directory round trip is ~0.83s on the deployment link and a handshake is
        # several of those, so this is minutes per batch for no work at all.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg3; t = $script:delSpy; u = $script:delUnits } {
            param($c, $t, $u)
            Mock Invoke-RestMethod { }
            $m = New-PnManifest -BatchId 'B1' -Units $u -Now (Get-Date)
            Save-PnManifest -Config $c -Manifest $m
            Invoke-PnPullPhase -Config $c -Transfer $t -Manifest $m
        } | Out-Null

        @($script:delSpy.Deleted).Count | Should -Be 3
        $script:delSpy.Began | Should -Be 1
        $script:delSpy.Ended | Should -Be 1
    }

    It 'deletes the whole batch in one call, not one call per album' {
        # The measured cost this replaces: 0.93s per album against a real server, 76.6s for
        # an 82-album batch, against 20.2s of actual transfer.
        $script:delSpy | Add-Member -MemberType NoteProperty -Name BatchCalls -Value 0 -Force
        $script:delSpy | Add-Member -MemberType ScriptMethod -Name RemoveRemoteAlbums -Value {
            param([string[]]$RelPaths)
            $this.BatchCalls++
            $o = @{}
            foreach ($r in @($RelPaths)) { [void]$this.Deleted.Add($r); $o[$r] = $true }
            return $o
        } -Force

        InModuleScope PnPipeline -Parameters @{ c = $script:cfg3; t = $script:delSpy; u = $script:delUnits } {
            param($c, $t, $u)
            Mock Invoke-RestMethod { }
            $m = New-PnManifest -BatchId 'B3' -Units $u -Now (Get-Date)
            Save-PnManifest -Config $c -Manifest $m
            Invoke-PnPullPhase -Config $c -Transfer $t -Manifest $m
        } | Out-Null

        $script:delSpy.BatchCalls      | Should -Be 1
        @($script:delSpy.Deleted).Count | Should -Be 3
        $script:delSpy.Began           | Should -Be 1
    }

    It 'falls back to deleting one at a time when the batch call fails' {
        # A batch delete that blew up must never be read as "nothing was deleted", because
        # the albums it did remove would then be re-pulled for ever.
        $script:delSpy | Add-Member -MemberType ScriptMethod -Name RemoveRemoteAlbums -Value {
            param([string[]]$RelPaths); throw 'exec channel died'
        } -Force

        InModuleScope PnPipeline -Parameters @{ c = $script:cfg3; t = $script:delSpy; u = $script:delUnits } {
            param($c, $t, $u)
            Mock Invoke-RestMethod { }
            $m = New-PnManifest -BatchId 'B4' -Units $u -Now (Get-Date)
            Save-PnManifest -Config $c -Manifest $m
            Invoke-PnPullPhase -Config $c -Transfer $t -Manifest $m
        } | Out-Null

        # RemoveRemoteAlbum, one per album, picked up the work.
        @($script:delSpy.Deleted).Count | Should -Be 3
        $log = @(Get-ChildItem -LiteralPath $script:cfg3.LogDir -Filter '*.log' |
                 ForEach-Object { Get-Content -LiteralPath $_.FullName })
        ($log -join "`n") | Should -Match 'falling back to one at a time'
    }

    It 'treats an album the delete never reported on as NOT deleted' {
        # The safe reading. A missing verdict costs one redundant cycle; assuming success
        # loses the album from the source silently.
        $script:delSpy | Add-Member -MemberType ScriptMethod -Name RemoveRemoteAlbums -Value {
            param([string[]]$RelPaths)
            $o = @{}
            $o[@($RelPaths)[0]] = $true       # says nothing about the other two
            return $o
        } -Force

        InModuleScope PnPipeline -Parameters @{ c = $script:cfg3; t = $script:delSpy; u = $script:delUnits } {
            param($c, $t, $u)
            Mock Invoke-RestMethod { }
            $m = New-PnManifest -BatchId 'B5' -Units $u -Now (Get-Date)
            Save-PnManifest -Config $c -Manifest $m
            Invoke-PnPullPhase -Config $c -Transfer $t -Manifest $m
        } | Out-Null

        $log = @(Get-ChildItem -LiteralPath $script:cfg3.LogDir -Filter '*.log' |
                 ForEach-Object { Get-Content -LiteralPath $_.FullName })
        @($log | Where-Object { $_ -match 'could NOT be deleted' }).Count | Should -Be 2
    }

    It 'deletes what pulled before any later failure can end the phase' {
        # Ordering that matters: the bookkeeping loop returns early on a pull failure, and
        # anything not yet deleted when it does is stranded for ever -- the next attempt
        # finds it already in PnInputDir, reconciles it, and never considers it for deletion
        # again. Deleting first means one album's failure cannot strand the others.
        $spy = [PSCustomObject]@{ Began = 0; Ended = 0; Deleted = (New-Object System.Collections.ArrayList) }
        $spy | Add-Member ScriptMethod BeginSourceScan { $this.Began++ }
        $spy | Add-Member ScriptMethod EndSourceScan   { $this.Ended++ }
        $spy | Add-Member ScriptMethod PullAlbums {
            param([object[]]$Items, [scriptblock]$OnItemDone)
            $out = @()
            foreach ($i in @($Items)) {
                # The FIRST album fails, and that is the whole point: the bookkeeping loop
                # reaches it before it would ever have reached the other two, and returns.
                # Anything deleted only inside that loop is therefore never deleted at all.
                $good = ($i.RelPath -ne 'Artist\One')
                if ($good) {
                    New-Item -ItemType Directory -Path $i.LocalDir -Force | Out-Null
                    Set-Content -LiteralPath ([IO.Path]::Combine($i.LocalDir, '01.flac')) -Value 'a' -NoNewline
                }
                $out += [PSCustomObject]@{ RelPath = $i.RelPath; Success = $good }
            }
            return $out
        }
        $spy | Add-Member ScriptMethod RemoveRemoteAlbums {
            param([string[]]$RelPaths)
            $o = @{}
            foreach ($r in @($RelPaths)) { [void]$this.Deleted.Add($r); $o[$r] = $true }
            return $o
        }
        $spy | Add-Member ScriptMethod RemoveRemoteAlbum { param($r) [void]$this.Deleted.Add($r); return $true }

        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg3; t = $spy; u = $script:delUnits } {
            param($c, $t, $u)
            Mock Invoke-RestMethod { }
            $m = New-PnManifest -BatchId 'B6' -Units $u -Now (Get-Date)
            Save-PnManifest -Config $c -Manifest $m
            Invoke-PnPullPhase -Config $c -Transfer $t -Manifest $m
        }

        $r.Success | Should -BeFalse -Because 'one album could not be pulled'
        (@($spy.Deleted) | Sort-Object) | Should -Be @('Artist\Three', 'Artist\Two') `
            -Because 'both successful albums were deleted even though the phase ended on the first one'
        $spy.Ended | Should -Be 1
    }

    It 'closes the scan session even when a delete throws' {
        $script:delSpy | Add-Member -MemberType ScriptMethod -Name RemoveRemoteAlbum -Value {
            param([string]$RelPath); throw 'session died'
        } -Force

        InModuleScope PnPipeline -Parameters @{ c = $script:cfg3; t = $script:delSpy; u = $script:delUnits } {
            param($c, $t, $u)
            Mock Invoke-RestMethod { }
            $m = New-PnManifest -BatchId 'B2' -Units $u -Now (Get-Date)
            Save-PnManifest -Config $c -Manifest $m
            Invoke-PnPullPhase -Config $c -Transfer $t -Manifest $m
        } | Out-Null

        # The throw is already caught per album -- what must not leak is the session.
        $script:delSpy.Ended | Should -Be 1
    }
}

Describe 'Process when Platinum Notes never started' {
    BeforeEach {
        $script:root3 = Join-Path $TestDrive 'nostart'
        if (Test-Path $script:root3) { Remove-Item $script:root3 -Recurse -Force }
        $script:cfg3 = @{
            Root        = $script:root3
            BatchesDir  = (Join-Path $script:root3 'batches')
            FailedDir   = (Join-Path $script:root3 'failed')
            StateDir    = (Join-Path $script:root3 'state')
            LogDir      = (Join-Path $script:root3 'logs')
            PnInputDir  = (Join-Path $script:root3 '2process')
            PnOutputDir = (Join-Path $script:root3 'processed')
            NtfyUrl     = 'http://127.0.0.1:9/x'
            # Get-PnConfig always supplies this (default 5); the fixture omitted it, which
            # was harmless until the handover hold became bounded by it. Absent, it reads
            # as 0, every attempt is instantly "exceeded", and this test would pass through
            # the exhaustion path instead of the hold path it exists to guard.
            MaxTransientAttempts = 5
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $script:cfg3[$k] -Force | Out-Null
        }
        $d = Join-Path $script:cfg3.PnInputDir 'Artist\Album'
        New-Item -ItemType Directory -Path $d -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $d '01.flac') -Value 'a'
    }

    It 'holds the batch at staged instead of advancing to processed' {
        # ADD FOLDER never opening means NOTHING was enqueued. Advancing to 'processed'
        # sends Collect looking for outputs that cannot exist, which stops the pipeline
        # systemically -- and a resume re-enters Collect and does it again, forever, with
        # the albums already deleted from the source. The batch must stay where it is so
        # the enqueue can simply be retried.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg3 } {
            param($c)
            Mock Invoke-RestMethod { }
            $w = [PSCustomObject]@{}
            $w | Add-Member -MemberType ScriptMethod -Name ProcessBatch -Value {
                param([string]$InputRoot, [string]$OutputRoot, [string[]]$AudioPaths)
                return [PSCustomObject]@{
                    Success = $false
                    Started = $false
                    Reason  = 'pn control failed: ADD FOLDER did not open the Browse For Folder dialog.'
                }
            }
            $m = New-PnManifest -BatchId 'B9' -Now (Get-Date) -Units @(
                [PSCustomObject]@{
                    Name = 'Artist'; TrackCount = 1; Bytes = [long]1; OldestWrite = (Get-Date)
                    Albums = @([PSCustomObject]@{ RelPath = 'Artist\Album'; TrackCount = 1; Bytes = [long]1 })
                })
            $m.Phase = 'staged'
            Save-PnManifest -Config $c -Manifest $m
            $res = Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $m
            return [PSCustomObject]@{ Success = $res.Success; Outcome = $res.Outcome; Phase = $m.Phase }
        }
        $r.Success | Should -BeFalse
        $r.Phase   | Should -Be 'staged'      # NOT advanced
    }
}
