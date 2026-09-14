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
    <#
        $Kind is a NAMESPACE, and it is load-bearing.

        Two different questions are counted here. 'attempt' counts album retries, and
        Test-PnAnyAttemptRecorded below gates a whole expensive filter on whether any of
        them exist -- one directory listing standing in for an MD5 and a Test-Path per
        album across the entire source, on every poll. 'fault' counts unhandled throws per
        phase, for the watcher's backstop.

        Fault counters were first written through this same function, so they landed as
        `attempts-fault_<batch>_<phase>-<hash>.psd1` and matched the `attempts-*.psd1`
        glob. One fault anywhere then told Assemble that album retry records existed, and
        it ran thousands of hashes per poll to answer "no" every time. Correctness was
        never affected -- a fault key cannot match an album key -- which is precisely what
        made it invisible.
    #>
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Key,
        [ValidateSet('attempt','fault')][string]$Kind = 'attempt'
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

    # The hash is over the KEY alone, so the same key in both namespaces differs only by
    # the prefix -- which is what keeps them apart on disk and legible to a human reading
    # the state directory.
    $prefix = if ($Kind -eq 'fault') { 'faults' } else { 'attempts' }
    return ([System.IO.Path]::Combine($Config.StateDir, "$prefix-$safe-$hash.psd1"))
}

function Get-PnAttemptTable {
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Key,
        [ValidateSet('attempt','fault')][string]$Kind = 'attempt'
    )
    $path = Get-PnAttemptPath -Config $Config -Key $Key -Kind $Kind
    if (-not (Test-Path -LiteralPath $path)) { return @{} }
    try { return (Import-PowerShellDataFile -LiteralPath $path) } catch { return @{} }
}

function Save-PnAttemptTable {
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Key,
        [Parameter(Mandatory)][hashtable]$Table,
        [ValidateSet('attempt','fault')][string]$Kind = 'attempt'
    )
    if (-not (Test-Path -LiteralPath $Config.StateDir)) {
        New-Item -ItemType Directory -Path $Config.StateDir -Force | Out-Null
    }
    # Counts are integers; the reserved 'Release' field is a STRING, and writing it with
    # the [int] cast every value used to get would have stored 0 for every release --
    # making all of them look identical, which is the exact bug the field exists to fix.
    $lines = foreach ($k in $Table.Keys) {
        $v = $Table[$k]
        if ($v -is [string]) { "    $k = '$($v -replace "'", "''")'" }
        else                 { "    $k = $([int]$v)" }
    }
    $body  = "@{`n" + ($lines -join "`n") + "`n}"

    # Atomic for the same reason manifest.json is. Get-PnAttemptTable reads this back
    # through Import-PowerShellDataFile inside a try/catch, so a torn one is not fatal --
    # it is worse than fatal in a quiet way: it parses as nothing, reports zero attempts,
    # and silently resets a retry budget that was counting up towards a quarantine.
    Write-PnFileAtomic -Path (Get-PnAttemptPath -Config $Config -Key $Key -Kind $Kind) -Content $body
}

function Resolve-PnAttemptTable {
    <#
        The counter table for this key, AS IT APPLIES TO THIS RELEASE.

        `Artist\Album` is not unique over time, so counts recorded against one release
        must not be read as another's. A table whose stored Release does not match comes
        back empty -- the new release starts at zero, and the old counts are simply
        overwritten the moment it records one of its own.

        With no -Release the table is returned as-is, which is what Ship (keyed on the
        batch id) and the fault counters (keyed on batch|phase) need: those keys are
        already unique and have no release to speak of.
    #>
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Key,
        [ValidateSet('attempt','fault')][string]$Kind = 'attempt',
        [string]$Release
    )
    $t = Get-PnAttemptTable -Config $Config -Key $Key -Kind $Kind
    if ([string]::IsNullOrEmpty($Release)) { return $t }

    # A table written before this field existed has no Release, so it matches nothing and
    # resets once on upgrade -- which clears exactly the stale counters this fixes.
    if ([string]$t['Release'] -ne $Release) { return @{ Release = $Release } }
    return $t
}

function Get-PnAttempt {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Key,
        [Parameter(Mandatory)][string]$Phase,
        [ValidateSet('attempt','fault')][string]$Kind = 'attempt',
        [string]$Release
    )
    $t = Resolve-PnAttemptTable -Config $Config -Key $Key -Kind $Kind -Release $Release
    if ($t.ContainsKey($Phase)) { return [int]$t[$Phase] }
    return 0
}

function Add-PnAttempt {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Key,
        [Parameter(Mandatory)][string]$Phase,
        [ValidateSet('attempt','fault')][string]$Kind = 'attempt',
        [string]$Release
    )
    $t = Resolve-PnAttemptTable -Config $Config -Key $Key -Kind $Kind -Release $Release
    $n = 0
    if ($t.ContainsKey($Phase)) { $n = [int]$t[$Phase] }
    $n++
    $t[$Phase] = $n
    if (-not [string]::IsNullOrEmpty($Release)) { $t['Release'] = $Release }
    # The key itself, because the file name only carries a flattened, truncated copy of it.
    # Clear-PnPullAttempt finds an album's per-stack counters by this field.
    $t['Key'] = $Key
    Save-PnAttemptTable -Config $Config -Key $Key -Table $t -Kind $Kind
    return $n
}

function Get-PnPullAttemptKey {
    <#
        The counter key for an album's PULL attempts, PER STACK.

        One counter file holds one release fingerprint. Keyed on the path alone, two stacks
        holding different releases at one path reset each other's count on every failed
        attempt, so neither ever reached MaxTransientAttempts and the batch stayed transient
        for ever. A success on one stack also cleared the other's count.

        The bare RelPath where a path has only one copy to count: a single-source config
        ('default') and the retry source. Their counters, and the quarantine key built beside
        them, are exactly as before.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][AllowEmptyString()][string]$Source,
        [Parameter(Mandatory)][string]$RelPath
    )
    if ([string]::IsNullOrWhiteSpace($Source) -or $Source -eq 'default' -or $Source -eq $script:PnRetrySource) {
        return $RelPath
    }
    return "pull|$Source|$RelPath"
}

function Clear-PnPullAttempt {
    <#
        Every pull counter for one album path: the path-keyed one and each stack's.

        Found through the Key each counter records (Add-PnAttempt), not a list of stacks: a
        registry-driven config only learns its stacks from Seekr, and `retry -Album` must not
        need the network to clear a counter.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config, [Parameter(Mandatory)][string]$RelPath)
    Clear-PnAttempt -Config $Config -Key $RelPath
    if ([string]::IsNullOrWhiteSpace([string]$Config['StateDir']) -or -not (Test-Path -LiteralPath $Config.StateDir)) { return }
    # Get-PnAttemptPath flattens '|' to '_', so every per-stack pull counter starts 'attempts-pull_'.
    foreach ($f in @(Get-ChildItem -LiteralPath $Config.StateDir -Filter 'attempts-pull_*.psd1' -File -ErrorAction SilentlyContinue)) {
        $table = $null
        try { $table = Import-PowerShellDataFile -LiteralPath $f.FullName } catch { continue }
        $parts = @(([string]$table['Key']) -split '\|', 3)
        if ($parts.Count -eq 3 -and $parts[0] -eq 'pull' -and $parts[2] -ieq $RelPath) {
            Remove-Item -LiteralPath $f.FullName -Force
        }
    }
}

function Clear-PnAttempt {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Key,
        [ValidateSet('attempt','fault')][string]$Kind = 'attempt'
    )
    $path = Get-PnAttemptPath -Config $Config -Key $Key -Kind $Kind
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
        [Parameter(Mandatory)][string]$Phase,
        [ValidateSet('attempt','fault')][string]$Kind = 'attempt',
        [string]$Release
    )
    return ((Get-PnAttempt -Config $Config -Key $Key -Phase $Phase -Kind $Kind -Release $Release) `
            -ge [int]$Config.MaxTransientAttempts)
}
