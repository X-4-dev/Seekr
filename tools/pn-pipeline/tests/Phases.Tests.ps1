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
            NtfyUrl                = 'https://ntfy.sh/x'
            CleanEmptySourceDirs   = $true
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $script:cfg[$k] -Force | Out-Null
        }
        New-Item -ItemType Directory -Path $script:musicDl -Force | Out-Null

        # Two albums by one artist, plus artwork that must ride along.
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

    It 'collects complete albums and carries their artwork across' {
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
        Test-Path (Join-Path $script:cfg.PnOutputDir 'Artist\One\cover.jpg') | Should -BeTrue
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
            NtfyUrl              = 'https://ntfy.sh/x'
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

            $t = [PSCustomObject]@{}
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
            NtfyUrl     = 'https://ntfy.sh/x'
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
