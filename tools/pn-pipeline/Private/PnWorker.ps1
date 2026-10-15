function Wait-PnOutput {
    <#
        SettleSeconds is not a nicety. A file appears in the directory listing the
        instant Platinum Notes creates it, long before it has finished writing it, so
        "the expected number of files exist" is NOT the same as "the batch is done".

        Measured 2026-08-21: returning on count alone let Ship run against the last
        track while PN still held it open. The copy failed and the album needed a retry
        -- and had it instead landed a moment later, a TRUNCATED file would have copied
        cleanly, passed size-for-size verification against its own truncated source,
        shipped, and been deleted by Housekeep. So completion requires the output set to
        stop changing for a settle window.

        RULE 4 (2.53.0): BY NAME, NOT BY COUNT. -ExpectedKeys names every output the
        handover can produce (Get-PnExpectedOutputKey). Completion is every key present and
        the set stable; an output whose key is not expected returns 'unexpected' at once.
        A count reached 1371 on a lost batch's strays on 2026-10-14 and called it complete.
        -ExpectedCount remains for callers that cannot name the outputs.

        THE DISK BRAKE (2.53.0, spec 3.3). With -Brake, every poll asks Check. Below the floor
        PN is paused (Invoke-PnBrakePause) and the wait goes on PAUSED: it heartbeats, keeps the
        stop's hourly reminder going (Hold), and its stall and ceiling clocks stop -- a pause is
        not a stall and does not spend PnBatchCeilingHours. At floor + 5 GB it clicks START
        again (Release). Every output already present completes the batch even while paused.
    #>
    [CmdletBinding()]
    param(
        [int]$ExpectedCount = -1,
        [Parameter(Mandatory)][int]$StallTimeoutSeconds,
        [Parameter(Mandatory)][int]$CeilingMinutes,
        [Parameter(Mandatory)][scriptblock]$ListFiles,
        [Parameter(Mandatory)][scriptblock]$GetNow,
        [int]$SettleSeconds = 15,
        # Called once per poll. The process phase is silent for as long as
        # PnBatchCeilingHours allows, so without this a healthy Platinum Notes run would
        # look exactly like a hung watcher to anything watching the heartbeat.
        [scriptblock]$OnPoll,
        [string[]]$ExpectedKeys = $null,
        # Outputs that are the batch's own but were not handed over -- ADD FOLDER masters the
        # whole inbox, including an album Stage quarantined for MAX_PATH, whose input stays
        # there until Housekeep. Neither a stray nor required for completion.
        [string[]]$AllowedKeys = $null,
        [string]$OutputRoot = '',
        # @{ Check; Click; Kill; Record; Hold; Release; Log }, all plain scriptblocks or
        # closures that call nothing module-private. $null: no brake.
        [hashtable]$Brake = $null,
        # The brake paused PN before this watcher started (ProcessBatch decides).
        [switch]$StartPaused,
        # After a pause click, a NEW output name within this window means PN did not pause.
        [int]$BrakeVerifySeconds = 120
    )
    if ($null -eq $ExpectedKeys -and $ExpectedCount -lt 0) { throw 'Wait-PnOutput needs -ExpectedKeys or -ExpectedCount.' }
    $expected   = $null
    $rootPrefix = ''
    if ($null -ne $ExpectedKeys) {
        $expected = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
        foreach ($k in $ExpectedKeys) { [void]$expected.Add([string]$k) }
        $allowed = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
        foreach ($k in @($AllowedKeys)) { if ($k) { [void]$allowed.Add([string]$k) } }
        # Resolved ONCE: a poll lists every output, and resolving the root per file would
        # cost a Get-Item each -- thousands a poll on a full batch.
        $rootPrefix = (Resolve-PnDirectoryPath -Path $OutputRoot) + '\'
    }

    $start         = & $GetNow
    $lastProgress  = $start
    $lastSignature = ''
    $stableSince   = $null
    $paused        = [bool]$StartPaused
    $pausedSince   = $null
    if ($paused) { $pausedSince = $start }
    $resumeFails   = 0

    $polls = 0
    while ($true) {
        if ($OnPoll) {
            # The FIRST call is unguarded, every later one is not: a structurally broken
            # callback fails loudly at startup, a transient one never sinks a working batch.
            $polls++
            if ($polls -eq 1) { & $OnPoll }
            else { try { & $OnPoll } catch { } }
        }

        $files = @(& $ListFiles)
        $now   = & $GetNow

        # Progress is either a new file appearing or an existing one growing.
        $signature = (($files | Sort-Object Name | ForEach-Object { "$($_.Name):$($_.Length)" }) -join '|')
        if ($signature -ne $lastSignature) {
            $lastSignature = $signature
            $lastProgress  = $now
            $stableSince   = $null
        }
        elseif ($null -eq $stableSince) {
            $stableSince = $now
        }

        $allPresent = $false
        if ($null -ne $expected) {
            $seen  = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
            $stray = New-Object System.Collections.ArrayList
            foreach ($f in $files) {
                $full = [string]$f.FullName
                if (-not $full.StartsWith($rootPrefix, [StringComparison]::OrdinalIgnoreCase)) { [void]$stray.Add($full); continue }
                $rel = $full.Substring($rootPrefix.Length)
                $key = ConvertTo-PnOutputKey -RelativePath $rel
                if ($expected.Contains($key)) { [void]$seen.Add($key) }
                elseif (-not $allowed.Contains($key)) { [void]$stray.Add($rel) }
            }
            if ($stray.Count -gt 0) {
                return [PSCustomObject]@{ Completed = $false; Reason = 'unexpected'
                                          Unexpected = @($stray | Select-Object -First 5); UnexpectedCount = $stray.Count }
            }
            $allPresent = ($seen.Count -ge $expected.Count)
        }
        else {
            $allPresent = ($files.Count -ge $ExpectedCount)
        }

        if ($null -ne $Brake) {
            $bs = & $Brake.Check
            if (-not $paused -and [bool]$bs.Below) {
                $how = Invoke-PnBrakePause -Brake $Brake -State $bs -ListFiles $ListFiles -GetNow $GetNow `
                           -OnPoll $OnPoll -VerifySeconds $BrakeVerifySeconds
                if ($how -eq 'killed') {
                    return [PSCustomObject]@{ Completed = $false; Reason = 'brake-killed'; Volume = [string]$bs.Volume }
                }
                $paused      = $true
                $pausedSince = & $GetNow
                continue
            }
            if ($paused -and [bool]$bs.Released) {
                $clicked = $true
                try { & $Brake.Click }
                catch {
                    $clicked = $false
                    $resumeFails++
                    & $Brake.Log 'WARN' ("the resume click failed ($resumeFails of 3): $($_.Exception.Message); " +
                                         'the brake stays on and the next poll tries again')
                    if ($resumeFails -ge 3) {
                        return [PSCustomObject]@{ Completed = $false; Reason = 'brake-resume-failed'; Volume = [string]$bs.Volume }
                    }
                }
                if ($clicked) {
                    $resumed = & $GetNow
                    # THE CLOCKS PICK UP WHERE THEY STOPPED: the pause is taken out of both.
                    $start        = $start + ($resumed - $pausedSince)
                    $lastProgress = $resumed
                    $stableSince  = $null
                    $paused       = $false
                    $pausedSince  = $null
                    $resumeFails  = 0
                    & $Brake.Record $false $bs
                    & $Brake.Release
                    & $Brake.Log 'INFO' ("space recovered ({0} has {1:n1}GB free): clicked START; Platinum Notes resumes its queue" -f
                                         $bs.Volume, ([double]$bs.FreeBytes / 1GB))
                    continue
                }
            }
            elseif ($paused) { & $Brake.Hold $bs }
        }

        if ($allPresent) {
            if ($SettleSeconds -le 0) {
                return [PSCustomObject]@{ Completed = $true; Reason = 'complete' }
            }
            if ($null -ne $stableSince -and ($now - $stableSince).TotalSeconds -ge $SettleSeconds) {
                return [PSCustomObject]@{ Completed = $true; Reason = 'complete' }
            }
            # Every file is present but at least one is still growing. That is not a
            # stall, so fall through to the ceiling check only.
        }
        elseif (-not $paused -and ($now - $lastProgress).TotalSeconds -ge $StallTimeoutSeconds) {
            return [PSCustomObject]@{ Completed = $false; Reason = 'stalled' }
        }

        # PAUSED BY THE BRAKE: no stall and no ceiling while it holds Platinum Notes.
        if ($paused) { continue }
        if (($now - $start).TotalMinutes -ge $CeilingMinutes) {
            return [PSCustomObject]@{ Completed = $false; Reason = 'ceiling' }
        }
    }
}

function Invoke-PnBrakePause {
    <#
        Pauses Platinum Notes for the disk brake and proves it paused (spec 3.3 steps 1-3).

        START IS A TOGGLE: a click that pauses a running PN would RESUME a paused one, so a
        second click is made only on evidence the first did not take.

        THE EVIDENCE IS A NEW OUTPUT, NOT GROWTH. A file still growing after the click is
        tolerated (MEASURED 2026-10-15 on PN 10.5: the pause FREEZES the track in flight at
        "Processing 1" and finishes it after the resume click; it does not run it to the end
        first -- but a build that did would pass this check too); an output that did not exist at the click means
        PN went on to the next track. COMPARED BY OUTPUT KEY OF THE FULL PATH, never by bare
        name: the in-flight track's '01_pn.mp3.tmp' becoming '01_pn.mp3' is the same track
        finishing (a bare-name test read it as "did not pause", and the second click RESUMED
        the PN the first had paused), and '01_pn.mp3' in another album's folder is a new
        track (a bare-name test missed it and believed a running PN paused).

        A click that throws twice, or two clicks PN ignores, and PN is CLOSED: protecting the
        disk outranks keeping its queue. The batch is handed over again once there is space,
        and PN skips every track whose output exists.

        Returns 'paused' or 'killed'.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Brake,
        [Parameter(Mandatory)][object]$State,
        [Parameter(Mandatory)][scriptblock]$ListFiles,
        [Parameter(Mandatory)][scriptblock]$GetNow,
        [scriptblock]$OnPoll,
        [int]$VerifySeconds = 120
    )
    # RECORDED FIRST: a watcher killed between the click and the record would restart into
    # a paused PN it knew nothing about, and hand the batch over on top of it.
    & $Brake.Record $true $State
    & $Brake.Hold $State
    & $Brake.Log 'WARN' ("disk brake: {0} has {1:n1}GB free; clicking START to pause Platinum Notes with its queue intact" -f
                         $State.Volume, ([double]$State.FreeBytes / 1GB))
    $names = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($f in @(& $ListFiles)) { [void]$names.Add((Get-PnBrakeOutputId -File $f)) }

    # $pauseClick, not $attempt: Wait-PnProcessingStarted's loop is `foreach ($attempt in 1..2)`
    # too, and a mutation anchor must match exactly one line in this file.
    foreach ($pauseClick in 1..2) {
        try { & $Brake.Click }
        catch {
            & $Brake.Log 'WARN' "pause click $pauseClick of 2 failed: $($_.Exception.Message)"
            continue
        }
        $t0    = & $GetNow
        $moved = ''
        while (-not $moved -and ((& $GetNow) - $t0).TotalSeconds -lt $VerifySeconds) {
            if ($OnPoll) { try { & $OnPoll } catch { } }
            foreach ($f in @(& $ListFiles)) {
                if (-not $names.Contains((Get-PnBrakeOutputId -File $f))) { $moved = [string]$f.Name; break }
            }
        }
        if (-not $moved) {
            & $Brake.Log 'INFO' "Platinum Notes paused: no new output for ${VerifySeconds}s after pause click $pauseClick"
            return 'paused'
        }
        & $Brake.Log 'WARN' "Platinum Notes started '$moved' after pause click $pauseClick, so it did not pause"
        foreach ($f in @(& $ListFiles)) { [void]$names.Add((Get-PnBrakeOutputId -File $f)) }
    }
    & $Brake.Log 'ERROR' ('Platinum Notes would not pause; closing it. Protecting the disk outranks keeping its queue: ' +
                         'the batch is handed over again once space recovers, and PN skips what it already mastered')
    $null = & $Brake.Kill
    return 'killed'
}

function Get-PnBrakeOutputId {
    <#
        One output's identity for Invoke-PnBrakePause: the output key of its FULL path, so a
        track's temporary and its finished file are one output, and the same file name in two
        album folders is two. Falls back to the bare name for a listing without FullName.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][object]$File)
    $p = [string]$File.FullName
    if ([string]::IsNullOrEmpty($p)) { $p = [string]$File.Name }
    return (ConvertTo-PnOutputKey -RelativePath $p)
}

function ConvertTo-PnOutputKey {
    <#
        An output's identity (2.53.0, rule 4), from its path relative to the output root: up
        to and including the LAST '_pn' of its name, lower-cased. 'A\B\01_pn.mp3',
        'A\B\01_pn.flac' and PN's own 'A\B\01_pn.mp3.tmp' are one key: the extension PN writes
        is not the pipeline's to predict, and its temporary is not an unexpected output.
        Pure string work: Wait-PnOutput calls it for every output on every poll.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$RelativePath)
    $cut  = $RelativePath.LastIndexOf('\')
    $dir  = ''
    $name = $RelativePath
    if ($cut -ge 0) { $dir = $RelativePath.Substring(0, $cut + 1); $name = $RelativePath.Substring($cut + 1) }
    $i = $name.LastIndexOf('_pn', [StringComparison]::OrdinalIgnoreCase)
    if ($i -ge 0) { $name = $name.Substring(0, $i + 3) }
    return ($dir + $name).ToLowerInvariant()
}

function Get-PnOutputKey {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Root,
        [Parameter(Mandatory)][string]$Path
    )
    return (ConvertTo-PnOutputKey -RelativePath (Get-PnRelativePath -Root $Root -Path $Path))
}

function Get-PnExpectedOutputKey {
    <#
        The key PN's output for one INPUT will have. PN mirrors the input tree and writes
        '<name>_pn<ext>' -- Get-PnProspectiveOutputLength's naming, extension by
        Get-PnNameExtension.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$InputRoot,
        [Parameter(Mandatory)][string]$Path
    )
    return (ConvertTo-PnExpectedOutputKey -RelativePath (Get-PnRelativePath -Root $InputRoot -Path $Path))
}

function ConvertTo-PnExpectedOutputKey {
    <#
        Get-PnExpectedOutputKey's string work, from a path ALREADY RELATIVE to the input
        root. ProcessBatch resolves the root once and calls this per file: going through
        Get-PnRelativePath costs a Get-Item per file, thousands per handover.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$RelativePath)
    $rel  = $RelativePath
    $dir  = [System.IO.Path]::GetDirectoryName($rel)
    $name = [System.IO.Path]::GetFileName($rel)
    $ext  = Get-PnNameExtension -Name $name
    $base = $name
    if ($ext) { $base = $name.Substring(0, $name.Length - $ext.Length) }
    $stem = "${base}_pn"
    if ([string]::IsNullOrEmpty($dir)) { return $stem.ToLowerInvariant() }
    return ([System.IO.Path]::Combine($dir, $stem)).ToLowerInvariant()
}

function Test-PnFileReady {
    <#
        True when the file can be opened with no sharing, i.e. nothing else still has
        it open for writing. Belt and braces behind Wait-PnOutput's settle window.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Path)

    try {
        $fs = [System.IO.File]::Open($Path, [System.IO.FileMode]::Open,
                                     [System.IO.FileAccess]::Read, [System.IO.FileShare]::None)
        $fs.Close()
        return $true
    }
    catch { return $false }
}

function Wait-PnOutputsReady {
    <#
        Bounded wait until every produced output is closed. Cheap insurance before
        Collect and Ship start copying them around.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$OutputRoot,
        [int]$TimeoutSeconds = 120
    )

    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        $busy = @(Get-ChildItem -LiteralPath $OutputRoot -File -Recurse -Filter '*_pn.*' -ErrorAction SilentlyContinue |
                  Where-Object { -not (Test-PnFileReady -Path $_.FullName) })
        if ($busy.Count -eq 0) { return $true }
        Start-Sleep -Seconds 3
    }
    return $false
}

function Wait-PnDialogOpen {
    <#
        Clicks, waits for a dialog, and clicks again if it never appeared.

        A missed click and a slow-to-open dialog are indistinguishable from outside, and a
        cold Platinum Notes produces the first: the window exists and the named pipe is up
        before the UI is actually ready to take input. START has always re-clicked once via
        Wait-PnProcessingStarted; ADD FOLDER threw on the first miss, and because the batch
        has already been pulled by then -- and its source deleted -- that cost a whole
        batch on the first real run (2026-08-23).

        FindDialog is expected to do its own waiting between polls, the same convention
        Wait-PnOutput uses for ListFiles, so this stays testable with a fake clock.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][scriptblock]$Click,
        [Parameter(Mandatory)][scriptblock]$FindDialog,
        [Parameter(Mandatory)][scriptblock]$GetNow,
        [int]$TimeoutSeconds = 20,
        [int]$Attempts = 2
    )

    foreach ($attempt in 1..$Attempts) {
        & $Click
        $start = & $GetNow
        while (((& $GetNow) - $start).TotalSeconds -lt $TimeoutSeconds) {
            $h = & $FindDialog
            if ($null -ne $h -and $h -ne [IntPtr]::Zero) {
                return [PSCustomObject]@{ Handle = $h; Attempts = $attempt }
            }
        }
    }
    return [PSCustomObject]@{ Handle = [IntPtr]::Zero; Attempts = $Attempts }
}

function Invoke-PnAddFolder {
    <#
        Drives ADD FOLDER, which is the only entry point that makes Platinum Notes
        mirror its input tree into its output tree. Everything downstream -- Collect's
        <PnOutputDir>\<relpath>\ lookup, per-album namespacing, the non-audio ride-along
        -- depends on this rather than on the pipe.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Path,
        [int]$DialogTimeoutSeconds = 20,
        # For the log. Optional so Test-PnHandover.ps1 and a console can call this bare.
        [hashtable]$Config
    )

    if (-not (Test-Path -LiteralPath $Path)) { throw "Staging root does not exist: $Path" }

    [void](Assert-PnDpiAware)
    $win = Get-PnMainWindow
    if (-not (Set-PnForeground -Handle $win.Handle)) {
        # Warn and click ANYWAY. Refusing here was wrong: the check has a false-negative
        # mode -- reported 2026-08-23 with Platinum Notes demonstrably in front -- and
        # turning that into a hard failure is worse than a click that would have worked.
        # A genuinely missed click is still caught below, because the Browse For Folder
        # dialog will not appear and Wait-PnDialogOpen retries and then throws.
        Write-Warning ("Could not confirm Platinum Notes is in the foreground; clicking anyway. " +
                       "Foreground is: $(Get-PnForegroundInfo)")
    }
    # AFTER the foreground work (whose last resort is a minimise and restore), BEFORE the
    # geometry is read: the offsets below were measured on a maximised window.
    Invoke-PnEnsureMaximized -Handle $win.Handle -Config $Config -Button 'ADD FOLDER'

    $geo = Get-PnWindowGeometry -Handle $win.Handle
    # Measured against the real window: ADD FOLDER sits 146.7 DIP right of the left
    # edge and 195.0 DIP below the top -- the mirror image of START PROCESSING.
    $x = [int]($geo.Left + (146.7 * $geo.Scale))
    $y = [int]($geo.Top  + (195.0 * $geo.Scale))

    $cursor = New-Object PnUi+POINT
    [void][PnUi]::GetCursorPos([ref]$cursor)

    # Click, poll for the dialog, and click once more if it never opened. A cold
    # Platinum Notes can have its window and its named pipe up before the UI will take
    # input, and the first click is then simply lost.
    $pid_   = [uint32]$win.Process.Id
    $handle = $win.Handle
    $opened = Wait-PnDialogOpen `
        -TimeoutSeconds $DialogTimeoutSeconds -Attempts 2 `
        -GetNow { Get-Date } `
        -Click {
            # ONLY interop and captured variables in here. GetNewClosure binds this
            # scriptblock to a fresh dynamic module, where the module's own PRIVATE
            # functions are not visible -- calling Set-PnForeground here failed with
            # "The term 'Set-PnForeground' is not recognized", surfacing as a bogus
            # "pn control failed". [PnUi] is a .NET type, so it resolves fine.
            # The real foreground work is done by Set-PnForeground above, outside.
            [void][PnUi]::SetForegroundWindow($handle)
            Start-Sleep -Milliseconds 300
            [PnUi]::ClickAt($x, $y)
        }.GetNewClosure() `
        -FindDialog {
            Start-Sleep -Milliseconds 400
            return [PnUi]::FindWindowByTitle($pid_, 'Browse For Folder')
        }.GetNewClosure()

    $dlg = $opened.Handle
    if ($dlg -eq [IntPtr]::Zero) {
        [void][PnUi]::SetCursorPos($cursor.X, $cursor.Y)
        throw 'ADD FOLDER did not open the Browse For Folder dialog.'
    }

    if (-not [PnUi]::SelectFolder($dlg, $pid_, $Path)) {
        [void][PnUi]::SetCursorPos($cursor.X, $cursor.Y)
        throw "Could not set the folder selection to $Path."
    }
    Start-Sleep -Milliseconds 600

    # ClickOk goes through SendMessageTimeout, so a dialog that has stopped answering
    # reports failure in seconds instead of parking this thread inside a Win32 call for
    # ever -- see the note on SendMessageTimeout in PnUi.ps1.
    #
    # It is deliberately NOT fatal on its own. A false here means "OK was not acknowledged
    # within 5s", which is not the same as "OK did not happen": a busy Platinum Notes can
    # act on the message and ack late. Throwing on that would turn a slow acknowledgement
    # into a failed handover and hold the whole batch at 'staged' -- a new failure mode
    # invented by the fix, on a path that cannot be tested without PN.
    #
    # The evidence that settles it is already below and always was: did the dialog CLOSE?
    # That check is bounded by DialogTimeoutSeconds and throws with a better message. A
    # genuinely dead dialog fails there; a slow one passes, correctly.
    if (-not [PnUi]::ClickOk($dlg)) {
        Write-Verbose 'ClickOk was not acknowledged within its timeout; falling through to the dialog-closed check.'
    }

    # Confirm the dialog actually closed; if it did not, the selection was rejected
    # and pressing on would enqueue nothing while looking like success.
    $closed = $false
    $deadline = (Get-Date).AddSeconds($DialogTimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        if ([PnUi]::FindWindowByTitle($pid_, 'Browse For Folder') -eq [IntPtr]::Zero) { $closed = $true; break }
        Start-Sleep -Milliseconds 400
    }
    [void][PnUi]::SetCursorPos($cursor.X, $cursor.Y)
    if (-not $closed) { throw "The Browse For Folder dialog did not accept $Path." }
}

function Invoke-PnEnsureMaximized {
    <#
        Maximises Platinum Notes before a click and says so in the log: INFO when it had to
        act (so a PN that keeps coming back un-maximised is visible), WARN when it could
        not. Clicks anyway either way, like the foreground check: a missed click is caught
        by the dialog and output checks after it, and refusing would stop a click that
        might well land.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][IntPtr]$Handle, [hashtable]$Config, [string]$Button = 'the button')
    $max = Set-PnMaximized -Handle $Handle
    $msg = ''; $level = ''
    # Window and work area in the line: "maximised" was logged for three days while PN sat
    # zoomed at less than full size, and nothing in the log could show it.
    $where = ''
    if ($max.PSObject.Properties['Rect'] -and $max.Rect) { $where = "; window $($max.Rect), screen work area $($max.Area)" }
    $tries = ''
    if ($max.PSObject.Properties['Cycles'] -and [int]$max.Cycles -gt 1) { $tries = ", $($max.Cycles) maximise cycles" }
    if (-not $max.Maximized) {
        $level = 'WARN'
        $msg = ("could not maximise Platinum Notes to fill the screen before clicking $Button (after " +
                "$($max.WaitedMs) ms$tries$where); clicking anyway, but the click points were measured on a maximised window")
    }
    elseif ($max.Changed) {
        $level = 'INFO'
        $msg = "Platinum Notes was not maximised; maximised it before clicking $Button ($($max.WaitedMs) ms$tries$where)"
    }
    if (-not $msg) { return }
    if ($null -ne $Config) { Write-PnLog -Config $Config -Level $level -Event 'process' -Message $msg }
    elseif ($level -eq 'WARN') { Write-Warning $msg }
}

function Invoke-PnStartButton {
    [CmdletBinding()]
    param([hashtable]$Config)

    [void](Assert-PnDpiAware)
    $win = Get-PnMainWindow
    if (-not (Set-PnForeground -Handle $win.Handle)) {
        # Click anyway, for the same reason as ADD FOLDER, and because
        # Wait-PnProcessingStarted re-clicks if no output appears.
        Write-Warning ("Could not confirm Platinum Notes is in the foreground; clicking START anyway. " +
                       "Foreground is: $(Get-PnForegroundInfo)")
    }
    Invoke-PnEnsureMaximized -Handle $win.Handle -Config $Config -Button 'START'

    $geo = Get-PnWindowGeometry -Handle $win.Handle
    $x = [int]($geo.Right - (146.7 * $geo.Scale))
    $y = [int]($geo.Top   + (137.3 * $geo.Scale))

    $cursor = New-Object PnUi+POINT
    [void][PnUi]::GetCursorPos([ref]$cursor)
    [PnUi]::ClickAt($x, $y)
    Start-Sleep -Milliseconds 400
    [void][PnUi]::SetCursorPos($cursor.X, $cursor.Y)
}

function Wait-PnProcessingStarted {
    <#
        A missed click is indistinguishable from Platinum Notes failing: both leave the
        output folder empty. Without this check the batch would sit until the stall
        timeout and Collect would then quarantine every album in it. So confirm that
        output actually began appearing, and re-click once before giving up.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][scriptblock]$CountOutputs,
        [int]$FirstOutputTimeoutSeconds = 180,
        [scriptblock]$Retry = $null
    )

    $baseline = [int](& $CountOutputs)

    foreach ($attempt in 1..2) {
        $deadline = (Get-Date).AddSeconds($FirstOutputTimeoutSeconds)
        while ((Get-Date) -lt $deadline) {
            Start-Sleep -Seconds 5
            if ([int](& $CountOutputs) -gt $baseline) {
                return [PSCustomObject]@{ Started = $true; Attempts = $attempt }
            }
        }
        if ($attempt -eq 1 -and $null -ne $Retry) { & $Retry }
    }

    return [PSCustomObject]@{ Started = $false; Attempts = 2 }
}

function New-PnWorker {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][ValidateSet('Mock', 'Real')][string]$Kind
    )

    if ($Kind -eq 'Mock') { return New-PnMockWorker -Config $Config }
    return New-PnRealWorker -Config $Config
}

function New-PnMockWorker {
    param([Parameter(Mandatory)][hashtable]$Config)

    $obj = [PSCustomObject]@{ Config = $Config; DropRelPaths = @() }

    $obj | Add-Member -MemberType ScriptMethod -Name ProcessBatch -Value {
        param([string]$InputRoot, [string]$OutputRoot, [string[]]$AudioPaths)

        foreach ($p in $AudioPaths) {
            $rel    = Get-PnAlbumKey -Root $InputRoot -Path $p
            $relDir = Split-Path $rel -Parent
            if ($this.DropRelPaths -contains $relDir) { continue }

            $destDir = if ([string]::IsNullOrEmpty($relDir)) { $OutputRoot } else { [System.IO.Path]::Combine($OutputRoot, $relDir) }
            if (-not (Test-Path -LiteralPath $destDir)) {
                New-Item -ItemType Directory -Path $destDir -Force | Out-Null
            }
            $base = [IO.Path]::GetFileNameWithoutExtension($p)
            Set-Content -LiteralPath ([System.IO.Path]::Combine($destDir, "$base`_pn.mp3")) -Value 'mock' -Encoding UTF8
        }

        return [PSCustomObject]@{ Success = $true; Started = $true; Reason = 'mock' }
    }

    return $obj
}

function New-PnRealWorker {
    param([Parameter(Mandatory)][hashtable]$Config)

    $obj = [PSCustomObject]@{ Config = $Config }

    $obj | Add-Member -MemberType ScriptMethod -Name ProcessBatch -Value {
        param([string]$InputRoot, [string]$OutputRoot, [string[]]$AudioPaths, [string]$BatchId = '')

        if ($AudioPaths.Count -eq 0) {
            return [PSCustomObject]@{ Success = $false; Started = $false; Reason = 'no audio files' }
        }

        # RULE 4 (2.53.0): the outputs this handover may produce, by name. The input root is
        # resolved ONCE, as Wait-PnOutput resolves the output root: Get-PnExpectedOutputKey
        # resolves it per file, a Get-Item each -- thousands per handover on a full batch.
        $inPrefix     = (Resolve-PnDirectoryPath -Path $InputRoot) + '\'
        $expectedKeys = @(foreach ($p in $AudioPaths) {
            $full = [System.IO.Path]::GetFullPath([string]$p)
            if (-not $full.StartsWith($inPrefix, [StringComparison]::OrdinalIgnoreCase)) { throw "'$p' is not under '$InputRoot'." }
            ConvertTo-PnExpectedOutputKey -RelativePath $full.Substring($inPrefix.Length)
        })
        # ADD FOLDER masters the WHOLE inbox, so every audio file in it now may come back as an
        # output: an album Stage quarantined for MAX_PATH keeps its input here until Housekeep,
        # and PN masters the tracks of it that fit. The gate has just checked that the batch
        # owns everything in the inbox, so these are allowed -- but only the handed-over ones
        # are required. A file that reaches the inbox after this point is still a stray.
        $audioExts   = Get-PnAudioExtension
        $allowedKeys = @(foreach ($f in @(Get-ChildItem -LiteralPath $InputRoot -File -Recurse -Force -ErrorAction SilentlyContinue |
                                          Where-Object { $audioExts -contains $_.Extension.ToLowerInvariant() })) {
            $full = [string]$f.FullName
            if ($full.StartsWith($inPrefix, [StringComparison]::OrdinalIgnoreCase)) {
                ConvertTo-PnExpectedOutputKey -RelativePath $full.Substring($inPrefix.Length)
            }
        })

        $outRoot  = $OutputRoot
        $countOut = { @(Get-ChildItem -LiteralPath $outRoot -File -Recurse -Filter '*_pn.*' -ErrorAction SilentlyContinue).Count }.GetNewClosure()

        # Is this a RESUME? Housekeep empties PnOutputDir when a batch retires and Stage
        # refuses to run against a non-empty one, so anything already here was mastered by
        # a previous attempt at the batch now being handed over -- which is proof Platinum
        # Notes has run against this staging tree before.
        $preExisting = [int](& $countOut)

        # RESTARTED WHILE THE BRAKE HELD PLATINUM NOTES PAUSED (2.53.0, spec 3.3 step 7). PN is
        # paused with this batch's queue in it: restarting it (Reset-PnApplicationQueue) would
        # lose the queue, and handing over again would enqueue on top of it. Wait paused instead.
        # A PN that is gone has no queue left to keep, so that is an ordinary handover.
        $resumePaused = $false
        if (-not [string]::IsNullOrWhiteSpace($BatchId)) {
            $rec = Get-PnBrakeRecord -Config $this.Config
            if ($null -ne $rec -and [bool]$rec.Paused -and [string]$rec.BatchId -eq $BatchId) {
                if ((Get-PnApplicationState).State -ne 'absent') {
                    $resumePaused = $true
                    Write-PnLog -Config $this.Config -Level 'INFO' -Event 'process' -Batch $BatchId -Message (
                        'the disk brake paused Platinum Notes before this watcher started: waiting for space, without restarting it or handing over again')
                }
                else {
                    Set-PnBrakeRecord -Config $this.Config -BatchId $BatchId -Paused $false -Volume ([string]$rec.Volume) -FreeBytes ([long]$rec.FreeBytes)
                    Write-PnLog -Config $this.Config -Level 'WARN' -Event 'process' -Batch $BatchId -Message (
                        'the disk brake had paused Platinum Notes, but it is no longer running: handing the batch over again')
                }
            }
        }

        if (-not $resumePaused) {
            try {
                # BEFORE THE LAUNCH DECISION, not after: a Platinum Notes left running from an
                # earlier batch will not enqueue a path it has already been given, and the
                # pipeline stages to deterministic paths. See Reset-PnApplicationQueue for the
                # four batches that measured it. Vetoed by fresh output, and never fatal.
                Reset-PnApplicationQueue -Config $this.Config | Out-Null
                Start-PnApplication -Config $this.Config

                # ADD FOLDER on the staging ROOT, not the individual files: this is what
                # gives PN an input tree to mirror. AudioPaths is still the expected-count
                # source, because it is the manifest's view of what should come back.
                Invoke-PnAddFolder -Path $InputRoot -Config $this.Config
                Start-Sleep -Seconds 2
                Invoke-PnStartButton -Config $this.Config
            }
            catch {
                # Nothing was enqueued: the handover itself failed.
                return [PSCustomObject]@{ Success = $false; Started = $false; Reason = "pn control failed: $($_.Exception.Message)" }
            }

            # A plain scriptblock resolves $cfgForClick up the call stack, as $cfgForBeat does below.
            $cfgForClick = $this.Config
            $started = Wait-PnProcessingStarted -CountOutputs $countOut -FirstOutputTimeoutSeconds 180 -Retry {
                Invoke-PnStartButton -Config $cfgForClick
            }
            if (-not $started.Started -and $preExisting -eq 0) {
                # Nothing at all appeared, twice. That is a control failure, not a batch of
                # bad albums, so it must not be allowed to quarantine the whole batch.
                return [PSCustomObject]@{ Success = $false; Started = $false; Reason = 'processing never started' }
            }

            # ON A RESUME, THE GATE'S NEGATIVE IS NOT EVIDENCE, and treating it as evidence is
            # what locked the pipeline on 2026-09-06.
            #
            # The gate's signal is "the recursive count of outputs went UP". Platinum Notes
            # skips a track whose output is already on disk, so a batch that crashed at 2307
            # of 2485 produces no NEW file for the 2307 -- and the gate reported "processing
            # never started" about a Platinum Notes that was running, responding and healthy.
            # The phase then held the batch at 'staged' and re-drove PN from scratch every
            # five minutes, for ever.
            #
            # The gate still RUNS on a resume: its -Retry re-clicks START, which is the whole
            # reason it exists and is worth keeping. Only its negative stops being fatal.
            # Wait-PnOutput is the right instrument from here -- it watches the output set for
            # CHANGE rather than for growth from zero, so it reports 'stalled' within
            # StallTimeoutSeconds if Platinum Notes really is doing nothing, and Collect then
            # ships what completed and quarantines the rest. That is the same landing the
            # ordinary mid-batch crash already had.
            # Write-PnLog, not Write-Warning: the watcher runs -WindowStyle Hidden with no
            # redirection, so a warning stream goes to a stderr nothing reads. This is the
            # line that explains why a resumed batch behaves differently from a fresh one,
            # and it must survive to the log.
            if (-not $started.Started) {
                Write-PnLog -Config $this.Config -Level 'WARN' -Event 'process' `
                    -Message ("no new output within the start window, but $preExisting output(s) from an " +
                              "earlier attempt are already present: this is a resume, so waiting on the " +
                              "output set rather than giving up")
            }
        }

        # THE DISK BRAKE (2.53.0, spec 3.3). PLAIN scriptblocks, resolving $cfgForBrake and
        # $batchForBrake up the call stack -- never .GetNewClosure(), which would hide every
        # module-private function they call (the warning on $cfgForBeat below).
        $cfgForBrake   = $this.Config
        $batchForBrake = $BatchId
        $brake = $null
        if (-not [string]::IsNullOrWhiteSpace($BatchId) -and (Get-PnDiskBrakeFloorBytes -Config $this.Config) -gt 0) {
            $brake = @{
                Check   = { Get-PnBrakeState -Config $cfgForBrake }
                Click   = { Invoke-PnStartButton -Config $cfgForBrake }
                Kill    = { Stop-PnApplicationNow -Config $cfgForBrake -BatchId $batchForBrake -Why 'the disk brake could not pause it' }
                Record  = { param($Paused, $State)
                            Set-PnBrakeRecord -Config $cfgForBrake -BatchId $batchForBrake -Paused ([bool]$Paused) `
                                -Volume ([string]$State.Volume) -FreeBytes ([long]$State.FreeBytes) }
                Hold    = { param($State)
                            $null = Set-PnSafetyStop -Config $cfgForBrake -Key "brake:$($State.Volume)" -Batch $batchForBrake -Quiet `
                                        -Message ('Platinum Notes is paused mid-batch. ' + (Format-PnBrakeMessage -State $State))
                            Send-PnCoalescedAlerts -Config $cfgForBrake }
                Release = { $null = Clear-PnSafetyStop -Config $cfgForBrake -Prefix @('brake:') -Batch $batchForBrake
                            Send-PnCoalescedAlerts -Config $cfgForBrake }
                Log     = { param($Level, $Message)
                            Write-PnLog -Config $cfgForBrake -Level $Level -Event 'brake' -Batch $batchForBrake -Message $Message }
            }
        }
        elseif ($resumePaused) {
            # Paused by a brake that has since been turned off (DiskBrakeGB = 0): nothing will
            # ever release it, so resume it now.
            Invoke-PnStartButton -Config $this.Config
            Set-PnBrakeRecord -Config $this.Config -BatchId $BatchId -Paused $false
            Write-PnLog -Config $this.Config -Level 'WARN' -Event 'process' -Batch $BatchId -Message (
                'Platinum Notes was paused by the disk brake, which is now off: clicked START to resume it')
            $resumePaused = $false
        }

        # A PLAIN scriptblock for -OnPoll, NOT .GetNewClosure(), and this is not a style
        # choice -- see the same warning in Phases.ps1. A closure is rebound to a fresh
        # dynamic module where the module's own PRIVATE functions are invisible, and
        # Write-PnHeartbeat is private. Wait-PnOutput calls the poll callback inside
        # `try { & $OnPoll } catch { }` so the CommandNotFoundException vanishes silently:
        # the process phase would simply never beat, the heartbeat would go stale after
        # HeartbeatStaleMinutes, and the watchdog would kill a perfectly healthy watcher in
        # the middle of every Platinum Notes batch. Strictly worse than the hang it exists
        # to catch.
        #
        # A plain scriptblock keeps module scope, and $cfgForBeat resolves up the runtime
        # call stack from here -- the same dynamic scoping that caused the $byRel collision
        # is what makes this work.
        $cfgForBeat = $this.Config
        $result = Wait-PnOutput `
            -ExpectedKeys        $expectedKeys `
            -AllowedKeys         $allowedKeys `
            -OutputRoot          $outRoot `
            -StallTimeoutSeconds ([int]$this.Config.StallTimeoutSeconds) `
            -CeilingMinutes      ([int]$this.Config.PnBatchCeilingHours * 60) `
            -GetNow              { Get-Date } `
            -OnPoll              { Write-PnHeartbeat -Config $cfgForBeat -Activity 'process' } `
            -Brake               $brake `
            -StartPaused:$resumePaused `
            -ListFiles           {
                Start-Sleep -Seconds 5
                # Recursive: PN mirrors the input tree, so outputs sit under <relpath>.
                return @(Get-ChildItem -LiteralPath $outRoot -File -Recurse -Filter '*_pn.*' -ErrorAction SilentlyContinue)
            }.GetNewClosure()

        if ($result.Reason -eq 'unexpected') {
            return [PSCustomObject]@{ Success = $false; Started = $true; Reason = 'unexpected outputs'
                                      Unexpected = @($result.Unexpected); UnexpectedCount = [int]$result.UnexpectedCount }
        }
        if ($result.Reason -eq 'brake-killed' -or $result.Reason -eq 'brake-resume-failed') {
            return [PSCustomObject]@{ Success = $false; Started = $true; Reason = [string]$result.Reason; Volume = [string]$result.Volume }
        }

        if ($result.Completed) {
            return [PSCustomObject]@{ Success = $true; Started = $true; Reason = 'complete' }
        }

        # WHY A STALL IS NOT ONE EVENT.
        #
        # Wait-PnOutput reports a stall when the output set stops changing, and it cannot
        # see WHY. Platinum Notes giving up on some tracks and Platinum Notes not existing
        # any more produce byte-identical evidence -- and they want opposite responses:
        #
        #   PN alive  -> it did what it was going to do. Collect ships the complete albums
        #                and quarantines the short ones. Retrying would loop.
        #   PN gone   -> the batch was interrupted, not finished. Quarantining here throws
        #                away every album PN had not reached yet -- which is exactly what
        #                happened on 2026-09-06, where the crash at track 2307 of 2485
        #                would have quarantined the remaining albums untouched.
        #
        # Only 'stalled' is classified. 'ceiling' means PnBatchCeilingHours of wall clock
        # elapsed, which a dead Platinum Notes cannot reach -- its frozen signature trips
        # the stall detector within StallTimeoutSeconds long before.
        if ($result.Reason -eq 'stalled') {
            $st = Get-PnApplicationState
            if ($st.State -ne 'healthy') {
                return [PSCustomObject]@{
                    Success = $false; Started = $true; AppLost = $true
                    Reason  = "Platinum Notes was $($st.State) when the batch stalled"
                }
            }
        }

        # A stall is not fatal to the batch: Collect ships whatever completed and
        # quarantines the remainder.
        # Started = true: output did begin appearing, so 'stalled' and 'ceiling' leave
        # real work behind. Collect ships what finished and quarantines the remainder.
        return [PSCustomObject]@{ Success = $false; Started = $true; Reason = $result.Reason }
    }

    return $obj
}

function Get-PnApplicationState {
    <#
        Platinum Notes' health, in the only three states worth telling apart.

        'absent'   - no process.
        'starting' - a process too YOUNG to be judged: MainWindowHandle is 0 for the first
                     seconds of any process's life, so without this an operator launching
                     Platinum Notes by hand while the watcher entered its process phase
                     would have it killed a second later. A fresh batch has no recent
                     output, so the kill veto is empty and nothing else would object.
        'wedged'   - an OLD ENOUGH process with no main window. A crash that leaves the
                     process alive behind a WER dialog looks exactly like this, and so
                     does a hung UI.
        'healthy'  - a process with a real main window.

        The distinction is the whole point. The launch guard used to be
        `Get-Process -Name 'Platinum Notes'` -- process EXISTENCE -- so a wedged Platinum
        Notes read as running, was never relaunched, and every batch afterwards failed its
        handover on Get-PnMainWindow's 'has no main window' until somebody intervened.

        DELIBERATELY NOT `Responding`. A WPF application mastering audio can peg its UI
        thread and report Responding = $false while working perfectly, and killing it there
        would destroy a batch's worth of in-flight work. A window handle of zero is the
        narrower, safer signal -- and even that is not acted on alone; see
        Get-PnApplicationRecovery.
    #>
    [CmdletBinding()]
    param(
        [datetime]$Now = (Get-Date),
        # Start-PnApplication allows a cold Platinum Notes 60s to create its named pipe and
        # then WaitForInputIdle up to 30 more, so a launch can legitimately take ~90s to
        # produce a window. Judging inside that is judging our own startup.
        [int]$MinAgeSeconds = 90
    )

    $proc = Get-Process -Name 'Platinum Notes' -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -eq $proc) {
        return [PSCustomObject]@{ State = 'absent'; Process = $null }
    }
    if ($proc.MainWindowHandle -ne [IntPtr]::Zero) {
        return [PSCustomObject]@{ State = 'healthy'; Process = $proc }
    }

    # No window. Young enough to still be coming up?
    #
    # StartTime throws AccessDenied for a process owned by another user. Falling through to
    # the ordinary judgement is deliberate: the output veto still stands in front of every
    # kill, and the opposite choice would let one unreadable property disable recovery
    # permanently -- a wedged Platinum Notes would then never be repaired at all.
    try {
        if (($Now - $proc.StartTime).TotalSeconds -lt $MinAgeSeconds) {
            return [PSCustomObject]@{ State = 'starting'; Process = $proc }
        }
    }
    catch { }

    return [PSCustomObject]@{ State = 'wedged'; Process = $proc }
}

function Test-PnOutputActivity {
    <#
        Has Platinum Notes written any mastered output recently?

        This is the VETO on killing it, and it is deliberately evidence Platinum Notes
        produces itself: *_pn.* files are written by PN, so they cannot be faked by a
        defect in our own reporting. The hung-watcher takeover uses the same device for
        the same reason.

        It has to expire, or a batch that died hours ago would protect a wedged Platinum
        Notes for ever -- which is why the window is passed in rather than "has any output
        ever existed".
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][int]$WithinSeconds,
        [Parameter(Mandatory)][datetime]$Now
    )

    if ([string]::IsNullOrWhiteSpace([string]$Config['PnOutputDir'])) { return $false }
    $cutoff = $Now.AddSeconds(-1 * [Math]::Abs($WithinSeconds))
    foreach ($f in @(Get-ChildItem -LiteralPath $Config.PnOutputDir -File -Recurse `
                                   -Filter '*_pn.*' -ErrorAction SilentlyContinue)) {
        if ($f.LastWriteTime -gt $cutoff) { return $true }
    }
    return $false
}

function Get-PnApplicationRecovery {
    <#
        What, if anything, to do about Platinum Notes before driving it. Separated from
        Start-PnApplication so the DECISION is testable without launching anything.

        The asymmetry is intentional: 'absent' is unambiguous and simply launches, while
        'wedged' is an inference and must clear a second bar before anything is killed.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][datetime]$Now
    )

    $s = Get-PnApplicationState -Now $Now
    switch ($s.State) {
        'healthy'  { return [PSCustomObject]@{ Action = 'none'; State = 'healthy'; Pid = $s.Process.Id; Reason = 'running' } }
        'absent'   { return [PSCustomObject]@{ Action = 'launch'; State = 'absent'; Pid = 0; Reason = 'not running' } }
        # Waiting, not repairing. Killing our own -- or the operator's -- startup would be
        # a self-inflicted outage, and the next tick judges it again once it is old enough.
        'starting' { return [PSCustomObject]@{ Action = 'none'; State = 'starting'; Pid = $s.Process.Id; Reason = 'still starting' } }
    }

    # Wedged. A missing main window is evidence, not proof, and the cost of being wrong is
    # destroying in-flight mastering -- so fresh output on disk vetoes the kill. The window
    # is StallTimeoutSeconds because that is already this pipeline's definition of "Platinum
    # Notes is doing nothing": Wait-PnOutput calls a batch stalled on exactly that silence.
    $window = [int]$Config['StallTimeoutSeconds']
    if ($window -le 0) { $window = 180 }
    if (Test-PnOutputActivity -Config $Config -WithinSeconds $window -Now $Now) {
        return [PSCustomObject]@{
            Action = 'none'; State = 'wedged'; Pid = $s.Process.Id
            Reason = "no main window, but output was written in the last $window s, so it is working"
        }
    }

    return [PSCustomObject]@{
        Action = 'restart'; State = 'wedged'; Pid = $s.Process.Id
        Reason = "no main window and no output for $window s"
    }
}

function Reset-PnApplicationQueue {
    <#
        Restart Platinum Notes so the queue it deduplicates against is EMPTY.

        MEASURED 2026-09-23, four consecutive real batches on one PN process (10.5.395.0):
        Platinum Notes remembers every path it has been given for the life of the process
        and WILL NOT ENQUEUE ONE TWICE, even one whose row reads 'Finished'. ADD FOLDER
        on a tree it has already seen adds nothing, silently, and PN's own "Processed
        Songs" counter does not move.

        The pipeline stages every album to a deterministic path under PnInputDir and left
        PN running between batches, so the moment a staged path recurred the handover
        enqueued nothing -- and the pipeline cannot tell that from Platinum Notes
        refusing to work. Both landings were measured:

          * some new paths in the batch -> only those are mastered, the rest produce no
            output, the phase stalls and Collect QUARANTINES healthy albums with
            "expected N output(s), found 0" -- which on its second identical failure is
            what marks an album permanent and deletes it;
          * no new paths at all -> "processing never started", fifteen handover attempts,
            1 h 46 min, then a systemic stop.

        A path recurs in production whenever a batch is revived, whenever an album is
        re-offered from a source it was never moved off (ClaimFlow's release and skip
        give-up paths both leave it in place), and whenever a re-downloaded release
        carries the same Artist\Album\track names.

        THE VETO IS THE SAME ONE EVERY OTHER KILL HERE HONOURS. Fresh *_pn.* output means
        Platinum Notes is working, and losing in-flight mastering is worse than a
        deduplicated handover -- which the handover ladder retries anyway. A kill that
        fails is reported and swallowed, for the same reason.

        Returns $true only when a process was actually stopped.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    if ($Config.ContainsKey('PnRestartEachBatch') -and -not [bool]$Config['PnRestartEachBatch']) {
        return $false
    }

    $procs = @(Get-Process -Name 'Platinum Notes' -ErrorAction SilentlyContinue)
    if ($procs.Count -eq 0) { return $false }

    $window = [int]$Config['StallTimeoutSeconds']
    if ($window -le 0) { $window = 180 }
    if (Test-PnOutputActivity -Config $Config -WithinSeconds $window -Now (Get-Date)) {
        Write-PnLog -Config $Config -Level 'WARN' -Event 'process' -Message (
            "Platinum Notes wrote output in the last $window s, so it is working: not restarting it " +
            "for this handover. If nothing is enqueued, its queue may already hold these paths.")
        return $false
    }

    $stopped = $false
    foreach ($p in $procs) {
        Write-PnLog -Config $Config -Level 'INFO' -Event 'process' -Message (
            "restarting Platinum Notes (pid $($p.Id)) so its queue is empty for this handover; " +
            "it will not enqueue a path it has already been given this session")
        try {
            Stop-Process -Id $p.Id -Force -ErrorAction Stop
            $stopped = $true
        }
        catch {
            # NOT FATAL. The worst case is the deduplicated handover that already existed,
            # and the ladder retries it. Throwing here would turn a degraded batch into a
            # failed one.
            Write-PnLog -Config $Config -Level 'WARN' -Event 'process' -Message (
                "could not restart Platinum Notes (pid $($p.Id)): $($_.Exception.Message). " +
                "This handover may enqueue nothing if its queue already holds these paths.")
            continue
        }
        # Stop-Process returns before the process has finished dying, and mik-pnpipe is
        # the single-instance guard -- a relaunch racing the dying handle hits
        # "Only one instance..." and exits, leaving nothing running at all.
        try {
            $dying = Get-Process -Id $p.Id -ErrorAction SilentlyContinue
            if ($dying) { [void]$dying.WaitForExit(30000) }
        }
        catch { }
    }
    return $stopped
}

function Stop-PnApplicationNow {
    <#
        Close every Platinum Notes process and wait for each to die. ONE kill, shared by
        Housekeep (a PN still holding staged files), the disk brake (a PN that will not pause)
        and rule 4 (a PN mastering files nobody handed it). No output-activity veto: each caller
        has already decided that what PN is doing is not wanted.

        Returns $true when a process was stopped. A kill that fails is logged and swallowed.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [string]$BatchId = '',
        [string]$Why = '',
        [string]$Event = 'process'
    )
    $procs = @(Get-Process -Name 'Platinum Notes' -ErrorAction SilentlyContinue)
    if ($procs.Count -eq 0) { return $false }
    $stopped = $false
    foreach ($p in $procs) {
        Write-PnLog -Config $Config -Level 'WARN' -Event $Event -Batch $BatchId -Message "stopping Platinum Notes (pid $($p.Id)): $Why"
        try {
            Stop-Process -Id $p.Id -Force -ErrorAction Stop
            $stopped = $true
        }
        catch {
            Write-PnLog -Config $Config -Level 'WARN' -Event $Event -Batch $BatchId -Message (
                "could not stop Platinum Notes (pid $($p.Id)): $($_.Exception.Message)")
            continue
        }
        # Its handles close only when it has finished dying.
        try {
            $dying = Get-Process -Id $p.Id -ErrorAction SilentlyContinue
            if ($dying) { [void]$dying.WaitForExit(30000) }
        }
        catch { }
    }
    return $stopped
}

function Stop-PnApplicationHoldingStaging {
    <#
        Housekeep could not delete a staged file (2026-09-29: PN hung on one track with its
        window up, and Housekeep went systemic every five minutes for ever). The batch is over,
        so nothing PN is still doing in the staging trees is wanted.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [string]$BatchId = '',
        [string[]]$Held = @()
    )
    $first = ''
    if ($Held.Count -gt 0) { $first = $Held[0] }
    return (Stop-PnApplicationNow -Config $Config -BatchId $BatchId -Event 'housekeep' -Why (
        "$($Held.Count) staged file(s) could not be deleted, first '$first', and Platinum Notes is most likely " +
        "still holding it: the batch is over, so nothing it is doing is needed. The next handover launches a fresh one"))
}

function Start-PnApplication {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    $r = Get-PnApplicationRecovery -Config $Config -Now (Get-Date)

    if ($r.Action -eq 'none') {
        if ($r.State -eq 'wedged') {
            # Left alone on the veto. Loud, because a Platinum Notes with no main window
            # cannot be clicked, so the handover after this will fail and the operator
            # needs to know the pipeline saw it and chose not to intervene.
            Write-PnLog -Config $Config -Level 'WARN' -Event 'process' `
                -Message "Platinum Notes (pid $($r.Pid)) $($r.Reason); leaving it alone"
        }
        return
    }

    if ($r.Action -eq 'restart') {
        # The pid came from Get-Process -Name 'Platinum Notes' moments ago, so the name IS
        # the shape check the hung-watcher takeover has to do by command line.
        Write-PnLog -Config $Config -Level 'WARN' -Event 'process' `
            -Message "Platinum Notes (pid $($r.Pid)) $($r.Reason); restarting it"
        try { Stop-Process -Id $r.Pid -Force -ErrorAction Stop }
        catch { throw "Platinum Notes (pid $($r.Pid)) is wedged and could not be stopped: $($_.Exception.Message)" }

        # Stop-Process returns before the process has finished dying. REASONED, NOT
        # MEASURED: mik-pnpipe is the single-instance guard, so if the handle outlives the
        # kill by even a moment, the relaunch would hit "Only one instance..." and exit and
        # leave nothing running at all. Waiting costs nothing and removes the question.
        # Nobody has watched a real Platinum Notes die and timed the pipe's release.
        try {
            $dying = Get-Process -Id $r.Pid -ErrorAction SilentlyContinue
            if ($dying) { [void]$dying.WaitForExit(30000) }
        }
        catch { }
    }

    Invoke-PnApplicationLaunch -Config $Config
}

function Invoke-PnApplicationLaunch {
    <#
        Launch Platinum Notes and wait until it will take input. Split out of
        Start-PnApplication so the ORCHESTRATION around it -- decide, kill, wait, launch --
        is testable without starting a process: this function ends in a real Start-Process
        and a 60s wait on a named pipe, neither of which belongs in a unit test, and leaving
        it inline meant the one destructive path in the module had no coverage at all.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    if (-not (Test-Path -LiteralPath $Config.PnExePath)) {
        throw "Platinum Notes not found at $($Config.PnExePath)"
    }
    # Maximized: a request for the first window only, which an application can override
    # with its own saved placement -- so every click also maximises (Invoke-PnEnsureMaximized).
    $proc = Start-Process -FilePath $Config.PnExePath -PassThru -WindowStyle Maximized

    # The pipe is created when the main window first activates, so it doubles as a
    # readiness signal even though the pipeline no longer enqueues through it.
    $deadline = (Get-Date).AddSeconds(60)
    while ((Get-Date) -lt $deadline) {
        if (@([System.IO.Directory]::GetFiles('\\.\pipe\')) -match '\\mik-pnpipe$') {
            # The pipe being up is NOT the same as the UI being ready to take input, and
            # a fixed sleep is a guess about how much slower a cold start is. Measured on
            # the server 2026-08-23: a cold launch lost the first ADD FOLDER click, while
            # the same code against an already-open Platinum Notes worked. WaitForInputIdle
            # is the API for precisely this -- it returns once the process is pumping
            # messages. Best effort: it throws for a process with no message loop, and a
            # false return only means we fall back to the sleep we already had.
            try { [void]$proc.WaitForInputIdle(30000) } catch { }
            Start-Sleep -Seconds 3
            return
        }
        Start-Sleep -Milliseconds 500
    }
    throw "Timed out waiting for the mik-pnpipe named pipe."
}
