function Get-PnDrainPath {
    param([Parameter(Mandatory)][hashtable]$Config)
    return ([System.IO.Path]::Combine($Config.StateDir, 'drain'))
}

function Get-PnDrainRequested {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    return (Test-Path -LiteralPath (Get-PnDrainPath -Config $Config))
}

function Get-PnDrainMode {
    <#
        .SYNOPSIS
            Which stop is pending: 'none', 'batch' or 'phase'.

        .DESCRIPTION
            'phase' stops the watcher when the CURRENT PHASE returns, holding the batch
            where it is. 'batch' runs every remaining phase of the batch in flight and
            stops before assembling another. Both exit at the between-batches check in
            Start-PnPipeline; only 'phase' also exits at a phase boundary.

            A file with no mode line is a drain written before 2.44.0 -- by the version
            being upgraded from, most likely mid-drain. It reads as 'phase', the meaning it
            was asked for. Resolving ignorance the other way would let a batch run on for
            hours after an operator asked for the stop that existed at the time.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    $path = Get-PnDrainPath -Config $Config
    if (-not (Test-Path -LiteralPath $path)) { return 'none' }

    # Unreadable is not "no drain": the flag EXISTS, so a stop is pending whatever the
    # content says, and the older meaning is the safe reading of a file we cannot parse.
    $first = ''
    try {
        $lines = @(Get-Content -LiteralPath $path -ErrorAction Stop)
        if ($lines.Count -gt 0) { $first = ([string]$lines[0]).Trim().ToLowerInvariant() }
    }
    catch { return 'phase' }

    if ($first -eq 'batch' -or $first -eq 'phase') { return $first }
    return 'phase'
}

function Set-PnDrainRequested {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][bool]$Requested,
        # The stop that existed before modes did, so every caller written against the old
        # signature -- and every test written against them -- keeps asking for exactly what
        # it asked for then. Both front doors name the mode explicitly.
        [ValidateSet('batch', 'phase')][string]$Mode = 'phase'
    )
    $path = Get-PnDrainPath -Config $Config
    if ($Requested) {
        if (-not (Test-Path -LiteralPath $Config.StateDir)) {
            New-Item -ItemType Directory -Path $Config.StateDir -Force | Out-Null
        }
        # ATOMIC, like every other state file here (budget, fleet cache, claim slot,
        # assemble state). It did not have to be while the flag meant only "a stop is
        # pending": existence is not tearable. Its CONTENTS now decide WHICH stop, and
        # Set-Content truncates before it writes -- so a reader landing in that window saw
        # an empty file, which resolves to 'phase', and a phase boundary landing there
        # would have stopped the watcher mid-batch on a batch stop. Microseconds wide and
        # never observed; removed rather than reasoned about, since the helper is right here.
        #
        # Mode FIRST, timestamp second, so the line that decides behaviour is the one the
        # reader takes.
        Write-PnFileAtomic -Path $path -Content (($Mode, (Get-Date).ToString('o')) -join [Environment]::NewLine)
    }
    else {
        if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Force }   # safety-allow: state file
    }
}

function Invoke-PnBatchCycle {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][Alias('Transfer')][object]$TransferSet,
        [Parameter(Mandatory)][object]$Worker,
        [Parameter(Mandatory)][object]$Manifest,
        # Both or neither: the watcher's config file and its reload state, so an edit reaches
        # a batch at its next phase boundary. Callers without them (tests, one-off runs) get
        # exactly the old behaviour.
        [string]$ConfigPath = '',
        [hashtable]$ReloadState = $null
    )

    # The manifest's phase names what COMPLETED, so each entry runs the phase after it.
    while ($Manifest.Phase -ne 'done') {
        # CONFIG EDITS GO LIVE AT EVERY PHASE BOUNDARY, not only at the top of the watcher's
        # tick: this function runs a whole batch in one call, so a tick-top check alone left an
        # edit made during Pull waiting through Process -- hours -- for the batch to end.
        # Before the drain check, so a reloaded setting is in force for whatever runs next.
        if (-not [string]::IsNullOrWhiteSpace($ConfigPath) -and $null -ne $ReloadState) {
            $reload = Invoke-PnConfigReload -ConfigPath $ConfigPath -Config $Config -TransferSet $TransferSet -State $ReloadState
            if ($reload.Rejected -or @($reload.NeedsRestart).Count -gt 0) { Send-PnCoalescedAlerts -Config $Config }
        }

        # A PHASE BOUNDARY is where a drain gets to take effect, and this check is the
        # whole reason `stop` can stop at all.
        #
        # Drain used to be tested in exactly one place -- Start-PnPipeline's
        # `if ($null -eq $manifest)` branch -- so it was only ever consulted BETWEEN
        # batches. This function runs every remaining phase in a single call and returns
        # only when the batch is done, so a batch that could not finish made drain
        # unreachable for ever. Reported 2026-08-26: a missed Platinum Notes click hung the
        # process phase, and `stop` then sat for DrainWaitMinutes on a batch parked at
        # 'staged' that was never going to reach 'done'.
        #
        # Stopping here loses nothing. Set-PnManifestPhase has already persisted whatever
        # the last phase completed, so the watcher exits on a boundary the manifest can
        # resume from exactly. It is also the finest granularity that exists: nothing can
        # interrupt Platinum Notes mid-batch, which is what `stop -Now` is for.
        #
        # ONLY A PHASE STOP STOPS HERE (2.44.0). A batch stop asked for the opposite: the
        # batch in flight runs out and the watcher stops before assembling another, at the
        # between-batches check in Start-PnPipeline. Both stops end at that check; this one
        # is what makes `stop -Phase` land sooner.
        if ((Get-PnDrainMode -Config $Config) -eq 'phase') {
            return [PSCustomObject]@{
                Success = $false; Outcome = 'drained'
                Message = "drained at '$($Manifest.Phase)' in batch $($Manifest.BatchId)"
            }
        }

        # Named before the call, so the catch below can say WHICH phase threw.
        $activity = Get-PnCurrentActivity -ManifestPhase ([string]$Manifest.Phase)

        try {
            # THE GATE (2.53.0), before every phase. A hold changes nothing on disk; the
            # watcher exits and asks again on its next start. Inside the try, so a gate that
            # throws is a counted fault like any other.
            $gate = Invoke-PnSafetyCheck -Config $Config -Manifest $Manifest
            if ($null -ne $gate) {
                $null = Set-PnSafetyStop -Config $Config -Key ([string]$gate.Key) -Message $gate.Message -Batch $Manifest.BatchId
                return [PSCustomObject]@{ Success = $false; Outcome = 'safety'; Message = $gate.Message }
            }

            switch ($Manifest.Phase) {
                'assembled' { $r = Invoke-PnPullPhase      -Config $Config -TransferSet $TransferSet -Manifest $Manifest }
                'pulled'    { $r = Invoke-PnStagePhase     -Config $Config -Manifest $Manifest }
                'staged'    { $r = Invoke-PnProcessPhase   -Config $Config -Worker $Worker -Manifest $Manifest }
                'processed' { $r = Invoke-PnCollectPhase   -Config $Config -Manifest $Manifest }
                # Ship targets the DESTINATION, of which there is exactly one, so
                # nothing about it is per-source.
                'collected' { $r = Invoke-PnShipPhase      -Config $Config -Transfer ((ConvertTo-PnTransferSet -InputObject $TransferSet).Destination()) -Manifest $Manifest }
                'shipped'   { $r = Invoke-PnHousekeepPhase -Config $Config -Manifest $Manifest }
                default {
                    return [PSCustomObject]@{
                        Success = $false; Outcome = 'systemic'
                        Message = "unknown phase '$($Manifest.Phase)'"
                    }
                }
            }
        }
        catch {
            # The backstop the 2026-08-26 incident did not have.
            #
            # Every phase returns a verdict for the failures it anticipates. Nothing caught
            # the ones it did not, and the watcher runs with $ErrorActionPreference = 'Stop'
            # under -WindowStyle Hidden -- so a single unguarded cmdlet error unwound out of
            # Start-PnPipeline, past its try/finally, and onto a stderr that goes nowhere.
            # The process vanished mid-batch having written not one word about why, and the
            # only evidence left was an arithmetic gap between manifest.json and the log.
            #
            # A fault here is treated as transient because that is what it usually is -- a
            # directory momentarily unreadable, a file briefly locked -- and a watcher that
            # sleeps and tries again recovers from all of those. It is BOUNDED by the same
            # MaxTransientAttempts as every other retry: a phase that throws identically
            # five times is not recovering, and looping on it forever would be the silent
            # stall this fix exists to remove, only slower. Exhaustion returns 'systemic',
            # the one outcome the watcher's loop actually stops on -- loudly, with an alert.

            # A SAFETY STOP IS NOT A FAULT (2.53.0). The gate threw it on purpose -- a delete
            # whose precondition failed, the disk brake before a copy -- and nothing was
            # touched. It is not counted and never abandons the batch: the watcher exits, and
            # every restart asks the gate again.
            $safety = ConvertFrom-PnSafetyError -ErrorRecord $_
            if ($null -ne $safety) {
                $null = Set-PnSafetyStop -Config $Config -Key $safety.Key -Message $safety.Message -Batch $Manifest.BatchId
                return [PSCustomObject]@{ Success = $false; Outcome = 'safety'; Message = $safety.Message }
            }

            $where = ''
            if ($_.InvocationInfo -and $_.InvocationInfo.ScriptName) {
                $where = " at $([System.IO.Path]::GetFileName($_.InvocationInfo.ScriptName)):$($_.InvocationInfo.ScriptLineNumber)"
            }
            $detail = "$($_.Exception.GetType().Name): $($_.Exception.Message)$where"

            # Its OWN key, not the batch id every phase already counts against: Ship and
            # Pull clear that key wholesale when they succeed, and a fault counter that a
            # neighbouring success resets is not a bound on anything. And its own KIND, so
            # it lands as faults-*.psd1 -- see Get-PnAttemptPath. Sharing the attempts-*
            # namespace made one fault anywhere tell Assemble that album retry records
            # existed, which costs an MD5 and a Test-Path per album on every poll.
            $faultKey = "$($Manifest.BatchId)|$activity"

            $n = Add-PnAttempt -Config $Config -Key $faultKey -Phase 'fault' -Kind 'fault'
            Write-PnLog -Config $Config -Level 'ERROR' -Event $activity -Batch $Manifest.BatchId `
                -Message "unhandled fault in $activity (attempt $n): $detail"

            if (Test-PnAttemptExceeded -Config $Config -Key $faultKey -Phase 'fault' -Kind 'fault') {
                Add-PnPendingAlert -Config $Config `
                    -Message "Batch $($Manifest.BatchId) gave up in $activity after $n unhandled fault(s): $detail"
                return [PSCustomObject]@{
                    Success = $false; Outcome = 'systemic'
                    Message = "unhandled fault in ${activity}: $detail"
                }
            }

            # Alert once, on the first one. The retries are in the log for whoever looks.
            if ($n -eq 1) {
                Add-PnPendingAlert -Config $Config `
                    -Message "Unhandled fault in $activity for batch $($Manifest.BatchId), retrying: $detail"
            }

            return [PSCustomObject]@{
                Success = $false; Outcome = 'transient'
                Message = "unhandled fault in ${activity}: $detail"
            }
        }

        if (-not $r.Success) {
            # PERSIST a terminal verdict. Every path that gives up on a batch funnels
            # through here, so this is the one place that has to remember it.
            #
            # 'terminal' means this batch is not going to work, however many times it is
            # tried; the loop in Start-PnPipeline breaks on it and the process exits. That
            # was the whole fix once, and it was not enough: the watchdog trigger restarts
            # the watcher five minutes later and a fresh process has no memory of the
            # decision. Writing it to manifest.json is what makes the giving-up survive.
            #
            # 'systemic' deliberately does NOT abandon. It means the environment is wrong
            # -- an empty output tree, an unknown phase -- and the batch is very likely
            # fine once the environment is. Abandoning on it would throw away good work
            # for an outage.
            if ($r.Outcome -eq 'safety') {
                $null = Set-PnSafetyStop -Config $Config -Key ([string]$r.Key) -Message $r.Message -Batch $Manifest.BatchId
                return [PSCustomObject]@{ Success = $false; Outcome = 'safety'; Message = $r.Message }
            }
            if ($r.Outcome -eq 'terminal') {
                Set-PnManifestAbandoned -Config $Config -Manifest $Manifest -Reason $r.Message
                # No backticks in this string: a backtick is PowerShell's escape character
                # inside "..." and would be eaten, so the command would print mangled.
                Write-PnLog -Config $Config -Level 'ERROR' -Event 'abandon' -Batch $Manifest.BatchId `
                    -Message ("batch abandoned at '$($Manifest.Phase)': $($r.Message). " +
                              "It will NOT be retried. Revive it with: " +
                              "pn-pipeline.ps1 retry -Batch '$($Manifest.BatchId)'")
            }
            return [PSCustomObject]@{ Success = $false; Outcome = $r.Outcome; Message = $r.Message }
        }

        # The phase came back on its own terms, so any fault it survived earlier is spent.
        Clear-PnAttempt -Config $Config -Key "$($Manifest.BatchId)|$activity" -Kind 'fault'
        # A stop raised INSIDE a phase (count:, delete:, brake-short:, brake-resume:) is over
        # once a phase completes on its own terms. The gate clears its own keys itself.
        $null = Clear-PnSafetyStop -Config $Config -Prefix $script:PnPhaseKeyPrefixes -Batch $Manifest.BatchId
    }

    return [PSCustomObject]@{ Success = $true; Outcome = 'ok'; Message = "batch $($Manifest.BatchId) complete" }
}

function Start-PnPipeline {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$ConfigPath,
        [ValidateSet('Local','WinScp')][string]$TransferKind = 'WinScp',
        [ValidateSet('Mock','Real')][string]$WorkerKind = 'Real',
        [int]$MaxTicks = 0
    )

    # Fingerprinted BEFORE the load, so an edit landing in between is a change on the first tick.
    $reloadState = New-PnConfigReloadState -ConfigPath $ConfigPath
    $Config = Get-PnConfig -Path $ConfigPath
    Initialize-PnDirectories -Config $Config

    # One watcher only. Platinum Notes cannot serve two.
    $mutex = New-Object System.Threading.Mutex($false, 'Global\PnPipelineWatcher')
    if (-not $mutex.WaitOne(0)) {
        # Held. That is normally correct and this instance should stand aside -- but a
        # HUNG watcher holds it too, for ever, and it is the one failure nothing else
        # recovers: the watchdog trigger's tick is discarded by MultipleInstances=IgnoreNew
        # precisely because the hung process is still alive.
        #
        # Test-PnWatcherTakeover only says yes when everything lines up: staleness checking
        # on, a heartbeat present, older than HeartbeatStaleMinutes, naming somebody else,
        # and a pid that still looks like a watcher. Absent is never stale -- killing on a
        # missing heartbeat would be killing on ignorance.
        $t = Test-PnWatcherTakeover -Config $Config -Now (Get-Date)
        if (-not $t.Takeover) {
            Write-Warning "Another PnPipeline watcher is already running ($($t.Reason))."
            return
        }

        Write-PnLog -Config $Config -Level 'ERROR' -Event 'watcher' `
            -Message "watcher $($t.Pid) is hung -- $($t.Reason). Killing it and taking over."
        Add-PnPendingAlert -Config $Config `
            -Message "Hung watcher $($t.Pid) killed and replaced: $($t.Reason)"
        try { Stop-Process -Id $t.Pid -Force -ErrorAction Stop }
        catch {
            Write-PnLog -Config $Config -Level 'ERROR' -Event 'watcher' `
                -Message "could not kill hung watcher $($t.Pid): $($_.Exception.Message)"
            Send-PnCoalescedAlerts -Config $Config
            return
        }

        # Wait for it to actually be gone. Stop-Process returns before the process has
        # finished dying, and the mutex is not released until its owning thread does.
        try {
            $dying = Get-Process -Id $t.Pid -ErrorAction SilentlyContinue
            if ($dying) { [void]$dying.WaitForExit(30000) }
        }
        catch { }

        # Two ways this can go, and BOTH results matter.
        #
        # AbandonedMutexException means the previous owner died holding it -- the handle IS
        # acquired, and catching it is how ownership transfers rather than an error.
        #
        # A plain FALSE means somebody else got there first: a manual `pn-control start`
        # racing the watchdog tick, most likely. That must never be ignored. The original
        # form of this code discarded the result with [void] and carried on, which would
        # have put a second watcher on the same Platinum Notes -- the single thing this
        # mutex exists to prevent, reached by the code that was supposed to protect it.
        # Classified by hand for the same reason Read-PnFileWithRetry is: a
        # `catch [Type]` clause has been OBSERVED matching an exception of an unrelated
        # type in this codebase's own test runs (see Private/Atomic.ps1). Everywhere else
        # that would cost a retry; here it would set $owned on an exception that is not an
        # abandoned mutex, and put a SECOND watcher on the same Platinum Notes -- the one
        # thing this mutex exists to prevent, reached through the code protecting it.
        $owned = $false
        try { $owned = $mutex.WaitOne(10000) }
        catch {
            $mx = $_.Exception
            while ($mx -is [System.Management.Automation.MethodInvocationException] -and $mx.InnerException) {
                $mx = $mx.InnerException
            }
            # AbandonedMutexException means the previous owner died holding it: the handle
            # IS acquired and catching it is how ownership transfers. Anything else is not.
            if ($mx -is [System.Threading.AbandonedMutexException]) { $owned = $true }
            else { throw }
        }

        if (-not $owned) {
            Write-PnLog -Config $Config -Level 'WARN' -Event 'watcher' `
                -Message "killed hung watcher $($t.Pid), but another watcher claimed the mutex first; standing aside."
            Send-PnCoalescedAlerts -Config $Config
            return
        }
        Send-PnCoalescedAlerts -Config $Config
    }

    try {
        # Preflight: Platinum Notes' own settings are load-bearing and every way they
        # can be wrong fails silently at runtime, a whole batch at a time. Only the
        # real worker cares -- the mock does not read PN's settings.
        if ($WorkerKind -eq 'Real') {
            # Windows long paths first. Without them a quarantine copy into failed\ throws
            # mid-batch and stops the watcher -- see Get-PnLongPathProblem. Refused here,
            # where it names the registry value, rather than as a DirectoryNotFoundException
            # three phases into a batch.
            $longPath = Get-PnLongPathProblem -Value (Get-PnLongPathsEnabled)
            if ($longPath) {
                Write-PnLog -Config $Config -Level 'ERROR' -Event 'preflight' -Message $longPath
                Add-PnPendingAlert -Config $Config -Message $longPath
                Send-PnCoalescedAlerts -Config $Config
                return
            }

            $check = Test-PnApplicationConfig -Config $Config
            foreach ($issue in @($check.Issues)) {
                $level = if ($check.Ok) { 'WARN' } else { 'ERROR' }
                Write-PnLog -Config $Config -Level $level -Event 'preflight' -Message $issue
            }
            if (-not $check.Ok) {
                Add-PnPendingAlert -Config $Config -Message ("Platinum Notes is misconfigured: " + (@($check.Issues) -join ' '))
                Send-PnCoalescedAlerts -Config $Config
                return
            }
        }

        # One set for the whole run: a transfer per source plus the destination, each
        # built on first use and all of them disposed together in the finally below,
        # because the scan sessions are pinned per source and a wedged one must not
        # strand the rest.
        #
        # REGISTRY-DRIVEN CONFIGS ARE THE EXCEPTION, and only they. With SeekrUrl set
        # the source list comes from Seekr and can change while the watcher runs, so
        # the set is reconciled at the top of each tick instead. A config without
        # SeekrUrl -- every single-host deployment, and any hand-written Sources
        # inventory -- keeps exactly today's behaviour: built once, here.
        #
        # The distinction is not cosmetic. Reconciling unconditionally would hand a
        # single-host config an EMPTY source list on its first tick, because
        # Get-PnFleet has no registry to read and correctly reports no fleet.
        $fleetDriven  = -not [string]::IsNullOrWhiteSpace([string]$Config['SeekrUrl'])
        $transferSet  = $null
        # LOCAL, not $script:. The plan called for a module-scoped signature reset
        # "where the other watcher state is reset" -- there is no such place; nothing
        # resets $script:PnLastFaulted either. A module-scoped signature surviving
        # into a second Start-PnPipeline in the same session would match on the first
        # tick, skip the build, and leave $transferSet null -- which is precisely what
        # the test suite does. A local is correct by construction and needs no reset.
        $fleetSignature = ''
        # The fleet's own part of it, so the rebuild line can say WHY: a batch that
        # ends drops an rclone stack it kept, with no change in the fleet at all.
        $fleetOnlySignature = ''
        # The [Offload] mode = rclone stacks the set holds ONLY for the batch in flight.
        $keptRclone = @()
        if (-not $fleetDriven) {
            $transferSet = New-PnTransferSet -Config $Config -Kind $TransferKind
        }

        $worker   = New-PnWorker   -Config $Config -Kind $WorkerKind
        $ticks    = 0
        $lastAssemble = ''
        $lastIdleKey  = ''

        # Consecutive ticks that threw somewhere the per-phase catch does not reach. Reset
        # by any tick that completes, so an intermittent fault never accumulates its way to
        # a stop; only an unbroken run of them does. See the catch at the bottom.
        $tickFaults = 0

        while ($true) {
            $ticks++
            if ($MaxTicks -gt 0 -and $ticks -gt $MaxTicks) { break }

            # Everything from here to the catch is inside the tick's own guard. The
            # per-phase catch in Invoke-PnBatchCycle covers the phases and nothing else --
            # Invoke-PnLogPrune, Invoke-PnDailySummaryCheck, Get-PnActiveManifest,
            # Invoke-PnAssemblePhase, Send-PnCoalescedAlerts and Write-PnLog itself all ran
            # bare, under the $ErrorActionPreference = 'Stop' pn-pipeline.ps1 sets, on a
            # process whose stderr -WindowStyle Hidden discards. Any one of them throwing
            # was the same silent death as 2026-08-26, reached from a different line.
            #
            # `break` and `continue` cross a try boundary intact in PowerShell, so the loop
            # control below reads exactly as it did before this wrapper.
            try {

            # The tick is alive. Every long-running loop beats too -- the transfer pool's
            # drain loop and Wait-PnOutput -- so a beat that stops means the watcher has
            # stopped, not that it is busy.
            Write-PnHeartbeat -Config $Config -Activity 'tick' -Force

            # CONFIG EDITS GO LIVE HERE, at the top of the tick -- before the log prune, the
            # enabled check and Assemble, so every one of them sees this tick's values. Startup-
            # built settings are named and wait for a restart. See Private/ConfigReload.ps1.
            $reload = Invoke-PnConfigReload -ConfigPath $ConfigPath -Config $Config -TransferSet $transferSet -State $reloadState
            if ($reload.Rejected -or @($reload.NeedsRestart).Count -gt 0) { Send-PnCoalescedAlerts -Config $Config }

            Invoke-PnLogPrune -Config $Config
            Invoke-PnDailySummaryCheck -Config $Config -Now (Get-Date)

            if (-not (Get-PnEnabled -Config $Config)) {
                # Disabled means silent: no SSH, no polling, no traffic -- and the
                # fleet read below is traffic, so it stays under this guard.
                if ($MaxTicks -le 0) { Start-Sleep -Seconds ([int]$Config.PollIntervalSeconds) }
                continue
            }

            # THE FLEET IS NO LONGER FIXED FOR THE LIFE OF THE RUN. Sources come
            # from Seekr's registry, so the set can change while the watcher runs.
            #
            # Rebuilt ONLY WHEN IT CHANGES. The transfers pin a scan session per
            # source and that is deliberate; rebuilding every tick would drop and
            # reopen every SSH session on every pass, which is exactly the cost the
            # pinning exists to avoid. The fleet changes rarely, so steady state is
            # identical to before this change.
            # Read BEFORE the fleet: a stack that switched to [Offload] mode = rclone
            # leaves the fleet's Sources, but the batch in flight may still hold claims
            # there, and Get-PnWorkingSources keeps it for exactly that batch.
            $manifest = Get-PnActiveManifest -Config $Config

            $fleet = $null
            if ($fleetDriven) {
                $fleet = Get-PnFleet -Config $Config

                # A READ THAT DID NOT HAPPEN CHANGES NOTHING. With Seekr down and no
                # cache, Get-PnFleet correctly reports no sources -- and tearing the
                # working set down on that would strand an in-flight batch, whose
                # Pull would then fail with "No download source named ...". The
                # existing set is kept and PN goes on draining exactly what it was
                # draining. The one exception is the first build, where keeping
                # nothing is not an option.
                $haveFacts = ($fleet.Ok -or $fleet.FromCache -or $null -eq $transferSet)
                $working   = @(Get-PnWorkingSources -Fleet $fleet -Manifest $manifest -Config $Config)
                $signature = Get-PnFleetSignature -Sources $working
                $fleetOnly = Get-PnFleetSignature -Sources $fleet.Sources
                if ($haveFacts -and ($null -eq $transferSet -or $signature -ne $fleetSignature)) {
                    if ($null -ne $transferSet) {
                        $why = 'the fleet changed'
                        if ($fleetOnly -eq $fleetOnlySignature) {
                            $why = 'the batch in flight no longer needs a stack in [Offload] mode = rclone'
                        }
                        Write-PnLog -Config $Config -Level 'INFO' -Event 'fleet' `
                            -Message "$why; rebuilding transfers"
                        try { $transferSet.Dispose() } catch { }
                    }
                    $Config['Sources'] = $working
                    $transferSet    = New-PnTransferSet -Config $Config -Kind $TransferKind
                    $fleetSignature = $signature
                    $rcloneNames    = @($fleet.Rclone)
                    $keptRclone     = @(@($working) | ForEach-Object { [string]$_.Name } |
                                        Where-Object { $rcloneNames -contains $_ })
                }
                elseif ($null -eq $manifest -and $keptRclone.Count -gt 0) {
                    # NO FACTS THIS TICK, and the batch that kept an rclone stack has ended.
                    # Keeping the set as it is would hand that stack to the Assemble below,
                    # and a NEW batch would gather from it. Dropping it needs no registry.
                    Write-PnLog -Config $Config -Level 'INFO' -Event 'fleet' `
                        -Message 'the batch in flight no longer needs a stack in [Offload] mode = rclone; rebuilding transfers'
                    try { $transferSet.Dispose() } catch { }
                    $drop = $keptRclone
                    $Config['Sources'] = @(@($Config['Sources']) | Where-Object { $drop -notcontains [string]$_.Name })
                    $transferSet    = New-PnTransferSet -Config $Config -Kind $TransferKind
                    $fleetSignature = Get-PnFleetSignature -Sources $Config['Sources']
                    $keptRclone     = @()
                }
                # Every read that happened, rebuild or not: a fleet change that needed no
                # rebuild (the batch kept the stack) was not the cause of a later one.
                if ($haveFacts) { $fleetOnlySignature = $fleetOnly }
            }

            if ($null -eq $manifest) {
                # EITHER STOP ENDS HERE. A phase stop has usually exited already, inside
                # Invoke-PnBatchCycle; a batch stop has none of those exits and this is its
                # only one. It is also where the watchdog's five-minute restart lands, which
                # is why a stopped pipeline stays stopped until `start` clears the flag.
                if (Get-PnDrainRequested -Config $Config) {
                    Write-PnLog -Config $Config -Level 'INFO' -Event 'drain' `
                        -Message "drained, stopping (a $(Get-PnDrainMode -Config $Config) stop; no batch is in flight)"
                    break
                }

                # THE BATCH BUDGET, checked here and only here: BETWEEN batches, never between
                # phases, so a batch in flight always finishes -- including one already running
                # when the budget was set. `break`, like drain, so the finally releases the
                # mutex and clears the heartbeat. NO alert: the watchdog restarts a spent
                # watcher every five minutes and each restart lands here. The alert went out
                # once, on the count that emptied the budget, below.
                $budget = Get-PnBatchBudget -Config $Config
                if ($budget.Active -and $budget.Remaining -le 0) {
                    Write-PnLog -Config $Config -Level 'INFO' -Event 'budget' `
                        -Message "$(Get-PnBudgetName -Unit $budget.Unit) spent ($(Format-PnBudgetUsage -Budget $budget)), stopping"
                    break
                }

                # A TRACK BUDGET SIZES THE BATCH: never more than it has left, never more than
                # BatchTargetTracks. Handed to Assemble as a COPY -- lowered in $Config it would
                # stick, and a top-up would still get the small batch -- and a copy made per
                # tick, so a live config reload is untouched. Assemble's `enumerating ... target
                # N track(s)` line then names the capped figure, which is the one in force.
                $assembleConfig = $Config
                $batchTarget = Get-PnBudgetBatchTarget -Config $Config -Budget $budget
                if ($batchTarget -ne [int]$Config.BatchTargetTracks) {
                    $assembleConfig = $Config.Clone()
                    $assembleConfig['BatchTargetTracks'] = $batchTarget
                }

                $a = Invoke-PnAssemblePhase -Config $assembleConfig -TransferSet $transferSet `
                                            -Fleet $fleet -Now (Get-Date)
                # EVERY tick, logged or not: `status` and `watch` show the current figures
                # from this, and the log says each reason only once.
                Write-PnAssembleState -Config $Config -Result $a -Now (Get-Date)
                if (-not $a.Success) {
                    # A failing Assemble used to write NOTHING to the log, so a watcher that
                    # could not reach the source looked exactly like one with no work to do,
                    # and like one that was not ticking at all. That is the single biggest
                    # blind spot an operator hits: `status` says Enabled with a live pid, and
                    # there is no evidence anywhere of what it is doing.
                    #
                    # 'idle' is logged only on TRANSITION, so an empty queue records the fact
                    # once instead of every PollIntervalSeconds forever. Anything else --
                    # a failed listing, insufficient disk -- is logged every tick, because
                    # repetition is exactly what tells you it is stuck rather than resting.
                    #
                    # "On transition" includes a change in WHY it is idle. Idle over empty
                    # stacks and idle because another pipeline claimed everything are different
                    # facts; logging only the first left X-4 saying "nothing to assemble" for
                    # hours after WIN-21GIN19L4E0 claimed 412 albums (2026-09-17). Compared on
                    # the result's Key, not its Message, whose claim counts change every tick.
                    #
                    # EXCEPT CLAIMED, which is logged on EVERY check (operator's decision,
                    # 2026-09-17): its figures are the albums another pipeline has claimed and not
                    # yet pulled, and the idle box's log is where that countdown is watched. Flat
                    # figures are logged too, between that box's Pull chunks. The count reaches
                    # ZERO when its Pull ends -- a commit moves each slot out of the claim, and the
                    # claim directory goes with the Pull's cleanup -- so while it processes and
                    # ships, this box says plain "nothing to assemble". Claims-only, by choice.

                    # HELD BY THE GATE (2.53.0): strays, a lost batch's files, the disk brake.
                    # Exit; the watchdog restarts the watcher and the gate decides again then.
                    if ($a.Outcome -eq 'safety') {
                        $null = Set-PnSafetyStop -Config $Config -Key ([string]$a.Key) -Message $a.Message
                        Send-PnCoalescedAlerts -Config $Config
                        break
                    }
                    if ($a.Outcome -eq 'idle') {
                        $idleKey = [string]$a.Key
                        if ($lastAssemble -ne 'idle' -or $idleKey -ne $lastIdleKey -or $idleKey.StartsWith('claimed:')) {
                            Write-PnLog -Config $Config -Level 'INFO' -Event 'assemble' -Message $a.Message
                        }
                        $lastIdleKey = $idleKey
                    }
                    else {
                        Write-PnLog -Config $Config -Level 'WARN' -Event 'assemble' -Message $a.Message
                    }
                    $lastAssemble = [string]$a.Outcome

                    Send-PnCoalescedAlerts -Config $Config
                    if ($MaxTicks -le 0) { Start-Sleep -Seconds ([int]$Config.PollIntervalSeconds) }
                    continue
                }
                $lastAssemble = 'ok'
                $manifest = $a.Manifest
            }

            $r = Invoke-PnBatchCycle -Config $Config -TransferSet $transferSet -Worker $worker -Manifest $manifest `
                                     -ConfigPath $ConfigPath -ReloadState $reloadState

            # COUNT a batch that reached 'done', and nothing else: terminal, systemic,
            # transient and drained all come back Success $false. Before the alert flush
            # below, so a budget-spent alert leaves on this tick. A count that cannot be
            # written costs, at worst, one extra batch -- never a stopped pipeline.
            if ($r.Success) {
                try {
                    # Read back from DISK, which is what the batch RECORDED. Today every phase
                    # mutates the object this loop holds, so the two agree; the disk copy keeps
                    # the count right if a phase ever works on its own copy (the test double does),
                    # and the in-memory one is the fallback. Only the tracks Platinum Notes saw
                    # are spent (Get-PnManifestProcessedTracks).
                    $finished = $null
                    try { $finished = Get-PnManifest -Config $Config -BatchId ([string]$manifest.BatchId) } catch { $finished = $null }
                    if ($null -eq $finished) { $finished = $manifest }
                    $batchTracks = Get-PnManifestProcessedTracks -Manifest $finished
                    $spend = Add-PnBatchSpent -Config $Config -BatchId ([string]$manifest.BatchId) -Tracks $batchTracks
                    if ($spend.JustSpent) {
                        $budgetName = Get-PnBudgetName -Unit $spend.Budget.Unit
                        Write-PnLog -Config $Config -Level 'INFO' -Event 'budget' -Batch $manifest.BatchId `
                            -Message "$budgetName spent after batch $($manifest.BatchId); the watcher stops before assembling another"
                        Add-PnPendingAlert -Config $Config -Message (
                            "$($budgetName.Substring(0, 1).ToUpperInvariant())$($budgetName.Substring(1)) spent ($(Format-PnBudgetUsage -Budget $spend.Budget)) " +
                            "after batch $($manifest.BatchId); the watcher has stopped. Continue without a limit: pn-control.ps1 start, or top up: pn-control.ps1 budget -Add N")
                    }
                }
                catch {
                    Write-PnLog -Config $Config -Level 'WARN' -Event 'budget' -Batch $manifest.BatchId `
                        -Message "could not count batch $($manifest.BatchId) against the budget: $($_.Exception.Message)"
                }
            }

            # A drain that came due mid-batch. Same exit as the between-batches one below,
            # and deliberately the same log line, because to an operator it is the same
            # event: the watcher stopped because it was asked to.
            if (-not $r.Success -and $r.Outcome -eq 'drained') {
                Write-PnLog -Config $Config -Level 'INFO' -Event 'drain' -Batch $manifest.BatchId `
                    -Message "drained, stopping - $($r.Message); it resumes from there on the next start"
                Send-PnCoalescedAlerts -Config $Config
                break
            }

            # HELD, NOT FAILED (2.53.0). Invoke-PnBatchCycle has recorded the stop and queued
            # its one alert; the systemic alert below would be a second, every restart.
            if (-not $r.Success -and $r.Outcome -eq 'safety') {
                Send-PnCoalescedAlerts -Config $Config
                break
            }

            # 'terminal' stops the loop as surely as 'systemic' does, and it did not used
            # to. Ship returns it when its retries are exhausted, and the loop simply slept
            # and ran the batch again -- Get-PnActiveManifest hands back the same batch on
            # every tick, so it re-exhausted and re-raised "Ship gave up for batch X" every
            # PollIntervalSeconds, 288 times a day, for ever. Nothing moved either way. The
            # only question was whether ntfy was told about it once or endlessly.
            #
            # Stopping here is now the BELT and Invoke-PnBatchCycle's Set-PnManifestAbandoned
            # is the BRACES, and 2026-08-27 is why both are wanted. Breaking alone did not
            # help: the watchdog trigger restarted the watcher into the same batch every
            # five minutes, ten times, re-uploading 699MB each pass. Abandoning alone would
            # work, but if it ever failed to persist, carrying on would spin inside a single
            # process instead -- the older bug, reached from the other side.
            #
            # So the restart five minutes from now is the recovery: it finds this batch
            # abandoned, skips it, and assembles the next one.
            if (-not $r.Success -and ($r.Outcome -eq 'systemic' -or $r.Outcome -eq 'terminal')) {
                Write-PnLog -Config $Config -Level 'ERROR' -Event $r.Outcome -Batch $manifest.BatchId -Message $r.Message
                $what = if ($r.Outcome -eq 'terminal') {
                    "Batch $($manifest.BatchId) abandoned and skipped; the pipeline resumes on the next batch"
                } else {
                    'Systemic failure, pipeline stopped'
                }
                Add-PnPendingAlert -Config $Config -Message "${what}: $($r.Message)"
                Send-PnCoalescedAlerts -Config $Config
                break
            }

            Send-PnCoalescedAlerts -Config $Config

            if (-not $r.Success) {
                # Transient: hold this batch and try again on the next tick.
                if ($MaxTicks -le 0) { Start-Sleep -Seconds ([int]$Config.PollIntervalSeconds) }
            }

            }
            catch {
                # The tick threw somewhere no phase guard covers. Log it, because the whole
                # point is that it is never silent again, and carry on -- most of what can
                # throw up here is momentary: a state file mid-replace, a log file a
                # `status` is holding, a directory that will list on the next attempt.
                #
                # BOUNDED, because the failure mode this replaces is a watcher that stops
                # without saying why, and an unbounded retry loop is that same watcher
                # writing an ERROR line every PollIntervalSeconds instead. An unbroken run
                # of MaxTransientAttempts faults is not momentary; it stops, loudly.
                $tickFaults++
                # Read here, not once at startup: MaxTransientAttempts reloads with the config.
                $maxTickFaults = [int]$Config['MaxTransientAttempts']
                if ($maxTickFaults -le 0) { $maxTickFaults = 5 }
                $where = ''
                if ($_.InvocationInfo -and $_.InvocationInfo.ScriptName) {
                    $where = " at $([System.IO.Path]::GetFileName($_.InvocationInfo.ScriptName)):$($_.InvocationInfo.ScriptLineNumber)"
                }
                $detail = "$($_.Exception.GetType().Name): $($_.Exception.Message)$where"

                # Write-PnLog is itself inside the guarded region, so it is the one call
                # here that cannot be trusted to work. A tick that failed BECAUSE the log
                # is unwritable must still be able to stop and alert.
                try {
                    Write-PnLog -Config $Config -Level 'ERROR' -Event 'watcher' `
                        -Message "unhandled fault in tick $ticks (${tickFaults}/${maxTickFaults}): $detail"
                }
                catch { Write-Warning "watcher fault (log unwritable): $detail" }

                if ($tickFaults -ge $maxTickFaults) {
                    try {
                        Add-PnPendingAlert -Config $Config `
                            -Message "Watcher stopped after $tickFaults consecutive unhandled faults: $detail"
                        Send-PnCoalescedAlerts -Config $Config
                    }
                    catch { Write-Warning "could not alert on watcher stop: $detail" }
                    break
                }

                if ($tickFaults -eq 1) {
                    try {
                        Add-PnPendingAlert -Config $Config -Message "Unhandled fault in the watcher, retrying: $detail"
                        Send-PnCoalescedAlerts -Config $Config
                    }
                    catch { }
                }

                if ($MaxTicks -le 0) { Start-Sleep -Seconds ([int]$Config.PollIntervalSeconds) }
                continue
            }

            # The tick finished. Whatever threw earlier was momentary after all.
            $tickFaults = 0
        }
    }
    finally {
        # Every source session this run opened, closed together.
        if ($transferSet) { try { $transferSet.Dispose() } catch { } }

        # A watcher that stopped is not a watcher that hung, and the next instance decides
        # whether to kill on exactly this file.
        Clear-PnHeartbeat -Config $Config
        try { $mutex.ReleaseMutex() } catch { }
        $mutex.Dispose()
    }
}
