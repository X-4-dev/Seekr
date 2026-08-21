BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Get-PnAlbumDirectory' {
    BeforeEach {
        $script:root = Join-Path $TestDrive 'completed'
        $a = Join-Path $script:root 'Cosmic Gate\20 Years (2019)'
        New-Item -ItemType Directory -Path $a -Force | Out-Null
        'x' | Set-Content (Join-Path $a '01 - Track.flac')
        'x' | Set-Content (Join-Path $a 'cover.jpg')
        $b = Join-Path $script:root 'Some Single'
        New-Item -ItemType Directory -Path $b -Force | Out-Null
        'x' | Set-Content (Join-Path $b 'track.mp3')
        $c = Join-Path $script:root 'Artwork Only'
        New-Item -ItemType Directory -Path $c -Force | Out-Null
        'x' | Set-Content (Join-Path $c 'scan.png')
    }

    It 'finds both nested and flat albums' {
        $found = InModuleScope PnPipeline -Parameters @{ r = $script:root } {
            param($r); Get-PnAlbumDirectory -Root $r
        }
        $found.Count | Should -Be 2
        ($found -join ';') | Should -Match '20 Years'
        ($found -join ';') | Should -Match 'Some Single'
    }

    It 'ignores directories containing no audio' {
        $found = InModuleScope PnPipeline -Parameters @{ r = $script:root } {
            param($r); Get-PnAlbumDirectory -Root $r
        }
        ($found -join ';') | Should -Not -Match 'Artwork Only'
    }

    It 'does not treat the parent artist directory as an album' {
        $found = InModuleScope PnPipeline -Parameters @{ r = $script:root } {
            param($r); Get-PnAlbumDirectory -Root $r
        }
        ($found | Where-Object { $_ -like '*Cosmic Gate' }).Count | Should -Be 0
    }

    It 'returns an empty result for a missing root' {
        $found = InModuleScope PnPipeline -Parameters @{ r = (Join-Path $TestDrive 'nope') } {
            param($r); Get-PnAlbumDirectory -Root $r
        }
        @($found).Count | Should -Be 0
    }
}

Describe 'Get-PnAlbumContent' {
    It 'separates audio from non-audio and totals bytes' {
        $dir = Join-Path $TestDrive 'album'
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
        'aaaa' | Set-Content (Join-Path $dir '01.flac')
        'bbbb' | Set-Content (Join-Path $dir '02.FLAC')   # case-insensitive
        'cc'   | Set-Content (Join-Path $dir 'cover.jpg')

        $c = InModuleScope PnPipeline -Parameters @{ d = $dir } {
            param($d); Get-PnAlbumContent -Path $d
        }
        $c.AudioFiles.Count | Should -Be 2
        $c.OtherFiles.Count | Should -Be 1
        $c.TotalBytes       | Should -BeGreaterThan 0
    }
}

Describe 'Get-PnAlbumKey and Get-PnUnitName' {
    It 'returns the path relative to the root' {
        $k = InModuleScope PnPipeline {
            Get-PnAlbumKey -Root 'D:\pipe\2process' -Path 'D:\pipe\2process\Artist\Album'
        }
        $k | Should -Be 'Artist\Album'
    }

    It 'takes the packing unit from the first path component' {
        $r = InModuleScope PnPipeline {
            @(
                (Get-PnUnitName -AlbumKey 'Cosmic Gate\20 Years'),
                (Get-PnUnitName -AlbumKey 'Some Single')
            )
        }
        $r[0] | Should -Be 'Cosmic Gate'
        $r[1] | Should -Be 'Some Single'
    }
}

Describe 'Group-PnPackingUnit' {
    It 'groups albums by artist and totals their tracks and bytes' {
        $r = InModuleScope PnPipeline {
            Group-PnPackingUnit -Albums @(
                [PSCustomObject]@{ RelPath='Artist A\One'; TrackCount=10; Bytes=100; LastWriteTime=[datetime]'2026-01-02' },
                [PSCustomObject]@{ RelPath='Artist A\Two'; TrackCount=5;  Bytes=50;  LastWriteTime=[datetime]'2026-01-03' },
                [PSCustomObject]@{ RelPath='Artist B\One'; TrackCount=7;  Bytes=70;  LastWriteTime=[datetime]'2026-01-01' }
            )
        }
        @($r).Count | Should -Be 2
        # Sorted oldest-first, so Artist B leads on its 2026-01-01 album.
        $r[0].Name       | Should -Be 'Artist B'
        $r[1].Name       | Should -Be 'Artist A'
        $r[1].TrackCount | Should -Be 15
        $r[1].Bytes      | Should -Be 150
        $r[1].Albums.Count | Should -Be 2
    }

    It 'treats a flat album as its own unit' {
        $r = InModuleScope PnPipeline {
            Group-PnPackingUnit -Albums @(
                [PSCustomObject]@{ RelPath='Some Single'; TrackCount=1; Bytes=10; LastWriteTime=[datetime]'2026-01-01' }
            )
        }
        @($r).Count      | Should -Be 1
        $r[0].Name       | Should -Be 'Some Single'
        $r[0].TrackCount | Should -Be 1
    }

    It 'returns nothing for an empty input' {
        $r = InModuleScope PnPipeline { Group-PnPackingUnit -Albums @() }
        @($r).Count | Should -Be 0
    }
}
