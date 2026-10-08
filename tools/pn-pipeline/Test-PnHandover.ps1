<#
.SYNOPSIS
    Prove ADD FOLDER and START land on THIS machine's console, before any real album moves.

.DESCRIPTION
    Does what a batch's Process phase does, against two throwaway albums:

      1. refuses to run anywhere but the console session, with a watcher running, with a
         staging directory that is not empty, or without a real audio file
      2. stages two probe albums that both hold a track with the SAME name
      3. drives Platinum Notes exactly as the worker does: Start-PnApplication,
         Invoke-PnAddFolder, Invoke-PnStartButton, and the same confirm-and-re-click-once
      4. waits for both outputs and checks they came back MIRRORED, not flat
      5. removes the probe albums from PnInputDir and PnOutputDir, pass or fail

    RUN IT FROM A SCHEDULED TASK WITH NOBODY CONNECTED -- DEPLOY.md step 11. The click
    points are computed from Platinum Notes' window edges, and Platinum Notes scales its
    whole layout with the window size, so they are right only at the size the watcher sees:
    the console's. MEASURED 2026-09-13: driven from a 1920x1080 RDP session with PN
    maximised, ADD FOLDER landed on empty space; at the 1024x768 console the same code hit
    both buttons. That is why this refuses a non-console session instead of warning.

.PARAMETER TrackPath
    A real audio file of 30 seconds or longer. Very short synthetic tones make Platinum
    Notes error, which would read as a missed click.

.PARAMETER ReportPath
    Where to write the report. -Append adds to it rather than replacing it.

.PARAMETER OutputTimeoutSeconds
    How long to wait for Platinum Notes to master both probe tracks once it has started.

.PARAMETER ConsoleWaitSeconds
    How long to wait for this session to become the console before failing the first check.
    Lets you start the test from an RDP prompt and then close the RDP window with the X:
    Reconnect-PnConsole.ps1 waits about 20 seconds after the disconnect before it tscon's the
    session to the console, so checking at once always failed. Polled every 2 seconds, so a
    run that is already in the console (the scheduled task in step 11) does not wait at all.
    0 checks once.

.EXAMPLE
    .\Test-PnHandover.ps1 -TrackPath 'D:\music\Artist\01 Track.flac' -ReportPath C:\pn-handover-test.txt
#>
[CmdletBinding()]
param(
    # Deliberately NOT [Parameter(Mandatory)]. This runs from a hidden scheduled task, and a
    # missing mandatory parameter makes powershell.exe PROMPT for it -- a hidden prompt nobody
    # can answer. It is validated in the body and reported instead.
    [string]$TrackPath,
    [string]$ConfigPath,
    [string]$ReportPath,
    [switch]$Append,
    [int]$OutputTimeoutSeconds = 600,
    [int]$ConsoleWaitSeconds = 90
)

$ErrorActionPreference = 'Stop'

# In an ADVANCED script $PSScriptRoot is EMPTY while param() defaults are evaluated under
# `powershell.exe -File`. Resolve in the body -- see the note in pn-pipeline.ps1.
if ([string]::IsNullOrWhiteSpace($ConfigPath)) { $ConfigPath = Join-Path $PSScriptRoot 'config.psd1' }

Import-Module (Join-Path $PSScriptRoot 'PnPipeline.psd1') -Force
$pnModule = @(Get-Module PnPipeline)[-1]

$fails = & $pnModule {
    param($TrackPath, $ConfigPath, $ReportPath, $Append, $OutputTimeoutSeconds, $ConsoleWaitSeconds)

    $out = New-Object System.Collections.Generic.List[string]
    function Say { param([string]$m) $out.Add($m); Write-Host $m }
    $script:hoFails  = 0
    $script:hoStaged = $false
    $script:hoConfig = $null
    function Verdict { param([bool]$Ok, [string]$Text)
        if ($Ok) { Say "  [PASS] $Text" } else { $script:hoFails++; Say "  [FAIL] $Text" }
    }

    if (-not ('PnHandoverSession' -as [type])) {
        Add-Type -TypeDefinition @"
using System.Runtime.InteropServices;
public class PnHandoverSession {
    [DllImport("kernel32.dll")] public static extern uint WTSGetActiveConsoleSessionId();
}
"@
    }

    $probeArtists = @('ProbeArtist A', 'ProbeArtist B')
    $probeAlbums  = @('ProbeArtist A\Album One [2026]', 'ProbeArtist B\Album Two [2026]')

    # Every early exit is a `return` from THIS function, so the cleanup and the report below
    # always run and the failure count is always what the script exits with.
    function Invoke-HandoverTest {
        # The session id does not change when tscon moves it; the console's id does.
        $mySession = (Get-Process -Id $PID).SessionId
        $console   = [PnHandoverSession]::WTSGetActiveConsoleSessionId()
        if ($mySession -ne $console -and $ConsoleWaitSeconds -gt 0) {
            Say "  not in the console yet (session $mySession, console $console). Close the RDP window with the X now;"
            Say "  waiting up to $ConsoleWaitSeconds s for Reconnect-PnConsole.ps1 to move this session to the console."
            $consoleDeadline = (Get-Date).AddSeconds($ConsoleWaitSeconds)
            while ($mySession -ne $console -and (Get-Date) -lt $consoleDeadline) {
                Start-Sleep -Seconds 2
                $console = [PnHandoverSession]::WTSGetActiveConsoleSessionId()
            }
        }
        Verdict ($mySession -eq $console) "running in the console session (this is session $mySession, the console is $console)"
        if ($mySession -ne $console) {
            Say '  The clicks are only right at the console''s screen size. Close the RDP window with the X'
            Say '  right after starting this (Reconnect-PnConsole.ps1 must be registered -- DEPLOY.md step 10),'
            Say '  or register this as a task and close the window before it fires -- DEPLOY.md step 11.'
            return
        }

        if ([string]::IsNullOrWhiteSpace($TrackPath) -or -not (Test-Path -LiteralPath $TrackPath -PathType Leaf)) {
            Verdict $false "TrackPath '$TrackPath' is not a file. Pass a real audio file of 30 seconds or longer."
            return
        }
        $ext = [IO.Path]::GetExtension($TrackPath).ToLowerInvariant()
        if ((Get-PnAudioExtension) -notcontains $ext) {
            Verdict $false "'$ext' is not a type Platinum Notes accepts ($((Get-PnAudioExtension) -join ' '))."
            return
        }

        $cfg = Get-PnConfig -Path $ConfigPath
        $script:hoConfig = $cfg

        $watchers = @(Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
                      Where-Object { $_.CommandLine -like '*pn-pipeline.ps1*' })
        Verdict ($watchers.Count -eq 0) 'no pipeline watcher is running'
        if ($watchers.Count -gt 0) {
            # -Phase, not a plain stop: this test wants the box to itself NOW, and a plain
            # stop lets the batch in flight run all the way out first -- hours, if Platinum
            # Notes has just started mastering it.
            Say "  A watcher (pid $($watchers[0].ProcessId)) could stage or click at the same time. Run .\pn-control.ps1 stop -Phase first."
            return
        }

        foreach ($d in @($cfg.PnInputDir, $cfg.PnOutputDir)) {
            $items = @(Get-ChildItem -LiteralPath $d -Force -ErrorAction SilentlyContinue)
            Verdict ($items.Count -eq 0) "$d is empty"
            if ($items.Count -gt 0) {
                Say '  ADD FOLDER takes the whole staging root, so anything here would be processed too.'
                Say '  Look at what it is before removing it: a staged album may be the only copy.'
                return
            }
        }

        $app = Test-PnApplicationConfig -Config $cfg
        Verdict ([bool]$app.Ok) "Platinum Notes' settings match the config (checked: $($app.Checked))"
        foreach ($i in @($app.Issues)) { Say "    $i" }
        if (-not $app.Ok) { return }

        $script:hoStaged = $true
        foreach ($rel in $probeAlbums) {
            $d = [IO.Path]::Combine($cfg.PnInputDir, $rel)
            New-Item -ItemType Directory -Force -Path $d | Out-Null
            Copy-Item -LiteralPath $TrackPath -Destination ([IO.Path]::Combine($d, "01 track$ext"))
        }
        Say "  staged two probe albums, each holding '01 track$ext'"

        Start-PnApplication -Config $cfg
        Invoke-PnAddFolder -Path $cfg.PnInputDir          # throws if the dialog never opened or refused the folder
        Verdict $true 'ADD FOLDER opened the Browse For Folder dialog and it accepted the staging folder'

        Start-Sleep -Seconds 2
        Invoke-PnStartButton
        $outDir  = $cfg.PnOutputDir
        $started = Wait-PnProcessingStarted -FirstOutputTimeoutSeconds 180 `
            -CountOutputs { @(Get-ChildItem -LiteralPath $outDir -File -Recurse -Filter '*_pn.*' -ErrorAction SilentlyContinue).Count }.GetNewClosure() `
            -Retry { Invoke-PnStartButton }
        Verdict ([bool]$started.Started) "START was pressed and Platinum Notes began writing output (after $($started.Attempts) attempt(s); 2 is still a pass)"
        if (-not $started.Started) { return }

        $found    = @()
        $deadline = (Get-Date).AddSeconds($OutputTimeoutSeconds)
        while ((Get-Date) -lt $deadline) {
            $found = @(foreach ($rel in $probeAlbums) {
                Get-ChildItem -LiteralPath ([IO.Path]::Combine($outDir, $rel)) -File -Filter '01 track_pn.*' -ErrorAction SilentlyContinue
            })
            if ($found.Count -ge 2) { break }
            Start-Sleep -Seconds 5
        }
        [void](Wait-PnOutputsReady -OutputRoot $outDir -TimeoutSeconds 120)

        Verdict ($found.Count -ge 2) 'both outputs came back mirrored, one under each probe album'
        foreach ($f in $found) { Say "    $($f.FullName)  ($($f.Length) bytes)" }
        $loose = @(Get-ChildItem -LiteralPath $outDir -File -Filter '*_pn.*' -ErrorAction SilentlyContinue)
        Verdict ($loose.Count -eq 0) 'no output landed loose in PnOutputDir (mirroring is on)'
    }

    Say "=== PN handover test: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') on $env:COMPUTERNAME ==="
    Say "  module version    : $((Get-Module PnPipeline).Version)"
    Say "  running as        : $([Security.Principal.WindowsIdentity]::GetCurrent().Name)"
    Say "  track             : $TrackPath"
    Say ''

    try {
        Invoke-HandoverTest
    }
    catch {
        Verdict $false "threw: $($_.Exception.Message)"
        try { Say "  foreground at the time: $(Get-PnForegroundInfo)" } catch { }
        Say '  Run diagnose-clicks.ps1 the same way and compare its screenshot: each crosshair must sit on its button.'
    }
    finally {
        if ($script:hoStaged -and $null -ne $script:hoConfig) {
            Say ''
            Say 'cleanup'
            foreach ($root in @($script:hoConfig.PnInputDir, $script:hoConfig.PnOutputDir)) {
                foreach ($artist in $probeArtists) {
                    $p = [IO.Path]::Combine($root, $artist)
                    if (-not (Test-Path -LiteralPath $p)) { continue }
                    try   { Remove-Item -LiteralPath $p -Recurse -Force -ErrorAction Stop; Say "  removed $p" }
                    catch { Say "  could NOT remove $p ($($_.Exception.Message)). Delete it before the first real batch." }
                }
            }
            Say '  Clear the two probe tracks from Platinum Notes'' own queue before the first real batch.'
        }

        Say ''
        Say "=== $($script:hoFails) check(s) failed ==="

        if ($ReportPath) {
            try {
                $d = [IO.Path]::GetDirectoryName($ReportPath)
                if ($d -and -not (Test-Path -LiteralPath $d)) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
                if ($Append) { Add-Content -LiteralPath $ReportPath -Value $out -Encoding UTF8 }
                else         { Set-Content -LiteralPath $ReportPath -Value $out -Encoding UTF8 }
            }
            catch { Write-Warning "could not write the report to ${ReportPath}: $($_.Exception.Message)" }
        }
    }

    return $script:hoFails
} $TrackPath $ConfigPath $ReportPath $Append $OutputTimeoutSeconds $ConsoleWaitSeconds

exit ([int](@($fails)[-1]))
