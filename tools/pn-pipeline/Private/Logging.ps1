function ConvertTo-PnLogField {
    # The log's contract is one event per line, six tab-separated fields, and Task 12's
    # daily summary parses it back. A WinSCP or .NET error message carrying a newline or a
    # tab would silently break both, so free-text fields are flattened on the way in.
    param([string]$Value)

    if ([string]::IsNullOrEmpty($Value)) { return '' }
    return ($Value -replace "`r`n", ' ' -replace "`r", ' ' -replace "`n", ' ' -replace "`t", ' ')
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

        THE STAMP IS PARSED INVARIANT AND EXACT, which the call sites were not. They used
        `[datetime]$f[0]`, which reads through the machine's culture: the same class of
        defect as the two CreatedUtc parses (§14k), where a non-Gregorian culture converts a
        Gregorian string without throwing and yields a WRONG date rather than an error.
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

    Add-Content -LiteralPath $file -Value $line -Encoding UTF8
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
