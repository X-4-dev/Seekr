<#
    P0 from docs/superpowers/handoffs/2026-08-27-soularr-duplicate-album-path-handoff.md.

    The decisive test for H1 (mid-write collect) is whether the same album shipped in more
    than one batch, counted PER DAY, before and after 011e1a7 (2026-08-23) dropped the
    quiet period. LogRetentionDays is 30, so the "before" half of that window is being
    deleted a day at a time -- this measurement has to be runnable on the server, once,
    correctly, with its output saved.

    WHY CROSS-BATCH AND NOT JUST "APPEARS TWICE". An album listed twice inside ONE
    manifest would be an Assemble bug, not the collect race: H1 is about a SECOND batch
    picking up what beets was still writing when the FIRST one collected. Counting a
    within-batch repeat as a collision would inflate exactly the number the hypothesis
    turns on, so the two are counted separately.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

# Builds a batches dir on disk -- the real shape the pipeline leaves behind, so the
# measurement is exercised against manifests it actually has to parse.
#   Batches = @{ '2026-08-27T0725' = @('Artist\Album', ...) ; ... }
function New-PnFakeBatchesDir {
    param([hashtable]$Batches = @{})

    $root = Join-Path ([System.IO.Path]::GetTempPath()) ("pn-collision-" + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $root -Force | Out-Null
    foreach ($id in $Batches.Keys) {
        $dir = Join-Path $root $id
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
        $albums = @(foreach ($rel in @($Batches[$id])) {
            [PSCustomObject]@{ RelPath = $rel; TrackCount = 1; Bytes = 1000; Status = 'shipped' }
        })
        $manifest = [PSCustomObject]@{
            BatchId    = $id
            Phase      = 'complete'
            CreatedUtc = '2026-08-27T07:25:00.0000000Z'
            Albums     = @($albums)
        }
        ($manifest | ConvertTo-Json -Depth 6) |
            Set-Content -LiteralPath (Join-Path $dir 'manifest.json') -Encoding UTF8
    }
    return $root
}
}

Describe 'Measure-PnRelPathCollision' {

    It 'counts an album that shipped in two batches on the same day' {
        $root = New-PnFakeBatchesDir -Batches @{
            '2026-08-27T0725' = @('Alex M.O.R.P.H_\Phoenix Flying', 'Other\Album')
            '2026-08-27T0728' = @('Alex M.O.R.P.H_\Phoenix Flying')
        }
        try {
            $rows = @(InModuleScope PnPipeline -Parameters @{ Root = $root } {
                param($Root) Measure-PnRelPathCollision -BatchesDir $Root
            })
            $rows.Count | Should -Be 1
            $rows[0].Day            | Should -Be '2026-08-27'
            $rows[0].Batches        | Should -Be 2
            $rows[0].Albums         | Should -Be 3
            $rows[0].CollisionCount | Should -Be 1
            $rows[0].Collisions[0].RelPath  | Should -Be 'Alex M.O.R.P.H_\Phoenix Flying'
            @($rows[0].Collisions[0].BatchIds) | Should -Be @('2026-08-27T0725', '2026-08-27T0728')
        }
        finally { Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue }
    }

    It 'counts batches with second-resolution ids alongside the older minute ones' {
        $root = New-PnFakeBatchesDir -Batches @{
            '2026-08-27T0725'   = @('A\One')
            '2026-08-27T072531' = @('A\One')
        }
        try {
            $rows = @(InModuleScope PnPipeline -Parameters @{ Root = $root } {
                param($Root) Measure-PnRelPathCollision -BatchesDir $Root
            })
            $rows[0].Batches        | Should -Be 2
            $rows[0].CollisionCount | Should -Be 1
            @($rows[0].Collisions[0].BatchIds) | Should -Be @('2026-08-27T0725', '2026-08-27T072531')
        }
        finally { Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue }
    }

    It 'reports zero for a day whose albums are all distinct' {
        $root = New-PnFakeBatchesDir -Batches @{
            '2026-08-20T0100' = @('A\One', 'A\Two')
            '2026-08-20T0200' = @('B\Three')
        }
        try {
            $rows = @(InModuleScope PnPipeline -Parameters @{ Root = $root } {
                param($Root) Measure-PnRelPathCollision -BatchesDir $Root
            })
            $rows[0].CollisionCount | Should -Be 0
            $rows[0].Collisions     | Should -BeNullOrEmpty
        }
        finally { Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue }
    }

    It 'does not count a RelPath repeated inside a single batch as a cross-batch collision' {
        $root = New-PnFakeBatchesDir -Batches @{
            '2026-08-21T0300' = @('A\One', 'A\One')
        }
        try {
            $rows = @(InModuleScope PnPipeline -Parameters @{ Root = $root } {
                param($Root) Measure-PnRelPathCollision -BatchesDir $Root
            })
            $rows[0].CollisionCount    | Should -Be 0
            $rows[0].WithinBatchRepeat | Should -Be 1
        }
        finally { Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue }
    }

    It 'groups by the batch id, so one day of many batches is one row' {
        $root = New-PnFakeBatchesDir -Batches @{
            '2026-08-22T0100' = @('A\One')
            '2026-08-22T0200' = @('A\One')
            '2026-08-23T0100' = @('A\One')
        }
        try {
            $rows = @(InModuleScope PnPipeline -Parameters @{ Root = $root } {
                param($Root) Measure-PnRelPathCollision -BatchesDir $Root
            })
            @($rows.Day) | Should -Be @('2026-08-22', '2026-08-23')
            $rows[0].CollisionCount | Should -Be 1
            $rows[1].CollisionCount | Should -Be 0
        }
        finally { Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue }
    }

    It 'skips a batch directory that has no manifest, and reports it' {
        $root = New-PnFakeBatchesDir -Batches @{ '2026-08-24T0100' = @('A\One') }
        New-Item -ItemType Directory -Path (Join-Path $root '2026-08-24T0200') -Force | Out-Null
        try {
            $rows = @(InModuleScope PnPipeline -Parameters @{ Root = $root } {
                param($Root) Measure-PnRelPathCollision -BatchesDir $Root
            })
            $rows.Count            | Should -Be 1
            $rows[0].Batches       | Should -Be 1
            $rows[0].UnreadBatches | Should -Be 1
        }
        finally { Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue }
    }

    It 'skips a manifest that does not parse rather than throwing' {
        $root = New-PnFakeBatchesDir -Batches @{ '2026-08-25T0100' = @('A\One') }
        $bad = Join-Path $root '2026-08-25T0200'
        New-Item -ItemType Directory -Path $bad -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $bad 'manifest.json') -Value '{ this is not json' -Encoding UTF8
        try {
            $rows = @(InModuleScope PnPipeline -Parameters @{ Root = $root } {
                param($Root) Measure-PnRelPathCollision -BatchesDir $Root
            })
            $rows[0].Batches       | Should -Be 1
            $rows[0].UnreadBatches | Should -Be 1
        }
        finally { Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue }
    }

    It 'ignores a directory whose name is not a batch id' {
        $root = New-PnFakeBatchesDir -Batches @{ '2026-08-26T0100' = @('A\One') }
        New-Item -ItemType Directory -Path (Join-Path $root 'quarantine') -Force | Out-Null
        try {
            $rows = @(InModuleScope PnPipeline -Parameters @{ Root = $root } {
                param($Root) Measure-PnRelPathCollision -BatchesDir $Root
            })
            $rows.Count            | Should -Be 1
            $rows[0].UnreadBatches | Should -Be 0
        }
        finally { Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue }
    }
}
