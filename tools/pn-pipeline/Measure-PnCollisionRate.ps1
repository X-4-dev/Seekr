<#
.SYNOPSIS
    Counts, per day, the albums that shipped in more than one batch.

.DESCRIPTION
    P0 from docs/superpowers/handoffs/2026-08-27-soularr-duplicate-album-path-handoff.md.

    H1 says the pipeline collects albums beets has not finished writing, because
    011e1a7 (2026-08-23) dropped the quiet period on a false premise. The test is the
    per-day collision rate on either side of that date. If it is ~0 before and non-zero
    after, H1 is the cause and the fix is a one-line filter; if collisions predate the
    commit, H1 is at most a contributor.

    RUN THIS BEFORE THE EVIDENCE EXPIRES. LogRetentionDays is 30, so the "before" half of
    the window loses a day every day and is empty around 2026-09-22, after which the
    comparison cannot be made at all. Save the OUTPUT -- the -OutFile is a markdown table
    meant to be pasted into the handoff's Prevention section, because the last working
    copy of this evidence was deleted and had to be transcribed from memory.

    Read-only. It opens batch manifests and writes nothing but the report.

.EXAMPLE
    .\Measure-PnCollisionRate.ps1
.EXAMPLE
    .\Measure-PnCollisionRate.ps1 -Root 'D:\pn-pipeline' -OutFile 'D:\collision-rate.md'
#>
[CmdletBinding()]
param(
    [string]$Root,
    [string]$BatchesDir,
    [string]$BoundaryDate = '2026-08-23',
    [string]$OutFile
)

$ErrorActionPreference = 'Stop'

# In an ADVANCED script, $PSScriptRoot is EMPTY while param() defaults are evaluated under
# `powershell.exe -File`. Resolve them in the body. See the same note in pn-pipeline.ps1.
if ([string]::IsNullOrWhiteSpace($Root))       { $Root = 'D:\pn-pipeline' }
if ([string]::IsNullOrWhiteSpace($BatchesDir)) { $BatchesDir = Join-Path $Root 'batches' }
if ([string]::IsNullOrWhiteSpace($OutFile))    { $OutFile = Join-Path $Root 'collision-rate.md' }

# Dot-sourced rather than imported: the module exports only Start-PnPipeline and
# Invoke-PnCommand, and this probe does not belong in that surface. CollisionRate.ps1
# calls nothing else in the module, so it stands alone.
. (Join-Path $PSScriptRoot 'Private\CollisionRate.ps1')

$rows = @(Measure-PnRelPathCollision -BatchesDir $BatchesDir)

if ($rows.Count -eq 0) {
    Write-Host "No batch manifests found under $BatchesDir -- nothing to measure." -ForegroundColor Yellow
    return
}

$before = @($rows | Where-Object { $_.Day -lt $BoundaryDate })
$after  = @($rows | Where-Object { $_.Day -ge $BoundaryDate })

function Get-Summary($set, [string]$label) {
    # Measure-Object -Sum returns a double; these are counts, so print them as counts.
    $albums     = [int](($set | Measure-Object -Property Albums -Sum).Sum)
    $collisions = [int](($set | Measure-Object -Property CollisionCount -Sum).Sum)
    $rate = if ($albums -gt 0) { [math]::Round(100.0 * $collisions / $albums, 3) } else { 0 }
    return [PSCustomObject]@{
        Window     = $label
        Days       = $set.Count
        Albums     = $albums
        Collisions = $collisions
        RatePct    = $rate
    }
}

$summary = @(
    (Get-Summary $before "before $BoundaryDate"),
    (Get-Summary $after  "on/after $BoundaryDate")
)

$rows | Format-Table Day, Batches, UnreadBatches, Albums, DistinctRelPaths,
                     WithinBatchRepeat, CollisionCount -AutoSize | Out-Host
$summary | Format-Table -AutoSize | Out-Host

$md = New-Object System.Collections.ArrayList
[void]$md.Add("### P0 measurement -- cross-batch RelPath collisions per day")
[void]$md.Add('')
[void]$md.Add("Measured $(Get-Date -Format 'yyyy-MM-dd HH:mm') from ``$BatchesDir``; boundary = $BoundaryDate (011e1a7).")
[void]$md.Add('')
[void]$md.Add('| window | days | albums | collisions | rate % |')
[void]$md.Add('|---|---|---|---|---|')
foreach ($s in $summary) {
    [void]$md.Add("| $($s.Window) | $($s.Days) | $($s.Albums) | $($s.Collisions) | $($s.RatePct) |")
}
[void]$md.Add('')
[void]$md.Add('| day | batches | unread | albums | distinct | within-batch | collisions |')
[void]$md.Add('|---|---|---|---|---|---|---|')
foreach ($r in $rows) {
    [void]$md.Add("| $($r.Day) | $($r.Batches) | $($r.UnreadBatches) | $($r.Albums) | " +
                  "$($r.DistinctRelPaths) | $($r.WithinBatchRepeat) | $($r.CollisionCount) |")
}
$detail = @($rows | Where-Object { $_.CollisionCount -gt 0 })
if ($detail.Count -gt 0) {
    [void]$md.Add('')
    [void]$md.Add('**Colliding albums**')
    [void]$md.Add('')
    [void]$md.Add('| day | RelPath | batches |')
    [void]$md.Add('|---|---|---|')
    foreach ($r in $detail) {
        foreach ($c in @($r.Collisions)) {
            [void]$md.Add("| $($r.Day) | ``$($c.RelPath)`` | $($c.BatchIds -join ', ') |")
        }
    }
}

$md -join "`r`n" | Set-Content -LiteralPath $OutFile -Encoding UTF8
Write-Host ""
Write-Host "Markdown report written to $OutFile -- paste it into the handoff's Prevention section." -ForegroundColor Green
