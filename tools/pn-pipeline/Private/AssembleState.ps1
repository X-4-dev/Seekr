<#
    What the last Assemble concluded, kept for `status` and `watch`.

    Both views used to infer it from the NEWEST LOG LINE. Idle is logged once per reason
    (see Start-PnPipeline), and every tick after it logs `enumerating` first, so the idle line
    was buried within one poll interval: on 2026-09-17 X-4 showed "assembling, or waiting for
    work at the source" while another box held every album on its stacks. A log file also rolls
    over at midnight, taking the line with it.

    So the watcher writes every Assemble outcome here, every tick, logged or not. It is a
    record of the last check, not a claim about now: the views always show how old it is.
#>

function Get-PnAssembleStatePath {
    param([Parameter(Mandatory)][hashtable]$Config)
    return ([System.IO.Path]::Combine($Config.StateDir, 'assemble.json'))
}

function Write-PnAssembleState {
    <#
        NEVER throws: it runs in the watcher's tick, where failing to write a diagnostic must
        not disturb the work. Same rule as Write-PnHeartbeat.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Result,
        [Parameter(Mandatory)][datetime]$Now
    )
    try {
        if (-not (Test-Path -LiteralPath $Config.StateDir)) {
            New-Item -ItemType Directory -Path $Config.StateDir -Force -ErrorAction Stop | Out-Null
        }
        $key = ''
        if ($Result.PSObject.Properties['Key']) { $key = [string]$Result.Key }
        $body = [PSCustomObject]@{
            Outcome    = [string]$Result.Outcome
            Key        = $key
            Message    = [string]$Result.Message
            CheckedUtc = $Now.ToUniversalTime().ToString('o')
        } | ConvertTo-Json -Depth 3
        # Atomic: `status` and `watch` read this from another process.
        Write-PnFileAtomic -Path (Get-PnAssembleStatePath -Config $Config) -Content $body
    }
    catch {
        Write-Verbose "assemble state write failed: $($_.Exception.Message)"
    }
}

function Read-PnAssembleState {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    try {
        $raw = Read-PnFileWithRetry -Path (Get-PnAssembleStatePath -Config $Config)
        if ([string]::IsNullOrWhiteSpace($raw)) { return $null }
        return ($raw | ConvertFrom-Json -ErrorAction Stop)
    }
    catch { return $null }
}

function Get-PnIdleView {
    <#
        Pure: a `status` result and a clock in, what to say about a box with no batch out.

        Kind is 'claimed' (another pipeline holds what is left; Holders names it), 'empty',
        or 'failing' (Message says why). $null when there is an active batch or no recorded
        Assemble -- the caller falls back to what it said before. Age is how long ago the
        check was, formatted like the rest of the watch view.

        ONE implementation for `status` and `watch`, so they cannot drift into two answers.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][object]$Status,
        [Parameter(Mandatory)][datetime]$Now
    )

    if ($Status.BatchId) { return $null }
    if (-not $Status.PSObject.Properties['AssembleOutcome']) { return $null }
    $outcome = [string]$Status.AssembleOutcome
    if ([string]::IsNullOrWhiteSpace($outcome) -or $outcome -eq 'ok') { return $null }

    $age = ''; $secs = $null
    try {
        # A UTC 'o' string parses to a LOCAL DateTime holding the right instant -- convert
        # before subtracting, the trap the watch view and the heartbeat both hit.
        $secs = [math]::Max(($Now.ToUniversalTime() - ([datetime]$Status.AssembleCheckedUtc).ToUniversalTime()).TotalSeconds, 0)
        $age = Format-PnDuration -Seconds $secs
    }
    catch { $age = ''; $secs = $null }

    $message = [string]$Status.AssembleMessage
    $kind = 'empty'; $holders = ''
    if ($outcome -ne 'idle') { $kind = 'failing' }
    # The Key says which idle it is; the holders come from the Message, whose wording
    # Invoke-PnAssemblePhase owns.
    elseif (([string]$Status.AssembleKey).StartsWith('claimed:') -and
            $message -match 'another pipeline has not claimed: (.+)$') {
        $kind = 'claimed'; $holders = $Matches[1]
    }
    # Selected, then lost every claim to a faster pipeline. Not "nothing at the source":
    # the stacks had work and another box took it. No holder names, so the message stands in.
    elseif ([string]$Status.AssembleKey -eq 'lost') {
        $kind = 'claimed'; $holders = $message
    }
    return [PSCustomObject]@{ Kind = $kind; Holders = $holders; Message = $message; Age = $age; AgeSeconds = $secs }
}
