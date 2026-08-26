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
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][int]$ExpectedCount,
        [Parameter(Mandatory)][int]$StallTimeoutSeconds,
        [Parameter(Mandatory)][int]$CeilingMinutes,
        [Parameter(Mandatory)][scriptblock]$ListFiles,
        [Parameter(Mandatory)][scriptblock]$GetNow,
        [int]$SettleSeconds = 15
    )

    $start         = & $GetNow
    $lastProgress  = $start
    $lastSignature = ''
    $stableSince   = $null

    while ($true) {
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

        if ($files.Count -ge $ExpectedCount) {
            if ($SettleSeconds -le 0) {
                return [PSCustomObject]@{ Completed = $true; Reason = 'complete' }
            }
            if ($null -ne $stableSince -and ($now - $stableSince).TotalSeconds -ge $SettleSeconds) {
                return [PSCustomObject]@{ Completed = $true; Reason = 'complete' }
            }
            # Every file is present but at least one is still growing. That is not a
            # stall, so fall through to the ceiling check only.
        }
        elseif (($now - $lastProgress).TotalSeconds -ge $StallTimeoutSeconds) {
            return [PSCustomObject]@{ Completed = $false; Reason = 'stalled' }
        }

        if (($now - $start).TotalMinutes -ge $CeilingMinutes) {
            return [PSCustomObject]@{ Completed = $false; Reason = 'ceiling' }
        }
    }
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

function Split-PnPipeBatch {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string[]]$Paths,
        [int]$MaxBytes = 16384
    )

    $chunks  = New-Object System.Collections.ArrayList
    $current = New-Object System.Collections.ArrayList
    $size    = 0

    foreach ($p in $Paths) {
        $cost = [System.Text.Encoding]::Default.GetByteCount($p) + 1   # +1 for the '|'
        if ($current.Count -gt 0 -and ($size + $cost) -gt $MaxBytes) {
            [void]$chunks.Add([string[]]@($current))
            $current = New-Object System.Collections.ArrayList
            $size    = 0
        }
        [void]$current.Add($p)
        $size += $cost
    }
    if ($current.Count -gt 0) { [void]$chunks.Add([string[]]@($current)) }

    # The leading comma stops PowerShell unrolling the outer collection on return.
    # Without it a single-chunk result comes back as that chunk's paths and the caller
    # cannot tell one chunk of two paths from two chunks.
    return ,@($chunks)
}

function Send-PnPipePaths {
    <#
        Adds individual FILES to the queue over the named pipe.

        NOT used by the pipeline any more, and it must not be: files added this way are
        not associated with any folder, so Platinum Notes has no input tree to mirror and
        writes every output loose into the output folder. Measured 2026-08-21 -- two
        albums each holding '01 track.flac' produced ONE output file. Kept because it is
        the mechanism the standalone tools/Invoke-PlatinumNotes.ps1 driver uses, where a
        handful of ad-hoc files with distinct names is exactly the intended case.

        Use Invoke-PnAddFolder for anything that has to preserve album structure.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string[]]$Paths,
        [int]$MaxMessageBytes = 16384
    )

    foreach ($chunk in (Split-PnPipeBatch -Paths $Paths -MaxBytes $MaxMessageBytes)) {
        $payload = ($chunk -join '|')
        $bytes   = [System.Text.Encoding]::Default.GetBytes($payload)
        $pipe    = New-Object System.IO.Pipes.NamedPipeClientStream('.', 'mik-pnpipe', [System.IO.Pipes.PipeDirection]::Out)
        try {
            $pipe.Connect(5000)
            $pipe.Write($bytes, 0, $bytes.Length)
            $pipe.Flush()
        }
        finally { $pipe.Dispose() }
        Start-Sleep -Milliseconds 250
    }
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
        [int]$DialogTimeoutSeconds = 20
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

    # ClickOk returns a verdict now, and it is READ. Both it and SelectFolder above go
    # through SendMessageTimeout: a dialog that has stopped answering reports failure in
    # seconds instead of parking this thread inside a Win32 call for ever. That hang was
    # the one unbounded wait in this file -- see the note on SendMessageTimeout in PnUi.ps1
    # -- and it survived the operator clicking by hand and PN mastering the entire batch,
    # because nothing here was polling anything.
    #
    # A throw, like every other handover failure: it is caught in ProcessBatch and reported
    # as Started=false, which holds the batch at 'staged' rather than sending Collect
    # looking for outputs that were never enqueued.
    if (-not [PnUi]::ClickOk($dlg)) {
        [void][PnUi]::SetCursorPos($cursor.X, $cursor.Y)
        throw 'The Browse For Folder dialog stopped responding when OK was pressed.'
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

function Invoke-PnStartButton {
    [CmdletBinding()]
    param()

    [void](Assert-PnDpiAware)
    $win = Get-PnMainWindow
    if (-not (Set-PnForeground -Handle $win.Handle)) {
        # Click anyway, for the same reason as ADD FOLDER, and because
        # Wait-PnProcessingStarted re-clicks if no output appears.
        Write-Warning ("Could not confirm Platinum Notes is in the foreground; clicking START anyway. " +
                       "Foreground is: $(Get-PnForegroundInfo)")
    }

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
        param([string]$InputRoot, [string]$OutputRoot, [string[]]$AudioPaths)

        if ($AudioPaths.Count -eq 0) {
            return [PSCustomObject]@{ Success = $false; Started = $false; Reason = 'no audio files' }
        }

        $outRoot  = $OutputRoot
        $countOut = { @(Get-ChildItem -LiteralPath $outRoot -File -Recurse -Filter '*_pn.*' -ErrorAction SilentlyContinue).Count }.GetNewClosure()

        try {
            Start-PnApplication -Config $this.Config

            # ADD FOLDER on the staging ROOT, not the individual files: this is what
            # gives PN an input tree to mirror. AudioPaths is still the expected-count
            # source, because it is the manifest's view of what should come back.
            Invoke-PnAddFolder -Path $InputRoot
            Start-Sleep -Seconds 2
            Invoke-PnStartButton
        }
        catch {
            # Nothing was enqueued: the handover itself failed.
            return [PSCustomObject]@{ Success = $false; Started = $false; Reason = "pn control failed: $($_.Exception.Message)" }
        }

        $started = Wait-PnProcessingStarted -CountOutputs $countOut -FirstOutputTimeoutSeconds 180 -Retry {
            Invoke-PnStartButton
        }
        if (-not $started.Started) {
            # Nothing at all appeared, twice. That is a control failure, not a batch of
            # bad albums, so it must not be allowed to quarantine the whole batch.
            return [PSCustomObject]@{ Success = $false; Started = $false; Reason = 'processing never started' }
        }

        $result = Wait-PnOutput `
            -ExpectedCount       $AudioPaths.Count `
            -StallTimeoutSeconds ([int]$this.Config.StallTimeoutSeconds) `
            -CeilingMinutes      ([int]$this.Config.PnBatchCeilingHours * 60) `
            -GetNow              { Get-Date } `
            -ListFiles           {
                Start-Sleep -Seconds 5
                # Recursive: PN mirrors the input tree, so outputs sit under <relpath>.
                return @(Get-ChildItem -LiteralPath $outRoot -File -Recurse -Filter '*_pn.*' -ErrorAction SilentlyContinue)
            }.GetNewClosure()

        if ($result.Completed) {
            return [PSCustomObject]@{ Success = $true; Started = $true; Reason = 'complete' }
        }
        # A stall is not fatal to the batch: Collect ships whatever completed and
        # quarantines the remainder.
        # Started = true: output did begin appearing, so 'stalled' and 'ceiling' leave
        # real work behind. Collect ships what finished and quarantines the remainder.
        return [PSCustomObject]@{ Success = $false; Started = $true; Reason = $result.Reason }
    }

    return $obj
}

function Start-PnApplication {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    if (Get-Process -Name 'Platinum Notes' -ErrorAction SilentlyContinue) { return }
    if (-not (Test-Path -LiteralPath $Config.PnExePath)) {
        throw "Platinum Notes not found at $($Config.PnExePath)"
    }
    $proc = Start-Process -FilePath $Config.PnExePath -PassThru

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
