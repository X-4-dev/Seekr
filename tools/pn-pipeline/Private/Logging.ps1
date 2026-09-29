function ConvertTo-PnLogField {
    # The log's contract is one event per line, six tab-separated fields, and Task 12's
    # daily summary parses it back. A WinSCP or .NET error message carrying a newline or a
    # tab would silently break both, so free-text fields are flattened on the way in.
    param([string]$Value)

    if ([string]::IsNullOrEmpty($Value)) { return '' }
    return ($Value -replace "`r`n", ' ' -replace "`r", ' ' -replace "`n", ' ' -replace "`t", ' ')
}

# Suppresses the operator lines below. Module-scoped so a caller that wants the RESULT
# without the narration can ask for it (Invoke-PnCommand -Quiet) without every call site
# growing a parameter.
$script:PnQuiet = $false

function Write-PnOperatorLine {
    <#
        A line addressed to the OPERATOR, not to the log and not to the pipeline.

        §4f of the 2026-09-21 review: `Write-Host` appeared 20 times in the module, ALL in
        Public/Invoke-PnCommand.ps1 and none under Private/ -- presentation leaking into
        the public API, with the observable cost being stray `Pipeline enabled.` lines in
        Pester output. (Several hundred of them in every mutation-harness log, all day.)

        THE SETTLEMENT, stated rather than left implicit:

          * `status` RETURNS DATA and must never print. It is the one command with a
            caller -- pn-control.ps1, `watch`, the tests -- that consumes its result.
          * `enable`, `disable`, `drain`, `retry` and `scan-hostkey` are OPERATOR COMMANDS
            typed at a prompt. Printing IS their output; making them return strings would
            just move the formatting to every front door and give `retry` two contracts.

        So the hybrid stays, deliberately -- but it goes through ONE function, so it can be
        silenced, redirected or tested in one place instead of twenty. That is the part
        that was actually wrong: not that they print, but that each decided so for itself.

        Write-Host and not Write-Output: these must not join a result on the pipeline,
        which is exactly the confusion `status` would suffer if they did.
    #>
    [CmdletBinding()]
    param([Parameter()][AllowEmptyString()][string]$Message = '')
    if ($script:PnQuiet) { return }
    Write-Host $Message
}

function Set-PnQuiet {
    <# Silence (or restore) the operator lines. Returns the PREVIOUS value, so a caller
       can put it back the way it found it. #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][bool]$Quiet)
    $was = [bool]$script:PnQuiet
    $script:PnQuiet = $Quiet
    return $was
}

function ConvertFrom-PnLogLine {
    <#
        One log line, read back. $null when it is not the six-field shape.

        THE OTHER HALF OF ConvertTo-PnLogField's CONTRACT, and it lives here for that
        reason. §4g of the 2026-09-21 review found the contract restated at SIX call sites
        in two files, each with its own hand-written field indices -- `$f[2]` for the event,
        `$f[4]` for the album, `$f[5]` for the message -- and each with its own idea of what
        to do with a line that does not fit. A seventh field would have meant finding all
        six; a reordering would have been silent at every one of them.

        THE STAMP IS PARSED INVARIANT AND EXACT, which the call sites were not -- and here,
        unlike the CreatedUtc field, culture GENUINELY BITES.

        MEASURED 2026-09-22 under ar-SA, whose default calendar is UmAlQura: a
        culture-sensitive parse of 'yyyy-MM-dd HH:mm:ss' FAILS outright (2026 is outside
        UmAlQura's range), while the same parse of an ISO-8601 'o' string with a Z succeeds
        normally. So this format is exposed and CreatedUtc never was.

        Failure, NOT a wrong date -- a claim this file previously made and that does not
        hold. It matters because of HOW the old readers parsed: `[datetime]$f[0]` is a CAST,
        not a TryParse, so on such a box it THROWS. pn-control.ps1 did that unguarded
        inside the status renderer, where one unreadable stamp would have taken the whole
        render down with it. That is the defect this closes; a returned $null the callers
        already handle is the improvement.

        Write-PnLog writes 'yyyy-MM-dd HH:mm:ss' and nothing else, so an exact parse is both
        stricter and correct; a plain invariant TryParse is kept as a fallback so a line
        from some older writer is still read rather than dropped.

        Stamp is $null when the timestamp will not parse, and the record is still returned:
        every caller that wants the time already guards for its absence, and a line whose
        clock is unreadable still has a level, an event and a message worth having.

        Raw carries the original, because two callers print it verbatim when the shape is
        wrong and would otherwise have to keep their own copy.
    #>
    [CmdletBinding()]
    param([Parameter()][AllowNull()][AllowEmptyString()][string]$Line)

    if ([string]::IsNullOrEmpty($Line)) { return $null }
    $f = $Line -split "`t"
    if ($f.Count -lt 6) { return $null }

    $stamp = $null
    $parsed = [datetime]::MinValue
    if ([datetime]::TryParseExact($f[0], 'yyyy-MM-dd HH:mm:ss',
                                  [Globalization.CultureInfo]::InvariantCulture,
                                  [Globalization.DateTimeStyles]::None, [ref]$parsed)) {
        $stamp = $parsed
    }
    elseif ([datetime]::TryParse($f[0], [Globalization.CultureInfo]::InvariantCulture,
                                 [Globalization.DateTimeStyles]::None, [ref]$parsed)) {
        $stamp = $parsed
    }

    return [PSCustomObject]@{
        Stamp   = $stamp
        Level   = [string]$f[1]
        Event   = [string]$f[2]
        Batch   = [string]$f[3]
        Album   = [string]$f[4]
        Message = [string]$f[5]
        Raw     = $Line
    }
}

function Write-PnLog {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][ValidateSet('INFO','WARN','ERROR')][string]$Level,
        [Parameter(Mandatory)][string]$Event,
        [Parameter(Mandatory)][string]$Message,
        [string]$Album = '',
        [string]$Batch = ''
    )

    if (-not (Test-Path -LiteralPath $Config.LogDir)) {
        New-Item -ItemType Directory -Path $Config.LogDir -Force | Out-Null
    }

    $stamp = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
    $file  = [System.IO.Path]::Combine($Config.LogDir, ("pipeline-{0}.log" -f (Get-Date).ToString('yyyy-MM-dd')))
    $line  = "{0}`t{1}`t{2}`t{3}`t{4}`t{5}" -f `
        $stamp, $Level, (ConvertTo-PnLogField $Event), (ConvertTo-PnLogField $Batch),
        (ConvertTo-PnLogField $Album), (ConvertTo-PnLogField $Message)

    # A LOCKED LOG IS NOT A REASON TO LOSE THE LINE. Any reader that opens the file
    # without write-sharing -- an AV scanner, a backup agent, an operator's `tail -F` --
    # makes Add-Content throw "being used by another process". MEASURED on the 2026-09-28
    # live drive: a bare Add-Content here threw mid-sweep, AFTER Invoke-PnCondemnedSweep
    # had deleted an album, so the one line recording that deletion never existed. So:
    # retry briefly, then write to a fallback file beside it (still `pipeline-*.log`, so
    # every reader and the retention prune see it), and only throw if both refuse.
    $delays = @(50, 100, 200, 400, 800)
    $lastError = $null
    for ($i = 0; $i -le $delays.Count; $i++) {
        try {
            Add-Content -LiteralPath $file -Value $line -Encoding UTF8 -ErrorAction Stop
            Write-Verbose $line
            return
        }
        catch {
            $lastError = $_
            if ($i -lt $delays.Count) { Start-Sleep -Milliseconds $delays[$i] }
        }
    }
    $fallback = [System.IO.Path]::Combine($Config.LogDir, ("pipeline-{0}.fallback.log" -f (Get-Date).ToString('yyyy-MM-dd')))
    try { Add-Content -LiteralPath $fallback -Value $line -Encoding UTF8 -ErrorAction Stop }
    catch { throw $lastError }
    Write-Verbose $line
}

function Invoke-PnLogPrune {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    if (-not (Test-Path -LiteralPath $Config.LogDir)) { return }
    $cutoff = (Get-Date).AddDays(-1 * [int]$Config.LogRetentionDays)
    Get-ChildItem -LiteralPath $Config.LogDir -Filter 'pipeline-*.log' -File `
                  -ErrorAction SilentlyContinue |
        Where-Object { $_.LastWriteTime -lt $cutoff } |
        Remove-Item -Force -ErrorAction SilentlyContinue

    # crash.log is one FILE, not one per day, so a retention cutoff says nothing about it.
    # pn-pipeline.ps1 appends to it deliberately -- a repeating crash must not overwrite
    # its own history -- which left it the only thing in a directory with a retention
    # policy that had no ceiling at all. A crash loop restarting every five minutes writes
    # ~10 lines a time, indefinitely.
    #
    # Trimmed by SIZE and from the FRONT: the newest records are the ones worth keeping,
    # and a pruner that kept the oldest would be worse than none. The marker line is left
    # behind so nobody reads a truncated first entry as the whole story.
    $crash = [System.IO.Path]::Combine($Config.LogDir, 'crash.log')
    $cap   = 512KB
    try {
        if ([System.IO.File]::Exists($crash) -and (Get-Item -LiteralPath $crash).Length -gt $cap) {
            $lines = @(Get-Content -LiteralPath $crash -ErrorAction Stop)
            $keep  = [int][math]::Max(200, [math]::Floor($lines.Count / 2))
            $tail  = @($lines | Select-Object -Last $keep)
            Write-PnFileAtomic -Path $crash -Content ((@(
                "*** trimmed $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss'): $($lines.Count - $tail.Count) older line(s) dropped ***"
            ) + $tail) -join [Environment]::NewLine)
        }
    }
    catch {
        # Never worth failing a tick over. The next one tries again.
        Write-Verbose "crash.log prune skipped: $($_.Exception.Message)"
    }
}
