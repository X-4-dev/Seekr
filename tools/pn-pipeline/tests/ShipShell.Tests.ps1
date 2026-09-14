<#
    Part B's destination commands RUN, in Git Bash, against a real directory tree.

    ShipExclusive.Tests.ps1 drives the same code through a fake server whose ExecuteCommand
    is a regex. A regex cannot see a joined-line syntax error, a quoting mistake, or a -prune
    that does nothing -- and until this file the sweep's `find ... -prune -print -exec rm -rf`
    and the work block's `mv -T ... PN_MOVED/PN_HELD/PN_FAILED` had never executed anywhere.
    Part A's lesson, again: a string test says a command contains the right words; only
    running it says the words do the right thing.

    MSYS rename is not Linux rename (verify-ship-rename.ps1 answers that on the real
    destination); syntax, quoting, sentinels and verdict flow are the same.
#>

BeforeDiscovery {
    . "$PSScriptRoot\ClaimTestHelpers.ps1"
    $script:NoBash = ($null -eq (Get-PnTestBash))
    $script:NoWinScp = ($null -eq (@('C:\Program Files (x86)\WinSCP\WinSCPnet.dll',
                                     'C:\Program Files\WinSCP\WinSCPnet.dll',
                                     (Join-Path $env:LOCALAPPDATA 'Programs\WinSCP\WinSCPnet.dll')) |
                                   Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1))
}

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
    . "$PSScriptRoot\ClaimTestHelpers.ps1"
    $script:Bash = Get-PnTestBash
    $script:WinScpDll = @('C:\Program Files (x86)\WinSCP\WinSCPnet.dll',
                          'C:\Program Files\WinSCP\WinSCPnet.dll',
                          (Join-Path $env:LOCALAPPDATA 'Programs\WinSCP\WinSCPnet.dll')) |
                        Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1

    function New-Guid8 { return [guid]::NewGuid().ToString('n').Substring(0, 8) }

    # A WinSCP Session stand-in over a real directory tree: ExecuteCommand really runs in Git
    # Bash, and the file calls the work block makes act on the same tree through its MSYS path.
    function New-ShipBashSession {
        $s = New-PnBashSession -Bash $script:Bash
        $s | Add-Member ScriptMethod ToWin {
            param([string]$p)
            return ($p.Substring(1, 1).ToUpperInvariant() + ':' + $p.Substring(2).Replace('/', '\'))
        }
        $s | Add-Member ScriptMethod FileExists { param($p) return (Test-Path -LiteralPath $this.ToWin($p)) }
        $s | Add-Member ScriptMethod CreateDirectory { param($p) [void][System.IO.Directory]::CreateDirectory($this.ToWin($p)) }
        $s | Add-Member ScriptMethod ListDirectory {
            param($p)
            $files = @(Get-ChildItem -LiteralPath $this.ToWin($p) -Force | ForEach-Object {
                $isDir = [bool]$_.PSIsContainer
                $len = [long]0
                if (-not $isDir) { $len = [long]$_.Length }
                [PSCustomObject]@{ Name = $_.Name; Length = $len; IsDirectory = $isDir } })
            return [PSCustomObject]@{ Files = $files }
        }
        $s | Add-Member ScriptMethod PutFiles {
            param($localGlob, $remoteDir)
            $dst = $this.ToWin(([string]$remoteDir).TrimEnd('/'))
            foreach ($f in @(Get-ChildItem -LiteralPath ([System.IO.Path]::GetDirectoryName([string]$localGlob)) -File)) {
                [System.IO.File]::Copy($f.FullName, [System.IO.Path]::Combine($dst, $f.Name), $true)
            }
            return [PSCustomObject]@{ IsSuccess = $true; Failures = @() }
        }
        return $s
    }

    function New-ShipTestAlbum {
        param([string]$Path, [string[]]$Files = @('01_pn.mp3', '02_pn.mp3'), [int]$Size = 50)
        New-Item -ItemType Directory -Path $Path -Force | Out-Null
        foreach ($n in $Files) { [System.IO.File]::WriteAllBytes((Join-Path $Path $n), (New-Object byte[] $Size)) }
    }

    function Invoke-BashPush {
        param($Session, [string]$LocalDir, [string]$Remote, [string[]]$Ancestors, [int]$Cap = 5,
              [string]$Leaf = '.pn-ship+pnA+cccccccc+B1+a0001')
        InModuleScope PnPipeline -Parameters @{ s = $Session; l = $LocalDir; r = $Remote; an = $Ancestors; cap = $Cap; t = $Leaf } {
            param($s, $l, $r, $an, $cap, $t)
            $item = [PSCustomObject]@{
                RelPath = 'x'; LocalDir = $l; Remote = $r; Ancestors = @($an)
                AudioExtensions = (Get-PnAudioExtension); MaxDisambiguation = $cap; TempLeaf = $t; UseShellRename = $true }
            & (Get-PnPushWork) $s $item
        }
    }

    # The real WinSCP transfer with only its session factory replaced.
    function New-ShellWinScpTransfer {
        param($Session, [string]$MusicDownloadPath)
        $t = InModuleScope PnPipeline -Parameters @{ md = $MusicDownloadPath } {
            param($md)
            New-PnWinScpTransfer -Config @{
                SshHost = 'h'; SshUser = 'u'; SshPassword = 'p'; AcceptAnySshHostKey = $true
                CompletedPath = '/completed'; MusicDownloadPath = $md }
        }
        $t | Add-Member NoteProperty FakeSess $Session
        $t | Add-Member ScriptMethod OpenSession { return $this.FakeSess } -Force
        return $t
    }

    # RemoveFiles honours a MASK the way WinSCP does for our purposes: it removes a path only
    # when handed that path's escaped mask.
    function New-MaskSession {
        param([string[]]$Existing = @(), [switch]$Stuck, [switch]$Throw)
        $s = [PSCustomObject]@{
            Paths = (New-Object System.Collections.ArrayList); Masks = (New-Object System.Collections.ArrayList)
            Disposed = 0; Stuck = [bool]$Stuck; Throw = [bool]$Throw }
        foreach ($p in $Existing) { [void]$s.Paths.Add($p) }
        $s | Add-Member ScriptMethod FileExists { param($p) return $this.Paths.Contains($p) }
        $s | Add-Member ScriptMethod RemoveFiles {
            param($mask)
            [void]$this.Masks.Add($mask)
            if ($this.Throw) { throw 'Permission denied' }
            if (-not $this.Stuck) {
                foreach ($p in @($this.Paths)) {
                    if ([WinSCP.RemotePath]::EscapeFileMask($p) -eq $mask) { [void]$this.Paths.Remove($p) }
                }
            }
            return $null
        }
        $s | Add-Member ScriptMethod Dispose { $this.Disposed++ }
        return $s
    }
}

Describe 'The ship sweep command executed in bash' -Skip:$script:NoBash {
    BeforeEach {
        # An apostrophe and a space in the root: the command quotes it.
        $script:win  = Join-Path $TestDrive ("it's music " + (New-Guid8))
        $script:root = ConvertTo-PnMsysPath -Path $script:win
        New-Item -ItemType Directory -Path $script:win -Force | Out-Null
        $script:sess = New-PnBashSession -Bash $script:Bash
    }

    It 'removes this box''s temps at every album depth, contents and all, and nothing else' {
        $mine = @(
            'Artist\.pn-ship+box+aaaaaaaa+B1+a0001',
            'A\B\C\D\.pn-ship+box+aaaaaaaa+B2+i0002',
            '1\2\3\4\5\.pn-ship+box+aaaaaaaa+B4+a0004')          # depth 6: the deepest swept
        $others = @(
            'Artist\.pn-ship+box-2+aaaaaaaa+B1+a0001',           # a name that starts the same
            'Artist\.pn-ship+boxer+aaaaaaaa+B1+a0001',           # a longer name
            'Artist\.pn-ship+box+bbbbbbbb+B1+a0001',             # same name, another box's token
            'Artist\Album',                                      # a shipped album
            '1\2\3\4\5\6\.pn-ship+box+aaaaaaaa+B3+a0003')        # depth 7: past -maxdepth 6
        foreach ($d in @($mine + $others)) { New-PnTestAlbum -Path (Join-Path $script:win $d) -Tracks @('01_pn.mp3') }
        # A temp inside a temp. Without -prune, find descends into it and prints (counts) it too.
        New-PnTestAlbum -Path (Join-Path $script:win "$($mine[0])\.pn-ship+box+aaaaaaaa+B1+a0009") -Tracks @('x.mp3')

        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root } {
            param($r) Get-PnShipSweepCommand -Root $r -PipelineName 'box' -Token ('a' * 32)
        }
        $out = $script:sess.ExecuteCommand($cmd).Output

        $out | Should -Match 'PN_OK'
        @($out -split "`n" | Where-Object { $_ -match '/\.pn-ship\+' }).Count | Should -Be 3
        foreach ($d in $mine) { Test-Path -LiteralPath (Join-Path $script:win $d) | Should -BeFalse -Because "$d is this box's" }
        foreach ($d in $others) {
            Test-Path -LiteralPath (Join-Path $script:win "$d\01_pn.mp3") | Should -BeTrue -Because "$d is not this box's to remove"
        }
    }

    It 'answers PN_OK and touches nothing when the destination root is missing' {
        $cmd = InModuleScope PnPipeline -Parameters @{ r = ($script:root + '/absent') } {
            param($r) Get-PnShipSweepCommand -Root $r -PipelineName 'box' -Token ('a' * 32)
        }
        $script:sess.ExecuteCommand($cmd).Output.Trim() | Should -Be 'PN_OK'
    }

    It 'the WinSCP seam counts exactly the temps the command removed, and closes its session' {
        New-PnTestAlbum -Path (Join-Path $script:win 'Artist\.pn-ship+box+aaaaaaaa+B1+a0001') -Tracks @('01_pn.mp3')
        New-PnTestAlbum -Path (Join-Path $script:win 'Other\.pn-ship+box+aaaaaaaa+B1+a0002') -Tracks @('01_pn.mp3')
        New-PnTestAlbum -Path (Join-Path $script:win 'Other\.pn-ship+pnB+aaaaaaaa+B1+a0002') -Tracks @('01_pn.mp3')
        $script:sess | Add-Member NoteProperty Disposed 0
        $script:sess | Add-Member ScriptMethod Dispose { $this.Disposed++ } -Force
        $t = New-ShellWinScpTransfer -Session $script:sess -MusicDownloadPath $script:root

        $t.SweepShipTemps('box', ('a' * 32)) | Should -Be 2
        $script:sess.Disposed | Should -Be 1
        Test-Path -LiteralPath (Join-Path $script:win 'Other\.pn-ship+pnB+aaaaaaaa+B1+a0002') | Should -BeTrue
    }
}

Describe 'The ship work block''s mv -T executed in bash' -Skip:$script:NoBash {
    BeforeEach {
        $script:win   = Join-Path $TestDrive ('m' + (New-Guid8))
        $script:root  = ConvertTo-PnMsysPath -Path $script:win
        New-Item -ItemType Directory -Path $script:win -Force | Out-Null
        $script:local = Join-Path $TestDrive ('l' + (New-Guid8))
        New-ShipTestAlbum -Path $script:local
        $script:sess  = New-ShipBashSession
    }

    It 'renames the verified temp into place (PN_MOVED) and leaves no temp behind' {
        $r = Invoke-BashPush -Session $script:sess -LocalDir $script:local -Remote "$script:root/Artist/Album" -Ancestors @("$script:root/Artist")
        $r.Success | Should -BeTrue -Because ([string]$r.Reason)
        $r.RemotePath | Should -Be "$script:root/Artist/Album"
        @(Get-ChildItem -LiteralPath (Join-Path $script:win 'Artist\Album') -File).Count | Should -Be 2
        @(Get-ChildItem -LiteralPath (Join-Path $script:win 'Artist') -Force -Directory |
          Where-Object { $_.Name.StartsWith('.pn-ship+') }).Count | Should -Be 0
        @($script:sess.Commands | Where-Object { $_ -match 'mv -T' }).Count | Should -Be 1 -Because 'the shell rename, not the legacy path, placed it'
    }

    It 'is refused by a directory holding another release (PN_HELD), takes Album (2), and merges nothing' {
        New-ShipTestAlbum -Path (Join-Path $script:win 'Artist\Album') -Files @('someone_else_pn.mp3')
        $r = Invoke-BashPush -Session $script:sess -LocalDir $script:local -Remote "$script:root/Artist/Album" -Ancestors @("$script:root/Artist")
        $r.Success | Should -BeTrue -Because ([string]$r.Reason)
        $r.RemotePath | Should -Be "$script:root/Artist/Album (2)"
        @(Get-ChildItem -LiteralPath (Join-Path $script:win 'Artist\Album') -File | ForEach-Object { $_.Name }) |
            Should -Be @('someone_else_pn.mp3')
        @(Get-ChildItem -LiteralPath (Join-Path $script:win 'Artist\Album (2)') -File).Count | Should -Be 2
    }

    It 'takes an EMPTY Album directory, which the rename replaces (PN_MOVED)' {
        # The work block never deletes an empty candidate (Part B deviation 2): it relies on
        # `mv -T` replacing one. verify-ship-rename.ps1 measured that on the real destination.
        New-Item -ItemType Directory -Path (Join-Path $script:win 'Artist\Album') -Force | Out-Null
        $r = Invoke-BashPush -Session $script:sess -LocalDir $script:local -Remote "$script:root/Artist/Album" -Ancestors @("$script:root/Artist")
        $r.Success | Should -BeTrue -Because ([string]$r.Reason)
        $r.RemotePath | Should -Be "$script:root/Artist/Album"
        @(Get-ChildItem -LiteralPath (Join-Path $script:win 'Artist\Album') -File).Count | Should -Be 2
    }

    It 'ends with ONE copy when the SAME release is already in Album and our upload sat in a temp (rm -rf executed)' {
        New-ShipTestAlbum -Path (Join-Path $script:win 'Artist\Album')
        $temp = Join-Path $script:win 'Artist\.pn-ship+pnA+cccccccc+B1+a0001'
        New-ShipTestAlbum -Path $temp -Files @('01_pn.mp3')
        $r = Invoke-BashPush -Session $script:sess -LocalDir $script:local -Remote "$script:root/Artist/Album" -Ancestors @("$script:root/Artist")
        $r.Success | Should -BeTrue -Because ([string]$r.Reason)
        $r.RemotePath | Should -Be "$script:root/Artist/Album"
        Test-Path -LiteralPath (Join-Path $script:win 'Artist\Album (2)') | Should -BeFalse
        Test-Path -LiteralPath $temp | Should -BeFalse -Because 'the redundant upload was removed on the server'
        @(Get-ChildItem -LiteralPath (Join-Path $script:win 'Artist\Album') -File).Count | Should -Be 2
    }

    It 'quotes a name holding an apostrophe, brackets and spaces' {
        $r = Invoke-BashPush -Session $script:sess -LocalDir $script:local `
                             -Remote "$script:root/Guns N' Roses/Appetite [1987]" -Ancestors @("$script:root/Guns N' Roses")
        $r.Success | Should -BeTrue -Because ([string]$r.Reason)
        Test-Path -LiteralPath (Join-Path $script:win "Guns N' Roses\Appetite [1987]\01_pn.mp3") | Should -BeTrue
    }

    It 'reports every candidate held, and keeps the upload waiting in its temp' {
        New-ShipTestAlbum -Path (Join-Path $script:win 'Artist\Album') -Files @('other_one_pn.mp3')
        New-ShipTestAlbum -Path (Join-Path $script:win 'Artist\Album (2)') -Files @('other_two_pn.mp3')
        $r = Invoke-BashPush -Session $script:sess -LocalDir $script:local -Remote "$script:root/Artist/Album" -Ancestors @("$script:root/Artist") -Cap 2
        $r.Success | Should -BeFalse
        $r.Reason | Should -Match 'all 2 candidate destinations'
        Test-Path -LiteralPath (Join-Path $script:win 'Artist\.pn-ship+pnA+cccccccc+B1+a0001\01_pn.mp3') | Should -BeTrue
        @($script:sess.Commands | Where-Object { $_ -match 'mv -T' }).Count | Should -Be 2
    }
}

Describe 'WinSCP RemoveShipTemp' -Skip:$script:NoWinScp {
    BeforeAll { Add-Type -Path $script:WinScpDll }

    It 'removes the temp beside the album, not the album, and closes its session' {
        $temp  = '/music_download/Artist [2019]/.pn-ship+pnA+cccccccc+B1+a0001'
        $album = '/music_download/Artist [2019]/Album [FLAC]'
        $s = New-MaskSession -Existing @($temp, $album)
        $t = New-ShellWinScpTransfer -Session $s -MusicDownloadPath '/music_download/'

        $t.RemoveShipTemp('Artist [2019]\Album [FLAC]', '.pn-ship+pnA+cccccccc+B1+a0001') | Should -BeTrue
        @($s.Masks) | Should -Be @([WinSCP.RemotePath]::EscapeFileMask($temp))
        $s.Paths.Contains($temp)  | Should -BeFalse
        $s.Paths.Contains($album) | Should -BeTrue
        $s.Disposed | Should -Be 1
    }

    It 'answers true, removing nothing, when the temp is already gone' {
        $s = New-MaskSession -Existing @('/music_download/Artist/Album')
        $t = New-ShellWinScpTransfer -Session $s -MusicDownloadPath '/music_download'
        $t.RemoveShipTemp('Artist\Album', '.pn-ship+pnA+cccccccc+B1+a0001') | Should -BeTrue
        $s.Masks.Count | Should -Be 0
        $s.Disposed | Should -Be 1
    }

    It 'answers false when the temp survives the remove' {
        $s = New-MaskSession -Existing @('/music_download/Artist/.pn-ship+pnA+cccccccc+B1+a0001') -Stuck
        $t = New-ShellWinScpTransfer -Session $s -MusicDownloadPath '/music_download'
        $t.RemoveShipTemp('Artist\Album', '.pn-ship+pnA+cccccccc+B1+a0001') | Should -BeFalse
    }

    It 'answers false, not an exception, when the remove throws' {
        $s = New-MaskSession -Existing @('/music_download/Artist/.pn-ship+pnA+cccccccc+B1+a0001') -Throw
        $t = New-ShellWinScpTransfer -Session $s -MusicDownloadPath '/music_download'
        $t.RemoveShipTemp('Artist\Album', '.pn-ship+pnA+cccccccc+B1+a0001') | Should -BeFalse
        $s.Disposed | Should -Be 1
    }
}
