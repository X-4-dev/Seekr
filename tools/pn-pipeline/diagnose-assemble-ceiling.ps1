<#
    Why did Assemble stop short of BatchTargetTracks / BatchMaxGB?

    READ-ONLY. It reads config, disk free space, the active manifest and the log.
    It never lists a source, pulls, deletes or writes state. Safe against a
    running watcher.

    First, the target itself may have been lowered: under a TRACK BUDGET the watcher
    hands Assemble min(BatchTargetTracks, tracks left), so the batch that finishes the
    budget is cut to fit on purpose. That is not a ceiling, and the sections below say
    so wherever it applied.

    Past that, there are only three things that can end a batch below both limits:

      1. DISK HEADROOM. Invoke-PnAssemblePhase trims whole units off the TAIL
         until Test-PnDiskHeadroom passes. That trim writes NO log line, so a
         disk-limited batch is indistinguishable from an exhausted one.
      2. The sources really had nothing more to give (skipped / faulted /
         retired / filtered albums).
      3. A single next unit that did not fit.

    This script answers (1) outright and gives the evidence for (2).

    Usage:
      .\diagnose-assemble-ceiling.ps1
      .\diagnose-assemble-ceiling.ps1 -ConfigPath D:\pn\config.psd1
#>
[CmdletBinding()]
param(
    [string]$ConfigPath,
    # How many days of log to scan back for assemble lines.
    [int]$Days = 3
)

$ErrorActionPreference = 'Stop'

if ([string]::IsNullOrWhiteSpace($ConfigPath)) {
    $ConfigPath = Join-Path $PSScriptRoot 'config.psd1'
}

Import-Module (Join-Path $PSScriptRoot 'PnPipeline.psd1') -Force
$pnModule = Get-Module PnPipeline

& $pnModule {
    param($ConfigPath, $Days)

    function Write-Section { param([string]$Text) Write-Host ''; Write-Host "== $Text ==" }

    $cfg = Get-PnConfig -Path $ConfigPath

    Write-Section 'configured limits'
    Write-Host ("  BatchTargetTracks : {0}" -f $cfg.BatchTargetTracks)
    Write-Host ("  BatchMaxGB        : {0}" -f $cfg.BatchMaxGB)
    Write-Host ("  DiskMarginGB      : {0}" -f $cfg.DiskMarginGB)
    Write-Host ("  Root              : {0}" -f $cfg.Root)
    Write-Host ("  PnInputDir        : {0}" -f $cfg.PnInputDir)
    Write-Host ("  PnOutputDir       : {0}" -f $cfg.PnOutputDir)

    # THE TARGET IN FORCE, which a track budget lowers per tick (Get-PnBudgetBatchTarget).
    # No batch is counted until it is done, so while one is in flight this is still the
    # target it was assembled against -- unless the budget was topped up since.
    # The latches are set first: a corrupt budget file would otherwise earn a WARN in the
    # pipeline log, and this script writes nothing.
    $script:PnBudgetWarned = $true; $script:PnBudgetSpentWarned = $true; $script:PnBudgetTracksWarned = $true
    $budget = Get-PnBatchBudget -Config $cfg
    $target = Get-PnBudgetBatchTarget -Config $cfg -Budget $budget
    $cfgTarget = [int]$cfg.BatchTargetTracks
    if ($budget.Active -and $budget.Unit -eq 'tracks') {
        Write-Host ("  track budget      : {0} of {1} track(s) left" -f $budget.Remaining, $budget.Allotted)
    }
    if ($target -ne $cfgTarget) {
        Write-Host ("  TARGET IN FORCE   : {0} track(s) -- cut to what the track budget has left" -f $target)
    }

    # ---------------------------------------------------------------- headroom
    # Mirrors Test-PnDiskHeadroom exactly: requirements are summed PER VOLUME, with
    # input charged 1x and output OutputSizeRatio x -- so a shared drive asks for
    # (1 + ratio) x the batch on it, and split drives ask 1x and ratio x.
    Write-Section 'disk headroom -- THE SILENT CEILING'

    $margin = [long]$cfg['DiskMarginGB'] * 1GB
    $ratio  = Get-PnOutputSizeRatio -Config $cfg
    Write-Host ("  OutputSizeRatio   : {0}" -f $ratio)

    # A SHARE, not a copy count.
    $share = @{}
    foreach ($pair in @(
        @{ Dir = [string]$cfg['PnInputDir'];  S = [double]1.0 },
        @{ Dir = [string]$cfg['PnOutputDir']; S = [double]$ratio })) {
        $vol = Get-PnPathVolume -Path ([string]$pair.Dir)
        if ($vol -eq '') { continue }
        if (-not $share.ContainsKey($vol)) { $share[$vol] = [double]0 }
        $share[$vol] = $share[$vol] + $pair.S
    }

    if ($share.Count -eq 0) {
        Write-Warning '  No staging volumes resolved; Test-PnDiskHeadroom falls back to Root.'
        $vol = Get-PnPathVolume -Path ([string]$cfg.Root)
        $share[$vol] = [double](1.0 + $ratio)
    }

    $ceilingGB = [double]::MaxValue
    foreach ($vol in $share.Keys) {
        $free    = Get-PnFreeBytes -Path "$vol\"
        $n       = [double]$share[$vol]
        # free >= (Bytes * n) + margin   ->   Bytes <= (free - margin) / n
        $allowed = [double]($free - $margin) / $n
        if ($allowed -lt 0) { $allowed = 0 }
        $allowedGB = [math]::Round($allowed / 1GB, 2)
        Write-Host ("  {0}  free {1} GB, holds {2}x the batch -> permits {3} GB" -f `
            $vol, [math]::Round($free / 1GB, 2), [math]::Round($n, 2), $allowedGB)
        if ($allowedGB -lt $ceilingGB) { $ceilingGB = $allowedGB }
    }

    $effective = [math]::Min([double]$cfg.BatchMaxGB, $ceilingGB)
    Write-Host ''
    Write-Host ("  BatchMaxGB configured        : {0} GB" -f $cfg.BatchMaxGB)
    Write-Host ("  Disk permits right now       : {0} GB" -f $ceilingGB)
    Write-Host ("  EFFECTIVE batch size ceiling : {0} GB" -f $effective)
    Write-Host ''
    Write-Host '  MEASURED NOW, NOT AT ASSEMBLE TIME. While a batch is staged the volume is'
    Write-Host '  already holding it, so this figure is LOWER than the one the next Assemble'
    Write-Host '  will see -- run it again with no active batch for the true idle ceiling.'
    Write-Host '  The assembled sizes in the log below are the honest empirical answer.'
    if ($ceilingGB -lt [double]$cfg.BatchMaxGB) {
        Write-Warning ("  DISK IS THE BINDING LIMIT, not BatchMaxGB. Assemble will trim whole")
        Write-Warning ("  units off the tail until the batch fits in {0} GB, and says nothing." -f $ceilingGB)
        Write-Warning ("  Max BatchMaxGB this box actually supports: {0}" -f $ceilingGB)
    }
    else {
        Write-Host '  Disk is NOT the binding limit; the batch ended for another reason.'
    }

    # ---------------------------------------------------------------- manifest
    Write-Section 'active manifest -- WHAT ACTUALLY GOT ASSEMBLED'
    $m = Get-PnActiveManifest -Config $cfg
    if ($null -eq $m) {
        Write-Host '  no active batch'
    }
    else {
        $albums = @($m.Albums)
        $tracks = [int](($albums | Measure-Object -Property TrackCount -Sum).Sum)
        $bytes  = [long](($albums | Measure-Object -Property Bytes -Sum).Sum)
        Write-Host ("  BatchId : {0}   Phase: {1}" -f $m.BatchId, $m.Phase)
        Write-Host ("  albums  : {0}" -f $albums.Count)
        Write-Host ("  tracks  : {0}  of target {1}   ({2}% of target)" -f `
            $tracks, $target,
            [math]::Round(100.0 * $tracks / [math]::Max(1, $target), 1))
        if ($target -ne $cfgTarget) {
            Write-Host ("            the track budget cut the target from {0}; a batch at {1} is not short" -f $cfgTarget, $target)
        }
        Write-Host ("  bytes   : {0} GB  of max {1} GB" -f [math]::Round($bytes / 1GB, 2), $cfg.BatchMaxGB)
        Write-Host ("  per-source: {0}" -f ((@($albums | Group-Object -Property Source |
            ForEach-Object { "$($_.Name)=$($_.Count)" }) -join ', ')))

        if ($effective -lt [double]::MaxValue -and
            ([math]::Round($bytes / 1GB, 2) -ge ($effective - 5)) -and
            $ceilingGB -lt [double]$cfg.BatchMaxGB) {
            Write-Host ''
            Write-Warning '  This batch lands AT the disk ceiling, not at BatchMaxGB. That is the trim.'
        }
    }

    # --------------------------------------------------------------------- log
    # The assemble line reports the PRE-trim track count beside the POST-trim
    # album count and GB. A line whose tracks/albums ratio is wildly out of step
    # with every other line is a trimmed batch confessing.
    Write-Section "assemble lines, last $Days day(s)"
    $cut = (Get-Date).Date.AddDays(-1 * [math]::Max(0, $Days - 1))
    $files = @(Get-ChildItem -LiteralPath $cfg.LogDir -Filter 'pipeline-*.log' -File -ErrorAction SilentlyContinue |
               Where-Object { $_.LastWriteTime -ge $cut } | Sort-Object Name)
    if ($files.Count -eq 0) { Write-Host '  no log files in range' }
    $sizes = New-Object System.Collections.ArrayList
    # The target each Assemble ran against, from its `enumerating ... - target N track(s)`
    # line: under a track budget it is lower than BatchTargetTracks.
    $tickTarget = $cfgTarget
    foreach ($f in $files) {
        # This whole block already runs INSIDE `& $pnModule { ... }`, so the parser is in
        # scope directly -- the field layout is ConvertFrom-PnLogLine's business now
        # (§4g / Phase E), not every reader's.
        foreach ($line in @(Get-Content -LiteralPath $f.FullName -ErrorAction SilentlyContinue)) {
            $parts = ConvertFrom-PnLogLine -Line $line
            if ($null -eq $parts) { continue }
            if ($parts.Event -ne 'assemble') { continue }
            # Only the outcome lines and the loud ones; skip 'scanning:' progress and the
            # per-tick 'enumerating' entry line, which on an idle fleet is most of the file.
            if ($parts.Message -like 'scanning:*')    { continue }
            if ($parts.Message -like 'enumerating *') {
                $tm = [regex]::Match([string]$parts.Message, ' - target (\d+) track\(s\)')
                $tickTarget = $(if ($tm.Success) { [int]$tm.Groups[1].Value } else { $cfgTarget })
                continue
            }
            # Stamp can be $null on a line whose clock will not parse; the rest of the line
            # is still worth printing, so fall back to the raw first field rather than throw.
            $when = $(if ($null -ne $parts.Stamp) { $parts.Stamp.ToString('yyyy-MM-dd HH:mm:ss') } else { ($parts.Raw -split "`t")[0] })
            $m = [regex]::Match([string]$parts.Message, '^(\d+) album\(s\), (\d+) track\(s\), ([\d.]+)GB$')
            $note = ''
            if ($m.Success -and $tickTarget -lt $cfgTarget) { $note = "   [track budget: target $tickTarget]" }
            Write-Host ("  {0}  {1,-5} {2}  {3}{4}" -f $when, $parts.Level, $parts.Batch, $parts.Message, $note)

            if ($m.Success) { [void]$sizes.Add([double]$m.Groups[3].Value) }
        }
    }

    # THE EMPIRICAL CEILING. Batches clustering just below a figure that is not BatchMaxGB
    # is what a disk trim looks like from the outside -- the free space the box settles at
    # between batches does not move, so neither does the size it permits.
    if ($sizes.Count -gt 0) {
        $mx = ($sizes | Measure-Object -Maximum).Maximum
        Write-Host ''
        Write-Host ("  {0} batch(es) assembled in range; largest {1} GB, BatchMaxGB is {2} GB" -f `
            $sizes.Count, [math]::Round($mx, 2), $cfg.BatchMaxGB)
        if ($mx -lt ([double]$cfg.BatchMaxGB * 0.9)) {
            Write-Warning ("  No batch has come close to BatchMaxGB. If they cluster near {0} GB," -f [math]::Round($mx, 2))
            Write-Warning  '  that is the disk ceiling, not the backlog running out.'
        }
    }

    Write-Section 'how to read this'
    Write-Host '  a line marked [track budget: target N]              -> cut to fit on purpose;'
    Write-Host '    judge it against N, not BatchTargetTracks'
    Write-Host '  tracks below target AND bytes at the disk ceiling  -> disk trim (silent)'
    Write-Host '  tracks below target AND bytes below both ceilings  -> sources had no more'
    Write-Host '    to give: look for skipped/faulted/suspect/unstageable lines above.'

} $ConfigPath $Days
