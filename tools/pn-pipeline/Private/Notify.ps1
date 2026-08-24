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
        Remove-Item -LiteralPath $path -Force
        return
    }

    $title = "Platinum Notes pipeline: $($lines.Count) alert(s)"
    Send-PnNotification -Config $Config -Title $title -Message ($lines -join "`n") -Priority 'high'
    Remove-Item -LiteralPath $path -Force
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
    if (Test-Path -LiteralPath $stampPath) {
        if ((Get-Content -LiteralPath $stampPath -Raw).Trim() -eq $today) { return }
    }

    $logFile = [System.IO.Path]::Combine($Config.LogDir, ("pipeline-{0}.log" -f $today))
    $lines   = @()
    if (Test-Path -LiteralPath $logFile) { $lines = @(Get-Content -LiteralPath $logFile) }

    # Fields are: stamp, level, event, batch, album, message.
    #
    # Ship writes TWO kinds of line per batch -- one rollup with an EMPTY album field
    # ("3 album(s), 0.4MB in 0.1s"), then one per album ("shipped 0.03GB"). Counting every
    # `ship` line therefore over-reported albums by exactly one per batch. Require a
    # non-empty album field so only the per-album lines count. Housekeep and quarantine
    # write one line each, so they need no such guard.
    $batches     = @($lines | Where-Object { ($_ -split "`t")[2] -eq 'housekeep'  }).Count
    $albums      = @($lines | Where-Object {
                        $f = $_ -split "`t"
                        $f[2] -eq 'ship' -and -not [string]::IsNullOrWhiteSpace($f[4])
                    }).Count
    $quarantined = @($lines | Where-Object { ($_ -split "`t")[2] -eq 'quarantine' }).Count

    $gb = 0.0
    foreach ($l in $lines) {
        if ($l -match 'shipped ([0-9.]+)GB') { $gb += [double]$Matches[1] }
    }

    Send-PnDailySummary -Config $Config -Batches $batches -Albums $albums -GBMoved $gb -Quarantined $quarantined

    if (-not (Test-Path -LiteralPath $Config.StateDir)) {
        New-Item -ItemType Directory -Path $Config.StateDir -Force | Out-Null
    }
    Set-Content -LiteralPath $stampPath -Value $today -Encoding UTF8
}
