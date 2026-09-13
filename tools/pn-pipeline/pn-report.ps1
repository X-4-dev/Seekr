<#
.SYNOPSIS
    What has been retired, and whether it worked -- read from the batch manifests.

.DESCRIPTION
    `pn-pipeline.ps1 status` only describes the CURRENT batch; once Housekeep retires one
    there is nothing left to ask. But Housekeep does NOT delete the batch directory, so
    `Root\batches\<id>\manifest.json` is a permanent per-album record: RelPath, TrackCount,
    Bytes and a Status of `shipped` or `quarantined`. That is the authoritative history --
    it survives reboots and outlives the logs, which are pruned after LogRetentionDays.

    Phase is the retirement test: `done` means the batch completed and Housekeep emptied
    both staging trees. Anything else is a batch that never finished -- in flight right
    now, or stopped part-way.

    Quarantined albums are listed by name. Their files are under
    `Root\failed\<BatchId>\<Artist\Album>\{input,output}`, and the `input` half is the ONLY
    remaining copy of the source, because Pull deletes from /completed once a copy
    verifies. Restage one with `.\pn-pipeline.ps1 retry -Album 'Artist\Album'`.

.PARAMETER Last
    Show only the N most recent batches. Totals still cover everything shown.

.PARAMETER AsObject
    Emit the per-batch rows instead of printing a report, for Export-Csv and friends.

.EXAMPLE
    .\pn-report.ps1
.EXAMPLE
    .\pn-report.ps1 -Last 10
.EXAMPLE
    .\pn-report.ps1 -AsObject | Export-Csv batches.csv -NoTypeInformation
#>
[CmdletBinding()]
param(
    [int]$Last,
    [switch]$AsObject,
    [string]$ConfigPath,
    [string]$ScriptRoot
)

$ErrorActionPreference = 'Stop'

# See the note in pn-pipeline.ps1: $PSScriptRoot is EMPTY in a param() default in an
# advanced script under `powershell.exe -File`. Resolve both in the body.
if ([string]::IsNullOrWhiteSpace($ScriptRoot)) { $ScriptRoot = $PSScriptRoot }
if ([string]::IsNullOrWhiteSpace($ConfigPath)) { $ConfigPath = Join-Path $ScriptRoot 'config.psd1' }

Import-Module (Join-Path $ScriptRoot 'PnPipeline.psd1') -Force
# Pin ONE module: Get-Module can return several of the same name if it has been imported
# from more than one path, and `& <array> {...}` stringifies them into a command name.
$pnModule = @(Get-Module PnPipeline)[-1]

$manifests = & $pnModule {
    param($p)
    $c   = Get-PnConfig -Path $p
    $out = New-Object System.Collections.ArrayList
    foreach ($d in (Get-ChildItem -LiteralPath $c.BatchesDir -Directory -ErrorAction SilentlyContinue)) {
        # Read-PnFileWithRetry, not Get-Content: the watcher rewrites these while the
        # report runs, and a plain read is refused outright in that window -- which here
        # meant a live batch silently missing from the report. See Private/Atomic.ps1.
        $f = [IO.Path]::Combine($d.FullName, 'manifest.json')
        try {
            $raw = Read-PnFileWithRetry -Path $f
            if ([string]::IsNullOrWhiteSpace($raw)) { continue }
            [void]$out.Add(($raw | ConvertFrom-Json))
        }
        catch { Write-Warning "unreadable manifest: $f" }
    }
    # ,@() so a single manifest is not unrolled to a bare object on return.
    return ,@($out)
} $ConfigPath

if ($manifests.Count -eq 0) {
    Write-Host 'No batches on disk yet.'
    return
}

$rows = foreach ($m in $manifests) {
    $al = @($m.Albums)
    $when = ''
    if ($m.CreatedUtc) {
        try { $when = ([datetime]$m.CreatedUtc).ToLocalTime().ToString('MM-dd HH:mm') } catch { $when = '' }
    }
    [PSCustomObject]@{
        Batch       = [string]$m.BatchId
        When        = $when
        Phase       = [string]$m.Phase
        Albums      = $al.Count
        Shipped     = @($al | Where-Object { $_.Status -eq 'shipped' }).Count
        Quarantined = @($al | Where-Object { $_.Status -eq 'quarantined' }).Count
        Ceded       = @($al | Where-Object { $_.Status -eq 'ceded' }).Count
        Tracks      = [int](@($al | Measure-Object -Property TrackCount -Sum).Sum)
        GB          = [math]::Round(([double](@($al | Measure-Object -Property Bytes -Sum).Sum) / 1GB), 2)
    }
}
$rows = @($rows | Sort-Object Batch)
if ($Last -gt 0 -and $rows.Count -gt $Last) { $rows = @($rows | Select-Object -Last $Last) }

if ($AsObject) { return $rows }

$shown = @($rows | ForEach-Object { $_.Batch })

Write-Host ''
$rows | Format-Table -AutoSize | Out-String | Write-Host

Write-Host ("TOTAL   batches {0}   albums {1}   tracks {2}   shipped {3}   quarantined {4}   {5} GB" -f `
    $rows.Count,
    [int](@($rows | Measure-Object Albums      -Sum).Sum),
    [int](@($rows | Measure-Object Tracks      -Sum).Sum),
    [int](@($rows | Measure-Object Shipped     -Sum).Sum),
    [int](@($rows | Measure-Object Quarantined -Sum).Sum),
    [math]::Round([double](@($rows | Measure-Object GB -Sum).Sum), 2))

$unretired = @($rows | Where-Object { $_.Phase -ne 'done' })
if ($unretired.Count -gt 0) {
    Write-Host ''
    Write-Host 'NOT RETIRED (in flight now, or stopped part-way):'
    foreach ($u in $unretired) { Write-Host ("  {0}   phase '{1}'" -f $u.Batch, $u.Phase) }
}

Write-Host ''
Write-Host 'Albums that did NOT ship:'
$bad = 0
foreach ($m in $manifests) {
    if ($shown -notcontains [string]$m.BatchId) { continue }
    foreach ($a in @($m.Albums)) {
        # A CEDED album was shipped by another pipeline, not lost by this one.
        if ($a.Status -ne 'shipped' -and $a.Status -ne 'ceded') {
            $bad++
            Write-Host ("  {0}  {1,-12} {2}" -f $m.BatchId, $a.Status, $a.RelPath)
        }
    }
}
if ($bad -eq 0) {
    Write-Host '  (none)'
} else {
    Write-Host ''
    Write-Host '  Files are under Root\failed\<BatchId>\<Artist\Album>\{input,output}.'
    Write-Host '  The input half is the ONLY remaining copy of the source. Restage with:'
    Write-Host "      .\pn-pipeline.ps1 retry -Album 'Artist\Album'"
}
