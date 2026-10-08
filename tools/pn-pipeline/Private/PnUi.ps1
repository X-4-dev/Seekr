# Win32 plumbing for driving Platinum Notes' GUI.
#
# Split out of PnWorker.ps1 because the enqueue mechanism changed: the named pipe can
# only add individual FILES, and Platinum Notes only mirrors its input tree into its
# output tree when a FOLDER is added. Measured 2026-08-21 -- pipe-fed batches land flat
# in the output folder and identically named tracks across albums silently overwrite one
# another. Everything here exists to drive ADD FOLDER instead.

function Initialize-PnUiType {
    if ('PnUi' -as [type]) { return }

    Add-Type -TypeDefinition @"
using System;
using System.Text;
using System.Runtime.InteropServices;

public class PnUi {
    // --- DPI ---------------------------------------------------------------
    [DllImport("shcore.dll")] public static extern int SetProcessDpiAwareness(int v);
    [DllImport("shcore.dll")] public static extern int GetProcessDpiAwareness(IntPtr h, out int v);
    [DllImport("user32.dll")] public static extern uint GetDpiForWindow(IntPtr h);
    // The click scale comes from the MONITOR, not the window -- see Resolve-PnClickScale.
    [DllImport("shcore.dll")] public static extern int GetDpiForMonitor(IntPtr m, int type, out uint x, out uint y);

    // --- windows -----------------------------------------------------------
    public delegate bool EnumProc(IntPtr h, IntPtr l);
    [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc cb, IntPtr l);
    [DllImport("user32.dll")] public static extern int GetWindowText(IntPtr h, StringBuilder s, int n);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] public static extern void keybd_event(byte vk, byte scan, uint flags, UIntPtr extra);
    [DllImport("user32.dll")] public static extern bool AttachThreadInput(uint from, uint to, bool attach);
    [DllImport("kernel32.dll")] public static extern uint GetCurrentThreadId();
    // ShowWindowASYNC, and never plain ShowWindow, for the same reason as
    // SendMessageTimeout below: this is called on Platinum Notes' window, which belongs to
    // another process, in the routine that runs immediately before the clicks.
    //
    // MEASURED 2026-08-26 against a window whose UI thread was deliberately blocked:
    //     ShowWindow(SW_RESTORE)   : STILL BLOCKED after 8020 ms
    //     ShowWindow(SW_MINIMIZE)  : returned after 202 ms
    //     ShowWindowAsync(RESTORE) : returned after 166 ms
    //     SetForegroundWindow      : returned after 166 ms
    //     IsIconic                 : returned after 186 ms
    //
    // A restore has to be acknowledged by the owning thread; async posts and returns.
    // Nothing here reads the result -- every call site is [void] and
    // Assert-PnForegroundWindow re-checks GetForegroundWindow afterwards with retries --
    // so the asynchronous form is the better fit as well as the safe one.
    [DllImport("user32.dll")] public static extern bool ShowWindowAsync(IntPtr h, int c);
    [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr h);
    [DllImport("user32.dll")] public static extern bool IsZoomed(IntPtr h);
    [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out RECT r);
    // The monitor's WORK AREA, to check a "maximised" window actually fills it. IsZoomed
    // alone is not enough: Platinum Notes can report zoomed at less than full size (see
    // Assert-PnWindowMaximized).
    [DllImport("user32.dll")] public static extern IntPtr MonitorFromWindow(IntPtr h, uint flags);
    [DllImport("user32.dll")] public static extern bool GetMonitorInfo(IntPtr m, ref MONITORINFO mi);
    // SendMessageTIMEOUT, and never plain SendMessage. SendMessage blocks the CALLING
    // thread until the TARGET window's thread dispatches the message, and a window that
    // has stopped pumping never does -- there is no timeout and no way out.
    //
    // MEASURED 2026-08-26 against a window whose UI thread was deliberately blocked:
    //     plain SendMessage         : still blocked after 10s (the hang)
    //     SendMessageTimeout(2000ms): returned failure after 2058ms
    //     the same, against a live window: succeeded in 2ms
    //
    // Reported the same day: a Platinum Notes click missed, and the watcher hung inside
    // this call. The operator clicked by hand, PN mastered the whole batch, and the
    // pipeline stayed stuck -- because it was not polling for anything, it was parked
    // inside a Win32 call that was never coming back. Every other wait in PnWorker.ps1
    // is bounded; this was the one hole.
    //
    // SMTO_ABORTIFHUNG (0x0002) returns immediately if the target is already known-hung
    // rather than serving out the full timeout.
    [DllImport("user32.dll", SetLastError = true)]
    public static extern IntPtr SendMessageTimeout(IntPtr h, uint m, IntPtr w, IntPtr l,
                                                   uint flags, uint timeoutMs, out IntPtr result);

    // --- synthetic input ---------------------------------------------------
    [DllImport("user32.dll")] public static extern int  GetSystemMetrics(int i);
    [DllImport("user32.dll")] public static extern bool GetCursorPos(out POINT p);
    [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
    [DllImport("user32.dll")] public static extern uint SendInput(uint n, INPUT[] i, int cb);

    // --- cross-process memory (for BFFM_SETSELECTION) ----------------------
    [DllImport("kernel32.dll")] public static extern IntPtr OpenProcess(uint a, bool inherit, uint pid);
    [DllImport("kernel32.dll")] public static extern IntPtr VirtualAllocEx(IntPtr p, IntPtr addr, uint size, uint type, uint protect);
    [DllImport("kernel32.dll")] public static extern bool VirtualFreeEx(IntPtr p, IntPtr addr, uint size, uint type);
    [DllImport("kernel32.dll")] public static extern bool WriteProcessMemory(IntPtr p, IntPtr addr, byte[] buf, uint n, out UIntPtr written);
    [DllImport("kernel32.dll")] public static extern bool CloseHandle(IntPtr h);

    [StructLayout(LayoutKind.Sequential)] public struct RECT { public int L, T, R, B; }
    [StructLayout(LayoutKind.Sequential)] public struct MONITORINFO {
        public int cbSize; public RECT rcMonitor; public RECT rcWork; public uint dwFlags;
    }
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

    // FindWindow is deliberately not used: a null class name passed from PowerShell
    // marshals to an empty string, and the search then matches nothing at all.
    public static IntPtr FindWindowByTitle(uint pid, string title) {
        IntPtr found = IntPtr.Zero;
        EnumWindows(delegate(IntPtr h, IntPtr l) {
            uint p; GetWindowThreadProcessId(h, out p);
            if (p != pid || !IsWindowVisible(h)) return true;
            var t = new StringBuilder(512); GetWindowText(h, t, 512);
            if (t.ToString() == title) { found = h; return false; }
            return true;
        }, IntPtr.Zero);
        return found;
    }

    // The Browse For Folder dialog has no path edit box, and its tree root is the
    // Desktop, so a typed path is useless. BFFM_SETSELECTIONW (WM_USER+103) takes a
    // pointer that must be valid in the DIALOG's address space, hence the remote write.
    public static bool SelectFolder(IntPtr dlg, uint pid, string path) {
        IntPtr hProc = OpenProcess(0x0008 | 0x0010 | 0x0020, false, pid);
        if (hProc == IntPtr.Zero) return false;
        try {
            byte[] bytes = Encoding.Unicode.GetBytes(path + "\0");
            IntPtr remote = VirtualAllocEx(hProc, IntPtr.Zero, (uint)bytes.Length, 0x1000 | 0x2000, 0x04);
            if (remote == IntPtr.Zero) return false;
            try {
                UIntPtr written;
                if (!WriteProcessMemory(hProc, remote, bytes, (uint)bytes.Length, out written)) return false;
                // BFFM_SETSELECTION. False when the dialog will not answer, so the caller
                // fails the handover instead of waiting on it for ever.
                return SendTimed(dlg, 0x0400 + 103, (IntPtr)1, remote);
            }
            finally { VirtualFreeEx(hProc, remote, 0, 0x8000); }
        }
        finally { CloseHandle(hProc); }
    }

    // Every message this class sends goes through here. 5s is generous for a dialog that
    // is answering at all -- a live window replies in single-digit milliseconds -- and
    // short enough that a dead one is reported rather than waited on.
    static bool SendTimed(IntPtr h, uint msg, IntPtr w, IntPtr l) {
        IntPtr result;
        const uint SMTO_ABORTIFHUNG = 0x0002;
        return SendMessageTimeout(h, msg, w, l, SMTO_ABORTIFHUNG, 5000, out result) != IntPtr.Zero;
    }

    public static bool ClickOk(IntPtr dlg) {
        return SendTimed(dlg, 0x0111, (IntPtr)1, IntPtr.Zero);   // WM_COMMAND, IDOK
    }
}
"@
}

function Assert-PnDpiAware {
    <#
        Must run before ANY window geometry is read.

        SetProcessDpiAwareness fails with E_ACCESSDENIED once the process has touched a
        UI API, and it returns an HRESULT rather than throwing -- so a discarded return
        value leaves the process DPI-UNAWARE, GetWindowRect reports virtualized
        coordinates (1100x700 instead of the real 1650x1050 at 150% scaling), and every
        computed click lands on dead space. A missed click is indistinguishable from
        Platinum Notes failing: the batch just stalls and Collect quarantines all of it.
        So this verifies rather than hopes.
    #>
    [CmdletBinding()]
    param()

    Initialize-PnUiType
    [void][PnUi]::SetProcessDpiAwareness(2)

    $level = 0
    [void][PnUi]::GetProcessDpiAwareness([IntPtr]::Zero, [ref]$level)
    if ($level -lt 1) {
        throw "This process is DPI-unaware, so every computed click point would be wrong. Set DPI awareness before any UI call."
    }
    return $level
}

function Get-PnMainWindow {
    [CmdletBinding()]
    param()

    $proc = Get-Process -Name 'Platinum Notes' -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -eq $proc) { throw 'Platinum Notes is not running.' }
    if ($proc.MainWindowHandle -eq [IntPtr]::Zero) { throw 'Platinum Notes has no main window.' }

    return [PSCustomObject]@{ Process = $proc; Handle = $proc.MainWindowHandle }
}

function Get-PnWindowGeometry {
    [CmdletBinding()]
    param([Parameter(Mandatory)][IntPtr]$Handle)

    $r = New-Object PnUi+RECT
    [void][PnUi]::GetWindowRect($Handle, [ref]$r)

    $windowDpi = 0
    try { $windowDpi = [int][PnUi]::GetDpiForWindow($Handle) } catch { }

    # MONITOR_DEFAULTTONEAREST = 2, MDT_EFFECTIVE_DPI = 0. 0 = could not be read.
    $monitorDpi = 0
    try {
        $m = [PnUi]::MonitorFromWindow($Handle, 2)
        $dx = [uint32]0; $dy = [uint32]0
        if ($m -ne [IntPtr]::Zero -and [PnUi]::GetDpiForMonitor($m, 0, [ref]$dx, [ref]$dy) -eq 0) { $monitorDpi = [int]$dx }
    } catch { }

    return [PSCustomObject]@{
        Left = $r.L; Top = $r.T; Right = $r.R; Bottom = $r.B
        Width = ($r.R - $r.L); Height = ($r.B - $r.T)
        Scale = (Resolve-PnClickScale -MonitorDpi $monitorDpi -WindowDpi $windowDpi)
        # Both raw readings, for diagnose-clicks.ps1: when they differ, Scale is the monitor's.
        MonitorDpi = $monitorDpi; WindowDpi = $windowDpi
    }
}

function Resolve-PnClickScale {
    <#
        The factor that turns the DIP click offsets into physical pixels: the DPI of the
        MONITOR Platinum Notes is shown on, over 96. The window's own DPI only when the
        monitor's cannot be read, and 1.0 when neither can.

        WHY NOT THE WINDOW'S DPI (2026-10-08, WIN-21GIN19L4E0). MEASURED: at the 1024x768
        console, at 100%, GetDpiForWindow said 144 for Platinum Notes, while the click
        probe's screenshot had both buttons exactly at the offsets times 1.0. The 1.5 put
        ADD FOLDER on the empty queue below the button and START beside OPEN OUTPUT
        FOLDER; every handover in that session missed. PROBABLE MECHANISM (not measured):
        PN is not per-monitor DPI aware, so its window reports the session's SYSTEM DPI,
        fixed when the session signed in -- over RDP, from a client at 150% -- and Windows
        scales the window to whatever monitor it is shown on after tscon. Where window and
        monitor agree (a session signed in at the console, or a per-monitor-aware PN),
        this gives the same answer as before.
    #>
    [CmdletBinding()]
    param([int]$MonitorDpi, [int]$WindowDpi)
    if ($MonitorDpi -gt 0) { return ($MonitorDpi / 96.0) }
    if ($WindowDpi  -gt 0) { return ($WindowDpi  / 96.0) }
    return 1.0
}

function Assert-PnForegroundWindow {
    <#
        Brings a window forward and VERIFIES it got there, retrying a few times.

        SetForegroundWindow is refused by Windows for a process that does not own the
        current foreground window and has had no recent user input -- which is exactly the
        state when the operator is watching or clicking the PowerShell terminal. The call
        returns FALSE and the old code discarded it.

        That is not a cosmetic omission. GetWindowRect returns Platinum Notes' true screen
        coordinates even while it is completely obscured, so the computed click point stays
        correct and ClickAt fires a real click at it -- onto whatever window is on top,
        usually the terminal. The symptom is "ADD FOLDER did not open the Browse For Folder
        dialog", indistinguishable from a wrong coordinate or a broken install. Diagnosed
        on the deployment server 2026-08-23; restarting Platinum Notes appeared to "fix" it
        only because that made PN the foreground window.

        Same family as SetProcessDpiAwareness, whose discarded HRESULT Assert-PnDpiAware
        already guards. The lesson was learned once and not applied here.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][IntPtr]$Handle,
        [Parameter(Mandatory)][scriptblock]$SetForeground,
        [Parameter(Mandatory)][scriptblock]$GetForeground,
        [int]$Attempts = 3
    )

    foreach ($i in 1..$Attempts) {
        & $SetForeground $i
        if ((& $GetForeground) -eq $Handle) { return $true }
    }
    return $false
}

function Get-PnForegroundInfo {
    <#
        Describes whatever currently owns the foreground, for diagnostics. A failure to
        activate is not reproducible on every machine -- a disconnected or locked RDP
        session has no foreground window at all and returns zero -- so when it happens the
        message must say what was actually in front rather than leave it to guesswork.
    #>
    [CmdletBinding()]
    param()

    Initialize-PnUiType
    $h = [PnUi]::GetForegroundWindow()
    if ($h -eq [IntPtr]::Zero) {
        return 'no foreground window at all (a locked, disconnected or non-rendering session looks like this)'
    }
    $p = [uint32]0
    [void][PnUi]::GetWindowThreadProcessId($h, [ref]$p)
    $t = New-Object System.Text.StringBuilder 512
    [void][PnUi]::GetWindowText($h, $t, 512)
    $name = try { (Get-Process -Id $p -ErrorAction Stop).ProcessName } catch { 'unknown' }
    return "hwnd=$h pid=$p ($name) title='$($t.ToString())'"
}

function Assert-PnWindowMaximized {
    <#
        Makes a window maximised and waits until it has SETTLED there. Returns Maximized
        (what IsZoomed says at the end), Changed (whether it had to act) and WaitedMs.

        WHY (2026-09-30). The click points are fixed DIP offsets from the window's edges,
        measured with Platinum Notes maximised at the console's resolution, and PN scales
        its whole layout with its WINDOW SIZE -- so an un-maximised window moves every
        button away from where the click lands. Since the queue reset restarts PN before
        each processing run, it came back un-maximised every time.

        SETTLED means IsZoomed AND two consecutive window rects equal. A maximise is
        animated and PN re-lays itself out: the rect read the instant IsZoomed flips can
        still be growing. The request is sent once more halfway through the wait, because
        the async form posts it and a PN still starting up can drop it.

        ZOOMED IS NOT FILLED (2026-10-07, WIN-21GIN19L4E0). Platinum Notes can report
        IsZoomed with a settled rect SMALLER than the screen. The operator saw it on the box:
        a PN needing to be maximised twice before it filled the screen. Every handover from
        10-05 to 10-07 logged "maximised it (400 ms)" and then "ADD FOLDER did not open the
        Browse For Folder dialog". The only three that worked began seconds after the
        operator connected and maximised PN by hand. Two batches were quarantined whole
        because of it. So "settled" now also needs the rect to FILL THE MONITOR'S WORK AREA
        (-GetArea), and a zoomed-but-short window is RESTORED and maximised again -- the
        same thing the operator does -- up to MaxCycles times. An already-zoomed window
        that does not fill counts as not maximised, not as done.

        The Win32 calls come in as scriptblocks so the waiting logic is testable without a
        window; Set-PnMaximized supplies the real ones. -GetArea returning '' means "work
        area unknown": the fill check then passes, which is the behaviour before it existed.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][scriptblock]$IsZoomed,
        [Parameter(Mandatory)][scriptblock]$Maximize,
        [Parameter(Mandatory)][scriptblock]$GetRect,
        [Parameter(Mandatory)][scriptblock]$Sleep,
        [scriptblock]$GetArea = { '' },
        [scriptblock]$Restore = { },
        [int]$TimeoutMs = 8000,
        [int]$StepMs = 200,
        [int]$MaxCycles = 3
    )
    $fills = { Test-PnRectFillsArea -Rect ([string](& $GetRect)) -Area ([string](& $GetArea)) }
    $done  = {
        param($Changed, $Waited, $Cycles)
        $ok = [bool](& $IsZoomed) -and [bool](& $fills)
        return [PSCustomObject]@{
            Maximized = $ok; Changed = $Changed; WaitedMs = $Waited; Cycles = $Cycles
            Rect = [string](& $GetRect); Area = [string](& $GetArea)
        }
    }

    if ((& $IsZoomed) -and (& $fills)) { return (& $done $false 0 0) }

    $waited = 0
    # Zoomed but short: ShowWindow(SW_MAXIMIZE) on a window Windows already calls maximised
    # does nothing, so it has to come out of that state first.
    if (& $IsZoomed) { & $Restore; & $Sleep $StepMs; $waited += $StepMs }
    & $Maximize
    $cycles = 1
    $again  = $false
    $prev   = $null
    while ($waited -lt $TimeoutMs) {
        & $Sleep $StepMs
        $waited += $StepMs
        if (& $IsZoomed) {
            $rect = [string](& $GetRect)
            if ($null -ne $prev -and $rect -eq $prev) {
                if (& $fills) { return (& $done $true $waited $cycles) }
                # Settled, zoomed, and short of the screen. Out and back in again.
                if ($cycles -ge $MaxCycles) { break }
                & $Restore
                & $Sleep $StepMs
                $waited += $StepMs
                & $Maximize
                $cycles++
                $prev = $null
                continue
            }
            $prev = $rect
            continue
        }
        $prev = $null
        if (-not $again -and $waited -ge ($TimeoutMs / 2)) { & $Maximize; $again = $true }
    }
    return (& $done $true $waited $cycles)
}

function Test-PnRectFillsArea {
    <#
        Does a window rect ('L,T,R,B') cover a work area ('L,T,R,B') on every side?

        TOLERANT INWARD BY $SlackPx, unlimited outward. A maximised standard-frame window
        overhangs its monitor by the frame thickness (the -8 px left/top the click-probe
        screenshots show), and a custom-chrome window may sit exactly on the edges, so
        overhang is fine and only a real shortfall fails. The two-maximise case the operator
        saw is hundreds of pixels short, so a slack of a few pixels cannot hide it.

        An unknown area ('') passes: see Assert-PnWindowMaximized.
    #>
    [CmdletBinding()]
    param(
        [AllowEmptyString()][string]$Rect,
        [AllowEmptyString()][string]$Area,
        [int]$SlackPx = 16
    )
    if ([string]::IsNullOrWhiteSpace($Area)) { return $true }
    if ([string]::IsNullOrWhiteSpace($Rect)) { return $false }
    $r = @($Rect.Split(',') | ForEach-Object { [int]$_ })
    $a = @($Area.Split(',') | ForEach-Object { [int]$_ })
    if ($r.Count -ne 4 -or $a.Count -ne 4) { return $false }
    return ($r[0] -le ($a[0] + $SlackPx) -and $r[1] -le ($a[1] + $SlackPx) -and
            $r[2] -ge ($a[2] - $SlackPx) -and $r[3] -ge ($a[3] - $SlackPx))
}

function Set-PnMaximized {
    <#
        Maximises Platinum Notes' window before a click; see Assert-PnWindowMaximized.
        ShowWindowAsync, never ShowWindow: PN's UI thread can be blocked, and a synchronous
        ShowWindow into a blocked thread was measured still waiting after 8s (the note on
        ShowWindowAsync above). IsZoomed and GetWindowRect only read state.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][IntPtr]$Handle)

    Initialize-PnUiType
    # Closures over $Handle hold only interop calls: GetNewClosure rebinds to a module
    # where this module's private functions are invisible (see Invoke-PnAddFolder).
    return Assert-PnWindowMaximized `
        -IsZoomed { [PnUi]::IsZoomed($Handle) }.GetNewClosure() `
        -Maximize { [void][PnUi]::ShowWindowAsync($Handle, 3) }.GetNewClosure() `
        -GetRect  {
            $r = New-Object PnUi+RECT
            [void][PnUi]::GetWindowRect($Handle, [ref]$r)
            "$($r.L),$($r.T),$($r.R),$($r.B)"
        }.GetNewClosure() `
        -GetArea  {
            # MONITOR_DEFAULTTONEAREST = 2. Both rects are physical pixels: Assert-PnDpiAware
            # has run before any click path reaches here.
            $m = [PnUi]::MonitorFromWindow($Handle, 2)
            if ($m -eq [IntPtr]::Zero) { return '' }
            $mi = New-Object PnUi+MONITORINFO
            $mi.cbSize = [System.Runtime.InteropServices.Marshal]::SizeOf([type][PnUi+MONITORINFO])
            if (-not [PnUi]::GetMonitorInfo($m, [ref]$mi)) { return '' }
            "$($mi.rcWork.L),$($mi.rcWork.T),$($mi.rcWork.R),$($mi.rcWork.B)"
        }.GetNewClosure() `
        -Restore  { [void][PnUi]::ShowWindowAsync($Handle, 9) }.GetNewClosure() `
        -Sleep    { param($ms) Start-Sleep -Milliseconds $ms }
}

function Set-PnForeground {
    <#
        Returns whether the window actually reached the foreground. Callers must not
        click if it did not.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][IntPtr]$Handle)

    # Escalating, because no single technique is reliable from a console process. Measured
    # on the deployment server 2026-08-23: AttachThreadInput alone did NOT win the
    # foreground back from a focused PowerShell terminal.
    $ok = Assert-PnForegroundWindow -Handle $Handle -Attempts 3 `
        -GetForeground { [PnUi]::GetForegroundWindow() } `
        -SetForeground {
            param($Attempt)

            if ([PnUi]::IsIconic($Handle)) { [void][PnUi]::ShowWindowAsync($Handle, 9) }

            # A synthetic ALT tap makes Windows count this process as having just received
            # user input, which is one of the conditions that lifts the foreground lock.
            if ($Attempt -ge 2) {
                [PnUi]::keybd_event(0x12, 0, 0, [UIntPtr]::Zero)
                [PnUi]::keybd_event(0x12, 0, 2, [UIntPtr]::Zero)   # KEYEVENTF_KEYUP
            }

            [void][PnUi]::SetForegroundWindow($Handle)

            # Attach our input queue to the thread that owns the foreground, so we count
            # as the foreground process for the duration of the call.
            $target = [PnUi]::GetForegroundWindow()
            if ($target -ne [IntPtr]::Zero -and $target -ne $Handle) {
                $me = [PnUi]::GetCurrentThreadId()
                $ownerPid = [uint32]0
                $owner = [PnUi]::GetWindowThreadProcessId($target, [ref]$ownerPid)
                if ($owner -ne 0 -and $owner -ne $me) {
                    [void][PnUi]::AttachThreadInput($me, $owner, $true)
                    [void][PnUi]::SetForegroundWindow($Handle)
                    [void][PnUi]::AttachThreadInput($me, $owner, $false)
                }
            }

            # Last resort: a restore out of minimised implies activation, and Windows
            # grants that where it refuses a bare SetForegroundWindow.
            if ($Attempt -ge 3 -and [PnUi]::GetForegroundWindow() -ne $Handle) {
                [void][PnUi]::ShowWindowAsync($Handle, 6)   # SW_MINIMIZE
                Start-Sleep -Milliseconds 250
                [void][PnUi]::ShowWindowAsync($Handle, 9)   # SW_RESTORE
            }

            Start-Sleep -Milliseconds 400
        }.GetNewClosure()

    Start-Sleep -Milliseconds 500
    return $ok
}
