BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
    . "$PSScriptRoot\ClaimTestHelpers.ps1"

    function New-PullConfig {
        param([string]$Root, [double]$ChunkGB = 0.0000005, [int]$Attempts = 3)
        $cfg = @{
            Root = $Root
            BatchesDir = (Join-Path $Root 'batches'); FailedDir = (Join-Path $Root 'failed')
            StateDir = (Join-Path $Root 'state'); LogDir = (Join-Path $Root 'logs')
            PnInputDir = (Join-Path $Root 'in'); PnOutputDir = (Join-Path $Root 'out')
            NtfyUrl = ''; BatchTargetTracks = 500; BatchMaxGB = 60; DiskMarginGB = 0
            MaxTransientAttempts = $Attempts; CleanEmptySourceDirs = $true; MaxAlbumDisambiguation = 20
            PipelineName = 'pnA'; ClaimReleaseMinutes = 30; PullChunkGB = $ChunkGB; StackFailedRetentionDays = 7
        }
        $stack = Join-Path $Root 'stack1'
        $cfg['Sources'] = @(@{ Name = 'stack1'; CompletedPath = $stack; LocalCompletedRoot = $stack })
        $dest = Join-Path $Root 'dest'
        $cfg['Destination'] = @{ MusicDownloadPath = $dest; LocalMusicDownloadRoot = $dest }
        foreach ($d in @($cfg.BatchesDir, $cfg.FailedDir, $cfg.StateDir, $cfg.LogDir, $cfg.PnInputDir, $cfg.PnOutputDir, $stack, $dest)) {
            New-Item -ItemType Directory -Path $d -Force | Out-Null
        }
        return $cfg
    }
}

Describe 'Test-PnLocalCopyComplete' {
    BeforeEach {
        $script:dir = Join-Path $TestDrive ('l' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        New-Item -ItemType Directory -Path $script:dir -Force | Out-Null
    }

    It 'counts tracks, not every file' {
        foreach ($f in '01.mp3', 'cover.jpg', 'album.cue') { Set-Content -LiteralPath (Join-Path $script:dir $f) -Value 'x' }
        InModuleScope PnPipeline -Parameters @{ d = $script:dir } { param($d) Test-PnLocalCopyComplete -LocalDir $d -TrackCount 2 } |
            Should -BeFalse
    }

    It 'is never complete while a file is still being transferred' {
        foreach ($f in '01.mp3', '02.mp3', '03.mp3.filepart') { Set-Content -LiteralPath (Join-Path $script:dir $f) -Value 'x' }
        InModuleScope PnPipeline -Parameters @{ d = $script:dir } { param($d) Test-PnLocalCopyComplete -LocalDir $d -TrackCount 2 } |
            Should -BeFalse
    }

    It 'is complete with every track present' {
        foreach ($f in '01.mp3', '02.FLAC', 'cover.jpg') { Set-Content -LiteralPath (Join-Path $script:dir $f) -Value 'x' }
        InModuleScope PnPipeline -Parameters @{ d = $script:dir } { param($d) Test-PnLocalCopyComplete -LocalDir $d -TrackCount 2 } |
            Should -BeTrue
    }

    It 'is not complete when the directory is missing' {
        InModuleScope PnPipeline -Parameters @{ d = (Join-Path $script:dir 'nope') } { param($d) Test-PnLocalCopyComplete -LocalDir $d -TrackCount 1 } |
            Should -BeFalse
    }
}

Describe 'Split-PnPullChunk' {
    It 'puts the largest albums first and keeps each chunk within budget' {
        # Assigned, NOT wrapped in @(): the function returns ,$list, and @(f) would be one
        # element holding every chunk. Same pattern as BatchDelete.Tests.ps1's Split-PnBatch.
        $chunks = InModuleScope PnPipeline {
            $albums = @(100, 700, 300, 250, 50) | ForEach-Object { [PSCustomObject]@{ RelPath = "A$_"; Bytes = [long]$_ } }
            Split-PnPullChunk -Albums $albums -ChunkBytes 600
        }
        @($chunks).Count | Should -Be 3
        @($chunks[0])[0].Bytes | Should -Be 700 -Because 'an album larger than a chunk is a chunk on its own'
        ([long](@($chunks[1]) | Measure-Object -Property Bytes -Sum).Sum) | Should -BeLessOrEqual 600
    }

    It 'returns nothing for nothing' {
        $none = InModuleScope PnPipeline { Split-PnPullChunk -Albums @() -ChunkBytes 10 }
        @($none).Count | Should -Be 0
    }
}

Describe 'Chunked, committed Pull' {
    BeforeEach {
        $script:root  = Join-Path $TestDrive ('p' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $script:cfg   = New-PullConfig -Root $script:root
        $script:stack = $script:cfg.Sources[0].LocalCompletedRoot
        # Sizes descend Artist1 -> Artist4, so chunks follow that order (~537 byte budget).
        $size = @{ 1 = 250; 2 = 200; 3 = 150; 4 = 100 }
        foreach ($i in 1..4) { New-PnTestAlbum -Path (Join-Path $script:stack "Artist$i\Album") -Size $size[$i] }
    }

    It 'commits every chunk, frees the stack, and leaves only the owner marker' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                $t = $set.Source('stack1')
                $t | Add-Member NoteProperty Commits (New-Object System.Collections.ArrayList) -Force
                $t | Add-Member ScriptMethod CommitAlbums {
                    param($Name, $BatchId, $Slots)
                    [void]$this.Commits.Add(@($Slots).Count)
                    Invoke-PnLocalCommit -Root $this.Config.LocalCompletedRoot -Name $Name -BatchId $BatchId -Slots @($Slots)
                } -Force
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Pull = $p; Manifest = $m; Commits = @($t.Commits) }
            } finally { $set.Dispose() }
        }
        $r.Pull.Outcome | Should -Be 'ok'
        @($r.Commits).Count | Should -BeGreaterThan 1 -Because 'one commit per chunk, not one at the end'
        @($r.Manifest.Albums | Where-Object { -not $_.Committed }).Count | Should -Be 0
        @(Get-ChildItem -LiteralPath (Join-Path $script:stack '.pn-claim') -Recurse -Force |
          Where-Object { $_.Name -notmatch '^(pnA|\.owner-[0-9a-f]{32})$' }).Count | Should -Be 0
        @(Get-ChildItem -LiteralPath $script:stack -Force | Where-Object { $_.Name -ne '.pn-claim' }).Count | Should -Be 0
    }

    It 'keeps what earlier chunks committed when a later chunk fails' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                $t = $set.Source('stack1')
                $t | Add-Member ScriptMethod PullAlbums {
                    param($Items, $OnItemDone, $OnPoll)
                    @(@($Items) | ForEach-Object {
                        $ok = $false
                        if ($_.RelPath -notlike 'Artist4*') {
                            $src = [IO.Path]::Combine($this.Config.LocalCompletedRoot, ([string]$_.RemoteRelPath -replace '/', '\'))
                            Copy-PnDirectoryFile -SourcePath $src -DestinationPath $_.LocalDir
                            $ok = Test-PnCopyVerified -SourcePath $src -DestinationPath $_.LocalDir
                        }
                        [PSCustomObject]@{ RelPath = $_.RelPath; Key = $_.RelPath; Success = $ok; Reason = 'injected' }
                    })
                } -Force
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Pull = $p; Manifest = $m }
            } finally { $set.Dispose() }
        }
        $r.Pull.Outcome | Should -Be 'transient'
        @($r.Manifest.Albums | Where-Object { $_.Committed }).Count | Should -Be 3
        $a4 = @($r.Manifest.Albums | Where-Object { $_.RelPath -like 'Artist4*' })[0]
        $a4.Status | Should -Be 'pending'
        Test-Path -LiteralPath (Join-Path $script:stack ($a4.ClaimRelPath -replace '/', '\')) | Should -BeTrue
    }

    It 'adopts a manifest written before claims existed' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $units = @(1..4 | ForEach-Object {
                    $alb = [PSCustomObject]@{ RelPath = "Artist$_\Album"; TrackCount = 2; Bytes = [long]100; Source = 'stack1' }
                    [PSCustomObject]@{ Name = "Artist$_"; Albums = @($alb); TrackCount = 2; Bytes = [long]100; OldestWrite = (Get-Date) } })
                $m = New-PnManifest -BatchId 'LEGACY' -Units $units -Now (Get-Date)
                Save-PnManifest -Config $c -Manifest $m
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Pull = $p; Manifest = $m }
            } finally { $set.Dispose() }
        }
        $r.Pull.Outcome | Should -Be 'ok'
        @($r.Manifest.Albums | Where-Object { $_.ClaimSlot -and $_.Committed }).Count | Should -Be 4
    }

    It 'adopts a pre-claims album the old Pull already moved, keeping its only copy, beside one still on the stack' {
        # A pre-2.30 Pull deleted each source album as soon as its copy verified, then went
        # transient on another. Both reach ensure-claimed with no slot. They used to share ONE
        # probe key ('a0000'), so the moved album read the other's ORIGIN, lost its claim, and
        # was ceded with its local copy -- the only copy left anywhere.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $c['PullChunkGB'] = 10
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $root = $c.Sources[0].LocalCompletedRoot
                $units = @(@(@{ N = 1; B = 250 }, @{ N = 2; B = 200 }) | ForEach-Object {
                    $alb = [PSCustomObject]@{ RelPath = "Artist$($_.N)\Album"; TrackCount = 2; Bytes = [long]$_.B; Source = 'stack1' }
                    [PSCustomObject]@{ Name = "Artist$($_.N)"; Albums = @($alb); TrackCount = 2; Bytes = [long]$_.B; OldestWrite = (Get-Date) } })
                $m = New-PnManifest -BatchId 'LEGACY2' -Units $units -Now (Get-Date)
                Save-PnManifest -Config $c -Manifest $m
                $local = Get-PnSourceStagePath -InputDir $c.PnInputDir -Source 'stack1' -RelPath 'Artist1\Album'
                Copy-PnDirectoryFile -SourcePath (Join-Path $root 'Artist1\Album') -DestinationPath $local
                Remove-Item -LiteralPath (Join-Path $root 'Artist1\Album') -Recurse -Force
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Pull = $p; Manifest = $m; Local = $local }
            } finally { $set.Dispose() }
        }
        $r.Pull.Outcome | Should -Be 'ok'
        $a1 = @($r.Manifest.Albums | Where-Object { $_.RelPath -like 'Artist1*' })[0]
        $a2 = @($r.Manifest.Albums | Where-Object { $_.RelPath -like 'Artist2*' })[0]
        $a1.Status | Should -Be 'pending' -Because 'it was pulled and its source deleted before the upgrade; it is this pipeline''s'
        Test-Path -LiteralPath $r.Local | Should -BeTrue
        $a2.ClaimSlot | Should -Match '^a\d{4}$' -Because 'the album still on the stack is claimed, not ceded'
        $a2.Committed | Should -BeTrue
    }

    It 'leaves a claimed album pending, not failed, when its source has left the config' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                $gone = @($m.Albums | Where-Object { $_.RelPath -like 'Artist4*' })[0]
                $gone.Source = 'removed-stack'
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Pull = $p; Gone = $gone; Manifest = $m
                                   Down = Get-PnSourceDownSince -Manifest $m -Source 'removed-stack' }
            } finally { $set.Dispose() }
        }
        $r.Pull.Outcome | Should -Be 'ok' -Because 'design 10.3: a source removed mid-batch is skipped and the batch proceeds'
        $r.Gone.Status | Should -Be 'pending'
        @($r.Manifest.Albums | Where-Object { $_.Status -eq 'quarantined' }).Count | Should -Be 0
        # SKIPPED, NOT DOWN. Read as an unreachable claim route, a removed source is never
        # charged (a route failure is not), so the three lines above hold either way -- but it
        # was recorded as an outage, logged DOWN and later ceded as though it had died.
        $r.Down | Should -BeNullOrEmpty -Because 'a source taken out of the config is not an outage'
    }

    It 'cedes an album whose claim went elsewhere while it was down, and discards its local copy' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                $a1 = @($m.Albums | Where-Object { $_.RelPath -like 'Artist1*' })[0]
                $root = $c.Sources[0].LocalCompletedRoot
                # A verified local copy exists (a crash after the transfer) ...
                $local = Get-PnSourceStagePath -InputDir $c.PnInputDir -Source 'stack1' -RelPath $a1.RelPath
                Copy-PnDirectoryFile -SourcePath ([IO.Path]::Combine($root, ($a1.ClaimRelPath -replace '/', '\'))) -DestinationPath $local
                # ... then a reaper released the slot and another pipeline took and committed it.
                $null = Invoke-PnLocalRelease -Root $root -Name 'pnA' -BatchId $m.BatchId -Slots @($a1.ClaimSlot) -Cap 5
                $null = Invoke-PnLocalClaim -Root $root -Name 'pnB' -Token ('b' * 32) -BatchId 'X' -Items @([PSCustomObject]@{ Slot = 'a0001'; RelPath = $a1.RelPath })
                $null = Invoke-PnLocalCommit -Root $root -Name 'pnB' -BatchId 'X' -Slots @('a0001')
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Pull = $p; A1 = $a1; Local = $local }
            } finally { $set.Dispose() }
        }
        $r.Pull.Outcome | Should -Be 'ok'
        $r.A1.Status | Should -Be 'ceded'
        Test-Path -LiteralPath $r.Local | Should -BeFalse
    }

    It 'cedes at COMMIT when the slot is released between transfer and commit' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                $t = $set.Source('stack1')
                $t | Add-Member ScriptMethod CommitAlbums {
                    param($Name, $BatchId, $Slots)
                    $root = $this.Config.LocalCompletedRoot
                    # A reaper wins the race for the first slot of every commit.
                    $null = Invoke-PnLocalRelease -Root $root -Name $Name -BatchId $BatchId -Slots @(@($Slots)[0]) -Cap 5
                    Invoke-PnLocalCommit -Root $root -Name $Name -BatchId $BatchId -Slots @($Slots)
                } -Force
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Pull = $p; Manifest = $m }
            } finally { $set.Dispose() }
        }
        @($r.Manifest.Albums | Where-Object Status -eq 'ceded').Count | Should -BeGreaterThan 0
        foreach ($a in @($r.Manifest.Albums | Where-Object Status -eq 'ceded')) {
            # A fleet source stages under _src_<name>\ (Get-PnStageRelPath).
            Test-Path -LiteralPath (Join-Path $script:cfg.PnInputDir "_src_stack1\$($a.RelPath)") | Should -BeFalse
            Test-Path -LiteralPath (Join-Path $script:stack "$($a.RelPath)\01.mp3") | Should -BeTrue -Because 'the album went back to the stack'
        }
    }

    It 'moves an album to .pn-failed on the give-up past the last cool-off' {
        # 2.51.0: the LADDER decides the move. It used to be the "evidence" that another
        # album from this source committed; a first give-up is now always a cool-off, and
        # only the give-up past the last step moves the album. One step here, so batch 1
        # cools it off and batch 2 moves it.
        $script:cfg.MaxTransientAttempts = 1
        $script:cfg['PullCoolOffHours'] = @(1)
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                $t = $set.Source('stack1')
                $t | Add-Member ScriptMethod PullAlbums {
                    param($Items, $OnItemDone, $OnPoll)
                    @(@($Items) | ForEach-Object {
                        $ok = $false
                        if ($_.RelPath -notlike 'Artist4*') {
                            $src = [IO.Path]::Combine($this.Config.LocalCompletedRoot, ([string]$_.RemoteRelPath -replace '/', '\'))
                            Copy-PnDirectoryFile -SourcePath $src -DestinationPath $_.LocalDir
                            $ok = Test-PnCopyVerified -SourcePath $src -DestinationPath $_.LocalDir
                        }
                        [PSCustomObject]@{ RelPath = $_.RelPath; Key = $_.RelPath; Success = $ok; Reason = 'injected' }
                    })
                } -Force
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                $a4 = @($m.Albums | Where-Object { $_.RelPath -like 'Artist4*' })[0]
                $k4 = Get-PnPullAttemptKey -Source 'stack1' -RelPath $a4.RelPath
                $first = [PSCustomObject]@{
                    Outcome = $p.Outcome; Status = $a4.Status
                    GiveUps = (Resolve-PnAttemptTable -Config $c -Key $k4 -Release (Get-PnAlbumRelease -TrackCount ([int]$a4.TrackCount) -Bytes ([long]$a4.Bytes)))['GiveUps']
                    Back    = (Test-Path -LiteralPath (Join-Path $c.Sources[0].LocalCompletedRoot "$($a4.RelPath)\01.mp3")) }
                # The next batch that takes it: claimed again, and failing again.
                $a4.Status = 'pending'
                Add-PnManifestProperty -Manifest $a4 -Name 'ClaimSlot' -Value $null
                Add-PnManifestProperty -Manifest $a4 -Name 'ClaimRelPath' -Value $null
                Save-PnManifest -Config $c -Manifest $m
                $p2 = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ First = $first; Pull = $p2; Manifest = $m }
            } finally { $set.Dispose() }
        }
        $r.First.Outcome | Should -Be 'ok'
        $r.First.Status | Should -Be 'quarantined'
        $r.First.GiveUps | Should -Be 1
        $r.First.Back | Should -BeTrue -Because 'give-up 1 releases the claim back to the stack at once'
        $r.Pull.Outcome | Should -Be 'ok'
        @($r.Manifest.Albums | Where-Object { $_.RelPath -like 'Artist4*' })[0].Status | Should -Be 'quarantined'
        @(Get-ChildItem -LiteralPath (Join-Path $script:stack '.pn-failed') -Recurse -Filter 'pnA+*.rel').Count | Should -Be 1
    }

    It 'releases an album back on its first give-up (a cool-off on the ladder), even when nothing from its source has committed' {
        $script:cfg.MaxTransientAttempts = 1
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                $t = $set.Source('stack1')
                $t | Add-Member ScriptMethod PullAlbums {
                    param($Items, $OnItemDone, $OnPoll)
                    @(@($Items) | ForEach-Object { [PSCustomObject]@{ RelPath = $_.RelPath; Key = $_.RelPath; Success = $false; Reason = 'link down' } })
                } -Force
                $null = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                $m
            } finally { $set.Dispose() }
        }
        @($r.Albums | Where-Object Status -eq 'quarantined').Count | Should -Be 4
        foreach ($i in 1..4) { Test-Path -LiteralPath (Join-Path $script:stack "Artist$i\Album\01.mp3") | Should -BeTrue }
        Test-Path -LiteralPath (Join-Path $script:stack '.pn-failed') | Should -BeFalse
    }

    It 'commits an album whose complete local copy predates this attempt, rather than releasing it' {
        # A resumed Pull finds the bytes already staged. A claimed album is pulled again, so
        # the stack verifies them (its slot still holds the whole copy); what must not be
        # skipped is the COMMIT, or the end-of-Pull cleanup would hand the album back to
        # /completed -- to be processed a second time.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                $a1 = @($m.Albums | Where-Object { $_.RelPath -like 'Artist1*' })[0]
                $root = $c.Sources[0].LocalCompletedRoot
                $local = Get-PnSourceStagePath -InputDir $c.PnInputDir -Source 'stack1' -RelPath $a1.RelPath
                Copy-PnDirectoryFile -SourcePath ([IO.Path]::Combine($root, ($a1.ClaimRelPath -replace '/', '\'))) -DestinationPath $local
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Pull = $p; A1 = $a1 }
            } finally { $set.Dispose() }
        }
        $r.Pull.Outcome | Should -Be 'ok'
        $r.A1.Committed | Should -BeTrue
        Test-Path -LiteralPath (Join-Path $script:stack 'Artist1\Album') | Should -BeFalse -Because 'a committed album never goes back to the stack'
    }

    It 'never commits a claimed local copy that was not verified against the stack' {
        # What an interrupted WinSCP pull leaves: one whole track, one still under its
        # .filepart name, and the cover. Three files for a two-track album used to read as
        # COMPLETE, skip the transfer and COMMIT -- emptying the stack's copy, the only whole
        # one, and handing a broken album to Stage.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                $a1 = @($m.Albums | Where-Object { $_.RelPath -like 'Artist1*' })[0]
                $local = Get-PnSourceStagePath -InputDir $c.PnInputDir -Source 'stack1' -RelPath $a1.RelPath
                [void][IO.Directory]::CreateDirectory($local)
                [IO.File]::WriteAllBytes([IO.Path]::Combine($local, '01.mp3'), (New-Object byte[] 250))
                [IO.File]::WriteAllBytes([IO.Path]::Combine($local, '02.mp3.filepart'), (New-Object byte[] 40))
                [IO.File]::WriteAllBytes([IO.Path]::Combine($local, 'cover.jpg'), (New-Object byte[] 10))
                $t = $set.Source('stack1')
                $t | Add-Member ScriptMethod PullAlbums {
                    param($Items, $OnItemDone, $OnPoll)
                    @(@($Items) | ForEach-Object {
                        $ok = $false
                        if ($_.RelPath -notlike 'Artist1*') {
                            $src = [IO.Path]::Combine($this.Config.LocalCompletedRoot, ([string]$_.RemoteRelPath -replace '/', '\'))
                            Copy-PnDirectoryFile -SourcePath $src -DestinationPath $_.LocalDir
                            $ok = Test-PnCopyVerified -SourcePath $src -DestinationPath $_.LocalDir
                        }
                        [PSCustomObject]@{ RelPath = $_.RelPath; Key = $_.RelPath; Success = $ok; Reason = 'link still failing' }
                    })
                } -Force
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Pull = $p; A1 = $a1 }
            } finally { $set.Dispose() }
        }
        $r.A1.Committed | Should -Not -BeTrue
        $r.A1.Status | Should -Be 'pending'
        Test-Path -LiteralPath (Join-Path $script:stack (($r.A1.ClaimRelPath -replace '/', '\') + '\02.mp3')) |
            Should -BeTrue -Because 'the stack holds the only whole copy until a verified pull commits it'
    }

    It 'does not adopt a pre-claims album whose local copy is missing a track' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $c['PullChunkGB'] = 10
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $root = $c.Sources[0].LocalCompletedRoot
                $alb = [PSCustomObject]@{ RelPath = 'Artist1\Album'; TrackCount = 2; Bytes = [long]500; Source = 'stack1' }
                $units = @([PSCustomObject]@{ Name = 'Artist1'; Albums = @($alb); TrackCount = 2; Bytes = [long]500; OldestWrite = (Get-Date) })
                $m = New-PnManifest -BatchId 'LEGACY3' -Units $units -Now (Get-Date)
                Save-PnManifest -Config $c -Manifest $m
                # Two files for a two-track album, but only ONE of them is a track.
                $local = Get-PnSourceStagePath -InputDir $c.PnInputDir -Source 'stack1' -RelPath 'Artist1\Album'
                [void][IO.Directory]::CreateDirectory($local)
                Copy-Item -LiteralPath (Join-Path $root 'Artist1\Album\01.mp3') -Destination $local
                [IO.File]::WriteAllBytes([IO.Path]::Combine($local, 'cover.jpg'), (New-Object byte[] 10))
                Remove-Item -LiteralPath (Join-Path $root 'Artist1\Album') -Recurse -Force
                $null = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                @($m.Albums)[0]
            } finally { $set.Dispose() }
        }
        $r.Committed | Should -Not -BeTrue
        $r.Status | Should -Be 'ceded'
    }

    It 'pulls again an unclaimed album whose local copy only looks complete' {
        New-PnTestAlbum -Path (Join-Path $script:stack 'Plain\Album') -Tracks @('01.mp3', '02.mp3', 'cover.jpg') -Size 50
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $c['PullChunkGB'] = 10
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $root = $c.Sources[0].LocalCompletedRoot
                $set.Source('stack1') | Add-Member ScriptMethod SupportsClaims { $false } -Force
                $alb = [PSCustomObject]@{ RelPath = 'Plain\Album'; TrackCount = 2; Bytes = [long]150; Source = 'stack1' }
                $units = @([PSCustomObject]@{ Name = 'Plain'; Albums = @($alb); TrackCount = 2; Bytes = [long]150; OldestWrite = (Get-Date) })
                $m = New-PnManifest -BatchId 'NOCLAIM' -Units $units -Now (Get-Date)
                Save-PnManifest -Config $c -Manifest $m
                $local = Get-PnSourceStagePath -InputDir $c.PnInputDir -Source 'stack1' -RelPath 'Plain\Album'
                [void][IO.Directory]::CreateDirectory($local)
                foreach ($f in '01.mp3', 'cover.jpg') { Copy-Item -LiteralPath (Join-Path $root "Plain\Album\$f") -Destination $local }
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Pull = $p; Local = $local }
            } finally { $set.Dispose() }
        }
        $r.Pull.Outcome | Should -Be 'ok'
        Test-Path -LiteralPath (Join-Path $r.Local '02.mp3') | Should -BeTrue -Because 'one track and a cover is not a two-track album'
    }

    It 'touches its claim while it transfers' {
        $n = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                $t = $set.Source('stack1')
                $t | Add-Member NoteProperty Touches 0 -Force
                $t | Add-Member ScriptMethod TouchClaim { param($Name, $BatchId) $this.Touches++; $true } -Force
                $null = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                $t.Touches
            } finally { $set.Dispose() }
        }
        $n | Should -BeGreaterThan 0
    }
}

Describe 'A failed chunk does not stop the rest of Pull' {
    # Pull used to BREAK after any chunk with an album to retry. Every later chunk then sat
    # claimed but untouched until the next tick -- and, idle long enough, was reaped for
    # another box: throughput lost for one album's failure. Now only a stack that has stopped
    # answering sits out the rest of the pass, and its albums spend no attempts doing so.
    BeforeEach {
        $script:root  = Join-Path $TestDrive ('f' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        # ~107 bytes: every album (2 tracks of >=100 bytes) is a chunk on its own.
        $script:cfg   = New-PullConfig -Root $script:root -ChunkGB 0.0000001
        $script:stack = $script:cfg.Sources[0].LocalCompletedRoot
        $size = @{ 1 = 250; 2 = 200; 3 = 150; 4 = 100 }
        foreach ($i in 1..4) { New-PnTestAlbum -Path (Join-Path $script:stack "Artist$i\Album") -Size $size[$i] }
    }

    It 'pulls and commits the later chunks when an earlier chunk fails and will be retried' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                $t = $set.Source('stack1')
                $t | Add-Member ScriptMethod PullAlbums {
                    param($Items, $OnItemDone, $OnPoll)
                    @(@($Items) | ForEach-Object {
                        $ok = $false
                        if ($_.RelPath -notlike 'Artist1*') {
                            $src = [IO.Path]::Combine($this.Config.LocalCompletedRoot, ([string]$_.RemoteRelPath -replace '/', '\'))
                            Copy-PnDirectoryFile -SourcePath $src -DestinationPath $_.LocalDir
                            $ok = Test-PnCopyVerified -SourcePath $src -DestinationPath $_.LocalDir
                        }
                        [PSCustomObject]@{ RelPath = $_.RelPath; Key = $_.RelPath; Success = $ok; Reason = 'injected' }
                    })
                } -Force
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                $a1 = @($m.Albums | Where-Object { $_.RelPath -like 'Artist1*' })[0]
                [PSCustomObject]@{
                    Pull = $p; Manifest = $m; A1 = $a1
                    A1Attempts = (Get-PnAttempt -Config $c -Key (Get-PnPullAttemptKey -Source 'stack1' -RelPath $a1.RelPath) -Phase 'pull' `
                                   -Release (Get-PnAlbumRelease -TrackCount ([int]$a1.TrackCount) -Bytes ([long]$a1.Bytes))) }
            } finally { $set.Dispose() }
        }
        @($r.Manifest.Albums | Where-Object { $_.Committed }).Count | Should -Be 3 -Because 'the failure was in the FIRST chunk'
        $r.Pull.Outcome | Should -Be 'transient' -Because 'Artist1 is still to be retried'
        $r.A1.Status | Should -Be 'pending'
        $r.A1Attempts | Should -Be 1
        Test-Path -LiteralPath (Join-Path $script:stack ($r.A1.ClaimRelPath -replace '/', '\')) | Should -BeTrue
    }

    It 'stops sending albums to a stack that stopped answering, and spends none of their attempts' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                $t = $set.Source('stack1')
                $t | Add-Member NoteProperty Down $false -Force
                $t | Add-Member NoteProperty Asked (New-Object System.Collections.ArrayList) -Force
                $t | Add-Member ScriptMethod PullAlbums {
                    param($Items, $OnItemDone, $OnPoll)
                    # The link works for the first chunk and is gone from the second on.
                    $answering = ($this.Asked.Count -eq 0)
                    @(@($Items) | ForEach-Object {
                        [void]$this.Asked.Add([string]$_.RelPath)
                        $ok = $false
                        if ($answering) {
                            $src = [IO.Path]::Combine($this.Config.LocalCompletedRoot, ([string]$_.RemoteRelPath -replace '/', '\'))
                            Copy-PnDirectoryFile -SourcePath $src -DestinationPath $_.LocalDir
                            $ok = Test-PnCopyVerified -SourcePath $src -DestinationPath $_.LocalDir
                        }
                        [PSCustomObject]@{ RelPath = $_.RelPath; Key = $_.RelPath; Success = $ok; Reason = 'link down' }
                    })
                    if (-not $answering) { $this.Down = $true }
                } -Force
                $t | Add-Member ScriptMethod TouchClaim {
                    param($Name, $BatchId)
                    if ($this.Down) { return $false }
                    Invoke-PnLocalTouch -Root $this.Config.LocalCompletedRoot -Name $Name -BatchId $BatchId
                } -Force
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                $attempts = @{}
                foreach ($a in @($m.Albums)) {
                    $attempts[($a.RelPath -split '\\')[0]] = Get-PnAttempt -Config $c -Key (Get-PnPullAttemptKey -Source 'stack1' -RelPath $a.RelPath) -Phase 'pull' `
                        -Release (Get-PnAlbumRelease -TrackCount ([int]$a.TrackCount) -Bytes ([long]$a.Bytes))
                }
                [PSCustomObject]@{ Pull = $p; Manifest = $m; Asked = @($t.Asked); Attempts = $attempts }
            } finally { $set.Dispose() }
        }
        $r.Pull.Outcome | Should -Be 'transient'
        @($r.Asked | ForEach-Object { ($_ -split '\\')[0] }) | Should -Be @('Artist1', 'Artist2')
        $r.Attempts['Artist2'] | Should -Be 0 -Because 'the link was dead when it failed: an outage is no verdict on the album (spec A)'
        $r.Attempts['Artist3'] | Should -Be 0 -Because 'a link outage must not walk the whole batch towards .pn-failed'
        $r.Attempts['Artist4'] | Should -Be 0
        foreach ($n in 'Artist3', 'Artist4') {
            @($r.Manifest.Albums | Where-Object { $_.RelPath -like "$n*" })[0].Status | Should -Be 'pending'
        }
    }

    It 'asks a stack that failed part-way through a chunk whether it still answers' {
        # ~799 bytes: chunks are {Artist1}, {Artist2, Artist3}, {Artist4}. The link dies
        # inside the second chunk, after Artist2 pulled. A stack with ANY success used to be
        # taken as answering, so Artist4 was sent to a dead link and spent an attempt.
        $script:cfg['PullChunkGB'] = 0.000000745
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                $t = $set.Source('stack1')
                $t | Add-Member NoteProperty Down $false -Force
                $t | Add-Member NoteProperty Calls 0 -Force
                $t | Add-Member NoteProperty Asked (New-Object System.Collections.ArrayList) -Force
                $t | Add-Member ScriptMethod PullAlbums {
                    param($Items, $OnItemDone, $OnPoll)
                    $this.Calls++
                    $call = $this.Calls
                    @(@($Items) | ForEach-Object {
                        [void]$this.Asked.Add([string]$_.RelPath)
                        $ok = $false
                        if ($call -eq 1 -or ($call -eq 2 -and $_.RelPath -like 'Artist2*')) {
                            $src = [IO.Path]::Combine($this.Config.LocalCompletedRoot, ([string]$_.RemoteRelPath -replace '/', '\'))
                            Copy-PnDirectoryFile -SourcePath $src -DestinationPath $_.LocalDir
                            $ok = Test-PnCopyVerified -SourcePath $src -DestinationPath $_.LocalDir
                        }
                        [PSCustomObject]@{ RelPath = $_.RelPath; Key = $_.RelPath; Success = $ok; Reason = 'link down' }
                    })
                    if ($call -ge 2) { $this.Down = $true }
                } -Force
                $t | Add-Member ScriptMethod TouchClaim {
                    param($Name, $BatchId)
                    if ($this.Down) { return $false }
                    Invoke-PnLocalTouch -Root $this.Config.LocalCompletedRoot -Name $Name -BatchId $BatchId
                } -Force
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                $a4 = @($m.Albums | Where-Object { $_.RelPath -like 'Artist4*' })[0]
                [PSCustomObject]@{
                    Pull = $p; Manifest = $m; Asked = @($t.Asked)
                    A4Attempts = (Get-PnAttempt -Config $c -Key (Get-PnPullAttemptKey -Source 'stack1' -RelPath $a4.RelPath) -Phase 'pull' `
                                   -Release (Get-PnAlbumRelease -TrackCount ([int]$a4.TrackCount) -Bytes ([long]$a4.Bytes))) }
            } finally { $set.Dispose() }
        }
        $r.Pull.Outcome | Should -Be 'transient'
        @($r.Asked | ForEach-Object { ($_ -split '\\')[0] }) | Should -Be @('Artist1', 'Artist2', 'Artist3')
        $r.A4Attempts | Should -Be 0
        @($r.Manifest.Albums | Where-Object { $_.RelPath -like 'Artist2*' })[0].Committed | Should -BeTrue
    }

    It 'keeps pulling from the other stacks when one stack''s transfer throws' {
        $s2 = Join-Path $script:root 'stack2'
        New-Item -ItemType Directory -Path $s2 -Force | Out-Null
        foreach ($i in 3..4) { Move-Item -LiteralPath (Join-Path $script:stack "Artist$i") -Destination (Join-Path $s2 "Artist$i") }
        $script:cfg['Sources'] = @($script:cfg.Sources[0], @{ Name = 'stack2'; CompletedPath = $s2; LocalCompletedRoot = $s2 })
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                $t = $set.Source('stack1')
                $t | Add-Member ScriptMethod PullAlbums {
                    param($Items, $OnItemDone, $OnPoll)
                    if (@(@($Items) | Where-Object { $_.RelPath -like 'Artist2*' }).Count -gt 0) { throw 'session dropped' }
                    @(@($Items) | ForEach-Object {
                        $src = [IO.Path]::Combine($this.Config.LocalCompletedRoot, ([string]$_.RemoteRelPath -replace '/', '\'))
                        Copy-PnDirectoryFile -SourcePath $src -DestinationPath $_.LocalDir
                        [PSCustomObject]@{ RelPath = $_.RelPath; Key = $_.RelPath; Reason = ''
                                           Success = (Test-PnCopyVerified -SourcePath $src -DestinationPath $_.LocalDir) }
                    })
                } -Force
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                $a2 = @($m.Albums | Where-Object { $_.RelPath -like 'Artist2*' })[0]
                [PSCustomObject]@{
                    Pull = $p; Manifest = $m; A2 = $a2
                    A2Attempts = (Get-PnAttempt -Config $c -Key (Get-PnPullAttemptKey -Source 'stack1' -RelPath $a2.RelPath) -Phase 'pull' `
                                   -Release (Get-PnAlbumRelease -TrackCount ([int]$a2.TrackCount) -Bytes ([long]$a2.Bytes))) }
            } finally { $set.Dispose() }
        }
        $r.Pull.Outcome | Should -Be 'transient'
        @($r.Manifest.Albums | Where-Object { $_.Source -eq 'stack2' -and $_.Committed }).Count |
            Should -Be 2 -Because 'stack1 throwing must not stop stack2''s albums in the later chunks'
        $r.A2.Status | Should -Be 'pending'
        $r.A2Attempts | Should -Be 0 -Because 'a thrown transfer is not a verdict on the album'
    }
}

Describe 'Pull attempt counters, per stack' {
    # The counter file was keyed on the path alone and holds ONE release fingerprint. Two
    # stacks holding different releases at one path, both failing, reset each other's count
    # on every attempt, so neither ever reached MaxTransientAttempts and the batch was
    # transient for ever. A success on one stack also wiped the other's count.
    BeforeEach {
        $script:root   = Join-Path $TestDrive ('k' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $script:cfg    = New-PullConfig -Root $script:root -Attempts 2
        $script:stack1 = $script:cfg.Sources[0].LocalCompletedRoot
        $script:stack2 = Join-Path $script:root 'stack2'
        New-Item -ItemType Directory -Path $script:stack2 -Force | Out-Null
        $script:cfg['Sources'] = @($script:cfg.Sources[0],
                                   @{ Name = 'stack2'; CompletedPath = $script:stack2; LocalCompletedRoot = $script:stack2 })
    }

    It 'quarantines two different releases at one path on two stacks, instead of resetting each other for ever' {
        New-PnTestAlbum -Path (Join-Path $script:stack1 'Artist\Album') -Size 100
        New-PnTestAlbum -Path (Join-Path $script:stack2 'Artist\Album') -Size 120
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                foreach ($n in 'stack1', 'stack2') {
                    $set.Source($n) | Add-Member ScriptMethod PullAlbums {
                        param($Items, $OnItemDone, $OnPoll)
                        @(@($Items) | ForEach-Object { [PSCustomObject]@{ RelPath = $_.RelPath; Key = $_.RelPath; Success = $false; Reason = 'bad files' } })
                    } -Force
                }
                $outcomes = @(for ($pass = 1; $pass -le 4; $pass++) {
                    $o = (Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m).Outcome
                    $o
                    if ($o -ne 'transient') { break }
                })
                [PSCustomObject]@{ Manifest = $m; Outcomes = $outcomes }
            } finally { $set.Dispose() }
        }
        @($r.Manifest.Albums).Count | Should -Be 2
        @($r.Manifest.Albums | Where-Object Status -eq 'quarantined').Count | Should -Be 2
        @($r.Outcomes)[-1] | Should -Be 'ok'
    }

    It 'a cool-off on one stack does not hide the same release on another' {
        New-PnTestAlbum -Path (Join-Path $script:stack1 'Artist\Album') -Size 100
        New-PnTestAlbum -Path (Join-Path $script:stack2 'Artist\Album') -Size 100
        $m = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $rel = Get-PnAlbumRelease -TrackCount 2 -Bytes ([long]200)
            # A give-up (2.51.0): the cool-off, not a spent count, is what excludes it.
            $null = Set-PnPullGiveUp -Config $c -Key (Get-PnPullAttemptKey -Source 'stack1' -RelPath 'Artist\Album') -Release $rel
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try { (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest }
            finally { $set.Dispose() }
        }
        @($m.Albums | ForEach-Object { "$($_.Source)=$($_.RelPath)" }) | Should -Be @('stack2=Artist\Album')
    }
}

Describe 'Claims this batch never recorded, across stacks' {
    BeforeEach {
        $script:root   = Join-Path $TestDrive ('u' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $script:cfg    = New-PullConfig -Root $script:root
        $script:stack1 = $script:cfg.Sources[0].LocalCompletedRoot
        $script:stack2 = Join-Path $script:root 'stack2'
        New-Item -ItemType Directory -Path $script:stack2 -Force | Out-Null
        $script:cfg['Sources'] = @($script:cfg.Sources[0],
                                   @{ Name = 'stack2'; CompletedPath = $script:stack2; LocalCompletedRoot = $script:stack2 })
        foreach ($i in 1..2) { New-PnTestAlbum -Path (Join-Path $script:stack1 "Artist$i\Album") -Size 100 }
    }

    It 'returns an unrecorded claim on a stack with no album in the batch before the first transfer' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; s2 = $script:stack2 } {
            param($c, $s2)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                $slotsBefore = @($m.Albums | ForEach-Object { "$($_.RelPath)=$($_.ClaimSlot)" } | Sort-Object)
                # A claim whose reply was lost: it landed in THIS batch's directory on stack2,
                # the manifest never heard of it, and stack2 has no album in this batch -- so
                # the end-of-Pull cleanup, which visits stacks by their manifest albums, never
                # looked there. The album was hidden from every pipeline until the next Assemble.
                # Created HERE, after Assemble, so it is not in the manifest -- and inline, because
                # the test helpers are not visible inside InModuleScope.
                $strayDir = [IO.Path]::Combine($s2, 'Stray', 'Album')
                [void][IO.Directory]::CreateDirectory($strayDir)
                [IO.File]::WriteAllBytes([IO.Path]::Combine($strayDir, '01.mp3'), (New-Object byte[] 100))
                $id = Get-PnPipelineIdentity -Config $c
                $null = Invoke-PnLocalClaim -Root $s2 -Name $id.Name -Token $id.Token -BatchId $m.BatchId `
                    -Items @([PSCustomObject]@{ Slot = 'a0099'; RelPath = 'Stray\Album' })

                $script:strayBackAtTransfer = $null
                $t = $set.Source('stack1')
                $t | Add-Member NoteProperty StrayProbe (Join-Path $s2 'Stray\Album\01.mp3') -Force
                $t | Add-Member ScriptMethod PullAlbums {
                    param($Items, $OnItemDone, $OnPoll)
                    if ($null -eq $script:strayBackAtTransfer) { $script:strayBackAtTransfer = (Test-Path -LiteralPath $this.StrayProbe) }
                    @(@($Items) | ForEach-Object {
                        $src = [IO.Path]::Combine($this.Config.LocalCompletedRoot, ([string]$_.RemoteRelPath -replace '/', '\'))
                        Copy-PnDirectoryFile -SourcePath $src -DestinationPath $_.LocalDir
                        [PSCustomObject]@{ RelPath = $_.RelPath; Key = $_.RelPath; Reason = ''
                                           Success = (Test-PnCopyVerified -SourcePath $src -DestinationPath $_.LocalDir) }
                    })
                } -Force
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{
                    Pull = $p; BackAtTransfer = $script:strayBackAtTransfer; Batch = $m.BatchId; Name = $id.Name
                    SlotsBefore = $slotsBefore
                    SlotsAfter  = @($m.Albums | ForEach-Object { "$($_.RelPath)=$($_.ClaimSlot)" } | Sort-Object) }
            } finally { $set.Dispose() }
        }
        $r.Pull.Outcome | Should -Be 'ok'
        $r.BackAtTransfer | Should -BeTrue -Because 'the stray album is released when Pull starts, not hours later'
        Test-Path -LiteralPath (Join-Path $script:stack2 'Stray\Album\01.mp3') | Should -BeTrue
        Test-Path -LiteralPath (Join-Path $script:stack2 ".pn-claim\$($r.Name)\$($r.Batch)") | Should -BeFalse
        # A release that also touched stack1 would hand back this batch's RECORDED claims, and
        # Pull would quietly re-claim them under new slot numbers -- still shipping, but after
        # a window in which another pipeline could take them. The slots must not move.
        @($r.SlotsAfter) | Should -Be @($r.SlotsBefore)
    }

    It 'cleans every stack at the end of Pull even when one stack''s cleanup throws' {
        foreach ($i in 3..4) { New-PnTestAlbum -Path (Join-Path $script:stack2 "Artist$i\Album") -Size 100 }
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                $t = $set.Source('stack1')
                $t | Add-Member ScriptMethod CleanClaimBatch { param($pName, $pBatch, $pDone, $pKeep, $pCap) throw 'stack1 went away' } -Force
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Pull = $p; Batch = $m.BatchId; Name = (Get-PnPipelineIdentity -Config $c).Name
                                   Stack2Albums = @($m.Albums | Where-Object { $_.Source -eq 'stack2' }).Count }
            } finally { $set.Dispose() }
        }
        $r.Pull.Outcome | Should -Be 'ok'
        $r.Stack2Albums | Should -Be 2
        Test-Path -LiteralPath (Join-Path $script:stack2 ".pn-claim\$($r.Name)\$($r.Batch)") |
            Should -BeFalse -Because 'stack1 failing its cleanup must not stop stack2 being cleaned'
    }
}
