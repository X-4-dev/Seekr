BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'New-PnBatchId' {
    It 'formats a sortable id from the clock' {
        $r = InModuleScope PnPipeline {
            New-PnBatchId -Now ([datetime]'2026-08-18T21:40:07')
        }
        $r | Should -Be '2026-08-18T2140'
    }
}

Describe 'Select-PnBatchUnit' {
    BeforeEach {
        $script:units = @(
            [PSCustomObject]@{ Name='A'; TrackCount=200; Bytes=[long](5GB);  Albums=@() },
            [PSCustomObject]@{ Name='B'; TrackCount=200; Bytes=[long](5GB);  Albums=@() },
            [PSCustomObject]@{ Name='C'; TrackCount=200; Bytes=[long](5GB);  Albums=@() }
        )
    }

    It 'takes whole units up to the track target' {
        $r = InModuleScope PnPipeline -Parameters @{ u = $script:units } {
            param($u); Select-PnBatchUnit -Units $u -TargetTracks 500 -MaxBytes ([long](100GB))
        }
        @($r).Count | Should -Be 2      # 400 fits, adding the third would reach 600
        $r[0].Name  | Should -Be 'A'
        $r[1].Name  | Should -Be 'B'
    }

    It 'stops on the byte ceiling even when the track target allows more' {
        $r = InModuleScope PnPipeline -Parameters @{ u = $script:units } {
            param($u); Select-PnBatchUnit -Units $u -TargetTracks 5000 -MaxBytes ([long](11GB))
        }
        @($r).Count | Should -Be 2      # 10GB fits, 15GB does not
    }

    It 'returns an oversized leading unit alone rather than splitting it' {
        $r = InModuleScope PnPipeline {
            Select-PnBatchUnit -Units @(
                [PSCustomObject]@{ Name='Huge'; TrackCount=900; Bytes=[long](5GB); Albums=@() },
                [PSCustomObject]@{ Name='Next'; TrackCount=10;  Bytes=[long](1GB); Albums=@() }
            ) -TargetTracks 500 -MaxBytes ([long](100GB))
        }
        @($r).Count | Should -Be 1
        $r[0].Name  | Should -Be 'Huge'
    }

    It 'returns nothing for an empty unit list' {
        $r = InModuleScope PnPipeline {
            Select-PnBatchUnit -Units @() -TargetTracks 500 -MaxBytes ([long](100GB))
        }
        @($r).Count | Should -Be 0
    }
}

Describe 'Test-PnQuietPeriodElapsed' {
    It 'is false while a unit is still arriving' {
        $r = InModuleScope PnPipeline {
            Test-PnQuietPeriodElapsed -QuietPeriodMinutes 20 `
                -Now ([datetime]'2026-01-01T12:00:00') `
                -Units @([PSCustomObject]@{ Name='A'; OldestWrite=[datetime]'2026-01-01T11:55:00' })
        }
        $r | Should -BeFalse
    }

    It 'is true once the newest unit is older than the quiet period' {
        $r = InModuleScope PnPipeline {
            Test-PnQuietPeriodElapsed -QuietPeriodMinutes 20 `
                -Now ([datetime]'2026-01-01T12:00:00') `
                -Units @(
                    [PSCustomObject]@{ Name='A'; OldestWrite=[datetime]'2026-01-01T10:00:00' },
                    [PSCustomObject]@{ Name='B'; OldestWrite=[datetime]'2026-01-01T11:30:00' }
                )
        }
        $r | Should -BeTrue
    }

    It 'is false when there are no units at all' {
        $r = InModuleScope PnPipeline {
            Test-PnQuietPeriodElapsed -Units @() -QuietPeriodMinutes 20 -Now ([datetime]'2026-01-01T12:00:00')
        }
        $r | Should -BeFalse
    }
}

Describe 'Manifest round-trip' {
    BeforeEach {
        # TestDrive is per-Describe: without clearing, the "every batch is done" test
        # still sees the live batch the test before it wrote.
        $script:cfg = @{ BatchesDir = (Join-Path $TestDrive 'batches') }
        if (Test-Path $script:cfg.BatchesDir) { Remove-Item $script:cfg.BatchesDir -Recurse -Force }
        New-Item -ItemType Directory -Path $script:cfg.BatchesDir -Force | Out-Null
    }

    It 'writes and reads a manifest with its albums intact' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $units = @(
                [PSCustomObject]@{ Name='Artist'; TrackCount=3; Bytes=30; Albums=@(
                    [PSCustomObject]@{ RelPath='Artist\One'; TrackCount=3; Bytes=30 }
                )}
            )
            $m = New-PnManifest -BatchId 'B1' -Units $units -Now ([datetime]'2026-01-01T00:00:00')
            Save-PnManifest -Config $c -Manifest $m
            Get-PnManifest -Config $c -BatchId 'B1'
        }
        $r.BatchId          | Should -Be 'B1'
        $r.Phase            | Should -Be 'assembled'
        @($r.Albums).Count  | Should -Be 1
        $r.Albums[0].RelPath | Should -Be 'Artist\One'
        $r.Albums[0].Status  | Should -Be 'pending'
    }

    It 'advances the phase on disk' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $m = New-PnManifest -BatchId 'B2' -Units @() -Now ([datetime]'2026-01-01T00:00:00')
            Save-PnManifest -Config $c -Manifest $m
            Set-PnManifestPhase -Config $c -Manifest $m -Phase 'pulled'
            (Get-PnManifest -Config $c -BatchId 'B2').Phase
        }
        $r | Should -Be 'pulled'
    }

    It 'records an album status on disk' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $units = @([PSCustomObject]@{ Name='A'; TrackCount=1; Bytes=1; Albums=@(
                [PSCustomObject]@{ RelPath='A\One'; TrackCount=1; Bytes=1 }
            )})
            $m = New-PnManifest -BatchId 'B3' -Units $units -Now ([datetime]'2026-01-01T00:00:00')
            Save-PnManifest -Config $c -Manifest $m
            Set-PnAlbumStatus -Config $c -Manifest $m -RelPath 'A\One' -Status 'quarantined'
            (Get-PnManifest -Config $c -BatchId 'B3').Albums[0].Status
        }
        $r | Should -Be 'quarantined'
    }

    It 'finds the active batch and ignores finished ones' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $done = New-PnManifest -BatchId 'B4' -Units @() -Now ([datetime]'2026-01-01T00:00:00')
            Save-PnManifest -Config $c -Manifest $done
            Set-PnManifestPhase -Config $c -Manifest $done -Phase 'done'

            $live = New-PnManifest -BatchId 'B5' -Units @() -Now ([datetime]'2026-01-02T00:00:00')
            Save-PnManifest -Config $c -Manifest $live

            (Get-PnActiveManifest -Config $c).BatchId
        }
        $r | Should -Be 'B5'
    }

    It 'returns null when every batch is done' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $m = New-PnManifest -BatchId 'B6' -Units @() -Now ([datetime]'2026-01-01T00:00:00')
            Save-PnManifest -Config $c -Manifest $m
            Set-PnManifestPhase -Config $c -Manifest $m -Phase 'done'
            Get-PnActiveManifest -Config $c
        }
        $r | Should -BeNullOrEmpty
    }

    It 'keeps a single-album manifest as an array after a JSON round-trip' {
        # ConvertFrom-Json unrolls a one-element array, which would make .Albums a bare
        # object and .Albums.Count report the property count instead of 1.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $units = @([PSCustomObject]@{ Name='Solo'; TrackCount=1; Bytes=1; Albums=@(
                [PSCustomObject]@{ RelPath='Solo\Only'; TrackCount=1; Bytes=1 }
            )})
            $m = New-PnManifest -BatchId 'B7' -Units $units -Now ([datetime]'2026-01-01T00:00:00')
            Save-PnManifest -Config $c -Manifest $m
            $back = Get-PnManifest -Config $c -BatchId 'B7'
            @($back.Albums).Count
        }
        $r | Should -Be 1
    }
}
