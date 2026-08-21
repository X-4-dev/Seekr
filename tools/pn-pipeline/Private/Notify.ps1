function Send-PnNotification {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Title,
        [Parameter(Mandatory)][string]$Message,
        [string]$Priority = 'default'
    )

    # An alert failing must never take the pipeline down with it.
    try {
        Invoke-RestMethod -Uri $Config.NtfyUrl -Method Post -Body $Message -Headers @{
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
