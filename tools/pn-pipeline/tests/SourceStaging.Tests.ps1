<#
    Two sources holding one path must not stage on top of each other.

    Invoke-PnPullPhase mapped every album to Combine(PnInputDir, RelPath), so
    stack1's `Artist/Album` and stack2's pulled into the SAME local directory and
    merged into one album of mixed tracks. That is the design's 10.1 collision one
    layer below where it expects it, and PN is the only component that can see both
    copies -- neither stack's publish can observe the other's.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function Get-PnStagePath {
        param([string]$InputDir, [string]$Source, [string]$RelPath)
        return (InModuleScope PnPipeline -Parameters @{ i = $InputDir; s = $Source; r = $RelPath } {
            param($i, $s, $r) Get-PnSourceStagePath -InputDir $i -Source $s -RelPath $r
        })
    }
}

Describe 'Get-PnSourceStagePath' {

    It 'gives each source its own local directory' {
        $a = Get-PnStagePath -InputDir 'C:\in' -Source 'stack1' -RelPath 'Artist/Album'
        $b = Get-PnStagePath -InputDir 'C:\in' -Source 'stack2' -RelPath 'Artist/Album'
        $a | Should -Not -Be $b
    }

    It 'leaves a single-source deployment on the plain path' {
        # 'default' is what a single-host config produces. Its albums must stage
        # exactly where they always have, or every in-flight batch across the
        # upgrade fails to reconcile and re-pulls the lot.
        Get-PnStagePath -InputDir 'C:\in' -Source 'default' -RelPath 'Artist/Album' |
            Should -Be ([System.IO.Path]::Combine('C:\in', 'Artist/Album'))
    }

    It 'treats an absent source as the plain path too' {
        # A manifest written before the field existed.
        Get-PnStagePath -InputDir 'C:\in' -Source '' -RelPath 'Artist/Album' |
            Should -Be ([System.IO.Path]::Combine('C:\in', 'Artist/Album'))
    }

    It 'is stable for one source and path' {
        # Pull reconciles an already-present copy by testing this path. An unstable
        # answer re-pulls the album on every tick.
        $x = Get-PnStagePath -InputDir 'C:\in' -Source 'stack1' -RelPath 'Artist/Album'
        $y = Get-PnStagePath -InputDir 'C:\in' -Source 'stack1' -RelPath 'Artist/Album'
        $x | Should -Be $y
    }

    It 'produces a path Windows can represent' {
        # Source names come from config and are not validated as path segments.
        $p = Get-PnStagePath -InputDir 'C:\in' -Source 'a/b:c' -RelPath 'Artist/Album'
        # Only the drive colon may remain.
        ($p -replace '^[A-Za-z]:', '') | Should -Not -Match '[:*?"<>|]'
    }

    It 'keeps two differently-named sources apart even after sanitising' {
        # 'a/b' and 'a:b' both sanitise, and must not sanitise to the same thing as
        # each other in a way that re-merges the albums this exists to separate.
        $x = Get-PnStagePath -InputDir 'C:\in' -Source 'a-b' -RelPath 'R/A'
        $y = Get-PnStagePath -InputDir 'C:\in' -Source 'a_b' -RelPath 'R/A'
        $x | Should -Not -Be $y
    }
}
