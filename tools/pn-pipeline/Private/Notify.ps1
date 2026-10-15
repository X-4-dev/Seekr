function Send-PnNotification {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Title,
        [Parameter(Mandatory)][string]$Message,
        [string]$Priority = 'default'
    )

    # An alert failing must never take the pipeline down with it -- and neither must an
    # alert HANGING, which is the harder half. Invoke-RestMethod has no default timeout:
    # a host that drops packets costs ~22s per call, and one that accepts the connection
    # but never answers blocks forever. Alerts are raised on the watcher's main path and
    # the daily-summary check runs at the top of every tick, so an unreachable ntfy host
    # stalls the whole pipeline. Bound it.
    $timeout = [int]$Config['NtfyTimeoutSeconds']
    if ($timeout -le 0) { $timeout = 10 }

    try {
        Invoke-RestMethod -Uri $Config.NtfyUrl -Method Post -Body $Message -TimeoutSec $timeout -Headers @{
            Title    = $Title
            Priority = $Priority
        } | Out-Null
    }
    catch {
        Write-Warning "ntfy notification failed: $($_.Exception.Message)"
    }
}

function Get-PnAlertQueuePath {
    param([Parameter(Mandatory)][hashtable]$Config)
    return ([System.IO.Path]::Combine($Config.StateDir, 'pending-alerts.txt'))
}

function Add-PnPendingAlert {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Message
    )
    if (-not (Test-Path -LiteralPath $Config.StateDir)) {
        New-Item -ItemType Directory -Path $Config.StateDir -Force | Out-Null
    }
    Add-Content -LiteralPath (Get-PnAlertQueuePath -Config $Config) -Value $Message -Encoding UTF8
}

function Send-PnCoalescedAlerts {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    $path = Get-PnAlertQueuePath -Config $Config
    if (-not (Test-Path -LiteralPath $path)) { return }

    $lines = @(Get-Content -LiteralPath $path -ErrorAction SilentlyContinue)
    if ($lines.Count -eq 0) {
        Remove-Item -LiteralPath $path -Force   # safety-allow: state file
        return
    }

    $title = "Platinum Notes pipeline: $($lines.Count) alert(s)"
    Send-PnNotification -Config $Config -Title $title -Message ($lines -join "`n") -Priority 'high'
    Remove-Item -LiteralPath $path -Force   # safety-allow: state file
}

function Send-PnDailySummary {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][int]$Batches,
        [Parameter(Mandatory)][int]$Albums,
        [Parameter(Mandatory)][double]$GBMoved,
        [Parameter(Mandatory)][int]$Quarantined
    )
    $msg = "Batches: $Batches`nAlbums shipped: $Albums`nGB moved: $([math]::Round($GBMoved, 2))`nQuarantined: $Quarantined"
    Send-PnNotification -Config $Config -Title 'Platinum Notes pipeline: daily summary' -Message $msg
}

function Invoke-PnDailySummaryCheck {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][datetime]$Now
    )

    $parts = ([string]$Config.SummaryTime) -split ':'
    $due   = $Now.Date.AddHours([int]$parts[0]).AddMinutes([int]$parts[1])
    if ($Now -lt $due) { return }

    $stampPath = [System.IO.Path]::Combine($Config.StateDir, 'last-summary')
    $today     = $Now.ToString('yyyy-MM-dd')

    # `(Get-Content -Raw).Trim()` is what stood here, and Get-Content -Raw returns $null
    # for a ZERO-LENGTH file -- so a stamp torn by a write interrupted between truncate and
    # content threw "You cannot call a method on a null-valued expression." This runs at the
    # top of EVERY tick, before anything else, and outside the per-phase catch: an empty
    # stamp was a watcher that died instantly on every start, for ever, in silence.
    # [string]$null is '', so the cast is the whole guard.
    $stamp = ''
    try { $stamp = [string](Read-PnFileWithRetry -Path $stampPath) } catch { $stamp = '' }
    if ($stamp.Trim() -eq $today) { return }

    # The summary is counted FROM the log, so a log it cannot read is not a summary of
    # zero -- it is no summary yet. `watch` and `status` both tail this file and a holder
    # that shares nothing is ordinary on Windows. Sending "0 batches, 0 albums" and then
    # stamping the day would make a transient lock the day's final word, and "0 batches"
    # reads exactly like a quiet day. Defer instead: no send, no stamp, and the next tick
    # five minutes later sends a true one.
    $logFile = [System.IO.Path]::Combine($Config.LogDir, ("pipeline-{0}.log" -f $today))
    $lines   = @()
    if (Test-Path -LiteralPath $logFile) {
        try { $lines = @(Get-Content -LiteralPath $logFile -ErrorAction Stop) }
        catch {
            Write-Verbose "daily summary deferred; cannot read $logFile : $($_.Exception.Message)"
            return
        }
    }

    # Fields are: stamp, level, event, batch, album, message.
    #
    # Ship writes TWO kinds of line per batch -- one rollup with an EMPTY album field
    # ("3 album(s), 0.4MB in 0.1s"), then one per album ("shipped 0.03GB"). Counting every
    # `ship` line therefore over-reported albums by exactly one per batch. Require a
    # non-empty album field so only the per-album lines count. Housekeep and quarantine
    # write one line each, so they need no such guard.
    # Parsed ONCE, by the one function that knows the format (ConvertFrom-PnLogLine in
    # Logging.ps1, beside the writer). These three filters each used to split the line and
    # index it by hand, so the field layout was restated three times in four lines.
    # A malformed line yields $null and is simply not counted, which is what the old
    # indexing did by accident -- `$f[2]` on a short line returns $null and matches nothing.
    $parsed = @($lines | ForEach-Object { ConvertFrom-PnLogLine -Line $_ } | Where-Object { $null -ne $_ })

    $batches     = @($parsed | Where-Object { $_.Event -eq 'housekeep'  }).Count
    $albums      = @($parsed | Where-Object {
                        $_.Event -eq 'ship' -and -not [string]::IsNullOrWhiteSpace($_.Album)
                    }).Count
    $quarantined = @($parsed | Where-Object { $_.Event -eq 'quarantine' }).Count

    $gb = 0.0
    foreach ($l in $lines) {
        if ($l -match 'shipped ([0-9.]+)GB') { $gb += [double]$Matches[1] }
    }

    Send-PnDailySummary -Config $Config -Batches $batches -Albums $albums -GBMoved $gb -Quarantined $quarantined

    # Atomic, and paired with the Read-PnFileWithRetry above -- the two only work together.
    # A plain Set-Content is what produced the zero-length window this function used to die
    # on, and manifest.json and progress.json were moved off it for the same reason.
    Write-PnFileAtomic -Path $stampPath -Content $today
}
