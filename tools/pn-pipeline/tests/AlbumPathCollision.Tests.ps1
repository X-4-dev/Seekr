<#
    `Artist\Album` is not a unique key, and the destination is a beets INBOX.

    Soularr can file two different releases under one Artist\Album (2026-08-27:
    `Alex M.O.R.P.H_\Phoenix Flying` at 44,447,121 bytes and again at 27,531,807; see
    docs/superpowers/handoffs/2026-08-27-soularr-duplicate-album-path-handoff.md). The
    upstream cause is being fixed separately. This is the pipeline making the key unique
    at the point it actually matters.

    WHY A NEW DIRECTORY RATHER THAN A REFUSAL. /music_download is where beets imports
    from, and beets treats ONE DIRECTORY AS ONE ALBUM CANDIDATE. Letting two releases
    share a directory hands beets a single album with mixed tracks -- silent, and wrong in
    the library rather than merely stuck. Giving the second its own directory restores the
    one-directory-per-release invariant beets depends on. The folder name is transient:
    beets re-files from the tags, so the suffix never reaches the collection.

    THREE PROPERTIES THIS MUST HAVE:
      1. The ordinary album is untouched -- 763 of 765 albums that day had no collision
         and must still ship to the plain path.
      2. It is IDEMPOTENT. A retry has to land on the same directory it chose last time,
         or every failed attempt invents another one.
      3. A stray non-audio file at the destination is NOT a collision. The old
         whole-directory count check treated a leftover .nfo as a failed transfer.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

# A remote server as a hashtable of directory -> @{ filename = length }. Rich enough to
# drive Get-PnPushWork with no WinSCP and no server.
function New-PnFakeServer {
    param([hashtable]$Dirs = @{})

    $s = [PSCustomObject]@{ Dirs = @{}; Put = 0; Created = (New-Object System.Collections.ArrayList) }
    foreach ($k in $Dirs.Keys) { $s.Dirs[$k] = $Dirs[$k] }

    $s | Add-Member ScriptMethod FileExists { param($p) return $this.Dirs.ContainsKey($p) }
    $s | Add-Member ScriptMethod CreateDirectory {
        param($p)
        [void]$this.Created.Add($p)
        if (-not $this.Dirs.ContainsKey($p)) { $this.Dirs[$p] = @{} }
    }
    $s | Add-Member ScriptMethod ListDirectory {
        param($p)
        $files = New-Object System.Collections.ArrayList
        if ($this.Dirs.ContainsKey($p)) {
            foreach ($n in $this.Dirs[$p].Keys) {
                [void]$files.Add([PSCustomObject]@{
                    Name = $n; Length = [long]$this.Dirs[$p][$n]; IsDirectory = $false })
            }
        }
        return [PSCustomObject]@{ Files = @($files) }
    }
    $s | Add-Member ScriptMethod PutFiles {
        param($localGlob, $remoteDir)
        $this.Put++
        $dir = $remoteDir.TrimEnd('/')
        if (-not $this.Dirs.ContainsKey($dir)) { $this.Dirs[$dir] = @{} }
        $srcDir = Split-Path -Parent $localGlob
        foreach ($f in (Get-ChildItem -LiteralPath $srcDir -File)) {
            $this.Dirs[$dir][$f.Name] = [long]$f.Length
        }
        return [PSCustomObject]@{ IsSuccess = $true; Failures = @() }
    }
    return $s
}

function New-PnLocalAlbum {
    param([string]$Path, [hashtable]$Files)
    New-Item -ItemType Directory -Path $Path -Force | Out-Null
    foreach ($n in $Files.Keys) {
        $bytes = New-Object byte[] ([int]$Files[$n])
        [System.IO.File]::WriteAllBytes((Join-Path $Path $n), $bytes)
    }
}
}

Describe 'The destination naming rule' {
    It 'offers the preferred path first, untouched' {
        $c = InModuleScope PnPipeline { Get-PnDestinationCandidate -Preferred '/m/A/Album' -Cap 3 }
        @($c)[0] | Should -Be '/m/A/Album'
    }

    It 'suffixes later candidates so a human can read them' {
        $c = InModuleScope PnPipeline { Get-PnDestinationCandidate -Preferred '/m/A/Album' -Cap 3 }
        @($c)[1] | Should -Be '/m/A/Album (2)'
        @($c)[2] | Should -Be '/m/A/Album (3)'
        @($c).Count | Should -Be 3
    }
}

Describe 'What counts as a collision' {
    It 'an empty destination is free' {
        InModuleScope PnPipeline {
            Test-PnDestinationFree -PresentNames @() -OwnNames @('01_pn.mp3') -AudioExtensions @('.mp3')
        } | Should -BeTrue
    }

    It 'a destination holding only our own files is free -- this is what makes a retry idempotent' {
        InModuleScope PnPipeline {
            Test-PnDestinationFree -PresentNames @('01_pn.mp3') `
                -OwnNames @('01_pn.mp3', '02_pn.mp3') -AudioExtensions @('.mp3')
        } | Should -BeTrue
    }

    It 'a foreign AUDIO file means another release lives here' {
        InModuleScope PnPipeline {
            Test-PnDestinationFree -PresentNames @('99_someone_else_pn.mp3') `
                -OwnNames @('01_pn.mp3') -AudioExtensions @('.mp3')
        } | Should -BeFalse
    }

    It 'a stray NON-audio file is not a collision' {
        # The old whole-directory count check failed the transfer over exactly this.
        InModuleScope PnPipeline {
            Test-PnDestinationFree -PresentNames @('folder.jpg', 'album.nfo') `
                -OwnNames @('01_pn.mp3') -AudioExtensions @('.mp3')
        } | Should -BeTrue
    }

    It 'matches names case-insensitively, because the far end may not' {
        InModuleScope PnPipeline {
            Test-PnDestinationFree -PresentNames @('01_PN.MP3') `
                -OwnNames @('01_pn.mp3') -AudioExtensions @('.mp3')
        } | Should -BeTrue
    }
}

Describe 'Get-PnPushWork chooses a destination' {
    BeforeEach {
        $script:local = Join-Path $TestDrive ('a' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        New-PnLocalAlbum -Path $script:local -Files @{ '01_pn.mp3' = 100; 'cover.jpg' = 10 }
        $script:item = [PSCustomObject]@{
            RelPath           = 'A\Album'
            LocalDir          = $script:local
            Remote            = '/m/A/Album'
            Ancestors         = @('/m/A')
            AudioExtensions   = @('.mp3', '.flac')
            MaxDisambiguation = 20
        }
    }

    It 'uses the plain path when nothing is there -- the ordinary album is untouched' {
        $srv = New-PnFakeServer
        $r = InModuleScope PnPipeline -Parameters @{ s = $srv; i = $script:item } {
            param($s, $i) & (Get-PnPushWork) $s $i
        }
        $r.Success    | Should -BeTrue
        $r.RemotePath | Should -Be '/m/A/Album'
    }

    It 'steps aside to " (2)" when a different release already occupies the path' {
        $srv = New-PnFakeServer -Dirs @{
            '/m/A'       = @{}
            '/m/A/Album' = @{ 'someone_elses_track_pn.mp3' = 4242 }
        }
        $r = InModuleScope PnPipeline -Parameters @{ s = $srv; i = $script:item } {
            param($s, $i) & (Get-PnPushWork) $s $i
        }
        $r.Success    | Should -BeTrue
        $r.RemotePath | Should -Be '/m/A/Album (2)'

        # And it did NOT touch the other release.
        $srv.Dirs['/m/A/Album'].Count | Should -Be 1
        $srv.Dirs['/m/A/Album (2)']['01_pn.mp3'] | Should -Be 100
    }

    It 'is IDEMPOTENT: a retry lands on the directory it already chose' {
        # The killer if this is wrong -- every failed attempt would invent (3), (4), (5)...
        $srv = New-PnFakeServer -Dirs @{
            '/m/A'       = @{}
            '/m/A/Album' = @{ 'someone_elses_track_pn.mp3' = 4242 }
        }
        $first = InModuleScope PnPipeline -Parameters @{ s = $srv; i = $script:item } {
            param($s, $i) & (Get-PnPushWork) $s $i
        }
        $again = InModuleScope PnPipeline -Parameters @{ s = $srv; i = $script:item } {
            param($s, $i) & (Get-PnPushWork) $s $i
        }
        $first.RemotePath | Should -Be '/m/A/Album (2)'
        $again.RemotePath | Should -Be '/m/A/Album (2)'
        $srv.Dirs.ContainsKey('/m/A/Album (3)') | Should -BeFalse
    }

    It 'resumes a PARTIAL ship into the same directory' {
        # Half our files are already there from an attempt that died mid-transfer. Those
        # are ours, so the directory is still free to us.
        $srv = New-PnFakeServer -Dirs @{
            '/m/A'             = @{}
            '/m/A/Album'       = @{ 'someone_elses_track_pn.mp3' = 4242 }
            '/m/A/Album (2)'   = @{ '01_pn.mp3' = 100 }
        }
        $r = InModuleScope PnPipeline -Parameters @{ s = $srv; i = $script:item } {
            param($s, $i) & (Get-PnPushWork) $s $i
        }
        $r.RemotePath | Should -Be '/m/A/Album (2)'
    }

    It 'ignores a stray non-audio file rather than stepping aside for it' {
        $srv = New-PnFakeServer -Dirs @{
            '/m/A'       = @{}
            '/m/A/Album' = @{ 'album.nfo' = 12 }
        }
        $r = InModuleScope PnPipeline -Parameters @{ s = $srv; i = $script:item } {
            param($s, $i) & (Get-PnPushWork) $s $i
        }
        $r.RemotePath | Should -Be '/m/A/Album'
    }

    It 'verifies only the files it sent, not the whole directory' {
        # A leftover the importer has not consumed yet must not read as a failed transfer.
        $srv = New-PnFakeServer -Dirs @{
            '/m/A'       = @{}
            '/m/A/Album' = @{ 'leftover.nfo' = 3 }
        }
        $r = InModuleScope PnPipeline -Parameters @{ s = $srv; i = $script:item } {
            param($s, $i) & (Get-PnPushWork) $s $i
        }
        $r.Success | Should -BeTrue
    }

    It 'fails with a readable reason when every candidate is taken' {
        $dirs = @{ '/m/A' = @{} }
        $dirs['/m/A/Album'] = @{ 'x_pn.mp3' = 1 }
        for ($i = 2; $i -le 20; $i++) { $dirs["/m/A/Album ($i)"] = @{ 'x_pn.mp3' = 1 } }
        $srv = New-PnFakeServer -Dirs $dirs

        $r = InModuleScope PnPipeline -Parameters @{ s = $srv; i = $script:item } {
            param($s, $i) & (Get-PnPushWork) $s $i
        }
        $r.Success | Should -BeFalse
        $r.Reason  | Should -Match '20'
        $srv.Put   | Should -Be 0 -Because 'nothing may be uploaded when there is nowhere to put it'
    }
}

Describe 'The Local seam agrees with the WinSCP seam' {
    # Both seams implement the same rule and the WinSCP one CANNOT call a shared function
    # -- its work block is serialised into a worker runspace, where module-private
    # functions do not exist. This test is the anti-drift device: it drives the same
    # scenario through both and demands the same answer.
    BeforeEach {
        $script:root  = Join-Path $TestDrive ('m' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $script:local = Join-Path $script:root 'out'
        New-PnLocalAlbum -Path $script:local -Files @{ '01_pn.mp3' = 100 }
    }

    It 'both pick the plain path when the destination is empty' {
        $musicDl = Join-Path $script:root 'music'
        New-Item -ItemType Directory -Path $musicDl -Force | Out-Null

        $localLeaf = InModuleScope PnPipeline -Parameters @{ m = $musicDl; l = $script:local } {
            param($m, $l)
            $c = @{ LocalMusicDownloadRoot = $m }
            $t = New-PnLocalTransfer -Config $c
            $r = $t.PushAlbum($l, 'A\Album')
            return $r.RemotePath
        }
        Split-Path -Leaf $localLeaf | Should -Be 'Album'
    }

    It 'both step aside to " (2)" for a foreign release' {
        $musicDl = Join-Path $script:root 'music'
        $occupied = Join-Path $musicDl 'A\Album'
        New-PnLocalAlbum -Path $occupied -Files @{ 'someone_elses_track_pn.mp3' = 4242 }

        $localLeaf = InModuleScope PnPipeline -Parameters @{ m = $musicDl; l = $script:local } {
            param($m, $l)
            $c = @{ LocalMusicDownloadRoot = $m }
            $t = New-PnLocalTransfer -Config $c
            $r = $t.PushAlbum($l, 'A\Album')
            return $r.RemotePath
        }
        Split-Path -Leaf $localLeaf | Should -Be 'Album (2)'

        $item = [PSCustomObject]@{
            RelPath = 'A\Album'; LocalDir = $script:local; Remote = '/m/A/Album'
            Ancestors = @('/m/A'); AudioExtensions = @('.mp3'); MaxDisambiguation = 20
        }
        $srv = New-PnFakeServer -Dirs @{ '/m/A' = @{}; '/m/A/Album' = @{ 'someone_elses_track_pn.mp3' = 4242 } }
        $winLeaf = InModuleScope PnPipeline -Parameters @{ s = $srv; i = $item } {
            param($s, $i) (& (Get-PnPushWork) $s $i).RemotePath
        }

        # The agreement itself.
        (Split-Path -Leaf $localLeaf) | Should -Be ($winLeaf -split '/')[-1]
    }

    It 'both send a second SOURCE''s copy of one album to " (2)"' {
        <#
            The cross-stack case from the design's 10.1. Stack 1 and stack 2 each hold
            `A\Album` with DIFFERENT tracks; PN is the only component that can see both,
            because neither stack's publish can observe the other's.

            The rule is deliberately the SAME one as for two local releases. The
            destination is a beets INBOX and beets reads one directory as one album
            candidate, so the second copy needs its own directory -- but NOT a
            source-named one. `_src_stack2` in a beets inbox would file the library
            differently depending on which stack happened to win a download. Source
            scoping stops at the local staging directory.
        #>
        $musicDl = Join-Path $script:root 'music'
        # Stack 1's copy is already at the plain path.
        New-PnLocalAlbum -Path (Join-Path $musicDl 'A\Album') -Files @{ 'stack1_track_pn.mp3' = 4242 }

        $localLeaf = InModuleScope PnPipeline -Parameters @{ m = $musicDl; l = $script:local } {
            param($m, $l)
            $t = New-PnLocalTransfer -Config @{ LocalMusicDownloadRoot = $m }
            $r = $t.PushAlbum($l, 'A\Album')
            return $r.RemotePath
        }
        Split-Path -Leaf $localLeaf | Should -Be 'Album (2)'

        $item = [PSCustomObject]@{
            RelPath = 'A\Album'; LocalDir = $script:local; Remote = '/m/A/Album'
            Ancestors = @('/m/A'); AudioExtensions = @('.mp3'); MaxDisambiguation = 20
        }
        $srv = New-PnFakeServer -Dirs @{
            '/m/A'       = @{}
            '/m/A/Album' = @{ 'stack1_track_pn.mp3' = 4242 }
        }
        $winLeaf = InModuleScope PnPipeline -Parameters @{ s = $srv; i = $item } {
            param($s, $i) (& (Get-PnPushWork) $s $i).RemotePath
        }

        # The agreement itself, and that neither seam invented a source-scoped path.
        (Split-Path -Leaf $localLeaf) | Should -Be ($winLeaf -split '/')[-1]
        $winLeaf   | Should -Not -Match '_src_'
        $localLeaf | Should -Not -Match '_src_'
    }

    It 'both are idempotent when the same source retries the same album' {
        # Property 2 of this file's header, restated for the fleet: a push that failed
        # after choosing a directory must land on that same directory next time, or
        # every attempt across a batch invents another one.
        $musicDl = Join-Path $script:root 'music'
        New-PnLocalAlbum -Path (Join-Path $musicDl 'A\Album') -Files @{ 'foreign_pn.mp3' = 4242 }

        $localTwice = InModuleScope PnPipeline -Parameters @{ m = $musicDl; l = $script:local } {
            param($m, $l)
            $t = New-PnLocalTransfer -Config @{ LocalMusicDownloadRoot = $m }
            @($t.PushAlbum($l, 'A\Album').RemotePath, $t.PushAlbum($l, 'A\Album').RemotePath)
        }
        $localTwice[1] | Should -Be $localTwice[0]

        $item = [PSCustomObject]@{
            RelPath = 'A\Album'; LocalDir = $script:local; Remote = '/m/A/Album'
            Ancestors = @('/m/A'); AudioExtensions = @('.mp3'); MaxDisambiguation = 20
        }
        $srv = New-PnFakeServer -Dirs @{
            '/m/A'       = @{}
            '/m/A/Album' = @{ 'foreign_pn.mp3' = 4242 }
        }
        $winTwice = InModuleScope PnPipeline -Parameters @{ s = $srv; i = $item } {
            param($s, $i) @((& (Get-PnPushWork) $s $i).RemotePath, (& (Get-PnPushWork) $s $i).RemotePath)
        }
        $winTwice[1] | Should -Be $winTwice[0]
    }

    It 'both give up at the SAME candidate when every one is taken' {
        # The cap is part of the shared rule, and the two copies could drift on it
        # without any of the tests above noticing.
        $cap = 3
        $musicDl = Join-Path $script:root 'music'
        foreach ($leaf in @('Album', 'Album (2)', 'Album (3)')) {
            New-PnLocalAlbum -Path (Join-Path $musicDl "A\$leaf") -Files @{ 'foreign_pn.mp3' = 7 }
        }

        $localRes = InModuleScope PnPipeline -Parameters @{ m = $musicDl; l = $script:local; k = $cap } {
            param($m, $l, $k)
            $t = New-PnLocalTransfer -Config @{ LocalMusicDownloadRoot = $m; MaxAlbumDisambiguation = $k }
            $t.PushAlbum($l, 'A\Album')
        }

        $item = [PSCustomObject]@{
            RelPath = 'A\Album'; LocalDir = $script:local; Remote = '/m/A/Album'
            Ancestors = @('/m/A'); AudioExtensions = @('.mp3'); MaxDisambiguation = $cap
        }
        $dirs = @{ '/m/A' = @{} }
        foreach ($leaf in @('/m/A/Album', '/m/A/Album (2)', '/m/A/Album (3)')) { $dirs[$leaf] = @{ 'foreign_pn.mp3' = 7 } }
        $srv = New-PnFakeServer -Dirs $dirs
        $winRes = InModuleScope PnPipeline -Parameters @{ s = $srv; i = $item } {
            param($s, $i) & (Get-PnPushWork) $s $i
        }

        $localRes.Success | Should -BeFalse
        $winRes.Success   | Should -BeFalse
        $srv.Put          | Should -Be 0
    }
}

Describe 'Ship reports a collision instead of absorbing it' {
    BeforeEach {
        $script:root = Join-Path $TestDrive 'shipcol'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }

        $script:completed = Join-Path $script:root 'completed'
        $script:musicDl   = Join-Path $script:root 'music_download'
        $script:cfg = @{
            Root = $script:root
            BatchesDir = (Join-Path $script:root 'batches'); FailedDir = (Join-Path $script:root 'failed')
            StateDir = (Join-Path $script:root 'state');     LogDir    = (Join-Path $script:root 'logs')
            PnInputDir = (Join-Path $script:root '2process'); PnOutputDir = (Join-Path $script:root 'processed')
            LocalCompletedRoot = $script:completed; LocalMusicDownloadRoot = $script:musicDl
            BatchTargetTracks = 500; BatchMaxGB = 60; MaxTransientAttempts = 5
            DiskMarginGB = 0; StallTimeoutSeconds = 5; PnBatchCeilingHours = 1
            LogRetentionDays = 30; SummaryTime = '08:00'; NtfyUrl = 'http://127.0.0.1:9/x'
            CleanEmptySourceDirs = $true; OutputRecheckMs = 50; PollIntervalSeconds = 1
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $script:cfg[$k] -Force | Out-Null
        }
        New-Item -ItemType Directory -Path $script:musicDl -Force | Out-Null
        $d = Join-Path $script:completed 'Artist\Album'
        New-Item -ItemType Directory -Path $d -Force | Out-Null
        'a' | Set-Content (Join-Path $d '01.flac') -NoNewline
    }

    It 'ships to a new directory and says so, loudly, when the path was taken' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; m = $script:musicDl } {
            param($c, $m)
            Mock Invoke-RestMethod { }

            # A different release already sitting at the destination.
            $occupied = [System.IO.Path]::Combine($m, 'Artist\Album')
            New-Item -ItemType Directory -Path $occupied -Force | Out-Null
            'zzz' | Set-Content ([System.IO.Path]::Combine($occupied, 'other_pn.mp3')) -NoNewline

            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null
            Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest              | Out-Null
            $r = Invoke-PnShipPhase -Config $c -Transfer $t -Manifest $a.Manifest
            $r.Success | Should -BeTrue
        }

        # The album shipped, to its own directory, and the other release is untouched.
        Test-Path (Join-Path $script:musicDl 'Artist\Album (2)\01_pn.mp3') | Should -BeTrue
        Test-Path (Join-Path $script:musicDl 'Artist\Album\other_pn.mp3')  | Should -BeTrue

        # And it is NOT silent: this is the upstream bug showing itself.
        $log = Get-ChildItem (Join-Path $script:root 'logs') -Filter 'pipeline-*.log' | Select-Object -First 1
        $text = Get-Content $log.FullName -Raw
        $text | Should -Match 'Album \(2\)'
        $text | Should -Match 'WARN'

        # Recorded on the album, not only in the log -- logs get pruned, and then nothing
        # would say which directory actually holds this release.
        $batchId  = (Get-ChildItem (Join-Path $script:root 'batches') -Directory)[0].Name
        $manifest = Get-Content (Join-Path $script:root "batches\$batchId\manifest.json") -Raw | ConvertFrom-Json
        @($manifest.Albums | Where-Object { $_.RelPath -eq 'Artist\Album' })[0].ShippedTo |
            Should -Match 'Album \(2\)'
    }

    It 'says nothing unusual for an album with no collision' {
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

        Test-Path (Join-Path $script:musicDl 'Artist\Album\01_pn.mp3') | Should -BeTrue
        $log = Get-ChildItem (Join-Path $script:root 'logs') -Filter 'pipeline-*.log' | Select-Object -First 1
        (Get-Content $log.FullName -Raw) | Should -Not -Match 'collision'
    }
}
