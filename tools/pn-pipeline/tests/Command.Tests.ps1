BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Invoke-PnCommand' {
    BeforeEach {
        $script:root    = Join-Path $TestDrive 'pipe'
        $script:cfgPath = Join-Path $TestDrive 'cfg.psd1'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }
        @"
@{
    Root              = '$script:root'
    DownloadSession   = 'x'
    CompletedPath     = '/completed'
    MusicDownloadPath = '/music_download'
    PnExePath         = 'C:\nope.exe'
    PnInputDir        = '$(Join-Path $script:root '2process')'
    PnOutputDir       = '$(Join-Path $script:root 'processed')'
    NtfyUrl           = 'http://127.0.0.1:9/x'
}
"@ | Set-Content -Path $script:cfgPath -Encoding UTF8
    }

    It 'enables and disables the pipeline' {
        Invoke-PnCommand -ConfigPath $script:cfgPath -Command 'enable'
        (Invoke-PnCommand -ConfigPath $script:cfgPath -Command 'status').Enabled | Should -BeTrue
        Invoke-PnCommand -ConfigPath $script:cfgPath -Command 'disable'
        (Invoke-PnCommand -ConfigPath $script:cfgPath -Command 'status').Enabled | Should -BeFalse
    }

    It 'reports no active batch on a clean install' {
        $s = Invoke-PnCommand -ConfigPath $script:cfgPath -Command 'status'
        $s.BatchId | Should -BeNullOrEmpty
        $s.Albums  | Should -Be 0
    }

    It 'reports the active batch and its phase' {
        Invoke-PnCommand -ConfigPath $script:cfgPath -Command 'status' | Out-Null
        InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            $c = Get-PnConfig -Path $p
            $units = @([PSCustomObject]@{ Name='A'; TrackCount=2; Bytes=20; Albums=@(
                [PSCustomObject]@{ RelPath='A\One'; TrackCount=2; Bytes=20 }
            )})
            $m = New-PnManifest -BatchId 'B9' -Units $units -Now (Get-Date)
            Save-PnManifest -Config $c -Manifest $m
            Set-PnManifestPhase -Config $c -Manifest $m -Phase 'staged'
        }
        $s = Invoke-PnCommand -ConfigPath $script:cfgPath -Command 'status'
        $s.BatchId | Should -Be 'B9'
        $s.Phase   | Should -Be 'staged'
        $s.Albums  | Should -Be 1
        $s.Tracks  | Should -Be 2
    }

    It 'restores a quarantined album that has a saved input copy' {
        Invoke-PnCommand -ConfigPath $script:cfgPath -Command 'status' | Out-Null
        $saved = Join-Path $script:root 'failed\B1\Artist\Album\input'
        New-Item -ItemType Directory -Path $saved -Force | Out-Null
        'a' | Set-Content (Join-Path $saved '01.flac') -NoNewline

        Invoke-PnCommand -ConfigPath $script:cfgPath -Command 'retry' -Album 'Artist\Album'

        Test-Path (Join-Path $script:root '2process\Artist\Album\01.flac') | Should -BeTrue
    }

    It 'restores a quarantined album whose name contains glob characters' {
        Invoke-PnCommand -ConfigPath $script:cfgPath -Command 'status' | Out-Null
        $saved = Join-Path $script:root 'failed\B1\Artist\Album [2019]\input'
        New-Item -ItemType Directory -Path $saved -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $saved '01.flac') -Value 'a' -NoNewline

        Invoke-PnCommand -ConfigPath $script:cfgPath -Command 'retry' -Album 'Artist\Album [2019]'

        Test-Path -LiteralPath (Join-Path $script:root '2process\Artist\Album [2019]\01.flac') |
            Should -BeTrue
    }

    It 'clears the counter for an album quarantined by record' {
        Invoke-PnCommand -ConfigPath $script:cfgPath -Command 'status' | Out-Null
        InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            $c = Get-PnConfig -Path $p
            1..5 | ForEach-Object { Add-PnAttempt -Config $c -Key 'Gone\Album' -Phase 'pull' | Out-Null }
        }
        Invoke-PnCommand -ConfigPath $script:cfgPath -Command 'retry' -Album 'Gone\Album'
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            Get-PnAttempt -Config (Get-PnConfig -Path $p) -Key 'Gone\Album' -Phase 'pull'
        }
        $r | Should -Be 0
    }

    It 'clears every stack''s pull counter for the album, and no other album''s' {
        Invoke-PnCommand -ConfigPath $script:cfgPath -Command 'status' | Out-Null
        InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            $c = Get-PnConfig -Path $p
            foreach ($s in 'downloader1', 'downloader2') {
                1..5 | ForEach-Object { Add-PnAttempt -Config $c -Key (Get-PnPullAttemptKey -Source $s -RelPath 'Gone\Album') -Phase 'pull' | Out-Null }
            }
            Add-PnAttempt -Config $c -Key (Get-PnPullAttemptKey -Source 'downloader1' -RelPath 'Other\Album') -Phase 'pull' | Out-Null
        }
        Invoke-PnCommand -ConfigPath $script:cfgPath -Command 'retry' -Album 'Gone\Album'
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            $c = Get-PnConfig -Path $p
            @((Get-PnAttempt -Config $c -Key (Get-PnPullAttemptKey -Source 'downloader1' -RelPath 'Gone\Album') -Phase 'pull'),
              (Get-PnAttempt -Config $c -Key (Get-PnPullAttemptKey -Source 'downloader2' -RelPath 'Gone\Album') -Phase 'pull'),
              (Get-PnAttempt -Config $c -Key (Get-PnPullAttemptKey -Source 'downloader1' -RelPath 'Other\Album') -Phase 'pull'))
        }
        @($r) | Should -Be @(0, 0, 1)
    }

    It 'clears the QUARANTINE counter too, so the retry source will offer the album again' {
        <#
            The two counters live in different files by design -- Pull clears an album's
            counter by its bare RelPath on every successful pull, and a retried album
            always pulls, so the quarantine budget has to be keyed apart from it.

            The cost of that is this: `retry -Album` cleared only the one it knew about.
            On an album that had spent its budget it would restore the bytes, print
            "Restored ... for the next batch", and the retry source would go on refusing
            it -- with the next Housekeep deleting what had just been restored.
        #>
        Invoke-PnCommand -ConfigPath $script:cfgPath -Command 'status' | Out-Null
        InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            $c = Get-PnConfig -Path $p
            $rel = Get-PnAlbumRelease -TrackCount 1 -Bytes 10
            1..2 | ForEach-Object {
                Add-PnAttempt -Config $c -Key (Get-PnQuarantineAttemptKey -RelPath 'Spent\Album') `
                              -Phase 'quarantine' -Release $rel | Out-Null }
        }
        Invoke-PnCommand -ConfigPath $script:cfgPath -Command 'retry' -Album 'Spent\Album'
        $r = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            $c = Get-PnConfig -Path $p
            Get-PnAttempt -Config $c -Key (Get-PnQuarantineAttemptKey -RelPath 'Spent\Album') `
                          -Phase 'quarantine' -Release (Get-PnAlbumRelease -TrackCount 1 -Bytes 10)
        }
        $r | Should -Be 0
    }

    It 'requires an album for retry' {
        { Invoke-PnCommand -ConfigPath $script:cfgPath -Command 'retry' } | Should -Throw '*Album*'
    }

    It 'clears a drain request when the pipeline is enabled again' {
        Invoke-PnCommand -ConfigPath $script:cfgPath -Command 'drain'
        (Invoke-PnCommand -ConfigPath $script:cfgPath -Command 'status').Draining | Should -BeTrue
        Invoke-PnCommand -ConfigPath $script:cfgPath -Command 'enable'
        (Invoke-PnCommand -ConfigPath $script:cfgPath -Command 'status').Draining | Should -BeFalse
    }
}
