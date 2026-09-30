<#
    When each source was first found down in a batch (spec B). In the MANIFEST, so a
    watcher restart continues the outage budget instead of starting it again.
#>
BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'SourceDown helpers' {
    It 'keep the earliest time, update the reason, and clear per source' {
        $r = InModuleScope PnPipeline {
            $m = New-PnManifest -BatchId 'B1' -Units @() -Now (Get-Date)
            $t0 = [datetime]'2026-09-30T10:00:00Z'
            $null = Set-PnSourceDown -Manifest $m -Source 'ovf-a' -Why 'first' -Now $t0
            $null = Set-PnSourceDown -Manifest $m -Source 'ovf-a' -Why 'second' -Now $t0.AddMinutes(20)
            $null = Set-PnSourceDown -Manifest $m -Source 'ovf-b' -Why 'b' -Now $t0
            [PSCustomObject]@{
                Since   = Get-PnSourceDownSince -Manifest $m -Source 'ovf-a'
                Why     = @($m.SourceDown | Where-Object Source -eq 'ovf-a')[0].Why
                Cleared = Clear-PnSourceDown -Manifest $m -Source 'ovf-a'
                Again   = Clear-PnSourceDown -Manifest $m -Source 'ovf-a'
                Left    = @($m.SourceDown).Count
                None    = Get-PnSourceDownSince -Manifest $m -Source 'ovf-a'
            }
        }
        $r.Since | Should -Be ([datetime]'2026-09-30T10:00:00Z').ToUniversalTime()
        $r.Why | Should -Be 'second'
        $r.Cleared | Should -BeTrue
        $r.Again | Should -BeFalse
        $r.Left | Should -Be 1
        $r.None | Should -BeNullOrEmpty
    }

    It 'work on a manifest read back from a version that had no SourceDown' {
        $since = InModuleScope PnPipeline {
            $m = [PSCustomObject]@{ BatchId = 'OLD'; Phase = 'assembled'; Albums = @() }
            $null = Set-PnSourceDown -Manifest $m -Source 's' -Why 'w' -Now ([datetime]'2026-09-30T10:00:00Z')
            Get-PnSourceDownSince -Manifest $m -Source 's'
        }
        $since | Should -Not -BeNullOrEmpty
    }

    It 'never trust an unreadable time: it reads as unknown, and a new outage is dated now (Review Focus 4)' {
        $r = InModuleScope PnPipeline {
            $m = New-PnManifest -BatchId 'B1' -Units @() -Now (Get-Date)
            $m.SourceDown = @([PSCustomObject]@{ Source = 's'; SinceUtc = 'not a time'; Why = 'x' })
            $before = Get-PnSourceDownSince -Manifest $m -Source 's'
            $now = [datetime]'2026-09-30T11:00:00Z'
            $null = Set-PnSourceDown -Manifest $m -Source 's' -Why 'y' -Now $now
            [PSCustomObject]@{ Before = $before; After = (Get-PnSourceDownSince -Manifest $m -Source 's') }
        }
        $r.Before | Should -BeNullOrEmpty
        $r.After | Should -Be ([datetime]'2026-09-30T11:00:00Z').ToUniversalTime()
    }

    It 'read a time that PowerShell 7''s ConvertFrom-Json already parsed into a [datetime]' {
        # PS7 hands back an 'o' string as a [datetime] (Kind Utc); [string] on it would drop
        # the Z, and the reader would take it as local time.
        $r = InModuleScope PnPipeline {
            $m = New-PnManifest -BatchId 'B1' -Units @() -Now (Get-Date)
            $utc = [datetime]::SpecifyKind([datetime]'2026-09-30 10:00:00', [DateTimeKind]::Utc)
            $m.SourceDown = @([PSCustomObject]@{ Source = 's'; SinceUtc = $utc; Why = 'x' })
            $e = Set-PnSourceDown -Manifest $m -Source 's' -Why 'y' -Now ([datetime]'2026-09-30T12:00:00Z')
            [PSCustomObject]@{ Since = (Get-PnSourceDownSince -Manifest $m -Source 's'); Stored = $e.SinceUtc }
        }
        $r.Since | Should -Be ([datetime]'2026-09-30T10:00:00Z').ToUniversalTime()
        $r.Stored | Should -Match '^2026-09-30T10:00:00(\.0+)?Z$' -Because 're-formatted as ISO-8601 UTC, never stringified'
    }
}

Describe 'SourceDown survives a restart (Review Focus 2)' {
    It 'round-trips through Save-PnManifest and Get-PnManifest' {
        $r = InModuleScope PnPipeline -Parameters @{ root = (Join-Path $TestDrive 'rt') } {
            param($root)
            $c = @{ BatchesDir = (Join-Path $root 'batches') }
            $m = New-PnManifest -BatchId 'B1' -Units @() -Now (Get-Date)
            $null = Set-PnSourceDown -Manifest $m -Source 'ovf-a' -Why 'touch unanswered' -Now ([datetime]'2026-09-30T10:00:00Z')
            Save-PnManifest -Config $c -Manifest $m
            $back = Get-PnManifest -Config $c -BatchId 'B1'
            [PSCustomObject]@{ Since = (Get-PnSourceDownSince -Manifest $back -Source 'ovf-a'); Count = @($back.SourceDown).Count }
        }
        $r.Count | Should -Be 1
        $r.Since | Should -Be ([datetime]'2026-09-30T10:00:00Z').ToUniversalTime()
    }

    It 'reads an older manifest with no SourceDown as an empty list' {
        $n = InModuleScope PnPipeline -Parameters @{ root = (Join-Path $TestDrive 'old') } {
            param($root)
            $c = @{ BatchesDir = (Join-Path $root 'batches') }
            New-Item -ItemType Directory -Path (Join-Path $c.BatchesDir 'B0') -Force | Out-Null
            '{ "BatchId": "B0", "Phase": "assembled", "Albums": [] }' |
                Set-Content -LiteralPath (Join-Path $c.BatchesDir 'B0\manifest.json') -Encoding UTF8
            @((Get-PnManifest -Config $c -BatchId 'B0').SourceDown).Count
        }
        $n | Should -Be 0
    }
}
