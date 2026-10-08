<#
.SYNOPSIS
    Where would the ADD FOLDER and START clicks land on THIS machine, right now?

.DESCRIPTION
    READ-ONLY. It reads Platinum Notes' window geometry exactly the way the worker does,
    computes both click points with the worker's own formulas, and reports:

      session      whether this is the console session (the one the watcher runs in)
      screen       primary and virtual screen size, as a per-monitor-DPI-aware process sees it
      Platinum     version, window rectangle, DPI scale, minimised / maximised / foreground
      each point   the coordinates, whether they are on screen at all, and which window is
                   actually under them -- Platinum Notes, or something covering it
      screenshot   the whole screen with both points marked, so you can SEE whether each
                   mark sits on its button (a hit test only proves "inside PN's window")
      log          the most recent `process` lines from the pipeline log

    It never clicks, never moves the cursor and never changes a window. With -Launch it
    starts Platinum Notes if it is not already running, and nothing more.

    RUN IT THE WAY THE WATCHER RUNS. Interactively over RDP it describes your RDP session,
    whose resolution and scaling are usually NOT the console's. The question is what the
    console looks like with nobody connected, so run it from a one-off scheduled task as the
    pipeline account with an Interactive logon, disconnect, and read the report -- the same
    recipe as Test-PnUnattendedDesktop.ps1 in DEPLOY.md step 10f.

    THE FORMULAS BELOW ARE COPIED FROM Invoke-PnAddFolder AND Invoke-PnStartButton in
    Private\PnWorker.ps1. If those change, change these, or this reports the wrong points.

.EXAMPLE
    .\diagnose-clicks.ps1 -ConfigPath C:\pn-live\config.psd1
.EXAMPLE
    .\diagnose-clicks.ps1 -Launch -ReportPath C:\pn-click-probe.txt -Append
#>
[CmdletBinding()]
param(
    [string]$ConfigPath,
    [string]$ReportPath,
    [switch]$Append,
    [switch]$Launch,
    [switch]$NoScreenshot
)

$ErrorActionPreference = 'Stop'

# In an ADVANCED script $PSScriptRoot is EMPTY while param() defaults are evaluated under
# `powershell.exe -File`. Resolve in the body -- see the note in pn-pipeline.ps1.
if ([string]::IsNullOrWhiteSpace($ConfigPath)) { $ConfigPath = Join-Path $PSScriptRoot 'config.psd1' }

# SAY WHICH CONFIG, AND SAY IT HERE. There is no config.psd1 next to this script on a
# development box -- it is the production file and it is gitignored -- so the documented
# command `.\diagnose-clicks.ps1 -Launch` died 40 lines later inside Private\Config.ps1
# with a bare "Config file not found", which reads like a broken install rather than a
# missing argument. Measured 2026-09-23, driving the live-drive handoff's own step 2.
if (-not (Test-Path -LiteralPath $ConfigPath)) {
    throw @"
No config at '$ConfigPath'.

This probe reads PnExePath (and the log directory) from a config, and there is normally no
config.psd1 beside this script outside the production box. Pass the one you are driving:

    .\diagnose-clicks.ps1 -Launch -ConfigPath C:\pn-live\config.psd1
"@
}

Import-Module (Join-Path $PSScriptRoot 'PnPipeline.psd1') -Force
$pnModule = @(Get-Module PnPipeline)[-1]

$fails = & $pnModule {
    param($ConfigPath, $ReportPath, $Append, $Launch, $NoScreenshot)

    $out = New-Object System.Collections.Generic.List[string]
    function Say { param([string]$m) $out.Add($m); Write-Host $m }
    $script:probeFails = 0
    function Verdict { param([bool]$Ok, [string]$Text)
        if ($Ok) { Say "  [PASS] $Text" } else { $script:probeFails++; Say "  [FAIL] $Text" }
    }

    # FIRST, before any UI call: exactly what the worker does, and the reason is the same --
    # a DPI-unaware process reads virtualized geometry and every computed point is wrong.
    $awareness = Assert-PnDpiAware

    if (-not ('PnClickProbe' -as [type])) {
        Add-Type -TypeDefinition @"
using System;
using System.Text;
using System.Runtime.InteropServices;
public class PnClickProbe {
    [StructLayout(LayoutKind.Sequential)] public struct PT { public int X, Y; }
    [DllImport("user32.dll")] public static extern IntPtr WindowFromPoint(PT p);
    [DllImport("user32.dll")] public static extern IntPtr GetAncestor(IntPtr h, uint flags);
    [DllImport("user32.dll")] public static extern bool IsZoomed(IntPtr h);
    [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr h);
    [DllImport("user32.dll")] public static extern int GetSystemMetrics(int i);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetWindowTextW(IntPtr h, StringBuilder s, int n);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("kernel32.dll")] public static extern uint WTSGetActiveConsoleSessionId();
}
"@
    }

    function Describe-Window { param([IntPtr]$Handle)
        if ($Handle -eq [IntPtr]::Zero) { return [PSCustomObject]@{ Handle = $Handle; Pid = 0; Text = '(none)' } }
        $procId = [uint32]0
        [void][PnClickProbe]::GetWindowThreadProcessId($Handle, [ref]$procId)
        $sb = New-Object System.Text.StringBuilder 512
        [void][PnClickProbe]::GetWindowTextW($Handle, $sb, 512)
        $name = try { (Get-Process -Id $procId -ErrorAction Stop).ProcessName } catch { 'unknown' }
        return [PSCustomObject]@{ Handle = $Handle; Pid = $procId; Text = "hwnd=$Handle pid=$procId ($name) title='$($sb.ToString())'" }
    }

    $cfg = Get-PnConfig -Path $ConfigPath

    Say "=== PN click probe: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') on $env:COMPUTERNAME ==="
    Say "  module version    : $((Get-Module PnPipeline).Version)"
    Say ''

    # ---------------------------------------------------------------- session
    Say '1. session'
    $mySession = (Get-Process -Id $PID).SessionId
    $console   = [PnClickProbe]::WTSGetActiveConsoleSessionId()
    Say "  running as        : $([Security.Principal.WindowsIdentity]::GetCurrent().Name)"
    Say "  SESSIONNAME       : $env:SESSIONNAME   (session $mySession, console is $console)"
    if ($mySession -ne $console) {
        Say '  NOTE: NOT the console session. These numbers describe THIS session, not the one the'
        Say '        watcher clicks in. Re-run from a scheduled task with nobody connected.'
    }

    # ---------------------------------------------------------------- screen
    Say ''
    Say '2. screen (as a per-monitor-DPI-aware process sees it)'
    Say "  DPI awareness     : $awareness   (2 = per-monitor; the worker requires >= 1)"
    $sw = [PnClickProbe]::GetSystemMetrics(0);  $sh = [PnClickProbe]::GetSystemMetrics(1)
    $vx = [PnClickProbe]::GetSystemMetrics(76); $vy = [PnClickProbe]::GetSystemMetrics(77)
    $vw = [PnClickProbe]::GetSystemMetrics(78); $vh = [PnClickProbe]::GetSystemMetrics(79)
    Say "  primary screen    : ${sw}x${sh}"
    Say "  virtual screen    : ${vw}x${vh} at ($vx,$vy)"

    # ---------------------------------------------------------------- Platinum Notes
    Say ''
    Say '3. Platinum Notes'
    try { Say "  exe version       : $((Get-Item -LiteralPath $cfg.PnExePath).VersionInfo.FileVersion)   ($($cfg.PnExePath))" }
    catch { Say "  exe version       : could not read $($cfg.PnExePath): $($_.Exception.Message)" }

    $proc = Get-Process -Name 'Platinum Notes' -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -eq $proc -and $Launch) {
        Say '  not running; launching it (-Launch)'
        Invoke-PnApplicationLaunch -Config $cfg
        $proc = Get-Process -Name 'Platinum Notes' -ErrorAction SilentlyContinue | Select-Object -First 1
    }

    $win = $null
    if ($null -eq $proc) {
        Verdict $false 'Platinum Notes is not running (open it, or pass -Launch)'
    }
    else {
        try { $win = Get-PnMainWindow } catch { Verdict $false "Get-PnMainWindow: $($_.Exception.Message)" }
    }

    if ($null -ne $win) {
        $geo = Get-PnWindowGeometry -Handle $win.Handle
        Say "  pid               : $($win.Process.Id)"
        Say "  window rect       : L=$($geo.Left) T=$($geo.Top) R=$($geo.Right) B=$($geo.Bottom)  ($($geo.Width)x$($geo.Height) px)"
        Say ("  DPI scale         : {0}  ->  window is {1:N0} x {2:N0} DIP" -f $geo.Scale, ($geo.Width / $geo.Scale), ($geo.Height / $geo.Scale))
        # The click scale is the MONITOR's (Resolve-PnClickScale). Both readings, because a
        # window that disagrees with its monitor is exactly what broke the clicks on 10-08.
        $dpiNote = ''
        if ($geo.MonitorDpi -gt 0 -and $geo.WindowDpi -gt 0 -and $geo.MonitorDpi -ne $geo.WindowDpi) {
            $dpiNote = '   (differ: the clicks use the monitor''s)'
        }
        Say "  DPI monitor/window: $($geo.MonitorDpi) / $($geo.WindowDpi)$dpiNote"
        Say "  minimised         : $([PnClickProbe]::IsIconic($win.Handle))"
        Say "  maximised         : $([PnClickProbe]::IsZoomed($win.Handle))"
        # Informational, not a verdict. This probe never brings Platinum Notes forward -- the
        # worker does that before each click -- and run from a hidden task the foreground is
        # usually the probe's OWN PowerShell window (seen on production, 2026-09-13). What
        # decides a click is the window UNDER each point, checked below.
        $fg = [PnClickProbe]::GetForegroundWindow()
        Say "  foreground        : $((Describe-Window $fg).Text)"
        # WHICH edge, not just whether. The two formulas below anchor to LEFT, TOP and
        # RIGHT and to nothing else, so only those three can carry a click off screen.
        # MEASURED 2026-09-23 on the dev box: Platinum Notes' window is a FIXED
        # 1650x1106 px at 150% scaling -- SetWindowPos with heights from 900 to 1200 all
        # came back 1106 -- which is 26 px taller than a 1080p screen. A bottom edge off
        # screen was therefore un-clearable there, and the old blanket verdict FAILED on
        # every run for a reason no operator could act on and that provably cannot move
        # a click. An unfixable FAIL is how a probe stops being read.
        $offEdges = @()
        if ($geo.Left   -lt $vx)         { $offEdges += 'left' }
        if ($geo.Top    -lt $vy)         { $offEdges += 'top' }
        if ($geo.Right  -gt ($vx + $vw)) { $offEdges += 'right' }
        if ($geo.Bottom -gt ($vy + $vh)) { $offEdges += 'bottom' }
        $anchored = @($offEdges | Where-Object { $_ -ne 'bottom' })
        if ([PnClickProbe]::IsZoomed($win.Handle)) {
            # A maximised window's rect includes its resize frame, a few pixels past every
            # screen edge, so "not wholly on screen" is its normal state rather than a finding.
            $shown = $(if ($offEdges.Count) { $offEdges -join ', ' } else { 'none' })
            Say "  edges off screen  : $shown (maximised: its frame overhangs the screen edges by design)"
        }
        else {
            if ($offEdges -contains 'bottom' -and $anchored.Count -eq 0) {
                Say '  edges off screen  : bottom (no click point is anchored to it; not a finding)'
            }
            Verdict ($anchored.Count -eq 0) ("no click-bearing edge is off screen" +
                $(if ($anchored.Count) { " -- $($anchored -join ', ') is off screen, and every point anchored to it moves off screen too" } else { '' }))
        }

        # ------------------------------------------------------------ the two points
        # COPIED FROM Private\PnWorker.ps1 -- keep in step.
        $points = @(
            [PSCustomObject]@{ Name = 'ADD FOLDER'; Anchor = 'left +146.7 DIP, top +195.0 DIP'
                               X = [int]($geo.Left  + (146.7 * $geo.Scale)); Y = [int]($geo.Top + (195.0 * $geo.Scale)) }
            [PSCustomObject]@{ Name = 'START';      Anchor = 'right -146.7 DIP, top +137.3 DIP'
                               X = [int]($geo.Right - (146.7 * $geo.Scale)); Y = [int]($geo.Top + (137.3 * $geo.Scale)) }
        )

        Say ''
        Say '4. click points'
        foreach ($p in $points) {
            Say "  $($p.Name) at ($($p.X),$($p.Y))   [$($p.Anchor)]"
            $onScreen = ($p.X -ge $vx) -and ($p.X -lt ($vx + $vw)) -and ($p.Y -ge $vy) -and ($p.Y -lt ($vy + $vh))
            Verdict $onScreen "$($p.Name) point is on screen"

            $pt = New-Object PnClickProbe+PT
            $pt.X = $p.X; $pt.Y = $p.Y
            $under = [PnClickProbe]::WindowFromPoint($pt)
            $root  = [PnClickProbe]::GetAncestor($under, 2)     # GA_ROOT
            $d = Describe-Window $root
            Say "    window under it : $($d.Text)"
            Verdict ($root -eq $win.Handle) "$($p.Name) point lands inside Platinum Notes' main window"
        }

        # ------------------------------------------------------------ screenshot
        if (-not $NoScreenshot) {
            Say ''
            Say '5. screenshot'
            try {
                Add-Type -AssemblyName System.Drawing
                $bmp = New-Object System.Drawing.Bitmap $vw, $vh
                $g   = [System.Drawing.Graphics]::FromImage($bmp)
                $g.CopyFromScreen($vx, $vy, 0, 0, $bmp.Size)
                $pen  = New-Object System.Drawing.Pen ([System.Drawing.Color]::Red), 3
                $font = New-Object System.Drawing.Font 'Arial', 12, ([System.Drawing.FontStyle]::Bold)
                $pen2 = New-Object System.Drawing.Pen ([System.Drawing.Color]::Lime), 2
                $g.DrawRectangle($pen2, $geo.Left - $vx, $geo.Top - $vy, $geo.Width - 1, $geo.Height - 1)
                foreach ($p in $points) {
                    $cx = $p.X - $vx; $cy = $p.Y - $vy
                    $g.DrawEllipse($pen, $cx - 16, $cy - 16, 32, 32)
                    $g.DrawLine($pen, $cx - 24, $cy, $cx + 24, $cy)
                    $g.DrawLine($pen, $cx, $cy - 24, $cx, $cy + 24)
                    $g.DrawString($p.Name, $font, [System.Drawing.Brushes]::Red, $cx + 20, $cy + 14)
                }
                $g.Dispose()
                $dir  = if ($ReportPath) { [IO.Path]::GetDirectoryName($ReportPath) } else { $env:TEMP }
                $shot = [IO.Path]::Combine($dir, "pn-clicks-$(Get-Date -Format 'yyyyMMdd-HHmmss').png")
                $bmp.Save($shot, [System.Drawing.Imaging.ImageFormat]::Png)
                $bmp.Dispose()
                Say "  saved             : $shot"
                Say '  Red crosshairs are the click points; the green box is the window rect. Each'
                Say '  crosshair must sit ON its button. Inside the window but off the button means the'
                Say '  layout differs from the one the offsets were measured against.'
            }
            catch { Say "  screenshot failed : $($_.Exception.Message)" }
        }
    }

    # ---------------------------------------------------------------- log
    Say ''
    Say '6. recent process lines from the pipeline log'
    $logs = @(Get-ChildItem -LiteralPath $cfg.LogDir -Filter 'pipeline-*.log' -File -ErrorAction SilentlyContinue |
              Sort-Object Name -Descending | Select-Object -First 3)
    $lines = @()
    foreach ($l in $logs) {
        # Read-PnFileWithRetry THROWS on a file that stays locked, and -ErrorAction does not
        # stop a throw. The watcher is appending to today's log, so catch it and move on.
        try { $text = [string](Read-PnFileWithRetry -Path $l.FullName) }
        catch { Say "  could not read $($l.Name): $($_.Exception.Message)"; continue }
        $lines += @($text -split "`r?`n" | Where-Object { $_ -match "`t(process|preflight)`t" })
    }
    if ($lines.Count -eq 0) { Say '  (none found)' }
    else { $lines | Sort-Object | Select-Object -Last 15 | ForEach-Object { Say "  $_" } }

    Say ''
    Say "=== $($script:probeFails) check(s) failed ==="

    if ($ReportPath) {
        $d = [IO.Path]::GetDirectoryName($ReportPath)
        if ($d -and -not (Test-Path -LiteralPath $d)) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
        if ($Append) { Add-Content -LiteralPath $ReportPath -Value $out -Encoding UTF8 }
        else         { Set-Content -LiteralPath $ReportPath -Value $out -Encoding UTF8 }
    }
    return $script:probeFails
} $ConfigPath $ReportPath $Append $Launch $NoScreenshot

exit ([int](@($fails)[-1]))
