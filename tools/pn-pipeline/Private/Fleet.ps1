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

        Returns Ok / Present / Departed / Disabled / Rclone / Sources / RcloneSources /
        FromCache / Error.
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
    }
    catch {
        $err = [string]$_.Exception.Message
        $cache = Get-PnFleetCachePath -Config $Config
        if (Test-Path -LiteralPath $cache) {
            try {
                $raw = [string](Get-Content -LiteralPath $cache -Raw)
                # ASSIGNED FIRST, THEN WRAPPED, and the two lines cannot be folded
                # into one. ConvertFrom-Json does NOT enumerate: it writes a parsed
                # JSON array to the pipeline as ONE object. So
                # `@(ConvertFrom-Json ...)` collects a single item and hands back an
                # array whose only element is the whole array, while
                # `$p = ConvertFrom-Json ...; @($p)` sees an Object[] and leaves it
                # alone.
                #
                # MEASURED against the live registry, 2026-09-04. It bites at TWO
                # workers and not at one -- ConvertTo-Json writes a single-element
                # array as a bare object, which round-trips correctly -- so a
                # one-worker test fixture cannot see it and a real fleet always can.
                # The effect was that every cache fallback threw, which is D17's
                # fail-OPEN failing closed in precisely the outage it exists for.
                $parsed  = ConvertFrom-Json -InputObject $raw
                $workers = @($parsed)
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
                                      Departed = @(); Disabled = @(); Rclone = @(); Sources = @()
                                      RcloneSources = @()
                                      FromCache = $false; Error = $err }
        }
        return (New-PnFleetResult -Config $Config -Workers $workers `
                                  -Ok $false -FromCache $true -FailureReason $err)
    }

    # SAVED OUTSIDE THE READ'S try, and this is not tidying. Inside it, a failure
    # WRITING the cache -- unwritable StateDir, a full disk -- was caught by the
    # handler for a failure READING Seekr. A successful registry read then landed in
    # the catch: the live worker list was thrown away, the stale cache substituted,
    # the log said "could not read the fleet from Seekr (<file write error>)", and the
    # result carried Ok = $false.
    #
    # That last part is what made it more than a bad message. Update-PnFleetDisposition
    # returns early on -not Ok, so for as long as the disk problem lasted NO departed
    # host was ever drained, retired or counted -- silently, with the operator pointed
    # at a Seekr that was answering perfectly.
    #
    # A cache we could not write is a cache that is merely older. It costs the next
    # outage its fallback and nothing else, so it must not disturb THIS tick's facts.
    try { Save-PnFleetCache -Config $Config -Workers $workers }
    catch {
        Write-PnLog -Config $Config -Level 'WARN' -Event 'fleet' `
            -Message ("read the fleet from Seekr but could not write the cache at " +
                      "$(Get-PnFleetCachePath -Config $Config): " +
                      "$($_.Exception.Message). This tick is unaffected; a later " +
                      "Seekr outage will have no cache to fall back on.")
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

function Get-PnOverflowKey {
    <#
        The identity of an overflow storage box: host-key digest + normalised path.

        NOT THE HOST NAME. One box can be a tailnet IP to one stack and a name to
        another; keyed on the name, PN would build two sources over one directory.
        Soularr computes the SAME key for its status (offload.overflow_key), and the
        parity vector in FleetOverflow.Tests.ps1 is repeated in Soularr's tests.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][AllowEmptyString()][string]$HostKey,
          [Parameter(Mandatory)][AllowEmptyString()][string]$Path)
    $tokens = @($HostKey.Trim() -split '\s+' | Where-Object { $_ })
    $digest = ''
    if ($tokens.Count -gt 0) { $digest = [string]$tokens[$tokens.Count - 1] }
    if ($digest.StartsWith('SHA256:')) { $digest = $digest.Substring(7) }
    return "$digest|$(Get-PnOverflowPathNormal -Path $Path)"
}

function ConvertTo-PnWinScpFingerprint {
    <#
        A stack-declared host key in the form WinSCP accepts. WinSCP's form has no
        'SHA256:' before the digest -- it is what scan-hostkey prints (ScanFingerprint
        'SHA-256') -- and WinSCPnet 1.15's pattern REJECTS 'ssh-ed25519 255 SHA256:<d>'
        (measured 2026-09-27). Soularr's docs once suggested exactly that form, so a
        stack or overflow declaration may still carry it.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][AllowEmptyString()][string]$Fingerprint)
    return ($Fingerprint.Trim() -replace '\sSHA256:', ' ')
}

function Get-PnOverflowPathNormal {
    # One spelling per path: no doubled slashes, no trailing slash (the root stays '/').
    [CmdletBinding()]
    param([Parameter(Mandatory)][AllowEmptyString()][string]$Path)
    $p = $Path.Trim()
    while ($p.Contains('//')) { $p = $p.Replace('//', '/') }
    if ($p.Length -gt 1) { $p = $p.TrimEnd('/') }
    return $p
}

function Test-PnOverflowAllowed {
    <#
        True when the operator listed this box in OverflowBoxes (final review I4).

        The box is the STACK's declaration, and PN connects to it with its OWN key and
        claims, pulls and deletes there -- so a compromised stack could otherwise point
        PN at any host its key opens, the music server included. Host (any case), user
        and normalised path must all match one entry, and the port too when the entry
        states one. No entry, or no OverflowBoxes at all, allows nothing: fail closed.
        An exact match, never a prefix: '/home/overflow/..' is not '/home/overflow'.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config,
          [Parameter(Mandatory)][AllowEmptyString()][string]$OvHost,
          [Parameter(Mandatory)][AllowEmptyString()][string]$User,
          [Parameter(Mandatory)][AllowEmptyString()][string]$Path,
          [int]$Port = 0)
    $path = Get-PnOverflowPathNormal -Path $Path
    foreach ($e in @($Config['OverflowBoxes'])) {
        if ($e -isnot [hashtable]) { continue }
        if (-not [string]::Equals(([string]$e['Host']).Trim(), $OvHost.Trim(),
                                  [StringComparison]::OrdinalIgnoreCase)) { continue }
        if (-not [string]::Equals(([string]$e['User']).Trim(), $User.Trim(),
                                  [StringComparison]::Ordinal)) { continue }
        if (-not [string]::Equals((Get-PnOverflowPathNormal -Path ([string]$e['Path'])), $path,
                                  [StringComparison]::Ordinal)) { continue }
        if ($e.ContainsKey('Port') -and [int]$e['Port'] -ne $Port) { continue }
        return $true
    }
    return $false
}

function Get-PnOverflowSourceName {
    <#
        A stable source Name for an overflow box. STABLE ACROSS RUNS because a Name
        scopes the _src_<name> staging directory and is recorded on every album in a
        manifest; a name that changed between ticks would orphan a batch in flight.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Key)
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $bytes = $sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($Key))
    }
    finally { $sha.Dispose() }
    $hex = -join ($bytes | ForEach-Object { $_.ToString('x2') })
    return ('ovf-' + $hex.Substring(0, 8))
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
    $rclone   = New-Object System.Collections.ArrayList
    $sources  = New-Object System.Collections.ArrayList
    $rcloneSources = New-Object System.Collections.ArrayList
    $seen     = @{}

    foreach ($w in @($Workers)) {
        $name = [string]$w.name
        if ([string]::IsNullOrWhiteSpace($name)) { continue }

        # [Offload] mode = rclone: the stack's own rclone move empties it to a box
        # PN never sees, and the operator wants PN to leave such a stack alone. Not
        # in Sources, and not Present or Departed either, so it is never drained or
        # retired. Its source is still BUILT, into RcloneSources, for one reason: a
        # batch already in flight from it when it switched still has to pull and
        # commit there (Get-PnWorkingSources). Built quietly -- such a stack may well
        # have no PN host key -- so none of the warnings below is said for it. A row
        # with no offload_mode comes from a Seekr older than the column and is
        # gathered as before.
        $isRclone = ([string]$w.offload_mode -eq 'rclone')
        if ($isRclone) {
            [void]$rclone.Add($name)
        }
        elseif ([string]::IsNullOrWhiteSpace([string]$w.departed_at)) {
            [void]$present.Add($name)
        }
        else {
            [void]$departed.Add($name)
        }

        # NEVER A GATHER FILTER, and reported only so Assemble can say so out
        # loud. `enabled` is read in db.list_workers and db.upsert_worker and
        # nowhere on the claim path, so a disabled, paused or disk-gated stack
        # still holds completed albums only PN can move.
        if (-not $isRclone -and -not [bool][int]$w.enabled) { [void]$disabled.Add($name) }

        # A Name BECOMES A DIRECTORY NAME -- albums stage under _src_<name>\ --
        # so the config-side rules apply unchanged to a name arriving from the
        # registry. SKIPPED rather than thrown, which is the one difference: a
        # config mistake is the operator's to fix before anything runs, while
        # one stack with a bad worker_name must not stop the rest of the fleet
        # being drained.
        $problem = Get-PnSourceNameProblem -Name $name -Seen $seen
        if (-not [string]::IsNullOrWhiteSpace($problem)) {
            if (-not $isRclone) {
                Write-PnLog -Config $Config -Level 'WARN' -Event 'fleet' `
                    -Message ("stack '$name' cannot be gathered from: $problem")
            }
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
            if (-not $isRclone) {
                Write-PnLog -Config $Config -Level 'WARN' -Event 'fleet' `
                    -Message ("stack '$name' advertises '$baseUrl', which has no " +
                              "host. Fix [Seekr] advertise_url in its config.ini.")
            }
            continue
        }

        # NO HOST KEY, NO GATHER. Connecting unpinned would defeat the
        # fingerprint check that exists precisely to stop PN's gather being
        # redirected to a machine of someone else's choosing.
        $hostKey = [string]$w.host_key
        if ([string]::IsNullOrWhiteSpace($hostKey)) {
            if (-not $isRclone) {
                Write-PnLog -Config $Config -Level 'WARN' -Event 'fleet' `
                    -Message ("stack '$name' has declared no SSH host key, so it " +
                              "cannot be gathered from. Set [Seekr] " +
                              "ssh_host_key_fingerprint in its config.ini -- get " +
                              "the value from '.\pn-pipeline.ps1 scan-hostkey " +
                              "-SshHost $sshHost'.")
            }
            continue
        }

        $source = @{
            Name                  = $name
            SshHost               = $sshHost
            SshHostKeyFingerprint = (ConvertTo-PnWinScpFingerprint -Fingerprint $hostKey)
            # NOT inherited, deliberately. Assert-PnConnectionConfig refuses a
            # config that states a fingerprint AND AcceptAnySshHostKey, and it
            # runs inside New-PnTransferSet -- so a top-level AcceptAnySshHostKey
            # left on would make every rebuild throw and take the watcher down,
            # over a fleet whose fingerprints are perfectly good.
            AcceptAnySshHostKey   = $false
            # A download stack. Overflow boxes below are tier 1 (Get-PnSourceTier).
            Tier                  = 0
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
            if (-not $isRclone) {
                Write-PnLog -Config $Config -Level 'WARN' -Event 'fleet' `
                    -Message ("stack '$name' has no CompletedPath and there is no " +
                              "top-level CompletedPath to inherit, so it cannot be " +
                              "gathered from.")
            }
            continue
        }

        $seen[$name.ToLowerInvariant()] = $true
        if ($isRclone) { [void]$rcloneSources.Add($source) }
        else { [void]$sources.Add($source) }
    }

    # OVERFLOW STORAGE BOXES (overflow offload spec section 5). One source per
    # DISTINCT box, from EVERY row that declares one -- departed rows included,
    # because a box still holds albums after its stack has gone. Tier 1: selection
    # takes them only when the stacks cannot fill a batch. Never in
    # Present/Departed, so the drain and retirement rules, which are about stacks,
    # never apply to a box.
    $boxes = @{}
    foreach ($w in @($Workers)) {
        $ovHost = [string]$w.overflow_host
        if ([string]::IsNullOrWhiteSpace($ovHost)) { continue }
        $wname  = [string]$w.name
        $ovKey  = [string]$w.overflow_host_key
        $ovPath = [string]$w.overflow_path
        if ([string]::IsNullOrWhiteSpace($ovKey) -or [string]::IsNullOrWhiteSpace($ovPath)) {
            Write-PnLog -Config $Config -Level 'WARN' -Event 'fleet' -Message (
                "stack '$wname' declares an overflow box with no host key or path, " +
                "so it cannot be gathered from. Check [Offload] in its config.ini.")
            continue
        }
        # BEFORE the dedupe below: a refused declaration must not take the key of
        # the genuine box and push the allowed declaration out.
        $ovUser = [string]$w.overflow_user
        $ovPort = 0
        if ($null -ne $w.overflow_port) { $ovPort = [int]$w.overflow_port }
        if (-not (Test-PnOverflowAllowed -Config $Config -OvHost $ovHost -User $ovUser `
                                         -Path $ovPath -Port $ovPort)) {
            Write-PnLog -Config $Config -Level 'WARN' -Event 'fleet' -Message (
                "stack '$wname' declares overflow box $ovUser@${ovHost}:$ovPort $ovPath, " +
                "which is not in this config's OverflowBoxes, so it is not gathered from. " +
                "If it is yours, add @{ Host = '$ovHost'; User = '$ovUser'; Path = '$ovPath' } " +
                "to OverflowBoxes and restart the watcher.")
            continue
        }
        $key = Get-PnOverflowKey -HostKey $ovKey -Path $ovPath
        if ($boxes.ContainsKey($key)) { continue }
        $boxes[$key] = $true

        $name = Get-PnOverflowSourceName -Key $key
        $problem = Get-PnSourceNameProblem -Name $name -Seen $seen
        if (-not [string]::IsNullOrWhiteSpace($problem)) {
            Write-PnLog -Config $Config -Level 'WARN' -Event 'fleet' `
                -Message ("overflow box of '$wname' cannot be gathered from: $problem")
            continue
        }

        # The dedupe key above already reads either spelling.
        $winscpKey = ConvertTo-PnWinScpFingerprint -Fingerprint $ovKey
        $source = @{
            Name                  = $name
            SshHost               = $ovHost
            SshUser               = [string]$w.overflow_user
            SshHostKeyFingerprint = $winscpKey
            AcceptAnySshHostKey   = $false
            CompletedPath         = $ovPath
            Tier                  = 1
            OverflowKey           = $key
        }
        $port = 0
        if ($null -ne $w.overflow_port) { $port = [int]$w.overflow_port }
        if ($port -gt 0) { $source['SshPort'] = $port }
        # Everything else -- SshKeyPath above all -- is PN's own (spec O9). EXCEPT
        # two keys, because the host is the STACK's choice (final review I4): a
        # password would be sent to it, and a WinSCP saved session would replace
        # the host altogether.
        foreach ($k in $script:PnConnectionKeys) {
            if (@('SshPassword', 'DownloadSession') -contains $k) { continue }
            if (-not $source.ContainsKey($k) -and $Config.ContainsKey($k)) {
                $source[$k] = $Config[$k]
            }
        }
        $source = Merge-PnSourceOverride -Config $Config -Source $source

        # No key of PN's own to offer (a DownloadSession-only config, whose session
        # cannot serve a host the stack chose): skip the box, loudly. A source with
        # no credentials would fail New-PnTransferSet's up-front validation and
        # stop the watcher over one stack's declaration.
        if ([string]::IsNullOrWhiteSpace([string]$source['SshKeyPath']) -and
            [string]::IsNullOrWhiteSpace([string]$source['SshPassword'])) {
            Write-PnLog -Config $Config -Level 'WARN' -Event 'fleet' -Message (
                "overflow box of '$wname' ($ovHost) cannot be gathered from: this " +
                "config has no SshKeyPath to offer it. Set SshKeyPath, or a Sources " +
                "override for '$name'.")
            continue
        }

        $seen[$name.ToLowerInvariant()] = $true
        [void]$sources.Add($source)
    }

    # Said once per change rather than every Assemble: it is the operator's choice,
    # not a fault.
    $said = (@($rclone) | Sort-Object) -join ', '
    if ($said -ne [string]$script:PnRcloneLogged) {
        $script:PnRcloneLogged = $said
        if ($said) {
            Write-PnLog -Config $Config -Level 'INFO' -Event 'fleet' -Message (
                "not gathering from $said ([Offload] mode = rclone): each stack's " +
                "own rclone move empties it.")
        }
    }

    return [PSCustomObject]@{
        Ok        = $Ok
        Present   = @($present)
        Departed  = @($departed)
        Disabled  = @($disabled)
        Rclone    = @($rclone)
        Sources   = @($sources)
        RcloneSources = @($rcloneSources)
        FromCache = $FromCache
        Error     = $FailureReason
    }
}

function Get-PnWorkingSources {
    <#
        The sources to build transfers from: the fleet's, plus any stack in
        [Offload] mode = rclone that the batch in flight still names.

        A stack that switches to rclone while PN holds claims there must not vanish
        under that batch: Pull would skip it ("No download source named ..."), its
        albums would never be committed, and they would sit in its .pn-claim for
        good. Kept until the batch is done, then gone -- Assemble runs only with no
        batch in flight, so no NEW batch ever takes from such a stack. The reserved
        retry source is never in the fleet and needs no keeping.

        An rclone stack's source is built QUIETLY (New-PnFleetResult), so one the batch
        still needs but that could not be built -- it dropped its PN host key, say -- is
        said HERE, once per batch, given a -Config to log with: otherwise its Pull fails
        with nothing but "No download source named ..." to go on.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][object]$Fleet, [object]$Manifest, [hashtable]$Config)

    $out = @($Fleet.Sources)
    if ($null -eq $Manifest -or -not $Fleet.PSObject.Properties['RcloneSources']) { return $out }
    $named = @{}
    foreach ($a in @($Manifest.Albums)) { $named[(Get-PnAlbumSource -Album $a)] = $true }
    $built = @{}
    foreach ($s in @($Fleet.RcloneSources)) {
        $built[[string]$s.Name] = $true
        if ($named.ContainsKey([string]$s.Name)) { $out += $s }
    }
    $unbuilt = @(@($Fleet.Rclone) | Where-Object {
        $named.ContainsKey([string]$_) -and -not $built.ContainsKey([string]$_) } | Sort-Object)
    $key = "$($Manifest.BatchId)|$($unbuilt -join ',')"
    if ($unbuilt.Count -gt 0 -and $null -ne $Config -and $key -ne [string]$script:PnUnbuiltLogged) {
        $script:PnUnbuiltLogged = $key
        Write-PnLog -Config $Config -Level 'WARN' -Event 'fleet' -Batch $Manifest.BatchId -Message (
            "batch $($Manifest.BatchId) still has albums on $($unbuilt -join ', '), which " +
            "switched to [Offload] mode = rclone, but no source could be built for it: it " +
            "needs its [Seekr] advertise_url and ssh_host_key_fingerprint until this batch " +
            "is done. Until then its Pull cannot reach it.")
    }
    return $out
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

# ---------------------------------------------------------------------------------------
# The retired set, and the failure counter. D14 as amended by spec 14.5.
#
# WHY IN MEMORY. A persisted retirement outlives the thing it describes: it would
# survive the stack's return and strand it silently. This codebase has already been
# bitten by exactly that -- control.json re-triggering a run on restart. A watcher
# restart forgets the set and costs ONE listing per departed host, which is one retry
# rather than repeated retrying, and is the right price. PN logs a retirement when it
# happens, so a restart is not a silent period in which a drained host merely looks
# forgotten.
#
# CACHE FACTS, NEVER DECISIONS (D17). Both of these are decisions and neither ever
# reaches fleet-cache.json. Fleet.Tests.ps1 asserts it.

function Get-PnRetired {
    # name -> 'drained' | 'unconfirmed'.
    if ($null -eq $script:PnRetired) { $script:PnRetired = @{} }
    return $script:PnRetired
}

function Set-PnRetired {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][ValidateSet('drained','unconfirmed')][string]$Reason
    )
    (Get-PnRetired)[$Name] = $Reason
}

function Clear-PnRetired {
    $script:PnRetired      = @{}
    $script:PnListFailures = @{}
}

function Get-PnListFailures {
    if ($null -eq $script:PnListFailures) { $script:PnListFailures = @{} }
    return $script:PnListFailures
}

function Sync-PnRetired {
    <#
        A name Seekr reports PRESENT is no longer retired, and its failure counter is
        forgotten.

        THE ONE WAY BACK IN, and it carries an explicit statement from the fleet
        rather than a timer: starting the stack is the operator gesture that means
        "this host is mine again". A retired host is never contacted again until that
        happens -- no probe, no periodic re-check. The reasoning is operational rather
        than about albums: a host that has left the fleet may be serving a different
        purpose, and its SSH keys may have been withdrawn.
    #>
    [CmdletBinding()]
    param([AllowEmptyCollection()][string[]]$Present)

    $retired  = Get-PnRetired
    $failures = Get-PnListFailures
    foreach ($n in @($Present)) {
        if ($retired.ContainsKey($n))  { $retired.Remove($n) }
        if ($failures.ContainsKey($n)) { $failures.Remove($n) }
    }
}

function Update-PnFleetDisposition {
    <#
        What this Assemble learned about each DEPARTED source, and what it says.

        The rule, whole:

            answered and empty  -> retired[name] = 'drained'   INFO, once
            answered with units -> failures[name] = 0          INFO, draining
            failed to list      -> failures[name]++
                                   2nd consecutive -> retired[name] = 'unconfirmed'  WARN
            never visited       -> nothing at all

        A SUCCESSFUL, EMPTY ENUMERATION IS THE ONLY EVIDENCE OF DRAINED. Unreachable
        is not empty, and reading it as empty retires a stack with albums still on its
        disk -- the one irreversible outcome in this design.

        RETIRED ON THE SECOND CONSECUTIVE FAILURE, not the first, because of an
        asymmetry the one-failure rule did not address: a PRESENT host that fails to
        list is retried every Assemble indefinitely, while a DEPARTED one would be
        forgotten permanently -- and which of the two a stack is depends on whether a
        best-effort check-out happened to arrive. So the stack that shut down CLEANLY
        was the one where a single blip abandoned its albums for good. The counter is
        per-name, in memory, and reset by any successful listing.

        A TICK THAT COULD NOT READ THE REGISTRY CONCLUDES NOTHING. $Fleet.Ok false
        means the read failed and this tick's sources came off the cache or from the
        set already in hand; no source is departed, drained or retired on the strength
        of a read that did not happen.

        FOUR SENTENCES, deliberately not folded into Assemble's existing "skipped N
        unreachable source(s)" vocabulary. A departed host that does not answer is
        EXPECTED, and warning about it in the same words is how the warning that
        matters stops being read.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [object]$Fleet,
        [Parameter(Mandatory)][object]$Picked
    )

    # No registry, nothing to conclude. Every single-host and hand-written-inventory
    # deployment lands here and behaves exactly as it did before chunk 5.
    if ($null -eq $Fleet) { return }

    # Said even on a failed read, because it is a fact about Seekr's own state that
    # was true when the row was last seen, and an operator reading "disabled" beside a
    # source name will otherwise assume it was skipped and go looking for albums they
    # think were stranded.
    $disabled = @()
    if ($Fleet.PSObject.Properties['Disabled']) { $disabled = @($Fleet.Disabled) }
    if ($disabled.Count -gt 0) {
        Write-PnLog -Config $Config -Level 'INFO' -Event 'fleet' -Message (
            "$(($disabled -join ', ')) disabled in Seekr, and still gathering from " +
            "it. Being disabled does not stop a stack downloading -- it only stops " +
            "Seekr sending it work -- so it still holds completed albums only PN " +
            "can move.")
    }

    if (-not $Fleet.Ok) { return }

    $retired  = Get-PnRetired
    $failures = Get-PnListFailures

    $empty    = @()
    if ($Picked.PSObject.Properties['EmptySources']) { $empty = @($Picked.EmptySources) }
    $unanswered = @($Picked.SkippedSources)
    if ($Picked.PSObject.Properties['FaultedSources']) {
        $unanswered = $unanswered + @($Picked.FaultedSources)
    }
    # WHICH SOURCES WERE ACTUALLY REACHED. Without this, "answered with albums" and
    # "never visited because the batch filled first" are indistinguishable from the
    # outside -- and they are different things: the first is a successful listing that
    # must reset the failure counter, the second taught PN nothing at all and must
    # leave every counter exactly as it was.
    #
    # A $Picked from something that does not report it -- an older fake, a caller
    # outside this module -- falls back to the conservative reading: anything that did
    # not visibly fail is treated as having answered, which can only ever cost an
    # extra listing, never an early retirement.
    $answered = $null
    if ($Picked.PSObject.Properties['AnsweredSources']) {
        $answered = @($Picked.AnsweredSources)
    }

    foreach ($name in @($Fleet.Departed)) {
        if ($retired.ContainsKey($name)) { continue }

        if ($unanswered -contains $name) {
            $n = 0
            if ($failures.ContainsKey($name)) { $n = [int]$failures[$name] }
            $n++
            $failures[$name] = $n

            if ($n -lt 2) {
                # INFO, not WARN. A departed host that does not answer is the expected
                # case -- the machine went away with the container -- and one more
                # listing settles it.
                Write-PnLog -Config $Config -Level 'INFO' -Event 'fleet' -Message (
                    "'$name' has departed and could not be listed; trying once more " +
                    "before retiring it.")
                continue
            }

            Set-PnRetired -Name $name -Reason 'unconfirmed'
            Write-PnLog -Config $Config -Level 'WARN' -Event 'fleet' -Message (
                "'$name' has departed and could not be listed twice running, so it " +
                "is retired UNCONFIRMED: it may still hold albums. Check it before " +
                "decommissioning. Starting the stack again is all it takes to put it " +
                "back on the drain list.")
            continue
        }

        if ($empty -contains $name) {
            # THE ONLY EVIDENCE OF DRAINED there is.
            Set-PnRetired -Name $name -Reason 'drained'
            if ($failures.ContainsKey($name)) { $failures.Remove($name) }
            Write-PnLog -Config $Config -Level 'INFO' -Event 'fleet' -Message (
                "'$name' has departed and is drained -- nothing left in its " +
                "completed directory. It will not be contacted again, and its Seekr " +
                "row can now be deleted.")
            continue
        }

        # NEVER VISITED. The batch filled and the loop broke before reaching it, so
        # nothing was learned -- and "not looked at" must never read as "empty", nor
        # as a successful listing that clears a failure. Silence is the whole of the
        # correct behaviour here.
        $wasAnswered = $true
        if ($null -ne $answered) { $wasAnswered = ($answered -contains $name) }
        if (-not $wasAnswered) { continue }

        # It answered, and it had albums. This is THE DRAIN -- indistinguishable from
        # ordinary gathering except in what this line says, and it is the whole reason
        # departure is a state rather than a delete.
        if ($failures.ContainsKey($name)) { $failures.Remove($name) }
        Write-PnLog -Config $Config -Level 'INFO' -Event 'fleet' -Message (
            "draining '$name': it has departed and still has albums.")
    }
}
