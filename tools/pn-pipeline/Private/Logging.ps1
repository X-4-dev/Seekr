function ConvertTo-PnLogField {
    # The log's contract is one event per line, six tab-separated fields, and Task 12's
    # daily summary parses it back. A WinSCP or .NET error message carrying a newline or a
    # tab would silently break both, so free-text fields are flattened on the way in.
    param([string]$Value)

    if ([string]::IsNullOrEmpty($Value)) { return '' }
    return ($Value -replace "`r`n", ' ' -replace "`r", ' ' -replace "`n", ' ' -replace "`t", ' ')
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
