<#
    Why did Assemble pick THIS batch -- or nothing at all?

    READ-ONLY. It lists; it never claims, pulls, deletes, sweeps or writes state.
    Safe to run while the watcher is running.

    It answers the questions the log cannot, in the order they are usually asked:

      1. WHAT DID THE LAST ASSEMBLES SAY -- the outcome lines, without the
         `scanning:` noise.
      2. WHAT IS IN THE ACTIVE BATCH, by stack and by packing unit. A unit is a
         top-level directory under CompletedPath and is NEVER split, so one large
         artist directory is a batch on its own however small BatchTargetTracks is.
      3. WHAT IS CLAIMED ON EACH STACK, by pipeline -- whether another box is
         holding the albums this one cannot see.
      4. WHAT EACH STACK LISTS, and how much of it the pipeline's own filters drop
         before selection. An album whose pull counter is spent is excluded from
         every batch without a log line, and a stack left with only those reads as
         "nothing to assemble".
      5. WHAT THE NEXT ASSEMBLE WOULD SELECT, before claims.

    Usage:
      .\diagnose-selection.ps1
      .\diagnose-selection.ps1 -TopUnits 15 -LogLines 60
      .\diagnose-selection.ps1 -ConfigPath D:\pn\config.psd1
#>
[CmdletBinding()]
param(
    [string]$ConfigPath,
    [int]$TopUnits = 8,
    [int]$LogLines = 40,
    # Local is for rehearsing this script against LocalCompletedRoot fixtures.
    [ValidateSet('WinScp', 'Local')][string]$TransferKind = 'WinScp'
)

$ErrorActionPreference = 'Stop'

# $PSScriptRoot is empty when this file is run by other means -- the trap the entry
# script documents.
if ([string]::IsNullOrWhiteSpace($ConfigPath)) {
    $ConfigPath = Join-Path $PSScriptRoot 'config.psd1'
}

Import-Module (Join-Path $PSScriptRoot 'PnPipeline.psd1') -Force
$pnModule = Get-Module PnPipeline

& $pnModule {
    param($ConfigPath, $TopUnits, $LogLines, $TransferKind)

    function Write-Section { param([string]$Text) Write-Host ''; Write-Host "== $Text ==" }
    function Format-GB { param([long]$Bytes) [math]::Round($Bytes / 1GB, 2) }

    $cfg = Get-PnConfig -Path $ConfigPath
    $target = [int]$cfg.BatchTargetTracks

    Write-Section 'config'
    Write-Host ("  ConfigPath        : {0}" -f $ConfigPath)
    Write-Host ("  PipelineName      : {0}   computer: {1}" -f $cfg.PipelineName, $env:COMPUTERNAME)
    Write-Host ("  BatchTargetTracks : {0}   BatchMaxGB: {1}   MaxTransientAttempts: {2}" -f `
        $cfg.BatchTargetTracks, $cfg.BatchMaxGB, $cfg.MaxTransientAttempts)
    $attemptFiles = @()
    if (Test-Path -LiteralPath $cfg.StateDir) {
        $attemptFiles = @(Get-ChildItem -LiteralPath $cfg.StateDir -Filter 'attempts-*.psd1' -File -ErrorAction SilentlyContinue)
    }
    Write-Host ("  attempt counters  : {0} file(s) in {1}" -f $attemptFiles.Count, $cfg.StateDir)

    # --- 1. the log --------------------------------------------------------------
    Write-Section "last $LogLines assemble/claim line(s), newest last"
    $logs = @()
    if (Test-Path -LiteralPath $cfg.LogDir) {
        $logs = @(Get-ChildItem -LiteralPath $cfg.LogDir -Filter 'pipeline-*.log' -File |
                  Sort-Object Name | Select-Object -Last 2)
    }
    # PARSED ONCE, and the parsed records are what is kept. This used to split each line
    # here and split the survivors AGAIN in the render loop below, so the field layout was
    # written out twice in fifteen lines. It is ConvertFrom-PnLogLine's business now
    # (§4g / Phase E), and this block already runs inside `& $pnModule { ... }`.
    $lines = New-Object System.Collections.ArrayList
    foreach ($f in $logs) {
        foreach ($l in @(Get-Content -LiteralPath $f.FullName)) {
            $p = ConvertFrom-PnLogLine -Line $l
            if ($null -eq $p) { continue }
            if ($p.Event -notin @('assemble', 'claim', 'fleet', 'loop')) { continue }
            if ($p.Message -like 'scanning:*') { continue }
            [void]$lines.Add($p)
        }
    }
    if ($lines.Count -eq 0) { Write-Host '  (none)' }
    foreach ($p in @($lines | Select-Object -Last $LogLines)) {
        $album = ''
        if (-not [string]::IsNullOrWhiteSpace($p.Album)) { $album = " [$($p.Album)]" }
        $when = $(if ($null -ne $p.Stamp) { $p.Stamp.ToString('yyyy-MM-dd HH:mm:ss') } else { ($p.Raw -split "`t")[0] })
        Write-Host ("  {0} {1,-5} {2,-8} {3}{4} {5}" -f $when, $p.Level, $p.Event, $p.Batch, $album, $p.Message)
    }

    # --- 2. the active batch -----------------------------------------------------
    Write-Section 'active batch, by stack and packing unit'
    $m = Get-PnActiveManifest -Config $cfg
    if ($null -eq $m) {
        Write-Host '  no active batch'
    }
    else {
        $albums = @($m.Albums)
        Write-Host ("  {0}  phase={1}  {2} album(s), {3} track(s), {4}GB" -f $m.BatchId, $m.Phase, $albums.Count,
            [int](($albums | Measure-Object TrackCount -Sum).Sum), (Format-GB ([long](($albums | Measure-Object Bytes -Sum).Sum))))
        $groups = @($albums | Group-Object { "{0}`t{1}" -f [string]$_.Source, (Get-PnUnitName -AlbumKey $_.RelPath) } |
            ForEach-Object {
                $k = $_.Name -split "`t"
                [PSCustomObject]@{
                    Source = $k[0]; Unit = $k[1]; Albums = $_.Count
                    Tracks = [int](($_.Group | Measure-Object TrackCount -Sum).Sum)
                    Bytes  = [long](($_.Group | Measure-Object Bytes -Sum).Sum)
                }
            } | Sort-Object Bytes -Descending)
        foreach ($src in @($groups | Group-Object Source)) {
            Write-Host ("  stack '{0}': {1} unit(s), {2} track(s), {3}GB" -f $src.Name, $src.Count,
                [int](($src.Group | Measure-Object Tracks -Sum).Sum), (Format-GB ([long](($src.Group | Measure-Object Bytes -Sum).Sum))))
        }
        Write-Host "  largest units:"
        foreach ($g in @($groups | Select-Object -First $TopUnits)) {
            $flag = ''
            if ($g.Tracks -gt $target) { $flag = '  <-- over BatchTargetTracks on its own' }
            Write-Host ("    {0,-12} {1,4} album(s) {2,6} track(s) {3,8}GB  {4}{5}" -f $g.Source, $g.Albums, $g.Tracks, (Format-GB $g.Bytes), $g.Unit, $flag)
        }
    }

    # --- 3-5 need the stacks -----------------------------------------------------
    if (-not [string]::IsNullOrWhiteSpace([string]$cfg['SeekrUrl'])) {
        $fleet = Get-PnFleet -Config $cfg
        Write-Section 'fleet (Seekr registry)'
        Write-Host ("  Ok: {0}  FromCache: {1}  Present: {2}  Departed: {3}" -f $fleet.Ok, $fleet.FromCache,
            ((@($fleet.Present) -join ', ')), ((@($fleet.Departed) -join ', ')))
        $cfg['Sources'] = @($fleet.Sources)
    }

    $set = New-PnTransferSet -Config $cfg -Kind $TransferKind
    try {
        foreach ($name in @($set.SourceNames())) {
            if ($name -eq $script:PnRetrySource) { continue }
            Write-Section "stack '$name'"
            try {
                $t = $set.Source($name)

                # 3. claims
                if ($t.PSObject.Methods['ListClaims']) {
                    $c = $t.ListClaims()
                    Write-Host ("  claims listing: {0}" -f $c.Status)
                    foreach ($b in @($c.Batches)) {
                        Write-Host ("    pipeline {0,-16} batch {1}  {2} slot(s){3}" -f $b.Pipeline, $b.Batch, $b.Slots,
                            $(if ($b.Committed) { '  (has committed content)' } else { '' }))
                    }
                    if (@($c.Batches).Count -eq 0) { Write-Host '    no claimed batches' }
                    foreach ($x in @($c.Failed)) { Write-Host ("    .pn-failed/{0}: {1} album(s)" -f $x.Date, $x.Count) }
                }

                # 4. the listing, and what the filters take out of it
                $inv = $null
                if ($t.PSObject.Methods['TryGetSourceInventory']) { $inv = $t.TryGetSourceInventory() }
                if ($null -eq $inv) {
                    Write-Host '  no one-command inventory on this stack; listing by walk (slow on a big stack)'
                    $cap = @{}
                    foreach ($k in $cfg.Keys) { $cap[$k] = $cfg[$k] }
                    $cap['BatchTargetTracks'] = [int]::MaxValue
                    $cap['BatchMaxGB']        = [int]::MaxValue
                    # The walk applies the cool-off filter itself; point it at a state
                    # directory that does not exist so the count below sees every album.
                    $cap['StateDir']          = Join-Path $env:TEMP ('pn-diag-nostate-' + [guid]::NewGuid().ToString('N'))
                    $all = @(@(Get-PnBoundedBatchUnit -Config $cap -Transfer $t -Source $name) | ForEach-Object { @($_.Albums) })
                }
                else {
                    $all = @($inv.Albums)
                }
                Write-Host ("  listed        : {0} album(s), {1} track(s), {2}GB (claimed albums are not listed)" -f $all.Count,
                    [int](($all | Measure-Object TrackCount -Sum).Sum), (Format-GB ([long](($all | Measure-Object Bytes -Sum).Sum))))

                $bad   = @($all | Where-Object { -not (Test-PnStageableRelPath -RelPath $_.RelPath) })
                $ok    = @($all | Where-Object { Test-PnStageableRelPath -RelPath $_.RelPath })
                # The albums selection EXCLUDES: cooling off after a give-up (spec D), through
                # the same one index selection builds.
                $cooling = Get-PnPullCoolOffIndex -Config $cfg
                $spent = @($ok | Where-Object {
                    Test-PnPullCoolingOff -Index $cooling -Source $name -RelPath $_.RelPath `
                        -TrackCount ([int]$_.TrackCount) -Bytes ([long]$_.Bytes)
                })
                Write-Host ("  unstageable   : {0} album(s)" -f $bad.Count)
                Write-Host ("  cooling off on THIS box: {0} album(s), {1}GB -- excluded until their cool-off ends or 'retry -Source'" -f `
                    $spent.Count, (Format-GB ([long](($spent | Measure-Object Bytes -Sum).Sum))))
                foreach ($s in @($spent | Select-Object -First 3)) { Write-Host ("    e.g. {0}" -f $s.RelPath) }

                $spentKeys = @{}
                foreach ($s in $spent) { $spentKeys[[string]$s.RelPath] = $true }
                $eligible = @($ok | Where-Object { -not $spentKeys.ContainsKey([string]$_.RelPath) })
                $units = @(Group-PnPackingUnit -Albums $eligible)
                Write-Host ("  eligible      : {0} album(s) in {1} unit(s)" -f $eligible.Count, $units.Count)
                Write-Host ("  first {0} unit(s) in selection order (oldest first):" -f $TopUnits)
                foreach ($u in @($units | Select-Object -First $TopUnits)) {
                    $flag = ''
                    if ($u.TrackCount -gt $target) { $flag = '  <-- over BatchTargetTracks on its own' }
                    Write-Host ("    {0,4} album(s) {1,6} track(s) {2,8}GB  {3}{4}" -f @($u.Albums).Count, $u.TrackCount, (Format-GB $u.Bytes), $u.Name, $flag)
                }
            }
            catch {
                Write-Host ("  FAILED: {0}" -f $_.Exception.Message)
            }
        }

        # 5. the dry run
        Write-Section 'what the next Assemble would select (before claims and the disk trim)'
        $picked = Get-PnBatchSelection -Config $cfg -TransferSet $set
        $sel = @($picked.Units)
        foreach ($src in @($sel | ForEach-Object { $u = $_; @($u.Albums) | ForEach-Object { [PSCustomObject]@{ Source = [string]$_.Source; Unit = $u.Name; Tracks = [int]$_.TrackCount; Bytes = [long]$_.Bytes } } } |
                           Group-Object Source)) {
            Write-Host ("  stack '{0}': {1} unit(s), {2} track(s), {3}GB" -f $src.Name, @($src.Group | Select-Object -ExpandProperty Unit -Unique).Count,
                [int](($src.Group | Measure-Object Tracks -Sum).Sum), (Format-GB ([long](($src.Group | Measure-Object Bytes -Sum).Sum))))
        }
        Write-Host ("  total: {0} unit(s), {1} track(s), {2}GB against {3} track(s) / {4}GB" -f $sel.Count,
            [int](($sel | Measure-Object TrackCount -Sum).Sum), (Format-GB ([long](($sel | Measure-Object Bytes -Sum).Sum))),
            $cfg.BatchTargetTracks, $cfg.BatchMaxGB)
        foreach ($k in @('SkippedSources', 'FaultedSources', 'SuspectSources', 'EmptySources')) {
            if (@($picked.$k).Count -gt 0) { Write-Host ("  {0}: {1}" -f $k, ((@($picked.$k)) -join ', ')) }
        }
    }
    finally {
        try { $set.Dispose() } catch { }
    }
    Write-Host ''
} $ConfigPath $TopUnits $LogLines $TransferKind
