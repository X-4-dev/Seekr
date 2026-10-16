<#
.SYNOPSIS
    Runs Measure-PnMutationCoverage.ps1 so you can SEE it running, and refuses the three
    setups that silently produce a wrong answer.

.DESCRIPTION
    The harness is a long job: 387 mutations took 3h05m on 2026-10-16. This runs it,
    records one timestamped line per mutation, and answers "how far in, how fast, when
    will it be done" from another shell while it works.

    SINCE 2026-10-16 THE HARNESS ALSO PRINTS ITS OWN PROGRESS: one plain line per mutation
    as it starts ("[ 57/388] 09:12:40  elapsed 0h42m  eta 11:05  <name>  [<file>]") and a
    "mutations finished" line, so a run started WITHOUT this wrapper is no longer a black
    box. Those lines land in the harness log tee'd below. This wrapper is still the way to
    run it: the four guards are the reason, and -Report reads its own progress file.

    It is a wrapper, not a second harness: every verdict still comes from
    Measure-PnMutationCoverage.ps1, unchanged. What this adds is progress, and four
    guards, all four of which come from runs that were actually lost.

    WHY PROGRESS NEEDED A WRAPPER (until 2026-10-16). The harness's only per-mutation
    progress was `Write-Progress`, which is a progress stream: it never lands in a
    redirected file, so a backgrounded run was a black box for its whole duration.
    Handoff §14f-ii reads the WORKING TREE instead -- the mutation under test is on disk,
    so `git diff` names it -- correct, but it spends a `git` call per check and the
    harness runs its own `git status` at the start and the end.

    Here, `Write-Progress` is shadowed by a `function global:Write-Progress`. Functions
    outrank cmdlets in command resolution and a child script inherits the global scope, so
    the harness's own calls land in a file, which -Report reads. That still works, and
    stays: -Report's rate and ETA come from it.

    THE FOUR GUARDS.

    1. `$ErrorActionPreference` MUST be 'Continue'. This one cost a full 90-minute run on
       2026-09-22 (handoff §14v-iv). Several mutations work by DELETING an
       `-ErrorAction Stop` from a call; under a process-level 'Stop' the error terminates
       anyway, the mutation becomes unobservable, and it reports as a SURVIVOR that no
       test could ever kill. Measured, same commit, same tests, one line apart: CLEAN
       without it, GAPS ABOVE with it. It is wrong in BOTH directions -- it can equally
       make an unrelated non-terminating error terminate a test, which reports as a KILL
       and hides a real survivor -- so a contaminated run cannot be partly salvaged.

       This does not contradict `Config.ps1:9`. A MODULE-LOCAL preference genuinely does
       not reach `Import-PowerShellDataFile`, which is why the call-site parameter is the
       right fix; a PROCESS-LEVEL one does. The harness's own `$ErrorActionPreference` at
       `:143` and `PnPipeline.psm1:1`'s are module/script scope and are in force during
       the successful kills, so neither is the hazard. Only the session's is.

    2. Git Bash must be found, or 60 tests silently SKIP and every mutation on the claim
       and ship shell seams goes unkilled for a reason that has nothing to do with the
       code. Found the way the tests find it (Get-PnTestBash), and only GIT Bash counts:
       until 2026-10-16 any bash.exe on PATH passed, including WSL's System32\bash.exe. DEPLOY.md's prerequisites still do not mention Git.

    3. Windows PowerShell 5.1, not pwsh 7 -- four child-process tests fail under 7 for
       launcher reasons unrelated to the code, which would read as kills.

    4. The anchors are checked FIRST, read-only and in about a second. An orphaned anchor
       cannot be expressed as a mutation, so it is neither a kill nor a survivor; finding
       that out hours in is the expensive way. This also yields the mutation TOTAL,
       so the count is never hardcoded here and cannot rot as the list grows.

    AND ONE THING IT CLEANS UP AFTER. Sources are restored in a `finally`, which a process
    kill skips -- stopping a run mid-mutation leaves BROKEN CODE in the working tree
    (measured: `PnErrors.ps1` holding `if ($true) {`). The harness's own "files the mutated
    code left behind" report never prints in that case, because it never gets that far. On
    the way out, however it exits, this re-checks the tree and says so loudly.

.PARAMETER Only
    Passed straight through: a regex over mutation NAMES. The anchor preflight is filtered
    the same way, so the reported total matches the subset actually being run.

.PARAMETER Report
    Print progress for the run in flight and exit, changing nothing. Safe from another
    shell at any time, including after a run has finished.

.PARAMETER ProgressPath
    Where the per-mutation lines go. NOT under tools\pn-pipeline by default, and do not put
    it there: the harness compares `git status` over that directory before and after
    (`:314`, `:1297`) to report what the mutated code left behind, and a file created
    during the run shows up in the second listing only -- a false positive on the one
    report that catches real damage.

.PARAMETER LogPath
    Where the harness's own output is tee'd.

.EXAMPLE
    .\Watch-PnMutationRun.ps1
    The full sweep, about three hours (387 mutations took 3h05m on 2026-10-16). Needs a
    clean tree.

.EXAMPLE
    .\Watch-PnMutationRun.ps1 -Report
    From a second shell: how far in, how fast, and when it will finish.

.EXAMPLE
    .\Watch-PnMutationRun.ps1 -Only 'null reference'
    One mutation, in the same process shape a full run uses -- which is what tells a real
    survivor from one the wrapper caused.
#>
[CmdletBinding()]
param(
    [string]$Only,
    [switch]$Report,
    [string]$ProgressPath = (Join-Path $env:TEMP 'pn-mutation-progress.tsv'),
    [string]$LogPath      = (Join-Path $env:TEMP 'pn-mutation-run.log')
)

# DELIBERATELY NOT SETTING $ErrorActionPreference. See guard 1 in .DESCRIPTION -- setting
# it here is the exact defect this script exists to prevent.

$here = $PSScriptRoot
$harness = Join-Path $here 'Measure-PnMutationCoverage.ps1'

function Write-Head { param([string]$T) Write-Host "`n== $T ==" -ForegroundColor Cyan }
function Write-Ok   { param([string]$T) Write-Host "  ok    $T" -ForegroundColor Green }
function Write-Bad  { param([string]$T) Write-Host "  FAIL  $T" -ForegroundColor Red }
function Write-Note { param([string]$T) Write-Host "  note  $T" }

# ---------------------------------------------------------------- reporting ------------
function Show-PnMutationProgress {
    param([string]$Path)

    if (-not (Test-Path -LiteralPath $Path)) {
        Write-Bad "No progress file at '$Path'. Nothing has been run, or -ProgressPath differs."
        return
    }

    # EVERY LINE IS UNTRUSTED. This file is appended to by another process, so a read can
    # land mid-write, and the first line carries a BOM. Parse defensively: a row that does
    # not start with a timestamp is not a row.
    $lines = @(Get-Content -LiteralPath $Path -ErrorAction SilentlyContinue)
    $total = 0
    $hdr = $lines | Where-Object { $_ -like '*#total*' } | Select-Object -First 1
    if ($hdr) { $total = [int](($hdr -split "`t")[1]) }

    # The '<completed>' line is the harness's own finally firing, so it is the only honest
    # end time -- the last mutation's START would understate the run by that mutation plus
    # the full-suite pass the harness makes afterwards for the unkillable-tests report.
    $endLine  = $lines | Where-Object { $_ -like '*<completed>*' } | Select-Object -First 1
    $finished = [bool]$endLine
    $endAt    = $null
    if ($finished -and ($endLine -match '^\d{4}-\d\d-\d\dT')) {
        $endAt = [datetime]::Parse(($endLine -split "`t")[0], $null, 'RoundtripKind').ToUniversalTime()
    }

    # One line per mutation START, so the last one is in flight rather than finished.
    $rows = @($lines | Where-Object { $_ -match '^\d{4}-\d\d-\d\dT' -and $_ -notlike '*<completed>*' })
    if ($rows.Count -eq 0) { Write-Note 'Anchor preflight or startup -- no mutation has begun yet.'; return }

    # The last STARTED mutation is still running unless the harness signalled completion.
    $done   = if ($finished) { $rows.Count } else { $rows.Count - 1 }
    $first  = [datetime]::Parse(($rows[0]  -split "`t")[0], $null, 'RoundtripKind').ToUniversalTime()
    $latest = [datetime]::Parse(($rows[-1] -split "`t")[0], $null, 'RoundtripKind').ToUniversalTime()
    $now    = [datetime]::UtcNow

    Write-Host ("COMPLETED: {0}{1}" -f $done, $(if ($total) { " of $total  ($([math]::Round(100.0*$done/$total,1))%)" } else { '' }))
    if (-not $finished) { Write-Host ("IN FLIGHT: " + ($rows[-1] -split "`t")[2]) }
    $endMark = if ($endAt) { $endAt } elseif ($finished) { $latest } else { $now }
    Write-Host ("ELAPSED:   " + [string]::Format('{0:hh\:mm\:ss}', ($endMark - $first)))

    if ($done -lt 1 -or $endMark -le $first) { return }
    $cum = $done / [math]::Max(($endMark - $first).TotalMinutes, 0.0001)
    Write-Host ("RATE:      {0} mutations/min ({1}s each, cumulative)" -f `
        [math]::Round($cum, 2), [math]::Round((($endMark - $first).TotalSeconds / $done), 1))

    if ($finished) { Write-Ok 'Run finished -- the verdict is at the end of the log, not here.'; return }

    # THE RATE IS NOT FLAT, so the cumulative average reads early for the whole run.
    # Measured across one sweep: 5.67 -> 3.42 -> 2.74 mutations/min over successive
    # 20-minute windows. The early blocks carry targeted `Tests=` sets; the later ones run
    # the full file set. Quote the recent window too and drive the ETA off the SLOWER.
    $recent = $cum
    if ($done -gt 40) {
        $w = [math]::Min(40, $done)
        $wFirst = [datetime]::Parse(($rows[-1 - $w] -split "`t")[0]).ToUniversalTime()
        if (($latest - $wFirst).TotalMinutes -gt 0) { $recent = $w / ($latest - $wFirst).TotalMinutes }
        Write-Host ("RECENT:    {0} mutations/min over the last {1}" -f [math]::Round($recent, 2), $w)
    }

    if ($total) {
        $left = $total - $done
        $eta  = $now.AddMinutes($left / [math]::Max([math]::Min($cum, $recent), 0.0001))
        Write-Host "REMAINING: $left"
        Write-Host ("ETA:       {0}Z -- in {1} min (local {2})" -f `
            $eta.ToString('yyyy-MM-dd HH:mm'), [math]::Round(($eta - $now).TotalMinutes), $eta.ToLocalTime().ToString('HH:mm'))
    }
}

if ($Report) { Show-PnMutationProgress -Path $ProgressPath; return }

# ---------------------------------------------------------------- guards ---------------
Write-Head 'Preflight'

# 1. The one that voids the run. Read from this scope, so it reflects the session's value.
if ($ErrorActionPreference -ne 'Continue') {
    throw ("Refusing to run: `$ErrorActionPreference is '$ErrorActionPreference', not 'Continue'. " +
           "Mutations that delete an -ErrorAction Stop become unobservable under a process-level " +
           "'Stop' and report as survivors no test can kill -- and the same contamination can fake " +
           "a KILL and hide a real survivor, so the whole run would be void. Start a fresh shell " +
           "and do not set it. See handoff-2026-09-21 section 14v-iv.")
}
Write-Ok "`$ErrorActionPreference is 'Continue'"

# 3 before 2, because the host is the cheaper thing to be wrong about.
if ($PSVersionTable.PSEdition -eq 'Core') {
    throw ("Refusing to run under PowerShell $($PSVersionTable.PSVersion) (Core). Four child-process " +
           "tests fail under 7 for launcher reasons unrelated to the code, which would read as kills. " +
           "Use Windows PowerShell 5.1: powershell.exe -NoProfile -File .\Watch-PnMutationRun.ps1")
}
Write-Ok "Windows PowerShell $($PSVersionTable.PSVersion)"

# 2. Git Bash, or 60 tests vanish and take the claim/ship seam coverage with them.
# Asks the SAME function the tests use, so the guard and the tests cannot disagree. It used
# to accept any bash.exe on PATH -- on a box with WSL, C:\Windows\System32\bash.exe, which
# is not Git Bash -- so with Git missing the guard passed. The tests find bash themselves;
# PATH is not touched.
. (Join-Path $PSScriptRoot 'tests\ClaimTestHelpers.ps1')
$testBash = Get-PnTestBash
if ($null -eq $testBash) {
    throw ("Refusing to run: Git Bash not found (any other bash.exe, such as WSL's, does not count). " +
           "60 tests would SKIP rather than fail -- the only behavioural coverage of the production " +
           "claim and ship seams -- and every mutation watching them would go unkilled for a reason " +
           "that is not about the code. Install Git for Windows.")
}
Write-Ok "Git Bash: $testBash"

# 4. Anchors, read-only, ~1s, and it gives us the total without hardcoding it.
$anchorArgs = @{ CheckAnchors = $true }
if ($Only) { $anchorArgs['Only'] = $Only }
# `*>&1`, NOT `2>&1`. The harness reports anchors with Write-Host, which goes to the
# INFORMATION stream (5.0+), not to output or error -- with `2>&1` the summary line never
# reaches $anchorOut, the regex below finds nothing, and this guard rejects a perfectly
# good tree. Caught the first time this script was run end to end.
$anchorOut = @(& $harness @anchorArgs *>&1 | ForEach-Object { [string]$_ })
$m = [regex]::Match(($anchorOut -join "`n"), 'all (\d+) anchors match exactly once')
if (-not $m.Success) {
    $anchorOut | ForEach-Object { Write-Host "  $_" }
    throw ("Refusing to run: not every anchor matches exactly once. An orphaned anchor cannot be " +
           "expressed as a mutation, so it is neither a kill nor a survivor -- and finding that out " +
           "hours in is the expensive way. Fix the anchors first (see handoff section 15b).")
}
$total = [int]$m.Groups[1].Value
Write-Ok "all $total anchors match exactly once"

# ---------------------------------------------------------------- the run --------------
Set-Content -LiteralPath $ProgressPath -Value ("#total`t$total") -Encoding UTF8
Add-Content -LiteralPath $ProgressPath -Value "#utc`tpercent`tstatus" -Encoding UTF8
$env:PN_PROGRESS_FILE = $ProgressPath

# The shadow. Global, so the harness resolves to it; tolerant of every call shape it uses.
function global:Write-Progress {
    [CmdletBinding()]
    param(
        [Parameter()][string]$Activity,
        [Parameter()][string]$Status,
        [Parameter()][int]$PercentComplete = -1,
        [Parameter()][switch]$Completed,
        [Parameter(ValueFromRemainingArguments = $true)]$Rest
    )
    $text = if ($Completed) { '<completed>' } else { $Status }
    Add-Content -LiteralPath $env:PN_PROGRESS_FILE -Encoding UTF8 `
        -Value ([datetime]::UtcNow.ToString('o') + "`t" + $PercentComplete + "`t" + $text)
}

Write-Head "Running $total mutation(s)"
Write-Note "progress: .\Watch-PnMutationRun.ps1 -Report"
Write-Note "log:      $LogPath"
if (-not $Only) { Write-Note 'expect about three hours (3h05m for 387 on 2026-10-16); the rate falls as it goes' }

$runArgs = @{}
if ($Only) { $runArgs['Only'] = $Only }
$startedAt = [datetime]::UtcNow
try {
    "START_UTC: $($startedAt.ToString('o'))" | Tee-Object -FilePath $LogPath | Out-Null
    & $harness @runArgs *>&1 | Tee-Object -FilePath $LogPath -Append
}
finally {
    Remove-Item -LiteralPath 'function:global:Write-Progress' -ErrorAction SilentlyContinue
    "END_UTC: $([datetime]::UtcNow.ToString('o'))" | Add-Content -LiteralPath $LogPath

    # THE CLEAN-UP THE HARNESS CANNOT DO FOR ITSELF. Its restore is in a `finally`, which a
    # process kill skips, and its own strayed-files report never prints on that path.
    Write-Head 'Tree check'
    $dirty = @(& git -C $here status --porcelain -- $here 2>$null)
    if ($dirty.Count -eq 0) { Write-Ok 'working tree clean -- every source restored' }
    else {
        Write-Bad 'THE TREE IS NOT CLEAN. Mutated source may still be on disk:'
        $dirty | ForEach-Object { Write-Host "    $_" -ForegroundColor Yellow }
        Write-Note 'If this run was interrupted, recover with:  git checkout -- tools/pn-pipeline/'
        Write-Note 'If it finished, read its own "files the mutated code left behind" report first --'
        Write-Note 'broken code RUNS during a sweep, and it writes things. Never commit blind.'
    }
    Write-Note ("elapsed: " + [string]::Format('{0:hh\:mm\:ss}', ([datetime]::UtcNow - $startedAt)))
}
