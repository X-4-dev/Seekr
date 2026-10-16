<#
    .SYNOPSIS
        Measures how much of the pipeline's behaviour the tests are actually watching.

        SCOPE, kept honest: **388 mutations across 36 files** at 2.53.1, heaviest first --
        Phases 37, Quarantine 36, Transfer 35, Start-PnPipeline 24, ClaimFlow 24, Budget 22,
        PnWorker 23, Batch 17, Fleet 14, Atomic 13, Disk 13, StatusVerdict 11,
        Reconnect-PnConsole 10, Claims 9, Invoke-PnCommand 9, State 8, Config 8, PnErrors 8,
        AlbumDelete 8, ConfigReload 6, Albums 6, Logging 6, ClaimsLocal 5, WatcherProcess 5,
        pn-control 5, AssembleState 4, Safety 4, ClaimsRemote 3, Ownership 3, PnTemp 3,
        PnUi 2, Brake 2, Verify 2, drive-pn-live 1, Progress 1, Register-PnReconnectTask 1.

        DO NOT TRUST THIS PARAGRAPH. It has been wrong four times: it began as
        disk-headroom/quarantine/condemned-sweep only, then said "213 across 18", then
        "231 across 22", then "239 across 24", then "266 across 27" -- each figure true
        when written and stale within a day. **`-CheckAnchors` prints the real total in
        about a second and runs on a dirty tree; count files by RESOLVED PATH.**
        `.\Measure-PnMutationAudit.ps1` does both and eight other checks, read-only, in
        about a second -- run it whenever you add mutations and always before quoting a
        count. It fails the run on drift.

        The count drifts because the natural moment to update it -- adding a mutation -- is
        not the moment anyone reads it. If you add mutations for another file, say so here
        anyway.

        THE CLAIM SEAMS, and a correction. `Private\ClaimsLocal.ps1` and
        `Private\ClaimsRemote.ps1` are the two hand-kept parallel implementations of the
        same 13 claim methods, so a divergence between them is the one thing a
        presence-only contract test cannot catch. This docstring, and the 2026-09-21
        review that quoted it, both said they had "zero mutations". THAT WAS NEVER TRUE:
        each already had exactly one, under $LO and $CR. 2.45.0 added three more to
        ClaimsLocal and two to ClaimsRemote, so the real figures are FOUR and THREE.

        THE ALIASES ARE WHY THE FALSE CLAIM SURVIVED, and they are now GONE. 2.45.0 added
        a SECOND variable for each of those two files -- $CLO beside the existing $LO, and
        $CRE beside $CR -- so a grep for either name found half that file's mutations and
        confirmed whatever the reader already believed. **Collapsed 2026-09-22: one
        variable per file. Count by resolved PATH, never by variable name.**

        The 2.45.0 mutations are killed by `tests\ClaimSeamParity.Tests.ps1`, which asserts
        the two seams AGREE rather than merely both having the methods
        (`ClaimContract.Tests.ps1` checks only existence, and is kept for that).

        REMAINING BLIND SPOTS -- module files with ZERO mutations, listed so they are not
        rediscovered one at a time, with what their tests actually name:

            PnUi           328 lines, 3 of 7 functions named in tests
            Heartbeat      231 lines, 6 of 7
            Prune          218 lines, 1 of 4   <-- thinnest real gap left
            Notify         149 lines, 6 of 6
            PnAppConfig    137 lines, 3 of 4
            CollisionRate  111 lines, 1 of 1
            VerifyTransfer  39 lines, 1 of 1

        CLEARED 2026-09-22: **Atomic (13), PnWorker (13), Fleet (12).** Progress still has
        exactly one, covering its idle view and nothing else.

        RANK BY CALLERS, NOT BY LINES READ. That is how Atomic was missed for so long:
        273 lines with no dedicated tests, while `Write-PnFileAtomic` is called from twelve
        files and `Read-PnFileWithRetry` from ten, so every piece of pipeline state passed
        through code nothing was watching. By the same lens the next work is NOT in this
        list at all -- it is `Transfer.ps1`, which has 35 mutations but is still §11e's
        first entry, with `New-PnWinScpTransfer` (432 missed commands) and
        `Get-PnPushWork` (160) uncovered.

        Of what is left here, **Prune** and **Heartbeat** are the only two worth a session:
        Prune names one function of four, and Heartbeat is what the watchdog reads. PnUi's
        four uncovered functions are Win32 interop, and two of them click -- a test that
        reached them would move the real mouse, which is why diagnose-clicks.ps1 exists and
        is read-only.

        Fleet is the one worth doing next: it is 552 lines, wholly unreviewed as of the
        2026-09-21 review, and every fleet phase has shipped a defect. PnUi and PnWorker are
        NOT worth chasing -- they are the Windows-bound interop that cannot be unit-tested
        (6.8% and 65.6% line coverage), and their safety net is the operator-run probes
        (`diagnose-clicks.ps1`, `Test-PnUnattendedDesktop.ps1`), not this harness.

    .DESCRIPTION
        A GREEN TEST THAT HAS NEVER BEEN RED IS AN ASSERTION ABOUT NOTHING.

        The quarantine-record tests were written alongside their implementation and passed
        on their first run, so none had ever been observed to fail. Running this found
        three that survived the mutation of the very behaviour they named:

          * "reads the timestamp back as UTC whatever ConvertFrom-Json made of it" never
            executed the [datetime] branch at all. MEASURED 2026-09-12: Windows PowerShell
            5.1's ConvertFrom-Json returns a STRING for an ISO-8601 field, while PowerShell
            7 returns a [datetime] in Local kind. The test fed it a live ConvertFrom-Json
            result, so on 5.1 it only ever exercised the string path -- and deleting the
            .ToUniversalTime() from the datetime path left it green.
          * "reads a fleet entry back to its ORIGINAL RelPath" could not tell the verdict
            from the path, because Move-PnAlbumToFailed derives one from the other and they
            agree for every entry it writes.
          * Nothing at all covered the input+output PAIR requirement, which is what stops
            an album legitimately named 'input' being read as an entry whose parent is the
            artist directory.

        Extending it past the 2.29.0 tests to the pre-existing ones around them found two
        more, because "never been red" is not a property of new tests:

          * "disposes every built transfer, and tolerates being disposed twice" asserted
            only the second half. Two Dispose() calls not throwing is equally true of a
            Dispose that does nothing at all. It now proves the call reached the transfer
            it had built, by disposing one whose EndSourceScan leaves a trace.
          * "allows a ratio above 1.0" used a free-space figure where the default ratio
            refuses too, so it passed whether the ratio was read or not.

        Each mutation breaks one specific behaviour, runs the suites, and records which
        tests died. Two reports come out: mutations that KILLED NOTHING (a behaviour under
        no observation), and tests that NO mutation could kill (an assertion under no
        pressure). Both should be empty. They were, at 95/95, on 2026-09-12.

        THE REPORT CAN LIE IN ONE DIRECTION. A mutation that does not apply -- because the
        source it was written against moved -- proves nothing, and is listed separately
        rather than counted as a pass. Keep it that way: a silently unapplied mutation
        looks exactly like a behaviour nobody broke.

        Line endings are normalised per file before matching. Git stores every .ps1 as LF,
        but core.autocrlf=true checks some working copies out as CRLF -- so a working tree
        holds both -- and a multi-line mutation written with the wrong one silently matches
        nothing, which looks exactly like a mutation that cannot be expressed.

    .NOTES
        THIS EDITS SOURCE FILES IN PLACE and restores them from their original bytes in a
        finally. It refuses to start unless those files are clean in git, so that a crash
        mid-run is always recoverable with `git checkout -- tools/pn-pipeline`.

        Run from tools/pn-pipeline:
            powershell.exe -NoProfile -Command "Import-Module Pester -MinimumVersion 5.0; .\Measure-PnMutationCoverage.ps1"

        Takes about three hours: 387 mutations took 3h05m on 2026-10-16, each running its
        own test files. Prefer .\Watch-PnMutationRun.ps1, which runs this behind four
        preflight guards. Either way, one line per mutation is printed as it starts
        ("[ 57/388] 09:12:40  elapsed 0h42m  eta 11:05  <name>  [<file>]"): if the newest
        line is far older than the spacing between earlier ones, the mutation it names is
        the one that is stuck.
#>
[CmdletBinding()]
param(
    # A regex over mutation NAMES: run only those, e.g. -Only 'budget'. The unkillable-tests
    # report is skipped when set -- it is about $tests as a whole and means nothing for a subset.
    [string]$Only,
    # Read-only: report every anchor that does not match EXACTLY once, then stop. Mutates
    # nothing, so it runs on a dirty tree.
    [switch]$CheckAnchors
)

$ErrorActionPreference = 'Stop'
$mod = $PSScriptRoot

$Q = Join-Path $mod 'Private\Quarantine.ps1'
$AD = Join-Path $mod 'Private\AlbumDelete.ps1'
$SF = Join-Path $mod 'Private\Safety.ps1'
$OW = Join-Path $mod 'Private\Ownership.ps1'
$BR = Join-Path $mod 'Private\Brake.ps1'
$T = Join-Path $mod 'Private\Transfer.ps1'
$C = Join-Path $mod 'Private\Config.ps1'
$P = Join-Path $mod 'Private\Phases.ps1'
$D = Join-Path $mod 'Private\Disk.ps1'
$I = Join-Path $mod 'Public\Invoke-PnCommand.ps1'
$CL = Join-Path $mod 'Private\Claims.ps1'
$CR = Join-Path $mod 'Private\ClaimsRemote.ps1'
$LO = Join-Path $mod 'Private\ClaimsLocal.ps1'
$CF = Join-Path $mod 'Private\ClaimFlow.ps1'
$AL = Join-Path $mod 'Private\Albums.ps1'
$BU = Join-Path $mod 'Private\Budget.ps1'
$SP = Join-Path $mod 'Public\Start-PnPipeline.ps1'
$CT = Join-Path $mod 'pn-control.ps1'
$BT = Join-Path $mod 'Private\Batch.ps1'
$VF = Join-Path $mod 'Private\Verify.ps1'
$ST = Join-Path $mod 'Private\State.ps1'
$AS = Join-Path $mod 'Private\AssembleState.ps1'
$PG = Join-Path $mod 'Private\Progress.ps1'
$RL = Join-Path $mod 'Private\ConfigReload.ps1'
$RC = Join-Path $mod 'Reconnect-PnConsole.ps1'
# The two hand-kept parallel claim seams. They had NO mutations until 2.45.0, which made
# them the one place a divergence between the seams could hide from both this harness and
# the suite -- see tests\ClaimSeamParity.Tests.ps1, which is what kills most of these.
$PT  = Join-Path $mod 'Private\PnTemp.ps1'
$PE  = Join-Path $mod 'Private\PnErrors.ps1'
$RG = Join-Path $mod 'Register-PnReconnectTask.ps1'
# The live-drive harness. It had no tests and no mutations until 2026-09-23, and its
# fixture copy had never once put a file on disk -- see tests\DriveLiveFixture.Tests.ps1.
$DL = Join-Path $mod 'drive-pn-live.ps1'
# The module's model of the watcher PROCESS (Phase C, 2026-09-22). The shape rule, the
# $PID exclusion and the array-unroll trap all moved here out of pn-control.ps1, where
# they were learned from measured defects and covered by nothing.
$WP = Join-Path $mod 'Private\WatcherProcess.ps1'
# The status verdict tree (Phase D, 2026-09-22), moved out of Show-PnState so its ~12
# outcomes cost ~0.12s each in-process instead of ~2.23s in a child powershell.exe.
$SV = Join-Path $mod 'Private\StatusVerdict.ps1'
# The log line's contract, both halves (Phase E, 2026-09-22). Logging.ps1 had no mutations
# at all before this -- it was on the blind-spot list in the SCOPE note above.
$LG = Join-Path $mod 'Private\Logging.ps1'
# Every state file this pipeline keeps is written and read through here -- Write-PnFileAtomic
# from TWELVE files and Read-PnFileWithRetry from TEN -- and it had no dedicated tests and no
# mutations until 2026-09-22. Its docstrings are a list of measured claims; these watch them.
$AT = Join-Path $mod 'Private\Atomic.ps1'
# The two files §11e ranked second and third for "where the next defect is", both with
# substantial tests already written and NO mutations until 2026-09-22 -- so nothing said
# whether those tests were watching anything. PnWorker is the most timing-dependent code
# here; Fleet is wholly unreviewed and memory records a defect in every fleet phase.
$PWK = Join-Path $mod 'Private\PnWorker.ps1'
$FL  = Join-Path $mod 'Private\Fleet.ps1'
# The click scale (2.52.1): the monitor's DPI, not the window's. Its own file, ~2s.
$PUI = Join-Path $mod 'Private\PnUi.ps1'
$tClickScale = @(Join-Path $mod 'tests\PnClickScale.Tests.ps1')
# The mass-quarantine stop (2.52.0) and its retried-album exemption (2.52.2).
$tBatchFail = @(Join-Path $mod 'tests\BatchFailure.Tests.ps1')

# Per-mutation suites for the 2.30.0 claim mutations. They do NOT join $tests, so the
# The 2.45.0 review fixes, and the seam-parity contract that kills the ClaimsLocal /
# ClaimsRemote mutations -- the pair that had no mutations at all before this version.
$tParity = @((Join-Path $mod 'tests\ClaimSeamParity.Tests.ps1'))
$tNew    = @((Join-Path $mod 'tests\ReviewFixes2026-09.Tests.ps1'))
# What the first real fleet gather found, on 2026-09-22 (handoff §14s): the claim tree was
# pruned by two of the three enumeration paths, and a failed commit named no cause.
$tClaimTree = @(Join-Path $mod 'tests\ClaimTreeEnumeration.Tests.ps1')
# Atomic.ps1's contract (2026-09-22). Its own file, because these run in ~4s and there is
# no reason for a mutation over the state-file primitives to wait on the whole set.
$tAtomic = @(Join-Path $mod 'tests\Atomic.Tests.ps1')
# PnWorker.ps1 is exercised from four files, not one: the review's "20 tests" counted only
# PnWorker.Tests.ps1 and understated it. The recovery decision lives in PnAppRestart.
#
# SPLIT IN TWO ON PURPOSE. PnAppRestart and ProcessRecovery are wait-timed, so they pay
# real sleeps on every run; pointing all 13 mutations at all four files made the targeted
# run cost ~32 minutes instead of ~9, for no extra killing power. The wait-loop mutations
# cannot be killed by the recovery tests and the recovery mutations cannot be killed by
# the wait-loop tests, so each group names only the files that can see it.
$tWorkerWait = @((Join-Path $mod 'tests\PnWorker.Tests.ps1'),
                 (Join-Path $mod 'tests\ProcessBeat.Tests.ps1'))
$tWorkerApp  = @((Join-Path $mod 'tests\PnAppRestart.Tests.ps1'),
                 (Join-Path $mod 'tests\ProcessRecovery.Tests.ps1'))
# Fleet.ps1: 83 tests across four files, plus the two that read its output.
$tFleet = @((Join-Path $mod 'tests\Fleet.Tests.ps1'),
            (Join-Path $mod 'tests\FleetAssemble.Tests.ps1'),
            (Join-Path $mod 'tests\FleetRebuild.Tests.ps1'),
            (Join-Path $mod 'tests\FleetPipeline.Tests.ps1'),
            (Join-Path $mod 'tests\MultiSource.Tests.ps1'),
            (Join-Path $mod 'tests\Aggregate.Tests.ps1'),
            # Added 2026-10-16: the overflow-box loop's tests were never in this set.
            (Join-Path $mod 'tests\FleetOverflow.Tests.ps1'))
# original run time and the unkillable-tests report built from $tests are unchanged.
$tShell  = @((Join-Path $mod 'tests\ClaimCommands.Tests.ps1'),
             (Join-Path $mod 'tests\ClaimShell.Tests.ps1'),
             (Join-Path $mod 'tests\ClaimShellRelease.Tests.ps1'))
$tInv    = @(Join-Path $mod 'tests\ClaimInventory.Tests.ps1')
$tRemote = @(Join-Path $mod 'tests\ClaimsRemote.Tests.ps1')
$tLocal  = @(Join-Path $mod 'tests\ClaimsLocal.Tests.ps1')
$tAssem  = @(Join-Path $mod 'tests\AssembleClaims.Tests.ps1')
$tPull   = @((Join-Path $mod 'tests\PullChunks.Tests.ps1'),
             (Join-Path $mod 'tests\TwoPipeline.Tests.ps1'))
# Part B (2.31.0), the exclusive destination. Same arrangement: not in $tests.
$tShip   = @(Join-Path $mod 'tests\ShipExclusive.Tests.ps1')
$tShipSh = @(Join-Path $mod 'tests\ShipShell.Tests.ps1')
$tSweep  = @(Join-Path $mod 'tests\ShipSweep.Tests.ps1')
# The batch budget (2.32.0).
$tBudget = @(Join-Path $mod 'tests\BatchBudget.Tests.ps1')
# Claim refusals: excluded from selection, re-checked on a backoff (2026-09-14).
$tRefusal = @((Join-Path $mod 'tests\ClaimRefusalBackoff.Tests.ps1'),
              (Join-Path $mod 'tests\AssembleClaims.Tests.ps1'))
# The long-path preflight (2.33.0).
$tLongPath = @(Join-Path $mod 'tests\LongPathPreflight.Tests.ps1')
# Pull's verification half, driven against a fake session (2026-09-22).
$tPullWork = @(Join-Path $mod 'tests\PullWork.Tests.ps1')
# Phase C: the module's watcher-process model.
$tWatcherProc = @(Join-Path $mod 'tests\WatcherProcess.Tests.ps1')
# Phase D: the whole verdict matrix, in-process.
$tVerdict = @(Join-Path $mod 'tests\StatusVerdict.Tests.ps1')
$tSafety   = @(Join-Path $mod 'tests\SafetyStop.Tests.ps1')
$tBrake    = @(Join-Path $mod 'tests\DiskBrake.Tests.ps1')
$tOwn      = @(Join-Path $mod 'tests\StagingOwnership.Tests.ps1')
$tMarker   = @(Join-Path $mod 'tests\BatchMarker.Tests.ps1')
$tDelete   = @(Join-Path $mod 'tests\AlbumDelete.Tests.ps1')
$tHouse    = @(Join-Path $mod 'tests\HousekeepOwnership.Tests.ps1')
$tExpected = @(Join-Path $mod 'tests\ExpectedOutputs.Tests.ps1')
$tPause    = @(Join-Path $mod 'tests\BrakePause.Tests.ps1')
$tCollect  = @((Join-Path $mod 'tests\BrakeCollect.Tests.ps1'), (Join-Path $mod 'tests\PnAppErrorLog.Tests.ps1'))
$tGuard    = @(Join-Path $mod 'tests\UpgradeGuard.Tests.ps1')
# §4f / Phase F: the operator-output seam.
$tOperator = @(Join-Path $mod 'tests\OperatorOutput.Tests.ps1')
# Phase E: the log line's contract, both halves. Notify is included because the daily
# summary is the reader that has already been bitten by getting a column wrong.
$tLogLine = @((Join-Path $mod 'tests\LogLine.Tests.ps1'),
              (Join-Path $mod 'tests\Notify.Tests.ps1'))
# The singular WinSCP PullAlbum/PushAlbum, same day, same reason.
$tWinScpVerify = @(Join-Path $mod 'tests\WinScpAlbumVerify.Tests.ps1')
# One selection over every source, oldest first; oversized only into an empty batch (2.35.0).
$tOvershoot = @((Join-Path $mod 'tests\FleetAssemble.Tests.ps1'),
                (Join-Path $mod 'tests\Batch.Tests.ps1'),
                (Join-Path $mod 'tests\Bounded.Tests.ps1'),
                (Join-Path $mod 'tests\Inventory.Tests.ps1'))
# The idle line names other pipelines' claims, logged once per reason (2.36.0).
$tIdle = @((Join-Path $mod 'tests\IdleReason.Tests.ps1'),
           (Join-Path $mod 'tests\TwoPipeline.Tests.ps1'))
# A running watcher reloads config.psd1; startup-built settings wait for a restart (2.39.0).
$tReload = @(Join-Path $mod 'tests\ConfigReload.Tests.ps1')
# The handover ladder: two clicks an attempt, an attempt a minute, for 15 minutes (2.43.0).
$tLadder = @((Join-Path $mod 'tests\ProcessRecovery.Tests.ps1'),
             (Join-Path $mod 'tests\PnAppRestart.Tests.ps1'))
# The RDP reconnect task settles before moving a session (2.42.0).
$tRdp = @(Join-Path $mod 'tests\ReconnectConsole.Tests.ps1')
$tDriveLive = @(Join-Path $mod 'tests\DriveLiveFixture.Tests.ps1')
# The two findings the first live Platinum Notes drive produced (2026-09-23): where PN
# really writes its error log, and a temp sweep that could not execute in production.
$tErrLog    = @(Join-Path $mod 'tests\PnAppErrorLog.Tests.ps1')
$tQueue     = @(Join-Path $mod 'tests\PnQueueReset.Tests.ps1')
$tTempLive  = @((Join-Path $mod 'tests\PnTempSweepLive.Tests.ps1'),
                (Join-Path $mod 'tests\ReviewFixes2026-09.Tests.ps1'))
# `stop` finishes the batch; `stop -Phase` stops at a phase boundary (2.44.0).
$tDrainMode = @((Join-Path $mod 'tests\DrainMode.Tests.ps1'),
                (Join-Path $mod 'tests\DrainMidBatch.Tests.ps1'))
# status and watch read the last Assemble's recorded outcome (2.37.0).
$tView = @((Join-Path $mod 'tests\AssembleState.Tests.ps1'),
           (Join-Path $mod 'tests\WatchView.Tests.ps1'),
           (Join-Path $mod 'tests\IdleReason.Tests.ps1'))
# Pipeline identity derived from the hostname (2026-09-14).
$tIdentity = @((Join-Path $mod 'tests\PipelineIdentity.Tests.ps1'),
               (Join-Path $mod 'tests\AssembleClaims.Tests.ps1'))

# EVERY test file the 2.29.0 work added to or changed. Covering only the two new files
# would have left twelve tests unmeasured -- four of which had never been observed to
# fail either, because they happened to assert something the OLD code also satisfied.
$tests = @((Join-Path $mod 'tests\QuarantineRetry.Tests.ps1'),
           (Join-Path $mod 'tests\CondemnedSweep.Tests.ps1'),
           (Join-Path $mod 'tests\Disk.Tests.ps1'),
           (Join-Path $mod 'tests\Command.Tests.ps1'),
           (Join-Path $mod 'tests\TransferSet.Tests.ps1'))

# REFUSES TO RUN ON A DIRTY TREE. The restore below is belt and braces; git is the
# braces, and it only works if there was nothing uncommitted to lose.
# EVERY MUTATED FILE BELONGS HERE. $PT and $PE were mutated but not dirty-checked from
# 2.45.0 until 2026-09-22, which quietly voided this guard's promise for them: an
# uncommitted change to PnErrors.ps1 did not block a run, and a crash mid-run could not be
# undone with git. Keep this list and the $orig list below in step -- an omission from
# EITHER is silent, and from $orig it also makes every anchor in that file report 0
# matches, which reads exactly like a mutation that cannot be expressed.
$dirty = @(& git -C $mod status --porcelain -- $Q $AD $SF $OW $BR $T $C $P $D $I $CL $CR $LO $CF $AL $BU $SP $CT $BT $VF $ST $AS $PG $RL $RC $RG $PT $PE $WP $SV $LG $AT $PWK $FL $DL $PUI 2>$null)
if ($dirty.Count -gt 0 -and -not $CheckAnchors) {
    throw ("Refusing to mutate: these files have uncommitted changes, so a crash " +
           "mid-run could not be undone with git. Commit or stash first.`n  " +
           ($dirty -join "`n  "))
}

# WHAT THE TREE LOOKED LIKE BEFORE. Restoring the mutated FILES is not enough: mutated
# code RUNS, and broken code writes things. On 2026-09-12 a mutation that emptied
# LocalMusicDownloadRoot made Ship copy three albums into tools\pn-pipeline\Artist\ --
# Path.Combine turns an empty root into a relative path -- and they were committed by
# accident, because the restore left every tracked file perfect and nothing looked wider.
$before = @(& git -C $mod status --porcelain -- $mod 2>$null)

$orig = @{}
foreach ($f in @($Q, $AD, $SF, $OW, $BR, $T, $C, $P, $D, $I, $CL, $CR, $LO, $CF, $AL, $BU, $SP, $CT, $BT, $VF, $ST, $AS, $PG, $RL, $RC, $RG, $PT, $PE, $WP, $SV, $LG, $AT, $PWK, $FL, $DL, $PUI)) {
    $orig[$f] = @{ Bytes = [System.IO.File]::ReadAllBytes($f); Text = [System.IO.File]::ReadAllText($f) }
}

$mutations = @(
    # ---------------------------------------------------------- ClaimsLocal.ps1 / ClaimsRemote.ps1
    # The seam pair. Killed by ClaimSeamParity.Tests.ps1, which asserts the two
    # implementations return the SAME answers rather than merely both having the methods.
    @{ F=$LO; N='local commit verdict renamed'
       From="if (Clear-PnLocalContent -Dir `$tomb) { `$res.Verdicts[`$slot] = 'COMMITTED' }"
       To  ="if (Clear-PnLocalContent -Dir `$tomb) { `$res.Verdicts[`$slot] = 'DONE' }"; Tests=$tParity }
    @{ F=$LO; N='local owner check never finds a foreign marker'
       From='    $foreign = @($markers | Where-Object { $_ -cne $mine })'
       To  ='    $foreign = @()'; Tests=$tParity }
    @{ F=$LO; N='local owner marker match is case-insensitive'
       From='$markers | Where-Object { $_ -cne $mine }'
       To  ='$markers | Where-Object { $_ -ne $mine }'; Tests=$tLocal }
    @{ F=$CR; N='remote uncovered slot reads as claimed, not UNKNOWN'
       From="            if (`$v.ContainsKey(`$n)) { `$out[`$slot] = `$v[`$n].Verdict } else { `$out[`$slot] = 'UNKNOWN' }"
       To  ="            if (`$v.ContainsKey(`$n)) { `$out[`$slot] = `$v[`$n].Verdict } else { `$out[`$slot] = 'SLOT' }"; Tests=$tRemote }
    # Anchored through the NEXT TWO LINES: `-Size 40` appears twice in this file (SlotStates
    # and ClaimAlbums), and the pair below is what makes this one the SlotStates chunker.
    @{ F=$CR; N='remote sends every slot in one command'
       From="    foreach (`$chunk in (Split-PnBatch -Items @(`$Items) -Size 40)) {`n        `$chunk = @(`$chunk)`n        `$text = Invoke-PnRemoteTextSafe"
       To  ="    foreach (`$chunk in (Split-PnBatch -Items @(`$Items) -Size 100000)) {`n        `$chunk = @(`$chunk)`n        `$text = Invoke-PnRemoteTextSafe"; Tests=$tRemote }

    # ---------------------------------------------------------- PnTemp.ps1 (2.45.0)
    @{ F=$PT; N='temp sweep deletes anything, not just PN intermediates'
       From='            if (-not (Test-PnAppTempIntermediate -Name $f.Name)) { continue }'
       To  ='            if ($false) { continue }'; Tests=$tNew }
    @{ F=$PT; N='temp sweep ignores the batch start time'
       From='            if ($f.LastWriteTime -ge $OlderThan) { $result.Skipped++; continue }'
       To  ='            if ($false) { $result.Skipped++; continue }'; Tests=$tNew }
    # WAS: 'temp sweep runs while Platinum Notes is alive', over the `if ($running)` gate.
    # REMOVED 2026-09-23 with the gate itself. Housekeep is the sweep's only caller and it
    # always runs with PN alive, so that gate WAS the feature's off switch -- and this
    # mutation was killed, every run, by a test asserting the defect. A mutation proves a
    # test can fail; it never proves the test fails for the right reason. See
    # tests\PnTempSweepLive.Tests.ps1. The replacement below watches the thing that
    # actually needed watching: whether a sweep that declines is audible.
    @{ F=$P;  N='temp sweep: a declined sweep goes back to being silent'
       From="        elseif (`$t.Reason -ne '') {"
       To  ='        elseif ($false) {'; Tests=$tTempLive }
    @{ F=$PT; N='temp roots enumerated rather than probed'
       From='    foreach ($n in 0..127) {'
       To  ='    foreach ($n in 0..0) {'; Tests=$tNew }

    # -------------------------------------------------------- ClaimFlow.ps1 (2.45.0)
    # The give-up path clears its pull counter ONLY when the album was moved off the
    # source. Unconditional clearing re-offers a permanently unpullable album in every
    # future batch, because the counter is Batch.ps1's only filter for it.
    # RE-ANCHORED 2026-10-16: since 9397e6cf (2026-09-30) the clear lives in the MOVED
    # branch, so the mutation now clears it in the NOT-MOVED branch as well.
    @{ F=$CF; N='the pull counter is cleared even when the album never left the source'
       From='            if ($verdict -ne ''GONE'') { Add-PnManifestProperty -Manifest $Album -Name ''ReleasePending'' -Value $true }'
       To  ='            Clear-PnAttempt -Config $Config -Key $pullKey
            if ($verdict -ne ''GONE'') { Add-PnManifestProperty -Manifest $Album -Name ''ReleasePending'' -Value $true }'
       Tests=@($tNew + (Join-Path $mod 'tests\PullGiveUp.Tests.ps1')) }

    # ---------------------------------------------------------- PnErrors.ps1 (2.45.0)
    @{ F=$PE; N='PN error index ignores the batch window'
       From='            if ($when.ToUniversalTime() -lt $Since.ToUniversalTime()) { continue }'
       To  ='            if ($false) { continue }'; Tests=$tNew }
    # THE WINDOW DEFECT, restored in its original SHAPE rather than by deleting one guard.
    #
    # The first attempt mutated each `continue` separately and BOTH SURVIVED the full run
    # on 2026-09-22 -- correctly, and the reason is worth keeping. $when is initialised to
    # [datetime]::MinValue before the parse, and the final comparison runs unconditionally,
    # so the three guards over-determine the outcome: drop the $ts.Success one and the
    # empty capture fails TryParse; drop the TryParse one and MinValue loses the comparison.
    # Each is individually redundant, which is a VIRTUE on a path that deletes albums, and
    # a single-line mutation of a redundant guard can never be killed.
    #
    # What was actually wrong was the NESTING: the comparison used to sit inside the
    # TryParse success branch, inside the $ts.Success branch, so an event with no timestamp
    # or an unreadable one fell out of the whole block and was KEPT -- treated as evidence
    # in window on the path that marks an album -Permanent. This restores exactly that.
    @{ F=$PE; N='the batch window is nested back inside the parse, so an unreadable time is KEPT'
       From='            if (-not $ts.Success) { continue }
            $when = [datetime]::MinValue
            # Round-trip, invariant: the attribute is ISO-8601 UTC and must not be read
            # through the machine''s culture. See the ConvertFrom-Json datetime note.
            if (-not [datetime]::TryParse($ts.Groups[1].Value, [Globalization.CultureInfo]::InvariantCulture,
                                          [Globalization.DateTimeStyles]::RoundtripKind, [ref]$when)) { continue }
            if ($when.ToUniversalTime() -lt $Since.ToUniversalTime()) { continue }'
       To  ='            if ($ts.Success) {
                $when = [datetime]::MinValue
                if ([datetime]::TryParse($ts.Groups[1].Value, [Globalization.CultureInfo]::InvariantCulture,
                                         [Globalization.DateTimeStyles]::RoundtripKind, [ref]$when)) {
                    if ($when.ToUniversalTime() -lt $Since.ToUniversalTime()) { continue }
                }
            }'; Tests=$tNew }
    # THE ONE THAT MADE THE WHOLE FEATURE INERT. `if ($null -eq $Text)` is never true,
    # because a [string]-typed parameter coerces $null to '' -- so the log was never opened
    # outside a test that injected -Text, and the entire suite passed. Killed by the
    # end-to-end Collect cases, which are the only ones that do NOT inject it.
    @{ F=$PE; N='PN error index never opens the log (the $null-vs-bound-parameter trap)'
       From="    if (-not `$PSBoundParameters.ContainsKey('Text')) {"
       To  ="    if (`$null -eq `$raw) {"; Tests=$tNew }
    @{ F=$PE; N='PN failures not scoped to the album that owns them'
       From='        if ($k.StartsWith($prefix)) {'
       To  ='        if ($true) {'; Tests=$tNew }
    @{ F=$PE; N='DirectShow COMException treated as a permanent file fault'
       From="        `$d = [regex]::Match(`$t, 'Unable to decode audio file:\s*([^&<\r\n]+)')"
       To  ="        `$d = [regex]::Match(`$t, '(?:Unable to decode audio file:|COMException: cannot render)\s*([^&<\r\n]+)')"; Tests=$tNew }

    # The caller-side half of the same defect: Collect passing a $null window, which means
    # no window at all, so an event of any age could condemn.
    @{ F=$P; N='Collect consults PN''s log even with no batch window'
       From='        if ($null -ne $since) {
            $pnFailures = Get-PnAppFailureIndex -Config $Config -Since $since
        }'
       To  ='        $pnFailures = Get-PnAppFailureIndex -Config $Config -Since $since'; Tests=$tNew }

    # ---------------------------------------------------------- Transfer.ps1: Get-PnPullWork
    # Pull's VERIFICATION half. Its docstring always said it existed to be driven against a
    # fake session; nothing ever did, so the code deciding whether an album arrived intact
    # had no test and no mutation. Killed by tests\PullWork.Tests.ps1.
    # ANCHORED WITH ITS MESSAGE. The bare count check appears THREE times in this file --
    # here, and twice in New-PnWinScpTransfer's own PullAlbum/PushAlbum, which are
    # near-duplicates of this logic that still refuse with a bare `return $false`.
    @{ F=$T; N='pull accepts a short album (the file-count check is gone)'
       From='            if ($remoteFiles.Count -ne $localFiles.Count) {
                return (& $no "remote has $($remoteFiles.Count) file(s), local has $($localFiles.Count) after the pull")'
       To  ='            if ($false) {
                return (& $no "remote has $($remoteFiles.Count) file(s), local has $($localFiles.Count) after the pull")'; Tests=$tPullWork }
    @{ F=$T; N='pull accepts a file that never arrived (the name check is gone)'
       From='                if (-not $byName.ContainsKey($f.Name)) {'
       To  ='                if ($false) {'; Tests=$tPullWork }
    # The one that matters most: a short audio file is a silently corrupt album, and it is
    # invisible to both the count and the name checks.
    @{ F=$T; N='pull accepts a TRUNCATED file (the size check is gone)'
       From='                if ($byName[$f.Name] -ne $f.Length) {'
       To  ='                if ($false) {'; Tests=$tPullWork }
    @{ F=$T; N='pull counts remote DIRECTORIES as files that failed to arrive'
       From='            $remoteFiles = @($Session.ListDirectory($Item.Remote).Files | Where-Object { -not $_.IsDirectory })'
       To  ='            $remoteFiles = @($Session.ListDirectory($Item.Remote).Files)'; Tests=$tPullWork }
    @{ F=$T; N='a GetFiles failure comes home with no explanation'
       From="                if ([string]::IsNullOrWhiteSpace(`$detail)) { `$detail = 'no detail reported' }
                return (& `$no `"GetFiles failed: `$detail`")"
       To  ="                `$detail = ''
                return (& `$no `"GetFiles failed: `$detail`")"; Tests=$tPullWork }

    # ------------------------------------ Transfer.ps1: the singular WinSCP PullAlbum/PushAlbum
    # The THIRD copy of "same names, same sizes", off the batch path (PullAlbums/PushAlbums
    # go parallel through the work functions) and reachable from the verify-* scripts. It
    # was the last place refusing with a bare `return $false` -- eight of them. Killed by
    # tests\WinScpAlbumVerify.Tests.ps1.
    @{ F=$T; N='winscp pull accepts a truncated file'
       From='                if ($localByName[$f.Name] -ne $f.Length) {'
       To  ='                if ($false) {'; Tests=$tWinScpVerify }
    @{ F=$T; N='winscp pull keeps a STALE refusal across calls'
       From='        param([string]$RelPath, [string]$LocalDir)
        $this.LastRefusal = ''''
        $s = $this.OpenSession()'
       To  ='        param([string]$RelPath, [string]$LocalDir)
        $s = $this.OpenSession()'; Tests=$tWinScpVerify }
    @{ F=$T; N='winscp push accepts a file that landed truncated'
       From='                if ($remoteByName[$f.Name] -ne $f.Length) {'
       To  ='                if ($false) {'; Tests=$tWinScpVerify }
    @{ F=$T; N='winscp push does not create missing ancestor directories'
       From='            foreach ($level in $this.RemoteAncestors($this.Config.MusicDownloadPath, $RelPath)) {
                if (-not $s.FileExists($level)) { $s.CreateDirectory($level) | Out-Null }
            }'
       To  ='            foreach ($level in @()) {
                if (-not $s.FileExists($level)) { $s.CreateDirectory($level) | Out-Null }
            }'; Tests=$tWinScpVerify }

    # ---------------------------------------------------------- State.ps1 (2.45.0)
    # ------------------------------------------- Logging.ps1: the operator seam (§4f, Phase F)
    @{ F=$LG; N='-Quiet is ignored, so the operator lines cannot be silenced'
       From='    if ($script:PnQuiet) { return }'
       To  ='    if ($false) { return }'; Tests=$tOperator }
    # The restore is what stops one -Quiet call silencing the NEXT caller -- module-scoped
    # state leaking across calls, the same shape Phase D took out of the verdict.
    @{ F=$I; N='-Quiet leaks into every later call because the flag is never restored'
       From='    finally { $null = Set-PnQuiet -Quiet $wasQuiet }'
       To  ='    finally { }'; Tests=$tOperator }

    # ----------------------------------------------------- Logging.ps1 (Phase E, 2026-09-22)
    # The six-field layout used to be restated at NINE call sites across four files. These
    # mutate the ONE place that knows it now, which is the whole point of the phase: a
    # field shift used to be nine separate defects and is now one.
    @{ F=$LG; N='the log parser reads the message from the ALBUM column'
       From='        Message = [string]$f[5]'
       To  ='        Message = [string]$f[4]'; Tests=$tLogLine }
    @{ F=$LG; N='the log parser reads the album from the BATCH column'
       From='        Album   = [string]$f[4]'
       To  ='        Album   = [string]$f[3]'; Tests=$tLogLine }
    @{ F=$LG; N='a truncated line is parsed as if it were whole'
       From='    if ($f.Count -lt 6) { return $null }'
       To  ='    if ($f.Count -lt 1) { return $null }'; Tests=$tLogLine }
    # BOTH cultures, not just the exact parse's. The first version of this mutated only
    # TryParseExact and SURVIVED -- correctly: under ar-SA that call FAILS rather than
    # returning a wrong date, and the invariant TryParse fallback below then rescues it.
    # The protection is over-determined, and what actually holds it is the FALLBACK's
    # culture. Same lesson as §14j: when a mutation survives, ask first whether it is a
    # faithful model of the defect. The defect is "the parse is culture-sensitive", which
    # is only true when BOTH are.
    @{ F=$LG; N='the log timestamp is read through the machine''s culture'
       From='    if ([datetime]::TryParseExact($f[0], ''yyyy-MM-dd HH:mm:ss'',
                                  [Globalization.CultureInfo]::InvariantCulture,
                                  [Globalization.DateTimeStyles]::None, [ref]$parsed)) {
        $stamp = $parsed
    }
    elseif ([datetime]::TryParse($f[0], [Globalization.CultureInfo]::InvariantCulture,'
       To  ='    if ([datetime]::TryParseExact($f[0], ''yyyy-MM-dd HH:mm:ss'',
                                  [Globalization.CultureInfo]::CurrentCulture,
                                  [Globalization.DateTimeStyles]::None, [ref]$parsed)) {
        $stamp = $parsed
    }
    elseif ([datetime]::TryParse($f[0], [Globalization.CultureInfo]::CurrentCulture,'; Tests=$tLogLine }
    # A newline in a WinSCP or .NET error would break the one-event-per-line contract at
    # every reader; the flattening is what stops it.
    @{ F=$LG; N='a free-text field is written without flattening its newlines and tabs'
       From='    return ($Value -replace "`r`n", '' '' -replace "`r", '' '' -replace "`n", '' '' -replace "`t", '' '')'
       To  ='    return $Value'; Tests=$tLogLine }

    # ------------------------------------------------- StatusVerdict.ps1 (Phase D, 2026-09-22)
    # §4d names two rules as the ones most worth covering, and both are here. Neither could
    # be mutated at all while the tree lived in Show-PnState.
    # NOTE: the two obvious ones -- "a pending stop is never stated" and "DISABLED says
    # STOPPING" -- are NOT here. They already existed as pn-control mutations and were
    # retargeted at this file below, keeping their original names and history rather than
    # being written afresh under new ones.
    @{ F=$SV; N='the $logNewer precedence is gone: a stale Assemble outcome beats a fresh ERROR'
       From='        $logNewer = ($null -ne $idle -and $null -ne $LastLogAge -and $null -ne $idle.AgeSeconds -and'
       To  ='        $logNewer = ($false -and $null -ne $LastLogAge -and $null -ne $idle.AgeSeconds -and'; Tests=$tVerdict }
    @{ F=$SV; N='$logNewer ignores the ORDER, so any WARN beats the Assemble outcome'
       From='                     $LastLogAge.TotalSeconds -lt $idle.AgeSeconds -and'
       To  ='                     $true -and'; Tests=$tVerdict }
    @{ F=$SV; N='an INFO log line counts as a failure for the $logNewer rule'
       From="                     (`$LastLevel -eq 'WARN' -or `$LastLevel -eq 'ERROR'))"
       To  ='                     $true)'; Tests=$tVerdict }
    @{ F=$SV; N='a spent budget no longer outranks "no watcher", so a deliberate stop reads as neglect'
       From='    if ($WatcherCount -eq 0 -and $budgetSpent) {'
       To  ='    if ($false) {'; Tests=$tVerdict }
    @{ F=$SV; N='NO ACTIVITY fires inside the grace window, alarming about a watcher that just started'
       From='        if ($null -ne $UpFor -and $UpFor.TotalSeconds -gt $grace -and'
       To  ='        if ($null -ne $UpFor -and $true -and'; Tests=$tVerdict }
    @{ F=$SV; N='the liveness aside is raised to a warning, so a healthy batch looks stalled'
       From="        if (`$live.Stalled)  { [void]`$out.Add((New-PnVerdict -Kind 'STALLED' -Severity 'warn' -Message ('  ' + `$live.Reason))) }"
       To  ="        if (`$false)  { [void]`$out.Add((New-PnVerdict -Kind 'STALLED' -Severity 'warn' -Message ('  ' + `$live.Reason))) }"; Tests=$tVerdict }

    # ------------------------------------------------ WatcherProcess.ps1 (Phase C, 2026-09-22)
    # Three of these reproduce defects MEASURED in pn-control.ps1 before the model moved.
    @{ F=$WP; N='the watcher shape matches any command line MENTIONING the script'
       From="`$script:PnWatcherCommandShape = '-File\s+`"?[^`"]*pn-pipeline\.ps1`"?\s+run(\s|`$)'"
       To  ="`$script:PnWatcherCommandShape = 'pn-pipeline\.ps1'"; Tests=$tWatcherProc }
    @{ F=$WP; N='the watcher search does not exclude the calling process'
       From='        $_.ProcessId -ne $SelfPid -and [string]$_.CommandLine -match $shape'
       To  ='        [string]$_.CommandLine -match $shape'; Tests=$tWatcherProc }
    @{ F=$WP; N='one watcher unrolls to a bare object whose .Count is $null'
       From='    return ,$found'
       To  ='    return $found'; Tests=$tWatcherProc }
    @{ F=$WP; N='the process view wraps the comma-return in @(), so NO watcher reads as one'
       From='    $procs = Get-PnWatcherProcess -SelfPid $SelfPid -ListProcesses $ListProcesses'
       To  ='    $procs = @(Get-PnWatcherProcess -SelfPid $SelfPid -ListProcesses $ListProcesses)'; Tests=$tWatcherProc }
    @{ F=$WP; N='an unregistered task reports as registered'
       From='        TaskRegistered = ($null -ne $ti)'
       To  ='        TaskRegistered = $true'; Tests=$tWatcherProc }
    # "nobody looked" must not read as "looked, and it is dead" -- the blind spot Phase C
    # exists to close, stated at the one place a renderer would consume it.
    @{ F=$I; N='status reports a DEAD watcher when it was never asked to look'
       From='                WatcherAlive   = $(if ($pv) { $pv.WatcherAlive }   else { $null })'
       To  ='                WatcherAlive   = $(if ($pv) { $pv.WatcherAlive }   else { $false })'; Tests=$tWatcherProc }

    # ---------------------------------------------------------- Batch.ps1: the shared timestamp parse
    # Both destructive windows (Collect's permanence evidence, Housekeep's temp sweep) are
    # bounded by this one function since 2026-09-22. The culture argument is the whole
    # defect: without it a non-Gregorian culture returns a WRONG date and never throws.
    # NOT "parsed through the machine's culture" -- that mutation SURVIVED the 266-run and
    # was right to. MEASURED 2026-09-22: CreatedUtc is ISO-8601 with a Z, and .NET's
    # round-trip path parses it identically under ar-SA (default calendar UmAlQura) as
    # under invariant. There is nothing to observe, so no test could ever kill it.
    # The real culture exposure is the plain log stamp; see the Logging.ps1 mutation.
    #
    # What IS load-bearing here is the Kind conversion: Housekeep compares the result
    # against $f.LastWriteTime, and .NET compares DateTimes by raw ticks REGARDLESS of
    # Kind, so returning an unconverted value shifts the sweep window by the box's offset.
    @{ F=$BT; N='the manifest timestamp is returned without normalising its Kind'
       From='    return $out.ToUniversalTime()'
       To  ='    return $out'; Tests=$tNew }
    @{ F=$BT; N='an unreadable manifest timestamp becomes a real date instead of $null'
       From='                                  [Globalization.DateTimeStyles]::RoundtripKind, [ref]$out)) { return $null }'
       To  ='                                  [Globalization.DateTimeStyles]::RoundtripKind, [ref]$out)) { }'; Tests=$tNew }

    # The comparison became a pure function of two arguments on 2026-09-22, so these three
    # mutate the decision itself rather than a module-script flag set elsewhere.
    @{ F=$ST; N='repeat-reason detection ignores the previous reason'
       From='    return ($Previous -ceq $Current)'
       To  ='    return $false'; Tests=$tNew }
    @{ F=$ST; N='repeat-reason match is case-insensitive'
       From='    return ($Previous -ceq $Current)'
       To  ='    return ($Previous -eq $Current)'; Tests=$tNew }
    @{ F=$ST; N='an EMPTY previous reason counts as a repeat'
       From='    if ([string]::IsNullOrEmpty($Previous)) { return $false }'
       To  ='    if ($false) { return $false }'; Tests=$tNew }
    @{ F=$ST; N='the reason is never written to the counter, so nothing can compare it'
       From="    if (`$PSBoundParameters.ContainsKey('Reason')) { `$t['Reason'] = [string]`$Reason }"
       To  ="    if (`$false) { `$t['Reason'] = [string]`$Reason }"; Tests=$tNew }
    @{ F=$ST; N='stale counter sweep has no age window'
       From='        if ($f.LastWriteTime -ge $cut) { $result.Kept++; continue }'
       To  ='        if ($false) { $result.Kept++; continue }'; Tests=$tNew }

    # ---------------------------------------------------------- Batch.ps1 (2.45.0)
    @{ F=$BT; N='abandoned marker never written'
       From='    try { Set-PnAbandonedMarker -Config $Config -BatchId ([string]$Manifest.BatchId) }'
       To  ='    try { }'; Tests=$tNew }
    @{ F=$BT; N='abandoned backfill never runs, losing legacy abandonments'
       From='    Initialize-PnAbandonedIndex -Config $Config'
       To  =''; Tests=$tNew }
    @{ F=$BT; N='a stale abandoned marker is trusted over the manifest'
       From='        if ($null -eq $m -or -not $m.Abandoned) {'
       To  ='        if ($false) {'; Tests=$tNew }

    # ---------------------------------------------------------- Quarantine.ps1
    @{ F=$Q; N='attempt key not composite';       From='return "quarantine|$RelPath"'; To='return $RelPath' }
    @{ F=$Q; N='max default not 2';               From='    if ($n -lt 1) { return 2 }'; To='    if ($n -lt 1) { return 5 }' }
    @{ F=$Q; N='max ignores config';              From="    if (`$n -lt 1) { return 2 }`n    return `$n"; To="    if (`$n -lt 1) { return 2 }`n    return 2" }
    @{ F=$Q; N='no UTC convert for [datetime]';   From='    if ($Value -is [datetime]) { return ([datetime]$Value).ToUniversalTime() }'; To='    if ($Value -is [datetime]) { return ([datetime]$Value) }' }
    @{ F=$Q; N='zoneless string assumed UTC';     From='    if ($ok) { return $out.ToUniversalTime() }'; To='    if ($ok) { return $out }' }
    @{ F=$Q; N='bad timestamp no fallback';       From="RoundtripKind, [ref]`$out)`n    if (`$ok) { return `$out.ToUniversalTime() }"; To="RoundtripKind, [ref]`$out)`n    return `$out.ToUniversalTime()" }
    @{ F=$Q; N='missing verdict throws';          From='    if (-not (Test-Path -LiteralPath $p)) { return $null }'; To='    if (-not (Test-Path -LiteralPath $p)) { throw "no verdict" }' }
    @{ F=$Q; N='verdict written empty';           From='                       -Content ($Verdict | ConvertTo-Json -Depth 4)'; To='                       -Content ''{}''' }
    @{ F=$Q; N='orphaned-output is an entry';     From="        if (`$batch.Name -like 'orphaned-output-*') { continue }"; To='        if ($false) { continue }' }
    @{ F=$Q; N='blank FailedDir unguarded';       From='    if ([string]::IsNullOrWhiteSpace($root) -or -not (Test-Path -LiteralPath $root)) { return @() }'; To='    if (-not (Test-Path -LiteralPath $root)) { return @() }' }
    @{ F=$Q; N='missing failed/ neither guarded nor absorbed'
       From="    if ([string]::IsNullOrWhiteSpace(`$root) -or -not (Test-Path -LiteralPath `$root)) { return @() }`n`n    foreach (`$batch in @(Get-ChildItem -LiteralPath `$root -Directory -ErrorAction SilentlyContinue)) {"
       To  ="    if ([string]::IsNullOrWhiteSpace(`$root)) { return @() }`n`n    foreach (`$batch in @(Get-ChildItem -LiteralPath `$root -Directory)) {" }
    @{ F=$Q; N='input/output pair not required';  From="            if (-not (Test-Path -LiteralPath ([System.IO.Path]::Combine(`$d.FullName, 'output')))) { continue }"; To='            if ($false) { continue }' }
    @{ F=$Q; N='_src_ not stripped';              From='            $relPath = $Matches[2]'; To='            $relPath = $stageRel' }
    @{ F=$Q; N='verdict RelPath ignored';         From='        $relPath   = [string]$v.RelPath'; To='        $relPath   = ''''' }
    @{ F=$Q; N='verdict Source ignored';          From='        $source    = [string]$v.Source'; To='        $source    = ''''' }
    @{ F=$Q; N='uncounted album reads 0';         From='    if ($n -lt 1) { return 1 }'; To='    if ($false) { return 1 }' }
    @{ F=$Q; N='attempt table never read';        From="    if (`$n -lt 1) { return 1 }`n    return [int]`$n"; To="    if (`$n -lt 1) { return 1 }`n    return 1" }
    @{ F=$Q; N='release key dropped';             From='                       -Release (Get-PnAlbumRelease -TrackCount $TrackCount -Bytes $Bytes)'; To='                       ' }
    @{ F=$Q; N='TrackCount counts wrong files';   From='    $tracks  = @($content.AudioFiles).Count'; To='    $tracks  = @($content.OtherFiles).Count' }
    @{ F=$Q; N='Bytes reports zero';              From='    $bytes   = [long]$content.TotalBytes'; To='    $bytes   = [long]0' }
    @{ F=$Q; N='HasVerdict always true';          From='        HasVerdict     = ($null -ne $v)'; To='        HasVerdict     = $true' }
    @{ F=$Q; N='Permanent never read';            From='        $permanent = [bool]$v.Permanent'; To='        $permanent = $false' }
    @{ F=$Q; N='permanent filter dropped';        From='        (-not $_.Permanent) -and $_.TrackCount -gt 0 -and $_.Attempts -lt $max'; To='        $_.TrackCount -gt 0 -and $_.Attempts -lt $max' }
    @{ F=$Q; N='audio filter dropped';            From='        (-not $_.Permanent) -and $_.TrackCount -gt 0 -and $_.Attempts -lt $max'; To='        (-not $_.Permanent) -and $_.Attempts -lt $max' }
    @{ F=$Q; N='budget filter dropped';           From='        (-not $_.Permanent) -and $_.TrackCount -gt 0 -and $_.Attempts -lt $max'; To='        (-not $_.Permanent) -and $_.TrackCount -gt 0' }
    @{ F=$Q; N='collision dedupe dropped';        From='        if ($seen.ContainsKey($k)) { continue }'; To='        if ($false) { continue }' }
    @{ F=$Q; N='oldest-first sort dropped';       From='    foreach ($e in @($ok | Sort-Object -Property QuarantinedUtc, Path)) {'; To='    foreach ($e in @($ok | Sort-Object -Property Path -Descending)) {' }
    @{ F=$Q; N='husk parents not removed';        From='        Remove-PnEmptyQuarantineParent -Config $Config -Path $e.Path'; To='        ' }
    @{ F=$AD; N='no-audio entry is kept';         From='    if ($Entry.TrackCount -le 0) {'; To='    if ($false) {' }
    @{ F=$Q; N='orphaned outputs never reported'; From='    $orph = Remove-PnOrphanedOutput -Config $Config -BatchId $batchId'; To='    $orph = [PSCustomObject]@{ Removed = 0; Bytes = [long]0; Failed = 0 }' }
    # 2.53.0 stopped deleting them (they once held a lost batch's only masters); this puts the
    # old delete-on-sight back. Without it nothing pressed on "leaves orphaned-output
    # directories in place", and the 2026-10-16 full run listed that test as unkillable.
    @{ F=$Q; N='orphaned outputs are deleted on sight again'; From='    $out.Found = $dirs.Count'; To='    $out.Found = $dirs.Count; foreach ($od in $dirs) { Remove-Item -LiteralPath $od.FullName -Recurse -Force; $out.Removed++ }' }
    # Re-anchored 2026-10-16: 2.49.0 (018af0c5) moved the clear into the loop, per entry.
    @{ F=$Q; N='the condemned album keeps its counter'; From='        try { Clear-PnAttempt -Config $Config -Key (Get-PnQuarantineAttemptKey -RelPath $e.RelPath) }'; To='        try { $null = $null }' }
    @{ F=$Q; N='a surviving twin does not protect the counter'; From='        if ($remaining[$k] -gt 0) { continue }'; To='        if ($false) { continue }' }

    # ------------------------------------------------------------ Transfer.ps1
    @{ F=$T; N='inventory Files is 0 not -1';     From='            Files    = -1'; To='            Files    = 0' }
    @{ F=$T; N='retry source not offered first';  From='        return @($script:PnRetrySource) +'; To='        return @() +' }
    @{ F=$T; N='retry pull copies nothing';       From='        Copy-PnDirectoryFile -SourcePath $e.InputDir -DestinationPath $LocalDir'; To='        ' }
    @{ F=$T; N='already-gone reported as failure';From='        if ($null -eq $e) { return $true }'; To='        if ($null -eq $e) { return $false }' }
    @{ F=$T; N='husk cleanup skipped on delete';  From='        Remove-PnEmptyQuarantineParent -Config $this.Config -Path $e.Path'; To='        ' }
    @{ F=$T; N='ListUnitNames exposes batches';   From='    $obj | Add-Member -MemberType ScriptMethod -Name ListUnitNames -Value { return @() }'; To='    $obj | Add-Member -MemberType ScriptMethod -Name ListUnitNames -Value { return @(''B1'') }' }
    @{ F=$T; N='scan index never used';           From='        if ($null -ne $this.Index) {'; To='        if ($false) {' }

    # -------------------------------------------------------------- Config.ps1
    @{ F=$C; N='retry name not reserved';         From='    if ($Name.ToLowerInvariant() -eq $script:PnRetrySource) {'; To='    if ($false) {' }
    @{ F=$C; N='reserved name is case sensitive'; From='    if ($Name.ToLowerInvariant() -eq $script:PnRetrySource) {'; To='    if ($Name -ceq $script:PnRetrySource) {' }
    @{ F=$C; N='every source name is refused';    From="    return ''`n}"; To="    return 'nope'`n}" }

    # -------------------------------------------------------------- Phases.ps1
    @{ F=$P; N='retry-source seed dropped';       From='        if ($srcName -eq $script:PnRetrySource -and'; To='        if ($false -and' }
    @{ F=$P; N='-Permanent still counts';         From='    $isPermanent = [bool]$Permanent'; To='    $isPermanent = $true' }
    @{ F=$P; N='verdict never written';           From='    Write-PnQuarantineVerdict -Config $Config -Path $base -Verdict ([PSCustomObject]@{'; To='    $null = ([PSCustomObject]@{' }
    @{ F=$P; N='sweep is not wrapped in Housekeep'
       From="    try { Invoke-PnCondemnedSweep -Config `$Config -Manifest `$Manifest | Out-Null }`n    catch {"
       To  ="    if (`$true) { Invoke-PnCondemnedSweep -Config `$Config -Manifest `$Manifest | Out-Null }`n    if (`$false) {" }

    # ---------------------------------------------------------------- Disk.ps1
    # The headroom half of 2.29.0. Two of its tests had never been observed red: they
    # expect a REFUSAL, and the old 2x arithmetic refused those cases too.
    @{ F=$D; N='OutputSizeRatio ignored, always 1.0'; From='    if ($val -gt 0) { return [double]$val }'; To='    if ($false) { return [double]$val }' }
    @{ F=$D; N='a missing ratio key is reported as a mistake'; From="    if (-not `$Config.ContainsKey('OutputSizeRatio')) { return [double]1.0 }"; To='    if ($false) { return [double]1.0 }' }
    @{ F=$D; N='the warn-once latch is dropped';  From='    if (-not $script:PnOutputRatioWarned -and'; To='    if ($true -and' }
    @{ F=$D; N='a bad ratio is read as 0, not 1.0'; From='    try { if ($null -ne $raw) { $val = [double]$raw } } catch { $val = [double]0 }'; To='    $val = [double]0' }
    @{ F=$D; N='output charged a full copy, not the ratio'; From='        @{ Dir = [string]$Config[''PnOutputDir'']; Share = [double]$ratio })) {'; To='        @{ Dir = [string]$Config[''PnOutputDir'']; Share = [double]1.0 })) {' }
    @{ F=$D; N='the no-staging fallback still doubles'; From='        $want = [long][math]::Ceiling([double]$Bytes * (1.0 + $ratio)) + $margin'; To='        $want = ($Bytes * 2) + $margin' }
    @{ F=$D; N='the margin is not applied';       From='        if ((Get-PnFreeBytes -Path "$vol\") -lt ($need[$vol] + $margin)) { return $false }'; To='        if ((Get-PnFreeBytes -Path "$vol\") -lt ($need[$vol])) { return $false }' }
    @{ F=$D; N='the headroom comparison is inverted'; From='        if ((Get-PnFreeBytes -Path "$vol\") -lt ($need[$vol] + $margin)) { return $false }'; To='        if ((Get-PnFreeBytes -Path "$vol\") -gt ($need[$vol] + $margin)) { return $false }' }
    @{ F=$D; N='the ratio fallback is not 1.0';   From="    return [double]1.0`n}"; To="    return [double]0.5`n}" }

    # ------------------------------------------------- Public/Invoke-PnCommand.ps1
    @{ F=$I; N='retry -Album leaves the quarantine counter'; From='            Clear-PnAttempt -Config $Config -Key (Get-PnQuarantineAttemptKey -RelPath $Album)'; To='            ' }
    @{ F=$I; N='retry -Album clears nothing at all';         From='            Clear-PnPullAttempt -Config $Config -RelPath $Album'; To='            ' }

    # ------------------------------------------- Transfer.ps1, the retry registration
    @{ F=$T; N='Source() does not answer for retry'; From='        if ($Name -eq $script:PnRetrySource) {'; To='        if ($false) {' }

    # ================================================================================
    # Below this line the mutations target code the 2.29.0 work did NOT write. They
    # exist because "never been red" applies to a pre-existing test just as much, and
    # the harness was already built. Fourteen tests were passing here without any
    # mutation able to kill them.
    # ================================================================================

    # ---- Disk.ps1: the no-staging-dirs fallback, and Get-PnFreeBytes itself
    @{ F=$D; N='the fallback verdict is inverted'; From='        return ((Get-PnFreeBytes -Path $Config.Root) -ge $want)'; To='        return ((Get-PnFreeBytes -Path $Config.Root) -lt $want)' }
    @{ F=$D; N='free space always reports zero';  From='    return [long]$drive.Free'; To='    return [long]0' }
    @{ F=$D; N='an unmounted drive throws';       From='    if ($null -eq $drive) { return [long]0 }'; To='    if ($null -eq $drive) { throw "no such drive" }' }
    @{ F=$D; N='every path reports no volume';    From='    return $q.ToUpperInvariant()'; To='    return ''''' }

    # ---- Config.ps1: the per-endpoint projection the whole fleet design rests on
    @{ F=$C; N='endpoint keys are not projected'; From='        $out[$k] = $Endpoint[$k]'; To='        $null = $Endpoint[$k]' }

    # ---- Transfer.ps1: the transfer set's cache, laziness, destination and errors
    @{ F=$T; N='the source cache is never read';  From='        if ($this.Cache.ContainsKey($key)) { return $this.Cache[$key] }'; To='        if ($false) { return $this.Cache[$key] }' }
    @{ F=$T; N='Built() miscounts';               From='        return $this.Cache.Count'; To='        return $this.Cache.Count + 1' }
    @{ F=$T; N='the destination is a source';     From='        $t = New-PnTransfer -Config (Get-PnEndpointConfig -Config $this.Config -Endpoint $this.Config.Destination) `'; To='        $t = New-PnTransfer -Config (Get-PnEndpointConfig -Config $this.Config -Endpoint $this.Config.Sources[0]) `' }
    @{ F=$T; N='an unknown source returns null';  From="            throw (`"No download source named '`$Name' in this config. Known sources: `" +"; To="            return `$null; throw (`"No download source named '`$Name' in this config. Known sources: `" +" }
    @{ F=$T; N='the error names no known sources';From="                   ((@(`$this.SourceNames()) -join ', ')) + '.')"; To="                   '' + '.')" }
    @{ F=$T; N='Dispose keeps its transfers';     From='        $this.Cache = @{}'; To='        ' }
    @{ F=$T; N='Dispose never ends a scan';       From="            try { if (`$t.PSObject.Methods['EndSourceScan']) { `$t.EndSourceScan() } } catch { }"; To='            ' }

    # The guard that stops a push landing relative to the working directory. Its own test
    # is sandboxed with Push-Location, so removing this writes into that sandbox and not
    # into the module directory -- which is what it did the first time, and how three
    # albums reached a commit.
    @{ F=$T; N='a push with no destination root is allowed'
       From='        if ([string]::IsNullOrWhiteSpace($destRoot) -or -not [System.IO.Path]::IsPathRooted($destRoot)) {'
       To  ='        if ($false) {' }

    # ------------------------------------------------------------------ claims (2.30.0)
    # Each carries its own Tests: the claim suites do not join $tests (see above). The
    # Claims.ps1 mutations need Git Bash -- without it their shell tests SKIP, the mutations
    # survive, and that is a false result, not a pass.
    @{ F=$AL; N='inventory lists claimed albums';     From='    $find = ("find $quoted -mindepth 1 -path $prune -prune -o -type f " +'; To='    $find = ("find $quoted -mindepth 1 -type f " +'; Tests=$tInv }
    @{ F=$AL; N='sweep deletes inside .pn-*';          From='"find $quoted -mindepth 1 -type d -empty ! -path $pn ! -path $pnDeep -delete -print 2>/dev/null; " +'; To='"find $quoted -mindepth 1 -type d -empty -delete -print 2>/dev/null; " +'; Tests=$tInv }
    @{ F=$CL; N='claim skips the device check';        From='elif [ "$(stat -c %d "$s")" != "$rd" ]; then echo "XDEV|$i";'; To='elif false; then echo "XDEV|$i";'; Tests=$tShell }
    @{ F=$CL; N='claim skips the inode check';         From='if [ "$(stat -c %d:%i "$d" 2>/dev/null)" = "$rd:$ino" ]; then echo "WON|$i"; else echo "COPIED|$i"; fi;'; To='echo "WON|$i";'; Tests=$tShell }
    @{ F=$CL; N='claim ignores a foreign owner';       From='if [ ! -d "$B/.owner-@@TOKEN@@" ] || [ -n "$o" ]; then echo "PN_OWNER|$o";'; To='if false; then echo "PN_OWNER|$o";'; Tests=$tShell }
    @{ F=$CL; N='claim overwrites an existing slot';   From='elif [ -e "$d" ] || [ -e "$d.rel" ]; then echo "FAILED|$i";'; To='elif false; then echo "FAILED|$i";'; Tests=$tShell }
    @{ F=$CL; N='commit is a plain rm';                From='if mv -T -- "$C/$slot" "$C/.committed/$slot" 2>/dev/null; then'; To='if rm -rf -- "$C/$slot" && mkdir -p "$C/.committed/$slot"; then'; Tests=$tShell }
    @{ F=$CL; N='reaper deletes tombstones';           From='for k in "$C"/.committed/a[0-9]*; do if [ -d "$k" ]; then find "$k" -mindepth 1 -delete 2>/dev/null; fi; done;'; To='rm -rf -- "$C/.committed";'; Tests=$tShell }
    @{ F=$CL; N='reaper skips its staleness re-check'; From='    if (-not $Force) { $fresh = ''[ -z "$(find "$C" -maxdepth 0 -mmin +'' + [int]$Minutes + '' 2>/dev/null)" ]'' }'; To='    if ($false) { }'; Tests=$tShell }
    @{ F=$CR; N='uncovered claim assumed WON';         From="            elseif (`$s -eq 'ORIGIN' -or `$s -eq 'NONE') { `$res.Verdicts[`$slot] = 'LOST' }"; To="            elseif (`$true) { `$res.Verdicts[`$slot] = 'WON' }"; Tests=$tRemote }
    # 12 spaces, not the plan's 8: the per-root claim lock put this function's body in a try.
    @{ F=$LO; N='local commit reads CEDED as COMMITTED'; From="            else { `$res.Verdicts[`$slot] = 'CEDED' }"; To="            else { `$res.Verdicts[`$slot] = 'COMMITTED' }"; Tests=$tLocal }
    @{ F=$CF; N='refill trims round two alone';        From='        $union = $wonBytes + [long]($moreArr | Measure-Object -Property Bytes -Sum).Sum'; To='        $union = [long]($moreArr | Measure-Object -Property Bytes -Sum).Sum'; Tests=$tAssem }
    # The "evidence" rule this once watched was REMOVED by 9397e6cf (2026-09-30): an album
    # now goes to .pn-failed only past the last step of the cool-off ladder. Re-pointed
    # 2026-10-16 at the rule that replaced it.
    @{ F=$CF; N='a give-up inside the ladder moves the album to .pn-failed'; From='    if ($canMove -and $g.Exhausted) {'; To='    if ($canMove) {'
       Tests=@($tPull + (Join-Path $mod 'tests\PullGiveUp.Tests.ps1')) }
    @{ F=$P;  N='a ceded commit is treated as a failure'; From="                elseif (`$v -eq 'CEDED') {"; To='                elseif ($false) {'; Tests=$tPull }
    # Claims a batch never recorded, on stacks with no album in it.
    @{ F=$P;  N='unrecorded claims wait for the end of Pull'; From='    Invoke-PnReleaseUnrecordedClaims -Config $Config -TransferSet $TransferSet -Manifest $Manifest'; To='    $null = $null'; Tests=$tPull }
    @{ F=$CF; N='unrecorded-claim release touches stacks with albums'; From='        if ($src -eq $script:PnRetrySource -or $withClaims.ContainsKey([string]$src)) { continue }'; To='        if ($src -eq $script:PnRetrySource) { continue }'; Tests=$tPull }
    @{ F=$CF; N='one stack''s cleanup failure stops the rest'; From='        catch { Write-PnLog -Config $Config -Level ''WARN'' -Event ''pull'' -Batch $Manifest.BatchId -Message "could not clean up this batch''s claims on ''$src'' (the next Assemble retries): $($_.Exception.Message)" }'; To='        catch { throw }'; Tests=$tPull }

    # ------------------------------------------------- exclusive destination (2.31.0)
    # Every From below occurs exactly ONCE in its file (checked 2026-09-14): the harness
    # replaces every occurrence. ShipShell's tests need Git Bash, and its RemoveShipTemp tests
    # the WinSCP assembly -- without them they SKIP and those mutations survive falsely.
    @{ F=$P;  N='Ship never hands out a temp leaf';                    From='if ($canRename) {'; To='if ($false) {'; Tests=$tShip }
    @{ F=$P;  N='fallback: an unreadable identity ships silently';     From='        if (-not $shipName) {'; To='        if ($false) {'; Tests=$tShip }
    @{ F=$T;  N='work block reads a same-named release as our partial'; From='(-not $ownSize.ContainsKey($nm)) -or ($ownSize[$nm] -ne $_.Length) })'; To='(-not $ownSize.ContainsKey($nm)) })'; Tests=$tShip }
    @{ F=$T;  N='Local seam reads a same-named release as our partial'; From='(-not $ownSizes.ContainsKey($nm)) -or ($ownSizes[$nm] -ne $_.Length) })'; To='(-not $ownSizes.ContainsKey($nm)) })'; Tests=$tShip }
    @{ F=$AL; N='sweep command drops the token';      From='-name ''.pn-ship+$PipelineName+$tok+*'' -prune'; To='-name ''.pn-ship+$PipelineName+*'' -prune'; Tests=@($tShip + $tShipSh) }
    @{ F=$AL; N='sweep command does not prune';       From='-name ''.pn-ship+$PipelineName+$tok+*'' -prune " +'; To='-name ''.pn-ship+$PipelineName+$tok+*'' " +'; Tests=$tShipSh }
    @{ F=$AL; N='sweep stops short of the deepest album'; From='find $r -mindepth 1 -maxdepth 6 -type d'; To='find $r -mindepth 1 -maxdepth 5 -type d'; Tests=$tShipSh }
    @{ F=$T;  N='Local sweep drops the token';        From='$prefix = ".pn-ship+$PipelineName+$($Token.Substring(0, 8))+"'; To='$prefix = ".pn-ship+$PipelineName+"'; Tests=@($tShip + $tSweep) }
    @{ F=$T;  N='work block fails on a held candidate'; From='if ($out -match ''PN_HELD'') {'; To='if ($false) {'; Tests=@($tShip + $tShipSh) }
    @{ F=$T;  N='one copy: work block steps aside from its own release'; From='if ($sameRelease) {'; To='if ($false) {'; Tests=@($tShip + $tShipSh) }
    @{ F=$T;  N='one copy: Local seam steps aside from its own release'; From='if ($landedHere) {'; To='if ($false) {'; Tests=$tShip }
    @{ F=$T;  N='Local seam never frees an empty candidate'; From='try { [System.IO.Directory]::Delete($cand, $false) } catch { }'; To='$null = $cand'; Tests=$tShip }
    @{ F=$P;  N='Ship leaves a quarantined album''s temp'; From='try { [void]$Transfer.RemoveShipTemp([string]$qa.RelPath, $leaf) } catch { }'; To='$null = $leaf'; Tests=$tShip }
    @{ F=$P;  N='the ship sweep runs on every Assemble'; From='if (((Get-Date) - $script:PnLastShipSweep).TotalMinutes -ge 60) {'; To='if ($true) {'; Tests=$tSweep }
    @{ F=$P;  N='a failed ship sweep fails Assemble';  From='-Message "ship temporary sweep failed: $($_.Exception.Message)"'; To='-Message "x"; throw'; Tests=$tSweep }
    @{ F=$T;  N='WinSCP RemoveShipTemp looks inside the album'; From='$temp = $remote.Substring(0, $remote.LastIndexOf(''/'')) + ''/'' + $TempLeaf'; To='$temp = $remote + ''/'' + $TempLeaf'; Tests=$tShipSh }
    @{ F=$T;  N='WinSCP sweep counts the sentinel';    From='Where-Object { $_ -match ''/\.pn-ship\+'' }).Count'; To='Where-Object { $_ -ne '''' }).Count'; Tests=$tShipSh }

    # ------------------------------------------------------------- batch budget (2.32.0)
    @{ F=$SP; N='budget: the watcher never checks it';          From='if ($budget.Active -and $budget.Remaining -le 0) {'; To='if ($false) {'; Tests=$tBudget }
    @{ F=$SP; N='budget: a failed batch is counted';            From='if ($r.Success) {'; To='if ($true) {'; Tests=$tBudget }
    @{ F=$SP; N='budget: every restart alerts';                 From='-Message "$(Get-PnBudgetName -Unit $budget.Unit) spent ($(Format-PnBudgetUsage -Budget $budget)), stopping"'; To='-Message "$(Get-PnBudgetName -Unit $budget.Unit) spent ($(Format-PnBudgetUsage -Budget $budget)), stopping"; Add-PnPendingAlert -Config $Config -Message ''batch budget spent, stopping'''; Tests=$tBudget }
    @{ F=$BU; N='budget: the same batch is counted twice';      From='if ($before.LastBatchId -and $before.LastBatchId -eq $BatchId) {'; To='if ($false) {'; Tests=$tBudget }
    @{ F=$BT; N='batch id: a taken id is reused';               From='if (-not (Test-Path -LiteralPath (Get-PnBatchDir -Config $Config -BatchId $id))) { return $id }'; To='return $id'; Tests=(@(Join-Path $mod 'tests\Batch.Tests.ps1') + $tBudget) }
    @{ F=$P;  N='batch id: Assemble does not ask for a free id'; From='$batchId = New-PnBatchId -Now $Now -Config $Config'; To='$batchId = New-PnBatchId -Now $Now'; Tests=(@(Join-Path $mod 'tests\Phases.Tests.ps1') + $tBudget) }
    @{ F=$BU; N='budget: JustSpent never fires';               From='JustSpent = ($after.Active -and $after.Remaining -eq 0 -and $before.Active -and $before.Remaining -gt 0)'; To='JustSpent = $false'; Tests=$tBudget }
    @{ F=$BU; N='budget: an already-spent budget alerts again'; From=' -and $before.Active -and $before.Remaining -gt 0)'; To=')'; Tests=$tBudget }
    @{ F=$BU; N='budget: a corrupt counter hands back every batch'; From='if ($active -and $unit -eq ''batches'' -and $spent -lt $atSet)  { $spent = $atSet }'; To='if ($false) { }'; Tests=$tBudget }
    @{ F=$BU; N='budget: Set ignores the lifetime count';       From='-Granted ($now.Spent + $Batches) -SpentAtSet $now.Spent'; To='-Granted $Batches -SpentAtSet 0'; Tests=$tBudget }
    @{ F=$BU; N='budget: a malformed file reads as zero';       From='catch { $active = $false }'; To='catch { $active = $true; $granted = 0; $atSet = 0 }'; Tests=$tBudget }
    @{ F=$BU; N='budget: the warn-once latch is dropped';       From='if (-not $active -and -not $script:PnBudgetWarned) {'; To='if (-not $active) {'; Tests=$tBudget }
    # Anchor follows §4f's rename: the twenty Write-Host calls became Write-PnOperatorLine,
    # and this mutation's anchor spanned one of them. -CheckAnchors caught it before the
    # run -- an unapplied mutation "looks exactly like a behaviour nobody broke" (§12e).
    @{ F=$I;  N='budget: enable wipes it'
       From="            Set-PnDrainRequested -Config `$Config -Requested `$false`n            Write-PnOperatorLine 'Pipeline enabled.'"
       To  ="            Set-PnDrainRequested -Config `$Config -Requested `$false`n            `$null = Clear-PnBatchBudget -Config `$Config`n            Write-PnOperatorLine 'Pipeline enabled.'"
       Tests=$tBudget }
    @{ F=$CT; N='budget: start leaves a spent budget in place';       From='if ($budgetNow.Active -and [int]$budgetNow.Remaining -le 0) {'; To='if ($false) {'; Tests=$tBudget }

    # ------------------------------------------------------------- track budget (2.48.0)
    @{ F=$SP; N='tracks: the cap never reaches Assemble';        From='$batchTarget = Get-PnBudgetBatchTarget -Config $Config -Budget $budget'; To='$batchTarget = [int]$Config.BatchTargetTracks'; Tests=$tBudget }
    @{ F=$SP; N='tracks: the cap lowers the running config';     From='$assembleConfig = $Config.Clone()'; To='$assembleConfig = $Config'; Tests=$tBudget }
    @{ F=$SP; N='tracks: a batch spends no tracks';              From='-Tracks $batchTracks'; To='-Tracks 0'; Tests=$tBudget }
    @{ F=$BU; N='tracks: the cap can exceed BatchTargetTracks';  From=' -and [int]$Budget.Remaining -lt $target) {'; To=') {'; Tests=$tBudget }
    @{ F=$BU; N='tracks: a batch budget caps the batch';         From='$Budget.Unit -eq ''tracks'' -and [int]$Budget.Remaining -gt 0'; To='[int]$Budget.Remaining -gt 0'; Tests=$tBudget }
    @{ F=$BU; N='tracks: a corrupt counter hands back every track'; From='if ($active -and $unit -eq ''tracks''  -and $tracks -lt $atSet) { $tracks = $atSet }'; To='if ($false) { }'; Tests=$tBudget }
    @{ F=$BU; N='tracks: measured on batches';                   From='$counted   = $(if ($unit -eq ''tracks'') { $tracks } else { $spent })'; To='$counted   = $spent'; Tests=$tBudget }
    @{ F=$BU; N='tracks: Add mixes units';                       From='if (-not $now.Active -or $now.Unit -ne $unit) {'; To='if (-not $now.Active) {'; Tests=$tBudget }
    @{ F=$BU; N='tracks: -Add counts the overshoot against the top-up'; From='$base    = [math]::Max([int]$now.Granted, $counted)'; To='$base    = [int]$now.Granted'; Tests=$tBudget }
    @{ F=$BU; N='tracks: Used hides the overshoot';              From='$used      = $counted - $atSet'; To='$used      = [math]::Max($allotted - $remaining, 0)'; Tests=$tBudget }
    @{ F=$BU; N='tracks: a batch budget''s Used is uncapped';     From='if ($unit -eq ''batches'') { $used = [math]::Max($allotted - $remaining, 0) }'; To=''; Tests=$tBudget }
    @{ F=$BU; N='tracks: one latch silences both warnings';      From='$script:PnBudgetTracksWarned = $true'; To='$script:PnBudgetSpentWarned = $true'; Tests=$tBudget }
    @{ F=$BU; N='tracks: an unknown unit is a budget';           From='@(''batches'', ''tracks'') -contains $u'; To='$true'; Tests=$tBudget }
    @{ F=$BU; N='tracks: a pre-unit file is no budget';          From='if ([string]::IsNullOrEmpty($u)) { $u = ''batches'' }'; To=''; Tests=$tBudget }
    @{ F=$BU; N='tracks: the lifetime count is not accumulated'; From='Tracks = $before.TracksSpent + $Tracks'; To='Tracks = $Tracks'; Tests=$tBudget }
    @{ F=$BU; N='tracks: Set ignores the lifetime count';        From='-Granted ($now.TracksSpent + $Tracks) -SpentAtSet $now.TracksSpent'; To='-Granted $Tracks -SpentAtSet 0'; Tests=$tBudget }
    @{ F=$CT; N='tracks: -Add on a track budget adds batches';   From='$addUnit = $(if ((Get-PnBudgetNow).Unit -eq ''tracks'') { ''track'' } else { ''batch'' })'; To='$addUnit = ''batch'''; Tests=$tBudget }
    @{ F=$BU; N='tracks: ceded albums spend the budget';         From='if ($status -eq ''ceded'') { continue }'; To=''; Tests=$tBudget }
    @{ F=$BU; N='tracks: Pull and Stage quarantines spend it';   From='if (@(''assembled'', ''pulled'') -contains $after) { continue }'; To=''; Tests=$tBudget }
    @{ F=$BT; N='tracks: a quarantine records no phase';         From='$a | Add-Member -NotePropertyName QuarantinedAfterPhase -NotePropertyValue ([string]$Manifest.Phase) -Force'; To='$null = $a'; Tests=$tBudget }
    @{ F=$SP; N='tracks: counted from the in-memory manifest';   From='try { $finished = Get-PnManifest -Config $Config -BatchId ([string]$manifest.BatchId) } catch { $finished = $null }'; To='$finished = $null'; Tests=$tBudget }
    @{ F=$SV; N='tracks: the verdict always says batch budget';  From='$budgetName  = Get-PnBudgetName -Unit ([string]$Status.BudgetUnit)'; To='$budgetName  = ''batch budget'''; Tests=$tBudget }

    # ------------------------------------------------ pipeline identity (2026-09-14)
    @{ F=$CL; N='identity: the token ignores the hostname';    From='("pn-pipeline-token:$machine")'; To='("pn-pipeline-token:")'; Tests=$tIdentity }
    @{ F=$CL; N='identity: the hostname case splits one machine'; From='([string](Get-PnHostName)).Trim().ToUpperInvariant()'; To='([string](Get-PnHostName)).Trim()'; Tests=$tIdentity }

    # ------------------------------------------------ claim refusal backoff (2026-09-14)
    @{ F=$BT; N='refusal: selection still picks a refused stack'; From='if ($ClaimRefused -contains $name) { continue }'; To='$null = $name'; Tests=$tRefusal }
    @{ F=$CF; N='refusal: the backoff is ignored';             From='if ($null -ne $prior -and ($prior.GaveUp -or $Now -lt $prior.NextCheck)) {'; To='if ($false) {'; Tests=$tRefusal }
    @{ F=$CF; N='refusal: giving up is ignored';               From='($prior.GaveUp -or $Now -lt $prior.NextCheck)'; To='($Now -lt $prior.NextCheck)'; Tests=$tRefusal }
    @{ F=$CF; N='refusal: the schedule never steps';           From='$minutes = [int]$steps[$failures - 1]'; To='$minutes = [int]$steps[0]'; Tests=$tRefusal }
    @{ F=$CF; N='refusal: a re-check trusts the cached no';    From='if ($null -ne $prior -and $t.PSObject.Properties[''ClaimCapable'']) { $t.ClaimCapable = $null }'; To='$null = $prior'; Tests=$tRefusal }
    @{ F=$CF; N='refusal: a recovered stack is not forgotten'; From='[void]$script:PnClaimRefusals.Remove([string]$name)'; To='$null = $name'; Tests=$tRefusal }
    @{ F=$CF; N='refusal: an outage alerts on every changed message'; From='if ($classes.ContainsKey($_)) { $cls = [string]$classes[$_] }'; To='$null = $classes'; Tests=$tRefusal }
    @{ F=$CF; N='refusal: the claim step keeps an unconfirmed stack'; From='if ($claimable) {'; To='if ($false) {'; Tests=$tRefusal }
    @{ F=$CF; N='refusal: a maintenance fault leaves the stack gatherable'; From='if (-not $ctx.Capable.ContainsKey($name)) {'; To='if ($false) {'; Tests=$tRefusal }
    @{ F=$CF; N='refusal: an outage counts toward giving up';  From='$verdict = (-not $t.PSObject.Properties[''ClaimCapable'']) -or ($null -ne $t.ClaimCapable)'; To='$verdict = $true'; Tests=$tRefusal }

    # ---------------------------------------------------- pre-merge review fixes
    @{ F=$CF; N='review: an unanswered reconcile reads as capable'; From='if ($own.Status -ne ''ok'') {'; To='if ($false) {'; Tests=$tRefusal }
    @{ F=$CF; N='review: an unanswered claim listing holds nothing'; From='if ($list.Status -ne ''ok'') { $ctx.Held[$name] = $true }'; To='if ($false) { $ctx.Held[$name] = $true }'; Tests=$tAssem }
    @{ F=$CF; N='review: a source gone from the config fails its pull'; From='if (-not $inConfig) { continue }'; To='if ($false) { continue }'; Tests=$tPull }
    @{ F=$CF; N='review: unslotted albums share one probe key'; From='if (-not $ps) { $ps = (''u{0:D4}'' -f ($pi + 1)) }'; To='if (-not $ps) { $ps = ''u0000'' }'; Tests=$tPull }
    @{ F=$CF; N='review: a pre-claims pulled album is ceded'; From='if ($st -eq ''NONE'' -and -not $a.ClaimSlot) {'; To='if ($false) {'; Tests=$tPull }
    @{ F=$P;  N='review: failed claims report idle'; From='        if ($claim.Lost -eq 0) {'; To='        if ($claim.Lost -eq 0 -and $claimCtx.Refused.Count -gt 0) {'; Tests=$tAssem }

    # ------------------------------------------- a failed chunk no longer ends the pass
    # Re-anchored 2026-10-16 onto 29c7aad2's per-source judgement (step 5 of the chunk loop).
    @{ F=$P;  N='chunk: a failed chunk ends the pass'
       From='        Save-PnManifest -Config $Config -Manifest $Manifest
    }

    # 6. A SOURCE PAST ITS OUTAGE BUDGET IS CEDED'
       To  ='        Save-PnManifest -Config $Config -Manifest $Manifest
        if ($transient) { break }
    }

    # 6. A SOURCE PAST ITS OUTAGE BUDGET IS CEDED'; Tests=$tPull }
    @{ F=$P;  N='chunk: a silent stack is never marked down'; From='            if (-not $alive -and -not $stackDown.ContainsKey($src)) {'; To='            if ($false) {'; Tests=$tPull }
    @{ F=$P;  N='chunk: a silent stack''s albums are still sent'; From='            $chunk = @($chunk | Where-Object { -not $stackDown.ContainsKey([string](Get-PnAlbumSource -Album $_)) })'; To='            $null = $null'; Tests=$tPull }
    @{ F=$P;  N='chunk: a partly-successful chunk skips the touch'; From='            elseif (@($mine | Where-Object { $_.Kind -eq ''unknown'' }).Count -gt 0) {'; To='            elseif (@($mine | Where-Object { $_.Kind -eq ''unknown'' }).Count -gt 0 -and -not $chunkOk.ContainsKey($src)) {'; Tests=$tPull }

    # ----------------------------------- staged copies, and pull counters per stack
    @{ F=$P;  N='resume: a claimed staged copy is trusted'; From='        if ($complete -and ($a.ClaimRelPath -or $null -ne (Get-PnClaimingTransfer -TransferSet $TransferSet -Source $src -Cache $claimCache))) {'; To='        if ($false) {'; Tests=$tPull }
    @{ F=$VF; N='resume: completeness counts every file'; From='    $tracks = @($files | Where-Object { $exts -contains $_.Extension.ToLowerInvariant() }).Count'; To='    $tracks = $files.Count'; Tests=$tPull }
    @{ F=$VF; N='resume: a .filepart counts as complete'; From='    if (@($files | Where-Object { $_.Name -like ''*.filepart'' }).Count -gt 0) { return $false }'; To='    '; Tests=$tPull }
    @{ F=$CF; N='resume: adoption counts every file'; From='                if (Test-PnLocalCopyComplete -LocalDir $legacyLocal -TrackCount ([int]$a.TrackCount)) {'; To='                if ((Test-Path -LiteralPath $legacyLocal) -and @(Get-ChildItem -LiteralPath $legacyLocal -File).Count -ge [int]$a.TrackCount) {'; Tests=$tPull }
    @{ F=$ST; N='counters: pull counters shared across stacks'; From='    return "pull|$Source|$RelPath"'; To='    return $RelPath'; Tests=$tPull }
    @{ F=$ST; N='counters: retry -Album leaves the per-stack counters'; From='            Remove-Item -LiteralPath $f.FullName -Force'; To='            $null = $null'; Tests=@(Join-Path $mod 'tests\Command.Tests.ps1') }
    @{ F=$ST; N='counters: a typographic apostrophe ends the saved string'; From='        if ($v -is [string]) { "    $k = ''$([System.Management.Automation.Language.CodeGeneration]::EscapeSingleQuotedStringContent($v))''" }'; To='        if ($v -is [string]) { "    $k = ''$($v -replace "''", "''''")''" }'; Tests=@(Join-Path $mod 'tests\State.Tests.ps1') }
    @{ F=$P;  N='chunk: a thrown pull ends the phase'; From='                $chunkThrew[$srcName] = [string]$_.Exception.Message'; To='                return (New-PnPhaseResult -Success $false -Outcome ''transient'' -Message ''mutated'')'; Tests=$tPull }

    # ------------------------------------------- long-path preflight (2026-09-15)
    @{ F=$C;  N='longpath: 0 reads as enabled';            From='if ($null -ne $Value -and [string]$Value -eq ''1'') { return '''' }'; To='if ($null -ne $Value) { return '''' }'; Tests=$tLongPath }
    @{ F=$C;  N='longpath: absent reads as enabled';       From='if ($null -ne $Value -and [string]$Value -eq ''1'') { return '''' }'; To='if ($null -eq $Value -or [string]$Value -eq ''1'') { return '''' }'; Tests=$tLongPath }
    @{ F=$SP; N='longpath: the watcher never checks it';   From='            if ($longPath) {'; To='            if ($false) {'; Tests=$tLongPath }
    @{ F=$SP; N='longpath: a refusal carries on anyway';   From="                Send-PnCoalescedAlerts -Config `$Config`n                return`n            }`n`n            `$check"; To="                Send-PnCoalescedAlerts -Config `$Config`n            }`n`n            `$check"; Tests=$tLongPath }

    # ------------------- one selection, oldest first across every source (2.35.0)
    @{ F=$BT; N='union: an oversized unit comes in on top of a non-empty batch'; From='                   -TakeFirst $batchEmpty)'; To='                   -TakeFirst $true)'; Tests=$tOvershoot }
    @{ F=$BT; N='union: an empty batch refuses an oversized unit'; From='    $batchEmpty = ($TracksSoFar -eq 0 -and $BytesSoFar -eq 0)'; To='    $batchEmpty = $false'; Tests=$tOvershoot }
    @{ F=$BT; N='union: Select-PnBatchUnit ignores TakeFirst'; From='        if ($chosen.Count -eq 0 -and $TakeFirst) {'; To='        if ($chosen.Count -eq 0) {'; Tests=$tOvershoot }
    # Re-anchored 2026-10-16: 137836b4 put Tier first; age still orders within a tier.
    @{ F=$BT; N='union: source order instead of age'; From='Sort-Object -Property Tier, OldestWrite, SourceIndex, Index))'; To='Sort-Object -Property Tier, SourceIndex, Index))'; Tests=$tOvershoot }
    @{ F=$BT; N='union: the retry source is sorted with the stacks'; From='Unit = $u; Retry = $isRetry;'; To='Unit = $u; Retry = $false;'; Tests=$tOvershoot }
    # ------------------------------ idle says who holds the claims (2.36.0)
    @{ F=$SP; N='idle: a new reason is not logged once already idle'; From='if ($lastAssemble -ne ''idle'' -or $idleKey -ne $lastIdleKey -or'; To='if ($lastAssemble -ne ''idle'' -or'; Tests=$tIdle }
    @{ F=$SP; N='idle: the claimed countdown is logged once, not every check'; From=' -or $idleKey.StartsWith(''claimed:'')) {'; To=') {'; Tests=$tIdle }
    @{ F=$SP; N='idle: empty is logged every check'; From=' -or $idleKey.StartsWith(''claimed:'')) {'; To=' -or $true) {'; Tests=$tIdle }
    @{ F=$CF; N='idle: the key carries the counts'; From='Key  = ((@($rows | ForEach-Object { $_.Pipeline } | Sort-Object -Unique)) -join '','')'; To='Key  = (@($parts) -join ''; '')'; Tests=$tIdle }
    @{ F=$P;  N='idle: other pipelines'' claims are never named'; From='if (-not [string]::IsNullOrWhiteSpace($others.Text)) {'; To='if ($false) {'; Tests=$tIdle }
    @{ F=$CF; N='idle: one pipeline''s batches are not summed per stack'; From='Slots = [int](($_.Group | Measure-Object Slots -Sum).Sum)'; To='Slots = [int]$_.Group[0].Slots'; Tests=$tIdle }

    # ----------------------------- a running watcher reloads config.psd1 (2.39.0)
    @{ F=$SP; N='reload: the watcher never checks'; From='$reload = Invoke-PnConfigReload -ConfigPath $ConfigPath -Config $Config -TransferSet $transferSet -State $reloadState'; To='$reload = [PSCustomObject]@{ Applied = @(); NeedsRestart = @(); Rejected = $false }'; Tests=$tReload }
    @{ F=$SP; N='reload: a batch never checks between phases'; From='$reload = Invoke-PnConfigReload -ConfigPath $ConfigPath -Config $Config -TransferSet $TransferSet -State $ReloadState'; To='$reload = [PSCustomObject]@{ Applied = @(); NeedsRestart = @(); Rejected = $false }'; Tests=$tReload }
    @{ F=$SP; N='reload: the watcher does not hand the batch its reload state'; From='-ConfigPath $ConfigPath -ReloadState $reloadState'; To='-ConfigPath '''' -ReloadState $null'; Tests=$tReload }
    @{ F=$RL; N='reload: live settings are not written'; From='            $Config[$c.Key] = $new[$c.Key]'; To='            $null = $null'; Tests=$tReload }
    @{ F=$RL; N='reload: built transfers keep their old copy'; From='                        $t.Config[$c.Key] = $new[$c.Key]'; To='                        $null = $null'; Tests=$tReload }
    @{ F=$RL; N='reload: restart-only settings go live'; From='Live = ($script:PnLiveConfigKeys -contains $k)'; To='Live = $true'; Tests=$tReload }
    @{ F=$RL; N='reload: a broken file is reported every tick'; From='                $State.Fingerprint = $fp'; To='                $null = $null'; Tests=$tReload }
    @{ F=$RL; N='reload: secrets reach the log'; From='if ($script:PnSecretConfigKeys -contains $Change.Key -or'; To='if ($false -or'; Tests=$tReload }
    @{ F=$RL; N='reload: the fleet source list reads as a change'; From='if ($registry -and $k -eq ''Sources'') { continue }'; To='$null = $registry'; Tests=$tReload }
    @{ F=$C;  N='reload: a file that does not parse is reported as a null reference'; From='Import-PowerShellDataFile -LiteralPath $Path -ErrorAction Stop'; To='Import-PowerShellDataFile -LiteralPath $Path'; Tests=$tReload }

    # ------------------- the handover is re-driven every minute for 15 min (2.43.0)
    @{ F=$P; N='handover: no ladder, one attempt per tick'; From='if ($handoverAttempts -ge $plan.MaxAttempts) { break }'; To='break'; Tests=$tLadder }
    @{ F=$P; N='handover: the ladder never ends'; From='if (-not ($result.PSObject.Properties[''Started''] -and -not $result.Started)) { break }'; To='if ($false) { break }'; Tests=$tLadder }
    @{ F=$P; N='handover: a spent ladder holds for another tick'; From='            SpendNow = $true'; To='            SpendNow = $false'; Tests=$tLadder }
    @{ F=$P; N='handover: a drain waits out the ladder'; From="if ((Get-PnDrainMode -Config `$Config) -eq 'phase') { `$drained = `$true; break }"; To='$null = $Config'; Tests=$tLadder }

    # ------------------------------- two stops: batch (default) and phase (2.44.0)
    @{ F=$P;  N='stop: a batch stop cuts the handover ladder short'; From="if ((Get-PnDrainMode -Config `$Config) -eq 'phase') { `$drained = `$true; break }"; To='if (Get-PnDrainRequested -Config $Config) { $drained = $true; break }'; Tests=$tDrainMode }
    @{ F=$SP; N='stop: a batch stop stops at a phase boundary'; From="if ((Get-PnDrainMode -Config `$Config) -eq 'phase') {`n            return [PSCustomObject]@{"; To="if (Get-PnDrainRequested -Config `$Config) {`n            return [PSCustomObject]@{"; Tests=$tDrainMode }
    @{ F=$SP; N='stop: a phase stop runs the batch out'; From="if ((Get-PnDrainMode -Config `$Config) -eq 'phase') {`n            return [PSCustomObject]@{"; To="if ((Get-PnDrainMode -Config `$Config) -eq 'batch') {`n            return [PSCustomObject]@{"; Tests=$tDrainMode }
    @{ F=$SP; N='stop: a batch stop never exits between batches'; From='if (Get-PnDrainRequested -Config $Config) {'; To="if ((Get-PnDrainMode -Config `$Config) -eq 'phase') {"; Tests=$tDrainMode }
    @{ F=$SP; N='stop: a drain file with no mode reads as a batch stop'; From="    if (`$first -eq 'batch' -or `$first -eq 'phase') { return `$first }`n    return 'phase'"; To="    if (`$first -eq 'batch' -or `$first -eq 'phase') { return `$first }`n    return 'batch'"; Tests=$tDrainMode }
    @{ F=$SP; N='stop: an unnamed mode means a batch stop'; From="[ValidateSet('batch', 'phase')][string]`$Mode = 'phase'"; To="[ValidateSet('batch', 'phase')][string]`$Mode = 'batch'"; Tests=$tDrainMode }
    @{ F=$I;  N='stop: the drain command ignores the mode it was given'; From='Set-PnDrainRequested -Config $Config -Requested $true -Mode $DrainMode'; To="Set-PnDrainRequested -Config `$Config -Requested `$true -Mode 'phase'"; Tests=$tDrainMode }
    @{ F=$I;  N='stop: an unqualified drain command means a phase stop'; From="[ValidateSet('batch', 'phase')][string]`$DrainMode = 'batch',"; To="[ValidateSet('batch', 'phase')][string]`$DrainMode = 'phase',"; Tests=$tDrainMode }
    @{ F=$CT; N='stop: -Phase is ignored and every stop is a batch stop'; From="`$drainMode = if (`$Phase) { 'phase' } else { 'batch' }"; To="`$drainMode = 'batch'"; Tests=$tDrainMode }
    # THESE THREE FOLLOWED THEIR CODE INTO THE MODULE (Phase D, 2026-09-22). They anchored
    # on verdict text that lived in Show-PnState; the tree is now Private/StatusVerdict.ps1,
    # so each would otherwise have matched NOTHING -- and §12e's warning is that an
    # unapplied mutation "looks exactly like a behaviour nobody broke". -CheckAnchors is
    # what caught it, before the run rather than after.
    #
    # Retargeted at $tVerdict rather than $tDrainMode: the rule is the same, the assertion
    # is the same, and it now costs ~2.4s instead of ~82s. The end-to-end DrainMode tests
    # are KEPT (§9) and still pass -- they prove the CLI wires up, which is a different
    # claim from "the rule is correct".
    @{ F=$SV; N='stop: status never says a stop is pending'
       From='    if ($WatcherCount -gt 0 -and $Status.Draining) {'
       To  ='    if ($false) {'; Tests=$tVerdict }
    @{ F=$SV; N='stop: status promises a DISABLED pipeline will stop'
       From="                -Message (`"  STUCK - a {0} stop is pending, but the pipeline is DISABLED, so the watcher never reaches the stop check and will not exit.`" -f `$Status.DrainMode) ``"
       To  ="                -Message (`"  STOPPING - a {0} stop is pending`" -f `$Status.DrainMode) ``"; Tests=$tVerdict }
    @{ F=$SV; N='stop: status says only how to cancel, never how to land it sooner'
       From="                '    Sooner:  stop -Phase (end of this phase)   stop -Now (at once)   Cancel:  start'"
       To  ="                '    Cancel:  start'"; Tests=$tVerdict }
    @{ F=$CT; N='stop: a disabled pipeline is told re-enabling is enough'; From="            Write-Warning '    .\pn-control.ps1 start   and then stop again  (start clears any pending stop)'"; To="            Write-Warning '    re-enable it so the drain can run'"; Tests=$tDrainMode }
    @{ F=$CT; N='stop: a batch stop waits only the phase wait'; From="                    `$waitMin = [int]([double]`$cfgForWait.PnBatchCeilingHours * 60)`n                    `$waitSrc = 'PnBatchCeilingHours'"; To="                    `$waitMin = [int]`$cfgForWait.DrainWaitMinutes`n                    `$waitSrc = 'DrainWaitMinutes'"; Tests=$tDrainMode }
    @{ F=$P; N='handover: a spent batch gets a full ladder again'; From='    if ($plan.MaxAttempts -gt 1 -and'; To='    if ($false -and'; Tests=$tLadder }
    @{ F=$P; N='handover: minutes and seconds are not a count'; From='$max = [int][math]::Max(1, [math]::Floor(($minutes * 60) / $seconds))'; To='$max = 3'; Tests=$tLadder }

    # --------------------------- the RDP reconnect task settles first (2.42.0)
    @{ F=$RC; N='rdp: acts without re-checking after the wait'; From='$after = Get-DisconnectedSession'; To='$after = $before'; Tests=$tRdp }
    @{ F=$RC; N='rdp: never waits for a connection in progress'; From="        if (`$line -match '\s(?<id>\d+)\s+(ConnQ|Conn|Init)(\s|`$)') { `$out[[int]`$Matches.id] = `$true }"; To='        $null = $line'; Tests=$tRdp }
    @{ F=$RC; N='rdp: waits for a connection that was already there'; From='$new = @(@((Get-ConnectingSessionId).Keys) | Where-Object { -not $connectingBefore.ContainsKey($_) })'; To='$new = @(@((Get-ConnectingSessionId).Keys))'; Tests=$tRdp }
    @{ F=$RC; N='rdp: strands the session when the wait runs out'; From="judging session(s) `$ids on their own state instead of waiting longer`")`n        break"; To="judging session(s) `$ids on their own state instead of waiting longer`")`n        exit 0"; Tests=$tRdp }
    # NO MUTATION for the states the row match accepts, deliberately. Since 2.42.2 only a
    # session id that appeared AFTER the disconnect delays anything, and the rdp-tcp Listen row
    # is in both snapshots -- so widening the match to include it changes no outcome any test
    # can see. The narrow match stays as documentation of intent; the snapshot is the guard.
    @{ F=$RC; N='rdp: moves every account''s session'; From='        if ($want -and $Matches.user -ne $want) { continue }'; To='        $null = $want'; Tests=$tRdp }
    @{ F=$RC; N='rdp: moves a session that disconnected during the wait'; From='foreach ($id in @($before.Keys | Sort-Object)) {'; To='foreach ($id in @($after.Keys | Sort-Object)) { if (-not $before.ContainsKey($id)) { $before[$id] = $after[$id] }'; Tests=$tRdp }
    @{ F=$RC; N='rdp: waits even when nothing is disconnected'; From='if ($before.Count -eq 0) {'; To='if ($false) {'; Tests=$tRdp }
    @{ F=$RC; N='rdp: a run with nothing to do is silent'; From="    Write-ReconnectLog 'disconnect seen, but no disconnected session for this account; nothing to do'"; To='    $null = $null'; Tests=$tRdp }
    @{ F=$RC; N='rdp: a successful run exits non-zero'; From="if (`$failed -gt 0) { exit 1 }`nexit 0"; To="if (`$failed -gt 0) { exit 1 }"; Tests=$tRdp }
    @{ F=$RC; N='rdp: a failed tscon reports success'; From='if ($failed -gt 0) { exit 1 }'; To='$null = $failed'; Tests=$tRdp }
    @{ F=$RG; N='rdp: a disconnect during a wait is discarded'; From='    -MultipleInstances Queue `'; To='    -MultipleInstances IgnoreNew `'; Tests=$tRdp }

    # ------------------------------------------------ code review fixes (2.41.0)
    @{ F=$CF; N='review: the refill re-offers albums round one won'; From=' -ClaimRefused @($Context.Refused.Keys) -ExcludeAlbums $taken'; To=' -ClaimRefused @($Context.Refused.Keys)'; Tests=$tOvershoot }
    @{ F=$BT; N='review: selection ignores ExcludeAlbums'; From='if ($ExcludeAlbums.Count -gt 0) {'; To='if ($false) {'; Tests=$tOvershoot }
    @{ F=$P;  N='review: a lost claim race carries no reason key'; From='-Outcome ''idle'' -Key ''lost'' -Message'; To='-Outcome ''idle'' -Message'; Tests=@((Join-Path $mod 'tests\TwoPipeline.Tests.ps1')) }
    @{ F=$AS; N='review: a lost claim race reads as empty stacks'; From='elseif ([string]$Status.AssembleKey -eq ''lost'') {'; To='elseif ($false) {'; Tests=$tView }

    # --------------- status and watch read the recorded Assemble outcome (2.37.0)
    @{ F=$SP; N='view: the watcher never records the outcome'; From='                Write-PnAssembleState -Config $Config -Result $a -Now (Get-Date)'; To='                $null = $null'; Tests=$tView }
    @{ F=$I;  N='view: status omits the recorded outcome'; From='$asm = Read-PnAssembleState -Config $Config'; To='$asm = $null'; Tests=$tView }
    @{ F=$PG; N='view: watch ignores the recorded outcome'; From='$idle = Get-PnIdleView -Status $Status -Now $Now'; To='$idle = $null'; Tests=$tView }
    @{ F=$AS; N='view: claimed reads as empty'; From='$kind = ''claimed''; $holders = $Matches[1]'; To='$kind = ''empty''; $holders = '''''; Tests=$tView }
    @{ F=$AS; N='view: a failing Assemble reads as idle'; From='if ($outcome -ne ''idle'') { $kind = ''failing'' }'; To='if ($false) { $kind = ''failing'' }'; Tests=$tView }
    @{ F=$AS; N='view: an active batch shows an old idle record'; From='if ($Status.BatchId) { return $null }'; To='if ($false) { return $null }'; Tests=$tView }

    @{ F=$BT; N='union: listing stops once a source has offered anything'; From="        `$before = `$candidates.Count"; To="        if (`$candidates.Count -gt 0) { break }`n        `$before = `$candidates.Count"; Tests=$tOvershoot }

    # -------- the claim tree is not an album, and a failed commit says why (§14s)
    # Found by RUNNING verify-fleet-gather against the two test-environment stacks, which
    # is the fifth entry in this codebase's ledger of defects that reading and unit tests
    # could not see. The first two mutations restore the exact prior state of each
    # enumeration path: a walk with no prune, which lists a slot another pipeline is
    # holding as a free album.
    @{ F=$AL; N='claim tree: the local walk lists claimed slots as albums'
       From="              Where-Object { -not `$_.Name.StartsWith('.pn-') })"
       To  ="              Where-Object { `$true })"; Tests=$tClaimTree }
    @{ F=$T;  N='claim tree: the WinSCP walk descends into it'
       From="                        if (`$dir -eq `$root -and `$f.Name.StartsWith('.pn-')) { continue }"
       To  ="                        if (`$false) { continue }"; Tests=$tClaimTree }
    # The reason, not just the verdict. Two mutations because two things have to hold: the
    # seam must CAPTURE the cause, and the caller must PRINT it -- and the run that found
    # this had the second half missing while the first would have been enough to satisfy a
    # test asserting only on the result object.
    @{ F=$LO; N='claim tree: a failed local commit captures no reason'
       From='                if ($why -and -not $res.Detail) { $res.Detail = "${slot}: $why" }'
       To  ='                if ($false) { $res.Detail = "${slot}: $why" }'; Tests=$tClaimTree }
    @{ F=$CF; N='claim tree: the commit shortfall is logged without the seam detail'
       From="        if (`$null -ne `$r -and `$done -lt @(`$grp.Group).Count -and -not [string]::IsNullOrWhiteSpace([string]`$r.Detail)) {"
       To  ="        if (`$false) {"; Tests=$tClaimTree }

    # ------------------------- Atomic.ps1: the state-file primitives (2026-09-22)
    # The most depended-on file in the module and it had nothing watching it. Each of
    # these models a defect the docstrings say was MEASURED, so a survivor here means the
    # measurement is no longer protected.
    #
    # TWO DELIBERATELY NOT ADDED, because they cannot be killed in one process and an
    # unkillable mutation is noise in the report rather than a gap:
    #   * `if (Initialize-PnNativeMove)` -> `if ($false)`, i.e. never try MoveFileEx and
    #     let File.Replace/File.Move do everything. Every single-process assertion still
    #     passes, because what MoveFileEx buys is GAPLESSNESS -- the destination name
    #     never ceasing to resolve -- and only a concurrent reader can observe that.
    #   * dropping `-bor [FileShare]::Delete` from Open-PnSharedText. Same reason: the
    #     share flag matters to the WRITER's replace, not to this read, so nothing in one
    #     process notices. StateFileTorn/Concurrency are where that lives.
    @{ F=$AT; N='atomic: the cached native-move verdict is re-probed instead of trusted'
       From='    if ($null -ne $script:PnNativeMoveReady) { return $script:PnNativeMoveReady }'
       To  ='    if ($false) { return $script:PnNativeMoveReady }'; Tests=$tAtomic }
    # The fallback File.Replace is the ONLY primitive that can replace a destination an
    # open reader is holding, which is precisely what Read-PnFileWithRetry's handle makes.
    @{ F=$AT; N='atomic: the replace fallback is skipped, so a held destination cannot be replaced'
       From='    if ([System.IO.File]::Exists($Destination)) {'
       To  ='    if ($false) {'; Tests=$tAtomic }
    @{ F=$AT; N='atomic: state files are written WITHOUT the BOM that every existing reader expects'
       From='(New-Object System.Text.UTF8Encoding($true)))'
       To  ='(New-Object System.Text.UTF8Encoding($false)))'; Tests=$tAtomic }
    # A temp file outside the destination's directory makes the replace a cross-volume
    # copy, which is not atomic -- the whole point of the function.
    @{ F=$AT; N='atomic: the temp file is staged outside the destination directory'
       From="    `$tmp = `"`$Path.tmp`""
       To  ="    `$tmp = [System.IO.Path]::Combine(`$env:TEMP, [System.IO.Path]::GetFileName(`$Path) + '.tmp')"; Tests=$tAtomic }
    @{ F=$AT; N='atomic: the write gives up after one attempt instead of retrying'
       From='    for ($i = 1; $i -le $Attempts; $i++) {
        try {
            Move-PnFileOverwrite -Source $tmp -Destination $Path'
       To  ='    for ($i = 1; $i -le 1; $i++) {
        try {
            Move-PnFileOverwrite -Source $tmp -Destination $Path'; Tests=$tAtomic }
    @{ F=$AT; N='atomic: a write that never succeeded returns quietly instead of throwing'
       From='                if (Test-Path -LiteralPath $tmp) {
                    Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue   # safety-allow: atomic-write temporary
                }
                throw'
       To  ='                if (Test-Path -LiteralPath $tmp) {
                    Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue   # safety-allow: atomic-write temporary
                }
                return'; Tests=$tAtomic }
    @{ F=$AT; N='atomic: the stale temp file is left behind when the write fails'
       From='                if (Test-Path -LiteralPath $tmp) {
                    Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue   # safety-allow: atomic-write temporary
                }'
       To  ='                if ($false) {
                    Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue   # safety-allow: atomic-write temporary
                }'; Tests=$tAtomic }
    @{ F=$AT; N='atomic: Write-PnFileAtomic no longer creates a missing directory'
       From='    if ($dir -and -not (Test-Path -LiteralPath $dir)) {'
       To  ='    if ($false) {'; Tests=$tAtomic }
    @{ F=$AT; N='atomic: the reader keeps the byte-order mark in the returned text'
       From='        $sr = New-Object System.IO.StreamReader($fs, [System.Text.Encoding]::UTF8, $true)'
       To  ='        $sr = New-Object System.IO.StreamReader($fs, [System.Text.Encoding]::UTF8, $false)'; Tests=$tAtomic }
    # THE 48-IN-4950 DEFECT: a file mid-replace fails to open with a not-found, so one
    # such answer must never be believed.
    @{ F=$AT; N='atomic: ONE not-found probe is believed, so a file mid-replace reads as absent'
       From='        if ($missing -ge $MissingProbes) { return $null }'
       To  ='        if ($missing -ge 1) { return $null }'; Tests=$tAtomic }
    # THE CONTRACT'S WHOLE POINT. $null means "no batch is running" to Get-PnActiveManifest,
    # so a present-but-unreadable file answering $null has the watcher assemble a second
    # batch over a live one.
    @{ F=$AT; N='atomic: an unreadable file returns null instead of throwing'
       From='                if ($i -eq $Attempts) { throw }'
       To  ='                if ($i -eq $Attempts) { return $null }'; Tests=$tAtomic }
    @{ F=$AT; N='atomic: the missing counter is not reset, so non-consecutive misses conclude absence'
       From='                $missing = 0
                if ($i -eq $Attempts) { throw }'
       To  ='                if ($i -eq $Attempts) { throw }'; Tests=$tAtomic }
    # Unwrapping is what makes the hand classification immune to the Pester-composition
    # artefact that made a typed catch match the wrong exception.
    @{ F=$AT; N='atomic: the exception is classified without unwrapping MethodInvocationException'
       From='            while ($e -is [System.Management.Automation.MethodInvocationException] -and $e.InnerException) {
                $e = $e.InnerException
            }'
       To  ='            $e = $e'; Tests=$tAtomic }

    # ---------------------------- PnUi.ps1: the click scale (2026-10-08, 2.52.1)
    # The 10-08 defect: PN's window said 144 DPI on a 96 DPI console and both clicks missed.
    @{ F=$PUI; N='clicks: the scale ignores the monitor and takes the window DPI'
       From='    if ($MonitorDpi -gt 0) { return ($MonitorDpi / 96.0) }'
       To  ='    if ($false) { return ($MonitorDpi / 96.0) }'; Tests=$tClickScale }
    @{ F=$PUI; N='clicks: an unreadable DPI scales by 0 instead of 1'
       From='    return 1.0'
       To  ='    return 0.0'; Tests=$tClickScale }

    # ------------------- the mass-quarantine stop: retried albums (2026-10-14, 2.52.2)
    # The 10-13 defect: 5 retried + 6 new short albums read as an outage, every restart.
    @{ F=$Q; N='mass stop: retried albums count toward the limit again'
       From='    if (($Count - $Retried) -gt (Get-PnMaxBatchQuarantines -Config $Config)) { return $true }'
       To  ='    if ($Count -gt (Get-PnMaxBatchQuarantines -Config $Config)) { return $true }'; Tests=$tBatchFail }
    @{ F=$Q; N='mass stop: a whole batch failing no longer stops'
       From='    return ($fresh -gt $script:PnWholeBatchFloor -and ($Count - $Retried) -ge $fresh)'
       To  ='    return $false'; Tests=$tBatchFail }
    @{ F=$P; N='mass stop: Collect never counts its retried albums'
       From='            if ($albSrc -eq $script:PnRetrySource) { $shortRetried++ }'
       To  ='            '; Tests=$tBatchFail }

    # ------------- the mass-quarantine stop: a batch of only retries (2026-10-16, 2.53.1)
    # The 10-16 defect: both pipelines' retry-only batches read as "a whole batch" all night.
    @{ F=$Q; N='mass stop: the whole-batch rule counts retried albums again'
       From='    $fresh = $Total - $RetriedTotal'
       To  ='    $fresh = $Total'; Tests=$tBatchFail }
    @{ F=$P; N='mass stop: Collect never counts the retried albums it judged'
       From='        if ($albSrc -eq $script:PnRetrySource) { $judgedRetried++ }'
       To  ='        '; Tests=$tBatchFail }
    @{ F=$Q; N='mass stop: a whole-batch stop quotes MaxBatchQuarantines again'
       From='    } elseif (($Count - $Retried) -gt $max) {'
       To  ='    } elseif ($true) {'; Tests=$tBatchFail }

    # ---------------------------- PnWorker.ps1: the Platinum Notes boundary (2026-09-22)
    # §11e ranks this second for "where the next defect is": the most timing-dependent
    # code in the system, and it had 63 tests across four files with NO mutations.
    #
    # NOT MUTATED, on purpose: the click GEOMETRY constants (146.7 / 195.0 / 137.3 DIP).
    # Invoke-PnAddFolder and Invoke-PnStartButton call [PnUi]::ClickAt directly, so a test
    # that reached them would move the real mouse on the real desktop. diagnose-clicks.ps1
    # is the instrument for those, and it is read-only by design.
    @{ F=$PWK; N='worker: the output signature ignores file SIZE, so a growing file reads as stable'
       From='        $signature = (($files | Sort-Object Name | ForEach-Object { "$($_.Name):$($_.Length)" }) -join ''|'')'
       To  ='        $signature = (($files | Sort-Object Name | ForEach-Object { "$($_.Name)" }) -join ''|'')'; Tests=$tWorkerWait }
    @{ F=$PWK; N='worker: the settle window is skipped, so Ship runs against a half-written track'
       From='            if ($null -ne $stableSince -and ($now - $stableSince).TotalSeconds -ge $SettleSeconds) {'
       To  ='            if ($true) {'; Tests=$tWorkerWait }
    @{ F=$PWK; N='worker: progress never resets the stall clock'
       From='            $lastProgress  = $now'
       To  ='            $lastProgress  = $lastProgress'; Tests=$tWorkerWait }
    # THE CEILING FIRES IMMEDIATELY, rather than never. `-ge 0` and not `if ($false)`, and
    # the difference cost 32 minutes of spinning CPU on 2026-09-22.
    #
    # A MUTATION CAN HANG THE HARNESS, and this is the one place in the module where that
    # is easy. Wait-PnOutput's loop has exactly ONE guaranteed exit for the
    # progressing-but-not-yet-complete case -- the ceiling -- and its tests inject
    # -GetNow, so there are no real sleeps to slow a runaway down. Disabling the ceiling
    # therefore does not produce a SURVIVOR, it produces an infinite loop that burns a
    # core until somebody notices and has to be recovered with
    # `git checkout -- tools/pn-pipeline`. Firing it early is the faithful defect anyway:
    # PnBatchCeilingHours read as 0 aborts every batch on its first poll.
    #
    # When adding a mutation to a bounded wait, ask which exit it removes.
    @{ F=$PWK; N='worker: the absolute ceiling fires on the first poll, aborting every batch'
       From='        if (($now - $start).TotalMinutes -ge $CeilingMinutes) {'
       To  ='        if (($now - $start).TotalMinutes -ge 0) {'; Tests=$tWorkerWait }
    # The first poll is deliberately UNGUARDED so a structurally broken heartbeat closure
    # fails loudly at startup instead of silently never beating for the whole batch.
    @{ F=$PWK; N='worker: the first poll is swallowed like the rest, hiding a broken heartbeat'
       From='            if ($polls -eq 1) { & $OnPoll }'
       To  ='            if ($false) { & $OnPoll }'; Tests=$tWorkerWait }
    @{ F=$PWK; N='worker: a file still open for writing reads as ready'
       From='                                     [System.IO.FileAccess]::Read, [System.IO.FileShare]::None)'
       To  ='                                     [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)'; Tests=$tWorkerWait }
    @{ F=$PWK; N='worker: START is never re-clicked after the first attempt produced nothing'
       From='        if ($attempt -eq 1 -and $null -ne $Retry) { & $Retry }'
       To  ='        if ($false) { & $Retry }'; Tests=$tWorkerWait }
    @{ F=$PWK; N='worker: output already present before the click counts as having started'
       From='    $baseline = [int](& $CountOutputs)'
       To  ='    $baseline = 0'; Tests=$tWorkerWait }
    @{ F=$PWK; N='worker: a wedged Platinum Notes reads as healthy and vice versa'
       From='    if ($proc.MainWindowHandle -ne [IntPtr]::Zero) {'
       To  ='    if ($proc.MainWindowHandle -eq [IntPtr]::Zero) {'; Tests=$tWorkerApp }
    # Without the grace period an operator launching PN by hand while the watcher enters
    # its process phase has it killed a second later.
    @{ F=$PWK; N='worker: a process too young to judge is judged anyway'
       From='        if (($Now - $proc.StartTime).TotalSeconds -lt $MinAgeSeconds) {'
       To  ='        if ($false) {'; Tests=$tWorkerApp }
    @{ F=$PWK; N='worker: output activity ignores its window, so a batch that died hours ago still vetoes'
       From='        if ($f.LastWriteTime -gt $cutoff) { return $true }'
       To  ='        if ($true) { return $true }'; Tests=$tWorkerApp }
    # THE SAFETY CONSTRAINT of the whole recovery design: fresh output that Platinum Notes
    # wrote itself vetoes the kill, because a missing main window is evidence and not proof
    # and the cost of being wrong is destroying a batch of in-flight mastering.
    @{ F=$PWK; N='worker: Platinum Notes is killed without the fresh-output veto'
       From='    if (Test-PnOutputActivity -Config $Config -WithinSeconds $window -Now $Now) {'
       To  ='    if ($false) {'; Tests=$tWorkerApp }
    @{ F=$PWK; N='worker: a starting Platinum Notes is restarted instead of left alone'
       From="        'starting' { return [PSCustomObject]@{ Action = 'none'; State = 'starting'"
       To  ="        'starting' { return [PSCustomObject]@{ Action = 'restart'; State = 'starting'"; Tests=$tWorkerApp }

    # -------------------------------- Fleet.ps1: the registry and fan-out (2026-09-22)
    # §11e ranks this third, and memory records a defect in EVERY fleet phase. 83 tests
    # were already written across four files; these are what say whether they watch.
    @{ F=$FL; N='fleet: the cache parse is re-wrapped inline, which breaks at TWO workers'
       From='                $parsed  = ConvertFrom-Json -InputObject $raw
                $workers = @($parsed)'
       To  ='                $workers = @(ConvertFrom-Json -InputObject $raw)'; Tests=$tFleet }
    @{ F=$FL; N='fleet: a cache-fallback tick claims Ok, so departed hosts are acted on from stale facts'
       From='        return (New-PnFleetResult -Config $Config -Workers $workers `
                                  -Ok $false -FromCache $true -FailureReason $err)'
       To  ='        return (New-PnFleetResult -Config $Config -Workers $workers `
                                  -Ok $true -FromCache $true -FailureReason $err)'; Tests=$tFleet }
    @{ F=$FL; N='fleet: an empty fleet no longer round-trips through the cache'
       From="    `$json = '[]'"
       To  ="    `$json = `$null"; Tests=$tFleet }
    @{ F=$FL; N='fleet: departed_at is ignored, so a departed stack still reads as present'
       From='        if ([string]::IsNullOrWhiteSpace([string]$w.departed_at)) {'
       To  ='        if ($true) {'; Tests=$tFleet }
    # `enabled` is NEVER a gather filter: a disabled, paused or disk-gated stack still
    # holds completed albums only PN can move.
    @{ F=$FL; N='fleet: disabled becomes a gather filter, abandoning a paused stack''s albums'
       From='        if (-not [bool][int]$w.enabled) { [void]$disabled.Add($name) }'
       To  ='        if (-not [bool][int]$w.enabled) { [void]$disabled.Add($name); continue }'; Tests=$tFleet }
    # BOTH base_url GUARDS AT ONCE, and that is the point. Mutating either alone SURVIVED
    # on 2026-09-22 because they are individually redundant for an EMPTY base_url: disable
    # the `$baseUrl` check and the derived-`$sshHost` check still catches '', and disable
    # the `$sshHost` check and the `$baseUrl` check still catches it. Each being redundant
    # is a VIRTUE on the path that decides where PN opens an SSH session, and a single-line
    # mutation of a redundant guard can never be killed -- the same lesson as the -Since
    # window in §14j. So this models the real defect SHAPE: no base_url validation at all,
    # which builds a source with an empty SshHost.
    #
    # The `$sshHost` guard keeps its OWN mutation below, because a non-empty unparseable
    # base_url ('not a url' -> Host '') reaches it alone.
    @{ F=$FL; N='fleet: base_url is not validated at all, so a source is built with no host'
       From='        if ([string]::IsNullOrWhiteSpace($baseUrl)) { continue }

        $sshHost = $null
        try { $sshHost = ([uri]$baseUrl).Host } catch { $sshHost = $null }
        if ([string]::IsNullOrWhiteSpace($sshHost)) {'
       To  ='        if ($false) { continue }

        $sshHost = $null
        try { $sshHost = ([uri]$baseUrl).Host } catch { $sshHost = $null }
        if ($false) {'; Tests=$tFleet }
    # NO HOST KEY, NO GATHER: connecting unpinned defeats the fingerprint check that stops
    # the gather being redirected to a machine of someone else's choosing.
    @{ F=$FL; N='fleet: a stack with no declared host key is gathered from anyway'
       From='        $hostKey = [string]$w.host_key
        if ([string]::IsNullOrWhiteSpace($hostKey)) {'
       To  ='        $hostKey = [string]$w.host_key
        if ($false) {'; Tests=$tFleet }
    # AMBIGUOUS SINCE THE OVERFLOW BOXES (2026-09-26): New-PnFleetResult builds stacks and
    # boxes in two loops with the same three lines, so these anchors matched twice and never
    # ran. Re-anchored 2026-10-16 on the stack loop, each with an overflow-box twin.
    @{ F=$FL; N='fleet: AcceptAnySshHostKey is inherited, which makes every rebuild throw'
       From='            AcceptAnySshHostKey   = $false
            # A download stack.'
       To  ='            AcceptAnySshHostKey   = $true
            # A download stack.'; Tests=$tFleet }
    @{ F=$FL; N='fleet: an overflow box accepts any host key'
       From='            AcceptAnySshHostKey   = $false
            CompletedPath         = $ovPath'
       To  ='            AcceptAnySshHostKey   = $true
            CompletedPath         = $ovPath'; Tests=$tFleet }
    @{ F=$FL; N='fleet: a source with no CompletedPath enumerates whatever the transfer defaults to'
       From="        if ([string]::IsNullOrWhiteSpace([string]`$source['CompletedPath'])) {"
       To  ="        if (`$false) {"; Tests=$tFleet }
    @{ F=$FL; N='fleet: a worker_name that cannot be a directory name is used regardless'
       From='        # being drained.
        $problem = Get-PnSourceNameProblem -Name $name -Seen $seen
        if (-not [string]::IsNullOrWhiteSpace($problem)) {'
       To  ='        # being drained.
        $problem = Get-PnSourceNameProblem -Name $name -Seen $seen
        if ($false) {'; Tests=$tFleet }
    @{ F=$FL; N='fleet: an overflow box name that collides is used regardless'
       From='        $name = Get-PnOverflowSourceName -Key $key
        $problem = Get-PnSourceNameProblem -Name $name -Seen $seen
        if (-not [string]::IsNullOrWhiteSpace($problem)) {'
       To  ='        $name = Get-PnOverflowSourceName -Key $key
        $problem = Get-PnSourceNameProblem -Name $name -Seen $seen
        if ($false) {'; Tests=$tFleet }
    @{ F=$FL; N='fleet: the seen set is never updated, so two rows of one name both produce sources'
       From='        $seen[$name.ToLowerInvariant()] = $true
        [void]$sources.Add($source)
    }

    # OVERFLOW STORAGE BOXES'
       To  ='        $null = $name
        [void]$sources.Add($source)
    }

    # OVERFLOW STORAGE BOXES'; Tests=$tFleet }
    # NO TWIN for the overflow loop's own `$seen` update: it is the last writer and nothing
    # reads $seen after it -- boxes are already deduplicated by key -- so the mutation is
    # equivalent and no test could ever kill it.
    @{ F=$FL; N='fleet: an unparseable base_url yields a source with no host'
       From='        if ([string]::IsNullOrWhiteSpace($sshHost)) {'
       To  ='        if ($false) {'; Tests=$tFleet }

    # ------ PnWorker.ps1: Platinum Notes will not take a path twice (2026-09-23)
    # The defect these watch destroyed two healthy albums and then spent 1 h 46 min on a
    # handover ladder, across four measured real batches. See tests\PnQueueReset.Tests.ps1.
    @{ F=$PWK; N='queue: the handover does not reset a queue that already holds these paths'
       From='                Reset-PnApplicationQueue -Config $this.Config | Out-Null'
       To  ='                $null = $this.Config'; Tests=$tQueue }
    @{ F=$PWK; N='queue: the reset kills a Platinum Notes that is still writing output'
       From='    if (Test-PnOutputActivity -Config $Config -WithinSeconds $window -Now (Get-Date)) {'
       To  ='    if ($false) {'; Tests=$tQueue }
    @{ F=$PWK; N='queue: PnRestartEachBatch = $false is ignored'
       From="    if (`$Config.ContainsKey('PnRestartEachBatch') -and -not [bool]`$Config['PnRestartEachBatch']) {"
       To  ='    if ($false) {'; Tests=$tQueue }
    @{ F=$PWK; N='queue: a kill that fails takes the whole batch down with it'
       From='            Write-PnLog -Config $Config -Level ''WARN'' -Event ''process'' -Message (
                "could not restart Platinum Notes (pid $($p.Id)): $($_.Exception.Message). " +
                "This handover may enqueue nothing if its queue already holds these paths.")
            continue'
       To  ='            throw'; Tests=$tQueue }

    # --------------------- PnErrors.ps1: where PN really writes its log (2026-09-23)
    # ANSWERED by the first live drive: %LOCALAPPDATA%\Mixed In Key\PlatinumNotes\10.0\.
    # `PlatinumNotes` has no space and there is a version directory, so the path can only
    # be found by enumerating -- and the version is not the file version, so the newest
    # write is the only thing that identifies the live one after an upgrade.
    @{ F=$PE; N='error log: the version directory under the product folder is not searched'
       From='-File -Recurse -ErrorAction SilentlyContinue |'
       To  ='-File -ErrorAction SilentlyContinue |'; Tests=$tErrLog }
    @{ F=$PE; N='error log: an upgraded box reads the abandoned version directory'
       From='Sort-Object LastWriteTimeUtc -Descending)) {'
       To  ='Sort-Object LastWriteTimeUtc)) {'; Tests=$tErrLog }

    # ------------------------------- drive-pn-live.ps1: the fixture copy (2026-09-23)
    # MODELLED ON THE DEFECT'S OWN SHAPE. The original copied through
    # `Copy-Item -LiteralPath "<dir>\*"`, which under Windows PowerShell 5.1 copies
    # nothing and raises nothing -- so the loop ran, the report printed source-derived
    # numbers, and the fixture stayed empty. Emptying the enumeration reproduces exactly
    # that: every statement still executes, nothing lands, and only an assertion that
    # looks at the DESTINATION can tell. That is what the new tests do.
    @{ F=$DL; N='drive: the fixture copy moves no files and still reports success'
       From='    $srcFiles = @(Get-ChildItem -LiteralPath $a.Dir -File)'
       To  ='    $srcFiles = @()'; Tests=$tDriveLive }

    # ------------------------------------------------- the safety gate (2.53.0)
    @{ F=$SF; N='gate: a repeated stop alerts on every restart'; From='        if (($nowUtc - $last).TotalMinutes -lt $script:PnSafetyReminderMinutes) {'; To='        if ($false) {'; Tests=$tSafety }
    @{ F=$SF; N='gate: a wrapped safety error keeps the wrapper''s text'; From='    for ($i = $chain.Count - 1; $i -ge 0; $i--) {'; To='    for ($i = 0; $i -lt $chain.Count; $i++) {'; Tests=$tSafety }
    @{ F=$SF; N='gate: the brake releases at the floor, not floor + 5'; From='    $brakeOn = if ($braking) { -not $b.Released } else { $b.Below }'; To='    $brakeOn = $b.Below'; Tests=$tBrake }
    @{ F=$SF; N='gate: the staging trees are never checked'; From='    $o = Get-PnOwnershipStop -Config $Config -Manifest $Manifest'; To='    $o = $null'; Tests=$tOwn }
    @{ F=$SP; N='gate: a PN-SAFETY throw is counted as a fault'; From='            if ($null -ne $safety) {'; To='            if ($false) {'; Tests=$tSafety }
    @{ F=$SP; N='gate: no check before a phase'; From='            $gate = Invoke-PnSafetyCheck -Config $Config -Manifest $Manifest'; To='            $gate = $null'; Tests=$tBrake }
    @{ F=$SP; N='gate: a held Assemble does not stop the watcher'; From='                    if ($a.Outcome -eq ''safety'') {'; To='                    if ($false) {'; Tests=$tSafety }
    @{ F=$P;  N='gate: Assemble releases claims before the check'; From='    $gate = Invoke-PnSafetyCheck -Config $Config -Manifest $null'; To='    $gate = $null'; Tests=$tOwn }
    @{ F=$BR; N='brake: never below the floor'; From='        if ($free -lt $floor)   { $st.Below = $true }'; To='        if ($false)   { $st.Below = $true }'; Tests=$tBrake }
    @{ F=$BR; N='brake: a copy too big for the disk is started'; From='    if ($Bytes -gt ($free - $st.FloorBytes)) {'; To='    if ($false) {'; Tests=$tBrake }
    @{ F=$OW; N='rule 2: every staged file reads as owned'; From='            if ($owned.ContainsKey("$($tree.Tag)|$($rel.ToLowerInvariant())")) { continue }'; To='            continue'; Tests=$tOwn }
    @{ F=$OW; N='rule 2: a tree that cannot be listed reads as clean'; From='        if (@($listErr).Count -gt 0 -and -not $err) {'; To='        if ($false) {'; Tests=$tOwn }
    @{ F=$OW; N='rule 2: a lost manifest is not named'; From='        if ($null -eq $markerManifest) {'; To='        if ($false) {'; Tests=$tOwn }
    @{ F=$AD; N='rule 1: Shipped deletes an album that has not shipped'; From='            if ([string]$Album.Status -ne ''shipped'') {'; To='            if ($false) {'; Tests=$tDelete }
    @{ F=$AD; N='rule 1: Duplicate deletes a copy the kept one lacks'; From='            if ($gap.Count -gt 0) {'; To='            if ($false) {'; Tests=$tDelete }
    @{ F=$AD; N='rule 1: SourceHolds deletes a committed album'; From='                if ([bool]$Album.Committed) {'; To='                if ($false) {'; Tests=$tDelete }
    @{ F=$AD; N='rule 1: a retry album''s only copy is deleted'; From='                    if ($null -eq $entry) {'; To='                    if ($false) {'; Tests=@($tDelete + $tHouse) }
    @{ F=$AD; N='rule 1: SuspectOutput deletes the only mastered copy'; From='            if ($have -ge [int]$Album.TrackCount) { return '''' }'; To='            if ($true) { return '''' }'; Tests=$tDelete }
    @{ F=$AD; N='rule 1: SuspectOutput trusts a short failed\ copy'; From='            if ($kept -lt [int]$Album.TrackCount) {'; To='            if ($false) {'; Tests=$tDelete }
    @{ F=$AD; N='rule 1: deletes without its record'; From='    catch { return [PSCustomObject]@{ Removed = $false; Error = ''log'' } }'; To='    catch { }'; Tests=$tDelete }
    @{ F=$P;  N='housekeep: a pending album is deleted with the rest'; From='    if ($pending.Count -gt 0) {'; To='    if ($false) {'; Tests=$tHouse }
    @{ F=$BT; N='marker: written at Assemble'; From='    if ($phase -eq ''assembled'' -and -not [bool]$Manifest.Staged) { return }'; To='    $null = $phase'; Tests=$tMarker }
    @{ F=$BT; N='marker: another batch''s marker is overwritten'; From='    if ($null -ne $existing -and $existing -ne [string]$Manifest.BatchId) { return }'; To='    $null = $existing'; Tests=$tMarker }
    @{ F=$I;  N='adopt: overwrites an existing manifest'; From='            if (Test-Path -LiteralPath (Get-PnManifestPath -Config $Config -BatchId $id)) {'; To='            if ($false) {'; Tests=$tMarker }
    @{ F=$PWK; N='rule 4: an owned inbox file''s output reads as a stray'; From='                elseif (-not $allowed.Contains($key)) { [void]$stray.Add($rel) }'; To='                else { [void]$stray.Add($rel) }'; Tests=$tExpected }
    @{ F=$PWK; N='rule 4: outputs nobody handed over are counted'; From='            if ($stray.Count -gt 0) {'; To='            if ($false) {'; Tests=$tExpected }
    @{ F=$P;  N='rule 4: Process ignores unexpected outputs'; From='    if ($result.PSObject.Properties[''Unexpected''] -and @($result.Unexpected).Count -gt 0) {'; To='    if ($false) {'; Tests=$tExpected }
    @{ F=$PWK; N='brake: the pause spends the ceiling'; From='                    $start        = $start + ($resumed - $pausedSince)'; To='                    $null = $resumed'; Tests=$tPause }
    @{ F=$PWK; N='brake: no second click before closing PN'; From='    foreach ($pauseClick in 1..2) {'; To='    foreach ($pauseClick in 1..1) {'; Tests=$tPause }
    @{ F=$PWK; N='brake: a restart while paused starts paused anyway'; From='    $paused        = [bool]$StartPaused'; To='    $paused        = $false'; Tests=$tPause }
    @{ F=$PWK; N='brake: a restart while paused restarts PN'; From='                if ((Get-PnApplicationState).State -ne ''absent'') {'; To='                if ($false) {'; Tests=$tPause }
    @{ F=$P;  N='brake: Collect charges short albums'; From='    if ($brakeFired -and $short -gt 0) {'; To='    if ($false) {'; Tests=$tCollect }
    @{ F=$P;  N='brake: the automatic redo repeats for ever'; From='        if ([string]::IsNullOrWhiteSpace([string]$Manifest.BrakeRedoneUtc)) {'; To='        if ($true) {'; Tests=$tCollect }
    @{ F=$PE; N='brake: PN''s disk-full events are not read'; From='        if ($t -match ''0x80070070|not enough space on the disk'') {'; To='        if ($false) {'; Tests=$tCollect }
    @{ F=$C;  N='upgrade: Root inside the code folder is allowed'; From='    if ($r.Equals($c, [StringComparison]::OrdinalIgnoreCase) -or $r.StartsWith($c + ''\'', [StringComparison]::OrdinalIgnoreCase)) {'; To='    if ($false) {'; Tests=$tGuard }
    @{ F=$SV; N='status: a safety stop is not shown'; From='    if ($Status.PSObject.Properties[''SafetyKey''] -and -not [string]::IsNullOrWhiteSpace([string]$Status.SafetyKey)) {'; To='    if ($false) {'; Tests=$tVerdict }
)

if ($Only) {
    $mutations = @($mutations | Where-Object { $_.N -match $Only })
    if ($mutations.Count -eq 0) { throw "-Only '$Only' matches no mutation name." }
}

# A mutation's text in the file's own line endings: a working tree holds both (see .DESCRIPTION).
function ConvertTo-PnMutationText {
    param([string]$Text, [string]$FileText)
    $nl = "`n"
    if ($FileText.Contains("`r`n")) { $nl = "`r`n" }
    return (($Text -replace "`r`n", "`n")).Replace("`n", $nl)
}

if ($CheckAnchors) {
    $off = 0
    foreach ($m in $mutations) {
        $from = ConvertTo-PnMutationText -Text $m.From -FileText $orig[$m.F].Text
        $hits = [regex]::Matches($orig[$m.F].Text, [regex]::Escape($from)).Count
        if ($hits -ne 1) {
            $off++
            Write-Host ("  {0} match(es)  {1}  [{2}]" -f $hits, $m.N, [System.IO.Path]::GetFileName($m.F)) -ForegroundColor Yellow
        }
    }
    if ($off -eq 0) { Write-Host "all $($mutations.Count) anchors match exactly once" -ForegroundColor Green }
    else { Write-Host "$off of $($mutations.Count) anchors do not match exactly once" -ForegroundColor Yellow }
    return
}

$killed = @{}
$rows   = @()
# A LINE PER MUTATION, as it starts. Write-Progress alone never reaches a redirected or
# captured output, so a full run (389 mutations, over two hours) printed nothing until its
# report and a hung test looked exactly like a slow one. The line names the mutation now
# running: if the newest line is far older than its neighbours' spacing, that one is stuck.
# The ETA takes the SLOWER of the whole-run and last-20 rates, because the rate falls as
# the run goes on and an ETA from the cumulative average reads early all the way through.
$runStart = Get-Date
$recent   = New-Object System.Collections.Generic.Queue[datetime]
try {
    $i = 0
    foreach ($m in $mutations) {
        $i++
        Write-Progress -Activity 'Mutation testing' -Status $m.N -PercentComplete (100 * $i / $mutations.Count)
        $now  = Get-Date
        $done = $i - 1
        $eta  = '?'
        if ($done -gt 0) {
            $per = ($now - $runStart).TotalSeconds / $done
            if ($recent.Count -gt 1) {
                $win = ($now - $recent.Peek()).TotalSeconds / $recent.Count
                if ($win -gt $per) { $per = $win }
            }
            $eta = $now.AddSeconds($per * ($mutations.Count - $done)).ToString('HH:mm')
        }
        $recent.Enqueue($now)
        if ($recent.Count -gt 20) { $null = $recent.Dequeue() }
        $el = $now - $runStart
        Write-Host ("[{0,3}/{1}] {2}  elapsed {3}h{4:00}m  eta {5}  {6}  [{7}]" -f $i, $mutations.Count, $now.ToString('HH:mm:ss'), [int][math]::Floor($el.TotalHours), $el.Minutes, $eta, $m.N, [System.IO.Path]::GetFileName($m.F))
        $f    = $m.F
        $from = ConvertTo-PnMutationText -Text $m.From -FileText $orig[$f].Text
        $to   = ConvertTo-PnMutationText -Text $m.To   -FileText $orig[$f].Text

        if (-not $orig[$f].Text.Contains($from)) {
            # Not a passing grade. The mutation never ran, so it proves nothing -- and it
            # is indistinguishable from a survivor unless it is reported separately.
            $rows += [PSCustomObject]@{ Mutation = $m.N; Result = '!! DID NOT APPLY !!' }
            continue
        }

        # AMBIGUOUS IS NOT APPLIED EITHER. String.Replace changes EVERY occurrence, so an
        # anchor that matches twice mutates two places, and its kill may belong to the other.
        $hits = [regex]::Matches($orig[$f].Text, [regex]::Escape($from)).Count
        if ($hits -gt 1) {
            $rows += [PSCustomObject]@{ Mutation = $m.N; Result = "!! AMBIGUOUS: $hits matches !!" }
            continue
        }

        [System.IO.File]::WriteAllText($f, $orig[$f].Text.Replace($from, $to), (New-Object System.Text.UTF8Encoding($false)))
        try {
            $mutTests = $tests
            if ($m.ContainsKey('Tests')) { $mutTests = @($m.Tests) }
            $r = Invoke-Pester -Path $mutTests -PassThru -Output None -ErrorAction SilentlyContinue
            # ExpandedName, NOT a split of ExpandedPath on '.'. Pester joins Describe and
            # It with a dot, but an It name may CONTAIN one -- "reads a missing key as 1.0
            # and says nothing" truncates to "0 and says nothing" -- and a mangled name
            # never matches the full list below, so a test that was killed is reported as
            # unkillable. Three of this suite's names have a dot in them.
            $fails = @($r.Failed | ForEach-Object { $_.ExpandedName })
            foreach ($t in $fails) { $killed[$t] = $true }
            $rows += [PSCustomObject]@{ Mutation = $m.N; Result = $(if ($fails.Count) { "killed $($fails.Count)" } else { '!! SURVIVED !!' }) }
        }
        finally { [System.IO.File]::WriteAllBytes($f, $orig[$f].Bytes) }
    }
}
finally {
    foreach ($k in @($orig.Keys)) { [System.IO.File]::WriteAllBytes($k, $orig[$k].Bytes) }
    Write-Progress -Activity 'Mutation testing' -Completed
    $el = (Get-Date) - $runStart
    Write-Host ("mutations finished: {0} in {1}h{2:00}m" -f $rows.Count, [int][math]::Floor($el.TotalHours), $el.Minutes)
}

$all   = @()
$never = @()
if (-not $Only) {
    $all   = @((Invoke-Pester -Path $tests -PassThru -Output None).Tests | ForEach-Object { $_.ExpandedName })
    $never = @($all | Where-Object { -not $killed.ContainsKey($_) })
}
$bad   = @($rows | Where-Object { $_.Result -notlike 'killed*' })

Write-Host ''
Write-Host '== mutations that killed nothing (a behaviour under no observation) =='
if ($bad.Count -eq 0) { Write-Host '  (none)' }
else { $bad | ForEach-Object { Write-Host ("  - {0}  [{1}]" -f $_.Mutation, $_.Result) } }

Write-Host ''
if ($Only) {
    Write-Host ("== {0} test(s) killed by at least one mutation; the unkillable-tests report is skipped under -Only ==" -f $killed.Count)
}
else {
    # TWO POPULATIONS, SO SAY WHICH. $all is discovered from $tests alone; $killed
    # accumulates across EVERY mutation, including the dozen per-mutation suites ($tShell,
    # $tRemote, $tBudget, $tParity, $tNew ...) that deliberately do not join $tests. Printed
    # as one ratio these read as "286 of 99", which is impossible and makes a reader
    # distrust the tool. The unkillable report below is scoped to $all and is unaffected.
    $inAll = @($all | Where-Object { $killed.ContainsKey($_) }).Count
    Write-Host ("== tests in `$tests: {0}, of which killed by at least one mutation: {1} ==" -f $all.Count, $inAll)
    Write-Host ("== distinct tests killed across ALL suites, including the per-mutation ones: {0} ==" -f $killed.Count)
    Write-Host '== tests no mutation could kill (an assertion under no pressure) =='
    if ($never.Count -eq 0) { Write-Host '  (none)' }
    else { $never | ForEach-Object { Write-Host "  - $_" } }
}

# Anything the mutated code left behind. Reported, never deleted: this cannot tell an
# artefact of a broken push from a file the operator created while it was running, and
# guessing wrong here destroys work. The paths are enough to clean up by hand.
$after   = @(& git -C $mod status --porcelain -- $mod 2>$null)
$strayed = @(Compare-Object -ReferenceObject $before -DifferenceObject $after |
             Where-Object { $_.SideIndicator -eq '=>' } | ForEach-Object { $_.InputObject })

Write-Host ''
Write-Host '== files the mutated code left behind =='
if ($strayed.Count -eq 0) { Write-Host '  (none)' }
else {
    $strayed | ForEach-Object { Write-Host "  $_" -ForegroundColor Yellow }
    Write-Host '  Broken code RUNS during this. Check these before committing anything.'
}

Write-Host ''
if ($bad.Count -eq 0 -and $never.Count -eq 0 -and $strayed.Count -eq 0) {
    Write-Host 'CLEAN.' -ForegroundColor Green
}
else { Write-Host 'GAPS ABOVE.' -ForegroundColor Yellow }
