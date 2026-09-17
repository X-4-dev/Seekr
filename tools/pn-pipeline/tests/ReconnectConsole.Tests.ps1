<#
    Reconnect-PnConsole.ps1: move a DISCONNECTED session back to the console -- and never a
    session that is being reconnected over RDP.

    THE RACE (2026-09-17). The task fires on event 24, session disconnected. Connecting over RDP
    to the account that is on the console TAKES OVER that session: the console side disconnects
    (event 24), and for a moment the session is `Disc` before the RDP connection attaches. The
    script ran at once, saw `Disc`, and tscon'd the session back to the console -- which ended
    the RDP connection that had just been made, with "another user connected to the remote
    computer". The operator could not stay connected to the box.

    So it waits for the session to settle and asks again, holds off while any connection is
    still being set up, and acts only on a session that was disconnected both times. A real
    disconnect stays `Disc`; a takeover is `Active` a few seconds later.

    The queries, tscon and the sleep are injected, so the decisions run here with no RDP at all.
#>

BeforeAll {
    $script:Script = Join-Path $PSScriptRoot '..\Reconnect-PnConsole.ps1'

    $script:UserHeader    = ' USERNAME              SESSIONNAME        ID  STATE   IDLE TIME  LOGON TIME'
    $script:SessionHeader = ' SESSIONNAME       USERNAME                 ID  STATE   TYPE        DEVICE '

    function Get-UserLine {
        param([string]$User, [int]$Id, [string]$State, [switch]$Console)
        if ($State -eq 'Disc') { return (' {0,-21} {1,-18} {2,2}  Disc         1:23  17/09/2026 07:45' -f $User, '', $Id) }
        $sess = if ($Console) { 'console' } else { 'rdp-tcp#12' }
        return ('>{0,-21} {1,-18} {2,2}  Active      none   17/09/2026 07:45' -f $User, $sess, $Id)
    }

    # Runs the real script against a timeline: each Sleep advances to the next step, and every
    # query returns the step it is on. Returns what was moved and what was logged.
    function Invoke-Reconnect {
        param([object[]]$Steps, [string]$User = 'Administrator', [int]$Settle = 20, [int]$MaxWait = 60,
              [int]$MoveResult = 0)
        $state = @{ Step = 0; Moved = (New-Object System.Collections.ArrayList); Slept = 0; MoveResult = $MoveResult }
        # A value neither exit path uses, so a script that falls off the end without exiting
        # is not mistaken for one that exited 0.
        $global:LASTEXITCODE = 7
        $log = Join-Path $TestDrive ('reconnect-' + [guid]::NewGuid().ToString('n').Substring(0, 8) + '.log')
        # Locals, not $script: -- a GetNewClosure() block runs in a new dynamic module and sees
        # only the variables it captured.
        $uh = $script:UserHeader; $sh = $script:SessionHeader
        $at  = { $Steps[[math]::Min($state.Step, $Steps.Count - 1)] }.GetNewClosure()
        & $script:Script -User $User -SettleSeconds $Settle -MaxWaitSeconds $MaxWait -LogPath $log `
            -QueryUser    ({ @($uh) + @((& $at).Users) }.GetNewClosure()) `
            -QuerySession ({ @($sh) + @((& $at).Sessions) }.GetNewClosure()) `
            -MoveToConsole ({ param($id) [void]$state.Moved.Add([int]$id); $state.MoveResult }.GetNewClosure()) `
            -Sleep ({ param($s) $state.Slept += $s; $state.Step++ }.GetNewClosure())
        return [PSCustomObject]@{
            Moved = @($state.Moved); Slept = $state.Slept; Code = $LASTEXITCODE
            Log   = $(if (Test-Path -LiteralPath $log) { Get-Content -LiteralPath $log -Raw } else { '' })
        }
    }
}

Describe 'Reconnect-PnConsole.ps1' {

    It 'leaves alone a session that an RDP connection takes over -- the race that booted the operator' {
        $r = Invoke-Reconnect -Steps @(
            @{ Users = @((Get-UserLine 'administrator' 2 'Disc')); Sessions = @() }
            @{ Users = @((Get-UserLine 'administrator' 2 'Active')); Sessions = @() }
        )
        @($r.Moved).Count | Should -Be 0
        $r.Log  | Should -Match 'reconnected'
        $r.Code | Should -Be 0
    }

    It 'moves a session that is still disconnected after it settles' {
        $r = Invoke-Reconnect -Steps @(
            @{ Users = @((Get-UserLine 'administrator' 2 'Disc')); Sessions = @() }
            @{ Users = @((Get-UserLine 'administrator' 2 'Disc')); Sessions = @() }
        )
        @($r.Moved) | Should -Be @(2)
        $r.Slept    | Should -BeGreaterOrEqual 20
        $r.Log      | Should -Match 'moved session 2'
        $r.Code     | Should -Be 0 -Because 'the task reports LastTaskResult, and a move is a success'
    }

    It 'reports a failed tscon as a failure, since no later event will fix the desktop' {
        $r = Invoke-Reconnect -MoveResult 5 -Steps @(
            @{ Users = @((Get-UserLine 'administrator' 2 'Disc')); Sessions = @() }
            @{ Users = @((Get-UserLine 'administrator' 2 'Disc')); Sessions = @() }
        )
        @($r.Moved) | Should -Be @(2)
        $r.Code     | Should -Be 1
        $r.Log      | Should -Match 'tscon failed for session 2 \(exit 5\)'
    }

    It 'holds off while a NEW connection is being set up, then leaves the reconnected session alone' {
        # A login slower than the settle: the connection appears after the disconnect, so this
        # run waits for it, and the session it attaches to is left alone.
        $connecting = ' rdp-tcp#12                                  5  Conn    wdcon'
        $r = Invoke-Reconnect -Steps @(
            @{ Users = @((Get-UserLine 'administrator' 2 'Disc')); Sessions = @() }
            @{ Users = @((Get-UserLine 'administrator' 2 'Disc')); Sessions = @($connecting) }
            @{ Users = @((Get-UserLine 'administrator' 2 'Active')); Sessions = @() }
        )
        @($r.Moved).Count | Should -Be 0
        $r.Slept          | Should -BeGreaterThan 20 -Because 'it waited past the settle for the new connection'
    }

    It 'a session already being set up when the disconnect arrives does not delay anything' {
        # MEASURED on WIN-21GIN19L4E0, 2026-09-17: a row sits in Conn permanently on a box
        # whose session has been redirected to RDP. Waiting for it meant every disconnect gave
        # up after MaxWaitSeconds and the session was NEVER moved back -- eight runs, eight
        # give-ups, and Platinum Notes clicked at a desktop that was not rendering.
        $stuck = ' console                                      1  Conn'
        $r = Invoke-Reconnect -Steps @(
            @{ Users = @((Get-UserLine 'administrator' 2 'Disc')); Sessions = @($stuck) }
            @{ Users = @((Get-UserLine 'administrator' 2 'Disc')); Sessions = @($stuck) }
        )
        @($r.Moved) | Should -Be @(2)
        $r.Slept    | Should -Be 20 -Because 'the settle only, with no extra waiting'
    }

    It 'moves a still-disconnected session rather than stranding it when the wait runs out' {
        # It used to return here, leaving the session off the console for good. Nobody took it
        # over in all that time, so its own state decides.
        $connecting = ' rdp-tcp#12                                  5  ConnQ   wdcon'
        $r = Invoke-Reconnect -MaxWait 30 -Steps @(
            @{ Users = @((Get-UserLine 'administrator' 2 'Disc')); Sessions = @() }
            @{ Users = @((Get-UserLine 'administrator' 2 'Disc')); Sessions = @($connecting) }
        )
        @($r.Moved) | Should -Be @(2)
        $r.Slept    | Should -BeLessOrEqual 30
        $r.Log      | Should -Match 'still being set up after'
        $r.Log      | Should -Match 'moved session 2'
    }

    It 'ignores the Listen row every RDP host has' {
        $listener = ' rdp-tcp                                 65536  Listen'
        $r = Invoke-Reconnect -Steps @(
            @{ Users = @((Get-UserLine 'administrator' 2 'Disc')); Sessions = @($listener) }
            @{ Users = @((Get-UserLine 'administrator' 2 'Disc')); Sessions = @($listener) }
        )
        @($r.Moved) | Should -Be @(2)
    }

    It 'does not wait at all when nothing is disconnected, but still says it ran' {
        # The log is how "the task fired and had nothing to do" is told apart from "the task
        # never fired" -- the question that made this race so hard to confirm.
        $r = Invoke-Reconnect -Steps @(
            @{ Users = @((Get-UserLine 'administrator' 1 'Active' -Console)); Sessions = @() }
        )
        $r.Slept          | Should -Be 0
        @($r.Moved).Count | Should -Be 0
        $r.Log            | Should -Match 'nothing to do'
    }

    It 'exits 0 when it had nothing to do, as the scheduled task runs it' {
        # `query user` exits 1 even on a good listing, so a successful run used to leave
        # LastTaskResult 1 -- which DEPLOY step 10d tells the operator to read as a failure.
        # Runs the REAL query seams in a child process: no account named this is connected.
        $log = Join-Path $TestDrive 'exitcode.log'
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $script:Script `
            -User 'PnNoSuchAccount' -LogPath $log -SettleSeconds 0 -MaxWaitSeconds 0 | Out-Null
        $LASTEXITCODE | Should -Be 0
    }

    It 'only moves the named account''s session' {
        $r = Invoke-Reconnect -User 'Administrator' -Steps @(
            @{ Users = @((Get-UserLine 'someoneelse' 3 'Disc'), (Get-UserLine 'administrator' 2 'Disc')); Sessions = @() }
            @{ Users = @((Get-UserLine 'someoneelse' 3 'Disc'), (Get-UserLine 'administrator' 2 'Disc')); Sessions = @() }
        )
        @($r.Moved) | Should -Be @(2)
    }

    It 'does not move a session that only became disconnected during the wait' {
        # That disconnect raised its own event 24; the queued run for it does its own settle.
        $r = Invoke-Reconnect -Steps @(
            @{ Users = @((Get-UserLine 'administrator' 2 'Disc'), (Get-UserLine 'administrator' 4 'Active')); Sessions = @() }
            @{ Users = @((Get-UserLine 'administrator' 2 'Active'), (Get-UserLine 'administrator' 4 'Disc')); Sessions = @() }
        )
        @($r.Moved).Count | Should -Be 0
    }
}

Describe 'Where the reconnect log goes' {
    <#
        With the PIPELINE'S OWN LOG (<Root>\logs), so one directory holds both halves of a
        click failure: the watcher's log says ADD FOLDER did not open, this one says whether
        the session was on the console at the time (operator, 2026-09-17).
    #>

    It 'writes into the pipeline log directory named by config.psd1' {
        $box  = Join-Path $TestDrive ('box' + [guid]::NewGuid().ToString('n').Substring(0, 6))
        $root = Join-Path $box 'state-root'
        New-Item -ItemType Directory -Path $box -Force | Out-Null
        "@{ Root = '$root' }" | Set-Content -LiteralPath (Join-Path $box 'config.psd1') -Encoding UTF8
        & $script:Script -User 'PnNoSuchAccount' -ConfigPath (Join-Path $box 'config.psd1') `
            -SettleSeconds 0 -MaxWaitSeconds 0 | Out-Null
        $expected = Join-Path $root 'logs\reconnect-console.log'
        Test-Path -LiteralPath $expected | Should -BeTrue -Because 'it creates the directory if the watcher has not yet'
        Get-Content -LiteralPath $expected -Raw | Should -Match 'nothing to do'
    }

    It 'falls back to beside the script when the config cannot be read' {
        # Standalone by design: it runs as SYSTEM and must work with no config at all.
        & $script:Script -User 'PnNoSuchAccount' -ConfigPath (Join-Path $TestDrive 'nope.psd1') `
            -SettleSeconds 0 -MaxWaitSeconds 0 | Out-Null
        $beside = Join-Path (Split-Path -Parent $script:Script) 'reconnect-console.log'
        Test-Path -LiteralPath $beside | Should -BeTrue
        Remove-Item -LiteralPath $beside -Force -ErrorAction SilentlyContinue
    }
}

Describe 'Register-PnReconnectTask.ps1' {

    It 'queues a second disconnect instead of discarding it' {
        # IgnoreNew dropped an event 24 that arrived while an earlier run was settling. A real
        # disconnect landing then would leave the desktop unrendered until the next one.
        $text = Get-Content -LiteralPath (Join-Path $PSScriptRoot '..\Register-PnReconnectTask.ps1') -Raw
        $text | Should -Match '-MultipleInstances Queue'
        $text | Should -Match "'MultipleInst'\s+\`$x\.Task\.Settings\.MultipleInstancesPolicy\s+'Queue'"
    }
}
