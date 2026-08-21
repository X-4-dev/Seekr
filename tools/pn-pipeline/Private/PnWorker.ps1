function Wait-PnOutput {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][int]$ExpectedCount,
        [Parameter(Mandatory)][int]$StallTimeoutSeconds,
        [Parameter(Mandatory)][int]$CeilingMinutes,
        [Parameter(Mandatory)][scriptblock]$ListFiles,
        [Parameter(Mandatory)][scriptblock]$GetNow
    )

    $start         = & $GetNow
    $lastProgress  = $start
    $lastSignature = ''

    while ($true) {
        $files = @(& $ListFiles)
        $now   = & $GetNow

        if ($files.Count -ge $ExpectedCount) {
            return [PSCustomObject]@{ Completed = $true; Reason = 'complete' }
        }

        # Progress is either a new file appearing or an existing one growing.
        $signature = (($files | Sort-Object Name | ForEach-Object { "$($_.Name):$($_.Length)" }) -join '|')
        if ($signature -ne $lastSignature) {
            $lastSignature = $signature
            $lastProgress  = $now
        }

        if (($now - $lastProgress).TotalSeconds -ge $StallTimeoutSeconds) {
            return [PSCustomObject]@{ Completed = $false; Reason = 'stalled' }
        }
        if (($now - $start).TotalMinutes -ge $CeilingMinutes) {
            return [PSCustomObject]@{ Completed = $false; Reason = 'ceiling' }
        }
    }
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
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string[]]$Paths,
        [int]$MaxMessageBytes = 16384
    )

    # Several messages are safe: enqueuing never auto-starts, so every chunk lands in
    # the paused queue and the later click starts the whole batch at once.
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

        return [PSCustomObject]@{ Success = $true; Reason = 'mock' }
    }

    return $obj
}

function New-PnRealWorker {
    param([Parameter(Mandatory)][hashtable]$Config)

    $obj = [PSCustomObject]@{ Config = $Config }

    $obj | Add-Member -MemberType ScriptMethod -Name ProcessBatch -Value {
        param([string]$InputRoot, [string]$OutputRoot, [string[]]$AudioPaths)

        if ($AudioPaths.Count -eq 0) {
            return [PSCustomObject]@{ Success = $false; Reason = 'no audio files' }
        }

        Start-PnApplication -Config $this.Config
        Send-PnPipePaths -Paths $AudioPaths
        Invoke-PnStartButton

        $expected = $AudioPaths.Count
        $outRoot  = $OutputRoot
        $result = Wait-PnOutput `
            -ExpectedCount       $expected `
            -StallTimeoutSeconds ([int]$this.Config.StallTimeoutSeconds) `
            -CeilingMinutes      ([int]$this.Config.PnBatchCeilingHours * 60) `
            -GetNow              { Get-Date } `
            -ListFiles           {
                Start-Sleep -Seconds 5
                # Recursive: PN mirrors the input tree, so outputs sit under <relpath>.
                return @(Get-ChildItem -LiteralPath $outRoot -File -Recurse -Filter '*_pn.*' -ErrorAction SilentlyContinue)
            }.GetNewClosure()

        if ($result.Completed) {
            return [PSCustomObject]@{ Success = $true; Reason = 'complete' }
        }
        # A stall is not fatal to the batch: Collect ships whatever completed and
        # quarantines the remainder.
        return [PSCustomObject]@{ Success = $false; Reason = $result.Reason }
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
    Start-Process -FilePath $Config.PnExePath | Out-Null

    # The pipe is created when the main window first activates.
    $deadline = (Get-Date).AddSeconds(60)
    while ((Get-Date) -lt $deadline) {
        if (@([System.IO.Directory]::GetFiles('\\.\pipe\')) -match '\\mik-pnpipe$') {
            Start-Sleep -Seconds 2
            return
        }
        Start-Sleep -Milliseconds 500
    }
    throw "Timed out waiting for the mik-pnpipe named pipe."
}

function Invoke-PnStartButton {
    [CmdletBinding()]
    param()

    Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public class PnClick {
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
        inputs[0].mi.dwFlags = 0x0001 | 0x8000 | 0x4000;
        inputs[1].type = 0; inputs[1].mi.dwFlags = 0x0002;
        inputs[2].type = 0; inputs[2].mi.dwFlags = 0x0004;
        SendInput((uint)inputs.Length, inputs, Marshal.SizeOf(typeof(INPUT)));
    }
}
"@ -ErrorAction SilentlyContinue

    try { [void][PnClick]::SetProcessDpiAwareness(2) } catch { }

    $proc = Get-Process -Name 'Platinum Notes' -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -eq $proc) { throw "Platinum Notes is not running." }
    $h = $proc.MainWindowHandle
    if ($h -eq [IntPtr]::Zero) { throw "Platinum Notes has no main window." }

    if ([PnClick]::IsIconic($h)) { [void][PnClick]::ShowWindow($h, 9) }
    [void][PnClick]::SetForegroundWindow($h)
    Start-Sleep -Milliseconds 800

    $r = New-Object PnClick+RECT
    [void][PnClick]::GetWindowRect($h, [ref]$r)
    $dpi = 96
    try { $dpi = [PnClick]::GetDpiForWindow($h) } catch { }
    if ($dpi -le 0) { $dpi = 96 }
    $scale = $dpi / 96.0

    $x = [int]($r.R - (146.7 * $scale))
    $y = [int]($r.T + (137.3 * $scale))

    $old = New-Object PnClick+POINT
    [void][PnClick]::GetCursorPos([ref]$old)
    [PnClick]::ClickAt($x, $y)
    Start-Sleep -Milliseconds 400
    [void][PnClick]::SetCursorPos($old.X, $old.Y)
}
