BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Bounded enumeration' {
    BeforeEach {
        # TestDrive lives for the whole Describe, so clear rather than just create.
        $script:completed = Join-Path $TestDrive 'completed'
        if (Test-Path $script:completed) { Remove-Item $script:completed -Recurse -Force }

        # -LiteralPath throughout: 'Album One [2019]' is a character class to the
        # wildcard matcher, and Set-Content -Path fails to bind on it.
        foreach ($rel in @('Artist A\Album One [2019]', 'Artist A\Album Two', 'Artist B\Only Album')) {
            $d = [IO.Path]::Combine($script:completed, $rel)
            New-Item -ItemType Directory -Path $d -Force | Out-Null
            Set-Content -LiteralPath ([IO.Path]::Combine($d, '01.flac'))   -Value 'audio' -NoNewline
            Set-Content -LiteralPath ([IO.Path]::Combine($d, 'cover.jpg')) -Value 'art'   -NoNewline
        }
        # A flat album: audio sits directly in the top-level entry.
        $flat = [IO.Path]::Combine($script:completed, 'Flat Single')
        New-Item -ItemType Directory -Path $flat -Force | Out-Null
        Set-Content -LiteralPath ([IO.Path]::Combine($flat, '01.flac')) -Value 'audio' -NoNewline

        $script:cfg = @{ LocalCompletedRoot = $script:completed }
    }

    It 'lists the top-level entries without descending into them' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); (New-PnTransfer -Config $c -Kind 'Local').ListUnitNames()
        }
        @($r) | Sort-Object | Should -Be @('Artist A', 'Artist B', 'Flat Single')
    }

    It 'returns only that entry''s albums, keyed relative to the completed root' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); (New-PnTransfer -Config $c -Kind 'Local').ListUnitAlbums('Artist A')
        }
        @($r).Count | Should -Be 2
        @($r.RelPath) | Sort-Object | Should -Be @('Artist A\Album One [2019]', 'Artist A\Album Two')
        $r[0].TrackCount | Should -Be 1      # cover.jpg is not a track
        $r[0].Bytes      | Should -BeGreaterThan 0
    }

    It 'treats a top-level entry that directly holds audio as its own album' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c); (New-PnTransfer -Config $c -Kind 'Local').ListUnitAlbums('Flat Single')
        }
        @($r).Count      | Should -Be 1
        $r[0].RelPath    | Should -Be 'Flat Single'
        $r[0].TrackCount | Should -Be 1
    }
}

Describe 'Both transfer seams expose bounded enumeration' {
    It 'the WinSCP transfer implements the same two methods as the Local one' {
        # Assemble drives whichever seam it is given; a method present on only one of
        # them means the mock tests pass and production throws on the first tick.
        $r = InModuleScope PnPipeline {
            $cfg = @{
                SshHost = 'h'; SshUser = 'u'; SshKeyPath = $PSCommandPath
                SshHostKeyFingerprint = 'ssh-ed25519 255 SHA256:x'
                CompletedPath = '/completed'; MusicDownloadPath = '/music_download'
            }
            $t = New-PnWinScpTransfer -Config $cfg
            @('ListUnitNames', 'ListUnitAlbums') | ForEach-Object {
                [bool]($t | Get-Member -Name $_ -MemberType ScriptMethod)
            }
        }
        @($r) | Should -Be @($true, $true)
    }
}

Describe 'Get-PnBoundedBatchUnit' {
    BeforeEach {
        $script:root = Join-Path $TestDrive 'bounded'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }
        New-Item -ItemType Directory -Path (Join-Path $script:root 'state') -Force | Out-Null

        $script:cfg = @{
            StateDir             = (Join-Path $script:root 'state')
            # Selection writes a `cooloff` line when it skips a cooling album (2.51.0).
            LogDir               = (Join-Path $script:root 'logs')
            BatchTargetTracks    = 500
            BatchMaxGB           = 60
            MaxTransientAttempts = 3
        }

        # A transfer that records which units it was actually asked to enumerate.
        # That record IS the feature: the point is not descending into the whole tree.
        $script:asked = New-Object System.Collections.ArrayList
        $data = [ordered]@{}
        foreach ($n in @('U1','U2','U3','U4','U5')) {
            $data[$n] = @([PSCustomObject]@{
                RelPath       = "$n\Album"
                TrackCount    = 200
                Bytes         = [long](1GB)
                LastWriteTime = (Get-Date).AddDays(-1)
            })
        }
        $script:spy = [PSCustomObject]@{ Data = $data; Asked = $script:asked; Began = 0; Ended = 0 }
        $script:spy | Add-Member -MemberType ScriptMethod -Name BeginSourceScan -Value { $this.Began++ }
        $script:spy | Add-Member -MemberType ScriptMethod -Name EndSourceScan   -Value { $this.Ended++ }
        $script:spy | Add-Member -MemberType ScriptMethod -Name ListUnitNames -Value {
            return @($this.Data.Keys)
        }
        $script:spy | Add-Member -MemberType ScriptMethod -Name ListUnitAlbums -Value {
            param([string]$Name)
            [void]$this.Asked.Add($Name)
            return @($this.Data[$Name])
        }
    }

    It 'stops enumerating once the track target cannot take another unit' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $script:spy } {
            param($c, $t); Get-PnBoundedBatchUnit -Config $c -Transfer $t
        }
        # 200 + 200 fits; the third would reach 600, so it is enumerated and rejected.
        @($r).Count   | Should -Be 2
        @($r.Name)    | Should -Be @('U1','U2')
        # U4 and U5 must never have been touched -- that is the whole optimisation.
        @($script:asked) | Should -Be @('U1','U2','U3')
    }

    It 'returns an oversized leading unit alone rather than splitting it' {
        $script:cfg.BatchTargetTracks = 50
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $script:spy } {
            param($c, $t); Get-PnBoundedBatchUnit -Config $c -Transfer $t
        }
        @($r).Count | Should -Be 1
        $r[0].Name  | Should -Be 'U1'
    }

    It 'stops on the byte ceiling even when the track target allows more' {
        $script:cfg.BatchTargetTracks = 5000
        $script:cfg.BatchMaxGB        = 2
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $script:spy } {
            param($c, $t); Get-PnBoundedBatchUnit -Config $c -Transfer $t
        }
        @($r).Count | Should -Be 2      # 2GB fits, 3GB does not
    }

    It 'opens one scan session for the whole enumeration' {
        # ListUnitAlbums used to open and dispose a session per call, and this loop calls
        # it once per top-level entry scanned. On the deployment link a directory round
        # trip is ~0.83s and an SSH handshake is several of those, so a batch that touched
        # 120 artists paid 120 handshakes before a single byte moved. Same reasoning, and
        # the same Begin/EndSourceScan pin, as the empty-directory sweep in Prune.ps1.
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $script:spy } {
            param($c, $t); Get-PnBoundedBatchUnit -Config $c -Transfer $t
        } | Out-Null
        $script:spy.Began | Should -Be 1
        $script:spy.Ended | Should -Be 1
    }

    It 'closes the scan session even when a listing throws' {
        $script:spy | Add-Member -MemberType ScriptMethod -Name ListUnitAlbums -Value {
            param([string]$Name); throw 'listing failed'
        } -Force
        { InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $script:spy } {
            param($c, $t); Get-PnBoundedBatchUnit -Config $c -Transfer $t
        } } | Should -Throw
        $script:spy.Ended | Should -Be 1
    }

    It 'skips a cooling unit and keeps going, rather than stopping' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            # Against the RELEASE the fixture actually holds (200 tracks, 1GB). A counter
            # with no release fingerprint belongs to no album, so it excludes nothing --
            # which is the point: `Artist\Album` is not unique over time. A give-up's
            # cool-off (2.51.0) is what excludes it, not a spent count.
            $rel = Get-PnAlbumRelease -TrackCount 200 -Bytes ([long]1GB)
            $null = Set-PnPullGiveUp -Config $c -Key 'U1\Album' -Release $rel
        }
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; t = $script:spy } {
            param($c, $t); Get-PnBoundedBatchUnit -Config $c -Transfer $t
        }
        @($r.Name)       | Should -Be @('U2','U3')
        @($script:asked) | Should -Be @('U1','U2','U3','U4')
    }
}
