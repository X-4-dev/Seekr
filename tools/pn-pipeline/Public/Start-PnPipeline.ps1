function Get-PnDrainPath {
    param([Parameter(Mandatory)][hashtable]$Config)
    return ([System.IO.Path]::Combine($Config.StateDir, 'drain'))
}

function Get-PnDrainRequested {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    return (Test-Path -LiteralPath (Get-PnDrainPath -Config $Config))
}

function Set-PnDrainRequested {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][bool]$Requested
    )
    $path = Get-PnDrainPath -Config $Config
    if ($Requested) {
        if (-not (Test-Path -LiteralPath $Config.StateDir)) {
            New-Item -ItemType Directory -Path $Config.StateDir -Force | Out-Null
        }
        Set-Content -LiteralPath $path -Value (Get-Date).ToString('o') -Encoding UTF8
    }
    else {
        if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Force }
    }
}

function Invoke-PnBatchCycle {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Transfer,
        [Parameter(Mandatory)][object]$Worker,
        [Parameter(Mandatory)][object]$Manifest
    )

    # The manifest's phase names what COMPLETED, so each entry runs the phase after it.
    while ($Manifest.Phase -ne 'done') {
        switch ($Manifest.Phase) {
            'assembled' { $r = Invoke-PnPullPhase      -Config $Config -Transfer $Transfer -Manifest $Manifest }
            'pulled'    { $r = Invoke-PnStagePhase     -Config $Config -Manifest $Manifest }
            'staged'    { $r = Invoke-PnProcessPhase   -Config $Config -Worker $Worker -Manifest $Manifest }
            'processed' { $r = Invoke-PnCollectPhase   -Config $Config -Manifest $Manifest }
            'collected' { $r = Invoke-PnShipPhase      -Config $Config -Transfer $Transfer -Manifest $Manifest }
            'shipped'   { $r = Invoke-PnHousekeepPhase -Config $Config -Manifest $Manifest }
            default {
                return [PSCustomObject]@{
                    Success = $false; Outcome = 'systemic'
                    Message = "unknown phase '$($Manifest.Phase)'"
                }
            }
        }

        if (-not $r.Success) {
            return [PSCustomObject]@{ Success = $false; Outcome = $r.Outcome; Message = $r.Message }
        }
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

    $Config = Get-PnConfig -Path $ConfigPath
    Initialize-PnDirectories -Config $Config

    # One watcher only. Platinum Notes cannot serve two.
    $mutex = New-Object System.Threading.Mutex($false, 'Global\PnPipelineWatcher')
    if (-not $mutex.WaitOne(0)) {
        Write-Warning 'Another PnPipeline watcher is already running.'
        return
    }

    try {
        # Preflight: Platinum Notes' own settings are load-bearing and every way they
        # can be wrong fails silently at runtime, a whole batch at a time. Only the
        # real worker cares -- the mock does not read PN's settings.
        if ($WorkerKind -eq 'Real') {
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

        $transfer = New-PnTransfer -Config $Config -Kind $TransferKind
        $worker   = New-PnWorker   -Config $Config -Kind $WorkerKind
        $ticks    = 0
        $lastAssemble = ''

        while ($true) {
            $ticks++
            if ($MaxTicks -gt 0 -and $ticks -gt $MaxTicks) { break }

            Invoke-PnLogPrune -Config $Config
            Invoke-PnDailySummaryCheck -Config $Config -Now (Get-Date)

            if (-not (Get-PnEnabled -Config $Config)) {
                # Disabled means silent: no SSH, no polling, no traffic.
                if ($MaxTicks -le 0) { Start-Sleep -Seconds ([int]$Config.PollIntervalSeconds) }
                continue
            }

            $manifest = Get-PnActiveManifest -Config $Config

            if ($null -eq $manifest) {
                if (Get-PnDrainRequested -Config $Config) {
                    Write-PnLog -Config $Config -Level 'INFO' -Event 'drain' -Message 'drained, stopping'
                    break
                }
                $a = Invoke-PnAssemblePhase -Config $Config -Transfer $transfer -Now (Get-Date)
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
                    if ($a.Outcome -eq 'idle') {
                        if ($lastAssemble -ne 'idle') {
                            Write-PnLog -Config $Config -Level 'INFO' -Event 'assemble' -Message $a.Message
                        }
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

            $r = Invoke-PnBatchCycle -Config $Config -Transfer $transfer -Worker $worker -Manifest $manifest

            if (-not $r.Success -and $r.Outcome -eq 'systemic') {
                Write-PnLog -Config $Config -Level 'ERROR' -Event 'systemic' -Batch $manifest.BatchId -Message $r.Message
                Add-PnPendingAlert -Config $Config -Message "Systemic failure, pipeline stopped: $($r.Message)"
                Send-PnCoalescedAlerts -Config $Config
                break
            }

            Send-PnCoalescedAlerts -Config $Config

            if (-not $r.Success) {
                # Transient: hold this batch and try again on the next tick.
                if ($MaxTicks -le 0) { Start-Sleep -Seconds ([int]$Config.PollIntervalSeconds) }
            }
        }
    }
    finally {
        $mutex.ReleaseMutex()
        $mutex.Dispose()
    }
}
