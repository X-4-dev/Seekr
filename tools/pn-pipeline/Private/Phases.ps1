function New-PnPhaseResult {
    param(
        [Parameter(Mandatory)][bool]$Success,
        # 'safety' (2.53.0): the gate held the batch. Handled like 'systemic' -- the watcher
        # exits -- but the gate's own stop state does the alerting. See Private/Safety.ps1.
        [Parameter(Mandatory)][ValidateSet('ok','idle','transient','terminal','systemic','safety')][string]$Outcome,
        [Parameter(Mandatory)][string]$Message,
        [object]$Manifest = $null,
        # WHY, as a stable key the watcher compares between ticks. The Message can carry
        # figures that change every poll; the Key must not, or a steady state logs forever.
        [string]$Key = ''
    )
    return [PSCustomObject]@{
        Success  = $Success
        Outcome  = $Outcome
        Message  = $Message
        Manifest = $Manifest
        Key      = $Key
    }
}

function Invoke-PnAssemblePhase {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][Alias('Transfer')][object]$TransferSet,
        [Parameter(Mandatory)][datetime]$Now,
        # The registry read this tick, or $null for a config that has no registry.
        # $null means every single-host and hand-written-inventory deployment
        # behaves exactly as it did before chunk 5: no drain bookkeeping, no
        # retirement, no new log lines.
        [object]$Fleet = $null
    )

    # THE GATE FIRST (2.53.0), before claim maintenance: a lost batch's files in the staging
    # trees must stop the pipeline before its claims are released to /completed and pulled a
    # second time (spec 3.2), and a full disk must not start a batch at all.
    $gate = Invoke-PnSafetyCheck -Config $Config -Manifest $null
    if ($null -ne $gate) { return $gate }

    # A single transfer is a one-source fleet named 'default'.
    $TransferSet = ConvertTo-PnTransferSet -InputObject $TransferSet

    # Bounded: enumerate top-level entries only until the batch is full, rather than
    # walking the whole of CompletedPath and selecting from the result. The full listing
    # cost one round trip per directory across the entire backlog -- ~16 minutes before
    # every batch on the deployment this was measured on -- and bought nothing but
    # oldest-first ordering, which is not required.
    #
    # There is no quiet period. It existed to avoid taking an album that was still
    # arriving; albums are moved into CompletedPath by beets only once complete, so a
    # recent timestamp carries no such meaning, and waiting on it merely stalled the
    # pipeline whenever the queue fell below BatchTargetTracks.
    # Assemble is the ONE long phase that used to be entirely silent. Enumerating the
    # backlog over SFTP costs a round trip per top-level entry -- measured at ~0.83s, so a
    # large source can take many minutes -- and until it finished there was no log line, no
    # manifest and no batch. `status` showed "Enabled, BatchId (none)" the whole time,
    # which is indistinguishable from doing nothing at all.
    #
    # A line on entry timestamps the start; progress is throttled so a fast enumeration
    # stays quiet and a slow one reports every 30s.
    # Names the SOURCES, not $Config.CompletedPath. A fleet config has no top-level
    # CompletedPath -- it lives on each source -- so this line read "enumerating  -
    # target 500 track(s)" with an empty hole where the thing being enumerated goes.
    Write-PnLog -Config $Config -Level 'INFO' -Event 'assemble' `
        -Message ("enumerating $(Get-PnSourceSummary -Config $Config) - target " +
                  "$($Config.BatchTargetTracks) track(s) / $($Config.BatchMaxGB)GB")

    # A plain scriptblock, NOT .GetNewClosure(): a closure is rebound to a fresh dynamic
    # module where the module's own private functions -- Write-PnLog here -- are invisible.
    # The hashtable carries the mutable throttle state without needing one.
    $prog = @{ Last = Get-Date; Started = Get-Date }
    $onProgress = {
        param($scanned, $units, $tracks, $bytes)
        # Beat first, and unconditionally: enumerating a large source is the longest thing
        # Assemble does and the throttle below would otherwise let it run silent.
        Write-PnHeartbeat -Config $Config -Activity 'assemble'
        if (((Get-Date) - $prog.Last).TotalSeconds -lt $script:PnAssembleProgressSeconds) { return }
        $prog.Last = Get-Date
        Write-PnLog -Config $Config -Level 'INFO' -Event 'assemble' -Message (
            "scanning: {0} entr(ies) checked, {1} selected, {2} track(s), {3}GB, {4:n0}s elapsed" -f `
            $scanned, $units, $tracks, [math]::Round($bytes/1GB, 2), ((Get-Date) - $prog.Started).TotalSeconds)
    }

    # THE DRAIN LIST: present + (departed - retired).
    #
    # A DEPARTED STACK IS STILL GATHERED FROM. That is the whole reason departure is a
    # state rather than a delete -- the container stopped, but /completed is a host
    # directory and sshd is the host's, so the ordinary departure lists perfectly and
    # drains cleanly. Only a source PN has FINISHED with is excluded.
    $retiredNames = @()
    if ($null -ne $Fleet) {
        # Seekr reporting a name present un-retires it, before anything is excluded.
        #
        # ONLY ON A TICK THAT ACTUALLY READ THE REGISTRY. Un-retiring is a CONCLUSION,
        # and Sync-PnRetired's own contract is that the way back in "carries an explicit
        # statement from the fleet rather than a timer". On a cache-fallback tick
        # $Fleet.Present comes off fleet-cache.json, so this put a host retired as
        # 'unconfirmed' back on the drain list on the strength of a stale row nobody
        # had confirmed -- the same "a tick that could not read the registry concludes
        # nothing" rule Update-PnFleetDisposition already keeps.
        if ($Fleet.Ok) { Sync-PnRetired -Present @($Fleet.Present) }
        # Read regardless: a retired source stays excluded whether or not this tick
        # learned anything new, and that exclusion is not a conclusion.
        $retiredNames = @((Get-PnRetired).Keys)
    }

    # CLAIM MAINTENANCE BEFORE SELECTION (claims spec 5.4 steps 1-2): this pipeline's own
    # orphaned claims go back, other pipelines' stale ones are released and .pn-failed
    # expires -- before anything is listed, so what it frees is in THIS batch.
    try {
        $claimCtx = Invoke-PnClaimMaintenance -Config $Config -TransferSet $TransferSet -RetiredSources $retiredNames -Now $Now
    }
    catch {
        return (New-PnPhaseResult -Success $false -Outcome 'transient' -Message "claim maintenance failed: $($_.Exception.Message)")
    }

    # This pipeline's leftover ship temporaries: with no active batch, every one is an
    # orphan -- an abandoned batch never reaches the end of Ship. At most hourly: it opens a
    # session to the destination, and Assemble runs every poll while the fleet is idle.
    if (((Get-Date) - $script:PnLastShipSweep).TotalMinutes -ge 60) {
        $script:PnLastShipSweep = Get-Date
        try {
            $destT = (ConvertTo-PnTransferSet -InputObject $TransferSet).Destination()
            if ($destT.PSObject.Methods['SweepShipTemps']) {
                $sweepId = Get-PnPipelineIdentity -Config $Config
                $gone = [int]$destT.SweepShipTemps($sweepId.Name, $sweepId.Token)
                if ($gone -gt 0) {
                    Write-PnLog -Config $Config -Level 'WARN' -Event 'assemble' -Message "removed $gone orphaned ship temporar(ies) from the destination"
                }
            }
        }
        catch {
            Write-PnLog -Config $Config -Level 'WARN' -Event 'assemble' -Message "ship temporary sweep failed: $($_.Exception.Message)"
        }
    }

    try {
        $picked = Get-PnBatchSelection -Config $Config -TransferSet $TransferSet `
                                       -OnProgress $onProgress -RetiredSources $retiredNames `
                                       -ClaimHeld $claimCtx.Held -ClaimRefused @($claimCtx.Refused.Keys)
    }
    catch { return (New-PnPhaseResult -Success $false -Outcome 'transient' -Message "list failed: $($_.Exception.Message)") }

    Update-PnFleetDisposition -Config $Config -Fleet $Fleet -Picked $picked

    $selected = @($picked.Units)

    # Said out loud, EVERY time -- not on transition like the route line below. A source
    # that stops answering is the one fleet failure with no other symptom: the wanted
    # list still drains and batches still ship, just from half the stacks, and nothing
    # else in the pipeline notices. A skip that is not said is the failure this rule
    # exists to prevent.
    if (@($picked.SkippedSources).Count -gt 0) {
        # WITH THE REASON. 'connection refused', 'no such directory' and 'permission
        # denied' are three different mornings, and the name alone sends an operator to
        # a host with nothing to go on.
        $why = @(@($picked.SkippedSources) | ForEach-Object {
            $r = ''
            if ($picked.PSObject.Properties['SkippedReasons'] -and $picked.SkippedReasons) {
                $r = [string]$picked.SkippedReasons[$_]
            }
            if ([string]::IsNullOrWhiteSpace($r)) { "$_" } else { "$_ ($r)" }
        })
        Write-PnLog -Config $Config -Level 'WARN' -Event 'assemble' -Message (
            "skipped $(@($picked.SkippedSources).Count) unreachable source(s): " +
            (($why -join '; ')) + " - their albums are NOT in this batch")
    }

    # A FAULTED source is a different message and a different level, because it
    # sends the operator somewhere else. "unreachable" means go and look at the
    # host; this means go and look at the log and the code. Reported as an ERROR
    # and as an alert, since it will otherwise repeat silently on every tick and
    # look exactly like a stack that is merely down.
    $faulted = @()
    if ($picked.PSObject.Properties['FaultedSources']) { $faulted = @($picked.FaultedSources) }
    if ($faulted.Count -gt 0) {
        $detail = @($faulted | ForEach-Object {
            $r = ''
            if ($picked.PSObject.Properties['SkippedReasons'] -and $picked.SkippedReasons) {
                $r = [string]$picked.SkippedReasons[$_]
            }
            if ([string]::IsNullOrWhiteSpace($r)) { "$_" } else { "$_ ($r)" }
        })
        # The LINE every tick, like the skipped-sources warning: a fault that is
        # not said is the failure this exists to prevent.
        Write-PnLog -Config $Config -Level 'ERROR' -Event 'assemble' -Message (
            "$($faulted.Count) source(s) FAULTED rather than being unreachable: " +
            (($detail -join '; ')) + " - this looks like a defect in the pipeline, " +
            "not a host that is down. Their albums are NOT in this batch.")

        # The ALERT only on CHANGE. Alerts reach ntfy, and a defect persists
        # until someone fixes it -- one push per poll would train the operator to
        # mute the channel, which costs every future alert too. Same rule the
        # unstageable set follows, and for the same reason.
        $faultKey = (@($faulted | Sort-Object) -join '|')
        if ($faultKey -ne $script:PnLastFaulted) {
            $script:PnLastFaulted = $faultKey
            Add-PnPendingAlert -Config $Config -Message (
                "Assemble faulted on $($faulted.Count) source(s): " + (($detail -join '; ')) +
                ". This is a pipeline defect rather than an unreachable host - check the " +
                "log, not the server.")
        }
    }
    elseif ($script:PnLastFaulted -ne '') {
        # Recovered. Cleared so a fault that comes back alerts again rather than
        # being swallowed as "already reported".
        $script:PnLastFaulted = ''
    }

    # A SOURCE WHOSE LISTING CANNOT BE BELIEVED. Said EVERY tick and at ERROR, for the
    # same reason the skipped-sources warning is: this is the failure with no other
    # symptom. The fleet drains, batches ship, and one host quietly contributes nothing
    # while its disk fills. On 2026-09-07 it emptied a three-stack drain list in a
    # single tick and the only visible trace was an 'enumerating' line that never moved.
    $suspect = @()
    if ($picked.PSObject.Properties['SuspectSources']) { $suspect = @($picked.SuspectSources) }
    if ($suspect.Count -gt 0) {
        $detail = @($suspect | ForEach-Object {
            $r = ''
            if ($picked.PSObject.Properties['SkippedReasons'] -and $picked.SkippedReasons) {
                $r = [string]$picked.SkippedReasons[$_]
            }
            if ([string]::IsNullOrWhiteSpace($r)) { "$_" } else { "$_ ($r)" }
        })
        Write-PnLog -Config $Config -Level 'ERROR' -Event 'assemble' -Message (
            "$($suspect.Count) source(s) answered with a listing that cannot be " +
            "trusted: " + (($detail -join '; ')) + " - they are NOT empty and will " +
            "NOT be retired, but nothing was gathered from them either.")

        # On CHANGE only, like the faulted alert: this persists until someone fixes it,
        # and one push per poll is how an operator learns to mute the channel.
        $suspectKey = (@($suspect | Sort-Object) -join '|')
        if ($suspectKey -ne $script:PnLastSuspect) {
            $script:PnLastSuspect = $suspectKey
            Add-PnPendingAlert -Config $Config -Message (
                "$($suspect.Count) download source(s) list as empty but are not: " +
                (($detail -join '; ')) + ". Albums on them cannot be gathered until " +
                "this is fixed. Run diagnose-gather.ps1 against them.")
        }
    }
    elseif ($script:PnLastSuspect -ne '') {
        $script:PnLastSuspect = ''
    }

    # Which route ran is worth saying: 'inventory' is one command for the whole source,
    # 'walk' is a round trip per directory, and a source that quietly stops answering the
    # first would otherwise go back to costing minutes a batch with nothing to show for it.
    #
    # On TRANSITION only. Assemble runs every poll interval and on an empty source that is
    # forever, which is why the loop already logs 'idle' just once; a route line every tick
    # would put that noise straight back.
    #
    # Assigned, not inlined into the argument: `if` is not an expression in Windows
    # PowerShell 5.1, and using it as one is a PARSE error -- so the whole module fails to
    # import and every test in the suite fails with "No modules named 'PnPipeline'".
    #
    # Only when a route was actually taken. With every source skipped there is no route
    # at all, and an empty one is not 'inventory' -- so this used to announce that it had
    # walked the source directory by directory, on a tick where it had reached no source.
    if (-not [string]::IsNullOrWhiteSpace([string]$picked.Source) -and
        $picked.Source -ne $script:PnLastAssembleRoute) {
        $script:PnLastAssembleRoute = $picked.Source
        $routeNote = 'walked the source directory by directory - no remote shell for the one-command listing'
        if ($picked.Source -eq 'inventory') { $routeNote = 'read the source in one command (find)' }
        Write-PnLog -Config $Config -Level 'INFO' -Event 'assemble' -Message $routeNote
    }

    # Albums whose names Windows cannot represent were dropped by selection -- they can
    # never be staged, so leaving them in would kill the batch on Path.Combine. Say so, but
    # ONLY when the set changes: this condition persists until somebody renames them at the
    # source, and Assemble runs every poll.
    $bad = @($picked.Unstageable)
    $badKey = ($bad -join '|')
    if ($badKey -ne $script:PnLastUnstageable) {
        $script:PnLastUnstageable = $badKey
        if ($bad.Count -gt 0) {
            $shown = ($bad | Select-Object -First 3) -join ', '
            $more  = ''
            if ($bad.Count -gt 3) { $more = " (and $($bad.Count - 3) more)" }
            Write-PnLog -Config $Config -Level 'WARN' -Event 'assemble' -Message (
                "$($bad.Count) album(s) cannot be staged on Windows and were skipped: $shown$more")
            Add-PnPendingAlert -Config $Config -Message (
                "$($bad.Count) album(s) in $(Get-PnSourceSummary -Config $Config) have names Windows cannot " +
                "represent (a ':', '?', '|' or '*') and will never process. Rename them at the " +
                "source. First: $shown")
        }
    }

    if ($selected.Count -eq 0 -and $claimCtx.Refused.Count -gt 0) {
        Write-PnClaimRefusals -Config $Config -Context $claimCtx
    }

    if ($selected.Count -eq 0) {
        # NOT IDLE when nothing answered. An empty batch has two causes that look
        # identical from here -- every source is empty, or every source is unreachable --
        # and reporting the second as 'idle' is the failure-as-plausible-value shape this
        # design keeps warning about, one level up: the watcher logs 'idle' once and then
        # sits silent while the whole fleet is down. It also lost a behaviour a
        # single-host deployment had before the fleet existed, where a download server
        # that would not answer failed Assemble outright.
        $answered = 1
        if ($picked.PSObject.Properties['SourcesAnswered']) { $answered = [int]$picked.SourcesAnswered }
        # Faulted sources count here too: if NOTHING answered, an empty batch is a
        # failure whether the sources were down or the pipeline broke on them.
        # Leaving faults out would let a defect that hits every source read as an
        # idle pipeline, which is the same silence this branch exists to remove.
        $unanswered = @($picked.SkippedSources) + $faulted
        if ($answered -eq 0 -and $unanswered.Count -gt 0) {
            return (New-PnPhaseResult -Success $false -Outcome 'transient' -Message (
                "no source could be listed: " + ((@($unanswered) -join ', '))))
        }
        # NAME THE OTHER PIPELINE when it holds claims. Claimed albums are never listed, so a
        # box whose stacks another box has claimed looks exactly like a box with empty stacks.
        # MEASURED 2026-09-17: X-4 logged "nothing to assemble" while WIN-21GIN19L4E0 held all
        # 412 albums on both stacks, and it took a diagnostic script to say why. Still 'idle':
        # the other box is working, and nothing here is wrong. Starts with the same words so
        # `pn-control.ps1 status` still reads it as idle.
        $others = Get-PnOtherClaimSummary -Context $claimCtx
        if (-not [string]::IsNullOrWhiteSpace($others.Text)) {
            return (New-PnPhaseResult -Success $false -Outcome 'idle' -Key "claimed:$($others.Key)" -Message (
                "nothing to assemble that another pipeline has not claimed: $($others.Text)"))
        }
        return (New-PnPhaseResult -Success $false -Outcome 'idle' -Key 'empty' -Message 'nothing to assemble')
    }

    # What SELECTION produced, kept only to measure the trim against. The batch's own
    # figures are taken below, after it -- see the log line at the end of this function.
    $pickedUnits  = $selected.Count
    $pickedTracks = [int](($selected | Measure-Object -Property TrackCount -Sum).Sum)
    $pickedBytes  = [long](($selected | Measure-Object -Property Bytes -Sum).Sum)

    # Trim to what the disk can actually hold, dropping whole units from the tail.
    while ($selected.Count -gt 1) {
        $bytes = [long](($selected | Measure-Object -Property Bytes -Sum).Sum)
        if (Test-PnDiskHeadroom -Config $Config -Bytes $bytes) { break }
        $selected = @($selected[0..($selected.Count - 2)])
    }
    $bytes = [long](($selected | Measure-Object -Property Bytes -Sum).Sum)

    # MEASURED AFTER THE TRIM, and that is the fix. This was taken above the loop, so the
    # completion line reported the SELECTION's track count beside the SHIPPED batch's
    # album count and bytes -- one line describing two different batches. On the
    # production box on 2026-09-11 it read "264 album(s), 4046 track(s), 70.57GB" over a
    # manifest holding 2,926 tracks, and the 1,120-track gap was the only trace the trim
    # left anywhere.
    $tracks = [int](($selected | Measure-Object -Property TrackCount -Sum).Sum)

    # SAY THAT THE DISK SIZED THIS BATCH. Trimming is correct behaviour -- degrade rather
    # than fail -- but it was entirely silent, so a batch limited by free space and a
    # batch limited by an empty source produced identical logs. An operator who has set
    # BatchTargetTracks and BatchMaxGB and sees neither reached has no way from here to
    # learn that a third limit applied, and reasonably concludes the limits are ignored.
    #
    # Every batch, not on transition: unlike a faulted source this is not a condition
    # that persists until someone fixes it -- it is a property of THIS batch, and the
    # figures differ each time. One WARN line per batch, and no alert: the disk staying
    # full is a steady state, and an ntfy push per batch is how an operator learns to
    # mute the channel.
    if ($selected.Count -lt $pickedUnits) {
        Write-PnLog -Config $Config -Level 'WARN' -Event 'assemble' -Message (
            ("disk headroom trimmed this batch: dropped {0} unit(s), {1} track(s), {2}GB " +
             "of the {3} unit(s)/{4} track(s)/{5}GB selected. FREE SPACE on the staging " +
             "volume(s), not BatchTargetTracks ({6}) or BatchMaxGB ({7}GB), is what sized " +
             "it - input and output coexist until Housekeep, so a batch needs 1x its bytes " +
             "on the PnInputDir volume and {9}x (OutputSizeRatio) on the PnOutputDir one, " +
             "plus DiskMarginGB ({8}GB) on each.") -f `
            ($pickedUnits - $selected.Count), ($pickedTracks - $tracks),
            [math]::Round(($pickedBytes - $bytes)/1GB, 2),
            $pickedUnits, $pickedTracks, [math]::Round($pickedBytes/1GB, 2),
            $Config.BatchTargetTracks, $Config.BatchMaxGB, $Config.DiskMarginGB,
            (Get-PnOutputSizeRatio -Config $Config))
    }
    if (-not (Test-PnDiskHeadroom -Config $Config -Bytes $bytes)) {
        Add-PnPendingAlert -Config $Config -Message "Disk headroom refuses even one unit ($([math]::Round($bytes/1GB,1))GB)"
        return (New-PnPhaseResult -Success $false -Outcome 'transient' -Message 'insufficient disk headroom')
    }

    $batchId = New-PnBatchId -Now $Now -Config $Config

    # CLAIM what was selected (claims spec 5.4 steps 5-7). Only a won album enters the
    # manifest; an unclaimed source (the retry source, a transfer without claims) passes
    # through unchanged.
    $claim    = Invoke-PnAssembleClaims -Config $Config -TransferSet $TransferSet -Units $selected `
                                        -BatchId $batchId -Context $claimCtx
    $selected = @($claim.Units)
    if ($claim.Lost -gt 0) {
        $selected = @(Invoke-PnAssembleRefill -Config $Config -TransferSet $TransferSet -Won $selected `
                          -BatchId $batchId -Context $claimCtx -NextSlot $claim.NextSlot `
                          -RetiredSources $retiredNames -FirstLost $claim.Lost -OnProgress $onProgress)
    }
    Write-PnClaimRefusals -Config $Config -Context $claimCtx

    if ($selected.Count -eq 0) {
        Remove-PnUnusedClaimBatch -Config $Config -TransferSet $TransferSet -BatchId $batchId -Context $claimCtx
        # IDLE ONLY WHEN ANOTHER PIPELINE TOOK THEM. Nothing won and nothing lost means the claims
        # themselves did not work (refused, a claim command with no answer, FAILED, XDEV, NESTED).
        # 'idle' is said once and then nothing, while the same albums are selected and fail to
        # claim again on every poll.
        if ($claim.Lost -eq 0) {
            $why = 'no selected album could be claimed, and none was lost to another pipeline; see the per-album claim lines'
            if ($claimCtx.Refused.Count -gt 0) {
                $why = "claiming was refused on: " + ((@($claimCtx.Refused.Keys) | Sort-Object) -join ', ')
            }
            return (New-PnPhaseResult -Success $false -Outcome 'transient' -Message $why)
        }
        return (New-PnPhaseResult -Success $false -Outcome 'idle' -Key 'lost' -Message 'every selected album was claimed by another pipeline')
    }
    $tracks = [int](($selected | Measure-Object -Property TrackCount -Sum).Sum)
    $bytes  = [long](($selected | Measure-Object -Property Bytes -Sum).Sum)

    $manifest = New-PnManifest -BatchId $batchId -Units $selected -Now $Now
    Save-PnManifest -Config $Config -Manifest $manifest

    Write-PnLog -Config $Config -Level 'INFO' -Event 'assemble' -Batch $batchId `
        -Message "$(@($manifest.Albums).Count) album(s), $tracks track(s), $([math]::Round($bytes/1GB,2))GB"

    return (New-PnPhaseResult -Success $true -Outcome 'ok' -Message "assembled $batchId" -Manifest $manifest)
}

function Invoke-PnPullPhase {
    <#
        Fetches each album through ITS OWN source's transfer, and stages it under a
        directory scoped to that source.

        Both halves matter. Two stacks can hold `Artist/Album`, and before this they
        pulled into one local directory and merged into a single album of mixed
        tracks -- the design's 10.1 collision one layer below where it expects it,
        and PN is the only component that can see both copies.

        CHUNKED, AND OWNERSHIP IS DECIDED AT COMMIT (2.30.0; claims spec 5.6-5.7). The
        batch moves in chunks of about PullChunkGB. Each chunk's verified albums are
        COMMITTED -- renamed into this pipeline's .committed area on the stack and emptied
        -- before the next chunk starts, so a stack frees space as the batch moves instead
        of holding all of it until the end. A pulled copy is PROVISIONAL until then: if
        another pipeline released the claim meanwhile, the commit answers CEDED and the
        copy is discarded. Sources that do not claim (the retry source, test fakes) keep
        the pre-2.30.0 path through Invoke-PnPullDelete.

        A FAILED CHUNK DOES NOT END THE PASS. Pull used to stop at the first chunk with an
        album to retry, and every later chunk sat claimed but untouched until the next tick
        -- idle long enough, reaped for another box. Now every chunk runs, and the phase is
        transient at the end. Only a stack that has stopped answering sits out the rest of
        the pass (step 5), so a link outage spends no attempts on albums it never tried.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][Alias('Transfer')][object]$TransferSet,
        [Parameter(Mandatory)][object]$Manifest
    )

    # A single transfer is a one-source fleet named 'default'.
    $TransferSet = ConvertTo-PnTransferSet -InputObject $TransferSet
    $claimCache  = @{}
    $identity    = $null

    # THE STAGING MARKER STARTS HERE (2.53.0, spec 3.6): from now on the inbox can hold albums
    # no stack has any more, so the manifest is also written beside them.
    if (-not [bool]$Manifest.Staged) {
        Add-PnManifestProperty -Manifest $Manifest -Name 'Staged' -Value $true
        Save-PnManifest -Config $Config -Manifest $Manifest
    }

    # FIRST: a stack with no recorded claim in this batch may still hold one whose reply was
    # lost, hiding its album from every pipeline. Nothing there is this pipeline's; give it
    # back now rather than at the end of Pull or the next Assemble.
    Invoke-PnReleaseUnrecordedClaims -Config $Config -TransferSet $TransferSet -Manifest $Manifest

    # Claims that could not be released when their albums were given up or ceded (spec C).
    $null = Invoke-PnRetryPendingRelease -Config $Config -TransferSet $TransferSet -Manifest $Manifest

    # For the pass summary (spec H): what this pass did, in one line at its end.
    $passCommitted = 0; $passGaveUp = 0; $passNotCharged = 0
    # Sources whose outage this pass FOUND (a new record): they already have their DOWN line,
    # so the end-of-pass "still DOWN" line skips them.
    $freshDown = @{}

    $chunkGB = [double]$Config['PullChunkGB']
    if ($chunkGB -le 0) { $chunkGB = 10 }
    $chunkBytes = [long]($chunkGB * 1GB)

    # Resume: a copy already staged is TRUSTED -- never pulled again -- only where its source's
    # copy may be gone for good: a source that does not claim (the retry source), whose album
    # was deleted as soon as a copy verified. A CLAIMED album that is not committed still has
    # its whole copy in its slot (a commit that landed reads TOMB in ensure-claimed), so it is
    # pulled again and the seam verifies it against the stack before the commit. Trusting a
    # count there committed interrupted pulls and emptied the only whole copy.
    $pending = @(@($Manifest.Albums) | Where-Object { $_.Status -eq 'pending' -and -not $_.Committed })
    $isLocalComplete = @{}
    foreach ($a in $pending) {
        $src = Get-PnAlbumSource -Album $a
        $localDir = Get-PnSourceStagePath -InputDir $Config.PnInputDir -Source $src -RelPath $a.RelPath
        $complete = Test-PnLocalCopyComplete -LocalDir $localDir -TrackCount ([int]$a.TrackCount)
        if ($complete -and ($a.ClaimRelPath -or $null -ne (Get-PnClaimingTransfer -TransferSet $TransferSet -Source $src -Cache $claimCache))) {
            $complete = $false
            Write-PnLog -Config $Config -Level 'INFO' -Event 'pull' -Batch $Manifest.BatchId -Album $a.RelPath `
                -Message "a staged copy is present; pulled again so '$src' verifies it before it is committed"
        }
        $isLocalComplete[(Get-PnAlbumIdentity -Source $src -RelPath $a.RelPath)] = $complete
        if ($complete) {
            Write-PnLog -Config $Config -Level 'INFO' -Event 'pull' -Batch $Manifest.BatchId `
                -Album $a.RelPath -Message "already present, reconciled (source $src)"
        }
    }

    # $pullBytes, NOT $byRel, and the name is the fix.
    #
    # This map was called $byRel, and so is a DIFFERENT map inside
    # Invoke-PnParallelTransfer -- the function that invokes the callback below, where
    # it holds RelPath -> the ITEM object rather than RelPath -> bytes. A scriptblock
    # resolves a variable it does not define by walking the RUNTIME call stack, not the
    # scope it was written in, so the callback read the pool's map and threw casting an
    # object to a long. The pool swallows callback faults by design, so Write-PnProgress
    # was simply never reached and Pull's progress bar never worked once in production.
    # Found by running a real batch and reading the error stack; no test saw it, because
    # New-PnLocalTransfer calls the callback directly and never puts the pool on the
    # stack. Ship was correct only because it happened to name its map $shipBytes.
    # Keyed on (source, path), not path: two sources' copies of one album are two
    # rows with two sizes, and a path-keyed table would bill both to one of them.
    $pullBytes = @{}
    foreach ($mA in @($Manifest.Albums)) {
        $pullBytes[(Get-PnAlbumIdentity -Source $mA.Source -RelPath $mA.RelPath)] = [long]$mA.Bytes
    }
    $toTransfer = @($pending | Where-Object {
        -not $isLocalComplete[(Get-PnAlbumIdentity -Source (Get-PnAlbumSource -Album $_) -RelPath $_.RelPath)] })
    $pullTotal      = $toTransfer.Count
    $pullBytesTotal = [long](@($toTransfer | ForEach-Object { $pullBytes[(Get-PnAlbumIdentity -Source $_.Source -RelPath $_.RelPath)] }) |
                             Measure-Object -Sum).Sum
    if ($pullTotal -gt 0) {
        # Entry lines matter because each of these phases is a single blocking call that
        # can run for many minutes with nothing to show.
        Write-PnLog -Config $Config -Level 'INFO' -Event 'pull' -Batch $Manifest.BatchId `
            -Message ("starting: $pullTotal album(s), about $([math]::Round($pullBytesTotal / 1GB, 2))GB down from " +
                      ((@($toTransfer | ForEach-Object { Get-PnAlbumSource -Album $_ } | Sort-Object -Unique) -join ', ')))
    }

    # In-flight progress, on THIS thread (see Invoke-PnParallelTransfer), throttled to ~1/s
    # with the final item always written. $ok is READ, and that is the whole point: a
    # failed album used to advance this bar by its full size, so the display could reach
    # 100% over work that did not happen. Counted across chunks, so the bar spans the batch.
    $pp = @{ Bytes = [long]0; Moved = 0; Done = 0; Last = [datetime]::MinValue }
    $onPulled = {
        param($done, $total, $item, $ok)
        $pp.Done++
        if ($ok) {
            $pp.Moved++
            $pp.Bytes += [long]$pullBytes[(Get-PnAlbumIdentity -Source $item.Source -RelPath $item.RelPath)]
        }
        if ($pp.Done -lt $pullTotal -and ((Get-Date) - $pp.Last).TotalMilliseconds -lt 1000) { return }
        $pp.Last = Get-Date
        Write-PnProgress -Config $Config -BatchId $Manifest.BatchId -Phase 'pull' `
            -Done $pp.Moved -Total $pullTotal -BytesDone $pp.Bytes -BytesTotal $pullBytesTotal
    }

    # The progress touch (spec 5.6): at most every 60s, from the pool's wait loop. Its
    # state is named $pullTouch for the same runtime-scope reason as $pullBytes.
    $pullTouch = @{ Transfer = $null; Name = ''; Batch = [string]$Manifest.BatchId; Last = [datetime]::MinValue }
    $onPoll = {
        if ($null -eq $pullTouch.Transfer) { return }
        if (((Get-Date) - $pullTouch.Last).TotalSeconds -lt 60) { return }
        $pullTouch.Last = Get-Date
        [void]$pullTouch.Transfer.TouchClaim($pullTouch.Name, $pullTouch.Batch)
    }

    $transient = ''
    # Stacks that stopped answering during this pass (step 5): name -> why. Their albums stay
    # pending, untouched and uncounted, for the next attempt.
    $stackDown = @{}
    # (Split-PnPullChunk), NEVER @(...): it returns ,$list like Split-PnBatch.
    foreach ($chunk in (Split-PnPullChunk -Albums $pending -ChunkBytes $chunkBytes)) {
        $chunk = @($chunk)
        Write-PnHeartbeat -Config $Config -Activity 'pull'

        $sittingOut = @($chunk | Where-Object { $stackDown.ContainsKey([string](Get-PnAlbumSource -Album $_)) })
        if ($sittingOut.Count -gt 0) {
            $chunk = @($chunk | Where-Object { -not $stackDown.ContainsKey([string](Get-PnAlbumSource -Album $_)) })
            $transient = 'pull held: ' + ((@($sittingOut | ForEach-Object { Get-PnAlbumSource -Album $_ }) | Sort-Object -Unique) -join ', ') +
                         ' stopped answering'
        }
        if ($chunk.Count -eq 0) { continue }

        # THE DISK BRAKE, before a chunk lands (2.53.0). Throws a safety stop; the chunks
        # already committed were saved at the end of their own pass through this loop.
        # Sized on what this chunk will actually WRITE: not a source sitting out the pass,
        # and not a trusted copy already staged (resume), which a whole-chunk sum refused
        # on a disk the batch itself had filled.
        $chunkNeed = [long](@($chunk | Where-Object {
                         -not $isLocalComplete[(Get-PnAlbumIdentity -Source (Get-PnAlbumSource -Album $_) -RelPath $_.RelPath)] } |
                         ForEach-Object { [long]$_.Bytes }) | Measure-Object -Sum).Sum
        Assert-PnBrakeRoom -Config $Config -Bytes $chunkNeed -Path $Config.PnInputDir `
            -What "pulling the next chunk ($(@($chunk).Count) album(s))"
        # Failures are COLLECTED and judged after the chunk, per source (spec A). An album is
        # charged only for an answer about itself, or for silence from a source that still
        # answers its claim touch. 2026-09-30: a broken claim route was charged to 63 albums
        # that were never attempted, a chunk per pass.
        $chunkFails = New-Object System.Collections.ArrayList
        # Sources with an album that pulled and committed (or deleted) this chunk: answering.
        $chunkOk = @{}
        # Per source, this chunk only: which threw.
        $chunkThrew  = @{}

        # 1. Every album is this pipeline's claim, or resolved otherwise. What could not be
        #    resolved sits out the rest of this chunk and is judged in step 5 with the chunk's
        #    other failures.
        $unresolvedIds = @{}
        foreach ($u in @(Invoke-PnEnsureClaimed -Config $Config -TransferSet $TransferSet -Manifest $Manifest -Albums $chunk -Cache $claimCache)) {
            $unresolvedIds[(Get-PnAlbumIdentity -Source (Get-PnAlbumSource -Album $u.Album) -RelPath $u.Album.RelPath)] = $true
            if ($u.Album.Status -ne 'pending') { continue }
            [void]$chunkFails.Add([PSCustomObject]@{ Album = $u.Album; Why = $u.Why; Kind = [string]$u.Kind })
        }
        $live = @($chunk | Where-Object {
            $_.Status -eq 'pending' -and -not $_.Committed -and
            -not $unresolvedIds.ContainsKey((Get-PnAlbumIdentity -Source (Get-PnAlbumSource -Album $_) -RelPath $_.RelPath)) })

        # 2. Transfer.
        $pulled = @{}
        foreach ($group in @($live | Group-Object -Property { Get-PnAlbumSource -Album $_ })) {
            $srcName = [string]$group.Name
            $claimT  = Get-PnClaimingTransfer -TransferSet $TransferSet -Source $srcName -Cache $claimCache
            $items = New-Object System.Collections.ArrayList
            foreach ($a in @($group.Group)) {
                if ($isLocalComplete[(Get-PnAlbumIdentity -Source $srcName -RelPath $a.RelPath)]) { continue }
                if ($null -ne $claimT -and -not $a.ClaimRelPath) { continue }   # not claimed; step 1 counted it
                # Bytes rides along so the pool can start the big albums first. Source rides
                # along because the connection that fetches this album is that source's.
                $item = [PSCustomObject]@{
                    RelPath = $a.RelPath; Bytes = [long]$a.Bytes; Source = $srcName
                    LocalDir = (Get-PnSourceStagePath -InputDir $Config.PnInputDir -Source $srcName -RelPath $a.RelPath) }
                if ($null -ne $claimT) { $item | Add-Member -NotePropertyName RemoteRelPath -NotePropertyValue ([string]$a.ClaimRelPath) }
                [void]$items.Add($item)
            }
            if ($items.Count -eq 0) { continue }

            $t = $null
            try { $t = $TransferSet.Source($srcName) }
            catch {
                # A manifest can name a source the config no longer has -- an operator
                # removed a stack mid-batch. SKIPPED, not failed: these albums stay
                # pending and the rest of the batch proceeds (design 10.3).
                Write-PnLog -Config $Config -Level 'WARN' -Event 'pull' -Batch $Manifest.BatchId `
                    -Message "source '$srcName' is not in the config; leaving $($items.Count) album(s) pending"
                continue
            }
            if ($null -ne $claimT) {
                if ($null -eq $identity) { $identity = Get-PnPipelineIdentity -Config $Config }
                [void]$claimT.TouchClaim($identity.Name, $Manifest.BatchId)
                $pullTouch.Transfer = $claimT; $pullTouch.Name = $identity.Name; $pullTouch.Last = Get-Date
            }
            # DELIBERATELY no BeginSourceScan here. The WinSCP seam's PullAlbums runs a
            # worker pool that opens its own sessions, so pinning one around it buys
            # nothing and costs an extra handshake per source. The pin belongs on the
            # DELETE, which is sequential and on this thread.
            $started = Get-Date
            $results = @()
            try { $results = @($t.PullAlbums(@($items), $onPulled, $onPoll)) }
            catch {
                # NOT the end of the phase: that parked every later chunk, and every other
                # stack's, until the next tick. These albums stay pending and uncounted -- a
                # thrown transfer is no verdict on them -- and this stack sits out the rest of
                # the pass (step 5).
                $chunkThrew[$srcName] = [string]$_.Exception.Message
                $transient = "pull failed: $($_.Exception.Message)"
                Write-PnLog -Config $Config -Level 'WARN' -Event 'pull' -Batch $Manifest.BatchId `
                    -Message "pull from '$srcName' threw; $($items.Count) album(s) left pending: $($_.Exception.Message)"
            }
            finally { $pullTouch.Transfer = $null }
            if ($chunkThrew.ContainsKey($srcName)) { continue }
            foreach ($r in $results) { $pulled[(Get-PnAlbumIdentity -Source $srcName -RelPath $r.RelPath)] = [bool]$r.Success }

            # Only what this call actually moved: PnInputDir may also hold albums that were
            # reconciled from a previous attempt, and counting those would flatter the rate.
            $bytes = [long]((@($items) | ForEach-Object { Get-ChildItem -LiteralPath $_.LocalDir -File -ErrorAction SilentlyContinue } |
                             Measure-Object -Property Length -Sum).Sum)
            $secs = [math]::Max(((Get-Date) - $started).TotalSeconds, 0.001)
            Write-PnLog -Config $Config -Level 'INFO' -Event 'pull' -Batch $Manifest.BatchId `
                -Message ("$($items.Count) album(s), $([math]::Round($bytes/1MB,1))MB in " +
                          "$([math]::Round($secs,1))s = $([math]::Round(($bytes/1MB)/$secs,2)) MB/s")
        }

        # 3. Commit (claimed) or delete (unclaimed) everything that verified, BEFORE any
        #    bookkeeping. Order is deliberate: an album's failure must not strand the ones
        #    that succeeded.
        $claimedOk   = New-Object System.Collections.ArrayList
        $unclaimedOk = New-Object System.Collections.ArrayList
        foreach ($a in $live) {
            $src = Get-PnAlbumSource -Album $a
            $id  = Get-PnAlbumIdentity -Source $src -RelPath $a.RelPath
            $viaPull = ($pulled.ContainsKey($id) -and $pulled[$id])
            if ($null -ne (Get-PnClaimingTransfer -TransferSet $TransferSet -Source $src -Cache $claimCache)) {
                # Only a pull verified THIS pass: a claimed album's staged copy is never trusted.
                if ($a.ClaimRelPath -and $viaPull) { [void]$claimedOk.Add($a) }
            }
            elseif ($viaPull) { [void]$unclaimedOk.Add($a) }
        }
        $commit  = Invoke-PnCommitChunk -Config $Config -TransferSet $TransferSet -Manifest $Manifest -Albums @($claimedOk) -Cache $claimCache
        $removed = Invoke-PnPullDelete -Config $Config -TransferSet $TransferSet -Manifest $Manifest -Albums @($unclaimedOk)

        # 4. Bookkeeping.
        foreach ($a in $live) {
            if ($a.Status -ne 'pending') { continue }
            $src = Get-PnAlbumSource -Album $a
            $id  = Get-PnAlbumIdentity -Source $src -RelPath $a.RelPath
            $claimT = Get-PnClaimingTransfer -TransferSet $TransferSet -Source $src -Cache $claimCache

            if ($null -ne $claimT) {
                if (-not $a.ClaimRelPath) { continue }
                if (-not $commit.ContainsKey($id)) {
                    if ($pulled.ContainsKey($id) -and -not $pulled[$id]) {
                        [void]$chunkFails.Add([PSCustomObject]@{ Album = $a; Why = 'pull failed'; Kind = 'unknown' })
                    }
                    continue
                }
                $v = [string]$commit[$id]
                if ($v -eq 'COMMITTED' -or $v -eq 'ALREADY') {
                    Clear-PnAttempt -Config $Config -Key (Get-PnPullAttemptKey -Source $src -RelPath $a.RelPath)
                    Write-PnLog -Config $Config -Level 'INFO' -Event 'pull' -Batch $Manifest.BatchId -Album $a.RelPath -Message 'pulled, verified and committed'
                    $chunkOk[[string]$src] = $true; $passCommitted++
                }
                elseif ($v -eq 'COMMITTED_LEFT') {
                    Clear-PnAttempt -Config $Config -Key (Get-PnPullAttemptKey -Source $src -RelPath $a.RelPath)
                    Write-PnLog -Config $Config -Level 'WARN' -Event 'pull' -Batch $Manifest.BatchId -Album $a.RelPath -Message (
                        'committed, but some of its files would not delete from the stack; retried at the end of Pull and at the next Assemble')
                    $chunkOk[[string]$src] = $true; $passCommitted++
                }
                elseif ($v -eq 'CEDED') {
                    Set-PnAlbumCeded -Config $Config -Manifest $Manifest -Album $a -Reason 'its claim was released to another pipeline before it could be committed'
                    # Another pipeline owns it now, so this box's pull counter for it guards
                    # nothing and would strand for ever. See the note in Invoke-PnPullFailure.
                    Clear-PnAttempt -Config $Config -Key (Get-PnPullAttemptKey -Source $src -RelPath $a.RelPath)
                }
                else {
                    # An explicit FAILED is about this album; no verdict at all is silence.
                    $kind = $(if ([string]::IsNullOrEmpty($v) -or $v -eq 'UNKNOWN') { 'unknown' } else { 'album' })
                    [void]$chunkFails.Add([PSCustomObject]@{ Album = $a; Why = "the commit on its stack answered $v"; Kind = $kind })
                }
                continue
            }

            if (-not $pulled.ContainsKey($id)) { continue }   # reconciled or skipped above
            if (-not $pulled[$id]) {
                [void]$chunkFails.Add([PSCustomObject]@{ Album = $a; Why = 'pull failed'; Kind = 'unknown' })
                continue
            }
            # The delete already happened, above, for everything that pulled. What is left here
            # is reading its verdict -- and that verdict must NOT be assumed. A delete that
            # failed leaves the album in CompletedPath, so the next Assemble finds it again:
            # pulled, mastered, shipped, rediscovered, forever, re-shipping over itself each
            # cycle. Measured against a real server -- an unescaped bracketed name deleted
            # nothing at all -- and a discarded return value made it completely silent.
            #
            # An album with no verdict at all counts as NOT deleted, which is the safe reading:
            # it costs a redundant cycle, where the opposite loses the album.
            $wentAway = ($removed.ContainsKey($id) -and $removed[$id])
            Clear-PnAttempt -Config $Config -Key (Get-PnPullAttemptKey -Source $src -RelPath $a.RelPath)
            $chunkOk[[string]$src] = $true; $passCommitted++
            if ($wentAway) {
                Write-PnLog -Config $Config -Level 'INFO' -Event 'pull' -Batch $Manifest.BatchId -Album $a.RelPath -Message 'pulled and verified'
            }
            else {
                Write-PnLog -Config $Config -Level 'ERROR' -Event 'pull' -Batch $Manifest.BatchId -Album $a.RelPath `
                    -Message 'pulled, but the source could NOT be deleted; it will be assembled again'
                Add-PnPendingAlert -Config $Config `
                    -Message "Pulled $($a.RelPath) but could not delete it from the source; it will be processed again until that is fixed."
            }
        }

        # 5. JUDGE EACH SOURCE (spec A), then charge only what it earned. A source is ALIVE if
        #    it did not throw, had no route failure, and -- when something went unanswered --
        #    its claim touch answers. A source with no claim route of its own (the retry
        #    source) is alive: nothing here could be its link. Explicit answers about an album
        #    are counted either way; silence only when the source is alive; route never.
        #    A source that is not alive sits out the rest of the pass, uncounted, as before,
        #    and its outage is recorded so it cannot hold the batch past its budget (spec B).
        #    The touch is asked even of a source whose other albums pulled: a link can die
        #    part-way through a chunk.
        $failSources = @(@(@($chunkFails | ForEach-Object { [string](Get-PnAlbumSource -Album $_.Album) }) + @($chunkThrew.Keys)) |
                         Sort-Object -Unique)
        foreach ($src in $failSources) {
            $mine = @($chunkFails | Where-Object { [string](Get-PnAlbumSource -Album $_.Album) -eq $src })
            $why = ''
            # What proved it alive, for the outage-over line: only claim what was checked.
            $proof = 'it answered about its albums'
            if ($chunkThrew.ContainsKey($src)) { $why = "its transfer threw ($($chunkThrew[$src]))" }
            elseif (@($mine | Where-Object { $_.Kind -eq 'route' }).Count -gt 0) { $why = 'its claim route cannot be reached' }
            elseif (@($mine | Where-Object { $_.Kind -eq 'unknown' }).Count -gt 0) {
                $probeT = Get-PnClaimingTransfer -TransferSet $TransferSet -Source $src -Cache $claimCache
                if ($null -ne $probeT) {
                    if ($null -eq $identity) { $identity = Get-PnPipelineIdentity -Config $Config }
                    $touched = $false
                    try { $touched = [bool]$probeT.TouchClaim($identity.Name, $Manifest.BatchId) } catch { $touched = $false }
                    if (-not $touched) { $why = 'what it was asked went unanswered, and so did its claim touch' }
                    else { $proof = 'its claim touch answered' }
                }
                else { $proof = 'it has no claim route of its own to lose (a local source)' }
            }
            $alive = [string]::IsNullOrEmpty($why)
            if (-not $alive -and -not $stackDown.ContainsKey($src)) {
                # Recorded BEFORE the per-album lines, so they can name the outage they belong to.
                $stackDown[$src] = $why
                $known = Get-PnSourceDownSince -Manifest $Manifest -Source $src
                $rec = Set-PnSourceDown -Manifest $Manifest -Source $src -Why $why -Now (Get-Date)
                $transient = "pull held: $src stopped answering"
                # "DOWN" ONCE PER OUTAGE (spec H), when the record is NEW. Every pass rebuilds
                # $stackDown, so logging here unconditionally repeated it every retry; a
                # continuing outage gets Invoke-PnCedeDownSource's one "still DOWN" line instead.
                if ($null -eq $known) {
                    $freshDown[$src] = $true
                    $sinceUtc  = Get-PnSourceDownSince -Manifest $Manifest -Source $src
                    $budget    = [int]$Config['SourceDownCedeMinutes']
                    $cedeText  = $(if ($budget -gt 0) { "ceded out of this batch at $($sinceUtc.AddMinutes($budget).ToLocalTime().ToString('HH:mm')) if it has not answered by then" }
                                   else { 'the batch waits for it (SourceDownCedeMinutes = 0)' })
                    Write-PnDecision -Config $Config -Level 'WARN' -Event 'outage' -Batch $Manifest.BatchId `
                        -What "'$src' is DOWN (since $($sinceUtc.ToLocalTime().ToString('HH:mm')))" `
                        -Cause $why `
                        -Next "its albums sit out the rest of this pass, uncounted; $cedeText"
                }
            }
            foreach ($f in $mine) {
                if ($f.Album.Status -ne 'pending') { continue }
                if ($f.Kind -eq 'route' -or ($f.Kind -eq 'unknown' -and -not $alive)) {
                    $passNotCharged++
                    Write-PnDecision -Config $Config -Level 'INFO' -Event 'not-charged' -Batch $Manifest.BatchId -Album $f.Album.RelPath `
                        -What 'a failure NOT counted against this album' `
                        -Cause "$($f.Why) ($($f.Kind)); '$src' is down: $why" `
                        -Next 'it stays pending with its attempts untouched, and is tried again when the source answers'
                    continue
                }
                $m = Invoke-PnPullFailure -Config $Config -TransferSet $TransferSet -Manifest $Manifest -Album $f.Album `
                         -Cache $claimCache -Why $f.Why -Kind $f.Kind
                if ($m) { $transient = $m } else { $passGaveUp++ }
            }
            if ($alive) { Close-PnSourceOutage -Config $Config -Manifest $Manifest -Source $src -Proof $proof }
        }
        foreach ($src in @($chunkOk.Keys)) {
            if ($stackDown.ContainsKey($src)) { continue }
            Close-PnSourceOutage -Config $Config -Manifest $Manifest -Source $src -Proof 'an album from it pulled and committed'
        }
        Save-PnManifest -Config $Config -Manifest $Manifest
    }

    # 6. A SOURCE PAST ITS OUTAGE BUDGET IS CEDED (spec B), and the batch waits only for work
    #    it can still do: transient needs a pending, uncommitted album from a source the
    #    config still has. A batch whose only remaining work was a ceded source moves on.
    $cededBy = Invoke-PnCedeDownSource -Config $Config -TransferSet $TransferSet -Manifest $Manifest -Down $stackDown `
                   -Fresh @($freshDown.Keys) -Now (Get-Date) -Cache $claimCache
    #    NOT every 'pending' album is waiting: a source that does not claim (the retry source)
    #    leaves a pulled album pending and uncommitted by design -- its staged copy IS the
    #    album, and Stage takes it from there. Only a claimed album needs its commit, and it
    #    needs it even while its claim route is down (Test-PnStagedCopyIsAlbum).
    $left = @(@($Manifest.Albums) | Where-Object { $_.Status -eq 'pending' -and -not $_.Committed } | Where-Object {
        $srcName  = [string](Get-PnAlbumSource -Album $_)
        $inConfig = $true
        try { $null = $TransferSet.Source($srcName) } catch { $inConfig = $false }
        $inConfig -and -not (Test-PnStagedCopyIsAlbum -Config $Config -TransferSet $TransferSet -Album $_ -Cache $claimCache) })
    if ($transient -and $left.Count -eq 0) { $transient = '' }

    # THE PASS SUMMARY (spec H): one line that says what this pass did and why it is or is
    # not finished, so "why is this batch still in Pull?" is answered by the last pull line.
    $cededText = $(if ($cededBy.Count -gt 0) { ' (' + ((@($cededBy.Keys | Sort-Object) | ForEach-Object { "$_ $($cededBy[$_])" }) -join ', ') + ')' } else { '' })
    $cededN    = [int](@($cededBy.Values) | Measure-Object -Sum).Sum
    $downText  = $(if ($stackDown.Count -gt 0) { '; down: ' + ((@($stackDown.Keys | Sort-Object)) -join ', ') } else { '' })
    Write-PnLog -Config $Config -Level 'INFO' -Event 'pull' -Batch $Manifest.BatchId -Message (
        "pass summary: $passCommitted committed, $passGaveUp given up, $cededN ceded$cededText, $passNotCharged failure(s) not charged, " +
        "$($left.Count) still pending$downText; " + $(if ($transient) { "transient: $transient" } else { 'Pull is complete' }))

    if ($transient) {
        return (New-PnPhaseResult -Success $false -Outcome 'transient' -Message $transient)
    }

    # $stackDown: a source this pass found down is not asked again (see -Down there).
    try { Invoke-PnPullCleanup -Config $Config -TransferSet $TransferSet -Manifest $Manifest -Cache $claimCache -Down $stackDown }
    catch {
        Write-PnLog -Config $Config -Level 'WARN' -Event 'cleanup' -Batch $Manifest.BatchId `
            -Message "claim cleanup failed: $($_.Exception.Message)"
    }

    # The source is now missing everything this batch took, which leaves the artist
    # directories above those albums empty. Sweeping them here rather than in Housekeep
    # means it still happens for a batch that later dies in Process, and it means an
    # operator looking at CompletedPath mid-batch sees only what is actually queued.
    #
    # Strictly best-effort: a sweep that fails costs tidiness and a round trip per tick,
    # never correctness, so it must not turn a good pull into a failed phase.
    if ($Config.CleanEmptySourceDirs) {
        try {
            # Per source: a batch's roots belong to the host they came from, and one
            # flat list would hand stack2's roots to stack1 and make each sweep descend
            # directories that stack never had.
            $deep = @{}
            foreach ($mAlb in @($Manifest.Albums)) {
                $sName = Get-PnAlbumSource -Album $mAlb
                if (-not $deep.ContainsKey($sName)) { $deep[$sName] = New-Object System.Collections.ArrayList }
                $unit = Get-PnUnitName -AlbumKey $mAlb.RelPath
                if (-not $deep[$sName].Contains($unit)) { [void]$deep[$sName].Add($unit) }
            }
            $deepRoots = @{}
            foreach ($dk in @($deep.Keys)) { $deepRoots[$dk] = @($deep[$dk]) }

            $swept = Remove-PnEmptySourceDirectory -TransferSet $TransferSet -DeepRoots $deepRoots
            if ($swept.Removed -gt 0 -or $swept.Failed -gt 0) {
                Write-PnLog -Config $Config -Level 'INFO' -Event 'cleanup' -Batch $Manifest.BatchId `
                    -Message "removed $($swept.Removed) empty source directory(ies), $($swept.Failed) could not be removed"
            }
            if (@($swept.Skipped).Count -gt 0) {
                Write-PnLog -Config $Config -Level 'WARN' -Event 'cleanup' -Batch $Manifest.BatchId `
                    -Message ("could not sweep " + ((@($swept.Skipped) -join ', ')) + " - source unreachable")
            }
        }
        catch {
            Write-PnLog -Config $Config -Level 'WARN' -Event 'cleanup' -Batch $Manifest.BatchId `
                -Message "empty-directory sweep failed: $($_.Exception.Message)"
        }
    }

    Set-PnManifestPhase -Config $Config -Manifest $Manifest -Phase 'pulled'
    return (New-PnPhaseResult -Success $true -Outcome 'ok' -Message 'pull complete' -Manifest $Manifest)
}

function Invoke-PnStagePhase {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Manifest
    )

    # NO STRAY IS MOVED HERE ANY MORE (2.53.0). This used to move a non-empty outbox to
    # failed\orphaned-output-*, which on 2026-10-14 was a lost batch's only masters, and the
    # condemned sweep then deleted them. The gate before this phase (Invoke-PnSafetyCheck)
    # stops on anything the batch does not own, and names it.

    # SAY IT NOW, not after an hour of Platinum Notes on an album that cannot finish.
    #
    # PN silently skips any track whose path reaches MAX_PATH -- measured across five
    # months of its error log, 882 of 882 not-found paths were >= 260 characters and the
    # shortest was exactly 260, over 130 albums. It raises nothing against the album, so
    # all the pipeline ever saw was Collect counting fewer outputs than tracks: "expected
    # 8 output(s), found 4", a true statement naming none of the cause, which a
    # `retry -Album` then reproduces exactly.
    #
    # Quarantining here saves the whole processing run and, far more usefully, tells the
    # operator which track and how long. Get-PnConfig supplies the default; 0 disables the
    # check, which is what to set if long-path support is ever enabled for PN.
    $limit = [int]$Config['MaxOutputPathLength']
    if ($limit -gt 0) {
        foreach ($a in @($Manifest.Albums)) {
            if ($a.Status -ne 'pending') { continue }
            # The SOURCE-SCOPED path, on both roots. A fleet album is staged under
            # _src_<source>\ and PN mirrors that whole relative path into PnOutputDir,
            # so the plain path finds nothing to measure and the guard silently never
            # runs -- on exactly the albums whose paths just got longer.
            $stageRel = Get-PnStageRelPath -Source (Get-PnAlbumSource -Album $a) -RelPath $a.RelPath
            $inDir    = [System.IO.Path]::Combine($Config.PnInputDir, $stageRel)
            if (-not (Test-Path -LiteralPath $inDir)) { continue }

            $names = @(@(Get-ChildItem -LiteralPath $inDir -File -ErrorAction SilentlyContinue) |
                       ForEach-Object { $_.Name })
            $long  = @(Get-PnOverlongTrack -OutputRoot $Config.PnOutputDir -RelPath $stageRel `
                                           -FileName $names -Limit $limit)
            if ($long.Count -eq 0) { continue }

            $worst = @($long | Sort-Object Length -Descending)[0]
            # PERMANENT, which here means NO RETRIES AND DELETED AT THE END OF THIS BATCH.
            #
            # The mastered path length does not change between runs, so a retry could only
            # fail identically -- spending MaxQuarantineAttempts full Platinum Notes passes
            # and staging copies to prove it. This is the one class that skips the budget
            # rather than exhausting it.
            #
            # SAY WHAT THAT COSTS. Pull deleted this album from its source the moment the
            # local copy verified, so the quarantine entry is the only copy in existence
            # and the condemned sweep destroys it when this batch retires. The old wording
            # here said "shorten the name, or stage from a shorter root" as though the
            # album were still recoverable; it is not, and an operator acting on that would
            # go looking for a file that is gone from every machine.
            Move-PnAlbumToFailed -Config $Config -Manifest $Manifest -RelPath $a.RelPath `
                -Source (Get-PnAlbumSource -Album $a) -Permanent `
                -Reason ("$($long.Count) of $($names.Count) track(s) would be written to a path " +
                         "Platinum Notes cannot open: '$($worst.Name)' reaches $($worst.Length) " +
                         "characters against a limit of $limit. PN skips those silently, so the " +
                         "album would come back short with no reason given. It is NOT retried " +
                         "- the path length is the same every run - and it is DELETED when this " +
                         "batch retires, which destroys the only copy: Pull already removed it " +
                         "from the source. To get it: download it again under a shorter name, " +
                         "or first shorten PnOutputDir / raise MaxOutputPathLength so the next " +
                         "one fits.")
        }
    }

    Set-PnManifestPhase -Config $Config -Manifest $Manifest -Phase 'staged'
    return (New-PnPhaseResult -Success $true -Outcome 'ok' -Message 'staged' -Manifest $Manifest)
}

function Get-PnHandoverRetryPlan {
    <#
        How often to re-drive Platinum Notes, and how many times, when the handover fails.

        A missed ADD FOLDER click is cheap to retry and costs nothing but the click: nothing
        was enqueued, so there is no half-done work to undo. It used to be retried on the
        watcher's own cadence -- once per PollIntervalSeconds, 5 minutes -- which left a
        1006-track batch sitting for 15 minutes over three attempts while the desktop was
        already fine (2026-09-17). The operator's cadence: two clicks per attempt, an attempt
        a minute, for fifteen minutes.

        MaxAttempts is derived, so the pair reads as "every N seconds for M minutes" and no
        third setting can disagree with it. Either at 0 means a single attempt and no waiting,
        which is what the tests use.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    $seconds = [int]$Config['HandoverRetrySeconds']
    $minutes = [double]$Config['HandoverRetryMinutes']
    if ($seconds -lt 0) { $seconds = 0 }
    if ($minutes -lt 0) { $minutes = 0 }

    $max = 1
    if ($seconds -gt 0 -and $minutes -gt 0) {
        $max = [int][math]::Max(1, [math]::Floor(($minutes * 60) / $seconds))
    }
    return [PSCustomObject]@{ IntervalSeconds = $seconds; MaxAttempts = $max }
}

function Get-PnMaxHandoverLadders {
    <#
        How many spent handover ladders a batch that has mastered NOTHING may cost before its
        albums are quarantined and the batch moves on.

        Counted across watcher restarts, by the '<batch>|process' handover counter. Below it
        the phase stops 'systemic' and the watchdog restarts into the same batch, which is the
        right answer to an outage. At it, the albums are judged: see the 2026-09-29 note in
        Invoke-PnProcessPhase. Anything below 1 reads as the default, as
        Get-PnMaxQuarantineAttempts does.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    $n = 0
    try { $n = [int]$Config['MaxHandoverLadders'] } catch { $n = 0 }
    if ($n -lt 1) { return 3 }
    return $n
}

function Invoke-PnProcessPhase {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Worker,
        [Parameter(Mandatory)][object]$Manifest
    )

    $exts  = Get-PnAudioExtension
    $paths = New-Object System.Collections.ArrayList
    $missing = New-Object System.Collections.ArrayList
    foreach ($a in @($Manifest.Albums)) {
        if ($a.Status -ne 'pending') { continue }
        $dir = Get-PnSourceStagePath -InputDir $Config.PnInputDir `
                                     -Source (Get-PnAlbumSource -Album $a) -RelPath $a.RelPath
        if (-not (Test-Path -LiteralPath $dir)) { [void]$missing.Add([string]$a.RelPath); continue }
        foreach ($f in (Get-ChildItem -LiteralPath $dir -File)) {
            if ($exts -contains $f.Extension.ToLower()) { [void]$paths.Add($f.FullName) }
        }
    }

    # A pending album with nothing staged is an ANOMALY, and it used to be silent: the
    # album was skipped here, produced no output, and Collect quarantined it (or failed
    # the batch systemically) with a message about outputs that named no cause. Pull has
    # already deleted it from its stack by this point, so the staging tree holds the only
    # copy and its absence is the most serious thing this phase can notice.
    if ($missing.Count -gt 0) {
        $shown = (@($missing | Select-Object -First 3) -join ', ')
        Write-PnLog -Config $Config -Level 'ERROR' -Event 'process' -Batch $Manifest.BatchId `
            -Message ("$($missing.Count) pending album(s) are not in the staging tree and cannot be " +
                      "processed: $shown")
    }

    if ($paths.Count -eq 0) {
        Set-PnManifestPhase -Config $Config -Manifest $Manifest -Phase 'processed'
        return (New-PnPhaseResult -Success $true -Outcome 'ok' -Message 'nothing to process' -Manifest $Manifest)
    }

    # THE line to watch for: from here until the completion line, Platinum Notes is being
    # driven -- ADD FOLDER and START are clicked synthetically, so the desktop must be
    # rendering and PN must not be behind a focused window.
    Write-PnLog -Config $Config -Level 'INFO' -Event 'process' -Batch $Manifest.BatchId `
        -Message "starting: handing $($paths.Count) track(s) to Platinum Notes - it must stay in the foreground"

    # THE HANDOVER LADDER. A handover failure means NOTHING was enqueued -- ADD FOLDER never
    # opened, or START was never pressed -- so re-driving costs only the clicks and there is
    # no half-done work to undo. Retried here, on its own cadence, rather than by returning
    # and waiting for the watcher's next tick: see Get-PnHandoverRetryPlan.
    #
    # ONLY the handover. A stall, an AppLost and a success all leave the loop at once: those
    # mean Platinum Notes ran, and re-driving them is not a click away.
    $plan = Get-PnHandoverRetryPlan -Config $Config

    # CAPPED ONCE THIS BATCH HAS SPENT ITS LADDERS. The ladder is for a cause that clears --
    # a desktop that comes back, a window that was behind another. Once a batch has burned
    # MaxTransientAttempts of them, Platinum Notes is broken rather than busy: the phase stops
    # the watcher, the watchdog restarts it within its repeat interval, and a full ladder each
    # time would spend a quarter of an hour re-clicking at a dead app for as long as nobody
    # looks. The first ladders keep their full HandoverRetryMinutes.
    if ($plan.MaxAttempts -gt 1 -and
        (Test-PnAttemptExceeded -Config $Config -Key "$($Manifest.BatchId)|process" -Phase 'handover' -Kind 'fault')) {
        Write-PnLog -Config $Config -Level 'WARN' -Event 'process' -Batch $Manifest.BatchId `
            -Message ("this batch has already spent $([int]$Config.MaxTransientAttempts) handover ladder(s), so " +
                      "re-driving once instead of for $($plan.MaxAttempts) attempt(s): fix Platinum Notes, " +
                      "then pn-pipeline.ps1 retry -Batch '$($Manifest.BatchId)'")
        $plan = [PSCustomObject]@{ IntervalSeconds = $plan.IntervalSeconds; MaxAttempts = 1 }
    }

    $handoverAttempts = 0
    $drained = $false
    while ($true) {
        $handoverAttempts++
        $started = Get-Date
        try { $result = $Worker.ProcessBatch($Config.PnInputDir, $Config.PnOutputDir, [string[]]@($paths), [string]$Manifest.BatchId) }
        catch {
            return (New-PnPhaseResult -Success $false -Outcome 'systemic' -Message "PN worker failed: $($_.Exception.Message)")
        }

        $elapsed = ((Get-Date) - $started).TotalMinutes
        Write-PnLog -Config $Config -Level 'INFO' -Event 'process' -Batch $Manifest.BatchId `
            -Message "$($paths.Count) track(s) in $([math]::Round($elapsed,1)) min, reason=$($result.Reason)"

        if (-not ($result.PSObject.Properties['Started'] -and -not $result.Started)) { break }
        if ($handoverAttempts -ge $plan.MaxAttempts) { break }
        # A PHASE stop must not have to wait out the ladder. The batch is held exactly as a
        # failed attempt holds it, and the watcher stops at the next phase boundary.
        #
        # A BATCH stop waits it out (2.44.0), because re-driving the handover is how this
        # batch finishes, and finishing it is what was asked for. If the ladder is spent the
        # phase returns a verdict of its own and the batch ends there anyway.
        if ((Get-PnDrainMode -Config $Config) -eq 'phase') { $drained = $true; break }

        Write-PnLog -Config $Config -Level 'WARN' -Event 'process' -Batch $Manifest.BatchId `
            -Message ("handover attempt $handoverAttempts of $($plan.MaxAttempts) failed " +
                      "($($result.Reason)); re-driving in $($plan.IntervalSeconds)s")
        # The watchdog judges a watcher with no beat HUNG, and this loop can hold the tick
        # for the whole ladder.
        Write-PnHeartbeat -Config $Config -Activity 'process' -Force
        if ($plan.IntervalSeconds -gt 0) { Start-Sleep -Seconds $plan.IntervalSeconds }
    }

    if ($drained) {
        Write-PnLog -Config $Config -Level 'INFO' -Event 'process' -Batch $Manifest.BatchId `
            -Message ("a drain was requested after $handoverAttempts handover attempt(s); the batch is " +
                      "held at 'staged' and resumes there on the next start")
        return (New-PnPhaseResult -Success $false -Outcome 'transient' -Message $result.Reason)
    }

    # THE BRAKE MARKS THE BATCH (2.53.0, spec 3.3 step 6): Collect charges no album of it.
    # Read from the record as well as the result, because a watcher killed mid-pause leaves
    # only the record.
    if (-not ($Manifest.PSObject.Properties['BrakeFired'] -and [bool]$Manifest.BrakeFired) -and
        (Test-PnBatchBrakeFired -Config $Config -Manifest $Manifest)) {
        Add-PnManifestProperty -Manifest $Manifest -Name 'BrakeFired' -Value $true
        Save-PnManifest -Config $Config -Manifest $Manifest
    }
    if ([string]$result.Reason -eq 'brake-killed') {
        return (New-PnSafetyResult -Manifest $Manifest -Key "brake:$($result.Volume)" -Message (
            "The disk brake fired on $($result.Volume) during batch $($Manifest.BatchId) and Platinum Notes would not pause, " +
            "so it was closed. Nothing was moved or charged. The batch is handed over again once there is space; Platinum " +
            "Notes skips what it already mastered."))
    }
    if ([string]$result.Reason -eq 'brake-resume-failed') {
        return (New-PnSafetyResult -Manifest $Manifest -Key "brake-resume:$($Manifest.BatchId)" -Message (
            "Space recovered on $($result.Volume), but the START click that resumes Platinum Notes failed three times. " +
            "Platinum Notes is still paused with the batch's queue. Check the console session, then pn-control start."))
    }

    # RULE 4 (2.53.0): PLATINUM NOTES WROTE OUTPUTS NOBODY HANDED IT. Either files no batch
    # owns reached the inbox, or an album holds a format PN reads that the pipeline does not
    # count as audio. PN is closed: left running it would master every stray onto the disk
    # with no watcher and no brake -- the 10-14 shape. Nothing is moved or charged.
    if ($result.PSObject.Properties['Unexpected'] -and @($result.Unexpected).Count -gt 0) {
        $firstOut = [string]@($result.Unexpected)[0]
        $null = Stop-PnApplicationNow -Config $Config -BatchId $Manifest.BatchId -Why (
            "it is mastering files batch $($Manifest.BatchId) did not hand it, first '$firstOut'")
        return (New-PnSafetyResult -Manifest $Manifest -Key "count:$($Manifest.BatchId)" -Message (
            "Platinum Notes wrote $([int]$result.UnexpectedCount) output(s) batch $($Manifest.BatchId) did not hand it, " +
            "first '$firstOut' under $($Config.PnOutputDir). Either files no batch owns are in $($Config.PnInputDir), or an " +
            "album holds a format Platinum Notes reads that the pipeline does not count as audio. Platinum Notes was " +
            "closed; nothing was moved or charged. Move those files out, then pn-control start: the batch resumes at Process."))
    }

    # The worker separates "processing never began" from "processing began and did not
    # finish", and that distinction is load-bearing here.
    #
    # If the handover failed -- ADD FOLDER never opened, START was never pressed -- then
    # NOTHING was enqueued and no output can ever exist. Advancing to 'processed' sends
    # Collect looking for outputs that cannot be there, which stops the pipeline
    # systemically; and because the phase has moved, a resume re-enters Collect and does
    # it again, forever, with the albums already deleted from the source. Hold the batch
    # at its current phase instead so the enqueue can simply be retried.
    # TWO ways this phase can fail that are worth trying again, and they are NOT the same
    # fault -- so they get the same ladder and separate tallies.
    #
    #   handover : the enqueue never happened. ADD FOLDER did not open, START was not
    #              pressed, or the started-gate saw nothing appear on a cold tree.
    #   applost  : the batch stalled because Platinum Notes stopped existing underneath it.
    #              Retrying is what relaunches PN (Start-PnApplication now repairs rather
    #              than short-circuits) and resumes the batch where it stopped.
    #
    # Pooling them would let three of each add up to a premature give-up. They share the
    # counter FILE, so one Clear-PnAttempt and one `retry -Batch` still sweep both.
    $retry = $null
    if ($result.PSObject.Properties['Started'] -and -not $result.Started) {
        $retry = [PSCustomObject]@{
            Counter = 'handover'
            Held    = "handover to Platinum Notes failed"
            Alert   = "Platinum Notes never started for batch $($Manifest.BatchId): $($result.Reason)"
            Spent   = "handover to Platinum Notes failed"
            # SPENT ALREADY. The ladder above has just re-driven this for the whole of
            # HandoverRetryMinutes, so there is nothing left to gain from holding the batch
            # for the watcher's next tick and doing it again: decide now, on the evidence.
            SpendNow = $true
        }
    }
    elseif ($result.PSObject.Properties['AppLost'] -and $result.AppLost) {
        $retry = [PSCustomObject]@{
            Counter = 'applost'
            Held    = "Platinum Notes was lost mid-batch ($($result.Reason))"
            Alert   = "Platinum Notes disappeared during batch $($Manifest.BatchId); it will be relaunched and the batch resumed"
            Spent   = "Platinum Notes was lost mid-batch"
        }
    }

    if ($null -ne $retry) {
        # THE HOLD IS BOUNDED, and until 2026-09-06 it was not.
        #
        # This branch returned 'transient' and counted nothing. Invoke-PnBatchCycle only
        # counts attempts inside its CATCH -- i.e. for phases that THREW -- so a verdict
        # RETURNED by a phase was counted nowhere at all. Every other retry in this
        # pipeline is bounded by MaxTransientAttempts: pull per album, ship per batch,
        # faults per batch|phase, tick faults per run. This one was unbounded, and because
        # Get-PnActiveManifest hands the same batch back on every tick, a handover that
        # could never succeed retried every PollIntervalSeconds for ever, alerted every
        # time, and blocked every other batch behind it. Measured: 7 identical cycles in
        # 72 minutes, with 92.8% of the batch already mastered and sitting on disk.
        #
        # The key is the one Invoke-PnBatchCycle already clears after a successful phase
        # and the one `retry -Batch` already sweeps, so this needs no new operator
        # surface. Its own Phase name inside that table keeps it separate from the fault
        # counter sharing the file: two different questions, bounded independently.
        $key = "$($Manifest.BatchId)|process"
        $n   = Add-PnAttempt -Config $Config -Key $key -Phase $retry.Counter -Kind 'fault'

        $spendNow = ($retry.PSObject.Properties['SpendNow'] -and $retry.SpendNow)
        # WHAT TO SAY IT TRIED. For a handover that is the ladder's attempts, which is what
        # just happened; $n counts the LADDERS and would read as "failed 1 time" after
        # fifteen re-drives. For applost it is $n, one per watcher tick, as before.
        $spentCount = if ($spendNow) { $handoverAttempts } else { $n }
        if (-not $spendNow -and
            -not (Test-PnAttemptExceeded -Config $Config -Key $key -Phase $retry.Counter -Kind 'fault')) {
            Write-PnLog -Config $Config -Level 'ERROR' -Event 'process' -Batch $Manifest.BatchId `
                -Message "$($retry.Held) (attempt $n), batch held: $($result.Reason)"
            # Alert on the FIRST of a run only. The retries are in the log for whoever
            # looks, and this used to push one ntfy message every five minutes until
            # somebody muted the channel -- which is how a real alert stops being read.
            # Same rule Invoke-PnBatchCycle's fault path and Assemble's faulted-source
            # set already follow.
            if ($n -eq 1) { Add-PnPendingAlert -Config $Config -Message $retry.Alert }
            return (New-PnPhaseResult -Success $false -Outcome 'transient' -Message $result.Reason)
        }

        # Retries spent. What happens now turns entirely on whether Platinum Notes has
        # EVER produced output for this batch, because that is the difference between the
        # two states this branch used to conflate.
        $already = Get-PnBatchOutputCount -Config $Config -Manifest $Manifest

        if ($already -gt 0) {
            # It ran. The handover gate's question -- did anything get enqueued -- is
            # already answered by the work on disk, so holding for another enqueue is
            # holding for something that cannot help. Collect is the right adjudicator
            # from here and needs no new logic: it ships the albums whose output is
            # complete and quarantines the short ones to failed/ with BOTH halves saved,
            # recoverable with `retry -Album`. That is the same landing an ordinary
            # mid-batch Platinum Notes crash already has via the 'stalled' path -- the
            # only thing that ever made this case different is that the watcher did not
            # survive to see the stall.
            Write-PnLog -Config $Config -Level 'WARN' -Event 'process' -Batch $Manifest.BatchId `
                -Message ("$($retry.Spent) $spentCount time(s), but $already output(s) for this batch are " +
                          "already mastered, so Platinum Notes did run: advancing to collect, which " +
                          "ships what is complete and quarantines the rest")
            Add-PnPendingAlert -Config $Config `
                -Message ("Batch $($Manifest.BatchId): Platinum Notes could not be re-driven after " +
                          "$spentCount attempt(s), but $already output(s) already exist -- collecting those " +
                          "rather than holding the batch.")
            Clear-PnAttempt -Config $Config -Key $key -Kind 'fault'
            Set-PnManifestPhase -Config $Config -Manifest $Manifest -Phase 'processed'
            return (New-PnPhaseResult -Success $true -Outcome 'ok' -Manifest $Manifest `
                -Message "handover exhausted; collecting $already existing output(s)")
        }

        # It never ran. There is nothing for Collect to adjudicate -- Collect stops 'systemic'
        # on an output tree with nothing in it -- so the albums are judged here or not at all.
        #
        # NOT HELD FOR EVER (2026-09-29, batch 2026-09-29T034611). One album, hard-clipped at
        # the source, that Platinum Notes errored on: quarantined once in a batch that
        # mastered everything else, then offered ALONE by the retry source. Every spent
        # ladder returned 'systemic', the watchdog restarted the watcher into the same
        # staged batch, and it cycled every 1 h 50 min with nothing to bound it. The counter
        # below was being written the whole time and never read. Operator's ruling: the
        # albums get their retries and are then deleted, and the batch moves on.
        #
        #   * EVERY album already quarantined once (all from the retry source): that is
        #     evidence against the albums that a fresh batch does not have, so they are
        #     judged on the first spent ladder. The quarantine budget does the rest.
        #   * Otherwise after MaxHandoverLadders STOPS, counted across restarts. Below
        #     that it is 'systemic' and deliberately NOT 'terminal': a fresh batch Platinum
        #     Notes never starts on is far more likely an outage -- PN down, the desktop not
        #     rendering -- than a batch of bad albums, and every album quarantined here
        #     spends one of its MaxQuarantineAttempts.
        #
        # A STOP IS WHAT IS COUNTED: every spent handover ladder stops, so the ladder count $n
        # IS the stop count. (applost no longer reaches the judgement below -- since 2.52.0 it
        # is an outage and stops before it -- so its old separate stop tally is gone.)
        $pending  = @(@($Manifest.Albums) | Where-Object { $_.Status -eq 'pending' })
        $ladders  = Get-PnMaxHandoverLadders -Config $Config
        $allRetry = ($pending.Count -gt 0 -and
                     @($pending | Where-Object { (Get-PnAlbumSource -Album $_) -ne $script:PnRetrySource }).Count -eq 0)

        # A PN OUTAGE STOPS THE PIPELINE AND TOUCHES NOTHING (operator, 2026-10-07).
        #
        # 10-05 to 10-07: PN came up zoomed but short of full screen, every ADD FOLDER click
        # missed, and the rule below quarantined two whole batches (466 and 620 albums) --
        # 74 GB copied into failed\ until C: filled, and a strike on every album that the
        # next outage would have turned into a deletion. None of it was the albums' fault.
        #
        #   * 'pn control failed' -- PN could not be driven at all (ADD FOLDER, START, the
        #     pipe, PN not running or wedged). PN never saw the files.
        #   * applost -- PN vanished under the batch, past MaxTransientAttempts relaunches.
        # Both stop 'systemic' however many ladders were spent, and whatever the batch holds.
        #
        # 'processing never started' (PN took the folder and START, and produced nothing)
        # keeps the 2026-09-29 ruling below -- a single album PN errors on is retried and
        # then deleted -- but only for a few albums. More than MaxBatchQuarantines is a
        # pipeline failure too.
        $outage = ($retry.Counter -eq 'applost') -or ([string]$result.Reason -like 'pn control failed*')
        if ($pending.Count -gt 0 -and $outage) {
            $what = if ($retry.Counter -eq 'applost') {
                "$($retry.Spent) $spentCount time(s) and mastered nothing ($($result.Reason))"
            } else {
                "Platinum Notes could not be driven: $($retry.Spent) $spentCount time(s) ($($result.Reason))"
            }
            return (New-PnMassQuarantineStop -Config $Config -Manifest $Manifest -Phase 'process' -Outage `
                -Count $pending.Count -What $what -Where "staged in $($Config.PnInputDir)")
        }
        # Checked only where albums would actually be JUDGED (below, after the licensing
        # check): below MaxHandoverLadders nothing is quarantined anyway, and a licensing
        # failure must still be named as one whatever the batch's size.
        $mass = Test-PnMassQuarantine -Config $Config -Count $pending.Count -Total $pending.Count

        $stops    = $n
        $stopWord = 'handover ladder'
        # A LICENCE FAILURE IS NOT A BATCH OF BAD ALBUMS -- the rule Collect applies before it
        # judges anything, and this path judges instead of Collect. An unlicensed Platinum
        # Notes masters nothing, which is exactly what reaches here; quarantining would spend
        # a retry on every album (and condemn a retry-only batch outright) for a fault in the
        # box. Best-effort and bounded to this batch, as in Collect: no start time, no evidence.
        $licensing = $false
        if ($pending.Count -gt 0 -and ($allRetry -or $stops -ge $ladders)) {
            try {
                $since = ConvertFrom-PnManifestTime -Text ([string]$Manifest.CreatedUtc)
                if ($null -ne $since) {
                    $licensing = [bool](Get-PnAppFailureIndex -Config $Config -Since $since).Licensing
                }
            }
            catch { $licensing = $false }
            if ($licensing) {
                Write-PnLog -Config $Config -Level 'ERROR' -Event 'process' -Batch $Manifest.BatchId `
                    -Message ("Platinum Notes logged a LICENSING failure during this batch, so its albums are " +
                              "not judged: the batch is held until the activation is fixed")
                Add-PnPendingAlert -Config $Config -Message (
                    "Platinum Notes logged a LICENSING failure during batch $($Manifest.BatchId) and produced no output. " +
                    "Check its activation. The batch is held, not quarantined.")
            }
        }
        if ($pending.Count -gt 0 -and -not $licensing -and ($allRetry -or $stops -ge $ladders)) {
            if ($mass) {
                return (New-PnMassQuarantineStop -Config $Config -Manifest $Manifest -Phase 'process' `
                    -Count $pending.Count -Where "staged in $($Config.PnInputDir)" `
                    -What "Platinum Notes took the batch but never produced any output ($($result.Reason))")
            }
            $why = if ($allRetry) {
                "every album in it was already quarantined once, so they are judged now"
            } else {
                "that is $stops $stopWord(s), the MaxHandoverLadders limit"
            }
            Write-PnLog -Config $Config -Level 'WARN' -Event 'process' -Batch $Manifest.BatchId `
                -Message ("$($retry.Spent) $spentCount time(s) and nothing has ever been mastered for this " +
                          "batch; $why. Quarantining its $($pending.Count) album(s) and moving on")
            # ONE reason for every album, and no counts in it: an album that fails this way
            # again should read as the same failure, which is what Move-PnAlbumToFailed's
            # repeated-reason rule looks for.
            $qReason = 'Platinum Notes never produced any output for this batch'
            foreach ($a in $pending) {
                Move-PnAlbumToFailed -Config $Config -Manifest $Manifest -RelPath $a.RelPath `
                    -Source (Get-PnAlbumSource -Album $a) -Reason $qReason
            }
            Clear-PnAttempt -Config $Config -Key $key -Kind 'fault'
            Set-PnManifestPhase -Config $Config -Manifest $Manifest -Phase 'processed'
            return (New-PnPhaseResult -Success $true -Outcome 'ok' -Manifest $Manifest `
                -Message "$($retry.Counter) exhausted with nothing mastered; quarantined $($pending.Count) album(s)")
        }

        $atLimit = if ($mass) {
            "at $ladders it stops for good, because more than MaxBatchQuarantines ($(Get-PnMaxBatchQuarantines -Config $Config)) albums are never quarantined at once"
        } else {
            "at $ladders its albums are quarantined and the batch moves on"
        }
        Write-PnLog -Config $Config -Level 'ERROR' -Event 'process' -Batch $Manifest.BatchId `
            -Message ("$($retry.Spent) $spentCount time(s) and nothing has ever been mastered for this " +
                      "batch; stopping ($stopWord $stops of $ladders -- $atLimit). If Platinum Notes is broken, fix it; the watcher " +
                      "resumes this batch when it restarts, or revive it at once with: " +
                      "pn-pipeline.ps1 retry -Batch '$($Manifest.BatchId)'")
        Add-PnPendingAlert -Config $Config `
            -Message ("Batch $($Manifest.BatchId) stopped after $spentCount attempt(s) with no output " +
                      "produced at all: $($result.Reason)")
        return (New-PnPhaseResult -Success $false -Outcome 'systemic' -Message $result.Reason)
    }

    # A stall is NOT fatal: processing began, so Collect ships what finished and
    # quarantines the rest.
    #
    # Cleared here rather than only in Invoke-PnBatchCycle so the phase is correct when
    # called on its own, and so a Platinum Notes wobble that clears on the next attempt
    # cannot accumulate across hours into a stop.
    Clear-PnAttempt -Config $Config -Key "$($Manifest.BatchId)|process" -Kind 'fault'
    Set-PnManifestPhase -Config $Config -Manifest $Manifest -Phase 'processed'
    return (New-PnPhaseResult -Success $true -Outcome 'ok' -Message $result.Reason -Manifest $Manifest)
}

function Invoke-PnCollectPhase {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Manifest
    )

    # Nothing may be copied while Platinum Notes still has it open: a half-written file
    # copies cleanly and then verifies size-for-size against its own truncated source.
    Write-PnLog -Config $Config -Level 'INFO' -Event 'collect' -Batch $Manifest.BatchId `
        -Message 'starting: waiting for Platinum Notes to release every output file'

    # A WARN and carry on was the whole response to this, two lines under a comment saying
    # a still-open file must never be copied. It is not a warning, it is the fault: the
    # half-written file copies cleanly and then verifies size-for-size against its own
    # truncated source, so nothing downstream can tell it was truncated. Name the albums
    # that are still held and quarantine them.
    #
    # Only on TIMEOUT -- the happy path does not pay for this scan at all.
    $stillOpen = @{}
    if (-not (Wait-PnOutputsReady -OutputRoot $Config.PnOutputDir)) {
        foreach ($f in @(Get-ChildItem -LiteralPath $Config.PnOutputDir -File -Recurse `
                                       -Filter '*_pn.*' -ErrorAction SilentlyContinue)) {
            Write-PnHeartbeat -Config $Config -Activity 'collect'
            if (-not (Test-PnFileReady -Path $f.FullName)) {
                $stillOpen[[string]$f.DirectoryName] = [string]$f.Name
            }
        }
        Write-PnLog -Config $Config -Level 'WARN' -Event 'collect' -Batch $Manifest.BatchId `
            -Message ("some outputs were still open after the readiness timeout: " +
                      "$($stillOpen.Count) album directory(ies) affected")
    }

    $anyOutput = @(Get-ChildItem -LiteralPath $Config.PnOutputDir -File -Recurse -Filter '*_pn.*' -ErrorAction SilentlyContinue)
    $expected  = [int](@($Manifest.Albums | Where-Object { $_.Status -eq 'pending' } |
                         Measure-Object -Property TrackCount -Sum).Sum)

    # WHAT PLATINUM NOTES ITSELF SAID, read ONCE for the whole phase and consulted per
    # album below. Bounded to this batch, and entirely best-effort: a log that is missing,
    # locked or unparseable leaves Collect behaving exactly as it did before. See
    # Private/PnErrors.ps1.
    $pnFailures = $null
    try {
        $since = ConvertFrom-PnManifestTime -Text ([string]$Manifest.CreatedUtc)
        # NO BATCH START TIME, NO EVIDENCE. Without a window every event in the log tail --
        # including a decode failure from a batch months ago, against an album since
        # re-downloaded and staged to the same path -- could mark an album permanent, which
        # deletes it. Get-PnAppFailureIndex with no -Since is for unit callers supplying
        # their own text; the deleting path does not get to guess. Same rule, and the same
        # words, as Invoke-PnAppTempSweep's "no batch start time, so nothing is provably
        # stale": Collect simply behaves as it did before this feature existed.
        if ($null -ne $since) {
            $pnFailures = Get-PnAppFailureIndex -Config $Config -Since $since
        }
    }
    catch { $pnFailures = $null }

    # THE DISK BRAKE CHARGES NOTHING (2.53.0, spec 3.3). A batch the brake paused -- or one
    # Platinum Notes logged 'not enough space on the disk' in -- can come back short because
    # the disk was full, not because the albums are bad. Treated like a licensing failure: no
    # strike and nothing to failed\. An event from before the last automatic redo does not
    # count again.
    $brakeFired = Test-PnBatchBrakeFired -Config $Config -Manifest $Manifest
    if (-not $brakeFired -and $null -ne $pnFailures -and $pnFailures.PSObject.Properties['DiskFullLastUtc'] -and
        $null -ne $pnFailures.DiskFullLastUtc) {
        # A [datetime] is converted, never [string]'d: the ConvertFrom-Json date trap that
        # Save-PnManifest guards against when it writes this field.
        $redoneAt = $(if ($Manifest.BrakeRedoneUtc -is [datetime]) { ([datetime]$Manifest.BrakeRedoneUtc).ToUniversalTime() }
                      else { ConvertFrom-PnManifestTime -Text ([string]$Manifest.BrakeRedoneUtc) })
        if ($null -eq $redoneAt -or ([datetime]$pnFailures.DiskFullLastUtc) -gt $redoneAt) {
            $brakeFired = $true
            Add-PnManifestProperty -Manifest $Manifest -Name 'BrakeFired' -Value $true
            Save-PnManifest -Config $Config -Manifest $Manifest
            Write-PnLog -Config $Config -Level 'WARN' -Event 'collect' -Batch $Manifest.BatchId -Message (
                "Platinum Notes logged 'not enough space on the disk' during this batch " +
                "($(([datetime]$pnFailures.DiskFullLastUtc).ToString('o'))): no album is charged for coming back short")
        }
    }

    # A LICENCE FAILURE IS NOT 40 BAD ALBUMS. PN refusing to process looks, album by album,
    # exactly like every album being defective -- and would quarantine the lot, spending a
    # retry on each simultaneously. Systemic instead: the batch is untouched and resumes
    # once the licence is fixed.
    # `$expected -gt 0` is not decoration: without it, a batch with nothing left to collect
    # -- every album already non-pending, so PnOutputDir is legitimately empty -- would be
    # stopped by any licensing event that happened to fall inside its window. Same guard the
    # no-outputs check below carries, and for the same reason.
    if ($null -ne $pnFailures -and $pnFailures.Licensing -and $expected -gt 0 -and $anyOutput.Count -eq 0) {
        Add-PnPendingAlert -Config $Config -Message (
            "Platinum Notes logged a LICENSING failure during batch $($Manifest.BatchId) and produced no output. " +
            "Check its activation (it is per-user, and DPAPI-protected activation data does not survive a " +
            "password change on the pipeline account). The batch is held, not abandoned.")
        return (New-PnPhaseResult -Success $false -Outcome 'systemic' `
            -Message 'Platinum Notes logged a licensing failure and mastered nothing; the batch is held')
    }

    if ($expected -gt 0 -and $anyOutput.Count -eq 0 -and -not $brakeFired) {
        # Not one output anywhere means PN's output folder or mirroring changed.
        return (New-PnPhaseResult -Success $false -Outcome 'systemic' `
            -Message "no outputs found under $($Config.PnOutputDir)")
    }

    # JUDGE EVERY ALBUM FIRST, MOVE NOTHING UNTIL THE TOTAL IS KNOWN (operator, 2026-10-07).
    # More than MaxBatchQuarantines short albums is a pipeline failure -- a PN that stalled
    # part-way, an output tree that went away -- and those albums stay where they are, in
    # the inbox and the outbox, with the pipeline stopped. Quarantining them one by one as
    # they were found would have copied hundreds into failed\ before the count was known.
    # The listing is kept and reused by the loop below, so each album's outputs are read once.
    # Albums that came through the retry source are counted apart: they count toward neither
    # MaxBatchQuarantines nor the whole-batch rule (see Test-PnMassQuarantine).
    $short = 0
    $shortRetried = 0
    $judged = 0
    $judgedRetried = 0
    $foundBy = @{}
    $suspect = New-Object System.Collections.ArrayList
    foreach ($a in @($Manifest.Albums)) {
        if ($a.Status -ne 'pending') { continue }
        $judged++
        $albSrc = Get-PnAlbumSource -Album $a
        if ($albSrc -eq $script:PnRetrySource) { $judgedRetried++ }
        $outDir = Get-PnSourceStagePath -InputDir $Config.PnOutputDir -Source $albSrc -RelPath $a.RelPath
        $foundBy[$outDir] = @(Get-ChildItem -LiteralPath $outDir -File -Filter '*_pn.*' -ErrorAction SilentlyContinue)
        if ($foundBy[$outDir].Count -lt $a.TrackCount -or $stillOpen.ContainsKey($outDir)) {
            $short++
            if ($albSrc -eq $script:PnRetrySource) { $shortRetried++ }
            [void]$suspect.Add($a)
        }
    }
    if ($brakeFired -and $short -gt 0) {
        foreach ($s in $suspect) { $s | Add-Member -NotePropertyName RedoOutput -NotePropertyValue $true -Force }
        Save-PnManifest -Config $Config -Manifest $Manifest
        if ([string]::IsNullOrWhiteSpace([string]$Manifest.BrakeRedoneUtc)) {
            # ONE AUTOMATIC REDO. The cause is known and has cleared -- the gate let this phase
            # run, so the disk is above the brake again -- so this is not a pipeline fault.
            # The same path `retry -Batch` takes for RedoOutput albums: their outputs go, their
            # inputs stay, and PN masters them again.
            $cleared = Reset-PnSuspectOutput -Config $Config -Manifest $Manifest
            Add-PnManifestProperty -Manifest $Manifest -Name 'BrakeRedoneUtc' -Value ([datetime]::UtcNow.ToString('o'))
            Add-PnManifestProperty -Manifest $Manifest -Name 'BrakeFired' -Value $false
            Clear-PnBrakeRecord -Config $Config
            Set-PnManifestPhase -Config $Config -Manifest $Manifest -Phase 'staged'
            Write-PnDecision -Config $Config -Level 'WARN' -Event 'not-charged' -Batch $Manifest.BatchId `
                -What "rewound to Process: $short album(s) came back short after the disk brake" `
                -Cause 'the disk ran low during processing; the albums are not charged for it' `
                -Next "Platinum Notes is handed the batch again and masters only what is missing ($cleared output folder(s) cleared first); once per batch"
            Add-PnPendingAlert -Config $Config -Message (
                "Batch $($Manifest.BatchId): the disk brake fired during processing and $short album(s) came back short. " +
                "Nothing was quarantined; the batch is being mastered again (once).")
            return (New-PnPhaseResult -Success $true -Outcome 'ok' -Manifest $Manifest -Message "brake redo: $short album(s) short")
        }
        return (New-PnSafetyResult -Manifest $Manifest -Key "brake-short:$($Manifest.BatchId)" -Message (
            "Batch $($Manifest.BatchId): the disk brake fired again after the automatic redo, and $short album(s) are still " +
            "short. Nothing was quarantined or charged; they stay in $($Config.PnInputDir) and $($Config.PnOutputDir). Free " +
            "disk space, then pn-pipeline.ps1 retry -Batch '$($Manifest.BatchId)'"))
    }
    # Consumed: the batch came back whole despite the brake.
    if ($brakeFired) { Clear-PnBrakeRecord -Config $Config }
    if (Test-PnMassQuarantine -Config $Config -Count $short -Retried $shortRetried -Total $judged `
            -RetriedTotal $judgedRetried) {
        # MARK THE ALBUMS WHOSE OUTPUT CANNOT BE TRUSTED. `retry -Batch` rewinds this batch to
        # Process, and Platinum Notes skips a track whose output already exists -- so a file
        # it still had open here (half-written) would survive the re-run, pass this count,
        # and ship truncated. The rewind deletes these albums' outputs first (see
        # Reset-PnSuspectOutput); their input stays in the inbox, so nothing is lost.
        foreach ($s in $suspect) {
            $s | Add-Member -NotePropertyName RedoOutput -NotePropertyValue $true -Force
        }
        Save-PnManifest -Config $Config -Manifest $Manifest
        $whatShort = "$short album(s) came back from Platinum Notes incomplete or still open"
        if ($shortRetried -gt 0) {
            $whatShort += " ($shortRetried of them retried, not counted)"
        }
        return (New-PnMassQuarantineStop -Config $Config -Manifest $Manifest -Phase 'collect' -Count $short `
            -Retried $shortRetried -What $whatShort `
            -Where "in $($Config.PnInputDir) and $($Config.PnOutputDir) (retry -Batch re-drives Platinum Notes, which masters only the missing tracks)")
    }

    foreach ($a in @($Manifest.Albums)) {
        if ($a.Status -ne 'pending') { continue }
        Write-PnHeartbeat -Config $Config -Activity 'collect'

        # Deterministic lookup: PN mirrors the INPUT TREE, so an album staged under
        # _src_<source>\ has its outputs under the same relative path and nowhere else.
        $albSource = Get-PnAlbumSource -Album $a
        $stageRel  = Get-PnStageRelPath -Source $albSource -RelPath $a.RelPath
        # The same helper the count above keyed $foundBy with, so the lookup cannot miss.
        $outDir    = Get-PnSourceStagePath -InputDir $Config.PnOutputDir -Source $albSource -RelPath $a.RelPath
        $found     = @($foundBy[$outDir])

        if ($found.Count -lt $a.TrackCount) {
            # ASK PN WHY BEFORE GUESSING. "expected 12, found 11" is the same sentence for a
            # transient crash and for a track that can never be decoded, and the difference
            # is one wasted mastering pass plus, at the end of it, a deleted album.
            $why  = Get-PnShortAlbumReason -Expected ([int]$a.TrackCount) -Outputs $found `
                        -InputDir ([System.IO.Path]::Combine($Config.PnInputDir, $stageRel))
            $perm = $false
            if ($null -ne $pnFailures) {
                $inDir = @(Get-PnAppAlbumFailure -Index $pnFailures `
                               -StagedDir ([System.IO.Path]::Combine($Config.PnInputDir, $stageRel)))
                if (@($inDir).Count -gt 0) {
                    $why  = "$why. " + (Format-PnAppAlbumFailureReason -Failures $inDir)
                    $perm = $true
                }
            }
            if ($perm) {
                Move-PnAlbumToFailed -Config $Config -Manifest $Manifest -RelPath $a.RelPath `
                    -Source $albSource -Permanent -Reason $why
            }
            else {
                Move-PnAlbumToFailed -Config $Config -Manifest $Manifest -RelPath $a.RelPath `
                    -Source $albSource -Reason $why
            }
            continue
        }

        # Counted, but one of them is still being written. Shipping it would send a
        # truncated file that verifies perfectly against itself.
        if ($stillOpen.ContainsKey($outDir)) {
            Move-PnAlbumToFailed -Config $Config -Manifest $Manifest -RelPath $a.RelPath `
                -Source $albSource `
                -Reason ("Platinum Notes still had '$($stillOpen[$outDir])' open after the readiness " +
                         "timeout, so this album could not be collected without truncating it")
            continue
        }

        # NOTHING RIDES ALONG. This is an audio pipeline: only the mastered tracks ship, and
        # artwork, cue sheets, NFOs and every other non-audio file are dropped with the
        # staging tree. (Until 2026-09-29 top-level non-audio files were copied across,
        # while the same file one directory down was dropped -- an inconsistency the
        # 2026-09-28 live drive surfaced, settled in favour of audio only.)

        Write-PnLog -Config $Config -Level 'INFO' -Event 'collect' -Batch $Manifest.BatchId `
            -Album $a.RelPath -Message "$($found.Count) output(s) verified"
    }

    Set-PnManifestPhase -Config $Config -Manifest $Manifest -Phase 'collected'
    return (New-PnPhaseResult -Success $true -Outcome 'ok' -Message 'collect complete' -Manifest $Manifest)
}

function Invoke-PnShipPhase {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Transfer,
        [Parameter(Mandatory)][object]$Manifest
    )

    # An empty output tree is one fault, not one fault per album. Quarantining 530 albums
    # individually would copy nothing anywhere -- the input half those copies come from
    # lives on the same tree -- and bury the real cause under 530 alerts. Collect draws
    # this line for exactly the same reason; Ship now draws it in the same place.
    $stillPending = @(@($Manifest.Albums) | Where-Object { $_.Status -eq 'pending' })
    if ($stillPending.Count -gt 0) {
        $anyOutput = @(Get-ChildItem -LiteralPath $Config.PnOutputDir -File -Recurse `
                                     -ErrorAction SilentlyContinue)
        if ($anyOutput.Count -eq 0) {
            return (New-PnPhaseResult -Success $false -Outcome 'systemic' `
                -Message "no outputs left under $($Config.PnOutputDir) with $($stillPending.Count) album(s) still to ship")
        }
    }

    # EXCLUSIVE DESTINATION (claims spec Part B): every album is uploaded beside its
    # destination and renamed into place. Said once per pass when the destination cannot.
    #
    # GUARDED. Identity needs StateDir, and a hand-built test config may have none; a
    # transfer without the probe (a test fake) cannot rename either. Both ship the
    # pre-2.31.0 way rather than failing the phase.
    $shipName = ''
    $shipTok  = ''
    $shipIdProblem = ''
    try {
        $shipId   = Get-PnPipelineIdentity -Config $Config
        $shipName = [string]$shipId.Name
        $shipTok  = [string]$shipId.Token
    }
    catch { $shipName = ''; $shipTok = ''; $shipIdProblem = $_.Exception.Message }
    $canRename = $false
    # SHIPPING WITHOUT THE GUARD IS A WARN, NEVER AN ALERT (operator, 2026-09-14) -- but never
    # silent either. A transfer without the probe (a test fake) says nothing: it never had a guard.
    if ($Transfer.PSObject.Methods['SupportsClaims']) {
        if (-not $shipName) {
            Write-PnLog -Config $Config -Level 'WARN' -Event 'ship' -Batch $Manifest.BatchId -Message (
                "the pipeline identity could not be read ($shipIdProblem), and the ship temporaries are named by it, " +
                'so this pass ships directly into place; two pipelines shipping one Artist\Album at the same moment could merge them')
        }
        else {
            try { $canRename = [bool]$Transfer.SupportsClaims() } catch { $canRename = $false }
            if (-not $canRename) {
                Write-PnLog -Config $Config -Level 'WARN' -Event 'ship' -Batch $Manifest.BatchId -Message (
                    'the destination cannot run the atomic-rename probe, so this pass ships directly into place; ' +
                    'two pipelines shipping one Artist\Album at the same moment could merge them')
            }
        }
    }
    $shipIndex = @{}
    $idx = 0
    foreach ($mA in @($Manifest.Albums)) { $idx++; $shipIndex[(Get-PnAlbumIdentity -Source (Get-PnAlbumSource -Album $mA) -RelPath $mA.RelPath)] = $idx }

    # COUNTED BEFORE ANYTHING IS QUARANTINED, as in Collect (operator, 2026-10-07): an
    # outbox that lost more than a few albums' outputs between Collect and here is a fault
    # in the box, and those albums stay put with the pipeline stopped.
    $gone = 0
    $toShip = 0
    # Kept for the loop below: an album whose listing here was already complete is not
    # listed again. A short one is, so it still gets its second look before any verdict.
    $seenComplete = @{}
    foreach ($a in @($Manifest.Albums)) {
        if ($a.Status -ne 'pending') { continue }
        $toShip++
        $od = Get-PnSourceStagePath -InputDir $Config.PnOutputDir -Source (Get-PnAlbumSource -Album $a) -RelPath $a.RelPath
        $ls = @(Get-ChildItem -LiteralPath $od -File -Filter '*_pn.*' -ErrorAction SilentlyContinue)
        if ($ls.Count -lt [int]$a.TrackCount) { $gone++ } else { $seenComplete[$od] = $ls }
    }
    if (Test-PnMassQuarantine -Config $Config -Count $gone -Total $toShip) {
        return (New-PnMassQuarantineStop -Config $Config -Manifest $Manifest -Phase 'ship' -Count $gone `
            -What "$gone album(s) lost mastered output between Collect and Ship" `
            -Where "in $($Config.PnInputDir) and $($Config.PnOutputDir)")
    }

    # Same shape as Pull: move the bytes concurrently, then do all the bookkeeping here.
    $wanted = New-Object System.Collections.ArrayList
    foreach ($a in @($Manifest.Albums)) {
        if ($a.Status -ne 'pending') { continue }
        # Source-scoped on the way OUT of the staging tree, source-blind on the way IN
        # to the destination. /music_download is a beets inbox, so a '_src_stack2' there
        # would file the library differently depending on which stack won the download;
        # but the mastered bytes are wherever PN mirrored them, which is under the same
        # scoped path Pull staged into.
        $albSource = Get-PnAlbumSource -Album $a
        $outDir    = Get-PnSourceStagePath -InputDir $Config.PnOutputDir `
                                           -Source $albSource -RelPath $a.RelPath

        # A `continue` here used to DESTROY this album, silently.
        #
        # It dropped out of the work list, the bookkeeping loop below then skipped it for
        # want of a verdict, and the phase still returned success -- so Housekeep emptied
        # both staging trees and the batch retired 'done' with the album still 'pending'.
        # Pull deletes from /completed the moment an album lands, so those trees held the
        # LAST copy. Measured 2026-08-26: gone from every location, no alert, no ERROR,
        # not one log line naming it.
        #
        # Collect verified this directory minutes ago, so its absence now is an anomaly
        # and never routine. Test-Path also answers false for a directory that exists but
        # cannot be READ -- the same fault that stopped the watcher later in this very
        # batch, which would have landed here as destruction rather than a halt.
        #
        # Quarantine saves the input half, which is still on disk and is what makes the
        # album recoverable with `retry`.
        #
        # But look TWICE first. The fault that provoked all of this was momentary -- the
        # directory was still there when the operator counted afterwards, and had merely
        # been unreadable for an instant. Quarantining on the first refusal turns a blip
        # into a manual `retry`, and this branch is rare enough that a short pause costs
        # nothing: it runs only for an album that has already failed once.
        #
        # Once, not until it works. A blip is absorbed; a directory that is genuinely gone
        # still quarantines on this tick instead of holding the phase open.
        if (-not (Test-Path -LiteralPath $outDir)) {
            # Get-PnConfig supplies the default; this only guards a config that sets it to 0.
            $pause = [int]$Config['OutputRecheckMs']
            if ($pause -le 0) { $pause = 750 }
            Write-PnLog -Config $Config -Level 'WARN' -Event 'ship' -Batch $Manifest.BatchId `
                -Album $a.RelPath -Message "mastered output did not answer; looking again in ${pause}ms"
            Start-Sleep -Milliseconds $pause
        }
        if (-not (Test-Path -LiteralPath $outDir)) {
            Move-PnAlbumToFailed -Config $Config -Manifest $Manifest -RelPath $a.RelPath `
                -Source $albSource `
                -Reason 'its mastered output was gone or unreadable when Ship came to send it, and still gone on a second look'
            continue
        }

        # COMPLETE, not merely PRESENT -- and those are not the same question.
        #
        # Collect counts `*_pn.*` against TrackCount and quarantines an album Platinum
        # Notes did not fully produce. That is right, and it fires for real: 2026-08-27,
        # "expected 8 output(s), found 4". But Collect runs ONCE, at its phase boundary,
        # and Ship runs again on every retry -- and Ship's only per-album question was
        # whether the directory EXISTS. An album that lost outputs in between (Platinum
        # Notes still finishing after the readiness wait timed out, a partial re-run, a
        # file removed) was shipped as though it were whole, and the phase reported
        # success. Reported by the operator; reproduced in ShipMissingOutput.Tests.ps1.
        #
        # Same rule and the same words as Collect, applied at the only moment that can be
        # trusted: the one where the bytes actually leave.
        $outputs = if ($seenComplete.ContainsKey($outDir)) { @($seenComplete[$outDir]) }
                   else { @(Get-ChildItem -LiteralPath $outDir -File -Filter '*_pn.*' -ErrorAction SilentlyContinue) }
        if ($outputs.Count -lt [int]$a.TrackCount) {
            Move-PnAlbumToFailed -Config $Config -Manifest $Manifest -RelPath $a.RelPath `
                -Source $albSource `
                -Reason (Get-PnShortAlbumReason -Expected ([int]$a.TrackCount) -Outputs $outputs `
                    -InputDir (Get-PnSourceStagePath -InputDir $Config.PnInputDir `
                                   -Source $albSource -RelPath $a.RelPath))
            continue
        }

        # Measured once, here, and carried on the item: the pool sorts on it to start the
        # big albums first, and the progress callback reads it back to count bytes shipped.
        $size = [long](@(Get-ChildItem -LiteralPath $outDir -File -Recurse -ErrorAction SilentlyContinue) |
                Measure-Object -Property Length -Sum).Sum
        # Key, not RelPath, is what every map below is keyed on. Two stacks delivering
        # `Artist/Album` put two albums with ONE RelPath in this batch, and a RelPath-keyed
        # verdict map applies one transfer's outcome to both -- so the second is marked
        # shipped without ever being sent, and is neither retried nor quarantined. The
        # same shape Set-PnAlbumStatus was keyed against; this is the other half of it.
        $shipKeyId = Get-PnAlbumIdentity -Source $albSource -RelPath $a.RelPath
        $shipLeaf  = ''
        if ($canRename) {
            $shipLeaf = Get-PnShipTempLeaf -PipelineName $shipName -Token $shipTok -BatchId $Manifest.BatchId -Album $a -Index ([int]$shipIndex[$shipKeyId])
        }
        [void]$wanted.Add([PSCustomObject]@{
            RelPath  = $a.RelPath; LocalDir = $outDir; Bytes = $size
            Source   = $albSource
            Key      = $shipKeyId
            TempLeaf = $shipLeaf })
    }

    $shipped   = @{}
    $shipWhy   = @{}
    $shipWhere = @{}
    if ($wanted.Count -gt 0) {
        $shipBytes = @{}
        foreach ($w in @($wanted)) { $shipBytes[[string]$w.Key] = [long]$w.Bytes }
        $shipTotal = [long](@($shipBytes.Values) | Measure-Object -Sum).Sum
        $upGB      = [math]::Round($shipTotal / 1GB, 2)
        Write-PnLog -Config $Config -Level 'INFO' -Event 'ship' -Batch $Manifest.BatchId `
            -Message "starting: $($wanted.Count) album(s), about ${upGB}GB up to $(Get-PnDestinationPath -Config $Config)"
        # $ok is READ. On 2026-08-26 this callback ignored it, and progress.json recorded
        # Done 530 / Total 530 and 28301544053 of 28301544053 bytes for a Ship that had
        # not shipped everything -- so the first read of the incident was "it finished
        # shipping and then stopped", which is the opposite of what happened. A failed
        # album must not advance the bar by its full size, or by anything at all.
        $sp = @{ Bytes = [long]0; Moved = 0; Last = [datetime]::MinValue }
        $onShipped = {
            param($done, $total, $item, $ok)
            if ($ok) {
                $sp.Moved++
                $sp.Bytes += [long]$shipBytes[[string]$item.Key]
            }
            if ($done -lt $total -and ((Get-Date) - $sp.Last).TotalMilliseconds -lt 1000) { return }
            $sp.Last = Get-Date
            Write-PnProgress -Config $Config -BatchId $Manifest.BatchId -Phase 'ship' `
                -Done $sp.Moved -Total $total -BytesDone $sp.Bytes -BytesTotal $shipTotal
        }

        $started = Get-Date
        try { $results = @($Transfer.PushAlbums(@($wanted), $onShipped)) }
        catch { return (New-PnPhaseResult -Success $false -Outcome 'transient' -Message "ship failed: $($_.Exception.Message)") }
        foreach ($r in $results) {
            # Key, falling back to RelPath: a transfer seam that predates this echoes
            # only the path, and a single-source batch has one album per path anyway.
            $rk = [string]$r.RelPath
            if ($r.PSObject.Properties['Key'] -and -not [string]::IsNullOrWhiteSpace([string]$r.Key)) {
                $rk = [string]$r.Key
            }
            $shipped[$rk] = [bool]$r.Success
            # Absent on a transfer seam that predates 2.17.0, hence the guarded read.
            $why = ''
            if ($r.PSObject.Properties['Reason']) { $why = [string]$r.Reason }
            $shipWhy[$rk] = $why
            $where = ''
            if ($r.PSObject.Properties['RemotePath']) { $where = [string]$r.RemotePath }
            $shipWhere[$rk] = $where
        }

        $bytes = [long]((@($wanted) | ForEach-Object {
                     Get-ChildItem -LiteralPath $_.LocalDir -File -ErrorAction SilentlyContinue } |
                     Measure-Object -Property Length -Sum).Sum)
        $secs = [math]::Max(((Get-Date) - $started).TotalSeconds, 0.001)
        Write-PnLog -Config $Config -Level 'INFO' -Event 'ship' -Batch $Manifest.BatchId `
            -Message ("$($wanted.Count) album(s), $([math]::Round($bytes/1MB,1))MB in " +
                      "$([math]::Round($secs,1))s = $([math]::Round(($bytes/1MB)/$secs,2)) MB/s")
    }

    # RECORD THE SUCCESSES FIRST, then deal with the failures -- and the order is the
    # whole fix.
    #
    # This loop used to `return` the moment it met a failed album, so every album after it
    # kept Status 'pending' however well its transfer had gone. On 2026-08-27 the failing
    # album was FIRST in the manifest, so Future Sound of Egypt -- 686MB that shipped
    # perfectly -- was re-sent on all ten attempts and never once marked. An album marked
    # 'shipped' is skipped by the `$a.Status -ne 'pending'` test above on the next pass,
    # so a retry now carries the failures and nothing else.
    $failedAlbums = New-Object System.Collections.ArrayList
    $shippedThisPass = 0
    foreach ($a in @($Manifest.Albums)) {
        if ($a.Status -ne 'pending') { continue }
        $albSource = Get-PnAlbumSource -Album $a
        # Identity first, path as a fallback: a transfer seam that does not echo Key
        # answers on the path alone, and a single-source batch has one album per path.
        # The fallback cannot separate two stacks' copies -- but only a seam outside
        # this repo takes it, and both seams here echo Key.
        $shipKey = Get-PnAlbumIdentity -Source $albSource -RelPath $a.RelPath
        if (-not $shipped.ContainsKey($shipKey)) { $shipKey = [string]$a.RelPath }
        if (-not $shipped.ContainsKey($shipKey)) { continue }

        $outDir = Get-PnSourceStagePath -InputDir $Config.PnOutputDir `
                                        -Source $albSource -RelPath $a.RelPath

        if (-not $shipped[$shipKey]) {
            [void]$failedAlbums.Add([PSCustomObject]@{ Album = $a; Key = $shipKey })
            continue
        }

        $shippedThisPass++
        Set-PnAlbumStatus -Config $Config -Manifest $Manifest -RelPath $a.RelPath `
                          -Source $albSource -Status 'shipped'

        # A DISAMBIGUATED DESTINATION IS NEVER SILENT. Ship files this album beside the
        # other release rather than into it, because /music_download is a beets inbox and
        # one directory there means one album -- but the fact that it had to is evidence
        # of a real upstream fault: Soularr filed two different releases under one
        # Artist\Album. Absorbing that quietly would hide the bug that is being fixed
        # separately, and leave an oddly-named directory nobody could account for.
        # Compare LEAF NAMES, not whole paths: Ship does not know whether the transfer
        # seam speaks '/music_download/A/Album' or 'D:\music\A\Album', and the leaf is the
        # only part the disambiguator touches.
        $landed   = [string]$shipWhere[$shipKey]
        $wantLeaf = @($a.RelPath -split '[\\/]' | Where-Object { $_ -ne '' })[-1]
        $gotLeaf  = ''
        if ($landed) { $gotLeaf = @($landed -split '[\\/]' | Where-Object { $_ -ne '' })[-1] }

        if ($gotLeaf -and ($gotLeaf -ne $wantLeaf)) {
            # On the ALBUM RECORD, not only in the log. A log line is the only trace of
            # where a disambiguated album went, and logs are pruned; the manifest is the
            # thing an operator still has when they come to ask which directory holds it.
            Add-PnManifestProperty -Manifest $a -Name 'ShippedTo' -Value $landed
            Save-PnManifest -Config $Config -Manifest $Manifest

            Write-PnLog -Config $Config -Level 'WARN' -Event 'ship' -Batch $Manifest.BatchId `
                -Album $a.RelPath -Message ("destination collision: '$($a.RelPath)' was already held by a " +
                    "different release, so this one shipped to '$landed' instead. Two releases share one " +
                    "Artist\Album upstream.")
            Add-PnPendingAlert -Config $Config `
                -Message "Album path collision: $($a.RelPath) shipped to '$landed' - two releases share one name upstream"
        }

        # -ErrorAction, and it is load-bearing. This was the ONE Get-ChildItem in this file
        # without it, and on 2026-08-26 it killed the watcher outright at album 229 of 530:
        # the directory it had listed eleven minutes earlier would not list now, the error
        # was terminating under the $ErrorActionPreference = 'Stop' pn-pipeline.ps1 sets,
        # and it unwound past Start-PnPipeline onto a stderr that -WindowStyle Hidden
        # discards. Nothing was logged and the batch stalled at 'collected'.
        #
        # The album is already shipped and VERIFIED at the far end by the time this runs --
        # Get-PnPushWork compares every remote file against its local original before it
        # reports success. So this number decorates a log line and nothing else reads it,
        # which makes any failure to produce it worth exactly one unknown byte count.
        $bytes = [long](@(Get-ChildItem -LiteralPath $outDir -File -ErrorAction SilentlyContinue) |
                        Measure-Object -Property Length -Sum).Sum
        Write-PnLog -Config $Config -Level 'INFO' -Event 'ship' -Batch $Manifest.BatchId `
            -Album $a.RelPath -Message "shipped $([math]::Round($bytes/1GB,3))GB"
    }

    if ($failedAlbums.Count -gt 0) {
        # The budget counts CONSECUTIVE FRUITLESS passes, so a pass that shipped something
        # spends nothing.
        #
        # This counter is keyed on the BATCH, and until this change no album was ever
        # marked mid-batch, so the distinction could not arise. Now that a pass can ship
        # some albums and fail others, an accumulating counter would abandon a large batch
        # that was steadily working through itself -- three albums failing on three
        # different passes would exhaust a budget of three. That would be a new way to
        # lose a batch, introduced by the fix for losing the albums.
        if ($shippedThisPass -gt 0) { Clear-PnAttempt -Config $Config -Key $Manifest.BatchId }

        # ONE attempt for the pass, not one per album. Returning on the first failure used
        # to make that the same thing; now that every failure is reported, counting each
        # one would spend a retry budget of 3 on a single pass over 3 bad albums.
        $n = Add-PnAttempt -Config $Config -Key $Manifest.BatchId -Phase 'ship'
        foreach ($f in @($failedAlbums)) {
            $why = [string]$shipWhy[$f.Key]
            if ([string]::IsNullOrWhiteSpace($why)) { $why = 'no reason reported by the transfer' }
            Write-PnLog -Config $Config -Level 'WARN' -Event 'ship' -Batch $Manifest.BatchId `
                -Album $f.Album.RelPath -Message "ship failed (attempt $n): $why"
        }

        $names = (@($failedAlbums | ForEach-Object { $_.Album.RelPath }) -join ', ')
        if (-not (Test-PnAttemptExceeded -Config $Config -Key $Manifest.BatchId -Phase 'ship')) {
            return (New-PnPhaseResult -Success $false -Outcome 'transient' -Message "ship failed: $names")
        }

        # QUARANTINE THE ALBUMS. Do NOT abandon the batch.
        #
        # Returning 'terminal' here was wrong, and the reason is a mechanism interaction
        # rather than anything visible in this function. Abandoning a batch deliberately
        # skips Housekeep so the mastered outputs survive for `retry -Batch` -- but the
        # NEXT batch's Stage finds a non-empty PnOutputDir, correctly refuses to merge a
        # previous batch into its own, and quarantines the lot to failed/orphaned-output-*.
        # Measured 2026-08-27: outputs present 1, then 0 after the next Stage, so
        # `retry -Batch` resumed at 'collected' with nothing to ship and quarantined every
        # album. The escape hatch worked only until the next batch ran -- minutes, at 26
        # batches a day.
        #
        # Quarantining instead keeps the batch on its normal path: the albums that shipped
        # stay shipped, the stubborn ones go to failed/<batch>/<album>/ with BOTH halves
        # saved by Move-PnAlbumToFailed, the batch retires, and Housekeep leaves the trees
        # clean for the next one. Recovery is `retry -Album`, which already works and is
        # already tested. The cost is one re-run through Platinum Notes, which is what a
        # Collect quarantine has always cost.
        #
        # Ship was the ONLY producer of 'terminal'. The abandonment machinery stays as the
        # guard it was written to be -- if any phase ever returns 'terminal' again, the
        # watchdog must not resurrect that batch every five minutes -- but nothing reaches
        # it today. See tests/ShipCollision.Tests.ps1.
        #
        # BUT NOT A WHOLE BATCH (operator, 2026-10-07). A destination that is down fails
        # every album, and that is the destination's fault: they stay in the outbox and the
        # pipeline stops. The ship counter is left spent, so each restart tries ONE pass and
        # the first one that ships anything clears it and the batch carries on.
        if (Test-PnMassQuarantine -Config $Config -Count @($failedAlbums).Count -Total @($wanted).Count) {
            return (New-PnMassQuarantineStop -Config $Config -Manifest $Manifest -Phase 'ship' `
                -Count @($failedAlbums).Count -Where "in $($Config.PnOutputDir)" `
                -What "Ship failed $n time(s) for $(@($failedAlbums).Count) album(s); the destination is the likely fault")
        }
        foreach ($f in @($failedAlbums)) {
            $why = [string]$shipWhy[$f.Key]
            if ([string]::IsNullOrWhiteSpace($why)) { $why = 'no reason reported by the transfer' }
            Move-PnAlbumToFailed -Config $Config -Manifest $Manifest -RelPath $f.Album.RelPath `
                -Source (Get-PnAlbumSource -Album $f.Album) `
                -Reason "ship failed $n time(s) and gave up: $why"
        }
        Add-PnPendingAlert -Config $Config `
            -Message ("Ship gave up on $($failedAlbums.Count) album(s) in batch $($Manifest.BatchId) " +
                      "and quarantined them: $names. Recover with: pn-pipeline.ps1 retry -Album '<path>'")
        Clear-PnAttempt -Config $Config -Key $Manifest.BatchId
    }

    Clear-PnAttempt -Config $Config -Key $Manifest.BatchId

    # A quarantined album's upload is waste on the destination (spec 6.3).
    if ($canRename -and $Transfer.PSObject.Methods['RemoveShipTemp']) {
        foreach ($qa in @(@($Manifest.Albums) | Where-Object { $_.Status -eq 'quarantined' })) {
            $qid  = Get-PnAlbumIdentity -Source (Get-PnAlbumSource -Album $qa) -RelPath $qa.RelPath
            $leaf = Get-PnShipTempLeaf -PipelineName $shipName -Token $shipTok -BatchId $Manifest.BatchId -Album $qa -Index ([int]$shipIndex[$qid])
            try { [void]$Transfer.RemoveShipTemp([string]$qa.RelPath, $leaf) } catch { }
        }
    }

    Set-PnManifestPhase -Config $Config -Manifest $Manifest -Phase 'shipped'
    return (New-PnPhaseResult -Success $true -Outcome 'ok' -Message 'ship complete' -Manifest $Manifest)
}

function Invoke-PnHousekeepPhase {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Manifest
    )

    # NOTHING PENDING IS EVER DELETED. Ship leaves every album shipped or quarantined; one
    # still pending here is a bug upstream, and Housekeep would otherwise have no reason to
    # give for deleting it.
    $pending = @(@($Manifest.Albums) | Where-Object { $_.Status -eq 'pending' })
    if ($pending.Count -gt 0) {
        return (New-PnSafetyResult -Manifest $Manifest -Key "count:$($Manifest.BatchId)" -Message (
            "Batch $($Manifest.BatchId) reached Housekeep with $($pending.Count) album(s) still pending, first " +
            "'$($pending[0].RelPath)'. Housekeep deletes only albums that shipped or were quarantined, so nothing " +
            "was deleted. Revive it with: pn-pipeline.ps1 retry -Batch '$($Manifest.BatchId)'"))
    }

    # 1. EACH ALBUM'S OWN FOLDERS, through the gate (2.53.0). This deleted both trees
    #    wholesale until 2.53.0; on 2026-10-14 those trees held the only copy of 737 albums
    #    no batch owned. It beats per album: a watcher that is deleting is working.
    $left = Remove-PnBatchStaging -Config $Config -Manifest $Manifest

    # A PLATINUM NOTES STILL HOLDING A STAGED FILE. Measured 2026-09-29, batch
    # 2026-09-29T150721: PN hung on one track with its window up and does not share delete,
    # so this phase went systemic every five minutes for ever. The batch is over by now, so
    # nothing PN can still be doing here is wanted.
    if ($left.Count -gt 0 -and (Stop-PnApplicationHoldingStaging -Config $Config -BatchId $Manifest.BatchId -Held $left)) {
        $left = Remove-PnBatchStaging -Config $Config -Manifest $Manifest
    }

    if ($left.Count -gt 0) {
        # Name the file. "could not empty C:\pn\in" alone sent the operator to the box to
        # find out which one it was.
        $first = $left[0]
        $dir   = @($Config.PnInputDir, $Config.PnOutputDir) |
                 Where-Object { $first.StartsWith($_, [System.StringComparison]::OrdinalIgnoreCase) } |
                 Select-Object -First 1
        if (-not $dir) { $dir = $Config.PnInputDir }
        return (New-PnPhaseResult -Success $false -Outcome 'systemic' -Message (
            "could not empty $dir`: $($left.Count) file(s) left, first '$first'"))
    }
    Remove-PnEmptyStagingDirs -Config $Config

    # 2. ANYTHING LEFT BELONGS TO NO ALBUM OF THIS BATCH: rule 2's stop, never a delete.
    $stray = Get-PnOwnershipStop -Config $Config -Manifest $Manifest
    if ($null -ne $stray) { return (New-PnSafetyResult -Manifest $Manifest -Key $stray.Key -Message $stray.Message) }
    # NOT @(...): it returns ,$array, and @() would wrap that in a one-element array.
    $rest = Get-PnStagingLeftover -Config $Config
    if ($rest.Count -gt 0) {
        return (New-PnSafetyResult -Manifest $Manifest -Key "strays:$($rest[0])" -Message (
            "Batch $($Manifest.BatchId)'s albums are cleared, but the staging trees still hold $($rest.Count) item(s) " +
            "no album of it owns, first '$($rest[0])'. Nothing was deleted. Move them out, then pn-control start."))
    }

    # MAINTENANCE HANGING OFF THIS PHASE, not part of its contract.
    #
    # Housekeep's job is to leave the staging trees clean, and it has just done it. The
    # condemned sweep is here because this is the moment the batch's own quarantines have
    # been written and the watcher is already in a delete-and-heartbeat phase -- but it
    # must never be able to abandon a batch, so it is wrapped and its verdict is not
    # consulted. Every per-entry failure inside it is already best effort; this catches
    # the case where the sweep itself cannot run at all.
    try { Invoke-PnCondemnedSweep -Config $Config -Manifest $Manifest | Out-Null }
    catch {
        # A SAFETY STOP IS NOT "the sweep could not run": it is a delete the gate refused,
        # and it must stop the pipeline (2.53.0).
        if (Test-PnSafetyError -ErrorRecord $_) { throw }
        Write-PnLog -Config $Config -Level 'WARN' -Event 'cleanup' -Batch $Manifest.BatchId `
            -Message "condemned sweep failed: $($_.Exception.Message)"
    }

    # PLATINUM NOTES' OWN LEFTOVERS. Same rule as the condemned sweep above: hung off this
    # phase because PN is demonstrably not running and the trees are already empty, wrapped
    # so it can never fail a batch. Bounded by the batch's own start, so nothing written
    # during this batch is touched. See Private/PnTemp.ps1 for why this is the pipeline's
    # problem: the leak lands on the volume Test-PnDiskHeadroom measures.
    try {
        # ToLocalTime is NOT decoration: Invoke-PnAppTempSweep compares this against
        # $f.LastWriteTime, and .NET compares two DateTimes by raw ticks without regard to
        # Kind -- so a UTC value would silently shift the window by the box's offset.
        $since = ConvertFrom-PnManifestTime -Text ([string]$Manifest.CreatedUtc)
        if ($null -ne $since) { $since = $since.ToLocalTime() }
        $t = Invoke-PnAppTempSweep -Config $Config -OlderThan $since
        if ($t.Swept -gt 0) {
            Write-PnLog -Config $Config -Level 'INFO' -Event 'cleanup' -Batch $Manifest.BatchId -Message (
                "swept $($t.Swept) abandoned Platinum Notes temp file(s), $([math]::Round($t.Bytes/1GB,2))GB reclaimed")
        }
        elseif ($t.Skipped -gt 0 -and $t.Reason -eq '') {
            Write-PnLog -Config $Config -Level 'INFO' -Event 'cleanup' -Batch $Manifest.BatchId -Message (
                "$($t.Skipped) Platinum Notes temp file(s) left in place (too recent, or still held)")
        }
        # A SWEEP THAT DECLINED MUST SAY SO. Until 2026-09-23 the only silent outcome was
        # also the only outcome that ever happened -- the sweep refused because PN was
        # running, logged nothing, and read from outside as "there was nothing to sweep".
        # It took a filesystem probe to tell those two apart. An empty Reason now means
        # the sweep RAN, and that distinction is what makes the log answer §13 item 3.
        elseif ($t.Reason -ne '') {
            Write-PnLog -Config $Config -Level 'INFO' -Event 'cleanup' -Batch $Manifest.BatchId `
                -Message "temp sweep skipped: $($t.Reason)"
        }
    }
    catch {
        Write-PnLog -Config $Config -Level 'WARN' -Event 'cleanup' -Batch $Manifest.BatchId `
            -Message "Platinum Notes temp sweep failed: $($_.Exception.Message)"
    }

    # THE BRACES for the retry counters (Private/State.ps1). Every give-up path clears its
    # own since 2.45.0; this catches the ones whose owner never got the chance.
    try {
        $s = Invoke-PnStaleAttemptSweep -Config $Config
        if ($s.Removed -gt 0) {
            Write-PnLog -Config $Config -Level 'INFO' -Event 'cleanup' -Batch $Manifest.BatchId `
                -Message "swept $($s.Removed) stale retry counter(s) from the state directory"
        }
    }
    catch {
        Write-PnLog -Config $Config -Level 'WARN' -Event 'cleanup' -Batch $Manifest.BatchId `
            -Message "stale counter sweep failed: $($_.Exception.Message)"
    }

    # 3. THE MARKER GOES LAST, once both trees are otherwise empty (spec 3.6). Until here it
    #    is what lets `adopt` restore this batch if Root is lost.
    $markerPath = Get-PnStagingMarkerPath -Config $Config
    if (Test-Path -LiteralPath $markerPath) {
        Remove-Item -LiteralPath $markerPath -Force -ErrorAction Stop   # safety-allow: the batch marker, after the trees were verified empty
        Write-PnLog -Config $Config -Level 'INFO' -Event 'housekeep' -Batch $Manifest.BatchId -Message 'removed the batch marker'
    }
    if (Test-Path -LiteralPath "$markerPath.tmp") {
        Remove-Item -LiteralPath "$markerPath.tmp" -Force -ErrorAction SilentlyContinue   # safety-allow: the batch marker's atomic-write temporary
    }

    # A retired batch must not leave a progress file behind, or `watch` shows a stale bar
    # from the batch before while the next one is still assembling.
    Clear-PnProgress -Config $Config

    Set-PnManifestPhase -Config $Config -Manifest $Manifest -Phase 'done'
    Write-PnLog -Config $Config -Level 'INFO' -Event 'housekeep' -Batch $Manifest.BatchId -Message 'batch retired'
    return (New-PnPhaseResult -Success $true -Outcome 'ok' -Message 'housekeep complete' -Manifest $Manifest)
}

function Remove-PnBatchStaging {
    <#
        Deletes this batch's staged folders, album by album, each through Remove-PnAlbumFiles
        with the reason its status earns:

          shipped       input and output: 'Shipped'
          quarantined   OUTPUT FIRST, 'SuspectOutput', while its input is whole in the inbox --
                        which clears an album whose copy into failed\ could not save the output
                        (PN held a file); then input, 'Duplicate' against its failed\ entry, or
                        '-SourceHolds' for a Pull give-up, which has no entry
          ceded         input, '-SourceHolds': an uncommitted album's stack still holds it
          pending       nothing (the caller has already refused)

        DEEPEST FIRST, so an album nested in another album's folder is judged on its own
        reason before the outer folder's recursive delete could take it.

        Returns the FILES that would not go, as full paths.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Manifest
    )
    $batch = [string]$Manifest.BatchId
    $left  = New-Object System.Collections.Generic.List[string]
    $order = @(@($Manifest.Albums) | Sort-Object -Descending -Property {
        (Get-PnStageRelPath -Source (Get-PnAlbumSource -Album $_) -RelPath ([string]$_.RelPath)).Length })
    foreach ($a in $order) {
        Write-PnHeartbeat -Config $Config -Activity 'housekeep'
        $rel  = Get-PnStageRelPath -Source (Get-PnAlbumSource -Album $a) -RelPath ([string]$a.RelPath)
        $in   = [System.IO.Path]::Combine($Config.PnInputDir, $rel)
        $out  = [System.IO.Path]::Combine($Config.PnOutputDir, $rel)
        $name = [string]$a.RelPath
        $done = New-Object System.Collections.ArrayList
        switch ([string]$a.Status) {
            'shipped' {
                [void]$done.Add(@{ Path = $out; R = (Remove-PnAlbumFiles -Config $Config -Reason 'Shipped' -Path $out -Album $a -Batch $batch -Name $name) })
                [void]$done.Add(@{ Path = $in;  R = (Remove-PnAlbumFiles -Config $Config -Reason 'Shipped' -Path $in  -Album $a -Batch $batch -Name $name) })
            }
            'quarantined' {
                $entryIn = [System.IO.Path]::Combine([System.IO.Path]::Combine([System.IO.Path]::Combine($Config.FailedDir, $batch), $rel), 'input')
                # The failed\ input is the kept copy when the inbox one is short (retry -Batch).
                [void]$done.Add(@{ Path = $out; R = (Remove-PnAlbumFiles -Config $Config -Reason 'SuspectOutput' -Path $out -Album $a -KeptPath $entryIn -Batch $batch -Name $name) })
                if (Test-Path -LiteralPath $entryIn) {
                    [void]$done.Add(@{ Path = $in; R = (Remove-PnAlbumFiles -Config $Config -Reason 'Duplicate' -Path $in -KeptPath $entryIn -Album $a -Batch $batch -Name $name) })
                }
                else {
                    [void]$done.Add(@{ Path = $in; R = (Remove-PnAlbumFiles -Config $Config -Reason 'Duplicate' -SourceHolds -Path $in -Album $a -Batch $batch -Name $name) })
                }
            }
            'ceded' {
                [void]$done.Add(@{ Path = $in; R = (Remove-PnAlbumFiles -Config $Config -Reason 'Duplicate' -SourceHolds -Path $in -Album $a -Batch $batch -Name $name) })
            }
            default { }
        }
        foreach ($d in $done) {
            if ($d.R.Removed) { continue }
            $files = @(Get-ChildItem -LiteralPath $d.Path -File -Recurse -Force -ErrorAction SilentlyContinue | ForEach-Object { $_.FullName })
            if ($files.Count -eq 0) { $files = @($d.Path) }
            foreach ($f in $files) { $left.Add([string]$f) }
        }
    }
    return ,$left.ToArray()
}

function Remove-PnEmptyStagingDirs {
    <# Every EMPTY folder under both staging trees, deepest first. Never the roots. #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    foreach ($root in @([string]$Config.PnInputDir, [string]$Config.PnOutputDir)) {
        if (-not [System.IO.Directory]::Exists($root)) { continue }
        $dirs = @(Get-ChildItem -LiteralPath $root -Directory -Recurse -Force -ErrorAction SilentlyContinue |
                  Sort-Object -Descending -Property { $_.FullName.Length })
        foreach ($d in $dirs) {
            try { [System.IO.Directory]::Delete($d.FullName, $false) } catch { }   # safety-allow: empty folders only; a non-recursive delete refuses one that is not
        }
    }
}

function Get-PnStagingLeftover {
    <# Everything still under both staging trees apart from the batch marker: files, or folders when no file is left. #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    $marker = [System.IO.Path]::GetFullPath((Get-PnStagingMarkerPath -Config $Config))
    # And its atomic-write temporary, which a watcher killed mid-save leaves behind: it is the
    # pipeline's own file, not something no album owns.
    $markerTmp = "$marker.tmp"
    $out = New-Object System.Collections.Generic.List[string]
    foreach ($root in @([string]$Config.PnInputDir, [string]$Config.PnOutputDir)) {
        if (-not [System.IO.Directory]::Exists($root)) { continue }
        $all = @(Get-ChildItem -LiteralPath $root -Force -Recurse -ErrorAction SilentlyContinue |
                 Where-Object { -not $_.FullName.Equals($marker, [StringComparison]::OrdinalIgnoreCase) -and
                                -not $_.FullName.Equals($markerTmp, [StringComparison]::OrdinalIgnoreCase) })
        $files = @($all | Where-Object { -not $_.PSIsContainer })
        if ($files.Count -eq 0) { $files = $all }
        foreach ($f in $files) { $out.Add([string]$f.FullName) }
    }
    return ,$out.ToArray()
}

function Move-PnAlbumToFailed {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Manifest,
        [Parameter(Mandatory)][string]$RelPath,
        [Parameter(Mandatory)][string]$Reason,
        # Which stack the album came from. Optional, because a manifest written before
        # the field existed has none -- and that world had exactly one source.
        [Parameter()][AllowEmptyString()][string]$Source,
        # A QUARANTINE THAT RETRYING CANNOT FIX. Condemned on the spot: no attempt is
        # counted, the retry source never offers it, and the next condemned sweep takes it.
        #
        # Today exactly one call site sets it -- the MAX_PATH guard in Stage. The mastered
        # path length does not change between runs, so a retry is guaranteed to fail
        # identically: the same shape as the "an exception re-journals it for ever" trap
        # already on record for Soularr. Every other call site stays non-permanent, because
        # "expected N, found M", PN holding a file open, a missing output and a transfer
        # giving up are all plausibly transient.
        [switch]$Permanent
    )

    # SOURCE-SCOPED throughout, including the quarantine directory itself. Two stacks
    # delivering `Artist/Album` quarantine to one path otherwise, and the second copy's
    # input overwrites the first's -- destroying the only surviving copy of an album
    # Pull has already deleted from its stack, in the function whose entire job is to
    # save it.
    $stageRel = Get-PnStageRelPath -Source $Source -RelPath $RelPath

    # BOTH halves. The album is already gone from /completed, so saving only the
    # outputs would let Housekeep destroy the last copy of the source.
    $base   = [System.IO.Path]::Combine([System.IO.Path]::Combine($Config.FailedDir, $Manifest.BatchId), $stageRel)
    $inDst  = [System.IO.Path]::Combine($base, 'input')
    $outDst = [System.IO.Path]::Combine($base, 'output')
    $inSrc  = [System.IO.Path]::Combine($Config.PnInputDir, $stageRel)
    $outSrc = [System.IO.Path]::Combine($Config.PnOutputDir, $stageRel)

    # THE DISK BRAKE, before anything is copied (2.53.0). 10-07 copied a whole batch into
    # failed\ on C: until the disk filled. Throws a safety stop: nothing copied, nothing charged.
    $need = [long](Get-PnDirectorySize -Path $inSrc) + [long](Get-PnDirectorySize -Path $outSrc)
    Assert-PnBrakeRoom -Config $Config -Bytes $need -Path $Config.FailedDir -What "quarantining $RelPath"

    New-Item -ItemType Directory -Path $inDst  -Force | Out-Null
    New-Item -ItemType Directory -Path $outDst -Force | Out-Null

    if (Test-Path -LiteralPath $inSrc) {
        Copy-PnDirectoryFile -SourcePath $inSrc -DestinationPath $inDst
    }
    # The output half is BEST EFFORT, and the asymmetry is deliberate.
    #
    # One reason an album gets quarantined is that Platinum Notes still has an output file
    # OPEN -- and that file cannot be copied, so the copy throws and takes the whole
    # quarantine with it, leaving the album neither shipped nor saved nor recorded. The
    # input half above is the one recovery actually needs: `retry -Album` restores from
    # it, and for an album PN did not finish, a fresh run is what you want anyway.
    #
    # Never silent about it, though. A failure here means the mastered audio is still
    # sitting in PnOutputDir where Housekeep will eventually delete it, and the operator
    # should hear that rather than discover it.
    if (Test-Path -LiteralPath $outSrc) {
        $savedOutputs = $false
        try {
            Copy-PnDirectoryFile -SourcePath $outSrc -DestinationPath $outDst
            $savedOutputs = $true
        }
        catch {
            Write-PnLog -Config $Config -Level 'ERROR' -Event 'quarantine' -Batch $Manifest.BatchId `
                -Album $RelPath -Message ("could not save the mastered output alongside the input " +
                    "(the input half IS saved, so retry -Album still works): $($_.Exception.Message)")
        }
        # Remove the partial outputs so Ship cannot pick them up -- but only the ones that
        # were actually saved. Deleting what could not be copied would destroy it.
        if ($savedOutputs) {
            # A DUPLICATE of the copy just saved (2.53.0). One that will not delete stays: the
            # album is quarantined, so Ship skips it, and Housekeep clears it as suspect output.
            #
            # ONE THE COPY NO LONGER MATCHES STAYS TOO, and is not a safety stop. An album is
            # quarantined here precisely because Platinum Notes may still be WRITING an output
            # (Collect's still-open case): it shares read, so the copy lands, the file grows,
            # and the duplicate check then -- rightly -- refuses. Thrown, that refusal aborted
            # this quarantine after both halves were copied but before its counter, verdict
            # and status, and stopped the pipeline as "a bug". Leaving the output deletes
            # nothing, which is the check's whole point.
            $keepWhy = Get-PnAlbumDeleteRefusal -Config $Config -Reason 'Duplicate' -Path $outSrc -KeptPath $outDst
            if ($keepWhy) {
                Write-PnLog -Config $Config -Level 'WARN' -Event 'quarantine' -Batch $Manifest.BatchId -Album $RelPath -Message (
                    "left the mastered output in $outSrc ($keepWhy); the album is quarantined, so nothing ships it, " +
                    "and Housekeep clears it as suspect output")
            }
            else {
                $null = Remove-PnAlbumFiles -Config $Config -Reason 'Duplicate' -Path $outSrc -KeptPath $outDst `
                            -Batch $Manifest.BatchId -Name $RelPath
            }
        }
    }

    # The album's SIZE, taken from the manifest, so the counter is keyed to this release
    # exactly as the pull counter is. Two different releases arrive under one Artist\Album
    # and the loser's counter must not cap the winner. See Get-PnAlbumRelease.
    $srcName = $Source
    if ([string]::IsNullOrWhiteSpace($srcName)) { $srcName = 'default' }
    $mAlb = @(@($Manifest.Albums) | Where-Object {
                  [string]$_.RelPath -eq $RelPath -and (Get-PnAlbumSource -Album $_) -eq $srcName })[0]
    $qTracks = 0
    $qBytes  = [long]0
    if ($null -ne $mAlb) { $qTracks = [int]$mAlb.TrackCount; $qBytes = [long]$mAlb.Bytes }

    # A PLAIN BOOL, not the switch. $Permanent is a [switch]; assigning to one replaces the
    # SwitchParameter with a bool and works, but silently changes a variable's type
    # mid-function, which is the shape of trap this codebase keeps paying for. The repeat-
    # reason promotion below sets this instead, and the verdict is written from it.
    $isPermanent = [bool]$Permanent

    $attempts = 0
    if (-not $isPermanent) {
        $qKey     = Get-PnQuarantineAttemptKey -RelPath $RelPath
        $qRelease = Get-PnAlbumRelease -TrackCount $qTracks -Bytes $qBytes

        # AN ALBUM THAT CAME FROM THE RETRY SOURCE HAS BEEN QUARANTINED BEFORE -- that is
        # what the retry source IS. Residue from before this feature carries no counter, so
        # without this line its second quarantine records as its first, and it gets one more
        # pass than MaxQuarantineAttempts promises. The same statement Get-PnQuarantineAttempt
        # makes when it reads an uncounted entry as 1, made at the moment of writing.
        if ($srcName -eq $script:PnRetrySource -and
            (Get-PnAttempt -Config $Config -Key $qKey -Phase 'quarantine' -Release $qRelease) -lt 1) {
            Add-PnAttempt -Config $Config -Key $qKey -Phase 'quarantine' -Release $qRelease | Out-Null
        }
        # READ THE PREVIOUS REASON FIRST. Add-PnAttempt overwrites it, so the line before
        # is the only moment both exist. Passing both to Test-PnAttemptReasonRepeated makes
        # the promotion a pure function of its inputs -- it used to read a module-script
        # flag that Add-PnAttempt set as a side effect, which meant a deleting decision
        # depended on these two calls staying adjacent, enforced by nothing but a comment.
        $prevReason = Get-PnAttemptReason -Config $Config -Key $qKey -Release $qRelease
        $attempts   = Add-PnAttempt -Config $Config -Key $qKey -Phase 'quarantine' -Release $qRelease -Reason $Reason

        # AN IDENTICAL REASON TWICE IS EVIDENCE, and acting on it is the general form of the
        # MAX_PATH rule two hundred lines above: "retrying it could only fail identically".
        #
        # ONLY WHEN THERE IS A PASS LEFT TO SAVE, and the arithmetic matters. At the default
        # MaxQuarantineAttempts = 2 the second quarantine ALREADY condemns the album, and
        # the pass this rule exists to prevent was spent before that quarantine was written
        # -- so promoting here would save nothing and would only relabel the operator's
        # "2 quarantine(s) against a budget of 2" as a permanence they cannot act on.
        # (CondemnedSweep.Tests.ps1's end-to-end case is what caught that.) The guard below
        # keeps this silent under the default and useful under a larger budget.
        #
        # WHAT ACTUALLY SAVES THE FIRST WASTED PASS IS COLLECT READING PN'S OWN ERROR LOG
        # (Private/PnErrors.ps1), which marks the album permanent at the FIRST quarantine
        # because PN named the file. This rule is the backstop for the classes that log
        # names nothing about, and for deployments running a budget of three or more.
        $qMax = Get-PnMaxQuarantineAttempts -Config $Config
        if ((Test-PnAttemptReasonRepeated -Previous $prevReason -Current $Reason) -and $attempts -lt $qMax) {
            $isPermanent = $true
            Write-PnLog -Config $Config -Level 'WARN' -Event 'quarantine' -Batch $Manifest.BatchId `
                -Album $RelPath -Message (
                    "failed for the same reason twice, so retrying cannot help: marked permanent after " +
                    "$attempts of $qMax quarantine(s), saving $($qMax - $attempts) further Platinum Notes " +
                    "pass(es). Reason: $Reason")
        }
    }

    # SELF-DESCRIBING, because manifests retire and both the retry source and the sweep
    # have to work from this directory alone. The count is mirrored here for a human
    # reading it; the attempt table is authoritative and this mirror is never read back
    # as truth.
    Write-PnQuarantineVerdict -Config $Config -Path $base -Verdict ([PSCustomObject]@{
        RelPath        = $RelPath
        Source         = $srcName
        BatchId        = [string]$Manifest.BatchId
        Reason         = $Reason
        Permanent      = $isPermanent
        Attempts       = $attempts
        QuarantinedUtc = (Get-Date).ToUniversalTime().ToString('o')
    })

    Set-PnAlbumStatus -Config $Config -Manifest $Manifest -RelPath $RelPath `
                      -Source $Source -Status 'quarantined'
    Add-PnPendingAlert -Config $Config -Message "Quarantined $RelPath - $Reason"
    Write-PnLog -Config $Config -Level 'ERROR' -Event 'quarantine' -Batch $Manifest.BatchId `
        -Album $RelPath -Message $Reason
}
