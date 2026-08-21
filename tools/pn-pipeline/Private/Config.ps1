function Get-PnConfig {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Path)

    if (-not (Test-Path -LiteralPath $Path)) {
        throw "Config file not found: $Path"
    }

    $raw = Import-PowerShellDataFile -LiteralPath $Path

    # One session only: pull and ship both target the Download Server.
    $required = @(
        'Root', 'DownloadSession', 'CompletedPath', 'MusicDownloadPath',
        'PnExePath', 'PnInputDir', 'PnOutputDir', 'NtfyUrl'
    )
    foreach ($key in $required) {
        if (-not $raw.ContainsKey($key) -or [string]::IsNullOrWhiteSpace([string]$raw[$key])) {
            throw "Config is missing required key: $key"
        }
    }

    $defaults = @{
        PollIntervalSeconds  = 300
        BatchTargetTracks    = 500
        BatchMaxGB           = 60
        QuietPeriodMinutes   = 20
        MaxTransientAttempts = 5
        DiskMarginGB         = 2
        StallTimeoutSeconds  = 180
        PnBatchCeilingHours  = 12
        LogRetentionDays     = 30
        SummaryTime          = '08:00'
    }
    foreach ($key in $defaults.Keys) {
        if (-not $raw.ContainsKey($key)) { $raw[$key] = $defaults[$key] }
    }

    # [IO.Path]::Combine, not Join-Path: Join-Path resolves the drive qualifier through
    # the PowerShell provider and throws DriveNotFoundException when the drive is not
    # mounted -- which is exactly the state a logon-triggered scheduled task can start in.
    $raw['BatchesDir'] = [System.IO.Path]::Combine($raw.Root, 'batches')
    $raw['FailedDir']  = [System.IO.Path]::Combine($raw.Root, 'failed')
    $raw['StateDir']   = [System.IO.Path]::Combine($raw.Root, 'state')
    $raw['LogDir']     = [System.IO.Path]::Combine($raw.Root, 'logs')

    return $raw
}

function Initialize-PnDirectories {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    # PnInputDir and PnOutputDir are Platinum Notes' own folders; the pipeline creates
    # them if absent but never assumes it owns their location.
    foreach ($key in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
        if (-not (Test-Path -LiteralPath $Config[$key])) {
            New-Item -ItemType Directory -Path $Config[$key] -Force | Out-Null
        }
    }
}
