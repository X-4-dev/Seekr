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

    WAIT, THEN LOOK AGAIN -- THE RACE THIS USED TO LOSE (2026-09-17). Connecting over RDP to
    the account that is on the console TAKES OVER that session. The console side disconnects,
    which raises the same event 24, and for a moment the session is `Disc` before the RDP
    connection attaches to it. Acting at once saw `Disc` and tscon'd the session straight back
    to the console, ending the connection that had just been made: "another user connected to
    the remote computer", every time the timing lined up. So:

      1. Note which of the account's sessions are disconnected. None: done, no waiting.
      2. Wait -SettleSeconds.
      3. While any connection is still being set up (a session in Conn, ConnQ or Init), keep
         waiting, up to -MaxWaitSeconds in all. Still connecting then: leave everything alone.
         A connection that never completes never took the session over either.
      4. Move only the sessions that were disconnected at step 1 AND still are. A real
         disconnect stays `Disc`; a takeover is `Active` by now.

    A session that becomes disconnected during the wait raised its own event 24, and the task
    QUEUES that run (Register-PnReconnectTask.ps1), so it gets its own settle rather than being
    dropped.

    Every decision is appended to -LogPath, because this runs hidden as SYSTEM and was otherwise
    impossible to tell apart from not running at all.

.PARAMETER User
    Only act on this account's session. Bare name or DOMAIN\name; the domain part is
    ignored, since `query user` prints the bare name. Leave unset to take any disconnected
    session -- fine on a single-purpose box, wrong on one with other users.

.PARAMETER SettleSeconds
    How long to wait after the disconnect before judging it. An RDP takeover attaches within a
    few seconds; this is how long the desktop may go unrendered after a real disconnect.

.PARAMETER MaxWaitSeconds
    The longest to wait in all while a connection is still being set up.

.PARAMETER LogPath
    Where decisions are appended. Default: reconnect-console.log in the pipeline's own log
    directory (<Root>\logs, read from config.psd1 beside this script), so the two logs sit
    together. If the config cannot be read -- this script is standalone and must still work
    without it -- it falls back to beside this script.

.PARAMETER ConfigPath
    The config to read Root from. Default: config.psd1 beside this script.

.EXAMPLE
    .\Reconnect-PnConsole.ps1 -User Administrator -WhatIf
.EXAMPLE
    .\Reconnect-PnConsole.ps1 -User Administrator
#>
[CmdletBinding(SupportsShouldProcess)]
param(
    [string]$User,
    [ValidateRange(0, 600)][int]$SettleSeconds = 20,
    [ValidateRange(0, 3600)][int]$MaxWaitSeconds = 120,
    [string]$LogPath,
    [string]$ConfigPath,
    # Seams for the tests. Each defaults to the real command.
    [scriptblock]$QueryUser,
    [scriptblock]$QuerySession,
    [scriptblock]$MoveToConsole,
    [scriptblock]$Sleep
)

$ErrorActionPreference = 'Stop'

# Defaults here, not in param(): $PSScriptRoot is empty while param() defaults are evaluated
# under -File, which is exactly how the scheduled task runs this.
if ([string]::IsNullOrWhiteSpace($ConfigPath)) { $ConfigPath = Join-Path $PSScriptRoot 'config.psd1' }
if ([string]::IsNullOrWhiteSpace($LogPath)) {
    # WITH THE PIPELINE'S OWN LOG (<Root>\logs), so one directory holds the whole story of a
    # batch: the watcher's log says the click failed, this one says whether the session was on
    # the console at the time. Read straight from the psd1 -- this script is standalone, runs as
    # SYSTEM, and must not depend on the module being importable -- and fall back to beside
    # itself if the config cannot be read.
    $LogPath = Join-Path $PSScriptRoot 'reconnect-console.log'
    try {
        if ([System.IO.File]::Exists($ConfigPath)) {
            $root = [string](Import-PowerShellDataFile -LiteralPath $ConfigPath -ErrorAction Stop)['Root']
            if (-not [string]::IsNullOrWhiteSpace($root)) {
                $LogPath = [System.IO.Path]::Combine($root, 'logs', 'reconnect-console.log')
            }
        }
    }
    catch { }   # A config that will not load is the watcher's problem to report, not this one's.
}
# MEASURED: `query user` / `query session` return exit code 1 even on a completely successful
# listing, so their exit codes say nothing. Key off the parsed rows instead. With no sessions
# they write to stderr, which is redirected away, leaving nothing on stdout.
if (-not $QueryUser)     { $QueryUser     = { @(& query.exe user 2>$null) } }
if (-not $QuerySession)  { $QuerySession  = { @(& query.exe session 2>$null) } }
if (-not $MoveToConsole) { $MoveToConsole = { param($id) & tscon.exe $id /dest:console; $LASTEXITCODE } }
if (-not $Sleep)         { $Sleep         = { param($s) Start-Sleep -Seconds $s } }

function Write-ReconnectLog {
    param([string]$Message)
    # NEVER throws: a log that cannot be written must not stop the session being moved.
    try {
        $dir = [System.IO.Path]::GetDirectoryName($LogPath)
        if ($dir -and -not [System.IO.Directory]::Exists($dir)) {
            New-Item -ItemType Directory -Path $dir -Force -ErrorAction Stop | Out-Null
        }
        if ((Test-Path -LiteralPath $LogPath) -and (Get-Item -LiteralPath $LogPath).Length -gt 256KB) {
            Move-Item -LiteralPath $LogPath -Destination "$LogPath.old" -Force
        }
        Add-Content -LiteralPath $LogPath -Value ('{0}  {1}' -f (Get-Date).ToString('yyyy-MM-dd HH:mm:ss'), $Message) -Encoding UTF8
    }
    catch { }
    Write-Verbose $Message
}

$want = $null
if (-not [string]::IsNullOrWhiteSpace($User)) {
    $want = $User.Split('\')[-1]      # query user prints the bare name, never the domain
}

function Get-DisconnectedSession {
    #  USERNAME              SESSIONNAME        ID  STATE   IDLE TIME  LOGON TIME
    # >administrator         console             1  Active      none   ...
    #  administrator                             2  Disc         1:23  ...
    #
    # SESSIONNAME is blank for a disconnected session, so it is an optional group -- anchored
    # to start with a letter so the numeric ID can never be captured as the session name.
    $pattern = '^\s*>?(?<user>\S+)\s+(?:(?<sess>[A-Za-z][-\w#]*)\s+)?(?<id>\d+)\s+(?<state>\w+)'
    $out = @{}
    foreach ($line in @(& $QueryUser | Select-Object -Skip 1)) {
        if ($line -notmatch $pattern) { continue }
        if ($Matches.state -ne 'Disc') { continue }
        if ($want -and $Matches.user -ne $want) { continue }
        $out[[int]$Matches.id] = [string]$Matches.user
    }
    return $out
}

function Get-ConnectingSessionId {
    # The ids of sessions being set up: Conn, ConnQ or Init. The rdp-tcp Listen row every RDP
    # host has is not one, and neither is a session already attached.
    #
    # ONLY A NEW ONE MEANS ANYTHING, which is why this returns ids rather than a yes/no.
    # MEASURED 2026-09-17 on WIN-21GIN19L4E0: a row sits in Conn permanently on a box whose
    # session has been redirected to RDP -- so "is anything connecting?" was true on every
    # run, every disconnect waited the full MaxWaitSeconds, and the session was never moved
    # back. Eight runs, eight give-ups, and Platinum Notes had no rendering desktop to click
    # on for hours. A connection that was already there when the disconnect arrived is not
    # the connection that caused it.
    $out = @{}
    foreach ($line in @(& $QuerySession | Select-Object -Skip 1)) {
        if ($line -match '\s(?<id>\d+)\s+(ConnQ|Conn|Init)(\s|$)') { $out[[int]$Matches.id] = $true }
    }
    return $out
}

# EXIT 0 EXPLICITLY, on every path. `query user` exits 1 even on a perfectly good listing
# (see above), so without this a successful run left $LASTEXITCODE 1 behind and the task
# reported LastTaskResult 1 -- which is what DEPLOY step 10d tells an operator to check.
$before = Get-DisconnectedSession
if ($before.Count -eq 0) {
    # Logged, not merely verbose: this is how "the task fired and had nothing to do" is told
    # apart from "the task never fired", which is the question the log exists to answer.
    Write-ReconnectLog 'disconnect seen, but no disconnected session for this account; nothing to do'
    exit 0
}
$ids = ((@($before.Keys) | Sort-Object) -join ', ')
# Taken BEFORE the wait: anything connecting now was already connecting when the disconnect
# arrived, so it is not what this run has to wait for.
$connectingBefore = Get-ConnectingSessionId
Write-ReconnectLog "disconnect seen: session(s) $ids; waiting ${SettleSeconds}s before judging"

$waited = 0
if ($SettleSeconds -gt 0) { & $Sleep $SettleSeconds; $waited = $SettleSeconds }
while ($true) {
    $new = @(@((Get-ConnectingSessionId).Keys) | Where-Object { -not $connectingBefore.ContainsKey($_) })
    if ($new.Count -eq 0) { break }
    if ($waited -ge $MaxWaitSeconds) {
        # NEVER STRAND THE DESKTOP. This used to return, leaving a disconnected session off
        # the console for good -- the desktop stopped rendering and every Platinum Notes click
        # landed nowhere. A session still disconnected after all this waiting was taken over
        # by nobody, so moving it is right; the check below is still what decides.
        Write-ReconnectLog ("session(s) $($new -join ', ') still being set up after ${waited}s; " +
                            "judging session(s) $ids on their own state instead of waiting longer")
        break
    }
    $step = [math]::Min(5, $MaxWaitSeconds - $waited)
    & $Sleep $step
    $waited += $step
}

$after = Get-DisconnectedSession
$moved = 0; $failed = 0
foreach ($id in @($before.Keys | Sort-Object)) {
    if (-not $after.ContainsKey($id)) {
        # The takeover: the session was only disconnected on its way to an RDP client. Moving
        # it now is what ended the operator's connection.
        Write-ReconnectLog "session $id ($($before[$id])) was reconnected during the wait; left alone"
        continue
    }
    if ($PSCmdlet.ShouldProcess("session $id ($($before[$id]))", 'tscon /dest:console')) {
        $code = & $MoveToConsole $id
        if ([int]$code -ne 0) {
            $failed++
            Write-ReconnectLog "tscon failed for session $id (exit $code). Is this running as SYSTEM?"
            Write-Warning "tscon failed for session $id (exit $code). Are you running as SYSTEM?"
        }
        else {
            Write-ReconnectLog "moved session $id ($($before[$id])) to the console after ${waited}s disconnected"
            $moved++
        }
    }
}

if ($moved -eq 0) { Write-Verbose 'nothing to move' }
# A tscon that failed is the one outcome worth a non-zero LastTaskResult: the desktop is not
# rendering and no later event is coming to fix it.
if ($failed -gt 0) { exit 1 }
exit 0
