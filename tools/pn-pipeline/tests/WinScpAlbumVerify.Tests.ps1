<#
    New-PnWinScpTransfer's SINGULAR PullAlbum and PushAlbum -- the third copy of the
    transfer verification, and the last place in the file that refused with a bare
    `return $false`.

    WHY THESE HAD NO TESTS, AND WHY THAT MATTERED. PullAlbums and PushAlbums on this seam
    go through Invoke-PnParallelTransfer with Get-PnPullWork / Get-PnPushWork, so the batch
    path never reaches these two. They ARE reached from the verify-* scripts and from any
    external caller of the singular API -- verify-multisource.ps1:171 and
    verify-fleet-gather.ps1:131 both call .Destination().PushAlbum(...) -- which is exactly
    the situation where an unexplained $false is hardest to chase, because there is no
    phase log around it.

    So the file carried three hand-kept copies of "same names, same sizes": the two
    extracted work functions, which name their refusals, and these two, which did not.
    Eight bare `return $false` paths, the same shape whose cost is recorded in
    Get-PnPushWork's own docstring -- a 50-minute, 6.8GB loop on 2026-08-27 that the log
    could only describe as "ship failed (attempt N)". The verdict was right every time.

    The bool return is unchanged, because :405, :825 and the verify scripts all branch on
    it. LastRefusal carries the explanation alongside it.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    # A WinSCP Session stand-in. Dirs is the remote truth: path -> @{ name = length }.
    function New-PnFakeWinScpSession {
        param(
            [hashtable]$Dirs      = @{},
            # What GetFiles actually writes locally; $null means "the remote truth", so a
            # pull that drops or truncates a file can be expressed.
            [hashtable]$Deliver   = $null,
            # What PutFiles actually records remotely; $null means "whatever was sent".
            [hashtable]$Landed    = $null,
            [switch]  $FailGet,
            [switch]  $FailPut,
            [string[]]$Failures   = @()
        )

        $s = [PSCustomObject]@{
            Dirs = @{}; Deliver = $Deliver; Landed = $Landed
            FailGet = [bool]$FailGet; FailPut = [bool]$FailPut; Failures = @($Failures)
            Disposed = 0; Created = (New-Object System.Collections.ArrayList)
        }
        foreach ($k in $Dirs.Keys) { $s.Dirs[$k] = $Dirs[$k] }

        $s | Add-Member ScriptMethod Dispose { $this.Disposed++ }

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

        $s | Add-Member ScriptMethod GetFiles {
            param($remoteGlob, $localGlob)
            if ($this.FailGet) {
                return [PSCustomObject]@{
                    IsSuccess = $false
                    Failures  = @($this.Failures | ForEach-Object { [PSCustomObject]@{ Message = $_ } })
                }
            }
            $remote   = $remoteGlob -replace '/\*$', ''
            $localDir = Split-Path -Parent $localGlob
            if (-not (Test-Path -LiteralPath $localDir)) {
                New-Item -ItemType Directory -Path $localDir -Force | Out-Null
            }
            $src = $(if ($null -ne $this.Deliver) { $this.Deliver } else { $this.Dirs[$remote] })
            if ($null -ne $src) {
                foreach ($n in $src.Keys) {
                    [System.IO.File]::WriteAllBytes((Join-Path $localDir $n), (New-Object byte[] ([int]$src[$n])))
                }
            }
            return [PSCustomObject]@{ IsSuccess = $true; Failures = @() }
        }

        $s | Add-Member ScriptMethod PutFiles {
            param($localGlob, $remoteDir)
            if ($this.FailPut) {
                return [PSCustomObject]@{
                    IsSuccess = $false
                    Failures  = @($this.Failures | ForEach-Object { [PSCustomObject]@{ Message = $_ } })
                }
            }
            $dir = $remoteDir.TrimEnd('/')
            if (-not $this.Dirs.ContainsKey($dir)) { $this.Dirs[$dir] = @{} }
            if ($null -ne $this.Landed) {
                foreach ($n in $this.Landed.Keys) { $this.Dirs[$dir][$n] = [long]$this.Landed[$n] }
            }
            else {
                $srcDir = Split-Path -Parent $localGlob
                foreach ($f in (Get-ChildItem -LiteralPath $srcDir -File)) {
                    $this.Dirs[$dir][$f.Name] = [long]$f.Length
                }
            }
            return [PSCustomObject]@{ IsSuccess = $true; Failures = @() }
        }
        return $s
    }

    function New-PnLocalFiles {
        param([string]$Path, [hashtable]$Files)
        New-Item -ItemType Directory -Path $Path -Force | Out-Null
        foreach ($n in $Files.Keys) {
            [System.IO.File]::WriteAllBytes((Join-Path $Path $n), (New-Object byte[] ([int]$Files[$n])))
        }
    }

    # A WinSCP transfer whose OpenSession hands back the fake. DownloadSession makes
    # Assert-PnConnectionConfig short-circuit, so no keys or fingerprints are needed --
    # construction is pure checking and never touches the assembly.
    function New-PnFakeWinScpTransfer {
        param($Session)
        InModuleScope PnPipeline -Parameters @{ sess = $Session } {
            param($sess)
            $t = New-PnTransfer -Kind 'WinScp' -Config @{
                DownloadSession   = 'x'
                CompletedPath     = '/completed'
                MusicDownloadPath = '/music_download'
            }
            $t | Add-Member -NotePropertyName Fake -NotePropertyValue $sess -Force
            $t | Add-Member -MemberType ScriptMethod -Name OpenSession -Value { return $this.Fake } -Force
            return $t
        }
    }
}

Describe 'New-PnWinScpTransfer.PullAlbum names why it refused' {
    BeforeEach {
        $script:local = Join-Path $TestDrive ('wpull-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
    }

    It 'pulls two files and reports no refusal' {
        $s = New-PnFakeWinScpSession -Dirs @{ '/completed/Artist/Album' = @{ '01.flac' = 100; '02.flac' = 250 } }
        $t = New-PnFakeWinScpTransfer -Session $s
        $t.PullAlbum('Artist\Album', $script:local) | Should -BeTrue
        $t.LastRefusal | Should -Be ''
        $s.Disposed    | Should -Be 1 -Because 'the session is disposed in a finally'
    }

    It 'names the library failure when GetFiles fails' {
        $s = New-PnFakeWinScpSession -FailGet -Failures @('permission denied', 'connection reset')
        $t = New-PnFakeWinScpTransfer -Session $s
        $t.PullAlbum('Artist\Album', $script:local) | Should -BeFalse
        $t.LastRefusal | Should -Match 'GetFiles failed'
        $t.LastRefusal | Should -Match 'permission denied'
        $t.LastRefusal | Should -Match 'connection reset'
    }

    It 'still explains itself when the library reports no detail' {
        $s = New-PnFakeWinScpSession -FailGet -Failures @()
        $t = New-PnFakeWinScpTransfer -Session $s
        $t.PullAlbum('Artist\Album', $script:local) | Should -BeFalse
        $t.LastRefusal | Should -Match 'no detail reported'
    }

    It 'names the counts when the album arrives short' {
        $s = New-PnFakeWinScpSession `
                -Dirs    @{ '/completed/Artist/Album' = @{ '01.flac' = 100; '02.flac' = 250 } } `
                -Deliver @{ '01.flac' = 100 }
        $t = New-PnFakeWinScpTransfer -Session $s
        $t.PullAlbum('Artist\Album', $script:local) | Should -BeFalse
        $t.LastRefusal | Should -Match 'remote has 2 file\(s\), local has 1 after the pull'
    }

    It 'names the file that did not arrive' {
        $s = New-PnFakeWinScpSession `
                -Dirs    @{ '/completed/Artist/Album' = @{ '01.flac' = 100; '02.flac' = 250 } } `
                -Deliver @{ '01.flac' = 100; 'wrong.flac' = 250 }
        $t = New-PnFakeWinScpTransfer -Session $s
        $t.PullAlbum('Artist\Album', $script:local) | Should -BeFalse
        $t.LastRefusal | Should -Match "'02\.flac' did not arrive locally"
    }

    It 'names a TRUNCATED file and both sizes' {
        $s = New-PnFakeWinScpSession `
                -Dirs    @{ '/completed/Artist/Album' = @{ '01.flac' = 100; '02.flac' = 250 } } `
                -Deliver @{ '01.flac' = 100; '02.flac' = 9 }
        $t = New-PnFakeWinScpTransfer -Session $s
        $t.PullAlbum('Artist\Album', $script:local) | Should -BeFalse
        $t.LastRefusal | Should -Match "'02\.flac' is 9 byte\(s\) locally, 250 remotely"
    }

    It 'clears the previous refusal on a later success, so it never describes an older failure' {
        $bad = New-PnFakeWinScpSession -FailGet -Failures @('permission denied')
        $t   = New-PnFakeWinScpTransfer -Session $bad
        $t.PullAlbum('Artist\Album', $script:local) | Should -BeFalse
        $t.LastRefusal | Should -Not -Be ''

        $t.Fake = New-PnFakeWinScpSession -Dirs @{ '/completed/Artist/Album' = @{ '01.flac' = 5 } }
        $t.PullAlbum('Artist\Album', (Join-Path $TestDrive 'second')) | Should -BeTrue
        $t.LastRefusal | Should -Be '' -Because 'a stale reason beside a success is worse than none'
    }
}

Describe 'New-PnWinScpTransfer.PushAlbum names why it refused' {
    BeforeEach {
        $script:src = Join-Path $TestDrive ('wpush-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
        New-PnLocalFiles -Path $script:src -Files @{ '01_pn.mp3' = 100; '02_pn.mp3' = 250 }
    }

    It 'pushes two files and reports no refusal' {
        $s = New-PnFakeWinScpSession
        $t = New-PnFakeWinScpTransfer -Session $s
        $t.PushAlbum($script:src, 'Artist\Album') | Should -BeTrue
        $t.LastRefusal | Should -Be ''
        $s.Disposed    | Should -Be 1
    }

    It 'creates every missing ancestor, because WinSCP will not create parents' {
        $s = New-PnFakeWinScpSession
        $t = New-PnFakeWinScpTransfer -Session $s
        $t.PushAlbum($script:src, 'Artist\Album') | Should -BeTrue
        @($s.Created) | Should -Contain '/music_download/Artist'
        @($s.Created) | Should -Contain '/music_download/Artist/Album'
    }

    It 'names the library failure when PutFiles fails' {
        $s = New-PnFakeWinScpSession -FailPut -Failures @('quota exceeded')
        $t = New-PnFakeWinScpTransfer -Session $s
        $t.PushAlbum($script:src, 'Artist\Album') | Should -BeFalse
        $t.LastRefusal | Should -Match 'PutFiles failed'
        $t.LastRefusal | Should -Match 'quota exceeded'
    }

    It 'names the counts when the destination lists fewer files than were sent' {
        $s = New-PnFakeWinScpSession -Landed @{ '01_pn.mp3' = 100 }
        $t = New-PnFakeWinScpTransfer -Session $s
        $t.PushAlbum($script:src, 'Artist\Album') | Should -BeFalse
        $t.LastRefusal | Should -Match 'sent 2 file\(s\), the destination lists 1'
    }

    It 'names a file that is not at the destination' {
        $s = New-PnFakeWinScpSession -Landed @{ '01_pn.mp3' = 100; 'other.mp3' = 250 }
        $t = New-PnFakeWinScpTransfer -Session $s
        $t.PushAlbum($script:src, 'Artist\Album') | Should -BeFalse
        $t.LastRefusal | Should -Match "'02_pn\.mp3' is not at the destination after the push"
    }

    It 'names a file that landed TRUNCATED, and both sizes' {
        # The direction is mirrored from Pull: here the LOCAL file is the truth.
        $s = New-PnFakeWinScpSession -Landed @{ '01_pn.mp3' = 100; '02_pn.mp3' = 7 }
        $t = New-PnFakeWinScpTransfer -Session $s
        $t.PushAlbum($script:src, 'Artist\Album') | Should -BeFalse
        $t.LastRefusal | Should -Match "'02_pn\.mp3' is 250 byte\(s\) locally, 7 at the destination"
    }
}
