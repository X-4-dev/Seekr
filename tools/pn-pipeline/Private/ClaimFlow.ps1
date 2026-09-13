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
        [string[]]$RetiredSources = @()
    )
    $ctx = [PSCustomObject]@{ Identity = $null; Capable = @{}; Refused = @{}; Held = @{} }
    $cap        = Get-PnClaimCap -Config $Config
    $releaseMin = [int]$Config['ClaimReleaseMinutes']
    $retention  = [int]$Config['StackFailedRetentionDays']

    # No batch is active, so no slot high-water mark is live either.
    if (-not [string]::IsNullOrWhiteSpace([string]$Config['StateDir']) -and (Test-Path -LiteralPath $Config.StateDir)) {
        Get-ChildItem -LiteralPath $Config.StateDir -Filter 'claim-slot-*' -File -ErrorAction SilentlyContinue |
            Remove-Item -Force -ErrorAction SilentlyContinue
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
        $supported = $false
        try { $supported = [bool]$t.SupportsClaims() } catch { $supported = $false }
        if (-not $supported) {
            $ctx.Refused[$name] = 'cannot claim: the source has no remote shell with GNU mv -T, stat -c, touch -c, find -mmin, date -d and du -sb'
            $ctx.Held[$name] = $true
            continue
        }
        if ($null -eq $ctx.Identity) { $ctx.Identity = Get-PnPipelineIdentity -Config $Config }
        $id = $ctx.Identity

        try {
            $own = $t.ReconcileOwn($id.Name, $id.Token, $cap)
            if ($own.Status -eq 'owner') {
                $ctx.Refused[$name] = ("pipeline name collision: '$($id.Name)' on this stack is owned by $($own.Detail), " +
                                       "not this box's token. Give each box its own PipelineName.")
                $ctx.Held[$name] = $true
                continue
            }
            if ($own.Status -eq 'no-root') { continue }   # selection reports the unreachable root
            $ctx.Capable[$name] = $true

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
            $ctx.Held[$name] = (@($list.Batches | Where-Object { $_.Slots -gt 0 -or $_.Committed }).Count -gt 0)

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
            Write-PnLog -Config $Config -Level 'WARN' -Event 'assemble' -Message "claim maintenance failed on '$name': $($_.Exception.Message)"
            # Conservative: a host we could not inspect is not concluded empty.
            $ctx.Held[$name] = $true
        }
    }
    return $ctx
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
            # The retry source and any transfer that does not claim: unchanged behaviour.
            foreach ($a in $albums) { $keep[(Get-PnAlbumIdentity -Source $src -RelPath $a.RelPath)] = $true }
            continue
        }

        $t = $TransferSet.Source($src)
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
            $Context.Refused[$src] = "pipeline name collision: '$($Context.Identity.Name)' is owned by $($r.Detail) on this stack"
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
            elseif ($v -eq 'LOST') { $lost++ }
            elseif ($v -eq 'NESTED') { $nested++ }
            elseif ($v -eq 'XDEV') {
                Write-PnLog -Config $Config -Level 'ERROR' -Event 'assemble' -Album $it.RelPath -Message "not claimed: it is on a different filesystem from '$src''s completed root"
            }
            else {
                Write-PnLog -Config $Config -Level 'WARN' -Event 'assemble' -Album $it.RelPath -Message "not claimed on '$src': $v"
            }
        }
        $won = @($items | Where-Object { $keep.ContainsKey((Get-PnAlbumIdentity -Source $src -RelPath $_.RelPath)) }).Count
        Write-PnLog -Config $Config -Level 'INFO' -Event 'assemble' -Message (
            "claimed $won of $($items.Count) album(s) on '$src' ($lost lost to another pipeline, $nested nested)")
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
        [int]$FirstLost = 0
    )
    $wonTracks = [int](@($Won) | Measure-Object -Property TrackCount -Sum).Sum
    $wonBytes  = [long](@($Won) | Measure-Object -Property Bytes -Sum).Sum
    if ($wonTracks -ge [int]$Config.BatchTargetTracks -or $wonBytes -ge ([long]$Config.BatchMaxGB * 1GB)) {
        return @($Won)
    }

    $again = Get-PnBatchSelection -Config $Config -TransferSet $TransferSet -RetiredSources $RetiredSources `
                                  -ClaimHeld $Context.Held -TracksSoFar $wonTracks -BytesSoFar $wonBytes

    # The retry source and unclaimed sources are listed again; never take one album twice.
    $taken = @{}
    foreach ($u in @($Won)) {
        foreach ($a in @($u.Albums)) { $taken[(Get-PnAlbumIdentity -Source (Get-PnAlbumSource -Album $a) -RelPath $a.RelPath)] = $true }
    }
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

function Write-PnClaimRefusals {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config, [Parameter(Mandatory)][object]$Context)
    $keys = @($Context.Refused.Keys | Sort-Object)
    foreach ($k in $keys) {
        Write-PnLog -Config $Config -Level 'ERROR' -Event 'assemble' -Message (
            "source '$k' was NOT gathered from: $($Context.Refused[$k])")
    }
    $sig = (@($keys | ForEach-Object { "$_=$($Context.Refused[$_])" }) -join '|')
    if ($sig -ne $script:PnLastClaimRefused) {
        $script:PnLastClaimRefused = $sig
        if ($keys.Count -gt 0) {
            Add-PnPendingAlert -Config $Config -Message (
                "Claiming refused on $($keys.Count) source(s), so their albums are not gathered: " +
                ((@($keys | ForEach-Object { "$_ ($($Context.Refused[$_]))" })) -join '; '))
        }
    }
}
