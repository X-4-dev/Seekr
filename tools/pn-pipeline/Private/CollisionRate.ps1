# Counts, per day, the albums that shipped in more than one batch.
#
# This is the discriminator for H1 in
# docs/superpowers/handoffs/2026-08-27-soularr-duplicate-album-path-handoff.md: if the
# rate is ~0 before 011e1a7 (2026-08-23, which dropped the quiet period) and non-zero
# after, the pipeline is collecting albums beets has not finished writing. Compare the
# two halves of the retained window -- LogRetentionDays prunes the "before" half a day at
# a time, so this is measured once and its OUTPUT saved, not left to be re-derived.
#
# Read-only: it opens manifests and nothing else.

function Measure-PnRelPathCollision {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$BatchesDir
    )

    if (-not (Test-Path -LiteralPath $BatchesDir)) {
        throw "Batches directory not found: $BatchesDir"
    }

    # New-PnBatchId is 'yyyy-MM-ddTHHmmss' ('yyyy-MM-ddTHHmm' before 2.48.0; both are kept
    # in batches/). Anything else under batches/ (quarantine dirs, an operator's scratch
    # copy) is not a batch and must not be counted as an unreadable one -- that number is a
    # data-quality signal and a false entry devalues it.
    $batchIdPattern = '^\d{4}-\d{2}-\d{2}T\d{4}(\d{2})?$'

    $days = @{}
    function Get-Day([string]$day) {
        if (-not $days.ContainsKey($day)) {
            $days[$day] = [PSCustomObject]@{
                Day               = $day
                Batches           = 0
                UnreadBatches     = 0
                Albums            = 0
                DistinctRelPaths  = 0
                WithinBatchRepeat = 0
                CollisionCount    = 0
                Collisions        = @()
                # RelPath -> list of batch ids that shipped it. Dropped before returning.
                Index             = @{}
            }
        }
        return $days[$day]
    }

    foreach ($dir in @(Get-ChildItem -LiteralPath $BatchesDir -Directory -ErrorAction SilentlyContinue |
                       Sort-Object Name)) {
        if ($dir.Name -notmatch $batchIdPattern) { continue }
        $row = Get-Day $dir.Name.Substring(0, 10)

        $manifestPath = Join-Path $dir.FullName 'manifest.json'
        if (-not (Test-Path -LiteralPath $manifestPath)) {
            $row.UnreadBatches++
            continue
        }
        try {
            $manifest = Get-Content -LiteralPath $manifestPath -Raw -ErrorAction Stop |
                        ConvertFrom-Json -ErrorAction Stop
        }
        catch {
            # A truncated or half-written manifest is expected at the tail of the window;
            # it must not take the whole measurement down with it.
            $row.UnreadBatches++
            continue
        }

        $row.Batches++
        # ConvertTo-Json emits a bare object for a single-element array, so a one-album
        # manifest does not arrive as a list. @() makes both shapes indexable.
        $seenHere = @{}
        foreach ($album in @($manifest.Albums)) {
            $rel = [string]$album.RelPath
            if ([string]::IsNullOrWhiteSpace($rel)) { continue }
            $row.Albums++

            if ($seenHere.ContainsKey($rel)) {
                # Same album twice in ONE manifest: an Assemble problem, not the collect
                # race. Counted separately so it cannot inflate the H1 number.
                if ($seenHere[$rel] -eq 1) { $row.WithinBatchRepeat++ }
                $seenHere[$rel]++
                continue
            }
            $seenHere[$rel] = 1

            if (-not $row.Index.ContainsKey($rel)) {
                $row.Index[$rel] = New-Object System.Collections.ArrayList
            }
            [void]$row.Index[$rel].Add($dir.Name)
        }
    }

    $out = New-Object System.Collections.ArrayList
    foreach ($day in @($days.Keys | Sort-Object)) {
        $row = $days[$day]
        $collisions = New-Object System.Collections.ArrayList
        foreach ($rel in @($row.Index.Keys | Sort-Object)) {
            $ids = @($row.Index[$rel])
            if ($ids.Count -lt 2) { continue }
            [void]$collisions.Add([PSCustomObject]@{
                RelPath  = $rel
                Count    = $ids.Count
                BatchIds = @($ids | Sort-Object)
            })
        }
        $row.DistinctRelPaths = $row.Index.Keys.Count
        $row.Collisions       = @($collisions)
        $row.CollisionCount   = $collisions.Count
        [void]$out.Add(($row | Select-Object -Property * -ExcludeProperty Index))
    }
    return @($out)
}
