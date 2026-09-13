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
        param([hashtable]$Dirs = @{}, [string[]]$HoldOnce = @(), [switch]$NoShell)
        $s = [PSCustomObject]@{ Dirs = @{}; Puts = 0; HoldOnce = (New-Object System.Collections.ArrayList); NoShell = [bool]$NoShell }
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
            $m = [regex]::Match($cmd, "mv -T -- '((?:[^']|'\\'')*)' '((?:[^']|'\\'')*)'")
            $src = $m.Groups[1].Value -replace "'\\''", "'"
            $dst = $m.Groups[2].Value -replace "'\\''", "'"
            if ($this.HoldOnce.Contains($dst)) {
                [void]$this.HoldOnce.Remove($dst)
                $this.Dirs[$dst] = @{ 'someone_else_pn.mp3' = [long]9 }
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
        param([string]$Path, [string[]]$Files = @('01_pn.mp3', '02_pn.mp3'))
        New-Item -ItemType Directory -Path $Path -Force | Out-Null
        foreach ($n in $Files) { [IO.File]::WriteAllBytes((Join-Path $Path $n), (New-Object byte[] 50)) }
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
    It 'uses the claim slot, or the manifest index' {
        InModuleScope PnPipeline {
            Get-PnShipTempLeaf -PipelineName 'pnA' -BatchId 'B1' -Album ([PSCustomObject]@{ ClaimSlot = 'a0007' }) -Index 3
        } | Should -Be '.pn-ship+pnA+B1+a0007'
        InModuleScope PnPipeline {
            Get-PnShipTempLeaf -PipelineName 'pnA' -BatchId 'B1' -Album ([PSCustomObject]@{ RelPath = 'x' }) -Index 3
        } | Should -Be '.pn-ship+pnA+B1+i0003'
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

    It 'answers success without copying when a previous attempt already landed' {
        New-ShipAlbum -Path (Join-Path $script:dest 'Artist\Album')
        $r = $script:t.PushAlbum($script:local, 'Artist\Album', '.pn-ship+pnA+B1+a0001')
        $r.Success | Should -BeTrue
        [IO.Path]::GetFileName($r.RemotePath) | Should -Be 'Album'
    }
}
