BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Batch transfer methods' {
    BeforeEach {
        $script:completed = Join-Path $TestDrive 'completed'
        $script:musicDl   = Join-Path $TestDrive 'music_download'
        $script:stage     = Join-Path $TestDrive 'stage'
        foreach ($d in @($script:completed, $script:musicDl, $script:stage)) {
            if (Test-Path $d) { Remove-Item $d -Recurse -Force }
            New-Item -ItemType Directory -Path $d -Force | Out-Null
        }
        foreach ($rel in @('Artist A\Album One [2019]', 'Artist A\Album Two', 'Artist B\Solo')) {
            $d = [IO.Path]::Combine($script:completed, $rel)
            New-Item -ItemType Directory -Path $d -Force | Out-Null
            Set-Content -LiteralPath ([IO.Path]::Combine($d, '01.flac')) -Value 'audio' -NoNewline
        }
        $script:cfg = @{
            LocalCompletedRoot     = $script:completed
            LocalMusicDownloadRoot = $script:musicDl
            TransferWorkers        = 8
        }
    }

    It 'PullAlbums returns one result per requested album' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; s = $script:stage } {
            param($c, $s)
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $t.PullAlbums(@(
                [PSCustomObject]@{ RelPath = 'Artist A\Album One [2019]'; LocalDir = [IO.Path]::Combine($s, 'Artist A\Album One [2019]') },
                [PSCustomObject]@{ RelPath = 'Artist B\Solo';             LocalDir = [IO.Path]::Combine($s, 'Artist B\Solo') }
            ))
        }
        @($r).Count | Should -Be 2
        @($r | Where-Object { $_.Success }).Count | Should -Be 2
        @($r.RelPath) | Sort-Object | Should -Be @('Artist A\Album One [2019]', 'Artist B\Solo')
        Test-Path -LiteralPath ([IO.Path]::Combine($script:stage, 'Artist B\Solo\01.flac')) | Should -BeTrue
    }

    It 'PullAlbums reports failure per album without losing the others' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; s = $script:stage } {
            param($c, $s)
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $t.PullAlbums(@(
                [PSCustomObject]@{ RelPath = 'Artist B\Solo';   LocalDir = [IO.Path]::Combine($s, 'Artist B\Solo') },
                [PSCustomObject]@{ RelPath = 'Nope\Not There';  LocalDir = [IO.Path]::Combine($s, 'Nope\Not There') }
            ))
        }
        @($r).Count | Should -Be 2
        (@($r) | Where-Object { $_.RelPath -eq 'Artist B\Solo' }).Success  | Should -BeTrue
        (@($r) | Where-Object { $_.RelPath -eq 'Nope\Not There' }).Success | Should -BeFalse
    }

    It 'PushAlbums ships two albums of one artist into the same artist directory' {
        # The concurrency hazard: two workers pushing siblings both find the artist
        # directory missing and both try to create it.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; s = $script:completed } {
            param($c, $s)
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $t.PushAlbums(@(
                [PSCustomObject]@{ RelPath = 'Artist A\Album One [2019]'; LocalDir = [IO.Path]::Combine($s, 'Artist A\Album One [2019]') },
                [PSCustomObject]@{ RelPath = 'Artist A\Album Two';        LocalDir = [IO.Path]::Combine($s, 'Artist A\Album Two') }
            ))
        }
        @($r | Where-Object { $_.Success }).Count | Should -Be 2
        Test-Path -LiteralPath ([IO.Path]::Combine($script:musicDl, 'Artist A\Album One [2019]\01.flac')) | Should -BeTrue
        Test-Path -LiteralPath ([IO.Path]::Combine($script:musicDl, 'Artist A\Album Two\01.flac'))        | Should -BeTrue
    }
}
