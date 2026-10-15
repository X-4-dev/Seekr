<#
    Platinum Notes' own temporary files, which it does not always delete.

    PN decodes each track to an uncompressed intermediate under
    %LOCALAPPDATA%\Temp\<n>\Platinum Notes\, and ProcessingJob.TidyUp deletes it when the
    job ends. It fails often: MEASURED from PlatinumNotesErrorLog.xml, 2026-03-24 to
    2026-08-27, 521 IOExceptions at ProcessingJob.DeleteFileWithTimeout -- "the process
    cannot access the file ... because it is being used by another process" -- leaving
    338 distinct files behind, 315 of them .wav, on the order of 15-25GB.

    WHY THE PIPELINE HAS TO CARE, rather than leaving it to PN or to Windows. The
    pipeline's batch size is gated by Test-PnDiskHeadroom, which measures FREE SPACE on
    the staging volumes (Get-PnFreeBytes -> $drive.Free), not the pipeline's own usage. PN's
    temp directory is on the same volume as the staging trees on the documented layout, so
    every leaked intermediate permanently shrinks every future batch -- and the symptom,
    "batches stop well short of BatchTargetTracks", reads in DEPLOY.md's troubleshooting
    table as free space, split volumes, or OutputSizeRatio. None of those names this cause,
    and OutputSizeRatio cannot model a leak that is not proportional to anything.

    Windows' own temp cleanup does not reliably reclaim these either: it is opt-in per
    machine, age-gated in days, and skips directories it does not own.

    NEVER TOUCHES A FILE THIS BATCH MIGHT STILL NEED. It sweeps only what was last
    written BEFORE the batch that just finished began, and only files matching PN's own
    intermediate naming.

    IT USED TO REFUSE OUTRIGHT WHILE ANY PLATINUM NOTES PROCESS WAS ALIVE, and that made
    it dead code. MEASURED 2026-09-23, first live drive: Housekeep is the only caller,
    and it runs while PN is alive -- the worker launches PN and leaves it running between
    batches, killing it only when it is wedged. So every call returned
    'Platinum Notes is running' and swept nothing, on every batch, for ever.

    The gate's stated reason -- "a file being written right now looks exactly like one
    abandoned an hour ago" -- is not true here, and that is why removing it is safe
    rather than merely convenient. A file PN is writing right now has a LastWriteTime at
    or after the batch start, so the -OlderThan window already excludes it, exactly and
    without a margin. A file PN holds open but has not written since before the batch
    began fails Remove-Item with a sharing violation and is counted Skipped, to be
    retried next batch. Those two guards were always the real ones; the process check
    added nothing to either.
#>

function Get-PnAppTempRoot {
    <#
        Every '<temp>\Platinum Notes' directory this account can see.

        The numbered parent (Temp\2\) is a Terminal Services per-session temp directory, so
        the path is not fixed and there can be more than one: the pipeline account may have
        run PN in several sessions over its life.

        PROBED, NEVER ENUMERATED, and that is not a micro-optimisation. The first version of
        this listed every child of %LOCALAPPDATA%\Temp looking for the name. MEASURED on a
        developer box 2026-09-22: that directory held 248,217 subdirectories and the listing
        took 345.8 SECONDS -- once per Housekeep, i.e. once per batch, to find one folder.
        A long-lived production box accumulates temp directories the same way.

        Session ids are small integers, so the candidate set is tiny and fixed: the base
        itself, plus 0..127. A hundred-odd Directory.Exists calls cost under a millisecond
        and are bounded whatever Temp has grown to.

        NOT 0..16, WHICH WAS TOO TIGHT TO BE SAFE. Session ids are not recycled promptly:
        a box that is RDP'd into and disconnected daily -- which is exactly how this
        pipeline is operated (see the reconnect task) -- climbs past 16 within weeks, and
        the moment it does this returns NOTHING and the sweep silently no-ops, which reads
        as "PN stopped leaking" and is the symptom this whole file exists to fix. The
        ceiling is a guess either way, so it is set where the cost of being wrong is still
        nil. `PnTempRoot` overrides the base for a deployment that puts it elsewhere.
    #>
    [CmdletBinding()]
    param([Parameter()][AllowEmptyString()][string]$TempRoot = '')

    $base = $TempRoot
    if ([string]::IsNullOrWhiteSpace($base)) {
        $base = [System.IO.Path]::Combine([string]$env:LOCALAPPDATA, 'Temp')
    }
    if ([string]::IsNullOrWhiteSpace($base) -or -not [System.IO.Directory]::Exists($base)) { return @() }

    $out = New-Object System.Collections.ArrayList
    $direct = [System.IO.Path]::Combine($base, 'Platinum Notes')
    if ([System.IO.Directory]::Exists($direct)) { [void]$out.Add($direct) }

    foreach ($n in 0..127) {
        $p = [System.IO.Path]::Combine($base, [string]$n, 'Platinum Notes')
        if ([System.IO.Directory]::Exists($p)) { [void]$out.Add($p) }
    }
    return @($out)
}

function Test-PnAppTempIntermediate {
    <#
        Does this file NAME look like one of Platinum Notes' own decode intermediates?

        THE GUARD THAT MAKES A DELETING SWEEP SAFE BY CONSTRUCTION, rather than safe
        because it happens to be pointed somewhere harmless. Found necessary while writing
        this: Housekeep resolves its roots from %LOCALAPPDATA% at run time, so the phase
        tests -- which pass a TestDrive config but no temp root -- were reaching the real
        user temp directory. Nothing was lost, because that directory was empty. "Was
        empty" is not a safety property.

        PN writes `<track name>_<index>_<8 hex>.wav`, e.g.
        `08 Fky Test_0_9a38990.wav` (taken from PlatinumNotesErrorLog.xml's own
        DeleteFileWithTimeout failures). Anything that does not match that shape is left
        alone however old it is and whoever put it there.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][AllowEmptyString()][string]$Name)
    return ($Name -match '_\d+_[0-9a-fA-F]{6,10}\.wav$')
}

function Invoke-PnAppTempSweep {
    <#
        Deletes PN's abandoned intermediates. Returns what it found and what it freed.

        -OlderThan is the guard that makes this safe: only files last written before the
        batch began can possibly be leftovers of an earlier one. Passing $null sweeps
        nothing, which is the safe reading of "I do not know when this batch started".

        It does NOT refuse while Platinum Notes is running -- see the file header. That
        refusal was the whole feature's off switch, because running is the only state
        Housekeep ever calls this in.

        `Reason` is set on every path that declines to sweep and left empty when the
        sweep ran. Housekeep logs it. A no-op that says nothing is how this went
        unnoticed from the day it was written until the day someone watched a real batch.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter()][AllowNull()][Nullable[datetime]]$OlderThan = $null,
        # Injected so the tests can drive this without a real temp directory.
        [Parameter()][AllowNull()][scriptblock]$GetRoots = $null
    )

    $result = [PSCustomObject]@{ Swept = 0; Bytes = [long]0; Skipped = 0; Reason = '' }

    if ($Config.ContainsKey('PnTempSweep') -and -not [bool]$Config['PnTempSweep']) {
        $result.Reason = 'disabled by PnTempSweep'
        return $result
    }
    if ($null -eq $OlderThan) {
        $result.Reason = 'no batch start time, so nothing is provably stale'
        return $result
    }

    $roots = if ($GetRoots) { @(& $GetRoots) } else { @(Get-PnAppTempRoot -TempRoot ([string]$Config['PnTempRoot'])) }
    if (@($roots).Count -eq 0) {
        $result.Reason = 'no Platinum Notes temp directory found'
        return $result
    }

    foreach ($root in @($roots)) {
        foreach ($f in @(Get-ChildItem -LiteralPath $root -File -ErrorAction SilentlyContinue)) {
            # Shape first, age second: nothing that is not PN's own intermediate is ever a
            # candidate, however old. See Test-PnAppTempIntermediate.
            if (-not (Test-PnAppTempIntermediate -Name $f.Name)) { continue }
            if ($f.LastWriteTime -ge $OlderThan) { $result.Skipped++; continue }
            $len = [long]$f.Length
            try {
                Remove-Item -LiteralPath $f.FullName -Force -ErrorAction Stop   # safety-allow: Platinum Notes temp file
                $result.Swept++
                $result.Bytes += $len
            }
            catch { $result.Skipped++ }   # Still held: next batch tries again.
        }
    }
    return $result
}
