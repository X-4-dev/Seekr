<#
.SYNOPSIS
    Prove the session has a real rendering desktop -- ideally while nobody is connected.

.DESCRIPTION
    DEPLOY.md step 10 exists because synthetic clicks need a desktop that is actually rendering, and
    `query session` showing "console / Active" does NOT prove that. A session can be on the
    console and still be locked, blanked or covered by a screensaver, and every click then
    lands nowhere.

    This reports the five things that decide it:

      session        which session this is running in, and whether it is the console one
      input desktop  OpenInputDesktop fails when the workstation is locked or the secure
                     (Winlogon) desktop is in front -- the classic lock test
      foreground     GetForegroundWindow returns 0 on a locked, disconnected or
                     non-rendering session. This is the exact signal the pipeline reports
                     as "no foreground window at all"
      screen capture a non-rendering session captures black. Reports the fraction of
                     sampled pixels that are not black, and can save the bitmap
      settings       reads back what Set-PnUnattendedDesktop.ps1 set, in case a Group
                     Policy refresh has since put any of it back

    RUN IT THE WAY THAT MATTERS. Run interactively and it tells you about the session you
    are sitting in, which is not the question. The question is what the desktop looks like
    with nobody connected, so register it as a scheduled task with an Interactive logon
    type, disconnect, and let it fire. -Append writes one report per run to -ReportPath.

    A task running as SYSTEM cannot see the user's desktop and will report a locked one no
    matter what. It must run as the pipeline account, LogonType Interactive -- exactly like
    the watcher task.

.EXAMPLE
    .\Test-PnUnattendedDesktop.ps1
.EXAMPLE
    .\Test-PnUnattendedDesktop.ps1 -ReportPath C:\pn-desktop-probe.txt -SaveScreenshot -Append
#>
[CmdletBinding()]
param(
    [string]$ReportPath,
    [switch]$SaveScreenshot,
    [switch]$Append
)

$ErrorActionPreference = 'Continue'
$out = New-Object System.Collections.Generic.List[string]
function Say { param([string]$m) $out.Add($m); Write-Host $m }

Add-Type -ErrorAction Stop -Namespace PnProbe -Name Native -MemberDefinition @'
    [DllImport("user32.dll", SetLastError=true)]
    public static extern System.IntPtr GetForegroundWindow();
    [DllImport("user32.dll", SetLastError=true)]
    public static extern System.IntPtr OpenInputDesktop(uint dwFlags, bool fInherit, uint dwDesiredAccess);
    [DllImport("user32.dll", SetLastError=true)]
    public static extern bool CloseDesktop(System.IntPtr hDesktop);
    [DllImport("user32.dll")]
    public static extern int GetSystemMetrics(int nIndex);
    [DllImport("user32.dll", SetLastError=true)]
    public static extern int GetWindowTextW(System.IntPtr hWnd, System.Text.StringBuilder t, int n);
    [DllImport("user32.dll", SetLastError=true)]
    public static extern uint GetWindowThreadProcessId(System.IntPtr hWnd, out uint pid);
    [DllImport("kernel32.dll")]
    public static extern uint WTSGetActiveConsoleSessionId();
'@

$pass = 0
$fail = 0
function Verdict { param([bool]$Ok, [string]$Text)
    if ($Ok) { $script:pass++; Say "  [PASS] $Text" } else { $script:fail++; Say "  [FAIL] $Text" }
}

Say "=== PN unattended desktop probe: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ==="
Say ''

# ---------------------------------------------------------------- 1. which session
Say '1. session'
$me        = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$mySession = (Get-Process -Id $PID).SessionId
$console   = [PnProbe.Native]::WTSGetActiveConsoleSessionId()
Say "  running as        : $me"
Say "  SESSIONNAME       : $env:SESSIONNAME"
Say "  this session id   : $mySession"
Say "  console session id: $console"
Verdict ($mySession -eq $console) "this process is in the console session (id $console)"
if ($env:SESSIONNAME -like 'RDP-Tcp*') {
    Say '  NOTE: running over RDP. This probe then describes YOUR connected session, which is'
    Say '        not the question step 10 asks. Re-run it from a scheduled task with nobody connected.'
}

# ---------------------------------------------------------------- 2. locked?
Say ''
Say '2. input desktop (locked / secure desktop test)'
$hDesk = [PnProbe.Native]::OpenInputDesktop(0, $false, 0x0100)   # DESKTOP_SWITCHDESKTOP
$unlocked = $hDesk -ne [IntPtr]::Zero
if ($unlocked) { [void][PnProbe.Native]::CloseDesktop($hDesk) }
Verdict $unlocked 'OpenInputDesktop succeeded -- the workstation is NOT locked'
if (-not $unlocked) {
    Say '  The session is locked or the Winlogon secure desktop is in front. Every synthetic'
    Say '  click will land nowhere. Re-run Set-PnUnattendedDesktop.ps1 and check for a GPO.'
}

# ---------------------------------------------------------------- 3. foreground window
Say ''
Say '3. foreground window'
$h = [PnProbe.Native]::GetForegroundWindow()
if ($h -eq [IntPtr]::Zero) {
    Verdict $false 'GetForegroundWindow returned 0 -- "no foreground window at all"'
    Say '  This is THE failure step 10 exists to prevent: a locked, disconnected or'
    Say '  non-rendering session. ADD FOLDER would fail and every album would quarantine.'
} else {
    $pid2 = [uint32]0
    [void][PnProbe.Native]::GetWindowThreadProcessId($h, [ref]$pid2)
    $sb = New-Object System.Text.StringBuilder 512
    [void][PnProbe.Native]::GetWindowTextW($h, $sb, 512)
    $pname = try { (Get-Process -Id $pid2 -ErrorAction Stop).ProcessName } catch { 'unknown' }
    Verdict $true "hwnd=$h pid=$pid2 ($pname) title='$($sb.ToString())'"
}

# ---------------------------------------------------------------- 4. is it rendering?
Say ''
Say '4. screen capture (a non-rendering session captures black)'
$w = [PnProbe.Native]::GetSystemMetrics(0)
$hgt = [PnProbe.Native]::GetSystemMetrics(1)
Say "  reported screen   : ${w}x${hgt}"
if ($w -le 0 -or $hgt -le 0) {
    Verdict $false 'no screen metrics -- there is no rendering desktop'
} else {
    try {
        Add-Type -AssemblyName System.Drawing -ErrorAction Stop
        $bmp = New-Object System.Drawing.Bitmap $w, $hgt
        $g   = [System.Drawing.Graphics]::FromImage($bmp)
        $g.CopyFromScreen(0, 0, 0, 0, $bmp.Size)
        $g.Dispose()

        # Sample a grid rather than every pixel -- this runs on a server, not a workstation.
        $nonBlack = 0; $total = 0
        for ($x = 0; $x -lt $w; $x += [Math]::Max(1, [int]($w / 40))) {
            for ($y = 0; $y -lt $hgt; $y += [Math]::Max(1, [int]($hgt / 30))) {
                $c = $bmp.GetPixel($x, $y); $total++
                if ($c.R -gt 8 -or $c.G -gt 8 -or $c.B -gt 8) { $nonBlack++ }
            }
        }
        $frac = if ($total) { $nonBlack / $total } else { 0 }
        Say ("  non-black pixels  : {0}/{1} ({2:P1})" -f $nonBlack, $total, $frac)
        Verdict ($frac -gt 0.02) 'the desktop is rendering something (not an all-black capture)'

        if ($SaveScreenshot) {
            $shot = if ($ReportPath) {
                [IO.Path]::Combine([IO.Path]::GetDirectoryName($ReportPath),
                    "pn-desktop-$(Get-Date -Format 'yyyyMMdd-HHmmss').png")
            } else { [IO.Path]::Combine($env:TEMP, "pn-desktop-$(Get-Date -Format 'yyyyMMdd-HHmmss').png") }
            $bmp.Save($shot, [System.Drawing.Imaging.ImageFormat]::Png)
            Say "  screenshot        : $shot"
        }
        $bmp.Dispose()
    } catch {
        Verdict $false "screen capture threw: $($_.Exception.Message)"
    }
}

# ---------------------------------------------------------------- 5. settings readback
Say ''
Say '5. lock/blank settings (did they stick, or did a GPO refresh undo them?)'
function Peek { param($Path, $Name, $Want, [switch]$AbsentOk)
    $v = (Get-ItemProperty -LiteralPath $Path -Name $Name -ErrorAction SilentlyContinue).$Name
    $ok = ([string]$v -eq [string]$Want) -or ($AbsentOk -and $null -eq $v)
    Verdict $ok ("{0,-24} = '{1}'  (want '{2}')" -f $Name, $v, $Want)
}
Peek 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' 'InactivityTimeoutSecs' 0
Peek 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\Personalization'       'NoLockScreen'          1
Peek 'HKCU:\Control Panel\Desktop'                                     'ScreenSaveActive'      0
Peek 'HKCU:\Control Panel\Desktop'                                     'ScreenSaverIsSecure'   0
Peek 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Policies\System' 'DisableLockWorkstation' 1

$w2 = Get-ItemProperty -LiteralPath 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon' -ErrorAction SilentlyContinue
Say "  AutoAdminLogon           = '$($w2.AutoAdminLogon)'  (want '1')"
Say "  auto-logon account       = '$($w2.DefaultDomainName)\$($w2.DefaultUserName)'"
if ($null -ne $w2.DefaultPassword) { Say '  [WARN] DefaultPassword is set IN CLEAR TEXT -- use Sysinternals Autologon, then delete it.' }

# ---------------------------------------------------------------- verdict
Say ''
Say "=== $pass passed, $fail failed ==="
if ($fail -eq 0) {
    Say 'This session has a real rendering desktop. If this ran with nobody connected, step 10 is working.'
} else {
    Say 'Synthetic clicks will NOT reliably land in this session. Do not run a batch until this is clean.'
}

if ($ReportPath) {
    $dir = [IO.Path]::GetDirectoryName($ReportPath)
    if ($dir -and -not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    if ($Append) { Add-Content -LiteralPath $ReportPath -Value $out -Encoding UTF8 }
    else { Set-Content -LiteralPath $ReportPath -Value $out -Encoding UTF8 }
}

exit $fail
