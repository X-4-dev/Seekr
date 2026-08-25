<#
.SYNOPSIS
    Measures SFTP download throughput one session at a time versus several in parallel.

.DESCRIPTION
    WinSCP's .NET assembly has no parallel-transfer option, so concurrency means several
    Session objects -- which is what the pipeline's worker pool does. Whether it is worth
    anything depends entirely on the link:

      B much faster than A   the single stream is the limit; parallel pulls pay
      B about the same as A   the link or the local disk is the limit; concurrency is wasted

    Measured on a 10 MB/s link 2026-08-23, 8 parallel sessions gained 1.1x -- nothing,
    because the link was already saturated. Run it where the slowness actually is.

    This probe deliberately opens a session PER FILE in leg B, which is what the pipeline
    itself did before 2.8.0. It is measuring the ceiling of the link, not the pipeline: the
    real pool now opens one session per WORKER and keeps it for the whole batch, so leg B
    here carries a per-file handshake that production no longer pays. Read B as a floor.

    Creates a scratch payload on the server, downloads it, and removes it. Nothing outside
    the payload directory is touched.

.EXAMPLE
    .\Measure-PnTransfer.ps1
.EXAMPLE
    .\Measure-PnTransfer.ps1 -CountFiles 8 -SizeMB 25 -Workers 8 -LocalDir 'D:\pnspeed'
#>
[CmdletBinding()]
param(
    [string]$ConfigPath,
    [int]$CountFiles    = 8,
    [int]$SizeMB        = 12,
    [int]$Workers       = 8,
    [string]$RemoteDir  = '/tmp/pn-speed',
    [string]$LocalDir   = (Join-Path $env:TEMP 'pn-speed')
)

$ErrorActionPreference = 'Stop'

# See the note in pn-pipeline.ps1: in an ADVANCED script, $PSScriptRoot is EMPTY while
# param() defaults are evaluated under `powershell.exe -File`. Resolve it in the body.
if ([string]::IsNullOrWhiteSpace($ConfigPath)) { $ConfigPath = Join-Path $PSScriptRoot 'config.psd1' }

Import-Module (Join-Path $PSScriptRoot 'PnPipeline.psd1') -Force

$cfg     = & (Get-Module PnPipeline) { param($p) Get-PnConfig -Path $p } $ConfigPath
$spec    = & (Get-Module PnPipeline) { param($c) Get-PnSessionSpec  -Config $c } $cfg
$dll     = & (Get-Module PnPipeline) { param($c) Resolve-PnWinScpDll -Config $c } $cfg
$files   = 1..$CountFiles | ForEach-Object { "$RemoteDir/f$_.bin" }
$totalMB = $CountFiles * $SizeMB

function New-PnSpeedSession {
    param($Dll, $Spec)
    Add-Type -Path $Dll
    if ($Spec.ContainsKey('SavedSession')) {
        $o = [WinSCP.SessionOptions]::Parse($Spec.SavedSession)
    }
    else {
        $o = New-Object WinSCP.SessionOptions
        foreach ($kv in $Spec.GetEnumerator()) {
            if ($kv.Key -eq 'Protocol') { $o.Protocol = [WinSCP.Protocol]::$($kv.Value) }
            else { $o.$($kv.Key) = $kv.Value }
        }
    }
    $s = New-Object WinSCP.Session
    $s.Open($o)
    return $s
}

Write-Host "building $totalMB MB of payload at $RemoteDir ..."
$s = New-PnSpeedSession -Dll $dll -Spec $spec
try {
    $s.ExecuteCommand("rm -rf '$RemoteDir'; mkdir -p '$RemoteDir'").Check()
    $s.ExecuteCommand("for i in `$(seq 1 $CountFiles); do dd if=/dev/urandom of='$RemoteDir'/f`$i.bin bs=1M count=$SizeMB status=none; done").Check()
}
finally { $s.Dispose() }

# --- A: one session, sequential -- exactly what the pipeline does today ---
if (Test-Path -LiteralPath $LocalDir) { Remove-Item -LiteralPath $LocalDir -Recurse -Force }
New-Item -ItemType Directory -Force -Path $LocalDir | Out-Null
$s = New-PnSpeedSession -Dll $dll -Spec $spec
try {
    $sw = [Diagnostics.Stopwatch]::StartNew()
    foreach ($f in $files) { $s.GetFiles($f, (Join-Path $LocalDir '*')).Check() }
    $a = $sw.Elapsed.TotalSeconds
}
finally { $s.Dispose() }
Write-Host ("A  one session, sequential : {0,6:N1}s = {1,6:N1} MB/s" -f $a, ($totalMB / $a))

# --- B: several sessions at once, one per runspace ---
if (Test-Path -LiteralPath $LocalDir) { Remove-Item -LiteralPath $LocalDir -Recurse -Force }
New-Item -ItemType Directory -Force -Path $LocalDir | Out-Null

$work = {
    param($Dll, $Spec, $File, $Target)
    Add-Type -Path $Dll
    if ($Spec.ContainsKey('SavedSession')) {
        $o = [WinSCP.SessionOptions]::Parse($Spec.SavedSession)
    }
    else {
        $o = New-Object WinSCP.SessionOptions
        foreach ($kv in $Spec.GetEnumerator()) {
            if ($kv.Key -eq 'Protocol') { $o.Protocol = [WinSCP.Protocol]::$($kv.Value) }
            else { $o.$($kv.Key) = $kv.Value }
        }
    }
    $s = New-Object WinSCP.Session
    $s.Open($o)
    try { $s.GetFiles($File, (Join-Path $Target '*')).Check() }
    finally { $s.Dispose() }
}

$pool = [RunspaceFactory]::CreateRunspacePool(1, $Workers)
$pool.Open()
try {
    $handles = @()
    $sw = [Diagnostics.Stopwatch]::StartNew()
    foreach ($f in $files) {
        $ps = [PowerShell]::Create()
        $ps.RunspacePool = $pool
        [void]$ps.AddScript($work).AddArgument($dll).AddArgument($spec).AddArgument($f).AddArgument($LocalDir)
        $handles += [PSCustomObject]@{ Ps = $ps; Handle = $ps.BeginInvoke() }
    }
    foreach ($h in $handles) { [void]$h.Ps.EndInvoke($h.Handle); $h.Ps.Dispose() }
    $b = $sw.Elapsed.TotalSeconds
}
finally { $pool.Close(); $pool.Dispose() }

Write-Host ("B  {0} parallel sessions    : {1,6:N1}s = {2,6:N1} MB/s   (x{3:N1} vs A)" -f `
    $Workers, $b, ($totalMB / $b), ($a / $b))
Write-Host ("   files downloaded: {0} of {1}" -f @(Get-ChildItem -LiteralPath $LocalDir -File).Count, $CountFiles)

$s = New-PnSpeedSession -Dll $dll -Spec $spec
try { $s.ExecuteCommand("rm -rf '$RemoteDir'").Check() } finally { $s.Dispose() }
Remove-Item -LiteralPath $LocalDir -Recurse -Force
Write-Host 'cleaned up both ends.'
