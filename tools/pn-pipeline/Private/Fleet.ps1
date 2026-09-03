# The fleet, as Seekr reports it. Design D11/D12/D17.
#
# PN holds NO per-stack configuration. Every source is built here from the
# registry: SshHost is derived from the row's base_url, the fingerprint is the
# host_key the stack declared in its own config.ini, and everything else is
# inherited from the one top-level connection block.
#
# The arrows are unchanged and none of them points at this box:
#   stacks --check-in/out--> Seekr
#   PN     --read fleet----> Seekr
#   PN     --SSH gather----> stacks
#   stacks ------X---------> PN        never

function Get-PnFleetCachePath {
    param([Parameter(Mandatory)][hashtable]$Config)
    # [IO.Path]::Combine, not Join-Path, for the same reason Get-PnConfig uses it:
    # Join-Path resolves the drive qualifier through the PowerShell provider and
    # throws when the drive is not mounted, which is a state a logon-triggered
    # scheduled task really starts in.
    return ([System.IO.Path]::Combine([string]$Config.StateDir, 'fleet-cache.json'))
}

function Get-PnFleet {
    <#
        One bounded GET, and a disk cache so a Seekr outage does not stop the
        pipeline.

        CACHE FACTS, NEVER DECISIONS. The registry read is a FACT that is
        merely stale when it comes off disk, and staleness is safe: a host
        wrongly believed present is simply gathered from, which is the drain
        path anyway. The retired set and the failure counter are DECISIONS and
        never come near this file -- a persisted decision outliving the thing
        it describes is the control.json hazard this codebase has already been
        bitten by.

        Returns Ok / Present / Departed / Disabled / Sources / FromCache / Error.
        `Ok` is $false on any tick the registry could not be read, and nothing
        downstream may conclude anything about membership on such a tick.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    $url = [string]$Config['SeekrUrl']
    if ([string]::IsNullOrWhiteSpace($url)) {
        return (New-PnFleetResult -Config $Config -Workers @() -Ok $false `
                                  -FromCache $false `
                                  -FailureReason 'SeekrUrl is not configured')
    }

    # BOUNDED. Invoke-RestMethod has no default timeout: a host that drops
    # packets costs ~22s a call and one that never answers blocks for ever.
    # This runs at the top of every Assemble.
    $timeout = [int]$Config['SeekrTimeoutSeconds']
    if ($timeout -le 0) { $timeout = 10 }

    $workers = $null
    $err = ''
    try {
        $response = Invoke-RestMethod -Uri ($url.TrimEnd('/') + '/downloader/workers') `
                                      -Method Get -TimeoutSec $timeout `
                                      -Headers @{ 'X-API-Key' = [string]$Config['SeekrApiKey'] }
        $workers = @($response.workers)
        Save-PnFleetCache -Config $Config -Workers $workers
    }
    catch {
        $err = [string]$_.Exception.Message
        $cache = Get-PnFleetCachePath -Config $Config
        if (Test-Path -LiteralPath $cache) {
            try {
                $raw = [string](Get-Content -LiteralPath $cache -Raw)
                $workers = @(ConvertFrom-Json -InputObject $raw)
                Write-PnLog -Config $Config -Level 'WARN' -Event 'fleet' `
                    -Message ("could not read the fleet from Seekr ($err); " +
                              "using the last known fleet from cache. Nothing " +
                              "is treated as departed or retired this tick.")
            }
            catch {
                $workers = $null
            }
        }
        if ($null -eq $workers) {
            Write-PnLog -Config $Config -Level 'WARN' -Event 'fleet' `
                -Message ("could not read the fleet from Seekr ($err) and " +
                          "there is no cache. No sources this tick.")
            return [PSCustomObject]@{ Ok = $false; Present = @()
                                      Departed = @(); Disabled = @(); Sources = @()
                                      FromCache = $false; Error = $err }
        }
        return (New-PnFleetResult -Config $Config -Workers $workers `
                                  -Ok $false -FromCache $true -FailureReason $err)
    }

    return (New-PnFleetResult -Config $Config -Workers $workers `
                              -Ok $true -FromCache $false -FailureReason '')
}

function Save-PnFleetCache {
    <#
        The registry read, as read. FACTS ONLY -- nothing derived, nothing
        decided. Task 14's regression guard asserts the retired set never
        reaches this file.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [AllowEmptyCollection()][array]$Workers
    )

    if (-not (Test-Path -LiteralPath $Config.StateDir)) {
        New-Item -ItemType Directory -Path $Config.StateDir -Force | Out-Null
    }

    # An empty fleet is a legitimate answer and must round-trip. `@() |
    # ConvertTo-Json` returns $null, which writes a zero-length file that then
    # throws on the way back in -- the same shape as the torn summary stamp.
    $json = '[]'
    if (@($Workers).Count -gt 0) {
        $json = ConvertTo-Json -InputObject @($Workers) -Depth 6
    }
    Write-PnFileAtomic -Path (Get-PnFleetCachePath -Config $Config) -Content $json
}

function New-PnFleetResult {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [AllowEmptyCollection()][array]$Workers,
        [bool]$Ok, [bool]$FromCache, [string]$FailureReason
    )

    $present  = New-Object System.Collections.ArrayList
    $departed = New-Object System.Collections.ArrayList
    $disabled = New-Object System.Collections.ArrayList
    $sources  = New-Object System.Collections.ArrayList
    $seen     = @{}

    foreach ($w in @($Workers)) {
        $name = [string]$w.name
        if ([string]::IsNullOrWhiteSpace($name)) { continue }

        if ([string]::IsNullOrWhiteSpace([string]$w.departed_at)) {
            [void]$present.Add($name)
        }
        else {
            [void]$departed.Add($name)
        }

        # NEVER A GATHER FILTER, and reported only so Assemble can say so out
        # loud. `enabled` is read in db.list_workers and db.upsert_worker and
        # nowhere on the claim path, so a disabled, paused or disk-gated stack
        # still holds completed albums only PN can move.
        if (-not [bool][int]$w.enabled) { [void]$disabled.Add($name) }

        # A Name BECOMES A DIRECTORY NAME -- albums stage under _src_<name>\ --
        # so the config-side rules apply unchanged to a name arriving from the
        # registry. SKIPPED rather than thrown, which is the one difference: a
        # config mistake is the operator's to fix before anything runs, while
        # one stack with a bad worker_name must not stop the rest of the fleet
        # being drained.
        $problem = Get-PnSourceNameProblem -Name $name -Seen $seen
        if (-not [string]::IsNullOrWhiteSpace($problem)) {
            Write-PnLog -Config $Config -Level 'WARN' -Event 'fleet' `
                -Message ("stack '$name' cannot be gathered from: $problem")
            continue
        }

        # An empty base_url is a row touch_worker created for a stack that
        # claimed before registering. It belongs on Seekr's panel -- an
        # unexpected stack is what an operator needs to see -- but there is no
        # address here to gather from.
        $baseUrl = [string]$w.base_url
        if ([string]::IsNullOrWhiteSpace($baseUrl)) { continue }

        $sshHost = $null
        try { $sshHost = ([uri]$baseUrl).Host } catch { $sshHost = $null }
        if ([string]::IsNullOrWhiteSpace($sshHost)) {
            Write-PnLog -Config $Config -Level 'WARN' -Event 'fleet' `
                -Message ("stack '$name' advertises '$baseUrl', which has no " +
                          "host. Fix [Seekr] advertise_url in its config.ini.")
            continue
        }

        # NO HOST KEY, NO GATHER. Connecting unpinned would defeat the
        # fingerprint check that exists precisely to stop PN's gather being
        # redirected to a machine of someone else's choosing.
        $hostKey = [string]$w.host_key
        if ([string]::IsNullOrWhiteSpace($hostKey)) {
            Write-PnLog -Config $Config -Level 'WARN' -Event 'fleet' `
                -Message ("stack '$name' has declared no SSH host key, so it " +
                          "cannot be gathered from. Set [Seekr] " +
                          "ssh_host_key_fingerprint in its config.ini -- get " +
                          "the value from '.\pn-pipeline.ps1 scan-hostkey " +
                          "-SshHost $sshHost'.")
            continue
        }

        $source = @{
            Name                  = $name
            SshHost               = $sshHost
            SshHostKeyFingerprint = $hostKey
            # NOT inherited, deliberately. Assert-PnConnectionConfig refuses a
            # config that states a fingerprint AND AcceptAnySshHostKey, and it
            # runs inside New-PnTransferSet -- so a top-level AcceptAnySshHostKey
            # left on would make every rebuild throw and take the watcher down,
            # over a fleet whose fingerprints are perfectly good.
            AcceptAnySshHostKey   = $false
        }
        # Inherit everything the operator wrote once at the top level --
        # including CompletedPath, which is standardised across the fleet.
        foreach ($k in $script:PnConnectionKeys) {
            if (-not $source.ContainsKey($k) -and $Config.ContainsKey($k)) {
                $source[$k] = $Config[$k]
            }
        }
        if (-not $source.ContainsKey('CompletedPath') -and
            $Config.ContainsKey('CompletedPath')) {
            $source['CompletedPath'] = [string]$Config['CompletedPath']
        }

        $source = Merge-PnSourceOverride -Config $Config -Source $source

        # Checked AFTER the override, because an override may be where it came
        # from. Without a CompletedPath there is no directory to enumerate, and
        # a source built without one would enumerate whatever the transfer
        # happened to default to -- a silent wrong answer rather than a loud
        # missing one.
        if ([string]::IsNullOrWhiteSpace([string]$source['CompletedPath'])) {
            Write-PnLog -Config $Config -Level 'WARN' -Event 'fleet' `
                -Message ("stack '$name' has no CompletedPath and there is no " +
                          "top-level CompletedPath to inherit, so it cannot be " +
                          "gathered from.")
            continue
        }

        $seen[$name.ToLowerInvariant()] = $true
        [void]$sources.Add($source)
    }

    return [PSCustomObject]@{
        Ok        = $Ok
        Present   = @($present)
        Departed  = @($departed)
        Disabled  = @($disabled)
        Sources   = @($sources)
        FromCache = $FromCache
        Error     = $FailureReason
    }
}

function Merge-PnSourceOverride {
    <#
        An optional per-stack escape hatch, and the reason it exists:
        deriving SshHost from base_url couples PN's SSH target to Soularr's
        API address. That holds on this deployment -- the container publishes
        on the host's tailnet IP -- and it breaks the day a stack's Soularr
        sits behind a reverse proxy or on another interface.

        So a config `Sources` entry matching this Name overrides any key it
        states. It is NOT a switch and NOT a filter: a Sources block for a
        stack Seekr does not report produces no source at all, because the
        registry decides membership and this only decides details.

        Reads $Config.SourceOverrides, NOT $Config.Sources. Get-PnConfig moves
        the file's `Sources` there for a registry-driven config, because
        $Config.Sources is the LIVE INVENTORY at runtime -- Start-PnPipeline
        writes the fleet into it every time the fleet changes. Reading the
        overrides from the same key would make each tick's sources the next
        tick's overrides, and a stack whose advertise_url moved would be
        pinned to its old address for ever by its own stale entry.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config,
          [Parameter(Mandatory)][hashtable]$Source)

    if (-not $Config.ContainsKey('SourceOverrides')) { return $Source }
    foreach ($o in @($Config['SourceOverrides'])) {
        $over = [hashtable]$o
        if ([string]$over['Name'] -ne [string]$Source['Name']) { continue }
        foreach ($k in $over.Keys) {
            if ($k -eq 'Name') { continue }
            $Source[$k] = $over[$k]
        }
    }
    return $Source
}

function Get-PnFleetSignature {
    <#
        What the transfer set was built FROM. When this changes, the set must
        be disposed and rebuilt; when it does not, the pinned scan sessions are
        kept, which is the whole reason the set is built once per run.

        COVERS EVERY FIELD A TRANSFER IS BUILT FROM, not just the names. A
        name-only signature misses a stack whose advertise_url moved: same
        stack, same name, different machine -- and PN would go on gathering
        from the old address through a stale pinned session until someone
        restarted the watcher.

        Order-insensitive: the registry sorts by name but a cache round-trip
        need not, and rebuilding the world because a list arrived in a
        different order is pure cost.
    #>
    [CmdletBinding()]
    param([AllowEmptyCollection()][array]$Sources)

    $parts = @(@($Sources) | ForEach-Object {
        '{0}|{1}|{2}|{3}|{4}|{5}' -f $_.Name, $_.SshHost, $_.SshPort,
                                     $_.SshUser, $_.CompletedPath,
                                     $_.SshHostKeyFingerprint
    } | Sort-Object)
    return ($parts -join "`n")
}
