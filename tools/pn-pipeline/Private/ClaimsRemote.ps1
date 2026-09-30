<#
    The claim operations over a WinSCP-shaped session (anything with ExecuteCommand).
    Every function here composes a Claims.ps1 command, runs it, and parses the reply.

    NO VERDICT IS ASSUMED (spec I7). A reply that does not cover an album -- truncated,
    garbled, or a session that died mid-command -- is asked about again, and anything still
    unknown is reported UNKNOWN, which every caller treats as "not this pipeline's yet".
#>

function Invoke-PnRemoteText {
    [CmdletBinding()]
    param([Parameter(Mandatory)][object]$Session, [Parameter(Mandatory)][string]$Command)
    # Inside the keep-alive: a claim command's verdicts all come at the end, so on a busy
    # host a working command is silent long enough for WinSCP to give up on it.
    return [string](Invoke-PnShellCommand -Session $Session -Command $Command).Output
}

function Invoke-PnRemoteTextSafe {
    # A throw is an answer of nothing, and nothing is handled by the re-check.
    [CmdletBinding()]
    param([Parameter(Mandatory)][object]$Session, [Parameter(Mandatory)][string]$Command)
    try { return (Invoke-PnRemoteText -Session $Session -Command $Command) } catch { return '' }
}

function Get-PnSentinelStatus {
    [CmdletBinding()]
    param([Parameter(Mandatory)][AllowEmptyString()][string]$Output)
    $s = Get-PnClaimSentinel -Output $Output
    $map = @{ PN_NO_ROOT = 'no-root'; PN_XDEV = 'xdev'; PN_OWNER = 'owner'; PN_FRESH = 'fresh'; PN_GONE = 'gone'; PN_OK = 'ok' }
    if ($map.ContainsKey($s.Name)) { return [PSCustomObject]@{ Status = $map[$s.Name]; Detail = $s.Detail } }
    return [PSCustomObject]@{ Status = 'error'; Detail = 'the reply carried no sentinel' }
}

function New-PnClaimResult {
    [CmdletBinding()]
    param([string]$Status = 'ok', [string]$Detail = '')
    return [PSCustomObject]@{ Status = $Status; Detail = $Detail; Verdicts = @{} }
}

function Invoke-PnRemoteSlotState {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][object]$Session, [Parameter(Mandatory)][string]$Root,
        [Parameter(Mandatory)][string]$Name, [Parameter(Mandatory)][string]$BatchId,
        [Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Items
    )
    $out = @{}
    # (Split-PnBatch), NEVER @(Split-PnBatch): it returns ,$list, and @() would wrap that
    # whole list as ONE element -- one iteration over every chunk at once. Measured in 5.1.
    foreach ($chunk in (Split-PnBatch -Items @($Items) -Size 40)) {
        $chunk = @($chunk)
        $text = Invoke-PnRemoteTextSafe -Session $Session -Command (Get-PnSlotStateCommand -Root $Root -Name $Name -BatchId $BatchId -Items $chunk)
        $v = ConvertFrom-PnIndexedVerdict -Output $text -Allowed @('SLOT', 'TOMB', 'ORIGIN', 'NONE') -Count $chunk.Count
        for ($n = 1; $n -le $chunk.Count; $n++) {
            $slot = [string]$chunk[$n - 1].Slot
            if ($v.ContainsKey($n)) { $out[$slot] = $v[$n].Verdict } else { $out[$slot] = 'UNKNOWN' }
        }
    }
    return $out
}

function Invoke-PnRemoteClaim {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][object]$Session, [Parameter(Mandatory)][string]$Root,
        [Parameter(Mandatory)][string]$Name, [Parameter(Mandatory)][string]$Token,
        [Parameter(Mandatory)][string]$BatchId,
        [Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Items
    )
    $res = New-PnClaimResult
    # (Split-PnBatch), NEVER @(Split-PnBatch): it returns ,$list, and @() would wrap that
    # whole list as ONE element -- one iteration over every chunk at once. Measured in 5.1.
    foreach ($chunk in (Split-PnBatch -Items @($Items) -Size 40)) {
        $chunk = @($chunk)
        if ($res.Status -ne 'ok') {
            foreach ($i in $chunk) { $res.Verdicts[[string]$i.Slot] = 'UNKNOWN' }
            continue
        }
        $text = Invoke-PnRemoteTextSafe -Session $Session -Command (Get-PnClaimCommand -Root $Root -Name $Name -Token $Token -BatchId $BatchId -Items $chunk)
        $st = Get-PnSentinelStatus -Output $text
        if (@('no-root', 'xdev', 'owner') -contains $st.Status) {
            $res.Status = $st.Status; $res.Detail = $st.Detail
            foreach ($i in $chunk) { $res.Verdicts[[string]$i.Slot] = 'UNKNOWN' }
            continue
        }
        $v = ConvertFrom-PnIndexedVerdict -Output $text -Allowed @('WON', 'LOST', 'NESTED', 'XDEV', 'COPIED', 'FAILED') -Count $chunk.Count
        $missing = New-Object System.Collections.ArrayList
        for ($n = 1; $n -le $chunk.Count; $n++) {
            if ($v.ContainsKey($n)) { $res.Verdicts[[string]$chunk[$n - 1].Slot] = $v[$n].Verdict }
            else { [void]$missing.Add($chunk[$n - 1]) }
        }
        if ($missing.Count -eq 0) { continue }
        $states = Invoke-PnRemoteSlotState -Session $Session -Root $Root -Name $Name -BatchId $BatchId -Items @($missing)
        foreach ($i in @($missing)) {
            $slot = [string]$i.Slot
            $s = [string]$states[$slot]
            if ($s -eq 'SLOT') { $res.Verdicts[$slot] = 'WON' }
            elseif ($s -eq 'ORIGIN' -or $s -eq 'NONE') { $res.Verdicts[$slot] = 'LOST' }
            else { $res.Verdicts[$slot] = 'UNKNOWN' }
        }
    }
    return $res
}

function Invoke-PnRemoteIndexed {
    <#
        The shape commit, release and fail share: run per 40 slots, retry the uncovered
        ones once (all three commands are idempotent -- a repeated commit answers ALREADY, a
        repeated release or fail answers GONE), then UNKNOWN. -Objects keeps {Verdict;Extra}.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][object]$Session,
        [Parameter(Mandatory)][scriptblock]$Build,
        [Parameter(Mandatory)][AllowEmptyCollection()][string[]]$Slots,
        [Parameter(Mandatory)][string[]]$Allowed,
        [switch]$Objects
    )
    $res = New-PnClaimResult
    foreach ($chunk in (Split-PnBatch -Items @($Slots) -Size 40)) {
        $pending = @($chunk)
        for ($attempt = 1; $attempt -le 2 -and $pending.Count -gt 0; $attempt++) {
            $text = Invoke-PnRemoteTextSafe -Session $Session -Command (& $Build ([string[]]$pending))
            $st = Get-PnSentinelStatus -Output $text
            if ($st.Status -eq 'no-root' -or $st.Status -eq 'xdev') { $res.Status = $st.Status; break }
            $v = ConvertFrom-PnIndexedVerdict -Output $text -Allowed $Allowed -Count $pending.Count
            $next = New-Object System.Collections.ArrayList
            for ($n = 1; $n -le $pending.Count; $n++) {
                $slot = [string]$pending[$n - 1]
                if (-not $v.ContainsKey($n)) { [void]$next.Add($slot); continue }
                if ($Objects) { $res.Verdicts[$slot] = $v[$n] } else { $res.Verdicts[$slot] = $v[$n].Verdict }
            }
            $pending = @($next)
        }
        foreach ($slot in @($pending)) {
            if ($Objects) { $res.Verdicts[[string]$slot] = [PSCustomObject]@{ Verdict = 'UNKNOWN'; Extra = '' } }
            else { $res.Verdicts[[string]$slot] = 'UNKNOWN' }
        }
    }
    return $res
}

function Invoke-PnRemoteReap {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][object]$Session, [Parameter(Mandatory)][string]$Root,
        [Parameter(Mandatory)][string]$Other, [Parameter(Mandatory)][string]$BatchId,
        [int]$Minutes, [int]$ExpireMinutes, [int]$Cap, [bool]$Force
    )
    $text = Invoke-PnRemoteTextSafe -Session $Session -Command (Get-PnReapCommand -Root $Root -Other $Other -BatchId $BatchId `
                -Minutes $Minutes -ExpireMinutes $ExpireMinutes -Cap $Cap -Force:$Force)
    $st = Get-PnSentinelStatus -Output $text
    $freed = [long]0
    if ($text -match '(^|\n)FREED\|(\d+)') { $freed = [long]$Matches[2] }
    return [PSCustomObject]@{
        Status     = $st.Status
        Released   = @(ConvertFrom-PnKeyedVerdict -Output $text -Allowed @('RELEASED', 'GONE', 'STUCK', 'NOREL'))
        FreedBytes = $freed
        Expired    = ($text -match '(^|\n)EXPIRED\s*(\n|$)') }
}

function Invoke-PnRemoteReconcile {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][object]$Session, [Parameter(Mandatory)][string]$Root,
        [Parameter(Mandatory)][string]$Name, [Parameter(Mandatory)][string]$Token, [int]$Cap
    )
    $text = Invoke-PnRemoteTextSafe -Session $Session -Command (Get-PnReconcileCommand -Root $Root -Name $Name -Token $Token -Cap $Cap)
    $st = Get-PnSentinelStatus -Output $text
    return [PSCustomObject]@{
        Status   = $st.Status
        Detail   = $st.Detail
        Batches  = @(ConvertFrom-PnKeyedVerdict -Output $text -Allowed @('BATCH') | ForEach-Object { $_.Key })
        Released = @(ConvertFrom-PnKeyedVerdict -Output $text -Allowed @('RELEASED', 'GONE', 'STUCK', 'NOREL'))
        Left     = @(ConvertFrom-PnKeyedVerdict -Output $text -Allowed @('LEFT') | ForEach-Object { $_.Key }) }
}

function Invoke-PnRemoteExpireFailed {
    [CmdletBinding()]
    param([Parameter(Mandatory)][object]$Session, [Parameter(Mandatory)][string]$Root, [Parameter(Mandatory)][int]$Days)
    $text = Invoke-PnRemoteTextSafe -Session $Session -Command (Get-PnExpireFailedCommand -Root $Root -Days $Days)
    $rels = @{}
    foreach ($line in @($text -split "`r?`n")) {
        $p = $line.Split('|', 3)
        if ($p[0] -ceq 'REL' -and $p.Count -eq 3) {
            if (-not $rels.ContainsKey($p[1])) { $rels[$p[1]] = New-Object System.Collections.ArrayList }
            [void]$rels[$p[1]].Add($p[2])
        }
    }
    $expired = foreach ($line in @($text -split "`r?`n")) {
        $p = $line.Split('|')
        if ($p[0] -ceq 'EXPIRED' -and $p.Count -eq 4) {
            $n = 0; $b = [long]0
            [void][int]::TryParse($p[2].Trim(), [ref]$n); [void][long]::TryParse($p[3].Trim(), [ref]$b)
            $r = @()
            if ($rels.ContainsKey($p[1])) { $r = @($rels[$p[1]]) }
            [PSCustomObject]@{ Date = $p[1]; Count = $n; Bytes = $b; RelPaths = $r }
        }
    }
    return [PSCustomObject]@{ Status = (Get-PnSentinelStatus -Output $text).Status; Expired = @($expired) }
}

function Invoke-PnRemoteCleanup {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][object]$Session, [Parameter(Mandatory)][string]$Root,
        [Parameter(Mandatory)][string]$Name, [Parameter(Mandatory)][string]$BatchId,
        [AllowEmptyCollection()][string[]]$Done = @(), [AllowEmptyCollection()][string[]]$Keep = @(), [int]$Cap = 20
    )
    $text = Invoke-PnRemoteTextSafe -Session $Session -Command (Get-PnClaimCleanupCommand -Root $Root -Name $Name -BatchId $BatchId `
                -Done $Done -Keep $Keep -Cap $Cap)
    return [PSCustomObject]@{
        Status   = (Get-PnSentinelStatus -Output $text).Status
        Cleared  = @(ConvertFrom-PnKeyedVerdict -Output $text -Allowed @('CLEARED') | ForEach-Object { $_.Key })
        Left     = @(ConvertFrom-PnKeyedVerdict -Output $text -Allowed @('LEFT') | ForEach-Object { $_.Key })
        Released = @(ConvertFrom-PnKeyedVerdict -Output $text -Allowed @('RELEASED', 'GONE', 'STUCK', 'NOREL'))
        Removed  = ($text -match '(^|\n)REMOVED\s*(\n|$)') }
}
