<#
    THE SAFETY GATE (2.53.0, docs/superpowers/specs/2026-10-14-pn-safety-gate-design.md).

    ONE KIND OF STOP. A rule that finds the staging trees, the disk or a delete in a state it
    cannot vouch for holds the batch exactly where it is -- nothing moved, copied, charged or
    deleted -- and the phase returns outcome 'safety'. The watcher exits like it does for
    'systemic'; the watchdog restarts it, and every start asks the gate again
    (Invoke-PnSafetyCheck). A stop that has cleared resumes the batch by itself.

    ONE ALERT PER STOP. StateDir\safety-stop.json remembers which stop is in force. Before
    this, a restart loop queued the same alert every five minutes until somebody muted the
    channel, which is how a real alert stops being read.
#>

$script:PnSafetyErrorPrefix     = 'PN-SAFETY:'
$script:PnSafetyReminderMinutes = 60
# Keys the gate itself evaluates on every check, and clears when the check passes.
$script:PnGateKeyPrefixes  = @('brake:', 'strays:', 'manifest-missing:')
# Keys set inside a phase. Cleared when a phase next completes, in Invoke-PnBatchCycle.
$script:PnPhaseKeyPrefixes = @('count:', 'delete:', 'brake-short:', 'brake-resume:', 'room:')

function Get-PnSafetyStopPath {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    return ([System.IO.Path]::Combine([string]$Config.StateDir, 'safety-stop.json'))
}

function Get-PnSafetyStop {
    <#
        The stop in force, or $null. A file that will not parse reads as no stop: the next
        check that fails writes a fresh one, which costs one repeated alert and nothing else.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    # A hand-built config with no StateDir has no stop state: never read a relative path.
    if ([string]::IsNullOrWhiteSpace([string]$Config['StateDir'])) { return $null }
    $raw = $null
    try { $raw = Read-PnFileWithRetry -Path (Get-PnSafetyStopPath -Config $Config) } catch { $raw = $null }
    if ([string]::IsNullOrWhiteSpace($raw)) { return $null }
    $s = $null
    try { $s = $raw | ConvertFrom-Json } catch { return $null }
    if ($null -eq $s -or [string]::IsNullOrWhiteSpace([string]$s.Key)) { return $null }
    return $s
}

function Set-PnSafetyStop {
    <#
        Records a stop and decides whether it is NEWS. Returns $true when an alert was queued.

          a new key (or none recorded)      ERROR line and an alert; the record starts
          the same key, last alert < 1 h    WARN line only: a watchdog restart is not news
          the same key, last alert >= 1 h   reminder alert; LastAlertUtc moves, Since stays

        Times are written in round-trip form ('o', with the Z) and read back through
        ConvertTo-PnUtcTime, never [string]: see the ConvertFrom-Json date trap.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Key,
        [Parameter(Mandatory)][string]$Message,
        [string]$Batch = '',
        [datetime]$Now = ([datetime]::UtcNow),
        # No "still held" line for a repeat. The disk brake calls this on every poll while
        # PN is paused (every 5 s), where a line each time would bury the log.
        [switch]$Quiet
    )
    $nowUtc = $Now.ToUniversalTime()
    $prev   = Get-PnSafetyStop -Config $Config
    $since  = $nowUtc
    if ($null -ne $prev -and [string]$prev.Key -eq $Key) {
        $since = ConvertTo-PnUtcTime -Value $prev.Since -Fallback $nowUtc
        $last  = ConvertTo-PnUtcTime -Value $prev.LastAlertUtc -Fallback ([datetime]::MinValue)
        if (($nowUtc - $last).TotalMinutes -lt $script:PnSafetyReminderMinutes) {
            if (-not $Quiet) {
                Write-PnLog -Config $Config -Level 'WARN' -Event 'safety' -Batch $Batch -Message "still held ($Key): $Message"
            }
            return $false
        }
    }
    Write-PnFileAtomic -Path (Get-PnSafetyStopPath -Config $Config) -Content ([PSCustomObject]@{
        Key          = $Key
        Since        = $since.ToString('o')
        LastAlertUtc = $nowUtc.ToString('o')
        Message      = $Message
    } | ConvertTo-Json -Depth 3)
    if ($since -lt $nowUtc) {
        Write-PnLog -Config $Config -Level 'ERROR' -Event 'safety' -Batch $Batch -Message "still held ($Key) since $($since.ToString('o')): $Message"
        Add-PnPendingAlert -Config $Config -Message ("Still stopped since $($since.ToLocalTime().ToString('yyyy-MM-dd HH:mm')): $Message")
    }
    else {
        Write-PnLog -Config $Config -Level 'ERROR' -Event 'safety' -Batch $Batch -Message "safety stop ($Key): $Message"
        Add-PnPendingAlert -Config $Config -Message "Pipeline stopped (safety): $Message"
    }
    return $true
}

function Clear-PnSafetyStop {
    <#
        Clears the stop in force when its key starts with one of $Prefix, and says
        "Cleared, resuming" once. Returns $true when one was cleared.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string[]]$Prefix,
        [string]$Batch = ''
    )
    $prev = Get-PnSafetyStop -Config $Config
    if ($null -eq $prev) { return $false }
    $k = [string]$prev.Key
    if (@($Prefix | Where-Object { $k.StartsWith($_, [StringComparison]::Ordinal) }).Count -eq 0) { return $false }
    Remove-Item -LiteralPath (Get-PnSafetyStopPath -Config $Config) -Force -ErrorAction SilentlyContinue   # safety-allow: state file
    Write-PnLog -Config $Config -Level 'INFO' -Event 'safety' -Batch $Batch -Message "cleared ($k), resuming"
    Add-PnPendingAlert -Config $Config -Message "Cleared, resuming: $([string]$prev.Message)"
    return $true
}

function New-PnSafetyResult {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Key,
        [Parameter(Mandatory)][string]$Message,
        [object]$Manifest = $null
    )
    return (New-PnPhaseResult -Success $false -Outcome 'safety' -Key $Key -Message $Message -Manifest $Manifest)
}

function New-PnSafetyException {
    <#
        For a stop found deep inside a phase -- a delete whose precondition failed, the brake
        before a copy -- where returning a result is not possible. Invoke-PnBatchCycle's catch
        turns it back into a 'safety' result. `throw (New-PnSafetyException ...)`.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Key,
        [Parameter(Mandatory)][string]$Message
    )
    return (New-Object System.InvalidOperationException ("$($script:PnSafetyErrorPrefix)$Key|$Message"))
}

function ConvertFrom-PnSafetyError {
    <#
        { Key; Message } when the error is a safety stop, $null otherwise.

        BY TEXT, NOT TYPE, and from the INNERMOST exception outward. A throw from a
        ScriptMethod arrives wrapped in 'Exception calling "X" with "1" argument(s): "..."',
        once per hop; the inner one carries the message exactly. `catch [Type]` is not used
        because it has been measured matching unrelated types in this suite.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][AllowNull()][object]$ErrorRecord)
    if ($null -eq $ErrorRecord) { return $null }
    $ex = $ErrorRecord
    if ($ErrorRecord -is [System.Management.Automation.ErrorRecord]) { $ex = $ErrorRecord.Exception }
    $chain = New-Object System.Collections.ArrayList
    while ($null -ne $ex) { [void]$chain.Add($ex); $ex = $ex.InnerException }
    for ($i = $chain.Count - 1; $i -ge 0; $i--) {
        $m = [string]$chain[$i].Message
        $at = $m.IndexOf($script:PnSafetyErrorPrefix, [StringComparison]::Ordinal)
        if ($at -lt 0) { continue }
        $rest = $m.Substring($at + $script:PnSafetyErrorPrefix.Length)
        $bar  = $rest.IndexOf('|')
        if ($bar -le 0) { continue }
        return [PSCustomObject]@{ Key = $rest.Substring(0, $bar); Message = $rest.Substring($bar + 1) }
    }
    return $null
}

function Test-PnSafetyError {
    <# For a catch that swallows faults: `if (Test-PnSafetyError -ErrorRecord $_) { throw }`. #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][AllowNull()][object]$ErrorRecord)
    return ($null -ne (ConvertFrom-PnSafetyError -ErrorRecord $ErrorRecord))
}

function Invoke-PnSafetyCheck {
    <#
        THE GATE. Before Assemble and before every phase. $null means go; a 'safety' result
        means hold, and the caller records it (Set-PnSafetyStop) and exits.

          1. the disk brake. While a 'brake:' stop is in force it holds until every volume has
             floor + 5 GB free; otherwise it holds below the floor.
          2. the staging trees (rule 2): nothing the active batch does not own.

        A check that passes clears a stop the gate itself raised (brake:, strays:,
        manifest-missing:), which is what sends "Cleared, resuming".

        HOUSEKEEP IS NOT BRAKED. A batch at 'shipped' runs Housekeep next, which copies,
        moves and charges nothing -- it only deletes, and it is what frees the batch's ~100GB.
        Holding it below the floor could only keep the disk full for ever. Its ownership check
        still applies, and a brake stop in force is left for the next braked check to judge.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][AllowNull()][object]$Manifest
    )
    $batch = ''
    if ($null -ne $Manifest) { $batch = [string]$Manifest.BatchId }
    $deleting = ($null -ne $Manifest -and [string]$Manifest.Phase -eq 'shipped')

    $held    = Get-PnSafetyStop -Config $Config
    $braking = ($null -ne $held -and ([string]$held.Key).StartsWith('brake:', [StringComparison]::Ordinal))
    $b       = Get-PnBrakeState -Config $Config
    $brakeOn = if ($braking) { -not $b.Released } else { $b.Below }
    if ($b.Enabled -and $brakeOn -and -not $deleting) {
        return (New-PnSafetyResult -Key "brake:$($b.Volume)" -Message (Format-PnBrakeMessage -State $b) -Manifest $Manifest)
    }

    $o = Get-PnOwnershipStop -Config $Config -Manifest $Manifest
    if ($null -ne $o) {
        return (New-PnSafetyResult -Key $o.Key -Message $o.Message -Manifest $Manifest)
    }

    $clear = $script:PnGateKeyPrefixes
    if ($deleting -and $b.Enabled -and $brakeOn) { $clear = @($clear | Where-Object { $_ -ne 'brake:' }) }
    $null = Clear-PnSafetyStop -Config $Config -Prefix $clear -Batch $batch
    return $null
}
