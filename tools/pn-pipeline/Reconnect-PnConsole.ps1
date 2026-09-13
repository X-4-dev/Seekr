<#
.SYNOPSIS
    Move a disconnected RDP session back onto the console, so its desktop keeps rendering.

.DESCRIPTION
    Windows stops rendering a session the moment its RDP client disconnects, and every
    synthetic click then lands nowhere -- the pipeline reports
    "Foreground is: no foreground window at all" and then
    "ADD FOLDER did not open the Browse For Folder dialog".

    `tscon <id> /dest:console` moves the session back to the console, where it renders with
    nobody connected. This finds the disconnected session and does that, so it can be
    triggered automatically instead of remembered.

    MUST RUN AS SYSTEM. An ordinary administrator cannot reassign a session; tscon fails
    with "Access is denied". Register it against event 24 (session disconnected) in
    Microsoft-Windows-TerminalServices-LocalSessionManager/Operational -- see step 10 of
    DEPLOY.md, which has the registration block.

    Doing nothing is the normal outcome: the event fires for every disconnect, including
    ones with no session left to move.

.PARAMETER User
    Only act on this account's session. Bare name or DOMAIN\name; the domain part is
    ignored, since `query user` prints the bare name. Leave unset to take any disconnected
    session -- fine on a single-purpose box, wrong on one with other users.

.EXAMPLE
    .\Reconnect-PnConsole.ps1 -User Administrator -WhatIf
.EXAMPLE
    .\Reconnect-PnConsole.ps1 -User Administrator
#>
[CmdletBinding(SupportsShouldProcess)]
param(
    [string]$User
)

$ErrorActionPreference = 'Stop'

$want = $null
if (-not [string]::IsNullOrWhiteSpace($User)) {
    $want = $User.Split('\')[-1]      # query user prints the bare name, never the domain
}

# MEASURED: `query user` returns exit code 1 even on a completely successful listing, so
# its exit code says nothing and gating on it makes this script a permanent silent no-op.
# Key off the parsed rows instead. With no sessions it writes "No User exists for *" to
# stderr, which is redirected away, leaving nothing on stdout.
$raw = @(& query.exe user 2>$null)
if ($raw.Count -lt 2) {
    Write-Verbose 'no sessions to inspect'
    return
}

#  USERNAME              SESSIONNAME        ID  STATE   IDLE TIME  LOGON TIME
# >administrator         console             1  Active      none   ...
#  administrator                             2  Disc         1:23  ...
#
# SESSIONNAME is blank for a disconnected session, so it is an optional group -- anchored
# to start with a letter so the numeric ID can never be captured as the session name.
$pattern = '^\s*>?(?<user>\S+)\s+(?:(?<sess>[A-Za-z][-\w#]*)\s+)?(?<id>\d+)\s+(?<state>\w+)'

$moved = 0
foreach ($line in ($raw | Select-Object -Skip 1)) {
    if ($line -notmatch $pattern) { continue }
    if ($Matches.state -ne 'Disc') { continue }
    if ($want -and $Matches.user -ne $want) { continue }

    $id = $Matches.id
    Write-Verbose "session $id ($($Matches.user)) is disconnected"
    if ($PSCmdlet.ShouldProcess("session $id ($($Matches.user))", 'tscon /dest:console')) {
        & tscon.exe $id /dest:console
        if ($LASTEXITCODE -ne 0) {
            Write-Warning "tscon failed for session $id (exit $LASTEXITCODE). Are you running as SYSTEM?"
        } else {
            $moved++
        }
    }
}

if ($moved -eq 0) { Write-Verbose 'nothing to move' }
