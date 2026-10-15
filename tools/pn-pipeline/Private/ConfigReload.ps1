<#
    config.psd1 edits reach a RUNNING watcher.

    The watcher used to read the file once, at start. On 2026-09-17 a box whose config said
    BatchTargetTracks = 100 went on assembling with the 5000 it started with, and claimed every
    album on both stacks while the other box sat idle.

    THE OPERATOR'S RULE (2026-09-17): anything BUILT AT STARTUP stays restart-only; every other
    setting reloads. Built at startup means the connections and the transfers made from them,
    the worker and the Platinum Notes preflight that vetted its paths, Root and the directories
    under it, and the pipeline's identity. Those are not rebuilt under a running watcher: a
    change to one is named in a WARN and an alert, and waits for a restart.

    Everything else is read where it is used, so applying it is writing the new value into the
    running config. ONE exception makes that more than a single assignment: transfers are built
    over a per-endpoint COPY of the config (Get-PnEndpointConfig), so a value they read from
    their own copy -- MaxAlbumDisambiguation, in Ship -- is written into each built transfer too.

    The live set is an ALLOWLIST. A setting added later is restart-only until someone checks
    where it is read and adds it here; the other default would reload a value into a running
    watcher that captured it at startup and silently ignores the change.
#>

$script:PnLiveConfigKeys = @(
    'PollIntervalSeconds', 'BatchTargetTracks', 'BatchMaxGB',
    'MaxTransientAttempts', 'MaxQuarantineAttempts', 'MaxAlbumDisambiguation', 'MaxOutputPathLength',
    'TransferWorkers', 'TransferCeilingMinutes', 'PullChunkGB', 'CleanEmptySourceDirs', 'OutputRecheckMs',
    'NtfyUrl', 'NtfyTimeoutSeconds', 'SummaryTime', 'LogRetentionDays',
    'DiskMarginGB', 'DiskBrakeGB', 'OutputSizeRatio',
    'StallTimeoutSeconds', 'PnBatchCeilingHours', 'DrainWaitMinutes', 'HeartbeatStaleMinutes',
    'HandoverRetrySeconds', 'HandoverRetryMinutes', 'MaxHandoverLadders', 'MaxBatchQuarantines', 'FailedMaxAgeHours',
    'ClaimReleaseMinutes', 'StackFailedRetentionDays', 'SourceDownCedeMinutes', 'PullCoolOffHours',
    'SeekrApiKey', 'SeekrTimeoutSeconds'
)

# Values that must never reach the log. An ntfy topic IS its credential.
$script:PnSecretConfigKeys = @('NtfyUrl', 'SeekrApiKey', 'SshPassword', 'SshKeyPassphrase')

# Derived from Root by Get-PnConfig, so a change is Root's, reported under that name.
$script:PnDerivedConfigKeys = @('BatchesDir', 'FailedDir', 'StateDir', 'LogDir')

# How long to wait before judging an edit that does not load. An editor mid-save hands a
# reader a torn file for an instant; the same bytes failing twice is a real mistake.
$script:PnConfigReloadSettleMs = 2000

function Get-PnConfigFingerprint {
    <#
        The file's content hash, 'missing' when there is no file, or $null when it could not be
        read just now -- a lock held by an editor mid-save, which the next tick retries.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Path)
    if (-not [System.IO.File]::Exists($Path)) { return 'missing' }
    try {
        $sha = [System.Security.Cryptography.SHA256]::Create()
        try { return ([System.BitConverter]::ToString($sha.ComputeHash([System.IO.File]::ReadAllBytes($Path))) -replace '-', '') }
        finally { $sha.Dispose() }
    }
    catch { return $null }
}

function New-PnConfigReloadState {
    <#
        Taken BEFORE the watcher loads the file, so an edit landing between the fingerprint and
        the load is seen as a change on the first tick rather than missed for good.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$ConfigPath)
    return @{ Fingerprint = (Get-PnConfigFingerprint -Path $ConfigPath) }
}

function ConvertTo-PnConfigText {
    # A canonical text form, so two values compare equal exactly when they mean the same thing:
    # hashtable keys sorted, arrays in order, scalars as strings.
    param([AllowNull()][object]$Value)
    if ($null -eq $Value) { return '' }
    if ($Value -is [System.Collections.IDictionary]) {
        return '{' + ((@($Value.Keys | Sort-Object) | ForEach-Object { "$_=$(ConvertTo-PnConfigText -Value $Value[$_])" }) -join ';') + '}'
    }
    if ($Value -is [string]) { return $Value }
    if ($Value -is [System.Collections.IEnumerable]) {
        return '[' + ((@($Value) | ForEach-Object { ConvertTo-PnConfigText -Value $_ }) -join ',') + ']'
    }
    if ($Value -is [System.Management.Automation.PSCustomObject]) {
        return '{' + ((@($Value.PSObject.Properties | Sort-Object Name) | ForEach-Object { "$($_.Name)=$(ConvertTo-PnConfigText -Value $_.Value)" }) -join ';') + '}'
    }
    return [string]$Value
}

function Get-PnConfigChange {
    <#
        The settings that differ between the running config and a freshly loaded one, sorted
        by name, each marked Live or not.

        SOURCES IS NOT COMPARED ON A REGISTRY-DRIVEN CONFIG. The watcher fills it from Seekr at
        runtime, so it always differs from the file's empty list; the file's own per-stack
        overrides are compared as SourceOverrides instead.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Old,
        [Parameter(Mandatory)][hashtable]$New
    )
    $registry = (-not [string]::IsNullOrWhiteSpace([string]$Old['SeekrUrl'])) -or
                (-not [string]::IsNullOrWhiteSpace([string]$New['SeekrUrl']))
    $keys = @(@($Old.Keys) + @($New.Keys) | Sort-Object -Unique)
    $out = New-Object System.Collections.ArrayList
    foreach ($k in $keys) {
        if ($script:PnDerivedConfigKeys -contains $k) { continue }
        if ($registry -and $k -eq 'Sources') { continue }
        if ((ConvertTo-PnConfigText -Value $Old[$k]) -ceq (ConvertTo-PnConfigText -Value $New[$k])) { continue }
        [void]$out.Add([PSCustomObject]@{ Key = [string]$k; Old = $Old[$k]; New = $New[$k]; Live = ($script:PnLiveConfigKeys -contains $k) })
    }
    return @($out)
}

function Format-PnConfigChange {
    param([Parameter(Mandatory)][object]$Change)
    $scalar = { param($v) $null -eq $v -or ($v -isnot [System.Collections.IEnumerable]) -or ($v -is [string]) }
    if ($script:PnSecretConfigKeys -contains $Change.Key -or
        -not (& $scalar $Change.Old) -or -not (& $scalar $Change.New)) {
        return "$($Change.Key) (changed)"
    }
    return "$($Change.Key) $($Change.Old) -> $($Change.New)"
}

function Invoke-PnConfigReload {
    <#
        One check: at the top of a watcher tick, and at each phase boundary inside
        Invoke-PnBatchCycle. Mutates -Config in place and returns what it did:
        Applied (live keys now in force), NeedsRestart (changed, waiting for a restart), Rejected
        (this version of the file does not load and was reported).

        Each version of the file is judged ONCE, by content hash: a broken file is reported once,
        not every tick, and a restart-only change is named once per edit.

        NEVER throws. A reload that faults must not become a fault in the tick that called it.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$ConfigPath,
        [Parameter(Mandatory)][hashtable]$Config,
        [AllowNull()][object]$TransferSet = $null,
        [Parameter(Mandatory)][hashtable]$State
    )
    $result = [PSCustomObject]@{ Applied = @(); NeedsRestart = @(); Rejected = $false }
    try {
        $fp = Get-PnConfigFingerprint -Path $ConfigPath
        if ($null -eq $fp -or $fp -eq $State.Fingerprint) { return $result }

        $new = $null
        try { $new = Get-PnConfig -Path $ConfigPath -ErrorAction Stop }
        catch {
            # Settle, then look again: a torn read of a file mid-save loads fine a moment later.
            Start-Sleep -Milliseconds $script:PnConfigReloadSettleMs
            $again = Get-PnConfigFingerprint -Path $ConfigPath
            if ($null -eq $again -or $again -ne $fp) { return $result }   # still being written; next tick
            try { $new = Get-PnConfig -Path $ConfigPath -ErrorAction Stop }
            catch {
                $State.Fingerprint = $fp
                $result.Rejected = $true
                $why = $_.Exception.Message
                Write-PnLog -Config $Config -Level 'ERROR' -Event 'config' -Message (
                    "config.psd1 was edited but does not load: $why -- the watcher carries on with the " +
                    "settings it already has. Fix the file; it is checked again on every tick.")
                Add-PnPendingAlert -Config $Config -Message (
                    "config.psd1 was edited but does not load, so none of the edit is in force: $why")
                return $result
            }
        }
        $State.Fingerprint = $fp

        $changes = @(Get-PnConfigChange -Old $Config -New $new)
        if ($changes.Count -eq 0) { return $result }

        $live    = @($changes | Where-Object { $_.Live })
        $restart = @($changes | Where-Object { -not $_.Live })

        foreach ($c in $live) {
            $Config[$c.Key] = $new[$c.Key]
            # The copies transfers were built from. The set's own Config is -Config itself.
            if ($null -ne $TransferSet -and $TransferSet.PSObject.Properties['Cache'] -and
                $TransferSet.Cache -is [System.Collections.IDictionary]) {
                foreach ($t in @($TransferSet.Cache.Values)) {
                    if ($null -ne $t -and $t.PSObject.Properties['Config'] -and $t.Config -is [hashtable] -and
                        -not [object]::ReferenceEquals($t.Config, $Config)) {
                        $t.Config[$c.Key] = $new[$c.Key]
                    }
                }
            }
        }
        if ($live.Count -gt 0) {
            Write-PnLog -Config $Config -Level 'INFO' -Event 'config' -Message (
                'config reloaded: ' + ((@($live | ForEach-Object { Format-PnConfigChange -Change $_ })) -join ', '))
        }
        if ($restart.Count -gt 0) {
            $names = (@($restart | ForEach-Object { $_.Key })) -join ', '
            Write-PnLog -Config $Config -Level 'WARN' -Event 'config' -Message (
                "config.psd1 changed settings that only take effect when the watcher restarts: $names. " +
                "The watcher goes on using the values it started with. Restart it: pn-control.ps1 stop " +
                "(or stop -Phase, to come back sooner), then start.")
            Add-PnPendingAlert -Config $Config -Message (
                "config.psd1 changed settings that need a watcher restart to take effect: $names")
        }
        $result.Applied      = @($live | ForEach-Object { $_.Key })
        $result.NeedsRestart = @($restart | ForEach-Object { $_.Key })
        return $result
    }
    catch {
        try {
            Write-PnLog -Config $Config -Level 'WARN' -Event 'config' -Message "config reload check failed: $($_.Exception.Message)"
        }
        catch { }
        return $result
    }
}
