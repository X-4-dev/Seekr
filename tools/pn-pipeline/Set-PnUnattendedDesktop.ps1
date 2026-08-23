<#
.SYNOPSIS
    Stops the console desktop locking or blanking, so synthetic clicks keep working with
    nobody connected.

.DESCRIPTION
    The pipeline clicks Platinum Notes' buttons synthetically, which needs a desktop that
    is actually rendering. A locked, blanked or screensaver-covered desktop has no
    foreground window -- Get-PnForegroundInfo reports "no foreground window at all" -- and
    every click lands nowhere.

    This sets the four things that lock a Windows Server:

      InactivityTimeoutSecs   the machine inactivity limit, which is what actually locks a
                              server after a period with no input. Usually the culprit.
      NoLockScreen            removes the lock screen UI entirely
      ScreenSaveActive        the screensaver, for the account this runs as
      powercfg                monitor and standby timeouts on AC

    It deliberately does NOT touch auto-logon: that needs a password, and the safe way to
    store one is Sysinternals Autologon, which puts it in an LSA secret rather than the
    clear-text DefaultPassword registry value. See the note this prints at the end.

    RUN THIS AS THE PIPELINE ACCOUNT, ELEVATED. The screensaver settings are per-user, so
    running it as somebody else leaves the pipeline account's screensaver enabled.

.EXAMPLE
    .\Set-PnUnattendedDesktop.ps1
.EXAMPLE
    .\Set-PnUnattendedDesktop.ps1 -WhatIf
#>
[CmdletBinding(SupportsShouldProcess)]
param()

$ErrorActionPreference = 'Stop'

$isAdmin = ([Security.Principal.WindowsPrincipal] `
    [Security.Principal.WindowsIdentity]::GetCurrent()
).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    throw 'Run this elevated: the machine inactivity limit and lock screen are HKLM settings.'
}

Write-Host "running as: $([Security.Principal.WindowsIdentity]::GetCurrent().Name)"
Write-Host ''

function Set-PnRegValue {
    param([string]$Path, [string]$Name, $Value, [string]$Type = 'DWord', [string]$Why)
    if (-not (Test-Path -LiteralPath $Path)) {
        if ($PSCmdlet.ShouldProcess($Path, 'create key')) {
            New-Item -Path $Path -Force | Out-Null
        }
    }
    $before = (Get-ItemProperty -LiteralPath $Path -Name $Name -ErrorAction SilentlyContinue).$Name
    if ($PSCmdlet.ShouldProcess("$Path\$Name", "set to $Value")) {
        New-ItemProperty -LiteralPath $Path -Name $Name -Value $Value -PropertyType $Type -Force | Out-Null
    }
    Write-Host ("  {0,-24} {1,-6} -> {2,-6} {3}" -f $Name, "'$before'", "'$Value'", $Why)
}

Write-Host 'machine (HKLM):'
Set-PnRegValue -Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' `
    -Name 'InactivityTimeoutSecs' -Value 0 -Why 'never lock on inactivity -- the usual culprit'
Set-PnRegValue -Path 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\Personalization' `
    -Name 'NoLockScreen' -Value 1 -Why 'no lock screen UI'

Write-Host ''
Write-Host 'this account (HKCU):'
Set-PnRegValue -Path 'HKCU:\Control Panel\Desktop' -Name 'ScreenSaveActive'    -Value '0' -Type String -Why 'screensaver off'
Set-PnRegValue -Path 'HKCU:\Control Panel\Desktop' -Name 'ScreenSaverIsSecure' -Value '0' -Type String -Why 'no password on resume'
Set-PnRegValue -Path 'HKCU:\Control Panel\Desktop' -Name 'ScreenSaveTimeOut'   -Value '0' -Type String -Why 'no timeout'
Set-PnRegValue -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Policies\System' `
    -Name 'DisableLockWorkstation' -Value 1 -Why 'removes Lock from Ctrl+Alt+Del, so it cannot be locked by accident'

Write-Host ''
Write-Host 'power (AC):'
foreach ($t in @('monitor-timeout-ac', 'standby-timeout-ac', 'hibernate-timeout-ac')) {
    if ($PSCmdlet.ShouldProcess($t, 'set to 0')) { powercfg /change $t 0 | Out-Null }
    Write-Host "  $t -> 0"
}

Write-Host ''
Write-Host '--- auto-logon status (not changed by this script) ---'
$w = Get-ItemProperty -LiteralPath 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon' -ErrorAction SilentlyContinue
Write-Host "  AutoAdminLogon  : '$($w.AutoAdminLogon)'   (want '1')"
Write-Host "  DefaultUserName : '$($w.DefaultUserName)'"
Write-Host "  DefaultDomainName: '$($w.DefaultDomainName)'"
if ($null -ne $w.DefaultPassword) {
    Write-Warning '  DefaultPassword is set IN CLEAR TEXT in the registry. Use Sysinternals Autologon instead, which stores it as an LSA secret, then delete this value.'
}

Write-Host ''
Write-Host 'To finish, set auto-logon with Sysinternals Autologon (stores the password as an'
Write-Host 'LSA secret rather than clear text in the registry):'
Write-Host '    https://download.sysinternals.com/files/AutoLogon.zip'
Write-Host '    .\Autologon.exe <user> <domain-or-COMPUTERNAME> <password>'
Write-Host ''
Write-Host 'Then reboot and confirm nobody is connected:'
Write-Host '    query session          # the pipeline account should show on "console", State=Active'
