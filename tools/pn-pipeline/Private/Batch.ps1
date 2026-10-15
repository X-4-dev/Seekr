function New-PnBatchId {
    <#
        A sortable id from the clock, 'yyyy-MM-ddTHHmmss'.

        TO THE SECOND, because a batch can take seconds: one album, or every album ceded at
        Pull. Minute ids handed such a batch's id to the next one, which then wrote into the
        old batch directory, shared its .pn-claim/<name>/<batch> on every stack, and was never
        counted by the once-per-id Add-PnBatchSpent. Ids from before this were 'yyyy-MM-ddTHHmm';
        that is a prefix of this shape, so old and new batch directories still sort in time
        order (Get-PnActiveManifest depends on it) and Measure-PnRelPathCollision accepts both.

        With -Config, an id already under BatchesDir is skipped by stepping a second forward,
        so two batches inside one second are still told apart.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][datetime]$Now,
        [hashtable]$Config
    )
    $at = $Now
    for ($i = 0; $i -lt 3600; $i++) {
        $id = $at.ToString('yyyy-MM-ddTHHmmss')
        if (-not $Config) { return $id }
        if (-not (Test-Path -LiteralPath (Get-PnBatchDir -Config $Config -BatchId $id))) { return $id }
        $at = $at.AddSeconds(1)
    }
    throw "No free batch id in the hour from $($Now.ToString('yyyy-MM-ddTHHmmss')) under $($Config.BatchesDir)."
}

function Select-PnBatchUnit {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Units,
        [Parameter(Mandatory)][int]$TargetTracks,
        [Parameter(Mandatory)][long]$MaxBytes,
        # False when earlier sources already put something in this batch. Then the budget
        # above is only what is LEFT, and a unit that does not fit it must not come in.
        [bool]$TakeFirst = $true
    )

    if ($Units.Count -eq 0) { return @() }

    $chosen = New-Object System.Collections.ArrayList
    $tracks = 0
    $bytes  = [long]0

    foreach ($u in $Units) {
        # An artist is never split. A unit that alone exceeds a limit becomes a solo
        # batch, because an oversized batch is better than a broken artist -- but only
        # when it is the FIRST thing in the batch, not merely the first from this source.
        if ($chosen.Count -eq 0 -and $TakeFirst) {
            [void]$chosen.Add($u)
            $tracks = [int]$u.TrackCount
            $bytes  = [long]$u.Bytes
            continue
        }
        $nextTracks = $tracks + [int]$u.TrackCount
        $nextBytes  = $bytes + [long]$u.Bytes
        if ($nextTracks -gt $TargetTracks) { break }
        if ($nextBytes  -gt $MaxBytes)     { break }
        [void]$chosen.Add($u)
        $tracks = $nextTracks
        $bytes  = $nextBytes
    }

    return @($chosen)
}

function Test-PnFaultException {
    <#
        Does this exception look like a DEFECT in the pipeline rather than a
        source that will not answer?

        The distinction matters because the two need opposite responses. "stack2
        is unreachable" sends an operator to stack2; "stack2 faulted" sends them
        to the log and the code. Reporting a defect as an unreachable host is a
        diagnosis that never resolves, because there is nothing wrong with the
        host.

        Classified BY HAND with -is, never with a typed `catch [T]` clause: a
        typed catch has been MEASURED in this codebase matching sibling
        exception types while -is answered correctly.

        The list is deliberately short and errs towards "unreachable". These
        types essentially cannot be produced by a remote host being down --
        they are what a null, a missing property or a bad argument looks like --
        whereas the reverse mistake (calling a dead host a defect) would send
        someone hunting a bug that is not there. A plain `throw 'message'`, which
        is how this module reports a bad source root, is a RuntimeException and
        is deliberately NOT in the list.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][AllowNull()][object]$Exception)

    if ($null -eq $Exception) { return $false }

    # Classify the INNERMOST exception -- the original cause. MEASURED in
    # Windows PowerShell 5.1, an exception thrown from a ScriptMethod arrives
    # wrapped twice:
    #
    #   throw (New-Object NullReferenceException) ->
    #       MethodInvocationException -> RuntimeException -> NullReferenceException
    #   throw 'connection refused'                ->
    #       MethodInvocationException -> RuntimeException -> RuntimeException
    #
    # So the two are told apart ONLY at the bottom of the chain, and an unwrap
    # that stops at the first non-MethodInvocationException link sees
    # RuntimeException for both and calls everything unreachable -- which is
    # what the first version of this did.
    #
    # Innermost rather than "any link in the chain": a transport exception may
    # legitimately carry an ArgumentException somewhere inside it, and treating
    # that as a defect is the reverse mistake -- an operator sent hunting a bug
    # while the host is simply down.
    $ex = $Exception
    $hops = 0
    while ($ex.InnerException -and $hops -lt 16) {
        $ex = $ex.InnerException
        $hops++
    }

    return (
        ($ex -is [System.NullReferenceException]) -or
        ($ex -is [System.ArgumentException]) -or
        ($ex -is [System.IndexOutOfRangeException]) -or
        ($ex -is [System.InvalidCastException]) -or
        ($ex -is [System.MissingMemberException]) -or
        ($ex -is [System.Management.Automation.PropertyNotFoundException]) -or
        ($ex -is [System.Management.Automation.ParameterBindingException])
    )
}

function Get-PnBatchSelection {
    <#
        One batch, gathered across EVERY source.

        The rule is the design's 8.5: merge the sources' listings and apply the existing
        size/track targets to the UNION. The targets bound one PN run, which processes a
        whole batch however many hosts it came from -- applying them per source would make
        a two-stack fleet assemble twice the batch it was configured for.

        MERGED FIRST, SELECTED ONCE, OLDEST FIRST ACROSS EVERY SOURCE. Every source is
        listed; each hands over the oldest units that could fit a whole batch; those are
        merged, sorted by age, and the batch is filled from the merged list with the
        single-source rules -- an oversized unit only into an empty batch, and stop at the
        first unit that does not fit. Its share of an oldest-first batch is always an
        oldest prefix of a source that fits the batch, so those candidates are enough.

        It used to fill SOURCE BY SOURCE in registry order, which is sorted by name, and
        both ways of doing that fail (2026-09-17):
          - Each source's first unit taken whole: 90 tracks from one stack plus the next
            stack's 4,000-track first unit, against a 100-track target.
          - Only the first source may overflow: a trickle of fresh albums on the first
            stack kept a later stack's oversized oldest unit -- and everything behind it
            -- out of every batch, three 12-track batches running in the simulation.

        THE RETRY SOURCE STILL GOES FIRST, ahead of the age order, as it did ahead of the
        source order: a quarantined album's retry must not wait behind a backlog.

        AN UNREACHABLE SOURCE IS SKIPPED, NOT EMPTY (design 10.3). A listing that
        throws is reported in SkippedSources and the other sources still produce a
        batch. Treating it as "this host has nothing" is the failure-as-plausible-value
        shape that runs through this whole design, and here it would quietly halve the
        fleet's gather while every batch still looked healthy.

        THREE STATES A SOURCE CAN LAND IN, and D14's retirement rule turns on telling
        them apart. Two of them look identical from outside:

          SkippedSources / FaultedSources  did not answer          NOT empty
          EmptySources                     answered, and its       empty
                                           directory was bare
          in none of the three             never visited --        NOTHING WAS LEARNED
                                           retired, or refused
                                           claims this Assemble

        Every other source is listed now, so a full batch no longer leaves one unvisited
        -- but a caller must still not read absence as empty: AnsweredSources is the only
        list of sources that were asked. A SUCCESSFUL, EMPTY ENUMERATION IS THE ONLY EVIDENCE OF DRAINED, and
        reading either of the other two as empty retires a stack with albums still on
        its disk -- the one irreversible outcome in this design.

        NOTE WHAT "EMPTY" IS MEASURED FROM: the raw album count the source reported
        (`Listed`), NOT the units it contributed. The two diverge whenever a filter
        drops an album that is still on the host -- an unstageable name, a spent
        attempt counter -- and taking the unit count for emptiness retired departed
        stacks that still held albums.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][Alias('Transfer')][object]$TransferSet,
        [scriptblock]$OnProgress,
        # Sources PN has FINISHED with: departed, drained, and never to be contacted
        # again until Seekr reports them present. See Invoke-PnAssemblePhase.
        [string[]]$RetiredSources = @(),
        # What a first claim round already WON, so a refill fills the remainder of the batch
        # rather than a fresh budget (claims spec 5.4 step 7).
        [int]$TracksSoFar = 0,
        [long]$BytesSoFar = 0,
        # Source -> $true when any pipeline holds claims or committed content on it. Such a
        # host is NOT drained, whatever its listing says (claims spec 5.9).
        [hashtable]$ClaimHeld = @{},
        # Sources whose claims are refused for this box this Assemble. See the loop below.
        [string[]]$ClaimRefused = @(),
        # Album identities (Get-PnAlbumIdentity) a first claim round already WON. The retry
        # source and any source without claims list them again, and they are already counted
        # in TracksSoFar/BytesSoFar: left in, they spend the refill's budget a second time and,
        # sorted first, stop it at a unit that can never enter.
        [hashtable]$ExcludeAlbums = @{}
    )

    # A single transfer is a one-source fleet named 'default'. See ConvertTo-PnTransferSet.
    $TransferSet = ConvertTo-PnTransferSet -InputObject $TransferSet

    $unstageable = New-Object System.Collections.ArrayList
    $skipped     = New-Object System.Collections.ArrayList
    # A source that FAULTED, as opposed to one that would not answer. Kept apart
    # so Assemble can say which machine the operator should be looking at.
    $faulted     = New-Object System.Collections.ArrayList
    $routes      = New-Object System.Collections.ArrayList
    # Name -> why. A skip with no reason sends an operator to check a stack with nothing
    # to go on: 'connection refused', 'no such directory' and 'permission denied' are
    # three different mornings, and this is the only place that still holds the
    # difference between them.
    $reasons     = @{}
    # Sources that ANSWERED at all -- reached, listed, no exception. The set the
    # never-visited state is defined by ABSENCE from.
    $answeredNames = New-Object System.Collections.ArrayList
    # Sources that ANSWERED and contributed nothing. Distinct from $skipped, which
    # did not answer, and from the sources this loop never reaches at all.
    $empty       = New-Object System.Collections.ArrayList
    # Sources that answered with a listing that CANNOT BE BELIEVED -- zero albums
    # from a directory that demonstrably holds files, or a reply whose rows would
    # not parse. A fourth state, and the one the empty/skipped/never-visited triple
    # had no room for: it looks exactly like 'empty' and means the opposite.
    $suspect     = New-Object System.Collections.ArrayList

    $answered = 0
    $target   = [int]$Config.BatchTargetTracks
    $maxB     = [long]$Config.BatchMaxGB * 1GB
    # Every source's candidates, with what the merge sorts on.
    $candidates  = New-Object System.Collections.ArrayList
    $sourceIndex = 0
    # ONE cool-off index for the whole selection (spec F), not one per source: each build
    # reads every counter file, and a fleet lists every source on every poll.
    $coolOff = Get-PnPullCoolOffIndex -Config $Config

    foreach ($name in @($TransferSet.SourceNames())) {
        $sourceIndex++
        # TWO LEGITIMATE EXCLUSIONS, and neither is -OnlySources wearing a hat. -RetiredSources
        # excludes a stack that announced it was leaving and PN then FINISHED with -- drained
        # it, or twice failed to reach it. Nothing else may be filtered here: `enabled`, an
        # operator pause and a closed disk gate all leave albums on a stack that only PN can
        # move.
        if ($RetiredSources -contains $name) { continue }
        # -ClaimRefused excludes a stack THIS BOX may take nothing from (its claims are refused).
        # Selecting its albums only filled the batch with albums the claim step then dropped,
        # and when it came first it took the whole batch every time and starved every healthy
        # stack (2026-09-14). The refusal is logged and alerted by Assemble, so nothing is
        # hidden; and a source never visited here is never concluded empty, so never drained.
        if ($ClaimRefused -contains $name) { continue }

        # NO EARLY STOP once the batch looks full, and the SAME budget for every source:
        # what earlier sources offered is only a candidate, and an older unit on this one
        # can still displace it. Assemble's claim maintenance has already opened a session
        # to every stack this tick, so listing each costs one more command, not a session.
        $before = $candidates.Count
        $picked = $null
        try {
            $t = $TransferSet.Source($name)
            $picked = Get-PnSourceSelection -Config $Config -Transfer $t -Source $name `
                                            -OnProgress $OnProgress -CoolOff $coolOff `
                                            -TracksSoFar $TracksSoFar -BytesSoFar $BytesSoFar
        }
        catch {
            # A DEFECT IS NOT A DEAD HOST, and reporting one as the other sends
            # the operator to the wrong machine -- for ever, because the response
            # to "stack2 unreachable" is to go and look at stack2. Everything
            # used to land in Skipped.
            #
            # Either way the fleet carries on: one bad source must never stop
            # the others gathering (design 10.3). What changes is which list it
            # lands in and how loudly Assemble says it.
            if (Test-PnFaultException -Exception $_.Exception) {
                [void]$faulted.Add([string]$name)
            }
            else {
                [void]$skipped.Add([string]$name)
            }
            $reasons[[string]$name] = [string]$_.Exception.Message
            continue
        }

        # THE RETRY SOURCE TEACHES NOTHING ABOUT THE FLEET, and must not be allowed to
        # testify about it. It is local state, not a host: it is always reachable, it
        # always answers, and it says nothing about whether any download stack did.
        #
        # Counted as a source that ANSWERED, it makes "every stack is down" arithmetically
        # identical to "every stack is empty" -- and Assemble reports the second as 'idle',
        # so a watcher would sit silent through a whole-fleet outage. That is the
        # failure-as-plausible-value shape this entire function is written against, and
        # tests/FleetPipeline.Tests.ps1 caught it the first time it was introduced.
        #
        # Its ROUTE is excluded for the same reason: it always answers 'inventory', so
        # folding it in would have Assemble announce it had read the sources in one
        # command on a fleet where every one of them was walked.
        #
        # Only its testimony is excluded. Its UNITS count exactly like any other source's.
        $isRetry = ($name -eq $script:PnRetrySource)
        if (-not $isRetry) {
            $answered++
            [void]$answeredNames.Add([string]$name)
            [void]$routes.Add([string]$picked.Source)
        }
        $at = 0
        $tier = Get-PnSourceTier -Config $Config -Name ([string]$name)
        foreach ($u in @($picked.Units)) {
            if ($ExcludeAlbums.Count -gt 0) {
                $keepAlbums = @(@($u.Albums) | Where-Object {
                    -not $ExcludeAlbums.ContainsKey((Get-PnAlbumIdentity -Source (Get-PnAlbumSource -Album $_) -RelPath $_.RelPath)) })
                if ($keepAlbums.Count -eq 0) { continue }
                if ($keepAlbums.Count -lt @($u.Albums).Count) { $u = New-PnUnitFromAlbums -Unit $u -Albums $keepAlbums }
            }
            $at++
            [void]$candidates.Add([PSCustomObject]@{
                Unit = $u; Retry = $isRetry; SourceIndex = $sourceIndex; Index = $at
                OldestWrite = $u.OldestWrite; Tier = $tier })
        }
        foreach ($b in @($picked.Unstageable)) { [void]$unstageable.Add($b) }

        # It answered. Whether its DIRECTORY was empty is the OTHER half of what D14
        # needs, and it is measured here rather than inferred later, because by the time
        # the units are merged there is no longer any way to tell whose they were.
        #
        # CONTRIBUTING NO UNITS IS NOT THE SAME AS BEING EMPTY, and reading it as such
        # retired a departed stack that still held albums. Get-PnSourceSelection drops
        # albums BEFORE they can become units, on two paths that both leave the files
        # exactly where they are:
        #   - Test-PnStageableRelPath  a name Windows cannot represent. PERMANENT until
        #                              somebody renames it at the source, so it fires
        #                              hardest on the hosts that can never drain.
        #   - Test-PnPullCoolingOff    an album cooling off after a give-up (spec D).
        # A source whose whole remainder is either of those answers successfully and
        # yields zero units from a directory that is NOT empty.
        #
        # `Listed` is the raw count from before those filters. Absent -- an older fake,
        # a caller outside this module -- is read CONSERVATIVELY as "not known to be
        # empty": an extra listing costs one round trip, and the other direction costs
        # a host that gets retired with albums on it.
        $listed = $null
        if ($null -ne $picked -and $picked.PSObject.Properties['Listed']) {
            $listed = [int]$picked.Listed
        }

        # TWO WAYS A ZERO CAN LIE, and both were read as "this host is empty" until
        # 2026-09-07, when they emptied a three-stack fleet's drain list in one tick.
        #
        #   unparsed > 0  the reply held rows we could not read. A wire-format fault
        #                 fails EVERY row, so the healthiest-looking possible answer --
        #                 no albums, no error, PN_OK -- is exactly what it produces.
        #   files > 0     find saw files and we resolved no album from any of them.
        #                 Whatever the reason, this host is not empty.
        #
        # Neither makes the source unreachable and neither stops the batch: the other
        # sources still gather, and this one is simply not concluded about. Silence is
        # the correct behaviour for a question we could not answer.
        $unparsed = 0
        if ($null -ne $picked -and $picked.PSObject.Properties['Unparsed']) {
            $unparsed = [int]$picked.Unparsed
        }
        $files = -1
        if ($null -ne $picked -and $picked.PSObject.Properties['Files']) {
            $files = [int]$picked.Files
        }

        # Same exclusion, and the same reason. 'Empty' and 'suspect' are conclusions about
        # a HOST -- they feed D14's retirement rule, which decides that a departed stack
        # will never be contacted again. The retry source is neither a host nor ever
        # departed, so nothing about it belongs in either list.
        if ($isRetry) { continue }

        $heldHere = ($ClaimHeld.ContainsKey([string]$name) -and [bool]$ClaimHeld[[string]$name])
        if ($candidates.Count -eq $before -and $null -ne $listed -and $listed -eq 0 -and -not $heldHere) {
            if ($unparsed -gt 0 -or $files -gt 0) {
                [void]$suspect.Add([string]$name)
                $reasons[[string]$name] = (
                    "listed 0 album(s) but find reported $files file(s) and " +
                    "$unparsed unreadable line(s) -- NOT treated as drained")
            }
            else {
                [void]$empty.Add([string]$name)
            }
        }
    }

    # THE MERGE. Retry candidates first, in their own order; then every stack's, oldest
    # first -- but TIER FIRST (overflow offload spec O7): an overflow box's unit enters
    # only a batch the stacks cannot fill, however old it is. Sort-Object is not stable
    # in Windows PowerShell 5.1, so source and position break ties explicitly and a tie
    # can never reorder between two Assembles.
    $ordered = @(@($candidates | Where-Object { $_.Retry }) +
                 @($candidates | Where-Object { -not $_.Retry } |
                   Sort-Object -Property Tier, OldestWrite, SourceIndex, Index))

    # An oversized unit comes in only as the FIRST thing in the batch. A refill round
    # (claims spec 5.4 step 7) starts from what the first round won, so it never can.
    $batchEmpty = ($TracksSoFar -eq 0 -and $BytesSoFar -eq 0)
    $units = @(Select-PnBatchUnit -Units @($ordered | ForEach-Object { $_.Unit }) `
                   -TargetTracks ([math]::Max($target - $TracksSoFar, 0)) `
                   -MaxBytes ([math]::Max($maxB - $BytesSoFar, [long]0)) `
                   -TakeFirst $batchEmpty)

    return [PSCustomObject]@{
        # The ROUTE, for the log line that says whether the one-command listing was
        # available. Distinct sources can differ; the set of routes is what changes.
        Source         = ((@($routes) | Sort-Object -Unique) -join '+')
        Unstageable    = @($unstageable)
        Units          = @($units)
        SkippedSources = @($skipped)
        FaultedSources = @($faulted)
        SkippedReasons = $reasons
        # ANSWERED, AND HAD NOTHING IN ITS DIRECTORY -- the only evidence of "drained"
        # there is. Measured from the raw listing, not from units contributed; see the
        # decision above. A source that is absent from this list AND from the
        # skipped/faulted lists was never visited, and "not looked at" must never read
        # as "empty".
        EmptySources   = @($empty)
        # ANSWERED, AND THE ANSWER CANNOT BE TRUSTED. Deliberately not folded into
        # EmptySources (it is the opposite) nor into SkippedSources (the host is up
        # and talking). Assemble reports these; the fleet concludes nothing from them.
        SuspectSources = @($suspect)
        # WHICH sources answered, by name. A departed source that is in neither this
        # list nor the skipped/faulted ones was NEVER VISITED -- retired, or its claims
        # refused -- and nothing may be concluded about it, in either direction.
        AnsweredSources = @($answeredNames)
        # How many sources actually ANSWERED. Assemble needs it to tell "the fleet is
        # down" from "the fleet has nothing to do": both produce an empty unit list, and
        # only one of them is a failure.
        SourcesAnswered = $answered
    }
}

# Source -> the skipped count last logged as `cooloff` (spec H). Assemble polls every
# PollIntervalSeconds while idle; logging the same count each time would bury the line.
$script:PnCoolOffLogged = @{}

function Write-PnCoolOffSummary {
    <#
        Says that selection skipped cooling albums on a source, and when the first comes back
        (spec H) -- only when that source's count CHANGES. Without it a box whose albums are
        all cooling off logs "nothing to assemble", identical to an empty stack.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config, [Parameter(Mandatory)][AllowEmptyString()][string]$Source,
        [Parameter(Mandatory)][int]$Skipped,
        # The earliest NotBefore (UTC) among the albums THIS selection skipped. Taken from
        # them, not from the index: the index also holds other sources' albums (the retry
        # source and 'default' share the bare key shape) and cooling albums no longer listed,
        # and "the first is selectable again at" read either one's time.
        [AllowNull()][Nullable[datetime]]$NextUtc = $null
    )
    $prev = -1
    if ($script:PnCoolOffLogged.ContainsKey($Source)) { $prev = [int]$script:PnCoolOffLogged[$Source] }
    if ($Skipped -eq $prev) { return }
    $script:PnCoolOffLogged[$Source] = $Skipped
    if ($Skipped -le 0) {
        if ($prev -gt 0) {
            Write-PnDecision -Config $Config -Level 'INFO' -Event 'cooloff' -What "no album on '$Source' is cooling off any more" `
                -Cause 'every cool-off there has expired or been cleared' -Next 'all its albums are selectable again'
        }
        return
    }
    # "Of them": the walk can stop before it has seen every cooling album on the source.
    $first = $(if ($null -ne $NextUtc) { "the first of them is selectable again at $(([datetime]$NextUtc).ToLocalTime().ToString('yyyy-MM-dd HH:mm'))" }
               else { 'pn-pipeline.ps1 status shows when the first is selectable again' })
    # retry -Source refuses the bare-keyed sources ('default', the retry source): name the
    # command that clears theirs.
    $bare  = ([string]::IsNullOrWhiteSpace($Source) -or $Source -eq 'default' -or $Source -eq $script:PnRetrySource)
    $clear = $(if ($bare) { "pn-pipeline.ps1 retry -Album <path> clears one" } else { "pn-pipeline.ps1 retry -Source '$Source' clears them all" })
    Write-PnDecision -Config $Config -Level 'INFO' -Event 'cooloff' `
        -What "skipped $Skipped album(s) on '$Source' that are cooling off" `
        -Cause 'a batch gave up on each of them after MaxTransientAttempts failed pulls (see their giveup lines)' `
        -Next "$first; $clear"
}

function Get-PnSourceSelection {
    <#
        Picks the units ONE SOURCE contributes, by whichever route it supports, and
        says which one it took.

        The fast path asks the transfer for a whole-source inventory -- one shell command
        over the existing connection, sizes and times for everything under CompletedPath.
        It replaces the entire walk, and because it returns the whole picture rather than
        a prefix of it, selection goes back to OLDEST FIRST: the property the bounded walk
        had to trade away to bound its cost.

        The slow path is that bounded walk, unchanged. It is not dead code -- an SFTP-only
        chroot has no shell to run find in, and a non-GNU find has no -printf -- so the
        fast path must be able to say "not available" and the caller must be told which
        route ran. A silent fall back to hundreds of round trips per batch is precisely the
        regression that would otherwise hide until someone went looking.

        Source is 'inventory' or 'walk'.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Transfer,
        [Parameter()][string]$Source = 'default',
        [scriptblock]$OnProgress,
        # What earlier sources already contributed, so this one fills the REMAINDER of
        # the batch rather than a fresh budget of its own.
        [Parameter()][int]$TracksSoFar = 0,
        [Parameter()][long]$BytesSoFar = 0,
        # The cool-off index Get-PnBatchSelection built once for every source; built here
        # when a caller passes none.
        [AllowNull()][hashtable]$CoolOff = $null
    )
    if ($null -eq $CoolOff) { $CoolOff = Get-PnPullCoolOffIndex -Config $Config }

    # PSObject.Methods rather than a required method: the Local seam does not implement
    # this, and neither does any test fake written before it existed.
    $inv = $null
    if ($Transfer.PSObject.Methods['TryGetSourceInventory']) {
        try { $inv = $Transfer.TryGetSourceInventory() }
        catch { $inv = $null }
    }

    if ($null -ne $inv) {
        $albums = @($inv.Albums)

        # WHAT THE HOST ACTUALLY HAD, counted BEFORE any filter below runs. This is the
        # only number that can answer "is this directory empty", and it is deliberately
        # not the unit count: every filter below drops albums that are still ON THE DISK,
        # so a source whose whole remainder is unstageable or attempt-exhausted yields
        # zero units from a directory that is not empty. Reading that as empty retires a
        # departed stack that still holds albums -- the one irreversible outcome in this
        # design. See Get-PnBatchSelection's EmptySources.
        $listed = @($albums).Count

        # Albums Windows cannot represent are dropped before anything else looks at them.
        # Left in, Path.Combine throws in Pull and the whole batch dies over one name.
        $unstageable = @($albums | Where-Object { -not (Test-PnStageableRelPath -RelPath $_.RelPath) } |
                         ForEach-Object { [string]$_.RelPath })
        if ($unstageable.Count -gt 0) {
            $albums = @($albums | Where-Object { Test-PnStageableRelPath -RelPath $_.RelPath })
        }

        # Filter BEFORE grouping: a cooling album must not carry its unit into the batch,
        # and a unit left with no albums must not appear at all.
        #
        # ONE index per listing (spec F), not an MD5 and a Test-Path per album: that ran over
        # the whole source whenever any counter existed -- 5,394 ms per poll over 3,000
        # albums with one counter (2026-09-21). Against THIS release, like every counter.
        #
        # $beforeCool, NOT $listed: $listed above is the raw count from BEFORE every filter,
        # returned as Listed, and Get-PnBatchSelection's EmptySources reads it to decide
        # whether a departed stack is empty. Reassigning it here would read a stack whose
        # remainder is all unstageable as empty and retire it.
        $cooling    = $CoolOff
        $beforeCool = @($albums).Count
        # A hashtable, so the filter scriptblock can update it: the earliest skipped NotBefore.
        $coolNext   = @{ Utc = $null }
        if ($cooling.Count -gt 0) {
            $albums = @($albums | Where-Object {
                $until = Get-PnPullCoolOffUntil -Index $cooling -Source $Source -RelPath $_.RelPath `
                            -TrackCount ([int]$_.TrackCount) -Bytes ([long]$_.Bytes)
                if ($null -ne $until -and ($null -eq $coolNext.Utc -or $until -lt $coolNext.Utc)) { $coolNext.Utc = $until }
                $null -eq $until
            })
        }
        Write-PnCoolOffSummary -Config $Config -Source $Source -Skipped ($beforeCool - @($albums).Count) -NextUtc $coolNext.Utc

        # Stamped at the only point that knows which connection produced this listing.
        # Everything downstream -- Pull's transfer and local directory, Prune's sweep,
        # the manifest -- reads it back off the album.
        foreach ($alb in $albums) {
            $alb | Add-Member -NotePropertyName Source -NotePropertyValue $Source -Force
        }

        # Group-PnPackingUnit already returns units sorted by OldestWrite.
        $units = @(Group-PnPackingUnit -Albums $albums)

        # Say what was read. One command is fast on a small source and distinctly not on a
        # large one -- 79.7s measured before the summing moved server-side -- and Assemble
        # being silent for that long is the exact fault its progress reporting was added to
        # fix. The caller throttles, so a quick inventory stays quiet.
        if ($OnProgress) {
            $tracks = [int](@($albums) | Measure-Object -Property TrackCount -Sum).Sum
            $bytes  = [long](@($albums) | Measure-Object -Property Bytes -Sum).Sum
            try { & $OnProgress @($albums).Count @($units).Count $tracks $bytes }
            catch { Write-Verbose "progress callback failed: $($_.Exception.Message)" }
        }

        # WHETHER THIS LISTING CAN BE BELIEVED, carried beside what it found. A source
        # that answered is not the same as a source that answered CORRECTLY, and only
        # the second may be read as evidence of anything.
        $unparsed = 0
        if ($null -ne $inv -and $inv.PSObject.Properties['Unparsed']) { $unparsed = [int]$inv.Unparsed }
        $files = -1
        if ($null -ne $inv -and $inv.PSObject.Properties['Files']) { $files = [int]$inv.Files }

        return [PSCustomObject]@{
            Source      = 'inventory'
            Unstageable = @($unstageable)
            # Albums the host reported, before filtering. NOT the unit count.
            Listed      = [int]$listed
            # Lines the reply held that could not be read. Non-zero means this
            # listing is evidence of nothing.
            Unparsed    = [int]$unparsed
            # Files find actually saw, or -1 for a reply that did not say. The
            # corroboration for "empty": no filter of ours can hide a file from it.
            Files       = [int]$files
            # CANDIDATES, not the batch: the oldest prefix of this source that could fit.
            # Get-PnBatchSelection merges every source's candidates and selects once.
            Units       = @(Select-PnBatchUnit -Units $units `
                               -TargetTracks ([math]::Max([int]$Config.BatchTargetTracks - $TracksSoFar, 0)) `
                               -MaxBytes ([math]::Max([long]$Config.BatchMaxGB * 1GB - $BytesSoFar, [long]0)))
        }
    }

    $walk = Get-PnBoundedBatchUnit -Config $Config -Transfer $Transfer -Source $Source -CoolOff $CoolOff `
                                   -OnProgress $OnProgress `
                                   -TracksSoFar $TracksSoFar -BytesSoFar $BytesSoFar
    return [PSCustomObject]@{
        Source      = 'walk'
        Unstageable = @($script:PnWalkUnstageable)
        # Albums the walk SAW, before filtering -- the walk's equivalent of the
        # inventory path's count, and read for the same reason.
        #
        # Safe despite the walk's early break: the break can only fire once a unit has
        # been chosen (the first unit is always taken), so a walk that stopped early
        # contributed units and is not a candidate for "empty" in any case.
        Listed      = [int]$script:PnWalkListed
        # The walk parses nothing off a wire and counts what it sees directly, so it
        # has no unreadable-line failure mode and needs no separate file corroboration.
        Unparsed    = 0
        Files       = -1
        Units       = @($walk)
    }
}

function Get-PnBoundedBatchUnit {
    <#
        Builds a batch by enumerating top-level entries one at a time and stopping as
        soon as the next one will not fit -- rather than listing the whole of
        CompletedPath and then selecting from it.

        The full listing exists only to support oldest-first ordering, which costs one
        SFTP round trip per directory across the entire backlog: measured at ~0.83s per
        directory over ~1,100 directories, that is ~16 minutes before EVERY batch, and it
        grows with the backlog rather than with the batch. Enumeration order is whatever
        the server returns; nothing starves, because Pull deletes what it takes and the
        head of the list is therefore always consumed.

        The one invariant that constrains stopping early: a packing unit is a top-level
        entry (Get-PnUnitName takes $parts[0]) and is never split, so a unit must be
        enumerated in full before it can be accepted. Descending one top-level entry at
        a time satisfies that by construction.

        Selection semantics match Select-PnBatchUnit exactly: always take at least one
        unit even if it alone is oversized, and STOP at the first unit that does not fit
        rather than skipping it for a smaller one. What it returns are CANDIDATES:
        Get-PnBatchSelection decides the batch over every source's candidates at once.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Transfer,
        [Parameter()][string]$Source = 'default',
        # Called once per top-level entry with (scanned, units, tracks, bytes). Optional so
        # this stays a pure function for the tests; Assemble supplies the throttled logger.
        [scriptblock]$OnProgress,
        # What earlier sources already contributed. The stop conditions below measure the
        # WHOLE batch, not this source's share of it.
        [Parameter()][int]$TracksSoFar = 0,
        [Parameter()][long]$BytesSoFar = 0,
        # See Get-PnSourceSelection: built here only when a caller passes none.
        [AllowNull()][hashtable]$CoolOff = $null
    )

    $targetTracks = [int]$Config.BatchTargetTracks
    $maxBytes     = [long]$Config.BatchMaxGB * 1GB

    $chosen = New-Object System.Collections.ArrayList
    $tracks = $TracksSoFar
    $bytes  = [long]$BytesSoFar

    $scanned = 0

    # Built once, not once per album. See Get-PnPullCoolOffIndex.
    $cooling = $(if ($null -ne $CoolOff) { $CoolOff } else { Get-PnPullCoolOffIndex -Config $Config })
    # Cooling albums skipped so far, for the cooloff line. SO FAR: the walk stops once the
    # batch is full, so this is a lower bound -- still the right trigger for the line,
    # which only says that a source's cooling albums changed.
    $walkSkipped = 0
    # And the earliest NotBefore among them (a hashtable, so the filter can update it).
    $walkNext = @{ Utc = $null }

    # Collected as the walk descends, so Get-PnBatchSelection can report them the same way
    # the inventory path does. Reset per call: this is a report of THIS enumeration.
    $script:PnWalkUnstageable = New-Object System.Collections.ArrayList
    # Reset per call for the same reason: this counts THIS enumeration.
    $script:PnWalkListed = 0

    # One session for the whole enumeration. The WinSCP seam's OpenSession builds a NEW
    # SSH session per call and disposes it, so without this the loop below pays a full
    # handshake -- process spawn, connect, key exchange, authentication -- for every
    # top-level entry it scans, on top of the round trip it is actually here for. Same
    # pin the empty-directory sweep uses; the Local seam's pair are no-ops.
    $Transfer.BeginSourceScan()
    try {
    foreach ($name in @($Transfer.ListUnitNames())) {
        $scanned++
        if ($OnProgress) { & $OnProgress $scanned $chosen.Count $tracks $bytes }
        $albums = @($Transfer.ListUnitAlbums($name))
        # Counted BEFORE the two filters below, which drop albums that are still on the
        # host's disk. See the Listed field on this function's caller.
        $script:PnWalkListed += @($albums).Count

        # Same rule as the inventory path: an album Windows cannot represent must never
        # reach a manifest, or Pull dies on Path.Combine and takes the batch with it.
        foreach ($bad in @($albums | Where-Object { -not (Test-PnStageableRelPath -RelPath $_.RelPath) })) {
            [void]$script:PnWalkUnstageable.Add([string]$bad.RelPath)
        }
        $albums = @($albums | Where-Object { Test-PnStageableRelPath -RelPath $_.RelPath })
        if ($albums.Count -eq 0) { continue }

        # The cool-off filter has to run HERE, not over a finished listing: a cooling unit
        # would otherwise sit at the head of the enumeration and consume batch slots.
        if ($cooling.Count -gt 0) {
            $before = @($albums).Count
            $albums = @($albums | Where-Object {
                $until = Get-PnPullCoolOffUntil -Index $cooling -Source $Source -RelPath $_.RelPath `
                            -TrackCount ([int]$_.TrackCount) -Bytes ([long]$_.Bytes)
                if ($null -ne $until -and ($null -eq $walkNext.Utc -or $until -lt $walkNext.Utc)) { $walkNext.Utc = $until }
                $null -eq $until
            })
            $walkSkipped += ($before - @($albums).Count)
        }
        if ($albums.Count -eq 0) { continue }

        # Stamped at the only point that knows which connection produced this listing.
        foreach ($alb in $albums) {
            $alb | Add-Member -NotePropertyName Source -NotePropertyValue $Source -Force
        }

        # Reuse the real aggregation so OldestWrite and the sums cannot drift from
        # what the full-listing path produces. All albums share one top-level entry,
        # so this is always exactly one unit.
        $unit = @(Group-PnPackingUnit -Albums $albums)[0]

        if ($chosen.Count -eq 0) {
            # ADDED to what a first claim round already won, not assigned over it.
            # Assigning reset the running total at the first unit, so the candidates were
            # measured against a fresh budget rather than what is left of the batch.
            #
            # Taken even when it does not fit, because this is a CANDIDATE: whether an
            # oversized unit enters the batch is decided once, over every source, by
            # Get-PnBatchSelection -- and only into an empty batch. Deciding it here, per
            # source, took a later stack's 4,000-track first unit into a batch that
            # already held 90 of its 100 tracks (2026-09-17).
            [void]$chosen.Add($unit)
            $tracks = $TracksSoFar + [int]$unit.TrackCount
            $bytes  = $BytesSoFar  + [long]$unit.Bytes
            continue
        }
        if (($tracks + [int]$unit.TrackCount) -gt $targetTracks) { break }
        if (($bytes  + [long]$unit.Bytes)     -gt $maxBytes)     { break }

        [void]$chosen.Add($unit)
        $tracks += [int]$unit.TrackCount
        $bytes  += [long]$unit.Bytes
    }
    }
    finally { $Transfer.EndSourceScan() }

    Write-PnCoolOffSummary -Config $Config -Source $Source -Skipped $walkSkipped -NextUtc $walkNext.Utc
    return @($chosen)
}

function New-PnManifest {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$BatchId,
        [Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Units,
        [Parameter(Mandatory)][datetime]$Now
    )

    $albums = New-Object System.Collections.ArrayList
    foreach ($u in $Units) {
        foreach ($a in @($u.Albums)) {
            [void]$albums.Add([PSCustomObject]@{
                RelPath    = $a.RelPath
                TrackCount = [int]$a.TrackCount
                Bytes      = [long]$a.Bytes
                Status     = 'pending'
                # WHICH STACK THIS CAME FROM. Pull needs it to pick a transfer and a
                # local directory, and Prune needs it to sweep the right host. Absent
                # only for a unit built before this field existed, which is the
                # single-source world -- hence 'default', the name a single-host
                # config's one source gets.
                #
                # Added HERE and not in Save-PnManifest: that function's fixed
                # property list is top-level only and Albums passes through whole, so
                # a field this literal does not create simply never exists.
                Source     = $(if ([string]::IsNullOrWhiteSpace([string]$a.Source)) { 'default' }
                               else { [string]$a.Source })
                # THE CLAIM (claims spec 5.5). Set by Assemble on albums it claimed; $null for
                # a source that does not claim (the retry source) and for any manifest written
                # before 2.30.0 -- Pull's ensure-claimed step adopts those. ClaimRelPath is
                # STORED rather than derived so a PipelineName change mid-batch cannot point
                # Pull at the wrong directory.
                ClaimSlot    = $(if ($a.PSObject.Properties['ClaimSlot']) { [string]$a.ClaimSlot } else { $null })
                ClaimRelPath = $(if ($a.PSObject.Properties['ClaimRelPath']) { [string]$a.ClaimRelPath } else { $null })
                # True once the commit rename is RECORDED. Only a committed album is this
                # pipeline's; until then a pulled copy is provisional (spec I4).
                Committed    = $false
            })
        }
    }

    return [PSCustomObject]@{
        BatchId    = $BatchId
        Phase      = 'assembled'
        CreatedUtc = $Now.ToUniversalTime().ToString('o')
        Albums     = @($albums)
        # When each source was first found down in this batch (spec B); see Set-PnSourceDown.
        SourceDown = @()
    }
}

function Get-PnBatchDir {
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$BatchId
    )
    return ([System.IO.Path]::Combine($Config.BatchesDir, $BatchId))
}

function Get-PnManifestPath {
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$BatchId
    )
    return ([System.IO.Path]::Combine((Get-PnBatchDir -Config $Config -BatchId $BatchId), 'manifest.json'))
}

function Save-PnManifest {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Manifest
    )
    $dir = Get-PnBatchDir -Config $Config -BatchId $Manifest.BatchId
    if (-not (Test-Path -LiteralPath $dir)) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }

    # Force Albums to serialise as a JSON array even when it holds one element or none:
    # ConvertTo-Json emits a bare object for a single-element array, and Get-PnManifest
    # would then hand callers something they cannot index.
    #
    # EVERY PROPERTY THAT MUST SURVIVE A RESTART HAS TO BE NAMED HERE. The reshape above
    # is deliberate, but it also silently discards anything a caller pinned onto the
    # manifest object -- so Abandoned and AbandonedReason are carried explicitly. They are
    # the difference between a batch that stays given-up-on and one the watchdog revives
    # every five minutes.
    $shaped = [PSCustomObject]@{
        BatchId         = $Manifest.BatchId
        Phase           = $Manifest.Phase
        CreatedUtc      = $Manifest.CreatedUtc
        Abandoned       = [bool]$Manifest.Abandoned
        AbandonedReason = [string]$Manifest.AbandonedReason
        Albums          = [object[]]@($Manifest.Albums)
        # When each source was first found down in this batch (spec B). Named here or it
        # would not survive a restart, and a restart would reset the outage budget.
        SourceDown      = [object[]]@(@($Manifest.SourceDown) | Where-Object { $null -ne $_ })
        # The batch has started staging (Pull sets it), so the marker is written (2.53.0).
        Staged          = [bool]$Manifest.Staged
        # The disk brake fired during Process: Collect charges no album (2.53.0, spec 3.3).
        BrakeFired      = [bool]$Manifest.BrakeFired
        # When Collect last rewound the batch after the brake; one automatic redo per batch.
        # Re-formatted from a [datetime], never [string]'d: the ConvertFrom-Json date trap.
        BrakeRedoneUtc  = $(if ($Manifest.BrakeRedoneUtc -is [datetime]) { ([datetime]$Manifest.BrakeRedoneUtc).ToUniversalTime().ToString('o') }
                            else { [string]$Manifest.BrakeRedoneUtc })
    }

    # Depth 5 is enough for manifest -> Albums -> properties and keeps the file readable.
    #
    # Atomic, not Set-Content: `status`, `watch` and `pn-report` all read this file from
    # another process while the watcher writes it. An in-place write refused those readers
    # outright ("used by another process") and, worse, handed some of them a half-written
    # album list that parsed cleanly. See Private/Atomic.ps1.
    $json = $shaped | ConvertTo-Json -Depth 5
    Write-PnFileAtomic -Path (Get-PnManifestPath -Config $Config -BatchId $Manifest.BatchId) -Content $json
    Save-PnStagingMarker -Config $Config -Manifest $shaped -Content $json
}

function Save-PnStagingMarker {
    <#
        The manifest, written beside the files it describes as PnInputDir\.pn-batch.json
        (2.53.0, spec 3.6). Root can be lost -- on 2026-10-14 a redeploy deleted it with the
        code folder -- while the staging trees survive; this is what `adopt` reads back.

        Only once the batch has staged (Staged, or any phase after 'assembled'): before Pull
        nothing is in the inbox and every album is still on its stack. Never at 'done':
        Housekeep has removed it by then. And NEVER OVER ANOTHER BATCH'S MARKER: that one is
        the evidence of a lost batch, and the gate stops on it.

        The other batch is told by the BatchId on the marker's first lines, without parsing
        the whole file: this runs on every save, and Ship saves once per album.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Manifest,
        [Parameter(Mandatory)][string]$Content
    )
    $in = [string]$Config['PnInputDir']
    if ([string]::IsNullOrWhiteSpace($in) -or -not [System.IO.Directory]::Exists($in)) { return }
    $phase = [string]$Manifest.Phase
    if ($phase -eq 'done') { return }
    if ($phase -eq 'assembled' -and -not [bool]$Manifest.Staged) { return }

    $path = Get-PnStagingMarkerPath -Config $Config
    $existing = $null
    if ([System.IO.File]::Exists($path)) {
        $head = ''
        try { $head = Read-PnFileWithRetry -Path $path } catch { return }
        $hit = [regex]::Match([string]$head, '"BatchId"\s*:\s*"([^"]*)"')
        if ($hit.Success) { $existing = $hit.Groups[1].Value } else { return }
    }
    # A STALE MARKER IS NOT EVIDENCE. One naming a batch whose manifest is still in Root and
    # that is done or abandoned records nothing lost: the gate let this batch stage, so none
    # of that batch's files are left (an abandoned batch's folders moved out, as its stop
    # tells the operator). Kept, it would deny this batch -- and every one after it -- a
    # marker of its own, so a lost Root could never be adopted back.
    if ($null -ne $existing -and $existing -ne [string]$Manifest.BatchId -and (Test-PnStaleStagingMarker -Config $Config -BatchId $existing)) {
        $existing = $null
    }
    if ($null -ne $existing -and $existing -ne [string]$Manifest.BatchId) { return }
    Write-PnFileAtomic -Path $path -Content $Content
}

function Test-PnStaleStagingMarker {
    <#
        True when the batch a marker names still has its manifest and is done or abandoned:
        that marker protects nothing. Anything else -- no manifest (a LOST batch), a live
        one, or a manifest that cannot be read -- is not stale.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$BatchId
    )
    $other = $null
    try { $other = Get-PnManifest -Config $Config -BatchId $BatchId } catch { return $false }
    if ($null -eq $other) { return $false }
    return ([bool]$other.Abandoned -or [string]$other.Phase -eq 'done')
}

function ConvertFrom-PnManifestTime {
    <#
        A manifest timestamp (CreatedUtc and friends) as a UTC [datetime], or $null.

        ONE PARSE, BECAUSE THERE WERE TWO AND THEY DISAGREED. Collect read CreatedUtc with
        InvariantCulture + RoundtripKind to bound PN's error log; Housekeep, twelve hundred
        lines away, read the SAME FIELD with a bare [datetime]::Parse to bound the temp
        sweep. Both windows gate destructive work -- one marks albums permanent, the other
        deletes files.

        WHY ONE PARSE, HONESTLY. An earlier version of this note claimed the bare
        [datetime]::Parse was a live culture defect -- that a non-Gregorian culture would
        return a WRONG date without throwing. MEASURED 2026-09-22 and THAT IS NOT TRUE of
        this field: CreatedUtc is ISO-8601 with a Z, and .NET's round-trip path parses it
        identically under ar-SA (whose default calendar IS UmAlQura) as under invariant.
        Culture never mattered here.

        What was actually wrong was having TWO parses of one field, twelve hundred lines
        apart, both gating destructive work -- one marking albums permanent, the other
        deleting files -- and no reason for them to agree beyond someone noticing. That is
        reason enough; it does not need a defect that is not there.

        The invariant + round-trip form is kept because it is the correct way to read an
        'o' string and says so at a glance, not because the alternative was breaking.
        Contrast ConvertFrom-PnLogLine in Logging.ps1, where the stamp is a PLAIN
        'yyyy-MM-dd HH:mm:ss' and culture genuinely does bite.

        TryParse rather than try/catch: a timestamp that cannot be read is a $null answer,
        not an exception, and every caller already treats $null as "I do not know when this
        batch started" and declines to do the destructive thing.
    #>
    [CmdletBinding()]
    param([Parameter()][AllowNull()][AllowEmptyString()][string]$Text)

    if ([string]::IsNullOrWhiteSpace($Text)) { return $null }
    $out = [datetime]::MinValue
    if (-not [datetime]::TryParse($Text, [Globalization.CultureInfo]::InvariantCulture,
                                  [Globalization.DateTimeStyles]::RoundtripKind, [ref]$out)) { return $null }
    return $out.ToUniversalTime()
}

function Get-PnManifest {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$BatchId
    )
    $path = Get-PnManifestPath -Config $Config -BatchId $BatchId
    $raw  = Read-PnFileWithRetry -Path $path
    if ($null -eq $raw) { return $null }
    if ([string]::IsNullOrWhiteSpace($raw)) {
        # Absent means "no such batch"; empty means the file is corrupt. Returning $null
        # for the second would tell Get-PnActiveManifest the batch is not running.
        throw "Manifest is empty: $path"
    }
    $m = $raw | ConvertFrom-Json

    # ConvertFrom-Json yields $null for an empty array and a bare object for a
    # one-element one; normalise so callers can always enumerate .Albums.
    $albums = @()
    if ($null -ne $m.Albums) { $albums = [object[]]@($m.Albums) }
    $m | Add-Member -NotePropertyName Albums -NotePropertyValue $albums -Force

    # Absent in manifests written before 2.51.0; a one-element array comes back bare.
    $down = @()
    if ($m.PSObject.Properties['SourceDown'] -and $null -ne $m.SourceDown) { $down = [object[]]@($m.SourceDown) }
    $m | Add-Member -NotePropertyName SourceDown -NotePropertyValue $down -Force

    return $m
}

function Get-PnActiveManifest {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    if (-not (Test-Path -LiteralPath $Config.BatchesDir)) { return $null }

    $dirs = @(Get-ChildItem -LiteralPath $Config.BatchesDir -Directory -ErrorAction SilentlyContinue |
              Sort-Object Name -Descending)
    foreach ($d in $dirs) {
        $m = Get-PnManifest -Config $Config -BatchId $d.Name
        if ($null -eq $m) { continue }
        if ($m.Phase -eq 'done') { continue }

        # ABANDONED is as final as DONE for the purpose of picking work, and this test is
        # the whole of the 2026-08-27 fix.
        #
        # A 'terminal' verdict used to live only in the watcher's memory: the loop broke,
        # the process exited, and the 5-minute watchdog TRIGGER -- which exists to revive a
        # watcher that crashed, and cannot tell that apart from one that stopped on purpose
        # -- started a fresh one that asked this function for work and got the same
        # hopeless batch straight back. Ten uploads of 699MB in 50 minutes, the attempt
        # counter climbing to 10 against a threshold of 3 because each restart added one.
        #
        # The PHASE is left exactly where it stopped, so `retry -Batch` only has to clear
        # this flag for the batch to resume from the phase it gave up in.
        if ($m.Abandoned) { continue }

        return $m
    }
    return $null
}

function Get-PnAbandonedMarkerPath {
    <#
        The marker that says "this batch is abandoned" WITHOUT opening its manifest.

        manifest.json stays authoritative -- the marker is an index, never a second source
        of truth, and every reader below re-reads the manifest before reporting anything.
    #>
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$BatchId
    )
    return ([System.IO.Path]::Combine((Get-PnBatchDir -Config $Config -BatchId $BatchId), 'abandoned'))
}

function Get-PnAbandonedIndexSentinelPath {
    param([Parameter(Mandatory)][hashtable]$Config)
    return ([System.IO.Path]::Combine([string]$Config.StateDir, 'abandoned-index-built'))
}

function Initialize-PnAbandonedIndex {
    <#
        ONE full pass over BatchesDir, ever, to backfill markers for batches abandoned
        before markers existed. Guarded by a sentinel in StateDir.

        Without this, upgrading would silently drop every already-abandoned batch off
        `status` -- which is the exact blind spot Get-PnAbandonedBatch exists to close,
        reintroduced by the optimisation meant to make it cheap. Bounding the scan by age
        instead would have the same effect on the oldest one, which is the one most likely
        to have been forgotten.

        A wiped StateDir re-runs it, which costs one scan and is harmless.

        THE SENTINEL IS ONLY WRITTEN AFTER A COMPLETE PASS. A manifest that could not be
        read this time -- locked mid-write, or torn -- yields $null, so that batch gets no
        marker; stamping the sentinel anyway would make an abandoned batch invisible to
        `status` FOR EVER, which is precisely the blind spot this exists to close. An
        incomplete pass simply runs again on the next call.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    if ([string]::IsNullOrWhiteSpace([string]$Config.StateDir)) { return }
    $sentinel = Get-PnAbandonedIndexSentinelPath -Config $Config
    if (Test-Path -LiteralPath $sentinel) { return }

    $complete = $true
    foreach ($d in @(Get-ChildItem -LiteralPath $Config.BatchesDir -Directory -ErrorAction SilentlyContinue)) {
        $m = Get-PnManifest -Config $Config -BatchId $d.Name
        if ($null -eq $m) { $complete = $false; continue }
        if ($m.Abandoned) {
            try { Set-PnAbandonedMarker -Config $Config -BatchId $d.Name } catch { $complete = $false }
        }
    }
    if (-not $complete) { return }
    try {
        if (-not (Test-Path -LiteralPath $Config.StateDir)) {
            New-Item -ItemType Directory -Path $Config.StateDir -Force | Out-Null
        }
        [System.IO.File]::WriteAllText($sentinel, (Get-Date).ToUniversalTime().ToString('o'))
    }
    # A sentinel that cannot be written never gives a WRONG answer, but it is not free
    # either: the full pass then runs on EVERY `status`, and `watch` calls status every
    # two seconds. If it persists, StateDir is not writable and that is the real fault.
    catch { }
}

function Set-PnAbandonedMarker {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$BatchId
    )
    $p = Get-PnAbandonedMarkerPath -Config $Config -BatchId $BatchId
    $dir = Split-Path -Parent $p
    if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    [System.IO.File]::WriteAllText($p, (Get-Date).ToUniversalTime().ToString('o'))
}

function Remove-PnAbandonedMarker {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$BatchId
    )
    $p = Get-PnAbandonedMarkerPath -Config $Config -BatchId $BatchId
    if (Test-Path -LiteralPath $p) { Remove-Item -LiteralPath $p -Force -ErrorAction SilentlyContinue }   # safety-allow: state marker
}

function Get-PnAbandonedBatch {
    <#
        Every batch the watcher has given up on and not yet been told to retry.

        Abandonment removes a batch from Get-PnActiveManifest, which is the point -- but
        that also removes it from `status`, and a batch that silently stops existing is
        how 2026-08-27 would look next time if nobody reported it. This is what puts it
        back in front of the operator, with the id `retry -Batch` needs.

        MARKER-INDEXED since 2.45.0, and the reason is a measurement. This listed EVERY
        directory under BatchesDir and ConvertFrom-Json'd every manifest -- and manifests
        are kept permanently by design, at ~26 batches a day. MEASURED 2026-09-21 with
        40-album manifests (18.5 KB each):

            100 batches      510 ms        5,000 batches   19,176 ms
          1,000 batches    3,839 ms        9,500 batches   35,930 ms   (~one year)

        ~3.8 ms per batch, linear, and ~176 MB of JSON parsed per call at a year. Its only
        caller is `Invoke-PnCommand status`, which pn-control calls from five places --
        including inside the `watch` loop, whose default refresh is 2 SECONDS. The watcher
        itself never calls it, so nothing about throughput degraded: what rotted was the
        operator tooling, and `watch` was the first thing to become unusable.

        A Test-Path per batch replaces a parse per batch. The manifest is still read for
        every marked batch, so the marker can never make `status` report something the
        manifest does not say -- a stale marker costs one parse and is then ignored.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    if (-not (Test-Path -LiteralPath $Config.BatchesDir)) { return @() }

    Initialize-PnAbandonedIndex -Config $Config

    $out = New-Object System.Collections.ArrayList
    $dirs = @(Get-ChildItem -LiteralPath $Config.BatchesDir -Directory -ErrorAction SilentlyContinue |
              Sort-Object Name -Descending)
    foreach ($d in $dirs) {
        # The whole optimisation: a stat, not a parse.
        if (-not (Test-Path -LiteralPath ([System.IO.Path]::Combine($d.FullName, 'abandoned')))) { continue }
        $m = Get-PnManifest -Config $Config -BatchId $d.Name
        # A marker whose manifest disagrees is stale -- a batch revived by an older build,
        # say. The manifest wins, and the marker is cleaned up on the way past.
        if ($null -eq $m -or -not $m.Abandoned) {
            try { Remove-PnAbandonedMarker -Config $Config -BatchId $d.Name } catch { }
            continue
        }
        [void]$out.Add([PSCustomObject]@{
            BatchId = $m.BatchId
            Phase   = $m.Phase
            Reason  = [string]$m.AbandonedReason
            Pending = @(@($m.Albums) | Where-Object { $_.Status -eq 'pending' }).Count
        })
    }
    return @($out)
}

function Set-PnManifestAbandoned {
    <#
        Give up on a batch, on disk, so that no later process picks it up again.

        Deliberately NOT a Phase value: Phase records what COMPLETED and is what a revived
        batch resumes from, and overwriting it would mean reconstructing it on retry. A
        flag beside it needs no restoring at all.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Manifest,
        [Parameter(Mandatory)][string]$Reason
    )
    Add-PnManifestProperty -Manifest $Manifest -Name 'Abandoned'       -Value $true
    Add-PnManifestProperty -Manifest $Manifest -Name 'AbandonedReason' -Value $Reason
    Save-PnManifest -Config $Config -Manifest $Manifest
    # The index Get-PnAbandonedBatch reads. AFTER the manifest, never before: a marker
    # without the manifest behind it would be read once, found stale, and removed.
    #
    # A MARKER THAT CANNOT BE WRITTEN MUST NOT LOSE THE BATCH. Get-PnAbandonedBatch skips
    # every unmarked directory, so swallowing this failure on its own would hide exactly
    # the batch this function is recording -- "a batch that silently stops existing".
    # Dropping the backfill sentinel makes the next `status` re-scan the manifests and
    # mark it, at the cost of one pass.
    try { Set-PnAbandonedMarker -Config $Config -BatchId ([string]$Manifest.BatchId) }
    catch {
        try {
            $s = Get-PnAbandonedIndexSentinelPath -Config $Config
            if (Test-Path -LiteralPath $s) { Remove-Item -LiteralPath $s -Force -ErrorAction SilentlyContinue }   # safety-allow: state marker
        }
        catch { }
    }
}

function Clear-PnManifestAbandoned {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Manifest
    )
    Add-PnManifestProperty -Manifest $Manifest -Name 'Abandoned'       -Value $false
    Add-PnManifestProperty -Manifest $Manifest -Name 'AbandonedReason' -Value ''
    Save-PnManifest -Config $Config -Manifest $Manifest
    try { Remove-PnAbandonedMarker -Config $Config -BatchId ([string]$Manifest.BatchId) } catch { }
}

function Add-PnManifestProperty {
    <#
        Set a property on a manifest whether or not it already has one. A manifest read
        back from JSON written before 2.17.0 has no Abandoned member at all, and assigning
        to a property a PSCustomObject does not have is a silent no-op -- the value simply
        does not stick, and the batch would be revived on the next tick as if nothing had
        been recorded.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][object]$Manifest,
        [Parameter(Mandatory)][string]$Name,
        [Parameter()][AllowNull()][AllowEmptyString()]$Value
    )
    if ($Manifest.PSObject.Properties[$Name]) { $Manifest.$Name = $Value }
    else { $Manifest | Add-Member -MemberType NoteProperty -Name $Name -Value $Value -Force }
}

function Get-PnSourceDownSince {
    # When this source was first found down in this batch (UTC), or $null: none recorded,
    # or a time that will not parse -- which must never be read as "long ago" and cede.
    [CmdletBinding()]
    param([Parameter(Mandatory)][object]$Manifest, [Parameter(Mandatory)][string]$Source)
    if (-not $Manifest.PSObject.Properties['SourceDown']) { return $null }
    $e = @(@($Manifest.SourceDown) | Where-Object { $null -ne $_ -and [string]$_.Source -eq $Source }) | Select-Object -First 1
    if ($null -eq $e) { return $null }
    # A [datetime] is read as one. PowerShell 7's ConvertFrom-Json parses an 'o' string into
    # [datetime] (Kind Utc); [string] on that renders it in invariant culture WITHOUT the Z,
    # and the parse below would then read it as local time -- off by the UTC offset
    # (Private/Progress.ps1, fixed bcf2e70, is the same trap). 5.1 keeps the string.
    if ($e.SinceUtc -is [datetime]) { return ([datetime]$e.SinceUtc).ToUniversalTime() }
    return (ConvertFrom-PnManifestTime -Text ([string]$e.SinceUtc))
}

function Set-PnSourceDown {
    <#
        Records that a source is down. The EARLIEST time is kept -- the budget runs from the
        first time this batch found it down -- and the reason is refreshed. An entry whose
        time will not parse is replaced by one dated now (Review Focus 4). Does not save.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][object]$Manifest, [Parameter(Mandatory)][string]$Source,
        [Parameter(Mandatory)][AllowEmptyString()][string]$Why, [datetime]$Now = (Get-Date)
    )
    if (-not $Manifest.PSObject.Properties['SourceDown'] -or $null -eq $Manifest.SourceDown) {
        Add-PnManifestProperty -Manifest $Manifest -Name 'SourceDown' -Value @()
    }
    $keep = @(@($Manifest.SourceDown) | Where-Object { $null -ne $_ -and [string]$_.Source -ne $Source })
    $since = $Now.ToUniversalTime().ToString('o')
    # RE-FORMATTED, never copied as [string]: see Get-PnSourceDownSince on the PS7 trap.
    $prev = Get-PnSourceDownSince -Manifest $Manifest -Source $Source
    if ($null -ne $prev) { $since = $prev.ToString('o') }
    $entry = [PSCustomObject]@{ Source = $Source; SinceUtc = $since; Why = $Why }
    $Manifest.SourceDown = [object[]]@($keep + $entry)
    return $entry
}

function Clear-PnSourceDown {
    # True when a record was removed: the source answers again. Does not save.
    [CmdletBinding()]
    param([Parameter(Mandatory)][object]$Manifest, [Parameter(Mandatory)][string]$Source)
    if (-not $Manifest.PSObject.Properties['SourceDown'] -or $null -eq $Manifest.SourceDown) { return $false }
    $all  = @(@($Manifest.SourceDown) | Where-Object { $null -ne $_ })
    $keep = @($all | Where-Object { [string]$_.Source -ne $Source })
    if ($keep.Count -eq $all.Count) { return $false }
    $Manifest.SourceDown = [object[]]$keep
    return $true
}

function Set-PnManifestPhase {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Manifest,
        [Parameter(Mandatory)]
        [ValidateSet('assembled','pulled','staged','processed','collected','shipped','done')]
        [string]$Phase
    )
    $Manifest.Phase = $Phase
    Save-PnManifest -Config $Config -Manifest $Manifest
}

function Set-PnAlbumStatus {
    <#
        `RelPath` alone stopped being a key the moment a batch could hold albums from
        two stacks. Two sources delivering `Artist/Album` gave one manifest two entries
        with that path, and marking one shipped marked both -- so the second was never
        sent and never quarantined, it just left the batch.

        -Source is OPTIONAL, and an empty one means "no source to match on" rather than
        "match the album whose source is empty": every existing caller passes none, and
        a caller threading a Source out of a manifest written before this field would
        otherwise match nothing at all.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Manifest,
        [Parameter(Mandatory)][string]$RelPath,
        # 'ceded': another pipeline, a reaper or an operator now has this album. Terminal and
        # NOT a failure -- no counter, no quarantine (claims spec 5.5).
        [Parameter(Mandatory)][ValidateSet('pending','shipped','quarantined','ceded')][string]$Status,
        [Parameter()][AllowEmptyString()][string]$Source
    )
    $scoped = -not [string]::IsNullOrWhiteSpace($Source)
    foreach ($a in @($Manifest.Albums)) {
        if ($a.RelPath -ne $RelPath) { continue }
        if ($scoped -and ([string]$a.Source) -ne $Source) { continue }
        $a.Status = $Status
        # WHERE it was quarantined, as the last phase that FINISHED: 'assembled' is a Pull
        # quarantine, 'pulled' a Stage one, and anything later came after Platinum Notes had
        # mastered it. The track budget counts only the last kind (Get-PnManifestProcessedTracks).
        if ($Status -eq 'quarantined') {
            $a | Add-Member -NotePropertyName QuarantinedAfterPhase -NotePropertyValue ([string]$Manifest.Phase) -Force
        }
    }
    Save-PnManifest -Config $Config -Manifest $Manifest
}
