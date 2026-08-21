<#
.SYNOPSIS
    Drives Platinum Notes 10 (Mixed In Key) from PowerShell: enqueues audio files
    and starts processing without manual GUI interaction.

.DESCRIPTION
    Platinum Notes 10 ships no CLI, no COM server and no scripting API, but it is a
    .NET 4.7.2 WPF app with two usable programmatic entry points:

      1. Command-line file arguments  -> App.ProcessArguments()
      2. A single-instance named pipe -> \\.\pipe\mik-pnpipe

    Both land on the same handler, which validates each argument as an existing file
    with a supported extension and publishes AddFilesToProcessingQueueMessage onto the
    app's internal message bus. That fills the queue but leaves each file at
    "Ready to Process" -- the app does not auto-start.

    Starting the run requires the "START PROCESSING" button. That button is NOT
    reachable via UI Automation: the WPF TabControl's content produces no automation
    peers at all (hit-testing anywhere inside it returns the TabControl itself), so
    this script uses a synthetic click at a position computed from the window rect.
    The button is anchored to the top-right of the window and the window has a minimum
    width, so the offset is stable across moves and resizes.

    Completion is detected from the filesystem, not the GUI: Platinum Notes writes
    "<name>_pn.<ext>" into the configured output folder and stamps every processed file
    with a "PlatinumNotes" tag containing a JSON record of what was applied.

.PARAMETER Path
    One or more audio files. Supported: .wav .mp3 .m4a .flac .aiff .aif

.PARAMETER TimeoutSeconds
    How long to wait for processing to finish. Default 600.

.PARAMETER NoStart
    Enqueue only; do not click START PROCESSING.

.EXAMPLE
    .\Invoke-PlatinumNotes.ps1 -Path "C:\Music\track.wav"

.EXAMPLE
    Get-ChildItem C:\Music\in -Filter *.flac | .\Invoke-PlatinumNotes.ps1
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, ValueFromPipeline = $true, ValueFromPipelineByPropertyName = $true)]
    [Alias('FullName')]
    [string[]]$Path,

    [int]$TimeoutSeconds = 600,

    [switch]$NoStart
)

begin {
    $ErrorActionPreference = 'Stop'
    $collected = New-Object System.Collections.ArrayList

    $script:ExePath = Join-Path $env:LOCALAPPDATA 'Programs\Mixed In Key\Platinum Notes 10\Platinum Notes.exe'
    $script:PipeName = 'mik-pnpipe'
    $script:Supported = @('.wav', '.mp3', '.m4a', '.flac', '.aiff', '.aif')

    # Button centre as an offset from the window's top-RIGHT corner, in device-independent
    # pixels (measured at 150% DPI: 220px right / 206px down of a 1650px-wide window).
    $script:BtnRightOffsetDip = 146.7
    $script:BtnTopOffsetDip = 137.3

    Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public class PnWin {
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int c);
    [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr h);
    [DllImport("user32.dll")] public static extern int  GetSystemMetrics(int i);
    [DllImport("user32.dll")] public static extern bool GetCursorPos(out POINT p);
    [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
    [DllImport("user32.dll")] public static extern uint SendInput(uint n, INPUT[] i, int cb);
    [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out RECT r);
    [DllImport("user32.dll")] public static extern uint GetDpiForWindow(IntPtr h);
    [DllImport("shcore.dll")] public static extern int  SetProcessDpiAwareness(int v);

    [StructLayout(LayoutKind.Sequential)] public struct RECT { public int L, T, R, B; }
    public struct POINT { public int X, Y; }
    [StructLayout(LayoutKind.Sequential)] public struct MOUSEINPUT {
        public int dx, dy; public uint mouseData, dwFlags, time; public IntPtr dwExtraInfo;
    }
    [StructLayout(LayoutKind.Explicit)] public struct INPUT {
        [FieldOffset(0)] public uint type;
        [FieldOffset(8)] public MOUSEINPUT mi;
    }
    public static void ClickAt(int x, int y) {
        int vx = GetSystemMetrics(76), vy = GetSystemMetrics(77);
        int vw = GetSystemMetrics(78), vh = GetSystemMetrics(79);
        var inputs = new INPUT[3];
        inputs[0].type = 0;
        inputs[0].mi.dx = (int)(((double)(x - vx) * 65535) / vw);
        inputs[0].mi.dy = (int)(((double)(y - vy) * 65535) / vh);
        inputs[0].mi.dwFlags = 0x0001 | 0x8000 | 0x4000;   // MOVE | ABSOLUTE | VIRTUALDESK
        inputs[1].type = 0; inputs[1].mi.dwFlags = 0x0002; // LEFTDOWN
        inputs[2].type = 0; inputs[2].mi.dwFlags = 0x0004; // LEFTUP
        SendInput((uint)inputs.Length, inputs, Marshal.SizeOf(typeof(INPUT)));
    }
}
"@
    try { [void][PnWin]::SetProcessDpiAwareness(2) } catch { }

    function Get-PnOutputFolder {
        $cfg = Get-ChildItem (Join-Path $env:LOCALAPPDATA 'Mixed_In_Key_LLC') -Recurse -Filter user.config -ErrorAction SilentlyContinue |
               Sort-Object LastWriteTime -Descending | Select-Object -First 1
        if (-not $cfg) { throw "Could not find Platinum Notes user.config; open the app once and set an output folder." }
        $xml = [xml](Get-Content $cfg.FullName)
        $node = $xml.configuration.userSettings.'Platinum_Notes.Properties.Settings'.setting |
                Where-Object { $_.name -eq 'OutputFolder' }
        $folder = $node.value
        if ([string]::IsNullOrWhiteSpace($folder)) {
            throw "Platinum Notes has no OutputFolder configured. Set one in the app's Personalize tab."
        }
        return $folder
    }

    function Get-PnProcess {
        Get-Process -Name 'Platinum Notes' -ErrorAction SilentlyContinue | Select-Object -First 1
    }

    function Test-PnPipe {
        [bool](@([System.IO.Directory]::GetFiles('\\.\pipe\')) -match "\\$($script:PipeName)$")
    }

    function Start-PnIfNeeded {
        if (Get-PnProcess) {
            if (-not (Test-PnPipe)) { throw "Platinum Notes is running but its pipe is absent; close and relaunch it." }
            return
        }
        if (-not (Test-Path $script:ExePath)) { throw "Platinum Notes not found at $($script:ExePath)" }
        Write-Verbose "Launching Platinum Notes..."
        Start-Process -FilePath $script:ExePath | Out-Null
        # The pipe is created when the main window first activates.
        $deadline = (Get-Date).AddSeconds(60)
        while ((Get-Date) -lt $deadline) {
            if (Test-PnPipe) { Start-Sleep -Milliseconds 1500; return }
            Start-Sleep -Milliseconds 500
        }
        throw "Timed out waiting for the '$($script:PipeName)' pipe to appear."
    }

    function Send-PnPaths([string[]]$Files) {
        # One message, '|'-joined, ANSI-encoded (the server decodes with Encoding.Default).
        $payload = $Files -join '|'
        $bytes = [System.Text.Encoding]::Default.GetBytes($payload)
        $pipe = New-Object System.IO.Pipes.NamedPipeClientStream('.', $script:PipeName, [System.IO.Pipes.PipeDirection]::Out)
        try {
            $pipe.Connect(5000)
            $pipe.Write($bytes, 0, $bytes.Length)
            $pipe.Flush()
        } finally { $pipe.Dispose() }
    }

    function Invoke-PnStartButton {
        $proc = Get-PnProcess
        if (-not $proc) { throw "Platinum Notes is not running." }
        $h = $proc.MainWindowHandle
        if ([PnWin]::IsIconic($h)) { [void][PnWin]::ShowWindow($h, 9) }
        [void][PnWin]::SetForegroundWindow($h)
        Start-Sleep -Milliseconds 800

        $r = New-Object PnWin+RECT
        [void][PnWin]::GetWindowRect($h, [ref]$r)
        $dpi = 96
        try { $dpi = [PnWin]::GetDpiForWindow($h) } catch { }
        if ($dpi -le 0) { $dpi = 96 }
        $scale = $dpi / 96.0

        $x = [int]($r.R - ($script:BtnRightOffsetDip * $scale))
        $y = [int]($r.T + ($script:BtnTopOffsetDip * $scale))
        Write-Verbose "Window $($r.L),$($r.T)-$($r.R),$($r.B) dpi=$dpi -> clicking $x,$y"

        $old = New-Object PnWin+POINT
        [void][PnWin]::GetCursorPos([ref]$old)
        [PnWin]::ClickAt($x, $y)
        Start-Sleep -Milliseconds 400
        [void][PnWin]::SetCursorPos($old.X, $old.Y)
    }
}

process {
    foreach ($p in $Path) { [void]$collected.Add($p) }
}

end {
    $files = foreach ($p in $collected) {
        $item = Get-Item -LiteralPath $p -ErrorAction Stop
        if ($script:Supported -notcontains $item.Extension.ToLower()) {
            Write-Warning "Skipping unsupported file type: $($item.FullName)"
            continue
        }
        $item
    }
    if (-not $files) { throw "No supported audio files to process." }

    $outFolder = Get-PnOutputFolder
    Write-Verbose "Output folder: $outFolder"

    Start-PnIfNeeded
    Send-PnPaths ($files.FullName)
    Write-Host "Enqueued $($files.Count) file(s)."

    if ($NoStart) {
        Write-Host "-NoStart specified; files are queued at 'Ready to Process'."
        return
    }

    Invoke-PnStartButton
    Write-Host "Started processing; waiting up to $TimeoutSeconds s..."

    # Expected output: "<basename>_pn.<configured extension>", searched recursively
    # because Platinum Notes mirrors input folder structure for multi-folder batches.
    $pending = @{}
    foreach ($f in $files) { $pending[[IO.Path]::GetFileNameWithoutExtension($f.Name) + '_pn'] = $f }

    $results = @{}
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline -and $pending.Count -gt 0) {
        foreach ($stem in @($pending.Keys)) {
            $hit = Get-ChildItem -LiteralPath $outFolder -Recurse -File -Filter "$stem.*" -ErrorAction SilentlyContinue |
                   Select-Object -First 1
            if ($hit -and $hit.Length -gt 0) {
                # Require the size to settle so we don't report a half-written file.
                $s1 = $hit.Length
                Start-Sleep -Milliseconds 1200
                $hit.Refresh()
                if ($hit.Length -eq $s1) {
                    $results[$stem] = [PSCustomObject]@{ Source = $pending[$stem]; File = $hit }
                    $pending.Remove($stem)
                }
            }
        }
        if ($pending.Count -gt 0) { Start-Sleep -Milliseconds 2000 }
    }

    foreach ($stem in $results.Keys) {
        [PSCustomObject]@{
            Source = $results[$stem].Source.FullName
            Output = $results[$stem].File.FullName
            Bytes  = $results[$stem].File.Length
            Status = 'Finished'
        }
    }
    foreach ($stem in $pending.Keys) {
        [PSCustomObject]@{
            Source = $pending[$stem].FullName
            Output = $null
            Bytes  = 0
            Status = 'NoOutput (errored, skipped as already-processed, or timed out)'
        }
    }
}
