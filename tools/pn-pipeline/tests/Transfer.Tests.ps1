BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Local transfer implementation' {
    BeforeEach {
        $script:completed = Join-Path $TestDrive 'completed'
        $script:musicDl   = Join-Path $TestDrive 'music_download'
        $script:album     = Join-Path $script:completed 'Artist\Album'
        foreach ($d in @($script:completed, $script:musicDl)) {
            if (Test-Path $d) { Remove-Item $d -Recurse -Force }
        }
        New-Item -ItemType Directory -Path $script:album -Force | Out-Null
        New-Item -ItemType Directory -Path $script:musicDl -Force | Out-Null
        'audio' | Set-Content (Join-Path $script:album '01.flac') -NoNewline
        'art'   | Set-Content (Join-Path $script:album 'cover.jpg') -NoNewline

        $script:cfg = @{
            LocalCompletedRoot     = $script:completed
            LocalMusicDownloadRoot = $script:musicDl
        }
    }

    It 'lists albums with the track count and byte size Assemble needs' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); (New-PnTransfer -Config $c -Kind 'Local').ListAlbums()
        }
        @($r).Count       | Should -Be 1
        $r[0].RelPath     | Should -Be 'Artist\Album'
        $r[0].TrackCount  | Should -Be 1      # cover.jpg is not a track
        $r[0].Bytes       | Should -BeGreaterThan 0
    }

    It 'pulls an album and verifies it' {
        $dest = Join-Path $TestDrive '2process\Artist\Album'
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; d = $dest } {
            param($c, $d); (New-PnTransfer -Config $c -Kind 'Local').PullAlbum('Artist\Album', $d)
        }
        $r | Should -BeTrue
        (Get-ChildItem $dest -File).Count | Should -Be 2
    }

    It 'removes the remote album' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); (New-PnTransfer -Config $c -Kind 'Local').RemoveRemoteAlbum('Artist\Album')
        }
        $r | Should -BeTrue
        Test-Path $script:album | Should -BeFalse
    }

    It 'pushes an album preserving its relative path' {
        $src = Join-Path $TestDrive 'ship\Artist\Album'
        New-Item -ItemType Directory -Path $src -Force | Out-Null
        'out' | Set-Content (Join-Path $src '01_pn.mp3') -NoNewline

        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; s = $src } {
            param($c, $s); (New-PnTransfer -Config $c -Kind 'Local').PushAlbum($s, 'Artist\Album')
        }
        $r | Should -BeTrue
        Test-Path (Join-Path $script:musicDl 'Artist\Album\01_pn.mp3') | Should -BeTrue
    }

    It 'pulls an album whose name contains glob characters' {
        # '[2019]' and '[FLAC]' are everywhere in real album names; a wildcard-based
        # copy matches nothing for them and the album silently arrives empty.
        $odd = Join-Path $script:completed 'Artist\Album [2019] [FLAC]'
        New-Item -ItemType Directory -Path $odd -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $odd '01.flac') -Value 'audio' -NoNewline

        $dest = Join-Path $TestDrive 'staged-odd'
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; d = $dest } {
            param($c, $d)
            (New-PnTransfer -Config $c -Kind 'Local').PullAlbum('Artist\Album [2019] [FLAC]', $d)
        }
        $r | Should -BeTrue
        (Get-ChildItem $dest -File).Count | Should -Be 1
    }

    It 'reports failure when the source album does not exist' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); (New-PnTransfer -Config $c -Kind 'Local').PullAlbum('No\Such', (Join-Path $TestDrive 'x'))
        }
        $r | Should -BeFalse
    }
}

Describe 'WinSCP remote path mapping' {
    It 'turns a Windows relative path into a posix remote path' {
        $r = InModuleScope PnPipeline {
            $t = New-PnTransfer -Config @{
                DownloadSession   = 'x'
                CompletedPath     = '/completed'
                MusicDownloadPath = '/music_download'
            } -Kind 'WinScp'
            @(
                $t.ToRemote('/completed', 'Artist\Album'),
                $t.ToRemote('/music_download/', 'Some Single')
            )
        }
        $r[0] | Should -Be '/completed/Artist/Album'
        $r[1] | Should -Be '/music_download/Some Single'
    }

    It 'lists every ancestor directory a nested album needs' {
        # WinSCP CreateDirectory does not create parents, so a first album by a new
        # artist would fail to push unless each level is created in turn.
        $r = InModuleScope PnPipeline {
            $t = New-PnTransfer -Config @{
                DownloadSession   = 'x'
                CompletedPath     = '/completed'
                MusicDownloadPath = '/music_download'
            } -Kind 'WinScp'
            $t.RemoteAncestors('/music_download', 'Artist\Album')
        }
        @($r).Count | Should -Be 2
        $r[0] | Should -Be '/music_download/Artist'
        $r[1] | Should -Be '/music_download/Artist/Album'
    }
}
