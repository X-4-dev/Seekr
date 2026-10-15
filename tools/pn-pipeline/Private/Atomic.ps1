<#
    Every state file this pipeline keeps is written by the watcher and read by somebody
    else -- `pn-control.ps1 status`, its `watch` loop, `pn-report.ps1`. On Windows that is
    not free. A plain `Set-Content` holds the destination open with FileShare.Read for the
    duration of the write, so a reader that opens inside that window is REFUSED outright:

        Get-Content : The process cannot access the file '...\manifest.json'
        because it is being used by another process.

    That error aborted `status` in production on 2026-08-25. Measured the same day, one
    writer and one reader looping over a single file: 863 of 8782 reads failed that way,
    and a further batch came back as complete-looking JSON with only part of the album
    list in it -- a torn read, which is worse, because nothing reports it.

    The pair of routines below is the fix, and it only works as a pair:

      Write-PnFileAtomic   writes a temp file and REPLACES the destination. The
                           destination is never open for writing, and a reader therefore
                           sees the whole old file or the whole new one.

      Read-PnFileWithRetry opens sharing Delete, so the read does not block that replace,
                           and retries the instant in which the swap itself makes the
                           path unopenable.

    Measured with both in place, one process saving a manifest in a loop and another
    reading it in a loop: ~9300 reads over five runs, 0 failed reads, 0 failed writes,
    0 torn reads. Every intermediate version of this file scored worse -- the numbers
    below are what each attempt cost, kept so nobody re-simplifies it back.

    Three traps are baked in here, all paid for in measurement:

      * Move-Item -Force is NOT an atomic replace. It deletes the destination and then
        renames, so it fails outright against an open reader AND exposes a window where
        the file does not exist -- the reader in the measurement above saw "Could not
        find file", and 469 of 2737 writes failed outright.

      * [System.IO.File]::Replace is not gapless EITHER, and this cost a second round of
        measurement. Its atomicity is about the CONTENT, not the NAME: with no backup
        file it deletes the destination and then renames the replacement over it, so a
        reader checking in that instant finds no file at all. Measured: 40 of 1030 reads
        came back $null -- which Get-PnManifest reports as "no such batch", the exact
        answer that would have the watcher start a second batch. MoveFileEx with
        MOVEFILE_REPLACE_EXISTING is the primitive that renames over the target without
        the name ever ceasing to resolve. .NET Framework 4.8 -- Windows PowerShell 5.1,
        which is what runs on the server -- has no File.Move overwrite overload, so it is
        reached by P/Invoke, compiled lazily so only the watcher ever pays for it.

      * [System.IO.File]::Replace($tmp, $path, $null) does not work from PowerShell
        either. PowerShell converts $null to an empty string for a [string] parameter and
        the call dies with "The path is not of a legal form" (5.1) or "The path is empty"
        (7.x). [NullString]::Value passes a real null and is the documented way to. It is
        still needed: Replace remains the fallback where Add-Type cannot compile.
#>

$script:PnNativeMoveReady = $null

function Initialize-PnNativeMove {
    <#
        Compiles the MoveFileEx binding once per process, on first write. Returns $false
        if it cannot -- a locked-down host with no compiler is a reason to fall back to
        File.Replace, not a reason to fail the write.
    #>
    [CmdletBinding()]
    param()

    if ($null -ne $script:PnNativeMoveReady) { return $script:PnNativeMoveReady }
    if ('PnNative.FileOps' -as [type]) { $script:PnNativeMoveReady = $true; return $true }

    try {
        Add-Type -Namespace 'PnNative' -Name 'FileOps' -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("kernel32.dll", CharSet = System.Runtime.InteropServices.CharSet.Unicode, SetLastError = true)]
[return: System.Runtime.InteropServices.MarshalAs(System.Runtime.InteropServices.UnmanagedType.Bool)]
public static extern bool MoveFileEx(string lpExistingFileName, string lpNewFileName, uint dwFlags);
'@
        $script:PnNativeMoveReady = $true
    }
    catch {
        $script:PnNativeMoveReady = $false
    }
    return $script:PnNativeMoveReady
}

function Move-PnFileOverwrite {
    <#
        Renames $Source onto $Destination, replacing it. Throws on failure.

        It takes two primitives because neither one covers both cases -- measured
        2026-08-25, replacing a file with a reader holding it open:

                                        MoveFileEx        File.Replace
            no handle on destination    OK, gapless       OK, name blinks
            reader sharing Delete       ACCESS_DENIED     OK
            reader not sharing Delete   ACCESS_DENIED     sharing violation

        MoveFileEx opens the destination for DELETE with no sharing of its own, so ANY
        open handle defeats it whatever that handle shares. It is still tried first,
        because in the ordinary case -- nobody reading at this instant -- it is the one
        that never lets the destination name stop resolving.

        Replace is the fallback for the case MoveFileEx cannot do at all. Its name blink
        does not affect the reader that caused the fallback -- that handle stays valid
        over the swap -- only another reader opening inside the same instant, which is
        what Read-PnFileWithRetry's spaced probes below are there to absorb.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Source,
        [Parameter(Mandatory)][string]$Destination
    )

    if (Initialize-PnNativeMove) {
        # MOVEFILE_REPLACE_EXISTING (0x1) | MOVEFILE_WRITE_THROUGH (0x8): replace in
        # place, and do not report success until the rename is on the disk.
        if ([PnNative.FileOps]::MoveFileEx($Source, $Destination, 0x9)) { return }
    }

    if ([System.IO.File]::Exists($Destination)) {
        [System.IO.File]::Replace($Source, $Destination, [NullString]::Value)
    }
    else {
        # Nothing to replace. Reached when MoveFileEx is unavailable, or failed for a
        # reason of its own; either way the error it raises here is the honest one.
        [System.IO.File]::Move($Source, $Destination)
    }
}

function Write-PnFileAtomic {
    <#
        Replaces $Path's contents in one step. Throws if it cannot, after retrying the
        brief sharing violations a concurrent reader can still cause.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Path,
        [Parameter(Mandatory)][AllowEmptyString()][string]$Content,
        [ValidateRange(1, 1000)][int]$Attempts = 10,
        [ValidateRange(0, 60000)][int]$DelayMs = 25
    )

    $dir = [System.IO.Path]::GetDirectoryName($Path)
    if ($dir -and -not (Test-Path -LiteralPath $dir)) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }

    # Same directory, so the replace is a rename within one volume and stays atomic.
    $tmp = "$Path.tmp"

    # UTF8 WITH a BOM, matching what `Set-Content -Encoding UTF8` wrote before this, so
    # the files on disk do not change shape underneath anything that already reads them.
    [System.IO.File]::WriteAllText($tmp, $Content, (New-Object System.Text.UTF8Encoding($true)))

    for ($i = 1; $i -le $Attempts; $i++) {
        try {
            Move-PnFileOverwrite -Source $tmp -Destination $Path
            return
        }
        catch {
            if ($i -eq $Attempts) {
                # Leaving a stale .tmp would be read by nothing but would accumulate.
                if (Test-Path -LiteralPath $tmp) {
                    Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue   # safety-allow: atomic-write temporary
                }
                throw
            }
            Start-Sleep -Milliseconds $DelayMs
        }
    }
}

function Open-PnSharedText {
    <#
        One read attempt, sharing everything including Delete. Sharing Delete is the part
        that matters: without it this handle blocks the writer's Replace, and the two
        processes take turns failing instead of both succeeding.

        Its own function so the retry above it can be tested without a second process.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Path)

    $share = [System.IO.FileShare]::ReadWrite -bor [System.IO.FileShare]::Delete
    $fs = [System.IO.File]::Open($Path, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, $share)
    try {
        $sr = New-Object System.IO.StreamReader($fs, [System.Text.Encoding]::UTF8, $true)
        try { return $sr.ReadToEnd() }
        finally { $sr.Dispose() }
    }
    finally { $fs.Dispose() }
}

function Read-PnFileWithRetry {
    <#
        Returns the file's text, $null if it does not exist, and THROWS if it exists but
        stayed unreadable for the whole retry budget.

        Throwing is deliberate. The manifest's reader is Get-PnActiveManifest, and $null
        there means "no batch is running" -- which would have the watcher assemble a
        second batch on top of a live one. A loud failure is recoverable; that is not.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Path,
        [ValidateRange(1, 1000)][int]$Attempts = 10,
        [ValidateRange(0, 60000)][int]$DelayMs = 25,
        # How many probes, spaced $DelayMs apart, must agree the file is gone before that
        # is believed. See below -- one probe is not evidence.
        [ValidateRange(1, 100)][int]$MissingProbes = 3
    )

    # Nothing here asks [System.IO.File]::Exists whether the file is there, and that is
    # deliberate. Exists returns FALSE for any file it cannot stat, not only for one that
    # is not there, and a file mid-replace is briefly exactly that -- so it reports a
    # perfectly good manifest as absent. Probing it repeatedly does not fix it either:
    # measured, both the destination probe AND the .tmp probe returned false in the same
    # window, 1 read in ~2350, against a file that was present and 7644 bytes throughout.
    #
    # The open attempt is the honest test, because its failures are distinguishable: a
    # not-found means the path did not resolve, anything else means the file is there and
    # busy. But NO single not-found is evidence of absence, and this is the trap that took
    # four rounds of measurement to see: a file being replaced does not merely fail to
    # open, it fails to open with DirectoryNotFoundException. Windows reports the
    # transition as ERROR_PATH_NOT_FOUND and .NET maps that to a missing DIRECTORY -- for
    # a directory that is plainly there, holding the file, which reads back perfectly on
    # the very next attempt. Treating that one exception as authoritative was worth 48 of
    # every ~4950 cross-process reads coming back "there is no batch".
    #
    # So: both flavours of not-found are counted, neither is believed on its own, and
    # absence is only concluded from probes SEPARATED BY A SLEEP.
    $missing = 0

    for ($i = 1; $i -le $Attempts; $i++) {
        try { return (Open-PnSharedText -Path $Path) }
        catch {
            # CLASSIFIED BY HAND, not with `catch [Type]` clauses, and that is not style.
            #
            # OBSERVED 2026-08-27: in some Pester run compositions the
            # `catch [System.IO.DirectoryNotFoundException]` clause that used to stand here
            # matched a plain System.IO.IOException -- a SHARING VIOLATION on a file that
            # was present the whole time. Three of those and this function returned $null,
            # which is the single answer its contract forbids: Get-PnActiveManifest reads
            # $null as "no batch is running" and the watcher starts a second one over a
            # live one. The exception carried the right type (probed: MethodInvocation
            # <- IOException) and the clause matched anyway.
            #
            # The same typed clauses classify correctly outside Pester, so the trigger is
            # not understood and may well be a harness artefact. It does not need to be
            # understood to be designed out: unwrapping the exception and testing it
            # explicitly gives the same answer by a mechanism that cannot be fooled, and
            # the cost is four lines.
            $e = $_.Exception
            while ($e -is [System.Management.Automation.MethodInvocationException] -and $e.InnerException) {
                $e = $e.InnerException
            }

            if ($e -is [System.IO.FileNotFoundException] -or $e -is [System.IO.DirectoryNotFoundException]) {
                $missing++
            }
            else {
                # There, but unreadable: a sharing violation or a permissions problem.
                # Retry it, and if the budget runs out let the caller see the real error.
                $missing = 0
                if ($i -eq $Attempts) { throw }
            }
        }

        if ($missing -ge $MissingProbes) { return $null }
        if ($i -lt $Attempts) { Start-Sleep -Milliseconds $DelayMs }
    }

    # Never resolved to a readable file inside the budget: a writer died mid-replace, or
    # the file went away and stayed away. Absent is the truth.
    return $null
}
