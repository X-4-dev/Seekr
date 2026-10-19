<#
    What Assemble and Pull do with claims. The mechanism is in Claims.ps1 and the two seam
    files; this is the policy -- when to reconcile, reap, claim, refill, commit, cede, fail.
    Design: docs/superpowers/specs/2026-09-13-pn-parallel-pipeline-claims-design.md
#>

function Test-PnTransferClaims {
    [CmdletBinding()]
    param([AllowNull()][object]$Transfer)
    return ($null -ne $Transfer -and $null -ne $Transfer.PSObject.Methods['SupportsClaims'])
}

function Get-PnClaimSlotPath {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config, [Parameter(Mandatory)][string]$BatchId)
    return [System.IO.Path]::Combine([string]$Config.StateDir, "claim-slot-$BatchId")
}

function Read-PnNextClaimIndex {
    <#
        The next slot number for a batch. A slot number is NEVER reused within a batch
        (spec 5.1): a claim whose verdict was lost may still sit in its slot, and reusing the
        number would collide with it. So the high-water mark is persisted BEFORE each claim
        command, and the manifest's own slots are taken into account as well.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$BatchId,
        [AllowEmptyCollection()][object[]]$Albums = @()
    )
    $next = 1
    $p = Get-PnClaimSlotPath -Config $Config -BatchId $BatchId
    if (Test-Path -LiteralPath $p) {
        $v = 0
        if ([int]::TryParse(([IO.File]::ReadAllText($p)).Trim(), [ref]$v) -and $v -gt $next) { $next = $v }
    }
    foreach ($a in @($Albums)) {
        $i = Get-PnClaimSlotIndex -Slot ([string]$a.ClaimSlot)
        if (($i + 1) -gt $next) { $next = $i + 1 }
    }
    return $next
}

function Save-PnNextClaimIndex {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config, [Parameter(Mandatory)][string]$BatchId, [Parameter(Mandatory)][int]$Next)
    Write-PnFileAtomic -Path (Get-PnClaimSlotPath -Config $Config -BatchId $BatchId) -Content ([string]$Next)
}

function Get-PnClaimCap {
    param([hashtable]$Config)
    $cap = [int]$Config['MaxAlbumDisambiguation']
    if ($cap -lt 1) { $cap = 20 }
    return $cap
}

# THE REFUSAL BACKOFF (operator decisions 2026-09-14). MODULE STATE, so it lives exactly as
# long as the watcher process: a stop and restart forgets every refusal and tries each stack
# again, and one refused again is excluded again.
#   PnClaimRefusals  source name -> { Reason; Failures; Minutes; NextCheck; GaveUp; Outage }
$script:PnClaimRefusals = @{}
# Minutes until the re-check after the 1st, 2nd, ... refusal in a row. After the last one
# fails too, the stack is not re-checked again this run.
$script:PnClaimRecheckMinutes = @(1, 2, 5, 10, 15, 30)

function Register-PnClaimRefusal {
    <#
        A CHECK refused this stack: count the refusal and schedule the next check. Returns the
        entry. Only a VERDICT comes here -- an outage is not one (see Invoke-PnClaimMaintenance)
        -- and a copied claim never does: re-checking that means making a real claim that could
        copy again, so it stays off for the run through PnClaimUnsafe instead.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][object]$Context,
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][string]$Reason
    )
    $when = Get-Date
    if ($Context.PSObject.Properties['Now']) { $when = [datetime]$Context.Now }
    $failures = 1
    if ($script:PnClaimRefusals.ContainsKey($Name)) { $failures = [int]$script:PnClaimRefusals[$Name].Failures + 1 }
    $steps   = @($script:PnClaimRecheckMinutes)
    $gaveUp  = ($failures -gt $steps.Count)
    $minutes = 0
    # GaveUp ALONE ends the re-checks. NextCheck stays the time of this last check rather than a
    # far-future sentinel: with [datetime]::MaxValue here the GaveUp test in Invoke-PnClaimMaintenance
    # was redundant, and a mutation deleting it changed nothing any test could see.
    $next    = $when
    if (-not $gaveUp) {
        $minutes = [int]$steps[$failures - 1]
        $next    = $when.AddMinutes($minutes)
    }
    $entry = [PSCustomObject]@{
        Reason = $Reason; Failures = $failures; Minutes = $minutes; NextCheck = $next; GaveUp = $gaveUp; Outage = $false }
    $script:PnClaimRefusals[$Name] = $entry
    if ($Context.PSObject.Properties['Checked']) { $Context.Checked[$Name] = $entry }
    return $entry
}

function Invoke-PnClaimMaintenance {
    <#
        Assemble step 1-2 (spec 5.4). Runs only with no active batch, so:
          - every claim THIS pipeline holds is orphaned and goes back;
          - other pipelines' claims idle >= ClaimReleaseMinutes are released (safe at any
            moment because ownership is decided at commit -- spec I4/I5);
          - owner markers of pipelines gone for 7x that are expired;
          - .pn-failed entries past retention are deleted.
        Returns what Assemble needs to claim and to judge drained-ness.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$TransferSet,
        [string[]]$RetiredSources = @(),
        # The Assemble's clock: the refusal backoff is measured on it.
        [datetime]$Now = (Get-Date)
    )
    # Refused: every stack this box takes nothing from this Assemble, which selection excludes.
    # Checked: the ones a CHECK refused this time (name -> entry) -- the only ones logged, so a
    # stack still backing off is refused silently.
    # RefusedClass: name -> 'outage' for a refusal whose REASON TEXT varies (a raw exception
    # message); the alert signature uses the class so a changing message is not a changed set.
    # Others: source -> OTHER pipelines' live claims there, after the reap (Pipeline, Batch,
    # Slots). Only for saying so: an idle box whose stacks are all claimed by another box
    # otherwise logs "nothing to assemble", identical to empty stacks (2026-09-17).
    $ctx = [PSCustomObject]@{ Identity = $null; Capable = @{}; Refused = @{}; Held = @{}; Checked = @{}; Now = $Now; RefusedClass = @{}; Others = @{} }
    $cap        = Get-PnClaimCap -Config $Config
    $releaseMin = [int]$Config['ClaimReleaseMinutes']
    $retention  = [int]$Config['StackFailedRetentionDays']

    # No batch is active, so no slot high-water mark is live either.
    if (-not [string]::IsNullOrWhiteSpace([string]$Config['StateDir']) -and (Test-Path -LiteralPath $Config.StateDir)) {
        Get-ChildItem -LiteralPath $Config.StateDir -Filter 'claim-slot-*' -File -ErrorAction SilentlyContinue |
            Remove-Item -Force -ErrorAction SilentlyContinue   # safety-allow: claim bookkeeping
    }

    foreach ($name in @($TransferSet.SourceNames())) {
        if ($name -eq $script:PnRetrySource) { continue }
        if ($RetiredSources -contains $name) { continue }
        $t = $null
        try { $t = $TransferSet.Source($name) } catch { continue }
        if (-not (Test-PnTransferClaims -Transfer $t)) { continue }

        if ($script:PnClaimUnsafe.ContainsKey([string]$name)) {
            $ctx.Refused[$name] = 'a claim on this source copied instead of renaming, so claiming is off until the watcher restarts'
            $ctx.Held[$name] = $true
            continue
        }
        # BACKING OFF: refused by an earlier check whose re-check is not due yet, or whose
        # re-checks ran out this run. Not probed, not selected, still held, not logged again.
        $prior = $null
        if ($script:PnClaimRefusals.ContainsKey([string]$name)) { $prior = $script:PnClaimRefusals[[string]$name] }
        if ($null -ne $prior -and ($prior.GaveUp -or $Now -lt $prior.NextCheck)) {
            $ctx.Refused[$name] = $prior.Reason
            $ctx.Held[$name] = $true
            continue
        }
        # A RE-CHECK MUST ASK AGAIN. The WinSCP seam caches a negative capability verdict for
        # the life of the transfer, so without this every re-check would read the old 'no'.
        if ($null -ne $prior -and $t.PSObject.Properties['ClaimCapable']) { $t.ClaimCapable = $null }

        $supported = $false
        try { $supported = [bool]$t.SupportsClaims() } catch { $supported = $false }
        if (-not $supported) {
            # AN OUTAGE IS NOT A VERDICT. SupportsClaims answers false WITHOUT caching when the
            # probe got no reply. Counting that toward the give-up would shut a healthy stack out
            # for the rest of the run after an hour-long network blip, so an outage is refused
            # for this Assemble only and asked again at the next.
            $verdict = (-not $t.PSObject.Properties['ClaimCapable']) -or ($null -ne $t.ClaimCapable)
            if ($verdict) {
                $ctx.Refused[$name] = 'cannot claim: the source has no remote shell with GNU mv -T, stat -c, touch -c, find -mmin, date -d and du -sb'
                $null = Register-PnClaimRefusal -Context $ctx -Name $name -Reason $ctx.Refused[$name]
            }
            else {
                $ctx.Refused[$name] = 'cannot claim: the claim capability probe got no answer'
                # WHAT it hit, when the seam knows: a refused key and a refused shell need
                # different fixes. The class below keeps the varying text off the alert signature.
                $fault = ''
                if ($t.PSObject.Properties['ClaimProbeFault']) { $fault = [string]$t.ClaimProbeFault }
                if ($fault) { $ctx.Refused[$name] += " ($fault)" }
                $ctx.RefusedClass[$name] = 'outage'
                $ctx.Checked[$name] = [PSCustomObject]@{
                    Reason = $ctx.Refused[$name]; Failures = 0; Minutes = 0; NextCheck = $Now; GaveUp = $false; Outage = $true }
            }
            $ctx.Held[$name] = $true
            continue
        }
        if ($null -eq $ctx.Identity) { $ctx.Identity = Get-PnPipelineIdentity -Config $Config }
        $id = $ctx.Identity

        try {
            $own = $t.ReconcileOwn($id.Name, $id.Token, $cap)
            if ($own.Status -eq 'owner') {
                $ctx.Refused[$name] = ("pipeline name collision: '$($id.Name)' on this stack is owned by another machine " +
                                       "($($own.Detail)), not this one. Give each box its own PipelineName and computer name. " +
                                       "A marker left by an older build of THIS box (random tokens, before 2026-09-14) never " +
                                       "matches again: remove it with rmdir .pn-claim/$($id.Name)/.owner-* on this stack.")
                $ctx.Held[$name] = $true
                $null = Register-PnClaimRefusal -Context $ctx -Name $name -Reason $ctx.Refused[$name]
                continue
            }
            if ($own.Status -eq 'no-root') { continue }   # selection reports the unreachable root
            # ONLY 'ok' CONFIRMS. A session that drops mid-command comes back as an empty reply
            # (Invoke-PnRemoteTextSafe), which parses as 'error'. Read as capable, it cleared a
            # refusal's backoff and alerted "works again" on a stack that had not answered.
            # Thrown, it is the outage the catch below already handles.
            if ($own.Status -ne 'ok') {
                throw "reconciling this pipeline's own claims answered '$($own.Status)' $($own.Detail)".TrimEnd()
            }
            $ctx.Capable[$name] = $true
            if ($null -ne $prior) {
                [void]$script:PnClaimRefusals.Remove([string]$name)
                Write-PnLog -Config $Config -Level 'INFO' -Event 'assemble' -Message (
                    "claiming on '$name' works again after $($prior.Failures) refusal(s); it is gathered from again")
                Add-PnPendingAlert -Config $Config -Message (
                    "Claiming on '$name' works again after $($prior.Failures) refusal(s); its albums are gathered again.")
            }

            $back = @($own.Released | Where-Object { $_.Verdict -eq 'RELEASED' })
            if ($back.Count -gt 0) {
                Write-PnLog -Config $Config -Level 'WARN' -Event 'assemble' -Message (
                    "released $($back.Count) orphaned claim(s) on '$name' from batch(es) " +
                    ((@($own.Batches) -join ', ')) + ' -- a watcher stopped between claiming and finishing Pull')
            }
            foreach ($x in @($own.Released | Where-Object { $_.Verdict -eq 'STUCK' -or $_.Verdict -eq 'NOREL' })) {
                Write-PnLog -Config $Config -Level 'ERROR' -Event 'assemble' -Message (
                    "orphaned claim $($x.Key) on '$name' could not go back to its original path ($($x.Verdict) $($x.Extra))")
            }
            if (@($own.Left).Count -gt 0) {
                Write-PnLog -Config $Config -Level 'ERROR' -Event 'assemble' -Message (
                    "$(@($own.Left).Count) committed album(s) on '$name' still hold files that will not delete: " + ((@($own.Left) -join ', ')))
                Add-PnPendingAlert -Config $Config -Message (
                    "Committed albums on '$name' still hold files that will not delete: " + ((@($own.Left) | Select-Object -First 3) -join ', '))
            }

            $list = $t.ListClaims()
            $reaped = $false
            if ($releaseMin -gt 0 -and $list.Status -eq 'ok') {
                foreach ($b in @($list.Batches)) {
                    if ($b.Pipeline -eq $id.Name) { continue }
                    $idleMin = [math]::Floor(($list.Now - $b.Mtime) / 60)
                    if ($idleMin -lt $releaseMin) { continue }
                    $r = $t.ReapBatch($b.Pipeline, $b.Batch, $releaseMin, $releaseMin * 7, $cap, $false)
                    if ($r.Status -ne 'ok') { continue }
                    $reaped = $true
                    $n = @($r.Released | Where-Object { $_.Verdict -eq 'RELEASED' }).Count
                    if ($n -gt 0 -or $r.FreedBytes -gt 0) {
                        $gb = [math]::Round($r.FreedBytes / 1GB, 2)
                        Write-PnLog -Config $Config -Level 'WARN' -Event 'assemble' -Message (
                            "released $n claim(s) and freed ${gb}GB of committed content on '$name' from pipeline " +
                            "'$($b.Pipeline)' (batch $($b.Batch)), idle $idleMin min")
                        $akey = "$($b.Pipeline)|$($b.Batch)"
                        if (-not $script:PnReapAlerted.ContainsKey($akey)) {
                            $script:PnReapAlerted[$akey] = $true
                            Add-PnPendingAlert -Config $Config -Message (
                                "Pipeline '$($b.Pipeline)' went quiet for $idleMin min holding claims on '$name'; " +
                                "$n album(s) were returned to the stack. If that box is not coming back, nothing else is needed.")
                        }
                    }
                    foreach ($x in @($r.Released | Where-Object { $_.Verdict -eq 'STUCK' -or $_.Verdict -eq 'NOREL' })) {
                        Write-PnLog -Config $Config -Level 'WARN' -Event 'assemble' -Message (
                            "reaped claim $($x.Key) of '$($b.Pipeline)' on '$name': $($x.Verdict) $($x.Extra)")
                    }
                }
                foreach ($o in @($list.Owners)) {
                    if ($o.Pipeline -eq $id.Name -or $o.Batches -gt 0) { continue }
                    if ((($list.Now - $o.Mtime) / 60) -lt ($releaseMin * 7)) { continue }
                    if ($t.ExpireOwner($o.Pipeline, $releaseMin * 7, $false)) {
                        Write-PnLog -Config $Config -Level 'INFO' -Event 'assemble' -Message (
                            "expired the owner marker of pipeline '$($o.Pipeline)' on '$name'; nothing of it has been seen for $($releaseMin * 7) min")
                    }
                }
            }
            if ($reaped) { $list = $t.ListClaims() }
            # A listing that did not answer is not an empty one: conservative, like the catch below.
            if ($list.Status -ne 'ok') { $ctx.Held[$name] = $true }
            else {
                $ctx.Held[$name] = (@($list.Batches | Where-Object { $_.Slots -gt 0 -or $_.Committed }).Count -gt 0)
                # SLOTS, not committed content: a slot is an album still waiting for that
                # pipeline's Pull, which is what this box cannot have. Read after the reap, so
                # a quiet pipeline's released claims are not reported as held.
                $ctx.Others[$name] = @(@($list.Batches) | Where-Object { $_.Pipeline -ne $id.Name -and $_.Slots -gt 0 } |
                    ForEach-Object { [PSCustomObject]@{ Pipeline = [string]$_.Pipeline; Batch = [string]$_.Batch; Slots = [int]$_.Slots } })
            }

            if ($retention -gt 0) {
                $e = $t.ExpireFailed($retention)
                foreach ($x in @($e.Expired)) {
                    Write-PnLog -Config $Config -Level 'WARN' -Event 'assemble' -Message (
                        "deleted $($x.Count) album(s) from '$name' .pn-failed/$($x.Date) after $retention day(s), " +
                        "$([math]::Round($x.Bytes / 1GB, 2))GB: " + ((@($x.RelPaths) | Select-Object -First 5) -join ', '))
                }
            }
        }
        catch {
            $fault = $_.Exception.Message
            Write-PnLog -Config $Config -Level 'WARN' -Event 'assemble' -Message "claim maintenance failed on '$name': $fault"
            # Conservative: a host we could not inspect is not concluded empty.
            $ctx.Held[$name] = $true
            # UNCONFIRMED IS NOT GATHERABLE (2026-09-14). A fault before the owner check finished
            # left this stack neither capable nor refused, and Invoke-PnAssembleClaims keeps an
            # unconfirmed source's albums UNCLAIMED -- the path for the retry source and
            # transfers without claims. Pull usually claims them late, but a claim route that is
            # also down at Pull let them be pulled with no claim at all. Refused as an outage:
            # this Assemble only, never backed off, never given up.
            if (-not $ctx.Capable.ContainsKey($name)) {
                $ctx.Refused[$name] = "claim maintenance failed: $fault"
                $ctx.RefusedClass[$name] = 'outage'
                $ctx.Checked[$name] = [PSCustomObject]@{
                    Reason = $ctx.Refused[$name]; Failures = 0; Minutes = 0; NextCheck = $Now; GaveUp = $false; Outage = $true }
            }
        }
    }
    return $ctx
}

function Get-PnOtherClaimSummary {
    <#
        Other pipelines' live claims, for the idle line: who holds how many albums, where.

        Text: "'WIN-21GIN19L4E0' holds 170 album(s) on 'downloader2', 219 on 'downloader3'",
        several pipelines joined with '; '. Key: the pipeline names only, sorted -- stable while
        their Pull drains the counts, so a change of WHO holds them is a change of reason.
        (The watcher still logs a claimed idle on every check; see Start-PnPipeline.)
        Both are '' when no other pipeline holds anything.
    #>
    [CmdletBinding()]
    param([AllowNull()][object]$Context)

    $empty = [PSCustomObject]@{ Text = ''; Key = '' }
    if ($null -eq $Context -or -not $Context.PSObject.Properties['Others'] -or $null -eq $Context.Others) { return $empty }

    $rows = @(foreach ($src in @($Context.Others.Keys | Sort-Object)) {
        foreach ($b in @($Context.Others[$src])) {
            [PSCustomObject]@{ Pipeline = [string]$b.Pipeline; Source = [string]$src; Slots = [int]$b.Slots }
        }
    })
    if ($rows.Count -eq 0) { return $empty }

    $parts = foreach ($p in @($rows | Group-Object Pipeline | Sort-Object Name)) {
        $where = @($p.Group | Group-Object Source | Sort-Object Name | ForEach-Object {
            [PSCustomObject]@{ Source = $_.Name; Slots = [int](($_.Group | Measure-Object Slots -Sum).Sum) } })
        $first = $where[0]
        $rest  = @($where | Select-Object -Skip 1 | ForEach-Object { "$($_.Slots) on '$($_.Source)'" })
        "'$($p.Name)' holds $($first.Slots) album(s) on '$($first.Source)'" + $(if ($rest.Count) { ', ' + ($rest -join ', ') } else { '' })
    }
    return [PSCustomObject]@{
        Text = (@($parts) -join '; ')
        Key  = ((@($rows | ForEach-Object { $_.Pipeline } | Sort-Object -Unique)) -join ',')
    }
}

function Get-PnClaimOrder {
    # Deepest RelPath first, so an in-batch child leaves a flat parent before the parent's
    # NESTED check runs (spec 5.4 step 5).
    [CmdletBinding()]
    param([AllowEmptyCollection()][object[]]$Albums = @())
    return @(@($Albums) | Sort-Object -Property @{
                Expression = { @(([string]$_.RelPath) -split '[\\/]' | Where-Object { $_ -ne '' }).Count }; Descending = $true },
            @{ Expression = { [string]$_.RelPath }; Descending = $false })
}

function New-PnUnitFromAlbums {
    param([Parameter(Mandatory)][object]$Unit, [Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Albums)
    return [PSCustomObject]@{
        Name        = $Unit.Name
        Albums      = @($Albums)
        TrackCount  = [int](@($Albums) | Measure-Object -Property TrackCount -Sum).Sum
        Bytes       = [long](@($Albums) | Measure-Object -Property Bytes -Sum).Sum
        OldestWrite = $Unit.OldestWrite
    }
}

function Invoke-PnAssembleClaims {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$TransferSet,
        [Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Units,
        [Parameter(Mandatory)][string]$BatchId,
        [Parameter(Mandatory)][object]$Context,
        [int]$NextSlot = 1
    )
    $keep = @{}
    $lost = 0; $nested = 0; $refused = 0

    $bySource = @{}
    foreach ($u in @($Units)) {
        foreach ($a in @($u.Albums)) {
            $src = Get-PnAlbumSource -Album $a
            if (-not $bySource.ContainsKey($src)) { $bySource[$src] = New-Object System.Collections.ArrayList }
            [void]$bySource[$src].Add($a)
        }
    }

    foreach ($src in @($bySource.Keys | Sort-Object)) {
        $albums = @($bySource[$src])
        if ($Context.Refused.ContainsKey($src)) { $refused += $albums.Count; continue }
        if (-not $Context.Capable.ContainsKey($src)) {
            # UNCONFIRMED IS NOT UNCLAIMED. A source that SUPPORTS claims but was not confirmed
            # capable this Assemble -- by whatever route it got here -- gives nothing: keeping its
            # albums would let Pull take them with no claim. Maintenance refuses such stacks
            # already; this makes the unclaimed path impossible rather than merely unreached.
            $claimable = $false
            if ($src -ne $script:PnRetrySource) {
                try { $claimable = [bool](Test-PnTransferClaims -Transfer $TransferSet.Source($src)) } catch { $claimable = $false }
            }
            if ($claimable) {
                $refused += $albums.Count
                if (-not $Context.Refused.ContainsKey($src)) {
                    $Context.Refused[$src] = 'claiming on this stack was not confirmed this Assemble'
                    if ($Context.PSObject.Properties['RefusedClass']) { $Context.RefusedClass[$src] = 'outage' }
                    if ($Context.PSObject.Properties['Checked']) {
                        $Context.Checked[$src] = [PSCustomObject]@{
                            Reason = $Context.Refused[$src]; Failures = 0; Minutes = 0; NextCheck = (Get-Date); GaveUp = $false; Outage = $true }
                    }
                }
                continue
            }
            # The retry source and any transfer that does not claim: unchanged behaviour.
            foreach ($a in $albums) { $keep[(Get-PnAlbumIdentity -Source $src -RelPath $a.RelPath)] = $true }
            continue
        }

        $t = $TransferSet.Source($src)
        # Per source for the log line below; $lost and $nested are the totals the caller reads.
        $srcLost = 0; $srcNested = 0
        $items = New-Object System.Collections.ArrayList
        foreach ($a in @(Get-PnClaimOrder -Albums $albums)) {
            [void]$items.Add([PSCustomObject]@{ Slot = (Format-PnClaimSlot -Index $NextSlot); RelPath = [string]$a.RelPath; Album = $a })
            $NextSlot++
        }
        # Written BEFORE the command runs, so a verdict lost in transit can never lead to a
        # slot number being handed out twice.
        Save-PnNextClaimIndex -Config $Config -BatchId $BatchId -Next $NextSlot

        $r = $t.ClaimAlbums($Context.Identity.Name, $Context.Identity.Token, $BatchId,
                            @($items | ForEach-Object { [PSCustomObject]@{ Slot = $_.Slot; RelPath = $_.RelPath } }))
        if ($r.Status -eq 'owner') {
            $Context.Refused[$src] = ("pipeline name collision: '$($Context.Identity.Name)' is owned by another machine " +
                                      "($($r.Detail)) on this stack. Give each box its own PipelineName and computer name.")
            $null = Register-PnClaimRefusal -Context $Context -Name $src -Reason $Context.Refused[$src]
        }
        elseif ($r.Status -ne 'ok') {
            Write-PnLog -Config $Config -Level 'ERROR' -Event 'assemble' -Message "claiming on '$src' failed: $($r.Status) $($r.Detail)"
        }

        foreach ($it in @($items)) {
            $v = [string]$r.Verdicts[$it.Slot]
            if ($v -eq 'WON' -or $v -eq 'COPIED') {
                Add-PnManifestProperty -Manifest $it.Album -Name 'ClaimSlot' -Value $it.Slot
                Add-PnManifestProperty -Manifest $it.Album -Name 'ClaimRelPath' -Value (Get-PnClaimRelPath -Name $Context.Identity.Name -BatchId $BatchId -Slot $it.Slot)
                $keep[(Get-PnAlbumIdentity -Source $src -RelPath $it.Album.RelPath)] = $true
                if ($v -eq 'COPIED') {
                    $script:PnClaimUnsafe[[string]$src] = $true
                    Write-PnLog -Config $Config -Level 'ERROR' -Event 'assemble' -Album $it.RelPath -Message (
                        "the claim on '$src' COPIED instead of renaming (the inode changed), so claims there are not exclusive; claiming on '$src' is off until the watcher restarts")
                    Add-PnPendingAlert -Config $Config -Message "Claiming on '$src' copied instead of renaming; claiming there is off until the watcher restarts. Check for a mount under its completed path."
                }
            }
            elseif ($v -eq 'LOST') { $lost++; $srcLost++ }
            elseif ($v -eq 'NESTED') { $nested++; $srcNested++ }
            elseif ($v -eq 'XDEV') {
                Write-PnLog -Config $Config -Level 'ERROR' -Event 'assemble' -Album $it.RelPath -Message "not claimed: it is on a different filesystem from '$src''s completed root"
            }
            else {
                Write-PnLog -Config $Config -Level 'WARN' -Event 'assemble' -Album $it.RelPath -Message "not claimed on '$src': $v"
            }
        }
        $won = @($items | Where-Object { $keep.ContainsKey((Get-PnAlbumIdentity -Source $src -RelPath $_.RelPath)) }).Count
        Write-PnLog -Config $Config -Level 'INFO' -Event 'assemble' -Message (
            "claimed $won of $($items.Count) album(s) on '$src' ($srcLost lost to another pipeline, $srcNested nested)")
    }

    $out = New-Object System.Collections.ArrayList
    foreach ($u in @($Units)) {
        $kept = @(@($u.Albums) | Where-Object { $keep.ContainsKey((Get-PnAlbumIdentity -Source (Get-PnAlbumSource -Album $_) -RelPath $_.RelPath)) })
        if ($kept.Count -eq 0) { continue }
        [void]$out.Add((New-PnUnitFromAlbums -Unit $u -Albums $kept))
    }
    return [PSCustomObject]@{ Units = @($out); Lost = $lost; Nested = $nested; Refused = $refused; NextSlot = $NextSlot }
}

function Invoke-PnAssembleRefill {
    <#
        Spec 5.4 step 7: at most ONE more round. The trim measures the UNION of what round
        one won and what round two selected -- trimming round two alone would claim albums
        this box's disk cannot hold, and they would sit claimed on the stack.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$TransferSet,
        [Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Won,
        [Parameter(Mandatory)][string]$BatchId,
        [Parameter(Mandatory)][object]$Context,
        [Parameter(Mandatory)][int]$NextSlot,
        [string[]]$RetiredSources = @(),
        [int]$FirstLost = 0,
        # Assemble's own callback: logs every 30s and beats the heartbeat. Without it a
        # refill that walked two storageboxes ran 19 silent minutes (2026-09-30).
        [scriptblock]$OnProgress
    )
    $wonTracks = [int](@($Won) | Measure-Object -Property TrackCount -Sum).Sum
    $wonBytes  = [long](@($Won) | Measure-Object -Property Bytes -Sum).Sum
    if ($wonTracks -ge [int]$Config.BatchTargetTracks -or $wonBytes -ge ([long]$Config.BatchMaxGB * 1GB)) {
        return @($Won)
    }

    # The retry source and unclaimed sources are listed again; never take one album twice.
    # Excluded BEFORE selection too: TracksSoFar already counts them, and a re-listed retry
    # unit sorts first, so leaving it in spends or blocks the whole refill budget.
    $taken = @{}
    foreach ($u in @($Won)) {
        foreach ($a in @($u.Albums)) { $taken[(Get-PnAlbumIdentity -Source (Get-PnAlbumSource -Album $a) -RelPath $a.RelPath)] = $true }
    }

    $again = Get-PnBatchSelection -Config $Config -TransferSet $TransferSet -RetiredSources $RetiredSources `
                                  -ClaimHeld $Context.Held -TracksSoFar $wonTracks -BytesSoFar $wonBytes `
                                  -ClaimRefused @($Context.Refused.Keys) -ExcludeAlbums $taken `
                                  -OnProgress $OnProgress
    $more = New-Object System.Collections.ArrayList
    foreach ($u in @($again.Units)) {
        $fresh = @(@($u.Albums) | Where-Object { -not $taken.ContainsKey((Get-PnAlbumIdentity -Source (Get-PnAlbumSource -Album $_) -RelPath $_.RelPath)) })
        if ($fresh.Count -gt 0) { [void]$more.Add((New-PnUnitFromAlbums -Unit $u -Albums $fresh)) }
    }

    $moreArr = @($more)
    while ($moreArr.Count -gt 0) {
        $union = $wonBytes + [long]($moreArr | Measure-Object -Property Bytes -Sum).Sum
        if (Test-PnDiskHeadroom -Config $Config -Bytes $union) { break }
        if ($moreArr.Count -eq 1) { $moreArr = @(); break }
        $moreArr = @($moreArr[0..($moreArr.Count - 2)])
    }

    $second = Invoke-PnAssembleClaims -Config $Config -TransferSet $TransferSet -Units $moreArr `
                                      -BatchId $BatchId -Context $Context -NextSlot $NextSlot
    $gained = [int](@($second.Units) | ForEach-Object { @($_.Albums).Count } | Measure-Object -Sum).Sum
    Write-PnLog -Config $Config -Level 'WARN' -Event 'assemble' -Message (
        "another pipeline claimed $FirstLost album(s) first; a refill round claimed $gained more " +
        "($($second.Lost) lost again). Frequent refills mean the boxes assemble in the same moments.")
    return @(@($Won) + @($second.Units))
}

function Remove-PnUnusedClaimBatch {
    <#
        An Assemble that ends with NOTHING claimed still created this batch's claim directory
        on each stack it tried: the claim command makes it before its first rename. No
        manifest will name this batch, so no Pull cleanup ever reaches it, and it would sit
        there until this pipeline's next Assemble reconciled it. Nothing in it is this
        pipeline's -- the batch won nothing, so any slot found there is a claim whose reply
        was lost -- which is what makes a cleanup that keeps nothing safe HERE, and only here.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config, [Parameter(Mandatory)][object]$TransferSet,
        [Parameter(Mandatory)][string]$BatchId, [Parameter(Mandatory)][object]$Context
    )
    if ($null -eq $Context.Identity) { return }
    foreach ($src in @($Context.Capable.Keys | Sort-Object)) {
        try {
            $t = $TransferSet.Source($src)
            $null = $t.CleanClaimBatch($Context.Identity.Name, $BatchId, [string[]]@(), [string[]]@(), (Get-PnClaimCap -Config $Config))
        }
        catch {
            Write-PnLog -Config $Config -Level 'WARN' -Event 'assemble' -Message (
                "could not remove the unused claim directory of batch $BatchId on '$src' (the next Assemble retries): $($_.Exception.Message)")
        }
    }
}

function Write-PnClaimRefusals {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config, [Parameter(Mandatory)][object]$Context)
    $keys = @($Context.Refused.Keys | Sort-Object)
    # LOGGED WHEN A CHECK REFUSED IT, not on every Assemble it spends backing off: a refused
    # stack is excluded while the pipeline carries on, so a line per batch would be noise, and
    # the set-change alert below already covers a refusal that persists.
    $checked = @{}
    if ($Context.PSObject.Properties['Checked'] -and $null -ne $Context.Checked) { $checked = $Context.Checked }
    foreach ($k in @($checked.Keys | Sort-Object)) {
        $e = $checked[$k]
        $next = "next check in $($e.Minutes) min"
        if ($e.Outage) { $next = 'it did not answer, so it is asked again at the next Assemble' }
        elseif ($e.GaveUp) { $next = 'not checked again until the watcher restarts' }
        Write-PnLog -Config $Config -Level 'ERROR' -Event 'assemble' -Message (
            "source '$k' was NOT gathered from: $($e.Reason); $next")
        if ($e.GaveUp) {
            Add-PnPendingAlert -Config $Config -Message (
                "Stopped re-checking claims on '$k' after $($e.Failures) refusal(s) in a row; its albums are not gathered " +
                "until the watcher restarts. Last reason: $($e.Reason)")
        }
    }
    # By CLASS where one is recorded, not by reason text: a fault's reason is the raw exception
    # message, and a timeout that reports its elapsed milliseconds changed the signature -- and
    # paged -- on every Assemble. The alert itself still quotes each reason in full.
    $classes = @{}
    if ($Context.PSObject.Properties['RefusedClass'] -and $null -ne $Context.RefusedClass) { $classes = $Context.RefusedClass }
    $sig = (@($keys | ForEach-Object {
        $cls = [string]$Context.Refused[$_]
        if ($classes.ContainsKey($_)) { $cls = [string]$classes[$_] }
        "$_=$cls" }) -join '|')
    if ($sig -ne $script:PnLastClaimRefused) {
        $script:PnLastClaimRefused = $sig
        if ($keys.Count -gt 0) {
            Add-PnPendingAlert -Config $Config -Message (
                "Claiming refused on $($keys.Count) source(s), so their albums are not gathered: " +
                ((@($keys | ForEach-Object { "$_ ($($Context.Refused[$_]))" })) -join '; '))
        }
    }
}

# --- Pull ------------------------------------------------------------------------------

function Split-PnPullChunk {
    <#
        Largest albums first -- the pool's own big-first rule, so each chunk's tail is its
        smallest albums -- cut into consecutive chunks of about ChunkBytes. An album larger
        than a chunk is a chunk on its own. `return ,$out`: see Split-PnBatch.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Albums,
        [Parameter(Mandatory)][long]$ChunkBytes
    )
    $out = New-Object System.Collections.ArrayList
    if (@($Albums).Count -eq 0) { return ,$out }
    $ordered = @(@($Albums) | Sort-Object -Property @{ Expression = { [long]$_.Bytes }; Descending = $true })
    $cur = New-Object System.Collections.ArrayList
    $curBytes = [long]0
    foreach ($a in $ordered) {
        if ($cur.Count -gt 0 -and ($curBytes + [long]$a.Bytes) -gt $ChunkBytes) {
            [void]$out.Add(@($cur))
            $cur = New-Object System.Collections.ArrayList
            $curBytes = [long]0
        }
        [void]$cur.Add($a)
        $curBytes += [long]$a.Bytes
    }
    if ($cur.Count -gt 0) { [void]$out.Add(@($cur)) }
    return ,$out
}

function Get-PnClaimingTransfer {
    [CmdletBinding()]
    param([Parameter(Mandatory)][object]$TransferSet, [Parameter(Mandatory)][AllowEmptyString()][string]$Source, [Parameter(Mandatory)][hashtable]$Cache)
    if ($Cache.ContainsKey($Source)) { return $Cache[$Source] }
    $t = $null
    if ($Source -ne $script:PnRetrySource) {
        try {
            $cand = $TransferSet.Source($Source)
            if ((Test-PnTransferClaims -Transfer $cand) -and $cand.SupportsClaims()) { $t = $cand }
        }
        catch { $t = $null }
    }
    $Cache[$Source] = $t
    return $t
}

function Test-PnStagedCopyIsAlbum {
    <#
        True when this pending album's complete staged copy IS the album: it was never claimed
        and its source does not claim (the retry source, a stack without claims), so a
        verified pull deleted it at the source. Such an album waits on nothing -- Stage takes
        it -- and ceding it would discard the only copy.

        A CLAIMED album is never one, even while its claim route is down (the seam then reads
        as not claiming): its copy is provisional until the commit, as at Pull's resume.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config, [Parameter(Mandatory)][object]$TransferSet,
        [Parameter(Mandatory)][object]$Album, [Parameter(Mandatory)][hashtable]$Cache
    )
    if ($Album.ClaimRelPath -or $Album.ClaimSlot) { return $false }
    $src = [string](Get-PnAlbumSource -Album $Album)
    if ($null -ne (Get-PnClaimingTransfer -TransferSet $TransferSet -Source $src -Cache $Cache)) { return $false }
    return (Test-PnLocalCopyComplete -LocalDir (Get-PnSourceStagePath -InputDir $Config.PnInputDir -Source $src -RelPath $Album.RelPath) `
                                     -TrackCount ([int]$Album.TrackCount))
}

function Get-PnSeamFaultText {
    # A seam method's throw arrives wrapped ('Exception calling "ReleaseAlbums" with "4"
    # argument(s): ...'), once per ScriptMethod hop; the operator needs the cause.
    [CmdletBinding()]
    param([Parameter(Mandatory)][System.Management.Automation.ErrorRecord]$ErrorRecord)
    # By TEXT as well as type, as SupportsClaims peels them (Transfer.ps1): a hop through a
    # function arrives as a RuntimeException carrying the same 'Exception calling' text.
    $ex = $ErrorRecord.Exception
    while ($null -ne $ex.InnerException -and ($ex -is [System.Management.Automation.MethodInvocationException] -or
                                              $ex.Message -like 'Exception calling "*')) { $ex = $ex.InnerException }
    return [string]$ex.Message
}

function Set-PnAlbumCeded {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config, [Parameter(Mandatory)][object]$Manifest,
        [Parameter(Mandatory)][object]$Album, [Parameter(Mandatory)][string]$Reason,
        # 'cede' for an outage cede (spec B/H): logged as a decision with its consequence.
        [ValidateSet('pull', 'cede')][string]$Event = 'pull', [string]$Next = ''
    )
    $src = Get-PnAlbumSource -Album $Album
    $local = Get-PnSourceStagePath -InputDir $Config.PnInputDir -Source $src -RelPath $Album.RelPath
    # A PARTIAL COPY whose stack still holds the album: it was never committed (2.53.0).
    $null = Remove-PnAlbumFiles -Config $Config -Reason 'Duplicate' -SourceHolds -Path $local -Album $Album `
                -Batch $Manifest.BatchId -Name ([string]$Album.RelPath)
    Set-PnAlbumStatus -Config $Config -Manifest $Manifest -RelPath $Album.RelPath -Source $src -Status 'ceded'
    if ($Event -eq 'cede') {
        Write-PnDecision -Config $Config -Level 'WARN' -Event 'cede' -Batch $Manifest.BatchId -Album $Album.RelPath `
            -What 'ceded out of this batch; any local copy was discarded' -Cause $Reason `
            -Next $(if ($Next) { $Next } else { 'another pipeline, or a later batch, takes it' })
    }
    else {
        Write-PnLog -Config $Config -Level 'WARN' -Event 'pull' -Batch $Manifest.BatchId -Album $Album.RelPath `
            -Message "ceded: $Reason; any local copy was discarded"
    }
}

function Invoke-PnEnsureClaimed {
    <#
        Spec 5.7 "ensure claimed", one rule for three cases: a manifest from before claims,
        a batch revived after its claims were released, and a slot removed by hand.

        RETURNS the albums it could NOT resolve, each with why and a Kind (spec A): route = no
        claim route; unknown = no answer; album = an explicit answer about that album. Pull
        decides which of them are counted: an explicit answer always, silence only from a
        source that still answers its claim touch, a route never. A claim that keeps failing
        on a live source is still BOUNDED by MaxTransientAttempts; one on a dead source is
        bounded by SourceDownCedeMinutes. Returning a bare transient message instead --
        counted nowhere -- is exactly the unbounded hold that locked the process phase on
        2026-09-06.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config, [Parameter(Mandatory)][object]$TransferSet,
        [Parameter(Mandatory)][object]$Manifest, [Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Albums,
        [Parameter(Mandatory)][hashtable]$Cache
    )
    $unresolved = New-Object System.Collections.ArrayList
    $identity = $null
    $live = @(@($Albums) | Where-Object { $_.Status -eq 'pending' -and -not $_.Committed })
    foreach ($grp in @($live | Group-Object -Property { Get-PnAlbumSource -Album $_ })) {
        $src = [string]$grp.Name
        # $groupAlbums, NOT $albums: that would be the $Albums parameter (PowerShell
        # variable names are case-insensitive).
        $groupAlbums = @($grp.Group)
        # A SOURCE NO LONGER IN THE CONFIG is skipped, not failed (design 10.3): its albums stay
        # pending and the rest of the batch proceeds, exactly as Pull's transfer step says. Read
        # as an unreachable claim route, every one was counted as a failed pull, held the phase
        # transient and was quarantined as "unpullable" within MaxTransientAttempts.
        $inConfig = $true
        try { $null = $TransferSet.Source($src) } catch { $inConfig = $false }
        if (-not $inConfig) { continue }
        $t = Get-PnClaimingTransfer -TransferSet $TransferSet -Source $src -Cache $Cache
        if ($null -eq $t) {
            # A CLAIMED album always waits for its route. An UNCLAIMED one waits too when the
            # probe got NO ANSWER, as opposed to a verdict that the source cannot claim (the
            # WinSCP seam caches a verdict in ClaimCapable; an outage leaves it $null -- the
            # rule Assemble uses, Get-PnClaimContext). Left out of this list, it went down the
            # pre-claims path: pulled from CompletedPath and deleted there, claim-free, past any
            # pipeline that claimed it meanwhile -- and a pull that then found it gone was
            # charged to it, the source having no claim route to prove it down.
            $probeOutage = $false
            if ($src -ne $script:PnRetrySource) {
                try {
                    $cand = $TransferSet.Source($src)
                    $probeOutage = ((Test-PnTransferClaims -Transfer $cand) -and $null -ne $cand.PSObject.Properties['ClaimCapable'] -and
                                    $null -eq $cand.ClaimCapable)
                }
                catch { $probeOutage = $false }
            }
            foreach ($ca in @($groupAlbums | Where-Object { $_.ClaimRelPath -or $probeOutage })) {
                $routeWhy = $(if ($ca.ClaimRelPath) { "source '$src' holds this album's claim but cannot be reached through its claim route" }
                              else { "source '$src' cannot be reached through its claim route to claim this album" })
                [void]$unresolved.Add([PSCustomObject]@{ Album = $ca; Why = $routeWhy; Kind = 'route' })
            }
            continue
        }
        if ($null -eq $identity) { $identity = Get-PnPipelineIdentity -Config $Config }

        # ONE PROBE KEY PER ALBUM. SlotStates answers BY SLOT, and every album with no slot once
        # probed as 'a0000': they shared one answer, so each read the state of the LAST of them.
        # 'u' never names a real slot, so a placeholder can only read ORIGIN or NONE.
        $probeSlots = @(for ($pi = 0; $pi -lt $groupAlbums.Count; $pi++) {
            $ps = [string]$groupAlbums[$pi].ClaimSlot
            if (-not $ps) { $ps = ('u{0:D4}' -f ($pi + 1)) }
            $ps })
        $probe = @(for ($pi = 0; $pi -lt $groupAlbums.Count; $pi++) {
            [PSCustomObject]@{ Slot = $probeSlots[$pi]; RelPath = [string]$groupAlbums[$pi].RelPath } })
        # A THROW IS SILENCE (spec A), never a fault of the phase. The WinSCP seam caches a
        # passed capability probe, so on a box that dies mid-batch Get-PnClaimingTransfer still
        # hands back its transfer and the session open inside SlotStates throws. Uncaught, that
        # ended Pull before step 5 could ask the claim touch and record the outage -- so a dead
        # box was never ceded. Every album here reads 'unknown'; step 5 judges the source.
        $states = $null
        try { $states = $t.SlotStates($identity.Name, $Manifest.BatchId, $probe) }
        catch {
            $threw = Get-PnSeamFaultText -ErrorRecord $_
            foreach ($a in $groupAlbums) {
                [void]$unresolved.Add([PSCustomObject]@{ Album = $a; Why = "could not read its claim state on '$src' (the claim command threw: $threw)"; Kind = 'unknown' })
            }
            continue
        }

        $toClaim = New-Object System.Collections.ArrayList
        for ($pi = 0; $pi -lt $groupAlbums.Count; $pi++) {
            $a  = $groupAlbums[$pi]
            $st = [string]$states[$probeSlots[$pi]]
            if ($a.ClaimSlot -and $st -eq 'SLOT') { continue }
            if ($a.ClaimSlot -and $st -eq 'TOMB') { Add-PnManifestProperty -Manifest $a -Name 'Committed' -Value $true; continue }
            if ($st -eq 'ORIGIN') { [void]$toClaim.Add($a); continue }
            if ($st -eq 'NONE' -and -not $a.ClaimSlot) {
                # A BATCH FROM BEFORE CLAIMS, ALREADY PULLED (spec 9: an in-flight legacy batch is
                # adopted). The old Pull deleted the source as soon as a copy verified, so an album
                # with a complete local copy and nothing on the stack is this pipeline's and its
                # copy is the ONLY one. Ceding it discarded that copy and lost the album.
                # TRACKS, not files, and nothing still in transfer: a cover and a .filepart made a
                # broken copy count as complete, and it was adopted as the album.
                $legacyLocal = Get-PnSourceStagePath -InputDir $Config.PnInputDir -Source $src -RelPath $a.RelPath
                if (Test-PnLocalCopyComplete -LocalDir $legacyLocal -TrackCount ([int]$a.TrackCount)) {
                    Add-PnManifestProperty -Manifest $a -Name 'Committed' -Value $true
                    Write-PnLog -Config $Config -Level 'INFO' -Event 'pull' -Batch $Manifest.BatchId -Album $a.RelPath -Message (
                        "adopted: a run from before claims already pulled it and deleted it from '$src'; its local copy is kept")
                    continue
                }
            }
            if ($st -eq 'NONE') {
                Set-PnAlbumCeded -Config $Config -Manifest $Manifest -Album $a -Reason 'it is neither on its stack nor in this pipeline''s claim'
                continue
            }
            [void]$unresolved.Add([PSCustomObject]@{ Album = $a; Why = "could not read its claim state on '$src' ($st)"; Kind = 'unknown' })
        }

        if ($toClaim.Count -gt 0) {
            $next = Read-PnNextClaimIndex -Config $Config -BatchId $Manifest.BatchId -Albums @($Manifest.Albums)
            $items = New-Object System.Collections.ArrayList
            foreach ($a in $toClaim) {
                [void]$items.Add([PSCustomObject]@{ Slot = (Format-PnClaimSlot -Index $next); RelPath = [string]$a.RelPath; Album = $a })
                $next++
            }
            Save-PnNextClaimIndex -Config $Config -BatchId $Manifest.BatchId -Next $next
            # A throw is silence, as for SlotStates above: no verdict, so each album reads
            # 'unknown'. The slots stay spent -- a slot number is never reused in a batch.
            $r = $null
            try {
                $r = $t.ClaimAlbums($identity.Name, $identity.Token, $Manifest.BatchId,
                                    @($items | ForEach-Object { [PSCustomObject]@{ Slot = $_.Slot; RelPath = $_.RelPath } }))
            }
            catch { $r = [PSCustomObject]@{ Status = 'threw'; Detail = (Get-PnSeamFaultText -ErrorRecord $_); Verdicts = @{} } }
            # A non-ok status leaves every verdict UNKNOWN, which the loop below counts per album.
            foreach ($it in $items) {
                $v = [string]$r.Verdicts[$it.Slot]
                if ($v -eq 'WON' -or $v -eq 'COPIED') {
                    Add-PnManifestProperty -Manifest $it.Album -Name 'ClaimSlot' -Value $it.Slot
                    Add-PnManifestProperty -Manifest $it.Album -Name 'ClaimRelPath' -Value (Get-PnClaimRelPath -Name $identity.Name -BatchId $Manifest.BatchId -Slot $it.Slot)
                }
                elseif ($v -eq 'LOST') {
                    Set-PnAlbumCeded -Config $Config -Manifest $Manifest -Album $it.Album -Reason 'another pipeline claimed it first'
                }
                else {
                    # An explicit FAILED/XDEV/NESTED is about this album; UNKNOWN or no verdict is silence.
                    [void]$unresolved.Add([PSCustomObject]@{
                        Album = $it.Album; Why = "claiming it on '$src' answered $v ($($r.Status) $($r.Detail))".TrimEnd()
                        Kind = $(if ([string]::IsNullOrEmpty($v) -or $v -eq 'UNKNOWN') { 'unknown' } else { 'album' }) })
                }
            }
        }
    }
    Save-PnManifest -Config $Config -Manifest $Manifest
    return @($unresolved)
}

function Invoke-PnCommitChunk {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config, [Parameter(Mandatory)][object]$TransferSet,
        [Parameter(Mandatory)][object]$Manifest, [Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Albums,
        [Parameter(Mandatory)][hashtable]$Cache
    )
    $out = @{}
    if (@($Albums).Count -eq 0) { return $out }
    $identity = Get-PnPipelineIdentity -Config $Config
    foreach ($grp in @(@($Albums) | Group-Object -Property { Get-PnAlbumSource -Album $_ })) {
        $src = [string]$grp.Name
        $t = Get-PnClaimingTransfer -TransferSet $TransferSet -Source $src -Cache $Cache
        $r = $null
        if ($null -ne $t) {
            # A throw leaves every verdict UNKNOWN (silence, spec A) instead of ending Pull with
            # this chunk's bookkeeping undone; see the note at SlotStates in Invoke-PnEnsureClaimed.
            # A commit that landed before the throw reads TOMB at the next ensure-claimed.
            try { $r = $t.CommitAlbums($identity.Name, $Manifest.BatchId, [string[]]@($grp.Group | ForEach-Object { [string]$_.ClaimSlot })) }
            catch {
                $r = $null
                Write-PnLog -Config $Config -Level 'WARN' -Event 'pull' -Batch $Manifest.BatchId -Message (
                    "the commit on '$src' threw, so none of its $(@($grp.Group).Count) album(s) has a verdict: $(Get-PnSeamFaultText -ErrorRecord $_)")
            }
        }
        $done = 0
        foreach ($a in @($grp.Group)) {
            $v = 'UNKNOWN'
            if ($null -ne $r -and $r.Verdicts.ContainsKey([string]$a.ClaimSlot)) { $v = [string]$r.Verdicts[[string]$a.ClaimSlot] }
            $out[(Get-PnAlbumIdentity -Source $src -RelPath $a.RelPath)] = $v
            if ($v -eq 'COMMITTED' -or $v -eq 'COMMITTED_LEFT' -or $v -eq 'ALREADY') {
                Add-PnManifestProperty -Manifest $a -Name 'Committed' -Value $true
                $done++
            }
            if ($v -eq 'COMMITTED_LEFT') { Add-PnManifestProperty -Manifest $a -Name 'CommitLeft' -Value $true }
        }
        Write-PnLog -Config $Config -Level 'INFO' -Event 'pull' -Batch $Manifest.BatchId -Message (
            "committed $done of $(@($grp.Group).Count) album(s) on '$src'; their space on the stack is free")
        # WHAT THE SEAM SAID, when it did not commit everything. The per-album line below
        # this reports the VERDICT ('answered FAILED'), which names the outcome and not the
        # cause; a seam that knows the cause has nowhere else to put it. Gated on an actual
        # shortfall so a clean chunk stays one line.
        if ($null -ne $r -and $done -lt @($grp.Group).Count -and -not [string]::IsNullOrWhiteSpace([string]$r.Detail)) {
            Write-PnLog -Config $Config -Level 'WARN' -Event 'pull' -Batch $Manifest.BatchId -Message (
                "the commit on '$src' reported: $([string]$r.Detail)")
        }
    }
    Save-PnManifest -Config $Config -Manifest $Manifest
    return $out
}

function Invoke-PnPullDelete {
    <#
        The pre-2.30.0 delete, moved out of Invoke-PnPullPhase verbatim in behaviour: for
        sources that do not claim (the retry source, test fakes). One session per source,
        one batch call with a one-at-a-time fallback, and a verdict that is never assumed.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config, [Parameter(Mandatory)][object]$TransferSet,
        [Parameter(Mandatory)][object]$Manifest, [Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Albums
    )
    $removed = @{}
    $delStart = Get-Date
    $delCount = 0
    $delOk    = 0
    foreach ($grp in @(@($Albums) | Group-Object -Property { Get-PnAlbumSource -Album $_ })) {
        $srcName  = [string]$grp.Name
        $toDelete = @(@($grp.Group) | ForEach-Object { [string]$_.RelPath })
        if ($toDelete.Count -eq 0) { continue }
        $t = $null
        try { $t = $TransferSet.Source($srcName) }
        catch {
            Write-PnLog -Config $Config -Level 'WARN' -Event 'pull' -Batch $Manifest.BatchId `
                -Message "cannot delete from source '$srcName': it is not in the config"
            continue
        }
        $delCount += $toDelete.Count
        $t.BeginSourceScan()
        try {
            $r = @{}
            try { $r = $t.RemoveRemoteAlbums([string[]]$toDelete) }
            catch {
                if (Test-PnSafetyError -ErrorRecord $_) { throw }
                Write-PnLog -Config $Config -Level 'WARN' -Event 'pull' -Batch $Manifest.BatchId `
                    -Message "batch delete failed on '$srcName', falling back to one at a time: $($_.Exception.Message)"
                $r = @{}
                foreach ($k in $toDelete) {
                    try { $r[$k] = $t.RemoveRemoteAlbum($k) } catch { if (Test-PnSafetyError -ErrorRecord $_) { throw }; $r[$k] = $false }
                }
            }
            foreach ($k in @($r.Keys)) {
                $removed[(Get-PnAlbumIdentity -Source $srcName -RelPath $k)] = [bool]$r[$k]
                if ($r[$k]) { $delOk++ }
            }
        }
        finally { $t.EndSourceScan() }
    }
    if ($delCount -gt 0) {
        $delSecs = [math]::Max(((Get-Date) - $delStart).TotalSeconds, 0.001)
        Write-PnLog -Config $Config -Level 'INFO' -Event 'pull' -Batch $Manifest.BatchId `
            -Message ("deleted $delOk of $delCount source album(s) in " + "$([math]::Round($delSecs,1))s")
    }
    return $removed
}

function Invoke-PnPullFailure {
    <#
        Counts one ALBUM-LEVEL pull failure (spec A: Pull only calls this for those) and,
        when the batch's budget is spent, gives the album up. Returns '' when the album was
        retired from this batch, or the transient message.

        A GIVE-UP (spec C, D, 2026-09-30). The claim is released or moved THERE AND THEN --
        it used to sit in this pipeline's slot until Pull's cleanup, kept fresh by the claim
        touch so no other pipeline could reap it. Give-up k within PullCoolOffHours goes back
        to the stack and cools off ladder[k] hours; the give-up after the last step moves it
        to .pn-failed. The old "evidence" rule (another album from this source committed) is
        gone: route failures are never counted now, which is stronger evidence than it gave.

        A source with no claim route of its own (the retry source) cannot move the album:
        every give-up is a cool-off where it is, the last step repeating, and the counter is
        what keeps it out of selection meanwhile.

        THE COUNTER IS CLEARED ONLY ON THE PATH THAT MOVED THE ALBUM. The .pn-failed move
        takes it out of the source listing, so there the counter guards nothing and would
        only strand. Everywhere else the album is still on its stack, and the counter's
        GiveUps and NotBefore are what keep it on the ladder: clearing it would hand an
        album that fails every time a fresh ladder, for ever. Invoke-PnStaleAttemptSweep
        (State.ps1) is what stops a kept counter living for ever.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config, [Parameter(Mandatory)][object]$TransferSet,
        [Parameter(Mandatory)][object]$Manifest, [Parameter(Mandatory)][object]$Album,
        [Parameter(Mandatory)][hashtable]$Cache, [string]$Why = 'pull failed',
        # Spec A: 'album' (an explicit answer about it) or 'unknown' (silence from a source
        # that still answers). Only for the log: Pull decides what reaches this function.
        [ValidateSet('album', 'unknown')][string]$Kind = 'album'
    )
    # Counted against THIS release, not the path. See Get-PnAlbumRelease.
    $rel = Get-PnAlbumRelease -TrackCount ([int]$Album.TrackCount) -Bytes ([long]$Album.Bytes)
    # And per stack. See Get-PnPullAttemptKey.
    $src     = Get-PnAlbumSource -Album $Album
    $pullKey = Get-PnPullAttemptKey -Source $src -RelPath $Album.RelPath
    $n   = Add-PnAttempt -Config $Config -Key $pullKey -Phase 'pull' -Release $rel
    $max = [int]$Config.MaxTransientAttempts
    $kindText = $(if ($Kind -eq 'album') { 'the stack answered about this album' } else { 'no answer, from a source that still answers its claim touch' })
    $spent = (Test-PnAttemptExceeded -Config $Config -Key $pullKey -Phase 'pull' -Release $rel)
    # The source is NAMED, quoted: `trace -Source` finds a source's lines by "'<source>'".
    Write-PnDecision -Config $Config -Level 'WARN' -Event 'attempt' -Batch $Manifest.BatchId -Album $Album.RelPath `
        -What "pull attempt $n of $max from '$src' failed and is counted against this album" `
        -Cause "$Why ($kindText)" `
        -Next $(if ($spent) { 'this batch gives up on it now' } else { 'retried in the next Pull pass' })
    if (-not $spent) {
        return "pull failed: $($Album.RelPath)"
    }

    $t       = Get-PnClaimingTransfer -TransferSet $TransferSet -Source $src -Cache $Cache
    $canMove = ($null -ne $t -and [bool]$Album.ClaimSlot)
    $g       = Set-PnPullGiveUp -Config $Config -Key $pullKey -Release $rel
    $steps   = @(Get-PnPullCoolOffLadder -Config $Config).Count
    $until   = $g.NotBeforeUtc.ToLocalTime().ToString('yyyy-MM-dd HH:mm')

    $local = Get-PnSourceStagePath -InputDir $Config.PnInputDir -Source $src -RelPath $Album.RelPath
    # A PARTIAL COPY whose stack still holds the album: it was never committed (2.53.0).
    $null = Remove-PnAlbumFiles -Config $Config -Reason 'Duplicate' -SourceHolds -Path $local -Album $Album `
                -Batch $Manifest.BatchId -Name ([string]$Album.RelPath)

    # NOT "in this batch": the count outlives a batch that ceded the album or sat it out, and
    # a 2.50.x counter carries its old total into its first give-up here.
    $over  = $(if ($n -gt $max) { " (more than MaxTransientAttempts ${max}: a counter from before 2.51.0, or the setting was lowered)" } else { '' })
    $cause = "$n counted failure(s) since it last pulled or was given up on$over; the last: $Why"

    if ($canMove -and $g.Exhausted) {
        $identity = Get-PnPipelineIdentity -Config $Config
        $verdict = 'no answer'; $extra = ''
        try {
            $f = $t.FailAlbums($identity.Name, $Manifest.BatchId, [string[]]@([string]$Album.ClaimSlot))
            $v = $f.Verdicts[[string]$Album.ClaimSlot]
            if ($null -ne $v) { $verdict = [string]$v.Verdict; $extra = [string]$v.Extra }
        }
        catch { $verdict = "threw: $(Get-PnSeamFaultText -ErrorRecord $_)" }
        $gaveUpCause = "give-up $($g.GiveUps): it failed in $($g.GiveUps) batches, past the last cool-off ($steps step(s)); $cause"
        if ($verdict -eq 'MOVED') {
            $ret  = [int]$Config['StackFailedRetentionDays']
            $keep = $(if ($ret -gt 0) { "deleted after $ret day(s) (StackFailedRetentionDays)" } else { 'kept for examination (StackFailedRetentionDays = 0)' })
            Write-PnDecision -Config $Config -Level 'ERROR' -Event 'pn-failed' -Batch $Manifest.BatchId -Album $Album.RelPath `
                -What "moved to .pn-failed/$extra on '$src' (MOVED)" -Cause $gaveUpCause `
                -Next "it is $keep; move it back by hand to retry it"
            Add-PnPendingAlert -Config $Config -Message (
                "Album unpullable in $($g.GiveUps) batch(es), moved to .pn-failed on '$src': $($Album.RelPath). It is $keep.")
            # It left CompletedPath, so the counter guards nothing and would only strand.
            Clear-PnAttempt -Config $Config -Key $pullKey
        }
        else {
            # NOT MOVED (FAILED: the slot is still there; GONE: not in our slot any more;
            # or no answer). The counter STAYS -- Set-PnPullGiveUp already set its cool-off at
            # the last step -- because clearing it would hand an album that is still on the
            # stack a fresh ladder. The slot, if still ours, is released with the others.
            if ($verdict -ne 'GONE') { Add-PnManifestProperty -Manifest $Album -Name 'ReleasePending' -Value $true }
            Write-PnDecision -Config $Config -Level 'ERROR' -Event 'pn-failed' -Batch $Manifest.BatchId -Album $Album.RelPath `
                -What "could NOT be moved to .pn-failed on '$src' ($verdict)" -Cause $gaveUpCause `
                -Next "it cools off $($g.Hours)h (not selected on this box before $until) and is moved at its next give-up"
        }
    }
    elseif ($canMove) {
        $identity = Get-PnPipelineIdentity -Config $Config
        $released = $false
        $verdict  = 'no answer'
        try {
            $b = $t.ReleaseAlbums($identity.Name, $Manifest.BatchId, [string[]]@([string]$Album.ClaimSlot), (Get-PnClaimCap -Config $Config))
            $v = $b.Verdicts[[string]$Album.ClaimSlot]
            if ($null -ne $v) { $verdict = [string]$v.Verdict }
            $released = (@('RELEASED', 'GONE') -contains $verdict)
        }
        catch { $released = $false; $verdict = "threw: $(Get-PnSeamFaultText -ErrorRecord $_)" }
        if (-not $released) { Add-PnManifestProperty -Manifest $Album -Name 'ReleasePending' -Value $true }
        $where = $(if ($released) { "released back to '$src' ($verdict)" } else { "its release on '$src' did not land ($verdict), so it is retried every pass" })
        Write-PnDecision -Config $Config -Level 'WARN' -Event 'giveup' -Batch $Manifest.BatchId -Album $Album.RelPath `
            -What "this batch gave up on it (give-up $($g.GiveUps) of $steps before .pn-failed)" `
            -Cause $cause `
            -Next "$where; it cools off $($g.Hours)h and is not selected on this box before $until"
    }
    else {
        if ($Album.ClaimSlot) { Add-PnManifestProperty -Manifest $Album -Name 'ReleasePending' -Value $true }
        Write-PnDecision -Config $Config -Level 'WARN' -Event 'giveup' -Batch $Manifest.BatchId -Album $Album.RelPath `
            -What "this batch gave up on it (give-up $($g.GiveUps))" `
            -Cause "$cause; '$src' has no claim route to move it" `
            -Next "it stays where it is and cools off $($g.Hours)h, not selected on this box before $until"
        if ($g.Exhausted) {
            Add-PnPendingAlert -Config $Config -Message (
                "Album unpullable from '$src' in $($g.GiveUps) batch(es); it is retried every $($g.Hours)h: $($Album.RelPath)")
        }
    }
    Set-PnAlbumStatus -Config $Config -Manifest $Manifest -RelPath $Album.RelPath -Source $src -Status 'quarantined'
    return ''
}

function Invoke-PnCedeDownSource {
    <#
        Spec B. A source still down at the end of a Pull pass, first found down at least
        SourceDownCedeMinutes ago, is CEDED out of the batch: its pending, uncommitted albums
        go back for any pipeline -- uncounted, since an outage is no verdict on an album --
        and the batch stops waiting for it. Before this a dead box held the whole batch for
        as long as it stayed dead (2026-09-30: hours, while its chunks drained into
        quarantine). 0 turns this off. Returns source -> albums ceded.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config, [Parameter(Mandatory)][object]$TransferSet,
        [Parameter(Mandatory)][object]$Manifest, [Parameter(Mandatory)][hashtable]$Down,
        # Sources whose outage this pass found: their DOWN line was just written, so no
        # "still DOWN" line for them this pass.
        [AllowEmptyCollection()][string[]]$Fresh = @(),
        [datetime]$Now = (Get-Date),
        # Pull's claiming-transfer cache; a fresh one when a caller passes none.
        [hashtable]$Cache = @{}
    )
    $out = @{}
    $budget = [int]$Config['SourceDownCedeMinutes']
    foreach ($src in @($Down.Keys | Sort-Object)) {
        $since = Get-PnSourceDownSince -Manifest $Manifest -Source $src
        if ($null -eq $since) { continue }
        $mins      = ($Now.ToUniversalTime() - $since).TotalMinutes
        $sinceText = $since.ToLocalTime().ToString('HH:mm')
        if ($budget -le 0 -or $mins -lt $budget) {
            if ($Fresh -contains $src) { continue }
            # ONE line per down source per pass (spec H), not one per album: the per-album
            # lines were written as not-charged when each failure was judged.
            $nextText = $(if ($budget -le 0) { 'the batch waits for it (SourceDownCedeMinutes = 0)' }
                          else { "ceded out of this batch at $($since.AddMinutes($budget).ToLocalTime().ToString('HH:mm')) if it has not answered by then" })
            Write-PnDecision -Config $Config -Level 'WARN' -Event 'outage' -Batch $Manifest.BatchId `
                -What ("'{0}' is still DOWN after {1:n0} min{2}" -f $src, $mins, $(if ($budget -gt 0) { " of its $budget-min budget" } else { '' })) `
                -Cause "down since $sinceText; this pass: $($Down[$src])" `
                -Next $nextText
            continue
        }
        # NOT an album whose staged copy IS the album (Test-PnStagedCopyIsAlbum): its source
        # deleted the original after the pull verified, so ceding -- which discards the local
        # copy -- would lose it. It waits on nothing; Stage takes it. A source that does not
        # claim is 'down' only when its transfer throws (a full disk under the retry source),
        # so this is exactly the case where its earlier, finished pulls are sitting here.
        $gone = @(@($Manifest.Albums) | Where-Object {
            [string](Get-PnAlbumSource -Album $_) -eq $src -and $_.Status -eq 'pending' -and -not $_.Committed -and
            -not (Test-PnStagedCopyIsAlbum -Config $Config -TransferSet $TransferSet -Album $_ -Cache $Cache) })
        foreach ($a in $gone) {
            Set-PnAlbumCeded -Config $Config -Manifest $Manifest -Album $a -Event 'cede' `
                -Reason ("'{0}' has not answered for {1:n0} min (SourceDownCedeMinutes = {2})" -f $src, $mins, $budget) `
                -Next 'back on its stack for any pipeline when the claim is released; its attempts are untouched'
            # Released at Pull's cleanup or by the next pass; see Invoke-PnRetryPendingRelease.
            if ($a.ClaimSlot) { Add-PnManifestProperty -Manifest $a -Name 'ReleasePending' -Value $true }
        }
        [void](Clear-PnSourceDown -Manifest $Manifest -Source $src)
        Save-PnManifest -Config $Config -Manifest $Manifest
        Write-PnDecision -Config $Config -Level 'WARN' -Event 'cede' -Batch $Manifest.BatchId `
            -What "ceded $($gone.Count) album(s) from '$src' out of this batch" `
            -Cause ("it has not answered since {0} ({1:n0} min >= SourceDownCedeMinutes {2}); last: {3}" -f $sinceText, $mins, $budget, $Down[$src]) `
            -Next 'the batch carries on without them; their claims are released now or at the end of Pull, uncounted, so any pipeline can take them when the source answers'
        if ($gone.Count -gt 0) {
            Add-PnPendingAlert -Config $Config -Message (
                "'$src' has not answered since $sinceText; $($gone.Count) album(s) were ceded out of batch " +
                "$($Manifest.BatchId) so it could carry on. They are picked up again when '$src' answers.")
        }
        $out[$src] = $gone.Count
    }
    return $out
}

function Close-PnSourceOutage {
    <#
        A source that answers again: clears its SourceDown record and, if there was one, says
        how long it was down and what proved it is back (spec H). No record, no line.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config, [Parameter(Mandatory)][object]$Manifest,
        [Parameter(Mandatory)][string]$Source, [Parameter(Mandatory)][string]$Proof
    )
    $since = Get-PnSourceDownSince -Manifest $Manifest -Source $Source
    if (-not (Clear-PnSourceDown -Manifest $Manifest -Source $Source)) { return }
    $for = $(if ($null -ne $since) { '{0:n0} min' -f ((Get-Date).ToUniversalTime() - $since).TotalMinutes } else { 'an unknown time' })
    Write-PnDecision -Config $Config -Level 'INFO' -Event 'outage' -Batch $Manifest.BatchId `
        -What "'$Source' is UP again after $for down" -Cause $Proof `
        -Next 'its albums are pulled again from this pass on'
}

function Invoke-PnRetryPendingRelease {
    <#
        Spec C. An album given up or ceded while its claim route was down could not have its
        claim released then; it carries ReleasePending. Every Pull pass tries those first,
        so the album is back on its stack the moment the route answers, not at the end of
        Pull. RELEASED and GONE both mean the slot is empty (GONE: released already).
        Returns how many landed. If the source is still down when Pull ends, the last net is
        the next Assemble: its reconcile returns every claim this pipeline still holds from a
        finished batch, and another pipeline's reaper takes an idle one after
        ClaimReleaseMinutes.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config, [Parameter(Mandatory)][object]$TransferSet,
        [Parameter(Mandatory)][object]$Manifest
    )
    $held = @(@($Manifest.Albums) | Where-Object { $_.PSObject.Properties['ReleasePending'] -and $_.ReleasePending -and $_.ClaimSlot })
    if ($held.Count -eq 0) { return 0 }
    $identity = $null
    $landed = 0
    $changed = $false
    # A source with no claim route right now is skipped without a line: that IS its outage,
    # and the outage lines already say so once per pass.
    foreach ($grp in @($held | Group-Object -Property { Get-PnAlbumSource -Album $_ })) {
        $src = [string]$grp.Name
        $t = $null
        try {
            $cand = $TransferSet.Source($src)
            if ((Test-PnTransferClaims -Transfer $cand) -and $cand.SupportsClaims()) { $t = $cand }
        }
        catch { $t = $null }
        if ($null -eq $t) { continue }
        if ($null -eq $identity) { $identity = Get-PnPipelineIdentity -Config $Config }
        $r = $null
        $failure = ''
        try {
            $r = $t.ReleaseAlbums($identity.Name, $Manifest.BatchId,
                                  [string[]]@($grp.Group | ForEach-Object { [string]$_.ClaimSlot }), (Get-PnClaimCap -Config $Config))
        }
        catch { $failure = "the release command threw: $(Get-PnSeamFaultText -ErrorRecord $_)" }
        $verdicts = $(if ($null -ne $r -and $null -ne $r.Verdicts) { $r.Verdicts } else { @{} })
        if (-not $failure -and $null -ne $r -and [string]$r.Status -and [string]$r.Status -ne 'ok') {
            $failure = "the release command answered $($r.Status) $($r.Detail)".TrimEnd()
        }
        foreach ($a in @($grp.Group)) {
            $v = $verdicts[[string]$a.ClaimSlot]
            if ($null -ne $v -and @('RELEASED', 'GONE') -contains [string]$v.Verdict) {
                $a.ReleasePending = $false; $landed++; $changed = $true
                Write-PnDecision -Config $Config -Level 'INFO' -Event 'release' -Batch $Manifest.BatchId -Album $a.RelPath `
                    -What "its claim on '$src' is released ($($v.Verdict))" `
                    -Cause 'the release could not land when the album was given up or ceded' `
                    -Next 'it is back on its stack for any pipeline'
                continue
            }
            # ONCE PER ALBUM (spec H table), not every pass: a source down for an hour would
            # otherwise repeat this line twelve times. ReleaseWarned rides in the manifest so a
            # restart does not repeat it either.
            if ($a.PSObject.Properties['ReleaseWarned'] -and $a.ReleaseWarned) { continue }
            Add-PnManifestProperty -Manifest $a -Name 'ReleaseWarned' -Value $true; $changed = $true
            $said = $(if ($failure) { $failure } elseif ($null -ne $v) { "the stack answered $($v.Verdict)" } else { 'the release command did not confirm it' })
            Write-PnDecision -Config $Config -Level 'WARN' -Event 'release' -Batch $Manifest.BatchId -Album $a.RelPath `
                -What "its claim release on '$src' is still pending" -Cause $said `
                -Next 'tried again every Pull pass and by the cleanup at the end of Pull; the next Assemble reconciles it if Pull ends first'
        }
    }
    if ($changed) { Save-PnManifest -Config $Config -Manifest $Manifest }
    return $landed
}

function Invoke-PnPullCleanup {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config, [Parameter(Mandatory)][object]$TransferSet,
        [Parameter(Mandatory)][object]$Manifest, [Parameter(Mandatory)][hashtable]$Cache,
        # Sources the Pull pass that ends here found DOWN (name -> why). NOT ASKED: a call to a
        # stack that did not answer minutes ago cannot land, and it is not free -- MEASURED
        # 2026-09-30 on box1 (verify-midtransfer-death.ps1), a claim call to a box that
        # accepts TCP and never answers costs ~3 min, half of the ~6 min pass that cedes.
        # Its claims are the next Assemble's reconcile; ReleasePending stays set until then.
        [hashtable]$Down = @{}
    )
    $identity = $null
    foreach ($grp in @(@($Manifest.Albums) | Where-Object { $_.ClaimSlot } | Group-Object -Property { Get-PnAlbumSource -Album $_ })) {
        $src = [string]$grp.Name
        if ($Down.ContainsKey($src)) {
            $held = @($grp.Group | Where-Object { -not $_.Committed }).Count
            Write-PnDecision -Config $Config -Level 'WARN' -Event 'release' -Batch $Manifest.BatchId `
                -What "claim cleanup on '$src' skipped at the end of Pull ($held uncommitted claim(s) still held there)" `
                -Cause "it is down in this pass: $($Down[$src])" `
                -Next "the next Assemble's reconcile returns them once '$src' answers; another pipeline's reaper takes an idle one after ClaimReleaseMinutes"
            continue
        }
        # PER STACK: one stack that throws must not stop the others being cleaned.
        try {
            $t = Get-PnClaimingTransfer -TransferSet $TransferSet -Source $src -Cache $Cache
            if ($null -eq $t) { continue }
            if ($null -eq $identity) { $identity = Get-PnPipelineIdentity -Config $Config }
            $done = [string[]]@($grp.Group | Where-Object { $_.Committed } | ForEach-Object { [string]$_.ClaimSlot })
            $keep = [string[]]@($grp.Group | Where-Object { $_.Status -eq 'pending' -and -not $_.Committed } | ForEach-Object { [string]$_.ClaimSlot })
            $r = $t.CleanClaimBatch($identity.Name, $Manifest.BatchId, $done, $keep, (Get-PnClaimCap -Config $Config))
            # The cleanup released every slot it was not told to keep, which includes every
            # album still flagged ReleasePending on this stack (spec C). A slot it could not
            # return (STUCK) is the next Assemble's reconcile to finish; Pull is over.
            if ([string]$r.Status -eq 'ok') {
                foreach ($a in @($grp.Group)) {
                    if ($a.PSObject.Properties['ReleasePending'] -and $a.ReleasePending) { $a.ReleasePending = $false }
                }
            }
            if (@($r.Left).Count -gt 0) {
                Write-PnLog -Config $Config -Level 'WARN' -Event 'pull' -Batch $Manifest.BatchId -Message (
                    "$(@($r.Left).Count) committed album(s) on '$src' still hold files that would not delete; " +
                    "the next Assemble tries again: " + ((@($r.Left) -join ', ')))
            }
            $stray = @($r.Released | Where-Object { $_.Verdict -eq 'RELEASED' })
            if ($stray.Count -gt 0) {
                Write-PnLog -Config $Config -Level 'WARN' -Event 'pull' -Batch $Manifest.BatchId -Message (
                    "released $($stray.Count) claim(s) on '$src' this batch never recorded (a claim reply was lost)")
            }
        }
        catch { Write-PnLog -Config $Config -Level 'WARN' -Event 'pull' -Batch $Manifest.BatchId -Message "could not clean up this batch's claims on '$src' (the next Assemble retries): $($_.Exception.Message)" }
    }
    # The cleared ReleasePending flags, on disk.
    Save-PnManifest -Config $Config -Manifest $Manifest

    # The stacks the loop above never visits: no recorded claim of this batch is on them. The
    # second pass of Invoke-PnReleaseUnrecordedClaims -- the first ran when Pull started.
    Invoke-PnReleaseUnrecordedClaims -Config $Config -TransferSet $TransferSet -Manifest $Manifest -Down $Down
}

function Invoke-PnReleaseUnrecordedClaims {
    <#
        This batch's claim directory on a stack with NO recorded claim in the manifest holds
        nothing this pipeline owns. An Assemble round that won nothing there left the
        directory behind, and a claim whose reply was lost left an ALBUM in a slot nobody
        recorded -- hidden from every pipeline, because Invoke-PnPullCleanup visits stacks by
        their manifest albums, until this pipeline's next Assemble reconciled it.

        Pull runs this when it STARTS, so such an album is back on its stack within seconds,
        and again at its end, so a stack that could not be reached at the start is asked once
        more. The partition is exact: a stack with any recorded claim is Invoke-PnPullCleanup's,
        with the manifest's Done and Keep. Releasing THERE with nothing kept would hand this
        batch's own claims back to the stack.

        Transfers are resolved WITHOUT Get-PnClaimingTransfer's per-Pull cache, which would
        remember a failed probe from the start and skip the stack at the end.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config, [Parameter(Mandatory)][object]$TransferSet,
        [Parameter(Mandatory)][object]$Manifest,
        # Sources the Pull pass calling this found DOWN (name -> why): not asked. See
        # Invoke-PnPullCleanup's -Down.
        [hashtable]$Down = @{}
    )
    $withClaims = @{}
    foreach ($a in @(@($Manifest.Albums) | Where-Object { $_.ClaimSlot })) {
        $withClaims[[string](Get-PnAlbumSource -Album $a)] = $true
    }
    $identity = $null
    foreach ($src in @($TransferSet.SourceNames())) {
        if ($src -eq $script:PnRetrySource -or $withClaims.ContainsKey([string]$src)) { continue }
        # No line: this check finds nothing on a healthy stack, and the pass already said
        # the source is down. The next Assemble's reconcile covers what it would have found.
        if ($Down.ContainsKey([string]$src)) { continue }
        try {
            $t = $TransferSet.Source($src)
            if (-not (Test-PnTransferClaims -Transfer $t)) { continue }
            if (-not $t.SupportsClaims()) { continue }
            if ($null -eq $identity) { $identity = Get-PnPipelineIdentity -Config $Config }
            $r = $t.CleanClaimBatch($identity.Name, $Manifest.BatchId, [string[]]@(), [string[]]@(), (Get-PnClaimCap -Config $Config))
            $back = @($r.Released | Where-Object { $_.Verdict -eq 'RELEASED' })
            if ($back.Count -gt 0) {
                Write-PnLog -Config $Config -Level 'WARN' -Event 'pull' -Batch $Manifest.BatchId -Message (
                    "released $($back.Count) claim(s) on '$src' that this batch never recorded (a claim reply was lost); " +
                    "those album(s) are back on the stack for any pipeline")
            }
            foreach ($x in @($r.Released | Where-Object { $_.Verdict -eq 'STUCK' -or $_.Verdict -eq 'NOREL' })) {
                Write-PnLog -Config $Config -Level 'WARN' -Event 'pull' -Batch $Manifest.BatchId -Message (
                    "an unrecorded claim $($x.Key) on '$src' could not go back to its original path ($($x.Verdict) $($x.Extra))")
            }
        }
        catch {
            Write-PnLog -Config $Config -Level 'WARN' -Event 'pull' -Batch $Manifest.BatchId -Message (
                "could not check '$src' for claims this batch never recorded (retried at the end of Pull and by the next Assemble): $($_.Exception.Message)")
        }
    }
}

# --- operator commands ----------------------------------------------------------------

function New-PnCommandTransferSet {
    # A registry-driven config gets its sources from Seekr, exactly as the watcher's tick does.
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config, [Parameter(Mandatory)][ValidateSet('Local', 'WinScp')][string]$Kind,
          # The batch in flight, when the caller has read it already ($null: none).
          [object]$Manifest)
    if (-not [string]::IsNullOrWhiteSpace([string]$Config['SeekrUrl'])) {
        if (-not $PSBoundParameters.ContainsKey('Manifest')) { $Manifest = Get-PnActiveManifest -Config $Config }
        $fleet = Get-PnFleet -Config $Config
        # With the batch in flight, as the watcher does, so `claims` still lists that
        # batch's claims on a stack that has since switched to mode = rclone. Only the
        # ACTIVE batch's rclone stacks: `release-claims` refuses the active batch, so it
        # never acts on an rclone stack, and claims stranded there by any other batch
        # are not listed -- the stack itself reports those (rclone_offload.py).
        $Config['Sources'] = @(Get-PnWorkingSources -Fleet $fleet -Manifest $Manifest -Config $Config)
    }
    return (New-PnTransferSet -Config $Config -Kind $Kind)
}
