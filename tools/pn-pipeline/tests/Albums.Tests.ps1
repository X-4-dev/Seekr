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

Describe 'Get-PnShortAlbumReason' {
    <#
        "expected N output(s), found M" never said WHICH track was at fault. MEASURED on
        the 2026-09-28 live drive: three albums were condemned over one bad track each,
        and nothing that survived them named the track.
    #>
    BeforeEach {
        $script:in  = Join-Path $TestDrive ('in'  + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $script:out = Join-Path $TestDrive ('out' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        New-Item -ItemType Directory -Path $script:in, $script:out -Force | Out-Null
    }

    It 'names the track with no output, pairing on name and ignoring the extension' {
        foreach ($f in '01 a.flac', '02 b.mp3', '03 c.mp3', 'cover.jpg') { 'x' | Set-Content (Join-Path $script:in $f) }
        foreach ($f in '01 a_pn.mp3', '03 C_pn.mp3') { 'x' | Set-Content (Join-Path $script:out $f) }
        $r = InModuleScope PnPipeline -Parameters @{ i = $script:in; o = $script:out } {
            param($i, $o)
            Get-PnShortAlbumReason -Expected 3 -Outputs @(Get-ChildItem -LiteralPath $o -File) -InputDir $i
        }
        $r | Should -Be "expected 3 output(s), found 2; no output for '02 b.mp3'"
    }

    It 'sorts and caps the names so a repeated failure reads byte-identically' {
        foreach ($n in 7, 3, 1, 6, 2, 5, 4) { 'x' | Set-Content (Join-Path $script:in "0$n.mp3") }
        $r = InModuleScope PnPipeline -Parameters @{ i = $script:in } {
            param($i)
            Get-PnShortAlbumReason -Expected 7 -Outputs @() -InputDir $i -MaxNames 5
        }
        $r | Should -Be "expected 7 output(s), found 0; no output for '01.mp3', '02.mp3', '03.mp3', '04.mp3', '05.mp3' and 2 more"
    }

    It 'falls back to the count alone when the input half is gone' {
        $r = InModuleScope PnPipeline -Parameters @{ i = (Join-Path $TestDrive 'nope') } {
            param($i)
            Get-PnShortAlbumReason -Expected 2 -Outputs @() -InputDir $i
        }
        $r | Should -Be 'expected 2 output(s), found 0'
    }
}

Describe 'Get-PnOrphanedAlbumList' {
    It 'lists every directory holding a file, sorted and capped, and nothing for an empty tree' {
        $root = Join-Path $TestDrive ('orph' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        foreach ($rel in 'B\Two', 'A\One', 'C\Three', '_src_s1\D\Four') {
            New-Item -ItemType Directory -Path (Join-Path $root $rel) -Force | Out-Null
            'x' | Set-Content (Join-Path $root "$rel\01_pn.mp3")
        }
        'x' | Set-Content (Join-Path $root 'stray_pn.mp3')
        New-Item -ItemType Directory -Path (Join-Path $root 'Empty\Dir') -Force | Out-Null
        $empty = Join-Path $TestDrive ('none' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        New-Item -ItemType Directory -Path $empty -Force | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ r = $root; e = $empty } {
            param($r, $e)
            [PSCustomObject]@{
                All   = Get-PnOrphanedAlbumList -Path $r
                Cap   = Get-PnOrphanedAlbumList -Path $r -MaxNames 2
                Empty = Get-PnOrphanedAlbumList -Path $e
            }
        }
        $r.All   | Should -Be "'.', 'A\One', 'B\Two', 'C\Three', '_src_s1\D\Four'"
        $r.Cap   | Should -Be "'.', 'A\One' and 3 more"
        $r.Empty | Should -Be ''
    }
}
