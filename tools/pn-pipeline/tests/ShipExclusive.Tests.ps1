<#
    Part B: the destination directory is chosen by a RENAME that fails if another release
    holds it. Two boxes can each find `Album` free, and before this both would upload into it.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    # A destination server as directory -> @{ file = length }, with an ExecuteCommand that
    # understands the one `mv -T` the work block sends. -HoldOnce names a candidate that some
    # other box fills in the instant before our rename: the race, made deterministic.
    function New-ShipServer {
        # -HoldWith: what the other box lands in a -HoldOnce candidate (default: another release).
        param([hashtable]$Dirs = @{}, [string[]]$HoldOnce = @(), [switch]$NoShell, [hashtable]$HoldWith = $null)
        $s = [PSCustomObject]@{ Dirs = @{}; Puts = 0; HoldOnce = (New-Object System.Collections.ArrayList); NoShell = [bool]$NoShell; HoldWith = $HoldWith }
        foreach ($k in $Dirs.Keys) { $s.Dirs[$k] = $Dirs[$k] }
        foreach ($h in $HoldOnce) { [void]$s.HoldOnce.Add($h) }
        $s | Add-Member ScriptMethod FileExists { param($p) return $this.Dirs.ContainsKey($p) }
        $s | Add-Member ScriptMethod CreateDirectory { param($p) if (-not $this.Dirs.ContainsKey($p)) { $this.Dirs[$p] = @{} } }
        $s | Add-Member ScriptMethod ListDirectory {
            param($p)
            $files = @()
            if ($this.Dirs.ContainsKey($p)) {
                $files = @($this.Dirs[$p].Keys | ForEach-Object { [PSCustomObject]@{ Name = $_; Length = [long]$this.Dirs[$p][$_]; IsDirectory = $false } })
            }
            return [PSCustomObject]@{ Files = $files }
        }
        $s | Add-Member ScriptMethod PutFiles {
            param($localGlob, $remoteDir)
            $this.Puts++
            $dir = $remoteDir.TrimEnd('/')
            if (-not $this.Dirs.ContainsKey($dir)) { $this.Dirs[$dir] = @{} }
            foreach ($f in (Get-ChildItem -LiteralPath (Split-Path -Parent $localGlob) -File)) { $this.Dirs[$dir][$f.Name] = [long]$f.Length }
            return [PSCustomObject]@{ IsSuccess = $true; Failures = @() }
        }
        $s | Add-Member ScriptMethod ExecuteCommand {
            param($cmd)
            if ($this.NoShell) { throw 'no shell' }
            $rm = [regex]::Match($cmd, "^rm -rf -- '((?:[^']|'\\'')*)'")
            if ($rm.Success) {
                [void]$this.Dirs.Remove(($rm.Groups[1].Value -replace "'\\''", "'"))
                return [PSCustomObject]@{ Output = 'PN_OK' }
            }
            $m = [regex]::Match($cmd, "mv -T -- '((?:[^']|'\\'')*)' '((?:[^']|'\\'')*)'")
            $src = $m.Groups[1].Value -replace "'\\''", "'"
            $dst = $m.Groups[2].Value -replace "'\\''", "'"
            if ($this.HoldOnce.Contains($dst)) {
                [void]$this.HoldOnce.Remove($dst)
                if ($null -ne $this.HoldWith) {
                    $copy = @{}
                    foreach ($k in $this.HoldWith.Keys) { $copy[$k] = $this.HoldWith[$k] }
                    $this.Dirs[$dst] = $copy
                }
                else { $this.Dirs[$dst] = @{ 'someone_else_pn.mp3' = [long]9 } }
            }
            if (-not $this.Dirs.ContainsKey($src)) { return [PSCustomObject]@{ Output = 'PN_FAILED' } }
            if ($this.Dirs.ContainsKey($dst) -and $this.Dirs[$dst].Count -gt 0) { return [PSCustomObject]@{ Output = 'PN_HELD' } }
            $this.Dirs[$dst] = $this.Dirs[$src]
            [void]$this.Dirs.Remove($src)
            return [PSCustomObject]@{ Output = 'PN_MOVED' }
        }
        $s | Add-Member ScriptMethod RemoveFiles { param($mask) return $null }
        return $s
    }

    function New-ShipAlbum {
        param([string]$Path, [string[]]$Files = @('01_pn.mp3', '02_pn.mp3'), [int]$Size = 50)
        New-Item -ItemType Directory -Path $Path -Force | Out-Null
        foreach ($n in $Files) { [IO.File]::WriteAllBytes((Join-Path $Path $n), (New-Object byte[] $Size)) }
    }

    function Invoke-RemotePush {
        param([object]$Server, [string]$LocalDir, [string]$TempLeaf = '.pn-ship+pnA+B1+a0001', [bool]$Shell = $true)
        InModuleScope PnPipeline -Parameters @{ s = $Server; l = $LocalDir; t = $TempLeaf; sh = $Shell } {
            param($s, $l, $t, $sh)
            $item = [PSCustomObject]@{
                RelPath = 'Artist\Album'; LocalDir = $l; Remote = '/m/Artist/Album'; Ancestors = @('/m/Artist')
                AudioExtensions = (Get-PnAudioExtension); MaxDisambiguation = 5; TempLeaf = $t; UseShellRename = $sh }
            & (Get-PnPushWork) $s $item
        }
    }
}

Describe 'Get-PnShipTempLeaf' {
    It 'names the box by pipeline AND token, and uses the claim slot or the manifest index' {
        InModuleScope PnPipeline {
            Get-PnShipTempLeaf -PipelineName 'pnA' -Token ('c' * 32) -BatchId 'B1' -Album ([PSCustomObject]@{ ClaimSlot = 'a0007' }) -Index 3
        } | Should -Be '.pn-ship+pnA+cccccccc+B1+a0007'
        InModuleScope PnPipeline {
            Get-PnShipTempLeaf -PipelineName 'pnA' -Token ('c' * 32) -BatchId 'B1' -Album ([PSCustomObject]@{ RelPath = 'x' }) -Index 3
        } | Should -Be '.pn-ship+pnA+cccccccc+B1+i0003'
    }
}

Describe 'WinSCP work block: temp and rename' {
    BeforeEach {
        $script:local = Join-Path $TestDrive ('s' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        New-ShipAlbum -Path $script:local
    }

    It 'ships through the temp and leaves no temp behind' {
        $srv = New-ShipServer -Dirs @{ '/m' = @{} }
        $r = Invoke-RemotePush -Server $srv -LocalDir $script:local
        $r.Success | Should -BeTrue
        $r.RemotePath | Should -Be '/m/Artist/Album'
        $srv.Dirs.ContainsKey('/m/Artist/.pn-ship+pnA+B1+a0001') | Should -BeFalse
    }

    It 'moves to (2) when another release lands in Album the instant before the rename' {
        $srv = New-ShipServer -Dirs @{ '/m' = @{} } -HoldOnce @('/m/Artist/Album')
        $r = Invoke-RemotePush -Server $srv -LocalDir $script:local
        $r.RemotePath | Should -Be '/m/Artist/Album (2)'
        $srv.Dirs['/m/Artist/Album'].ContainsKey('01_pn.mp3') | Should -BeFalse -Because 'the two releases were not merged'
    }

    It 'ends with ONE copy when another box lands the SAME release in Album the instant before the rename' {
        # Operator decision 2026-09-14: two boxes shipping the same release end with one copy.
        # The "already landed" check runs only before the upload, so a same-moment race used
        # to be refused at the rename and step aside to Album (2) -- a duplicate in beets' inbox.
        $srv = New-ShipServer -Dirs @{ '/m' = @{} } -HoldOnce @('/m/Artist/Album') `
                              -HoldWith @{ '01_pn.mp3' = [long]50; '02_pn.mp3' = [long]50 }
        $r = Invoke-RemotePush -Server $srv -LocalDir $script:local
        $r.Success | Should -BeTrue
        $r.RemotePath | Should -Be '/m/Artist/Album'
        $srv.Dirs.ContainsKey('/m/Artist/Album (2)') | Should -BeFalse
        $srv.Dirs.ContainsKey('/m/Artist/.pn-ship+pnA+B1+a0001') | Should -BeFalse -Because 'the redundant upload is removed'
    }

    It 'moves to (2) when Album holds a DIFFERENT release whose tracks have the same names' {
        # Same names, different sizes: another release, not our interrupted ship. Reading it as
        # ours sent it down the pre-2.31.0 path, which wrote our files over that release's.
        $srv = New-ShipServer -Dirs @{ '/m' = @{}; '/m/Artist' = @{}; '/m/Artist/Album' = @{ '01_pn.mp3' = [long]99; '02_pn.mp3' = [long]99 } }
        $r = Invoke-RemotePush -Server $srv -LocalDir $script:local
        $r.RemotePath | Should -Be '/m/Artist/Album (2)'
        $srv.Dirs['/m/Artist/Album']['01_pn.mp3'] | Should -Be 99 -Because 'the other release was not overwritten'
        $srv.Dirs['/m/Artist/Album']['02_pn.mp3'] | Should -Be 99
    }

    It 'answers success without uploading when a previous attempt already landed' {
        $srv = New-ShipServer -Dirs @{ '/m' = @{}; '/m/Artist' = @{}; '/m/Artist/Album' = @{ '01_pn.mp3' = [long]50; '02_pn.mp3' = [long]50 } }
        $r = Invoke-RemotePush -Server $srv -LocalDir $script:local
        $r.Success | Should -BeTrue
        $srv.Puts | Should -Be 0
    }

    It 'completes a partial temp from an interrupted attempt and renames it' {
        $srv = New-ShipServer -Dirs @{ '/m' = @{}; '/m/Artist' = @{}; '/m/Artist/.pn-ship+pnA+B1+a0001' = @{ '01_pn.mp3' = [long]50 } }
        $r = Invoke-RemotePush -Server $srv -LocalDir $script:local
        $r.RemotePath | Should -Be '/m/Artist/Album'
        $srv.Dirs['/m/Artist/Album'].Count | Should -Be 2
    }

    It 'completes a legacy partial ship in place' {
        $srv = New-ShipServer -Dirs @{ '/m' = @{}; '/m/Artist' = @{}; '/m/Artist/Album' = @{ '01_pn.mp3' = [long]50 } }
        $r = Invoke-RemotePush -Server $srv -LocalDir $script:local
        $r.RemotePath | Should -Be '/m/Artist/Album'
        $srv.Dirs.ContainsKey('/m/Artist/Album (2)') | Should -BeFalse
    }

    It 'without shell rename, behaves exactly as before' {
        $srv = New-ShipServer -Dirs @{ '/m' = @{} } -NoShell
        $r = Invoke-RemotePush -Server $srv -LocalDir $script:local -Shell $false
        $r.RemotePath | Should -Be '/m/Artist/Album'
        $srv.Dirs.ContainsKey('/m/Artist/.pn-ship+pnA+B1+a0001') | Should -BeFalse
    }
}

Describe 'Local seam: temp and rename, mirroring the work block' {
    BeforeEach {
        $script:local = Join-Path $TestDrive ('l' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        New-ShipAlbum -Path $script:local
        $script:dest = Join-Path $TestDrive ('d' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        New-Item -ItemType Directory -Path $script:dest -Force | Out-Null
        $script:t = InModuleScope PnPipeline -Parameters @{ d = $script:dest } { param($d) New-PnLocalTransfer -Config @{ LocalMusicDownloadRoot = $d; MaxAlbumDisambiguation = 5 } }
    }

    It 'ships through the temp and leaves no temp behind' {
        $r = $script:t.PushAlbum($script:local, 'Artist\Album', '.pn-ship+pnA+B1+a0001')
        $r.Success | Should -BeTrue
        [IO.Path]::GetFileName($r.RemotePath) | Should -Be 'Album'
        @(Get-ChildItem -LiteralPath (Join-Path $script:dest 'Artist') -Force -Filter '.pn-ship+*').Count | Should -Be 0
    }

    It 'goes to (2) when Album holds another release' {
        New-ShipAlbum -Path (Join-Path $script:dest 'Artist\Album') -Files @('someone_else_pn.mp3')
        $r = $script:t.PushAlbum($script:local, 'Artist\Album', '.pn-ship+pnA+B1+a0001')
        [IO.Path]::GetFileName($r.RemotePath) | Should -Be 'Album (2)'
    }

    It 'goes to (2) when Album holds a DIFFERENT release whose tracks have the same names' {
        # The Local twin of the work-block test of the same name.
        $other = Join-Path $script:dest 'Artist\Album'
        New-ShipAlbum -Path $other -Size 99
        $r = $script:t.PushAlbum($script:local, 'Artist\Album', '.pn-ship+pnA+B1+a0001')
        [IO.Path]::GetFileName($r.RemotePath) | Should -Be 'Album (2)'
        (Get-Item -LiteralPath (Join-Path $other '01_pn.mp3')).Length | Should -Be 99 -Because 'the other release was not overwritten'
        (Get-Item -LiteralPath (Join-Path $other '02_pn.mp3')).Length | Should -Be 99
    }

    It 'finishes an interrupted pre-2.31.0 ship in place when its files match ours' {
        # The guard on the fix above: a genuine partial of OUR files, name and size, is still ours.
        $partial = Join-Path $script:dest 'Artist\Album'
        New-ShipAlbum -Path $partial -Files @('01_pn.mp3')
        $r = $script:t.PushAlbum($script:local, 'Artist\Album', '.pn-ship+pnA+B1+a0001')
        [IO.Path]::GetFileName($r.RemotePath) | Should -Be 'Album'
        @(Get-ChildItem -LiteralPath $partial -File).Count | Should -Be 2
    }

    It 'takes an EMPTY Album directory, as POSIX rename would' {
        New-Item -ItemType Directory -Path (Join-Path $script:dest 'Artist\Album') -Force | Out-Null
        $r = $script:t.PushAlbum($script:local, 'Artist\Album', '.pn-ship+pnA+B1+a0001')
        [IO.Path]::GetFileName($r.RemotePath) | Should -Be 'Album'
    }

    It 'completes a partial temp from an interrupted attempt and renames it' {
        # The Local twin of the work-block test of the same name. The four tests around it
        # also pass on a seam that ignores TempLeaf entirely; this one cannot, because a seam
        # that never looks for the temp leaves it behind.
        $temp = Join-Path $script:dest 'Artist\.pn-ship+pnA+B1+a0001'
        New-ShipAlbum -Path $temp -Files @('01_pn.mp3')
        $r = $script:t.PushAlbum($script:local, 'Artist\Album', '.pn-ship+pnA+B1+a0001')
        $r.Success | Should -BeTrue
        [IO.Path]::GetFileName($r.RemotePath) | Should -Be 'Album'
        @(Get-ChildItem -LiteralPath (Join-Path $script:dest 'Artist\Album') -File).Count | Should -Be 2
        Test-Path -LiteralPath $temp | Should -BeFalse
    }

    It 'ends with ONE copy when the SAME release reached Album while our upload sat in its temp' {
        # The Local twin of the race above, reached through a resumed upload: a temp exists, so
        # the "already landed" check never ran, and the rename onto Album is refused.
        New-ShipAlbum -Path (Join-Path $script:dest 'Artist\Album')
        $temp = Join-Path $script:dest 'Artist\.pn-ship+pnA+B1+a0001'
        New-ShipAlbum -Path $temp -Files @('01_pn.mp3')
        $r = $script:t.PushAlbum($script:local, 'Artist\Album', '.pn-ship+pnA+B1+a0001')
        $r.Success | Should -BeTrue
        [IO.Path]::GetFileName($r.RemotePath) | Should -Be 'Album'
        Test-Path -LiteralPath (Join-Path $script:dest 'Artist\Album (2)') | Should -BeFalse
        Test-Path -LiteralPath $temp | Should -BeFalse -Because 'the redundant upload is removed'
    }

    It 'answers success without copying when a previous attempt already landed' {
        New-ShipAlbum -Path (Join-Path $script:dest 'Artist\Album')
        $r = $script:t.PushAlbum($script:local, 'Artist\Album', '.pn-ship+pnA+B1+a0001')
        $r.Success | Should -BeTrue
        [IO.Path]::GetFileName($r.RemotePath) | Should -Be 'Album'
    }
}

Describe 'Temporaries always go away' {
    It 'the sweep removes this box''s temps and never another''s, even one misconfigured with the same name' {
        $dest = Join-Path $TestDrive 'sweep'
        $mine = '.pn-ship+box+aaaaaaaa+B1+a0001'
        # A name that starts the same, a longer name, and a DIFFERENT box given the same
        # PipelineName by mistake -- told apart only by its token, and possibly mid-Ship.
        $others = @('.pn-ship+box-2+aaaaaaaa+B1+a0001', '.pn-ship+boxer+aaaaaaaa+B1+a0001', '.pn-ship+box+bbbbbbbb+B1+a0001')
        foreach ($leaf in @(@($mine) + $others)) {
            New-Item -ItemType Directory -Path (Join-Path $dest "Artist\$leaf") -Force | Out-Null
        }
        $n = InModuleScope PnPipeline -Parameters @{ d = $dest } {
            param($d) (New-PnLocalTransfer -Config @{ LocalMusicDownloadRoot = $d }).SweepShipTemps('box', ('a' * 32))
        }
        $n | Should -Be 1
        Test-Path -LiteralPath (Join-Path $dest "Artist\$mine") | Should -BeFalse
        foreach ($o in $others) { Test-Path -LiteralPath (Join-Path $dest "Artist\$o") | Should -BeTrue -Because "$o is not this box's" }
    }

    It 'the WinSCP sweep command bounds name and token with + on both sides' {
        $cmd = InModuleScope PnPipeline { Get-PnShipSweepCommand -Root '/music_download' -PipelineName 'box' -Token ('a' * 32) }
        $cmd | Should -Match ([regex]::Escape("-name '.pn-ship+box+aaaaaaaa+*'"))
        $cmd | Should -Not -Match '\bexit\b'
    }

    It 'the Local seam removes one album''s temp by its leaf' {
        # The seam method alone. 'Ship removes a quarantined album''s temp' below proves Ship calls it.
        $dest = Join-Path $TestDrive 'q'
        New-Item -ItemType Directory -Path (Join-Path $dest 'Artist\.pn-ship+pnA+B1+a0001') -Force | Out-Null
        $gone = InModuleScope PnPipeline -Parameters @{ d = $dest } {
            param($d) (New-PnLocalTransfer -Config @{ LocalMusicDownloadRoot = $d }).RemoveShipTemp('Artist\Album', '.pn-ship+pnA+B1+a0001')
        }
        $gone | Should -BeTrue
        Test-Path -LiteralPath (Join-Path $dest 'Artist\.pn-ship+pnA+B1+a0001') | Should -BeFalse
    }
}

Describe 'Ship removes a quarantined album''s temp' {
    It 'keeps the temp while a retry can resume into it, and removes it once the album is quarantined' {
        # Through a real Ship. The seam method is tested above; nothing proved Ship reaches it,
        # or that it names the temp with the same slot/index the upload used.
        $root = Join-Path $TestDrive ('sq' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $completed = Join-Path $root 'completed'
        $cfg = @{
            Root = $root
            BatchesDir = (Join-Path $root 'batches'); FailedDir = (Join-Path $root 'failed')
            StateDir = (Join-Path $root 'state'); LogDir = (Join-Path $root 'logs')
            PnInputDir = (Join-Path $root '2process'); PnOutputDir = (Join-Path $root 'processed')
            LocalCompletedRoot = $completed; LocalMusicDownloadRoot = (Join-Path $root 'music_download')
            BatchTargetTracks = 500; BatchMaxGB = 60; MaxTransientAttempts = 2; DiskMarginGB = 0
            StallTimeoutSeconds = 5; PnBatchCeilingHours = 1; LogRetentionDays = 30; SummaryTime = '08:00'
            NtfyUrl = 'http://127.0.0.1:9/x'; CleanEmptySourceDirs = $true; PipelineName = 'pnA'; OutputRecheckMs = 50
        }
        foreach ($k in @('BatchesDir', 'FailedDir', 'StateDir', 'LogDir', 'PnInputDir', 'PnOutputDir', 'LocalMusicDownloadRoot')) {
            New-Item -ItemType Directory -Path $cfg[$k] -Force | Out-Null
        }
        foreach ($name in @('Bad', 'Good')) {
            $album = Join-Path $completed "Artist\$name"
            New-Item -ItemType Directory -Path $album -Force | Out-Null
            ('a' * 40) | Set-Content (Join-Path $album '01.flac') -NoNewline
        }
        # Another box's upload beside ours. Ship's cleanup names temps exactly; it never sweeps.
        $foreign = Join-Path $cfg.LocalMusicDownloadRoot 'Artist\.pn-ship+pnB+dddddddd+B9+a0001'
        New-Item -ItemType Directory -Path $foreign -Force | Out-Null

        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $script:sqLeaf = ''
            # 'Bad' is an upload interrupted mid-way: bytes in its temp, never renamed into place.
            $t | Add-Member -MemberType ScriptMethod -Name PushAlbums -Force -Value {
                param([object[]]$Items, [scriptblock]$OnItemDone)
                $out = foreach ($i in @($Items)) {
                    $ok = ($i.RelPath -ne 'Artist\Bad')
                    if (-not $ok) {
                        $script:sqLeaf = [string]$i.TempLeaf
                        $tmp = [System.IO.Path]::Combine([string]$this.Config.LocalMusicDownloadRoot, 'Artist', $script:sqLeaf)
                        [void][System.IO.Directory]::CreateDirectory($tmp)
                        [System.IO.File]::WriteAllText([System.IO.Path]::Combine($tmp, '01_pn.flac'), 'partial')
                    }
                    [PSCustomObject]@{ RelPath = $i.RelPath; Success = $ok; Reason = $(if ($ok) { '' } else { 'the far end will not have it' }) }
                }
                return @($out)
            }
            $w = New-PnWorker -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null
            Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest              | Out-Null

            $first = Invoke-PnShipPhase -Config $c -Transfer $t -Manifest $a.Manifest    # attempt 1: transient
            $tempPath = [System.IO.Path]::Combine([string]$c.LocalMusicDownloadRoot, 'Artist', $script:sqLeaf)
            $afterFirst = Test-Path -LiteralPath $tempPath
            $second = Invoke-PnShipPhase -Config $c -Transfer $t -Manifest $a.Manifest   # attempt 2: quarantines
            [PSCustomObject]@{
                First = $first.Outcome; Second = $second.Outcome; Leaf = $script:sqLeaf
                AfterFirst = $afterFirst; AfterSecond = (Test-Path -LiteralPath $tempPath)
                Bad = [string]@($a.Manifest.Albums | Where-Object { $_.RelPath -eq 'Artist\Bad' })[0].Status }
        }
        $r.Leaf | Should -Match '^\.pn-ship\+pnA\+[0-9a-f]{8}\+' -Because 'the guard was on, so the album had a temp at all'
        $r.First | Should -Be 'transient'
        $r.AfterFirst | Should -BeTrue -Because 'a retry resumes the upload from its temp'
        $r.Second | Should -Be 'ok'
        $r.Bad | Should -Be 'quarantined'
        $r.AfterSecond | Should -BeFalse -Because 'a quarantined album''s upload is waste on the destination'
        Test-Path -LiteralPath $foreign | Should -BeTrue -Because 'another box''s temp is not this Ship''s to remove'
    }
}

Describe 'Ship says when it ships without the guard' {
    It 'logs a WARN, not silence, when the pipeline identity cannot be read' {
        # Operator decision 2026-09-14: shipping without the exclusive guard is a WARN, not an
        # alert. The probe failure already warned; an identity that would not load fell back
        # with no line at all, so the guard could be off with nothing anywhere to say so.
        $root = Join-Path $TestDrive ('si' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $completed = Join-Path $root 'completed'
        $cfg = @{
            Root = $root
            BatchesDir = (Join-Path $root 'batches'); FailedDir = (Join-Path $root 'failed')
            StateDir = (Join-Path $root 'state'); LogDir = (Join-Path $root 'logs')
            PnInputDir = (Join-Path $root '2process'); PnOutputDir = (Join-Path $root 'processed')
            LocalCompletedRoot = $completed; LocalMusicDownloadRoot = (Join-Path $root 'music_download')
            BatchTargetTracks = 500; BatchMaxGB = 60; MaxTransientAttempts = 5; DiskMarginGB = 0
            StallTimeoutSeconds = 5; PnBatchCeilingHours = 1; LogRetentionDays = 30; SummaryTime = '08:00'
            NtfyUrl = 'http://127.0.0.1:9/x'; CleanEmptySourceDirs = $true; PipelineName = 'pnA'
        }
        foreach ($k in @('BatchesDir', 'FailedDir', 'StateDir', 'LogDir', 'PnInputDir', 'PnOutputDir', 'LocalMusicDownloadRoot')) {
            New-Item -ItemType Directory -Path $cfg[$k] -Force | Out-Null
        }
        $album = Join-Path $completed 'Artist\One'
        New-Item -ItemType Directory -Path $album -Force | Out-Null
        ('a' * 40) | Set-Content (Join-Path $album '01.flac') -NoNewline

        $leaves = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null
            Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest              | Out-Null

            # From here on the identity will not load, as with an unwritable StateDir.
            Mock Get-PnPipelineIdentity { throw 'the state directory is not writable' }
            $script:idLeaves = New-Object System.Collections.ArrayList
            $fake = [PSCustomObject]@{}
            $fake | Add-Member -MemberType ScriptMethod -Name SupportsClaims -Value { $true }
            $fake | Add-Member -MemberType ScriptMethod -Name PushAlbums -Value {
                param([object[]]$Items, [scriptblock]$OnItemDone)
                $out = foreach ($i in @($Items)) {
                    $leaf = ''
                    if ($i.PSObject.Properties['TempLeaf']) { $leaf = [string]$i.TempLeaf }
                    [void]$script:idLeaves.Add($leaf)
                    [PSCustomObject]@{ RelPath = $i.RelPath; Success = $true }
                }
                return @($out)
            }
            $null = Invoke-PnShipPhase -Config $c -Transfer $fake -Manifest $a.Manifest
            @($script:idLeaves)
        }
        @($leaves) | Should -Be @('') -Because 'without an identity there is no temp name, so it ships the old way'
        $warn = @(Get-Content -LiteralPath (Join-Path $cfg.LogDir "pipeline-$(Get-Date -f yyyy-MM-dd).log") |
                  Where-Object { $_ -match "`tWARN`tship`t" -and $_ -match 'pipeline identity could not be read' })
        $warn.Count | Should -Be 1
        $warn[0] | Should -Match 'the state directory is not writable'
    }
}

Describe 'Ship switches the guard on' {
    It 'hands every album its temp leaf when the destination can rename' {
        # Nothing else proves this. Every test above drives a seam directly, and a Ship that
        # never set TempLeaf would ship the pre-2.31.0 way while all of them stayed green --
        # the guard silently off. So Ship runs for real, and the destination records what
        # each album was handed.
        $root = Join-Path $TestDrive ('sg' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $completed = Join-Path $root 'completed'
        $cfg = @{
            Root = $root
            BatchesDir = (Join-Path $root 'batches'); FailedDir = (Join-Path $root 'failed')
            StateDir = (Join-Path $root 'state'); LogDir = (Join-Path $root 'logs')
            PnInputDir = (Join-Path $root '2process'); PnOutputDir = (Join-Path $root 'processed')
            LocalCompletedRoot = $completed; LocalMusicDownloadRoot = (Join-Path $root 'music_download')
            BatchTargetTracks = 500; BatchMaxGB = 60; MaxTransientAttempts = 5; DiskMarginGB = 0
            StallTimeoutSeconds = 5; PnBatchCeilingHours = 1; LogRetentionDays = 30; SummaryTime = '08:00'
            NtfyUrl = 'http://127.0.0.1:9/x'; CleanEmptySourceDirs = $true; PipelineName = 'pnA'
        }
        foreach ($k in @('BatchesDir', 'FailedDir', 'StateDir', 'LogDir', 'PnInputDir', 'PnOutputDir', 'LocalMusicDownloadRoot')) {
            New-Item -ItemType Directory -Path $cfg[$k] -Force | Out-Null
        }
        $album = Join-Path $completed 'Artist\One'
        New-Item -ItemType Directory -Path $album -Force | Out-Null
        ('a' * 40) | Set-Content (Join-Path $album '01.flac') -NoNewline

        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null
            Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest              | Out-Null

            $script:shipLeaves = New-Object System.Collections.ArrayList
            $fake = [PSCustomObject]@{}
            $fake | Add-Member -MemberType ScriptMethod -Name SupportsClaims -Value { $true }
            $fake | Add-Member -MemberType ScriptMethod -Name PushAlbums -Value {
                param([object[]]$Items, [scriptblock]$OnItemDone)
                $out = foreach ($i in @($Items)) {
                    $leaf = ''
                    if ($i.PSObject.Properties['TempLeaf']) { $leaf = [string]$i.TempLeaf }
                    [void]$script:shipLeaves.Add($leaf)
                    [PSCustomObject]@{ RelPath = $i.RelPath; Success = $true }
                }
                return @($out)
            }
            $null = Invoke-PnShipPhase -Config $c -Transfer $fake -Manifest $a.Manifest
            [PSCustomObject]@{
                Leaves = @($script:shipLeaves); Batch = [string]$a.Manifest.BatchId
                Slot = [string]@($a.Manifest.Albums)[0].ClaimSlot
                Tok  = (Get-PnPipelineIdentity -Config $c).Token.Substring(0, 8) }
        }
        $r.Slot | Should -Match '^a\d{4}$'
        $r.Tok  | Should -Match '^[0-9a-f]{8}$'
        @($r.Leaves) | Should -Be @(".pn-ship+pnA+$($r.Tok)+$($r.Batch)+$($r.Slot)")
    }
}
