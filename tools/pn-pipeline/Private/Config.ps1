function Get-PnConfig {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Path)

    if (-not (Test-Path -LiteralPath $Path)) {
        throw "Config file not found: $Path"
    }

    $raw = Import-PowerShellDataFile -LiteralPath $Path

    # One connection only: pull and ship both target the Download Server.
    $required = @(
        'Root', 'CompletedPath', 'MusicDownloadPath',
        'PnExePath', 'PnInputDir', 'PnOutputDir', 'NtfyUrl'
    )
    foreach ($key in $required) {
        if (-not $raw.ContainsKey($key) -or [string]::IsNullOrWhiteSpace([string]$raw[$key])) {
            throw "Config is missing required key: $key"
        }
    }

    $defaults = @{
        SshPort              = 22
        SshProtocol          = 'Sftp'
        SshTimeoutSeconds    = 30
        PollIntervalSeconds  = 300
        # How many `Album`, `Album (2)`, `Album (3)`... destinations Ship will consider
        # before giving up. Only ever consulted when the preferred one is already held by
        # a DIFFERENT release, which upstream should not produce at all -- 2 of 765 albums
        # on the day this was written. 20 is a backstop, not a working range.
        MaxAlbumDisambiguation = 20
        # Platinum Notes silently skips any track whose mastered path reaches MAX_PATH.
        # Measured over five months of its error log: 882 of 882 not-found paths were >=
        # 260, the shortest exactly 260, across 130 albums. Stage quarantines those albums
        # rather than letting PN drop the tracks without saying so. Set to 0 to disable,
        # which is what to do if long-path support is ever enabled for PN.
        MaxOutputPathLength    = 260
        BatchTargetTracks    = 500
        BatchMaxGB           = 60
        MaxTransientAttempts = 5
        TransferWorkers      = 8
        NtfyTimeoutSeconds   = 10
        DiskMarginGB         = 2
        StallTimeoutSeconds  = 180
        DrainWaitMinutes     = 60
        PnBatchCeilingHours  = 12
        LogRetentionDays     = 30
        SummaryTime          = '08:00'
        CleanEmptySourceDirs = $true
        OutputRecheckMs      = 750
        TransferCeilingMinutes = 720
        HeartbeatStaleMinutes  = 30
    }
    foreach ($key in $defaults.Keys) {
        if (-not $raw.ContainsKey($key)) { $raw[$key] = $defaults[$key] }
    }

    # The connection is NOT validated here: a Local-transfer run has no use for SSH
    # settings. New-PnWinScpTransfer validates them, which still happens at watcher
    # startup and so keeps the failure early.

    # [IO.Path]::Combine, not Join-Path: Join-Path resolves the drive qualifier through
    # the PowerShell provider and throws DriveNotFoundException when the drive is not
    # mounted -- which is exactly the state a logon-triggered scheduled task can start in.
    $raw['BatchesDir'] = [System.IO.Path]::Combine($raw.Root, 'batches')
    $raw['FailedDir']  = [System.IO.Path]::Combine($raw.Root, 'failed')
    $raw['StateDir']   = [System.IO.Path]::Combine($raw.Root, 'state')
    $raw['LogDir']     = [System.IO.Path]::Combine($raw.Root, 'logs')

    return $raw
}

function Test-PnUsesSavedSession {
    <#
        True when the config names a WinSCP saved session instead of describing the
        connection itself. Kept as an alternative because a saved session carries its
        own stored credentials and trusted host key, but it is invisible state that has
        to be set up by hand on the target machine -- so the explicit form is preferred
        and is what config.example.psd1 documents.
    #>
    param([Parameter(Mandatory)][hashtable]$Config)
    return (-not [string]::IsNullOrWhiteSpace([string]$Config['DownloadSession']))
}

function Assert-PnConnectionConfig {
    <#
        Validates the Download Server connection. Runs at config load so a bad
        connection is a startup error rather than a failure discovered halfway through
        the first batch, with albums already deleted from /completed.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    if (Test-PnUsesSavedSession -Config $Config) { return }

    foreach ($key in @('SshHost', 'SshUser')) {
        if ([string]::IsNullOrWhiteSpace([string]$Config[$key])) {
            throw "Config needs $key (or a DownloadSession naming a WinSCP saved session)."
        }
    }

    $hasKey      = -not [string]::IsNullOrWhiteSpace([string]$Config['SshKeyPath'])
    $hasPassword = -not [string]::IsNullOrWhiteSpace([string]$Config['SshPassword'])
    if (-not $hasKey -and -not $hasPassword) {
        throw 'Config needs SshKeyPath (preferred) or SshPassword to authenticate to the Download Server.'
    }
    if ($hasKey -and -not (Test-Path -LiteralPath $Config.SshKeyPath)) {
        throw "SshKeyPath points at '$($Config.SshKeyPath)' but no file is there."
    }

    # Without a pinned host key, SFTP will accept whatever host answers -- which is the
    # whole attack. Bypassing it has to be a deliberate, named choice, never a default.
    $hasFingerprint = -not [string]::IsNullOrWhiteSpace([string]$Config['SshHostKeyFingerprint'])
    $acceptAny      = [bool]$Config['AcceptAnySshHostKey']
    if (-not $hasFingerprint -and -not $acceptAny) {
        throw ("Config needs SshHostKeyFingerprint so the server's identity can be verified. " +
               "Run '.\pn-pipeline.ps1 scan-hostkey' to read it from the server, then paste it in. " +
               "Setting AcceptAnySshHostKey = `$true skips the check and accepts any host that answers.")
    }
    if ($acceptAny -and $hasFingerprint) {
        throw 'Set either SshHostKeyFingerprint or AcceptAnySshHostKey, not both.'
    }
}

function Get-PnSessionSpec {
    <#
        Builds the property bag for WinSCP.SessionOptions as a plain hashtable, so the
        decisions are unit-testable without the assembly or a server. The thin function
        that applies it is the only part that needs WinSCP present.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    if (Test-PnUsesSavedSession -Config $Config) {
        return @{ SavedSession = [string]$Config.DownloadSession }
    }

    $spec = @{
        Protocol              = [string]$Config.SshProtocol
        HostName              = [string]$Config.SshHost
        PortNumber            = [int]$Config.SshPort
        UserName              = [string]$Config.SshUser
        TimeoutInMilliseconds = ([int]$Config.SshTimeoutSeconds * 1000)
    }

    if (-not [string]::IsNullOrWhiteSpace([string]$Config['SshKeyPath'])) {
        $spec['SshPrivateKeyPath'] = [string]$Config.SshKeyPath
    }
    if (-not [string]::IsNullOrWhiteSpace([string]$Config['SshKeyPassphrase'])) {
        $spec['PrivateKeyPassphrase'] = [string]$Config.SshKeyPassphrase
    }
    if (-not [string]::IsNullOrWhiteSpace([string]$Config['SshPassword'])) {
        $spec['Password'] = [string]$Config.SshPassword
    }
    if (-not [string]::IsNullOrWhiteSpace([string]$Config['SshHostKeyFingerprint'])) {
        $spec['SshHostKeyFingerprint'] = [string]$Config.SshHostKeyFingerprint
    }
    if ([bool]$Config['AcceptAnySshHostKey']) {
        $spec['GiveUpSecurityAndAcceptAnySshHostKey'] = $true
    }

    return $spec
}

function Initialize-PnDirectories {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    $keys = @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')

    # Fail with the reason rather than a DriveNotFoundException from inside New-Item.
    # The watcher starts from a logon trigger, so a data drive that has not mounted yet
    # is a real state to land in and needs to say so.
    foreach ($key in $keys) {
        $qualifier = [System.IO.Path]::GetPathRoot($Config[$key])
        if ($qualifier -match '^[A-Za-z]:' -and -not (Test-Path -LiteralPath $qualifier)) {
            throw "Config key ${key} is on drive $qualifier, which is not available. If it is a removable or network drive, wait for it to mount and retry."
        }
    }

    # PnInputDir and PnOutputDir are Platinum Notes' own folders; the pipeline creates
    # them if absent but never assumes it owns their location.
    foreach ($key in $keys) {
        if (-not (Test-Path -LiteralPath $Config[$key])) {
            New-Item -ItemType Directory -Path $Config[$key] -Force | Out-Null
        }
    }
}
