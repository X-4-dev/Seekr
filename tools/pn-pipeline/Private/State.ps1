function Get-PnEnabledPath {
    param([Parameter(Mandatory)][hashtable]$Config)
    return ([System.IO.Path]::Combine($Config.StateDir, 'enabled'))
}

function Get-PnEnabled {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    return (Test-Path -LiteralPath (Get-PnEnabledPath -Config $Config))
}

function Set-PnEnabled {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][bool]$Enabled
    )
    $path = Get-PnEnabledPath -Config $Config
    if ($Enabled) {
        if (-not (Test-Path -LiteralPath $Config.StateDir)) {
            New-Item -ItemType Directory -Path $Config.StateDir -Force | Out-Null
        }
        Set-Content -LiteralPath $path -Value (Get-Date).ToString('o') -Encoding UTF8
    }
    else {
        if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Force }
    }
}

function Get-PnAttemptPath {
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Key
    )
    # Keys contain path separators; flatten them into a single safe file name. The hash
    # suffix keeps two different keys that flatten to the same characters (say
    # 'Artist A\Album' and 'Artist_A\Album') in separate counter files -- a collision
    # would let one album's retry cap silently quarantine another.
    $safe = $Key -replace '[\\/:*?"<>|]', '_'
    if ($safe.Length -gt 80) { $safe = $safe.Substring(0, 80) }

    $md5   = [System.Security.Cryptography.MD5]::Create()
    $bytes = $md5.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($Key))
    $md5.Dispose()
    $hash  = [System.BitConverter]::ToString($bytes).Replace('-', '').Substring(0, 8)

    return ([System.IO.Path]::Combine($Config.StateDir, "attempts-$safe-$hash.psd1"))
}

function Get-PnAttemptTable {
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Key
    )
    $path = Get-PnAttemptPath -Config $Config -Key $Key
    if (-not (Test-Path -LiteralPath $path)) { return @{} }
    try { return (Import-PowerShellDataFile -LiteralPath $path) } catch { return @{} }
}

function Save-PnAttemptTable {
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Key,
        [Parameter(Mandatory)][hashtable]$Table
    )
    if (-not (Test-Path -LiteralPath $Config.StateDir)) {
        New-Item -ItemType Directory -Path $Config.StateDir -Force | Out-Null
    }
    $lines = foreach ($k in $Table.Keys) { "    $k = $([int]$Table[$k])" }
    $body  = "@{`n" + ($lines -join "`n") + "`n}"

    # Atomic for the same reason manifest.json is. Get-PnAttemptTable reads this back
    # through Import-PowerShellDataFile inside a try/catch, so a torn one is not fatal --
    # it is worse than fatal in a quiet way: it parses as nothing, reports zero attempts,
    # and silently resets a retry budget that was counting up towards a quarantine.
    Write-PnFileAtomic -Path (Get-PnAttemptPath -Config $Config -Key $Key) -Content $body
}

function Get-PnAttempt {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Key,
        [Parameter(Mandatory)][string]$Phase
    )
    $t = Get-PnAttemptTable -Config $Config -Key $Key
    if ($t.ContainsKey($Phase)) { return [int]$t[$Phase] }
    return 0
}

function Add-PnAttempt {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Key,
        [Parameter(Mandatory)][string]$Phase
    )
    $t = Get-PnAttemptTable -Config $Config -Key $Key
    $n = 0
    if ($t.ContainsKey($Phase)) { $n = [int]$t[$Phase] }
    $n++
    $t[$Phase] = $n
    Save-PnAttemptTable -Config $Config -Key $Key -Table $t
    return $n
}

function Clear-PnAttempt {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Key
    )
    $path = Get-PnAttemptPath -Config $Config -Key $Key
    if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Force }
}

function Test-PnAnyAttemptRecorded {
    <#
        Has ANYTHING ever failed enough to be counted? One directory listing answers for
        every album at once.

        Test-PnAttemptExceeded costs an MD5 and a Test-Path per album, and the inventory
        path applies it to the WHOLE source rather than to the handful of units a walk
        would have scanned -- 3,000 hashes and stats on every poll to answer "no" 3,000
        times. The state directory is empty on a healthy pipeline, which is the answer for
        all of them.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    if ([string]::IsNullOrWhiteSpace([string]$Config['StateDir']))  { return $false }
    if (-not (Test-Path -LiteralPath $Config.StateDir))             { return $false }
    return (@(Get-ChildItem -LiteralPath $Config.StateDir -Filter 'attempts-*.psd1' -File `
                            -ErrorAction SilentlyContinue).Count -gt 0)
}

function Test-PnAttemptExceeded {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Key,
        [Parameter(Mandatory)][string]$Phase
    )
    return ((Get-PnAttempt -Config $Config -Key $Key -Phase $Phase) -ge [int]$Config.MaxTransientAttempts)
}
