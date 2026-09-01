<#
    An album is identified by its SOURCE and its path.

    RelPath alone stopped being a key the moment a batch could hold albums from two
    stacks: two sources delivering `Artist/Album` put two entries with that path in
    one manifest, and marking one shipped marked both -- so the second was never sent
    and never quarantined. It simply left the batch, which is the "failure converted
    into a plausible value" shape this whole design keeps warning about.

    Save-PnManifest is deliberately NOT touched. Its fixed property list is top-level
    only; Albums passes through as whole objects, so an album's Source survives a save
    as written. The round-trip test below pins that against a later change to it.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'An album carries the source it came from' {

    BeforeEach {
        $script:Cfg = @{ BatchesDir = (Join-Path $TestDrive ('b' + [guid]::NewGuid().ToString('n').Substring(0, 8))) }
    }

    It 'records the source on every album entry' {
        $m = InModuleScope PnPipeline {
            $units = @([PSCustomObject]@{ Albums = @(
                [PSCustomObject]@{ RelPath = 'Artist/Album'; TrackCount = 3; Bytes = 10; Source = 'stack1' }) })
            New-PnManifest -BatchId 'b1' -Units $units -Now (Get-Date)
        }
        @($m.Albums)[0].Source | Should -Be 'stack1'
    }

    It 'defaults the source when a unit album does not carry one' {
        # A unit built before this field existed -- the single-source world, whose one
        # source Task 1 names 'default'.
        $m = InModuleScope PnPipeline {
            $units = @([PSCustomObject]@{ Albums = @(
                [PSCustomObject]@{ RelPath = 'Artist/Album'; TrackCount = 3; Bytes = 10 }) })
            New-PnManifest -BatchId 'b5' -Units $units -Now (Get-Date)
        }
        @($m.Albums)[0].Source | Should -Be 'default'
    }

    It 'the source survives a save and reload' {
        # Guards the field against Save-PnManifest's top-level reshape. It survives
        # today because Albums passes through whole -- pinned so a later change to
        # that function cannot quietly drop it.
        $got = InModuleScope PnPipeline -Parameters @{ cfg = $script:Cfg } {
            param($cfg)
            $units = @([PSCustomObject]@{ Albums = @(
                [PSCustomObject]@{ RelPath = 'Artist/Album'; TrackCount = 3; Bytes = 10; Source = 'stack2' }) })
            $m = New-PnManifest -BatchId 'b2' -Units $units -Now (Get-Date)
            Save-PnManifest -Config $cfg -Manifest $m
            @((Get-PnManifest -Config $cfg -BatchId 'b2').Albums)[0].Source
        }
        $got | Should -Be 'stack2'
    }

    It 'marks exactly one album when two sources share a path' {
        # THE multi-source defect in this file.
        $statuses = InModuleScope PnPipeline -Parameters @{ cfg = $script:Cfg } {
            param($cfg)
            $units = @([PSCustomObject]@{ Albums = @(
                [PSCustomObject]@{ RelPath = 'Artist/Album'; TrackCount = 3; Bytes = 10; Source = 'stack1' },
                [PSCustomObject]@{ RelPath = 'Artist/Album'; TrackCount = 4; Bytes = 20; Source = 'stack2' }) })
            $m = New-PnManifest -BatchId 'b3' -Units $units -Now (Get-Date)
            Save-PnManifest -Config $cfg -Manifest $m
            Set-PnAlbumStatus -Config $cfg -Manifest $m -Source 'stack1' `
                              -RelPath 'Artist/Album' -Status 'shipped'
            $back = @((Get-PnManifest -Config $cfg -BatchId 'b3').Albums)
            @(
                @($back | Where-Object { $_.Source -eq 'stack1' })[0].Status,
                @($back | Where-Object { $_.Source -eq 'stack2' })[0].Status
            )
        }
        $statuses | Should -Be @('shipped', 'pending')
    }

    It 'still marks a single-source album when no source is given' {
        # Every existing caller passes no -Source. They must keep working.
        $got = InModuleScope PnPipeline -Parameters @{ cfg = $script:Cfg } {
            param($cfg)
            $units = @([PSCustomObject]@{ Albums = @(
                [PSCustomObject]@{ RelPath = 'Artist/Album'; TrackCount = 3; Bytes = 10; Source = 'default' }) })
            $m = New-PnManifest -BatchId 'b4' -Units $units -Now (Get-Date)
            Save-PnManifest -Config $cfg -Manifest $m
            Set-PnAlbumStatus -Config $cfg -Manifest $m -RelPath 'Artist/Album' -Status 'shipped'
            @((Get-PnManifest -Config $cfg -BatchId 'b4').Albums)[0].Status
        }
        $got | Should -Be 'shipped'
    }

    It 'an empty -Source falls back to matching by path alone' {
        # A caller that threads a Source through from a manifest written before the
        # field existed passes '' rather than omitting the parameter. That must mean
        # "no source to match on", not "match the album whose source is empty".
        $got = InModuleScope PnPipeline -Parameters @{ cfg = $script:Cfg } {
            param($cfg)
            $units = @([PSCustomObject]@{ Albums = @(
                [PSCustomObject]@{ RelPath = 'Artist/Album'; TrackCount = 3; Bytes = 10; Source = 'default' }) })
            $m = New-PnManifest -BatchId 'b6' -Units $units -Now (Get-Date)
            Save-PnManifest -Config $cfg -Manifest $m
            Set-PnAlbumStatus -Config $cfg -Manifest $m -Source '' -RelPath 'Artist/Album' -Status 'shipped'
            @((Get-PnManifest -Config $cfg -BatchId 'b6').Albums)[0].Status
        }
        $got | Should -Be 'shipped'
    }
}
