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

# SPEC H (docs/superpowers/specs/2026-09-30-pn-quarantine-throughput-design.md): one Event
# name per mechanism, so filtering the log by event shows everything that mechanism did.
# NOT housekeep, ship or quarantine: Send-PnDailySummaryIfDue counts those (Notify.ps1).
$script:PnDecisionEvents = @('attempt', 'not-charged', 'outage', 'cede', 'giveup', 'pn-failed', 'release', 'cooloff', 'operator')

function Write-PnDecision {
    <#
        One line for one decision: "<what>; cause: <evidence>; next: <consequence>".

        WHY A HELPER, NOT A CONVENTION (operator, 2026-09-30: "visibility has been a
        problem"). That day's log said "cannot be reached through its claim route" 40 times
        and never why; learning why took a diagnostic script, a WinSCP session log and a
        timing loop. A convention would have let that line be written again. This refuses a
        decision with no cause or no next, so the reason and the consequence are always on
        the line that records the decision.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][ValidateSet('INFO','WARN','ERROR')][string]$Level,
        [Parameter(Mandatory)][string]$Event,
        [Parameter(Mandatory)][AllowEmptyString()][string]$What,
        [Parameter(Mandatory)][AllowEmptyString()][string]$Cause,
        [Parameter(Mandatory)][AllowEmptyString()][string]$Next,
        [string]$Batch = '',
        [string]$Album = ''
    )
    if ($script:PnDecisionEvents -notcontains $Event) {
        throw "Write-PnDecision: Event '$Event' is not one of $($script:PnDecisionEvents -join ', ') (spec H)."
    }
    foreach ($p in @(@{ N = 'what'; V = $What }, @{ N = 'cause'; V = $Cause }, @{ N = 'next'; V = $Next })) {
        if ([string]::IsNullOrWhiteSpace([string]$p.V)) { throw "Write-PnDecision: a decision needs its $($p.N) (spec H)." }
    }
    Write-PnLog -Config $Config -Level $Level -Event $Event -Batch $Batch -Album $Album `
        -Message ("{0}; cause: {1}; next: {2}" -f $What.Trim(), $Cause.Trim(), $Next.Trim())
}

function Get-PnDecisionLine {
    # Today's log lines as records, optionally one Event and/or one Album. For tests and
    # diagnostics; `trace` (Get-PnLogTrail) reads across days.
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config, [string]$Event = '', [string]$Album = '')
    $file = [System.IO.Path]::Combine($Config.LogDir, ("pipeline-{0}.log" -f (Get-Date).ToString('yyyy-MM-dd')))
    if (-not (Test-Path -LiteralPath $file)) { return @() }
    return @(Get-Content -LiteralPath $file -Encoding UTF8 | ForEach-Object { ConvertFrom-PnLogLine -Line $_ } |
             Where-Object { $null -ne $_ -and (-not $Event -or $_.Event -eq $Event) -and (-not $Album -or $_.Album -eq $Album) })
}

function Get-PnLogTrail {
    <#
        Spec H: everything the log says about one album or one source, oldest first, across
        the daily files. 2026-09-30 needed a grep per day and a guess at which words to grep
        for; this is one command. Album matches the Album column; Source matches the quoted
        name every PN line uses ('<source>') or a per-stack counter key -- quoted, so
        'ovf-1' does not match 'ovf-10'.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [AllowEmptyString()][string]$Album = '', [AllowEmptyString()][string]$Source = '',
        [ValidateRange(1, 400)][int]$Days = 7
    )
    if (-not (Test-Path -LiteralPath $Config.LogDir)) { return @() }
    $cut = (Get-Date).Date.AddDays(-($Days - 1))
    # The .fallback stem: the file Write-PnLog writes when the main one is locked.
    $files = @(Get-ChildItem -LiteralPath $Config.LogDir -Filter 'pipeline-*.log' -File -ErrorAction SilentlyContinue | Where-Object {
        $d = [datetime]::MinValue
        $stem = $_.BaseName -replace '^pipeline-', '' -replace '\.fallback$', ''
        [datetime]::TryParseExact($stem, 'yyyy-MM-dd', [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::None, [ref]$d) -and $d -ge $cut
    })
    $quoted = "'$Source'"
    $key    = "pull|$Source|"
    # Seq breaks ties: the stamp has one-second resolution, a give-up writes its attempt,
    # giveup and release lines inside one second, and 5.1's Sort-Object is NOT stable
    # (7 added -Stable for that reason). Files by name = by day, then file order.
    $seq = 0
    $files = @($files | Sort-Object Name)
    $out = foreach ($f in $files) {
        foreach ($raw in @(Get-Content -LiteralPath $f.FullName -Encoding UTF8 -ErrorAction SilentlyContinue)) {
            $r = ConvertFrom-PnLogLine -Line $raw
            if ($null -eq $r) { continue }
            $hit = $false
            if ($Album -and [string]::Equals([string]$r.Album, $Album, [StringComparison]::OrdinalIgnoreCase)) { $hit = $true }
            if ($Source -and ($r.Message.IndexOf($quoted, [StringComparison]::OrdinalIgnoreCase) -ge 0 -or
                              $r.Message.IndexOf($key, [StringComparison]::OrdinalIgnoreCase) -ge 0)) { $hit = $true }
            if (-not $hit) { continue }
            $r | Add-Member -NotePropertyName Line -NotePropertyValue ($raw -replace "`t", '  ') -Force
            $r | Add-Member -NotePropertyName Seq -NotePropertyValue ($seq++) -Force
            $r
        }
    }
    # Stamp is $null for a line whose time will not parse; those sort first, which is fine.
    # The sort only matters to interleave a day's .fallback file with its main file.
    return @(@($out) | Sort-Object -Property Stamp, Seq)
}

function Invoke-PnLogPrune {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    if (-not (Test-Path -LiteralPath $Config.LogDir)) { return }
    $cutoff = (Get-Date).AddDays(-1 * [int]$Config.LogRetentionDays)
    Get-ChildItem -LiteralPath $Config.LogDir -Filter 'pipeline-*.log' -File `
                  -ErrorAction SilentlyContinue |
        Where-Object { $_.LastWriteTime -lt $cutoff } |
        Remove-Item -Force -ErrorAction SilentlyContinue   # safety-allow: log prune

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
