function Get-PnConfig {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Path)

    if (-not (Test-Path -LiteralPath $Path)) {
        throw "Config file not found: $Path"
    }

    # -ErrorAction Stop on the CALL, not a preference: Import-PowerShellDataFile is a script
    # function in another module, which does not see this one's preference. Without it a file
    # that does not parse writes an error, returns nothing, and the reason reported is "You
    # cannot call a method on a null-valued expression" from the line below.
    $raw = Import-PowerShellDataFile -LiteralPath $Path -ErrorAction Stop

    # Keys required whichever connection shape the file uses. CompletedPath and
    # MusicDownloadPath moved into Sources/Destination and are checked there, by
    # Resolve-PnSourceTopology, which knows which shape it is looking at.
    $required = @(
        'Root', 'PnExePath', 'PnInputDir', 'PnOutputDir', 'NtfyUrl'
    )
    foreach ($key in $required) {
        if (-not $raw.ContainsKey($key) -or [string]::IsNullOrWhiteSpace([string]$raw[$key])) {
            throw "Config is missing required key: $key"
        }
    }

    # A PATH WRAPPED IN DOUBLE QUOTES. Explorer's "Copy as path" adds them, and pasted
    # between the psd1's single quotes they load cleanly as part of the value. Nothing
    # downstream says why it then fails: PnExePath became '"C:\...\Platinum Notes.exe"' on
    # a production box (2026-09-13), Test-Path answered false, and the watcher could launch
    # Platinum Notes only when it was already open. A Windows path cannot contain a double
    # quote, so refusing one costs no legitimate value -- single quotes are legal and stay.
    #
    # BEFORE the defaults and the topology, so Destination and every Sources entry are
    # checked as written, and before [IO.Path]::Combine turns a quoted Root into an
    # "Illegal characters in path" that names nothing.
    $pathKeys = @('Root', 'PnExePath', 'PnInputDir', 'PnOutputDir', 'SshKeyPath', 'WinScpDllPath')
    $where = @(@{ Label = ''; Table = $raw })
    if ($raw['Destination'] -is [hashtable]) {
        $where += @{ Label = 'Destination.'; Table = $raw['Destination'] }
    }
    foreach ($s in @($raw['Sources'])) {
        if ($s -is [hashtable]) { $where += @{ Label = "Sources[$([string]$s['Name'])]."; Table = $s } }
    }
    foreach ($w in $where) {
        foreach ($key in $pathKeys) {
            $value = [string]$w.Table[$key]
            if ($value.Contains('"')) {
                throw ("Config key $($w.Label)$key contains a double quote: $value. Remove the " +
                       "quotes -- Explorer's 'Copy as path' adds them, and a Windows path cannot " +
                       "contain one.")
            }
        }
    }

    # ROOT OUTSIDE THE CODE FOLDER (2.53.0): see Assert-PnRootOutsideCode. After the quote
    # check, so a quoted Root is named as that, and before anything is derived from it.
    if (-not [string]::IsNullOrWhiteSpace([string]$script:PnModuleRoot)) {
        Assert-PnRootOutsideCode -Root ([string]$raw['Root']) -CodeRoot $script:PnModuleRoot
    }

    $defaults = @{
        SshPort              = 22
        SshProtocol          = 'Sftp'
        SshTimeoutSeconds    = 30
        PollIntervalSeconds  = 300
        # How many `Album`, `Album (2)`, `Album (3)`... destinations Ship will consider
        # before giving up. Only ever consulted when the preferred one is already held by
        # a DIFFERENT release, which upstream should not produce at all -- 2 of 765 albums
        # on the day this was written. 20 is a backstop, not a working range.
        MaxAlbumDisambiguation = 20
        # Platinum Notes silently skips any track whose mastered path reaches MAX_PATH.
        # Measured over five months of its error log: 882 of 882 not-found paths were >=
        # 260, the shortest exactly 260, across 130 albums. Stage quarantines those albums
        # rather than letting PN drop the tracks without saying so. Set to 0 to disable,
        # which is what to do if long-path support is ever enabled for PN.
        MaxOutputPathLength    = 260
        BatchTargetTracks    = 500
        BatchMaxGB           = 60
        MaxTransientAttempts = 5
        # How many times an album may be QUARANTINED before it is condemned and swept
        # out of failed\. Deliberately not MaxTransientAttempts (5): each quarantine retry
        # costs a full Platinum Notes pass and a full staging copy, so five attempts on an
        # album that cannot succeed is five batches of wasted disk and hours of PN time.
        # Two gives one genuine second chance.
        #
        # An entry in failed\ IS the record of one quarantine, so 1 means "condemn on the
        # first quarantine, never retry" -- which is what to set for the FIRST run after
        # upgrading if the existing residue is large. See DEPLOY.md.
        MaxQuarantineAttempts = 2
        TransferWorkers      = 8
        NtfyTimeoutSeconds   = 10
        DiskMarginGB         = 2
        # THE DISK BRAKE (2.53.0): below this many GB free on any staging volume, nothing is
        # copied, moved or charged, and PN is paused mid-batch. Releases at this + 5 GB.
        # 0 disables it.
        DiskBrakeGB          = 5
        # Output bytes as a FRACTION OF INPUT, for the disk headroom guard only. It sizes
        # nothing else and it is not a target -- Platinum Notes writes what it writes.
        #
        # 1.0 is what this guard assumed before the key existed (output the same size as
        # input), so an existing config keeps exactly today's behaviour until an operator
        # opts in. The measured workload is ~80% FLAC -> MP3 320 (~0.4) and ~20%
        # MP3 -> MP3 (1.0), which blends to ~0.5; 0.55 is the recommended starting point,
        # deliberately above the blend, because under-estimating it fills the volume
        # mid-batch. Values above 1.0 are allowed and are what a deployment converting UP
        # to FLAC needs.
        OutputSizeRatio      = 1.0
        StallTimeoutSeconds  = 180
        # RE-DRIVING PLATINUM NOTES when the handover fails: ADD FOLDER did not open, or
        # START was never pressed. Nothing is enqueued when that happens, so a retry costs
        # only the clicks -- and it used to wait for the watcher's next tick, 5 minutes,
        # three times (2026-09-17: a 1006-track batch held 15 minutes while the desktop was
        # already fine). Two clicks per attempt, an attempt a minute, for fifteen minutes.
        # Either at 0 means one attempt and no waiting.
        HandoverRetrySeconds = 60
        HandoverRetryMinutes = 15
        # When a ladder is spent and Platinum Notes has mastered NOTHING for the batch, how
        # many ladders (counted across watcher restarts) the batch may cost before its albums
        # are quarantined and it moves on. A batch made only of retried albums is judged on
        # its first. Below this the watcher stops 'systemic', which is the outage answer.
        # The same count applies to a Platinum Notes that dies on every relaunch: each stop
        # after MaxTransientAttempts relaunches counts as one ladder.
        MaxHandoverLadders   = 3
        # THE MOST ALBUMS ONE JUDGEMENT MAY QUARANTINE (operator, 2026-10-07). More than this
        # many from one batch at once is a PIPELINE failure -- PN, the desktop, the output
        # tree or the destination -- not that many bad albums: the phase stops 'systemic'
        # and moves, copies and deletes nothing. A few bad albums still get their retries
        # and are deleted. Normal batches quarantine 4-6 (silence tracks, short rips).
        MaxBatchQuarantines  = 10
        # How long a failed\ entry may wait for its retry before the condemned sweep deletes
        # it anyway (operator, 2026-10-07). 0 turns the limit off.
        FailedMaxAgeHours    = 72
        DrainWaitMinutes     = 60
        PnBatchCeilingHours  = 12
        LogRetentionDays     = 30
        SummaryTime          = '08:00'
        CleanEmptySourceDirs = $true
        OutputRecheckMs      = 750
        TransferCeilingMinutes = 720
        HeartbeatStaleMinutes  = 30
        # Seekr's registry. Setting SeekrUrl is what makes a config REGISTRY-DRIVEN:
        # the source list then comes from GET /downloader/workers rather than from
        # this file, and `Sources` becomes an optional per-stack override list.
        SeekrUrl             = ''
        SeekrApiKey          = ''
        SeekrTimeoutSeconds  = 10
        # Parallel pipelines (docs/superpowers/specs/2026-09-13-pn-parallel-pipeline-claims-design.md).
        # PipelineName names this box's claim directory on every stack; empty means the
        # computer name, resolved below. ClaimReleaseMinutes is how long another pipeline's
        # claims may sit untouched before any pipeline returns them -- a waste/space trade,
        # never a correctness knob (spec I5). PullChunkGB is how much Pull moves before it
        # commits and frees that space on the stack. StackFailedRetentionDays is how long an
        # album no pipeline could pull stays in .pn-failed; 0 keeps it for ever.
        PipelineName             = ''
        ClaimReleaseMinutes      = 30
        PullChunkGB              = 10
        StackFailedRetentionDays = 7
        # QUARANTINE THROUGHPUT (2.51.0, spec docs/superpowers/specs/2026-09-30-pn-quarantine-throughput-design.md).
        # A source that has not answered for this many minutes is ceded out of the batch
        # in flight, uncounted, so it cannot hold the batch; 0 turns ceding off.
        SourceDownCedeMinutes    = 30
        # Hours an album cools off after each batch that gave up on it; one give-up past
        # the end of the list moves it to .pn-failed.
        PullCoolOffHours         = @(1, 6, 24)
        # The overflow storage boxes this pipeline may gather from (review I4). A box
        # is declared by a STACK, and PN connects to it with its own key, so only a box
        # listed here is used. Empty = none (fail closed). Checked by
        # Test-PnOverflowAllowed.
        OverflowBoxes            = @()
    }
    foreach ($key in $defaults.Keys) {
        if (-not $raw.ContainsKey($key)) { $raw[$key] = $defaults[$key] }
    }
    if ([string]::IsNullOrWhiteSpace([string]$raw['PipelineName'])) {
        $raw['PipelineName'] = [string]$env:COMPUTERNAME
    }
    $nameProblem = Get-PnPipelineNameProblem -Name ([string]$raw['PipelineName'])
    if ($nameProblem) { throw $nameProblem }
    if ([double]$raw['PullChunkGB'] -le 0) {
        throw "PullChunkGB must be greater than 0 (it is $($raw['PullChunkGB']))."
    }
    if ([int]$raw['ClaimReleaseMinutes'] -lt 0 -or [int]$raw['StackFailedRetentionDays'] -lt 0) {
        throw 'ClaimReleaseMinutes and StackFailedRetentionDays must not be negative.'
    }
    if ([int]$raw['SourceDownCedeMinutes'] -lt 0) {
        throw 'SourceDownCedeMinutes must not be negative (0 turns ceding off).'
    }
    # A single number in the file arrives as a scalar; the rest of the module reads a list.
    $ladder = @(@($raw['PullCoolOffHours']) | Where-Object { $null -ne $_ })
    if ($ladder.Count -eq 0) {
        throw 'PullCoolOffHours must list at least one number of hours, e.g. @(1, 6, 24).'
    }
    foreach ($h in $ladder) {
        $d = 0.0
        if (-not [double]::TryParse([string]$h, [Globalization.NumberStyles]::Float, [Globalization.CultureInfo]::InvariantCulture, [ref]$d) -or $d -le 0) {
            throw "PullCoolOffHours entries must be numbers of hours above 0 ('$h' is not)."
        }
    }
    $raw['PullCoolOffHours'] = @($ladder | ForEach-Object { [double]$_ })
    # Refused at load, never skipped: a typo here would otherwise just read as "no
    # box allowed" and the overflow would silently stop draining.
    $raw['OverflowBoxes'] = @(@($raw['OverflowBoxes']) | Where-Object { $null -ne $_ })
    foreach ($e in $raw['OverflowBoxes']) {
        $shape = "each OverflowBoxes entry is @{ Host = '...'; User = '...'; Path = '/...' } " +
                 "with an optional Port"
        if ($e -isnot [hashtable]) { throw "OverflowBoxes entry '$e' is not a table: $shape." }
        foreach ($k in $e.Keys) {
            if (@('Host', 'User', 'Path', 'Port') -notcontains $k) {
                throw "OverflowBoxes entry has an unknown key '$k': $shape."
            }
        }
        foreach ($k in @('Host', 'User', 'Path')) {
            if ([string]::IsNullOrWhiteSpace([string]$e[$k])) {
                throw "OverflowBoxes entry is missing $k`: $shape."
            }
        }
        if (-not ([string]$e['Path']).Trim().StartsWith('/')) {
            throw "OverflowBoxes entry Path '$($e['Path'])' is not absolute: $shape."
        }
        if ($e.ContainsKey('Port') -and [int]$e['Port'] -le 0) {
            throw "OverflowBoxes entry Port '$($e['Port'])' is not a port number: $shape."
        }
    }

    # AFTER the defaults, deliberately: a source inherits its connection from the top
    # level, and inheriting before SshPort/SshProtocol/SshTimeoutSeconds are defaulted
    # would hand every source a null port.
    Resolve-PnSourceTopology -Config $raw

    # A claim root is placed in `find -path` patterns and shell globs, where * ? [ ] are
    # metacharacters. Refused rather than escaped: no real completed root needs them.
    # NOT backslash: a Local-transfer config legitimately carries a Windows path here, and
    # the remote commands already refuse any root that does not start with '/'.
    $roots = @([string]$raw['CompletedPath'])
    foreach ($s in @($raw['Sources'])) {
        if ($null -eq $s) { continue }
        if ($s -is [hashtable]) { $roots += [string]$s['CompletedPath'] }
        else { $roots += [string]$s.CompletedPath }
    }
    foreach ($r in $roots) {
        if ($r -match '[\*\?\[\]]') {
            throw "CompletedPath '$r' contains a glob character (* ? [ ]), which the claim commands cannot use safely."
        }
    }

    # The connection is NOT validated here: a Local-transfer run has no use for SSH
    # settings. New-PnTransferSet validates every endpoint when the kind is WinScp,
    # which happens at watcher startup and so keeps the failure early.

    # [IO.Path]::Combine, not Join-Path: Join-Path resolves the drive qualifier through
    # the PowerShell provider and throws DriveNotFoundException when the drive is not
    # mounted -- which is exactly the state a logon-triggered scheduled task can start in.
    $raw['BatchesDir'] = [System.IO.Path]::Combine($raw.Root, 'batches')
    $raw['FailedDir']  = [System.IO.Path]::Combine($raw.Root, 'failed')
    $raw['StateDir']   = [System.IO.Path]::Combine($raw.Root, 'state')
    $raw['LogDir']     = [System.IO.Path]::Combine($raw.Root, 'logs')

    return $raw
}

# The connection keys a source or the destination may carry in its own right.
# Anything not named here is inherited from the top level, so a fleet whose stacks
# share a key and a port writes them once.
$script:PnConnectionKeys = @(
    'SshHost', 'SshPort', 'SshUser', 'SshKeyPath', 'SshKeyPassphrase',
    'SshPassword', 'SshHostKeyFingerprint', 'AcceptAnySshHostKey',
    'SshProtocol', 'SshTimeoutSeconds', 'DownloadSession', 'WinScpDllPath'
)

function Get-PnSourceNameProblem {
    <#
        Why this source Name cannot be used, or '' if it can.

        ONE implementation for two callers that must not drift, because they enforce
        the same rule for the same reason and only differ in what they do about it:
        Resolve-PnSourceTopology THROWS, because a name written in config.psd1 is a
        mistake to fix before anything runs; Get-PnFleet WARNS AND SKIPS, because a
        name arriving from the registry belongs to one stack and must not stop the
        rest of the fleet being drained.

        $Seen is a name -> $true map of the names already accepted, lower-cased.
    #>
    [CmdletBinding()]
    param(
        [AllowEmptyString()][string]$Name,
        [hashtable]$Seen = @{}
    )

    if ([string]::IsNullOrWhiteSpace($Name)) {
        return ('every source needs a Name; it is the key that records which host an ' +
                'album came from.')
    }
    # RESERVED. The pipeline registers a source of its own under this name, backed by
    # failed\, so that albums it quarantined re-enter the next batch as ordinary manifest
    # entries. A configured source answering to it would shadow that registration and
    # send the retries to a remote stack instead.
    #
    # Case-insensitively, because the name becomes a DIRECTORY name -- _src_Retry and
    # _src_retry are one directory on Windows.
    if ($Name.ToLowerInvariant() -eq $script:PnRetrySource) {
        return ("the name '$Name' is reserved. The pipeline registers a source of its " +
                "own called '$script:PnRetrySource', backed by failed\, so that albums " +
                "it quarantined re-enter the next batch. A configured source with that " +
                "name would shadow it.")
    }
    # A source Name BECOMES A DIRECTORY NAME: albums from it stage under
    # PnInputDir\_src_<name>\. Get-PnStageRelPath replaces anything Windows refuses
    # with '_', which keeps a bad name from throwing three phases later -- but it also
    # maps 'a/b' and 'a_b' onto ONE staging directory, re-merging the two releases the
    # scoping exists to keep apart.
    if ($Name -match '[\\/:*?"<>|]' -or $Name -ne $Name.Trim()) {
        return ("the name '$Name' cannot be used as a directory name. It becomes the " +
                "staging folder _src_$Name, so it must not contain \ / : * ? "" < > | " +
                "or lead or trail with whitespace.")
    }
    if ($Seen.ContainsKey($Name.ToLowerInvariant())) {
        return ("the name '$Name' is a duplicate. Two sources answering to one name " +
                "make the manifest's Source field ambiguous, and they would share one " +
                "staging directory.")
    }
    return ''
}

function Resolve-PnSourceTopology {
    <#
        Normalises the config shapes to one: $Config.Sources (an array, each entry
        named and carrying a CompletedPath) and $Config.Destination.

        THREE shapes now, and the third is the one this comment is here for.

        1. SINGLE-HOST -- one host that is both source and destination. Every
           deployment that existed before the fleet, mapped onto one source called
           'default' sharing the host with the destination.
        2. EXPLICIT MULTI-SOURCE -- a hand-written `Sources` inventory plus a
           `Destination`. Unchanged, except that CompletedPath is now inheritable
           from the top level instead of required on every entry.
        3. REGISTRY-DRIVEN -- `SeekrUrl` is set, and the source list comes from
           Seekr at runtime. `Sources` is then an OPTIONAL PER-STACK OVERRIDE LIST,
           not an inventory, so it is moved to $Config.SourceOverrides and
           $Config.Sources is left empty for Start-PnPipeline to fill from each
           fleet read.

        Two rules make shape 3 safe and both are load-bearing:

        - The overrides are NOT inherited into. An inherited SshHostKeyFingerprint
          would silently beat the row's own host_key for every stack named in the
          file, which is the one value the registry exists to carry.
        - They live under a DIFFERENT KEY from the live inventory. Sharing `Sources`
          would make each tick's derived sources the next tick's overrides, pinning
          a stack whose advertise_url moved to its old address for ever.

        Mutates $Config in place, and leaves the top-level CompletedPath /
        MusicDownloadPath keys alone -- callers still read them and are re-pointed
        source by source, not in one sweep.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    $registryDriven = -not [string]::IsNullOrWhiteSpace([string]$Config['SeekrUrl'])

    if ($Config.ContainsKey('Sources') -and $null -eq $Config['Destination']) {
        throw ('Config declares Sources but no Destination. With more than one ' +
               'source, the destination is no longer implied by the connection.')
    }

    if ($registryDriven) {
        if ($null -eq $Config['Destination']) {
            throw ('Config sets SeekrUrl but declares no Destination. The fleet ' +
                   'supplies the sources; it says nothing about where albums ship to, ' +
                   'and nothing a stack asserts may decide that.')
        }
        # Required at the TOP LEVEL, because every source the registry supplies
        # inherits it and there is no per-source block left to carry it. A fleet with
        # no CompletedPath would gather nothing, on every stack, for ever.
        if ([string]::IsNullOrWhiteSpace([string]$Config['CompletedPath'])) {
            throw ('Config is missing required key: CompletedPath. With SeekrUrl set ' +
                   'the sources come from Seekr and inherit this one path, so it is ' +
                   'written once at the top level.')
        }

        $overrides = @()
        if ($Config.ContainsKey('Sources')) {
            $overrides = @(@($Config['Sources']) | ForEach-Object { [hashtable]$_ })
        }
        $seenOver = @{}
        foreach ($o in $overrides) {
            $problem = Get-PnSourceNameProblem -Name ([string]$o['Name']) -Seen $seenOver
            if (-not [string]::IsNullOrWhiteSpace($problem)) {
                throw "Sources (per-stack overrides): $problem"
            }
            $seenOver[([string]$o['Name']).ToLowerInvariant()] = $true
        }

        $Config['SourceOverrides'] = @($overrides)
        $Config['Sources']         = @()

        $dest = [hashtable]$Config['Destination']
        if ([string]::IsNullOrWhiteSpace([string]$dest['MusicDownloadPath'])) {
            throw 'Destination is missing MusicDownloadPath.'
        }
        foreach ($k in $script:PnConnectionKeys) {
            if (-not $dest.ContainsKey($k) -and $Config.ContainsKey($k)) { $dest[$k] = $Config[$k] }
        }
        $Config['Destination'] = $dest
        return
    }

    if ($Config.ContainsKey('Sources')) {
        $sources = @(@($Config['Sources']) | ForEach-Object { [hashtable]$_ })
        if ($sources.Count -eq 0) { throw 'Config declares Sources but the list is empty.' }
        $dest = [hashtable]$Config['Destination']
    }
    else {
        # The single-host shape. One connection served both directions, so the source
        # and the destination are the same host and inherit every connection key.
        foreach ($key in @('CompletedPath', 'MusicDownloadPath')) {
            if ([string]::IsNullOrWhiteSpace([string]$Config[$key])) {
                throw "Config is missing required key: $key"
            }
        }
        $sources = @(@{ Name = 'default'; CompletedPath = [string]$Config['CompletedPath'] })
        $dest    = @{ MusicDownloadPath = [string]$Config['MusicDownloadPath'] }
    }

    $seen = @{}
    foreach ($s in $sources) {
        $name = [string]$s['Name']
        # Refused here, where it is a config mistake with a name attached, rather than
        # absorbed three phases later into a silent staging collision. The rule itself
        # lives in Get-PnSourceNameProblem, shared with the registry path so the two
        # cannot drift.
        $problem = Get-PnSourceNameProblem -Name $name -Seen $seen
        if (-not [string]::IsNullOrWhiteSpace($problem)) { throw "Sources: $problem" }
        $seen[$name.ToLowerInvariant()] = $true

        foreach ($k in $script:PnConnectionKeys) {
            if (-not $s.ContainsKey($k) -and $Config.ContainsKey($k)) { $s[$k] = $Config[$k] }
        }
        # INHERITABLE, like every connection key beside it: a fleet whose stacks all
        # use /completed writes it once. Still REQUIRED once inheritance has run,
        # because without it there is no directory to enumerate and the source would
        # silently read whatever the transfer happened to default to.
        if (-not $s.ContainsKey('CompletedPath') -and $Config.ContainsKey('CompletedPath')) {
            $s['CompletedPath'] = [string]$Config['CompletedPath']
        }
        if ([string]::IsNullOrWhiteSpace([string]$s['CompletedPath'])) {
            throw ("Source '$name' is missing CompletedPath, and there is no top-level " +
                   "CompletedPath to inherit.")
        }
    }

    if ([string]::IsNullOrWhiteSpace([string]$dest['MusicDownloadPath'])) {
        throw 'Destination is missing MusicDownloadPath.'
    }
    foreach ($k in $script:PnConnectionKeys) {
        if (-not $dest.ContainsKey($k) -and $Config.ContainsKey($k)) { $dest[$k] = $Config[$k] }
    }

    $Config['Sources']     = @($sources)
    $Config['Destination'] = $dest
}

function Get-PnEndpointConfig {
    <#
        The base config with ONE endpoint's keys projected over it.

        A copy, never a mutation: a source projection and the destination projection
        are alive at the same time inside New-PnTransferSet, and sharing one hashtable
        would make building the second silently rewrite the first -- which reads as
        "the pull went to the ship host", the least debuggable possible symptom.

        The result is the WHOLE config, not a cut-down bag, because the transfer
        objects read far more than the connection off it: WinScpDllPath,
        SshTimeoutSeconds, MaxAlbumDisambiguation, PnInputDir. Projecting keeps every
        existing `$this.Config.<X>` read working with no change -- which is why this
        phase touches none of the nine CompletedPath reads in Transfer.ps1.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][hashtable]$Endpoint
    )

    $out = @{}
    foreach ($k in $Config.Keys) { $out[$k] = $Config[$k] }
    foreach ($k in $Endpoint.Keys) {
        if ($k -eq 'Name') { continue }
        $out[$k] = $Endpoint[$k]
    }
    $out['EndpointName'] = [string]$Endpoint['Name']
    return $out
}

function Get-PnSourceSummary {
    <#
        The sources, for an operator-facing line.

        A fleet config has NO top-level CompletedPath -- it lives on each source -- so
        every message built from $Config.CompletedPath read with an empty hole where the
        path should be. Measured 2026-09-01: "enumerating  - target 500 track(s)".

        Falls back to the top-level key for a config that has not been through
        Resolve-PnSourceTopology, which is what the phase tests hand in.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    $sources = @()
    if ($Config.ContainsKey('Sources')) { $sources = @($Config.Sources) }

    # The single-host shape says just the path, exactly as it always has: 'default' is a
    # name the normaliser invented and no operator ever wrote, so printing it would put a
    # word in the log that appears nowhere in their config.
    if ($sources.Count -eq 1 -and [string]$sources[0].Name -eq 'default') {
        return [string]$sources[0].CompletedPath
    }
    if ($sources.Count -gt 0) {
        return ((@($sources) | ForEach-Object { "$($_.Name):$($_.CompletedPath)" }) -join ', ')
    }
    return [string]$Config['CompletedPath']
}

function Get-PnSourceTier {
    <#
        The selection tier of a source: 0 = a download stack, 1 = an overflow box.
        Anything unknown is 0 -- the retry source, a hand-written inventory, a test
        fake -- which is exactly the ordering every deployment had before tiers.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config, [Parameter(Mandatory)][string]$Name)
    if (-not $Config.ContainsKey('Sources')) { return 0 }
    foreach ($s in @($Config['Sources'])) {
        if ($null -eq $s) { continue }
        if ([string]$s['Name'] -ne $Name) { continue }
        if ($s.ContainsKey('Tier') -and $null -ne $s['Tier']) { return [int]$s['Tier'] }
        return 0
    }
    return 0
}

function Get-PnDestinationPath {
    <#
        Where albums ship to. Under Destination in a fleet config, at the top level in a
        single-host one, and read for log lines and alerts either way.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    if ($Config.ContainsKey('Destination') -and $Config.Destination) {
        $p = [string]$Config.Destination['MusicDownloadPath']
        if (-not [string]::IsNullOrWhiteSpace($p)) { return $p }
    }
    return [string]$Config['MusicDownloadPath']
}

function Test-PnUsesSavedSession {
    <#
        True when the config names a WinSCP saved session instead of describing the
        connection itself. Kept as an alternative because a saved session carries its
        own stored credentials and trusted host key, but it is invisible state that has
        to be set up by hand on the target machine -- so the explicit form is preferred
        and is what config.example.psd1 documents.
    #>
    param([Parameter(Mandatory)][hashtable]$Config)
    return (-not [string]::IsNullOrWhiteSpace([string]$Config['DownloadSession']))
}

function Assert-PnConnectionConfig {
    <#
        Validates EVERY connection the pipeline will use -- each source and the
        destination -- at config load, so a bad one is a startup error rather than a
        failure discovered halfway through the first batch with albums already deleted
        from a source's /completed.

        Each failure NAMES ITS ENDPOINT. A fleet has N connections, and "Config needs
        SshHostKeyFingerprint" without a name sends an operator to check all of them.

        Tolerates a config that has not been through Resolve-PnSourceTopology -- some
        callers hand it a bare hashtable -- by falling back to validating that
        hashtable as a single endpoint, which is exactly what it used to do.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    if (-not $Config.ContainsKey('Sources')) {
        Assert-PnEndpointConnection -Config $Config -Label 'the Download Server'
        return
    }

    foreach ($s in @($Config.Sources)) {
        Assert-PnEndpointConnection -Config (Get-PnEndpointConfig -Config $Config -Endpoint $s) `
                                    -Label "source '$($s.Name)'"
    }
    Assert-PnEndpointConnection -Config (Get-PnEndpointConfig -Config $Config -Endpoint $Config.Destination) `
                                -Label 'the destination'
}

function Assert-PnEndpointConnection {
    <#
        One endpoint's connection. $Label is woven into every message so a fleet's
        failures say which host they are about.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Label
    )

    if (Test-PnUsesSavedSession -Config $Config) { return }

    foreach ($key in @('SshHost', 'SshUser')) {
        if ([string]::IsNullOrWhiteSpace([string]$Config[$key])) {
            throw "Config needs $key for $Label (or a DownloadSession naming a WinSCP saved session)."
        }
    }

    $hasKey      = -not [string]::IsNullOrWhiteSpace([string]$Config['SshKeyPath'])
    $hasPassword = -not [string]::IsNullOrWhiteSpace([string]$Config['SshPassword'])
    if (-not $hasKey -and -not $hasPassword) {
        throw "Config needs SshKeyPath (preferred) or SshPassword to authenticate to $Label."
    }
    if ($hasKey -and -not (Test-Path -LiteralPath $Config.SshKeyPath)) {
        throw "SshKeyPath for $Label points at '$($Config.SshKeyPath)' but no file is there."
    }

    # Without a pinned host key, SFTP will accept whatever host answers -- which is the
    # whole attack. Bypassing it has to be a deliberate, named choice, never a default.
    $hasFingerprint = -not [string]::IsNullOrWhiteSpace([string]$Config['SshHostKeyFingerprint'])
    $acceptAny      = [bool]$Config['AcceptAnySshHostKey']
    if (-not $hasFingerprint -and -not $acceptAny) {
        throw ("Config needs SshHostKeyFingerprint for $Label so the server's identity can be " +
               "verified. Run '.\pn-pipeline.ps1 scan-hostkey' to read it from the server, then " +
               "paste it in. Setting AcceptAnySshHostKey = `$true skips the check and accepts " +
               "any host that answers.")
    }
    if ($acceptAny -and $hasFingerprint) {
        throw "Set either SshHostKeyFingerprint or AcceptAnySshHostKey for $Label, not both."
    }
}

function Get-PnSessionSpec {
    <#
        Builds the property bag for WinSCP.SessionOptions as a plain hashtable, so the
        decisions are unit-testable without the assembly or a server. The thin function
        that applies it is the only part that needs WinSCP present.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    if (Test-PnUsesSavedSession -Config $Config) {
        return @{ SavedSession = [string]$Config.DownloadSession }
    }

    $spec = @{
        Protocol              = [string]$Config.SshProtocol
        HostName              = [string]$Config.SshHost
        PortNumber            = [int]$Config.SshPort
        UserName              = [string]$Config.SshUser
        TimeoutInMilliseconds = ([int]$Config.SshTimeoutSeconds * 1000)
    }

    if (-not [string]::IsNullOrWhiteSpace([string]$Config['SshKeyPath'])) {
        $spec['SshPrivateKeyPath'] = [string]$Config.SshKeyPath
    }
    if (-not [string]::IsNullOrWhiteSpace([string]$Config['SshKeyPassphrase'])) {
        $spec['PrivateKeyPassphrase'] = [string]$Config.SshKeyPassphrase
    }
    if (-not [string]::IsNullOrWhiteSpace([string]$Config['SshPassword'])) {
        $spec['Password'] = [string]$Config.SshPassword
    }
    if (-not [string]::IsNullOrWhiteSpace([string]$Config['SshHostKeyFingerprint'])) {
        $spec['SshHostKeyFingerprint'] = [string]$Config.SshHostKeyFingerprint
    }
    if ([bool]$Config['AcceptAnySshHostKey']) {
        $spec['GiveUpSecurityAndAcceptAnySshHostKey'] = $true
    }

    return $spec
}

function Initialize-PnDirectories {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    $keys = @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')

    # Fail with the reason rather than a DriveNotFoundException from inside New-Item.
    # The watcher starts from a logon trigger, so a data drive that has not mounted yet
    # is a real state to land in and needs to say so.
    foreach ($key in $keys) {
        $qualifier = [System.IO.Path]::GetPathRoot($Config[$key])
        if ($qualifier -match '^[A-Za-z]:' -and -not (Test-Path -LiteralPath $qualifier)) {
            throw "Config key ${key} is on drive $qualifier, which is not available. If it is a removable or network drive, wait for it to mount and retry."
        }
    }

    # PnInputDir and PnOutputDir are Platinum Notes' own folders; the pipeline creates
    # them if absent but never assumes it owns their location.
    foreach ($key in $keys) {
        if (-not (Test-Path -LiteralPath $Config[$key])) {
            New-Item -ItemType Directory -Path $Config[$key] -Force | Out-Null
        }
    }
}

function Get-PnLongPathsEnabled {
    <#
        The machine's LongPathsEnabled value, or $null when it is absent or unreadable.
        Its own function so the preflight can be tested without touching HKLM.
    #>
    [CmdletBinding()]
    param()
    try {
        return (Get-ItemProperty -LiteralPath 'HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem' `
                                 -Name 'LongPathsEnabled' -ErrorAction Stop).LongPathsEnabled
    }
    catch { return $null }
}

function Get-PnLongPathProblem {
    <#
        Why the watcher must not start with this LongPathsEnabled value, or '' if it may.

        THE PIPELINE'S OWN COPIES NEED IT, not Platinum Notes -- PN is not long-path aware
        either way, which is why Stage's MAX_PATH guard stays. Measured on production
        2026-09-14: Move-PnAlbumToFailed threw DirectoryNotFoundException on a 308-character
        path under Root\failed\<batch>\_src_<source>\Artist\Album\input\, five times, and the
        watcher stopped systemic. Setting the value to 1 cleared it.

        The Stage guard cannot prevent that. It measures the OUTPUT path under PnOutputDir;
        the quarantine path is always at least 21 characters longer, plus however much longer
        Root is than PnOutputDir. So every album that guard condemns has a quarantine path
        past 260, and without long paths the guard's own quarantine crashes the same way.

        Absent reads as off, because that is what Windows does with it.
    #>
    [CmdletBinding()]
    param([AllowNull()][object]$Value)

    if ($null -ne $Value -and [string]$Value -eq '1') { return '' }
    $shown = if ($null -eq $Value) { 'absent' } else { [string]$Value }
    return ("Windows long paths are off (HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem " +
            "LongPathsEnabled is $shown). Quarantine copies into failed\ run past 260 characters " +
            "and fail, which stops the watcher mid-batch. From an elevated PowerShell: " +
            "Set-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem' -Name " +
            "LongPathsEnabled -Value 1, then start the watcher again (reboot if it still refuses).")
}

function Resolve-PnLongPath {
    <#
        A path as the filesystem knows it: full, LONG (no 8.3 names), no trailing separator,
        and a junction or symlink on its deepest existing part followed to its target. A part
        that does not exist yet is kept as written below the part that does.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Path)
    $full = [System.IO.Path]::GetFullPath($Path).TrimEnd('\', '/')
    $tail = New-Object System.Collections.Generic.List[string]
    $cur  = $full
    while (-not [string]::IsNullOrEmpty($cur) -and -not (Test-Path -LiteralPath $cur)) {
        $tail.Insert(0, [System.IO.Path]::GetFileName($cur))
        $cur = [System.IO.Path]::GetDirectoryName($cur)
    }
    if ([string]::IsNullOrEmpty($cur)) { return $full }
    $item = Get-Item -LiteralPath $cur -Force
    $base = $item.FullName.TrimEnd('\', '/')
    if ($item.PSObject.Properties['LinkType'] -and @('Junction', 'SymbolicLink') -contains [string]$item.LinkType -and
        @($item.Target).Count -gt 0) {
        $target = [string]@($item.Target)[0]
        if (-not [System.IO.Path]::IsPathRooted($target)) {
            $target = [System.IO.Path]::Combine([System.IO.Path]::GetDirectoryName($base), $target)
        }
        $base = Resolve-PnLongPath -Path $target
    }
    foreach ($t in $tail) { $base = [System.IO.Path]::Combine($base, $t) }
    return $base
}

function Assert-PnRootOutsideCode {
    <#
        ROOT MUST NOT BE INSIDE THE CODE FOLDER (2.53.0, spec 3.7). On the production box Root
        was Desktop\pn-pipeline\logs, and DEPLOY.md's upgrade -- replace the code folder --
        deleted every manifest with it, leaving a staged batch of 737 albums owned by nothing.
        Compared after resolving 8.3 names, a trailing separator and a junction on Root itself.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Root,
        [Parameter(Mandatory)][string]$CodeRoot
    )
    $r = Resolve-PnLongPath -Path $Root
    $c = Resolve-PnLongPath -Path $CodeRoot
    if ($r.Equals($c, [StringComparison]::OrdinalIgnoreCase) -or $r.StartsWith($c + '\', [StringComparison]::OrdinalIgnoreCase)) {
        throw ("Root '$Root' is inside the code folder '$CodeRoot', so replacing the code to upgrade would delete " +
               "every manifest. Move Root to its own folder (for example C:\pn\state), set Root in config.psd1, then start again.")
    }
}
