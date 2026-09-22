<#
.SYNOPSIS
    Drives ONE batch through the REAL Platinum Notes, against an isolated fixture.

.DESCRIPTION
    This is the instrument for handoff-2026-09-22-pn-live-drive.md -- the one thing the
    2026-09-21 review never did. It is NOT part of the verify-* family: those all skip
    Platinum Notes (verify-multisource uses the Mock worker, verify-fleet-gather says
    "Platinum Notes is not available here"), and skipping it is exactly the gap this
    closes. section 13 of the PN handoff lists seven questions only a real PN pass can answer.

    Two phases, deliberately separate:

      -Setup (default)  Builds the fixture, writes its config, runs the REAL application
                        preflight, and reports. Copies albums, never moves them. Launches
                        nothing, clicks nothing, processes nothing. Safe any time.

      -Drive            Runs one batch: Assemble -> Pull -> Stage -> Process (REAL PN,
                        which takes over the screen and clicks) -> Collect -> Ship ->
                        Housekeep. NEEDS THE CONSOLE. See the doc.

                        *** ASK THE OPERATOR FIRST, EVERY SESSION. *** It seizes the
                        screen and the mouse for the whole batch, it runs the path that
                        DELETES albums (ef82e72 made those verdicts live and only unit
                        tests have touched them), and it repoints Platinum Notes'
                        OutputFolder. Permission once is not permission always.
                        Every other switch here is safe unasked.

      -TearDown         Removes the fixture and restores PN's OutputFolder if -Setup
                        changed it.

    WHY A FIXTURE AND NOT THE TEST ENVIRONMENT'S OWN TREES. Pull DELETES an album from
    its source the moment a local copy verifies, and the quarantine path CONDEMNS -- it
    deletes the only copy. The test-environment stacks hold ~17.6GB of real Soulseek
    downloads that are painful to re-acquire (see the wanted-curation trap in memory), so
    this copies a couple of albums out and lets the pipeline eat the COPIES.

.PARAMETER FixtureRoot
    Where the fixture lives. Everything under it is disposable. Refuses any path that
    looks like a live completed/music_download tree.

.PARAMETER Albums
    How many albums to copy in. Smallest-first, because a PN pass is real time.

.PARAMETER SourceRoot
    Where to copy albums FROM. Read-only; never modified.

.PARAMETER SourceName
    The config's source name. 'default' keeps the plain staging path; any other name
    scopes staging to `_src_<name>\`, which is more production-like but spends ~12
    characters of the 260-character budget that silently costs Platinum Notes tracks.

.PARAMETER SetPnOutputFolder
    Point Platinum Notes' OutputFolder at PnOutputDir by editing user.config, after
    backing it up. Without this, -Setup only REPORTS the mismatch; the preflight refuses
    to run a Real batch while it stands. Platinum Notes must be closed.

.EXAMPLE
    .\drive-pn-live.ps1
    Build the fixture and report. Changes nothing outside FixtureRoot.

.EXAMPLE
    .\drive-pn-live.ps1 -SetPnOutputFolder
    Same, and repoint Platinum Notes so the preflight passes.

.EXAMPLE
    .\drive-pn-live.ps1 -Drive
    Run the batch. Console session, hands off the mouse.

.EXAMPLE
    .\drive-pn-live.ps1 -TearDown
    Remove the fixture and put PN's OutputFolder back.
#>
[CmdletBinding(DefaultParameterSetName = 'Setup')]
param(
    [Parameter(ParameterSetName = 'Setup')][switch]$Setup,
    [Parameter(ParameterSetName = 'Drive')][switch]$Drive,
    # A GATE, not a formality. -Drive refuses without it. A prompt would hang a
    # non-interactive caller, and an agent reaching for -Drive unasked is exactly what
    # this stops -- so the permission has to be typed, by someone who read why.
    [Parameter(ParameterSetName = 'Drive')][switch]$OperatorApproved,
    [Parameter(ParameterSetName = 'Report')][switch]$Report,
    [Parameter(ParameterSetName = 'TearDown')][switch]$TearDown,
    [string]$FixtureRoot = 'C:\pn-live',
    [Parameter(ParameterSetName = 'Setup')][int]$Albums = 2,
    [Parameter(ParameterSetName = 'Setup')][string]$SourceRoot,
    [Parameter(ParameterSetName = 'Setup')][string]$SourceName = 'default',
    [Parameter(ParameterSetName = 'Setup')][switch]$SetPnOutputFolder,
    # Short on purpose. 'C:\Users\Administrator\Desktop\2process\' spent 40 characters
    # before a single artist name and cost 130 albums against PN's own error log.
    [string]$PnInputDir  = 'C:\pn\in',
    [string]$PnOutputDir = 'C:\pn\out'
)

$ErrorActionPreference = 'Stop'
# In the BODY, never a param default: $PSScriptRoot is empty in an advanced script's
# param() under `powershell.exe -File` (FileInvocation.Tests.ps1).
$here = $PSScriptRoot

function Write-Head { param([string]$T) Write-Host "`n== $T ==" -ForegroundColor Cyan }
function Write-Ok   { param([string]$T) Write-Host "  ok    $T" -ForegroundColor Green }
function Write-Bad  { param([string]$T) Write-Host "  FAIL  $T" -ForegroundColor Red }
function Write-Note { param([string]$T) Write-Host "  note  $T" }

# --- guard rails -----------------------------------------------------------------
# A fixture root that IS a live tree would hand 17.6GB of real downloads to a phase
# that deletes. Refuse before anything is created.
#
# EVERY PATH -TearDown DELETES GETS THE SAME GUARD, not just FixtureRoot. -PnInputDir and
# -PnOutputDir sit outside the parameter sets, so they bind on a -TearDown run too, and
# that branch does a `Remove-Item -Recurse -Force` on all three. Guarding only the first
# one meant `-TearDown -PnOutputDir <the real staging tree>` -- a plausible copy-paste
# from a production config -- erased it without a word.
function Test-PnDisposableRoot {
    param([string]$Path, [string]$Label)
    $p = ([string]$Path).TrimEnd('\')
    if ([string]::IsNullOrWhiteSpace($p)) { throw "$Label is empty." }
    if ($p -match '(^|\\)(completed|music_download|processed|to_review)$') {
        throw "$Label '$Path' looks like a live pipeline tree. Pick a disposable directory such as C:\pn-live."
    }
    if ($p -match '^[A-Za-z]:\\?$') { throw "$Label '$Path' is a drive root." }
    if ($p -ieq ([string]$env:USERPROFILE).TrimEnd('\') -or
        $p -ieq ([string]$env:LOCALAPPDATA).TrimEnd('\') -or
        $p -ieq ([string]$env:TEMP).TrimEnd('\')) {
        throw "$Label '$Path' is a well-known user directory; this script deletes it wholesale."
    }
    return $p
}

$fx = Test-PnDisposableRoot -Path $FixtureRoot -Label 'FixtureRoot'
$null = Test-PnDisposableRoot -Path $PnInputDir  -Label 'PnInputDir'
$null = Test-PnDisposableRoot -Path $PnOutputDir -Label 'PnOutputDir'

$paths = @{
    Completed = Join-Path $fx 'completed'
    Dest      = Join-Path $fx 'music_download'
    Root      = Join-Path $fx 'root'
    Config    = Join-Path $fx 'config.psd1'
    PnBackup  = Join-Path $fx 'pn-user.config.bak'
    Original  = Join-Path $fx 'pn-original-outputfolder.txt'
}

$exe = Join-Path $env:LOCALAPPDATA 'Programs\Mixed In Key\Platinum Notes 10\Platinum Notes.exe'

Import-Module (Join-Path $here 'PnPipeline.psd1') -Force
$mod = Get-Module PnPipeline

# --- tear down -------------------------------------------------------------------
if ($TearDown) {
    Write-Head 'Tear down'
    # THE BACKUP DECIDES, NOT THE RECORDED STRING. This used to restore only `if ($orig)`
    # -- but an EMPTY original is a real state (PN in SameFolder mode, or a fresh install
    # with no OutputFolder set), and on that box the restore was skipped while the fixture,
    # which holds the one copy of user.config, was deleted two lines below. PN was left
    # pointed at a directory this script had just removed, with nothing to put back.
    if (Test-Path -LiteralPath $paths.PnBackup) {
        $orig = ''
        if (Test-Path -LiteralPath $paths.Original) { $orig = ([IO.File]::ReadAllText($paths.Original)).Trim() }
        $shown = $(if ($orig) { "'$orig'" } else { 'its original (empty) value' })
        if (@(Get-Process -Name 'Platinum Notes' -ErrorAction SilentlyContinue).Count -gt 0) {
            Write-Bad "Platinum Notes is running; close it, then re-run -TearDown to restore OutputFolder to $shown."
            Write-Note 'The fixture is left in place so nothing is lost; re-run when PN is closed.'
            exit 1
        }
        # `& $mod { ... }` runs in the module's scope, so module-private functions
        # resolve. InModuleScope is Pester's and is not available here.
        $ucPath = & $mod { Get-PnUserConfigPath }
        if ($ucPath) {
            Copy-Item -LiteralPath $paths.PnBackup -Destination $ucPath -Force
            Write-Ok "restored Platinum Notes' user.config (OutputFolder back to $shown)"
        }
        else { Write-Bad "no user.config found to restore into; set OutputFolder back to $shown by hand in the Personalize tab." }
    }
    foreach ($d in @($fx, $PnInputDir, $PnOutputDir)) {
        if (Test-Path -LiteralPath $d) {
            Remove-Item -LiteralPath $d -Recurse -Force -ErrorAction SilentlyContinue
            Write-Ok "removed $d"
        }
    }
    Write-Host "`nTorn down." -ForegroundColor Green
    exit 0
}

# --- drive -----------------------------------------------------------------------
if ($Drive) {
    Write-Head 'Drive one batch through the REAL Platinum Notes'
    if (-not $OperatorApproved) {
        throw @'
-Drive needs -OperatorApproved, and the operator has to have actually approved it.

  1. It seizes the screen and the mouse for the whole batch. START PROCESSING has no UI
     Automation peer, so the worker clicks by coordinate: nobody can use the machine
     while it runs, and a touched mouse or a moved window loses the click -- which is
     indistinguishable from Platinum Notes failing.
  2. It runs the path that DELETES albums. ef82e72 made the permanence verdicts live for
     the first time and nothing but unit tests has exercised them.
  3. It repoints Platinum Notes' OutputFolder (backed up, restored by -TearDown).

Permission once is not permission always -- ask again next session.
Everything else here is safe unasked: -Setup, -Report, -TearDown, diagnose-clicks.ps1.

Read docs/handoff-2026-09-22-pn-live-drive.md, then:
  .\drive-pn-live.ps1 -Drive -OperatorApproved
'@
    }
    if (-not (Test-Path -LiteralPath $paths.Config)) {
        throw "No fixture at $fx. Run -Setup first."
    }
    $inv = @(Get-ChildItem -LiteralPath $paths.Completed -Directory -Recurse -ErrorAction SilentlyContinue |
             Where-Object { @(Get-ChildItem -LiteralPath $_.FullName -File -ErrorAction SilentlyContinue).Count -gt 0 })
    Write-Note "fixture holds $($inv.Count) album directory(ies)"
    if ($inv.Count -eq 0) { throw "The fixture's completed tree is empty. Re-run -Setup." }

    $pre = & $mod { param($p) Test-PnApplicationConfig -Config (Get-PnConfig -Path $p) } $paths.Config
    if (-not $pre.Ok) {
        foreach ($i in $pre.Issues) { Write-Bad $i }
        throw 'The application preflight would refuse this batch. Fix the above (see -SetPnOutputFolder) and retry.'
    }
    Write-Ok 'application preflight passes'

    Write-Host ''
    Write-Host '  Platinum Notes is about to take over the screen. Do not move the mouse,' -ForegroundColor Yellow
    Write-Host '  do not move or resize its window, and do not reconnect an RDP session.' -ForegroundColor Yellow
    Write-Host ''
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    # MaxTicks 1: one pass of the watcher loop, which is one batch end to end. Local
    # transfer, so no SSH; Real worker, which is the entire point.
    Start-PnPipeline -ConfigPath $paths.Config -TransferKind Local -WorkerKind Real -MaxTicks 1
    Write-Host "`nbatch returned after $($sw.Elapsed)" -ForegroundColor Cyan
    Write-Host "Now run:  .\drive-pn-live.ps1 -Report" -ForegroundColor Cyan
    exit 0
}

# --- report ----------------------------------------------------------------------
# Answers section 13's questions mechanically, so the drive's value does not depend on whoever
# reads the log noticing the right four lines.
if ($Report) {
    if (-not (Test-Path -LiteralPath $paths.Config)) { throw "No fixture at $fx." }
    $cfg = & $mod { param($p) Get-PnConfig -Path $p } $paths.Config
    $logDir = Join-Path $paths.Root 'logs'
    $log = @(Get-ChildItem -LiteralPath $logDir -Filter '*.log' -ErrorAction SilentlyContinue |
             ForEach-Object { Get-Content -LiteralPath $_.FullName })

    Write-Head 'Item 1 -- does Get-PnAppErrorLogPath find PN''s error log?'
    $found = & $mod { param($c) Get-PnAppErrorLogPath -Config $c } $cfg
    if ($found) {
        Write-Ok "FOUND: $found"
        Write-Note ("size {0} KB, last written {1}" -f [math]::Round((Get-Item $found).Length / 1KB, 1), (Get-Item $found).LastWriteTime)
    }
    else {
        Write-Bad 'NOT FOUND -- the feature no-ops on this box. The five probed paths are:'
        $exeDir = Split-Path -Parent $cfg.PnExePath
        foreach ($p in @((Join-Path $exeDir 'PlatinumNotesErrorLog.xml'),
                         (Join-Path $env:LOCALAPPDATA 'Platinum Notes\PlatinumNotesErrorLog.xml'),
                         (Join-Path $env:LOCALAPPDATA 'Mixed In Key\Platinum Notes\PlatinumNotesErrorLog.xml'),
                         (Join-Path $env:APPDATA 'Platinum Notes\PlatinumNotesErrorLog.xml'),
                         (Join-Path $env:APPDATA 'Mixed In Key\Platinum Notes\PlatinumNotesErrorLog.xml'))) {
            Write-Note "  $p"
        }
        Write-Note 'If PN wrote a log SOMEWHERE ELSE, that path is the finding: set PnErrorLogPath,'
        Write-Note 'and add its directory to Get-PnAppErrorLogPath''s candidate list.'
    }

    Write-Head 'Items 2 and 5 -- does the parser understand the live log, and did licensing fire?'
    # Get-PnAppFailureIndex returns { Files; Licensing; Read }. `Read` distinguishes
    # "no log" from "a log the parser could not understand", which is the whole question.
    # No -Since here on purpose: the window is for the production caller, and this wants
    # to know whether ANY event in the live file parses at all.
    try {
        $idx = & $mod { param($c) Get-PnAppFailureIndex -Config $c } $cfg
        if (-not $idx.Read) {
            Write-Bad 'Read=False -- no log was found or parsed. Item 2 is unanswerable until item 1 is.'
        }
        else {
            $n = @($idx.Files.Keys).Count
            if ($n -gt 0) { Write-Ok "Read=True, and the parser recognised $n file(s) in permanent-failure classes" }
            else {
                Write-Ok 'Read=True -- the log parsed'
                Write-Note "0 permanent-class files. Legitimate if PN logged nothing reproducible; but if the log is"
                Write-Note "non-empty and this is 0, compare its event shape against PlatinumNotesErrorLog.xml in the repo."
            }
            Write-Note "Licensing = $($idx.Licensing)  (item 5: False is correct on a licensed box)"
        }
    }
    catch { Write-Bad "Get-PnAppFailureIndex THREW: $($_.Exception.Message)" }

    Write-Head 'Item 3 -- did the temp sweep find PN''s intermediates?'
    $swept = @($log | Where-Object { $_ -match 'swept \d+ abandoned' })
    if ($swept.Count -gt 0) { $swept | ForEach-Object { Write-Ok $_.Trim() } }
    else {
        Write-Bad 'no `swept N abandoned Platinum Notes temp file(s)` line -- the sweep found nothing or never ran.'
        Write-Note 'Zero is a legitimate answer for a 2-album batch. If PN''s temp dir is elsewhere, set PnTempRoot.'
    }

    Write-Head 'Item 5 -- what the LOG said about licensing (the index answered above)'
    $lic = @($log | Where-Object { $_ -match '(?i)licen[cs]' })
    if ($lic.Count -eq 0) { Write-Ok 'no licensing lines -- correct for a healthy licensed run' }
    else { $lic | ForEach-Object { Write-Bad $_.Trim() } }

    Write-Head 'Item 6 -- THE DESTRUCTIVE PATH. Did anything get condemned?'
    $perm = @($log | Where-Object { $_ -match 'Platinum Notes reported:|failed for the same reason twice|condemn' })
    if ($perm.Count -eq 0) { Write-Ok 'nothing was marked permanent or condemned' }
    else {
        $perm | ForEach-Object { Write-Bad $_.Trim() }
        Write-Note 'READ EVERY ONE. These delete albums. A human must agree each was unrecoverable.'
    }

    Write-Head 'The MAX_PATH guard'
    $mp = @($log | Where-Object { $_ -match 'quarantin' -and $_ -match '(?i)path|length|260' })
    if ($mp.Count -eq 0) { Write-Ok 'no album was quarantined for path length' }
    else { $mp | ForEach-Object { Write-Bad $_.Trim() } }

    Write-Head 'The batch itself'
    $manifests = @(Get-ChildItem -LiteralPath (Join-Path $paths.Root 'batches') -Filter 'manifest.json' -Recurse -ErrorAction SilentlyContinue)
    foreach ($m in $manifests) {
        $j = Get-Content -Raw -LiteralPath $m.FullName | ConvertFrom-Json
        Write-Note "batch $($j.BatchId): phase=$($j.Phase) abandoned=$($j.Abandoned)"
        @($j.Albums) | Group-Object Status | ForEach-Object { Write-Note "  $($_.Count) x $($_.Name)" }
        foreach ($a in @($j.Albums)) {
            Write-Note ("  {0,-45} tracks={1} shipped={2}" -f $a.RelPath, $a.TrackCount, [bool]$a.ShippedTo)
        }
    }
    Write-Head 'Trees'
    foreach ($pair in @(@{ N = 'source (should be EMPTY -- Pull deletes)'; P = $paths.Completed },
                        @{ N = 'destination (should hold the mastered albums)'; P = $paths.Dest },
                        @{ N = 'PN input staging (should be empty after Housekeep)'; P = $PnInputDir },
                        @{ N = 'PN output (should be empty after Collect+Housekeep)'; P = $PnOutputDir })) {
        $c = @(Get-ChildItem -LiteralPath $pair.P -File -Recurse -Force -ErrorAction SilentlyContinue).Count
        Write-Note ("{0,-48} {1} file(s)" -f $pair.N, $c)
    }
    Write-Head 'Errors worth reading in full'
    @($log | Where-Object { $_ -match "`tERROR`t|`tWARN`t" }) | ForEach-Object { Write-Host "  $($_.Trim())" }
    exit 0
}

# --- setup -----------------------------------------------------------------------
Write-Head 'Fixture'
if (-not $SourceRoot) {
    $repo = Split-Path -Parent (Split-Path -Parent $here)
    $SourceRoot = Join-Path $repo 'test-environment\media\completed'
}
if (-not (Test-Path -LiteralPath $SourceRoot)) { throw "SourceRoot not found: $SourceRoot" }
Write-Note "copying from $SourceRoot (read-only)"

foreach ($d in @($paths.Completed, $paths.Dest, $paths.Root, $PnInputDir, $PnOutputDir)) {
    New-Item -ItemType Directory -Path $d -Force | Out-Null
}

# Smallest albums first: a PN pass is real time, and two albums answer section 13 as well as
# twenty. Real music only -- a 5s synthetic tone reliably fails in PN with "Error".
$leaves = @(Get-ChildItem -LiteralPath $SourceRoot -Directory -Recurse -ErrorAction SilentlyContinue |
            ForEach-Object {
                $files = @(Get-ChildItem -LiteralPath $_.FullName -File -ErrorAction SilentlyContinue |
                           Where-Object { $_.Extension -in '.flac', '.mp3', '.m4a', '.aiff', '.aif', '.wav' })
                if ($files.Count -gt 0) {
                    [PSCustomObject]@{
                        Dir = $_.FullName; Tracks = $files.Count
                        Bytes = [long](($files | Measure-Object -Property Length -Sum).Sum)
                        Rel = $_.FullName.Substring($SourceRoot.TrimEnd('\').Length + 1)
                    }
                }
            } | Sort-Object Bytes)
if ($leaves.Count -eq 0) { throw "No albums with audio under $SourceRoot" }

$take = @($leaves | Select-Object -First $Albums)
foreach ($a in $take) {
    $dst = Join-Path $paths.Completed $a.Rel
    New-Item -ItemType Directory -Path $dst -Force | Out-Null
    Copy-Item -LiteralPath (Join-Path $a.Dir '*') -Destination $dst -Force
    Write-Ok ("copied {0}  ({1} tracks, {2} MB)" -f $a.Rel, $a.Tracks, [math]::Round($a.Bytes / 1MB, 1))
}

# --- the config ------------------------------------------------------------------
# NtfyUrl is deliberately blank: a live drive must not page anyone.
$cfgText = @"
@{
    # Generated by drive-pn-live.ps1. Disposable; everything here is under the fixture
    # root except PnInputDir/PnOutputDir, which are short on purpose (MAX_PATH).
    Root        = '$($paths.Root)'
    PnExePath   = '$exe'
    PnInputDir  = '$PnInputDir'
    PnOutputDir = '$PnOutputDir'

    # NOT BLANK, AND NOT REAL. Get-PnConfig REQUIRES a non-empty NtfyUrl (it is in the
    # \$required list), so a live drive cannot simply blank it -- but it must not page
    # anybody either. Port 9 on loopback is the discard port: the connection is refused
    # immediately, Send-PnNotification catches it and writes one warning, and nothing
    # leaves the box. Every 'ntfy notification failed' warning in the log is EXPECTED.
    NtfyUrl            = 'http://127.0.0.1:9/pn-live'
    NtfyTimeoutSeconds = 2

    # Local seam: no SSH, no download server. The subject of this drive is Platinum
    # Notes, not the transfer.
    Sources = @(
        @{ Name = '$SourceName'; CompletedPath = '$($paths.Completed)'; LocalCompletedRoot = '$($paths.Completed)' }
    )
    Destination = @{ MusicDownloadPath = '$($paths.Dest)'; LocalMusicDownloadRoot = '$($paths.Dest)' }

    BatchTargetTracks    = 5000
    BatchMaxGB           = 500
    CleanEmptySourceDirs = `$true
    # Leave the MAX_PATH guard ON. If it quarantines something, that IS a finding.
    MaxOutputPathLength  = 260
}
"@
[IO.File]::WriteAllText($paths.Config, $cfgText, (New-Object System.Text.UTF8Encoding($false)))
Write-Ok "wrote $($paths.Config)"

# --- Platinum Notes' own settings ------------------------------------------------
Write-Head "Platinum Notes"
if (-not (Test-Path -LiteralPath $exe)) { Write-Bad "no Platinum Notes at $exe"; exit 1 }
Write-Ok "installed: $((Get-Item $exe).VersionInfo.FileVersion)"

$ucPath = & $mod { Get-PnUserConfigPath }
Write-Note "user.config: $ucPath"
$settings = & $mod { param($p) Get-PnApplicationSetting -Config (Get-PnConfig -Path $p) } $paths.Config
foreach ($k in @('OutputFolder', 'OutputFormat', 'OutputBitrate', 'MirrorInputFolderStructure', 'SameFolder', 'OverwriteFiles', 'CurrentTemplatePath')) {
    if ($settings.ContainsKey($k)) { Write-Note ("{0,-27} = {1}" -f $k, $settings[$k]) }
}

if ($SetPnOutputFolder) {
    if (@(Get-Process -Name 'Platinum Notes' -ErrorAction SilentlyContinue).Count -gt 0) {
        Write-Bad 'Platinum Notes is running; close it before -SetPnOutputFolder (it rewrites user.config on exit).'
    }
    elseif (-not $ucPath) { Write-Bad 'no user.config found to edit; set OutputFolder in the Personalize tab instead.' }
    else {
        $orig = [string]$settings['OutputFolder']
        if (-not (Test-Path -LiteralPath $paths.PnBackup)) {
            Copy-Item -LiteralPath $ucPath -Destination $paths.PnBackup -Force
            [IO.File]::WriteAllText($paths.Original, $orig)
            Write-Ok "backed up user.config, recorded original OutputFolder '$orig'"
        }
        $x = [xml][IO.File]::ReadAllText($ucPath)
        $n = $x.SelectSingleNode("//setting[@name='OutputFolder']/value")
        if ($null -eq $n) { Write-Bad 'no OutputFolder setting in user.config; use the Personalize tab.' }
        else {
            $n.InnerText = $PnOutputDir
            $x.Save($ucPath)
            Write-Ok "set Platinum Notes' OutputFolder to $PnOutputDir"
            $settings = & $mod { param($p) Get-PnApplicationSetting -Config (Get-PnConfig -Path $p) } $paths.Config
        }
    }
}

Write-Head 'Preflight (the check that refuses a Real batch)'
$pre = & $mod { param($p, $s) Test-PnApplicationConfig -Config (Get-PnConfig -Path $p) -Settings $s } $paths.Config $settings
if ($pre.Ok) { Write-Ok 'passes -- a Real batch would be allowed to start' }
else {
    foreach ($i in $pre.Issues) { Write-Bad $i }
    Write-Note 'Fix with -SetPnOutputFolder, or set it in PN''s Personalize tab.'
}

Write-Head "Where section 13 item 1 stands right now"
$logNow = & $mod { param($p) Get-PnAppErrorLogPath -Config (Get-PnConfig -Path $p) } $paths.Config
if ($logNow) { Write-Ok "Get-PnAppErrorLogPath finds: $logNow" }
else {
    Write-Note 'Get-PnAppErrorLogPath finds NOTHING on this box yet -- which is the open question.'
    Write-Note 'After the drive, re-run this and see whether a log appeared in one of the probed paths.'
}

Write-Head 'Next'
Write-Host "  1. .\diagnose-clicks.ps1 -Launch     # READ-ONLY: where would the clicks land?"
Write-Host "  2. .\drive-pn-live.ps1 -Drive        # needs the console, hands off the mouse"
Write-Host "  3. read $($paths.Root)\logs\*.log and $($paths.Root)\batches\*\manifest.json"
Write-Host "  4. .\drive-pn-live.ps1 -TearDown"
Write-Host ""
Write-Host "  Full instructions, what to look for, and how to fix what it finds:" -ForegroundColor Cyan
Write-Host "  docs/handoff-2026-09-22-pn-live-drive.md" -ForegroundColor Cyan
