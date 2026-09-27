<#
.SYNOPSIS
    Shrink Docker Desktop's WSL disk file so the space Docker has freed goes back to C:.

.DESCRIPTION
    Docker Desktop keeps its images, volumes and build cache in docker_data.vhdx, which grows
    but never shrinks: pruning frees space inside the file, not on C:. The only safe way to
    hand that space back to Windows is to compact the file while Docker and WSL are stopped.
    (WSL's sparse-disk mode would do it automatically, but it has been behind --allow-unsafe
    since WSL 2.5.6 over data-corruption reports, and it does not apply to Docker's data disk.)

    Steps:
      1. preflight: elevated, the disk file exists; if Docker is running, refuse while a
         download stack container is up (unless -Force), and note what is running
      2. if Docker is running: fstrim the data disk, so compaction can find the freed blocks
      3. stop Docker Desktop and WSL (every container stops; the ones with a restart policy
         come back when Docker starts again)
      4. diskpart: attach read-only, compact, detach (the detach is retried on its own, so a
         failed compaction never leaves the disk attached, which would stop Docker starting)
      5. start Docker Desktop again if it was running before (or -StartDocker)

    Takes about 5 minutes for a ~20 GB file. 2026-09-27: 19.5 GB -> 11.2 GB.
    Prune first for the biggest win: docker image prune, docker builder prune, docker volume rm.

.PARAMETER DryRun
    Run the checks and print what would happen; change nothing. Needs no elevation.

.PARAMETER Force
    Proceed even while a download stack (slskd, slskd2, soularr, soularr2) is running. Stopping
    one mid-transfer is recoverable but noisy; prefer stopping them first.

.PARAMETER StartDocker
    Start Docker Desktop afterwards even if it was not running before.

.PARAMETER NoTrim
    Skip the fstrim step.

.PARAMETER VhdxPath
    The disk file. Default: %LOCALAPPDATA%\Docker\wsl\disk\docker_data.vhdx

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File tools\Compact-DockerDisk.ps1 -DryRun
.EXAMPLE
    # from an elevated prompt
    powershell -ExecutionPolicy Bypass -File tools\Compact-DockerDisk.ps1
#>
[CmdletBinding()]
param(
    [switch]$DryRun,
    [switch]$Force,
    [switch]$StartDocker,
    [switch]$NoTrim,
    [string]$VhdxPath = (Join-Path $env:LOCALAPPDATA 'Docker\wsl\disk\docker_data.vhdx')
)

# NOT 'Stop': in Windows PowerShell 5.1 a native command's stderr (docker saying "not running",
# even when redirected to $null) becomes a terminating NativeCommandError under 'Stop'. Every
# failure that matters is checked explicitly below and thrown.
$ErrorActionPreference = 'Continue'
$DownloadStack = @('slskd', 'slskd2', 'soularr', 'soularr2')

function Write-Step([string]$Message) { Write-Host ''; Write-Host "==> $Message" }
function Get-SizeGB([string]$Path) { [math]::Round((Get-Item -LiteralPath $Path).Length / 1GB, 2) }

function Test-DockerRunning {
    # "Status  running" (or "starting", seconds after a start); non-zero exit when not running
    $status = & docker desktop status 2>$null
    if ($LASTEXITCODE -ne 0) { return $false }
    return [bool]($status | Where-Object { $_ -match '^Status\s+(running|starting)' })
}

function Invoke-DiskPart([string[]]$Commands) {
    # diskpart only reads commands from a file; keep it out of the repo and always remove it
    $scriptFile = [System.IO.Path]::GetTempFileName()
    try {
        Set-Content -LiteralPath $scriptFile -Value $Commands -Encoding ASCII
        $output = & diskpart /s $scriptFile
        return [pscustomobject]@{ ExitCode = $LASTEXITCODE; Output = ($output -join "`n") }
    }
    finally {
        Remove-Item -LiteralPath $scriptFile -Force -ErrorAction SilentlyContinue
    }
}

# --- 1. preflight -------------------------------------------------------------
Write-Step 'Checking'
if (-not (Test-Path -LiteralPath $VhdxPath)) { throw "Disk file not found: $VhdxPath" }
$sizeBefore = Get-SizeGB $VhdxPath
Write-Host "    disk file: $VhdxPath ($sizeBefore GB)"

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
$isAdmin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
Write-Host "    elevated: $isAdmin"
if (-not $isAdmin -and -not $DryRun) { throw 'diskpart needs an elevated (Run as administrator) prompt.' }

$dockerWasRunning = Test-DockerRunning
Write-Host "    Docker Desktop running: $dockerWasRunning"
if ($dockerWasRunning) {
    $running = @(& docker ps --format '{{.Names}}' 2>$null | Where-Object { $_ })
    Write-Host ("    running containers: " + $(if ($running.Count) { $running -join ', ' } else { 'none' }))
    $busy = @($running | Where-Object { $DownloadStack -contains $_ })
    if ($busy.Count -and -not $Force) {
        throw ("Download stack containers are running (" + ($busy -join ', ') + "). Stop them first " +
               "(docker compose stop -t 90 soularr soularr2; docker compose stop slskd slskd2, from " +
               "test-environment) or pass -Force.")
    }
    if ($running.Count) {
        Write-Host '    these stop with Docker; containers with a restart policy start again with it'
    }
}

if ($DryRun) {
    Write-Step 'Dry run: would now'
    if ($dockerWasRunning -and -not $NoTrim) { Write-Host '    fstrim the Docker data disk' }
    if ($dockerWasRunning) { Write-Host '    stop Docker Desktop' }
    Write-Host '    wsl --shutdown'
    Write-Host '    diskpart: select vdisk, attach vdisk readonly, compact vdisk, detach vdisk'
    if ($dockerWasRunning -or $StartDocker) { Write-Host '    start Docker Desktop' }
    return
}

# --- 2. trim --------------------------------------------------------------------
if ($dockerWasRunning -and -not $NoTrim) {
    Write-Step 'Trimming the Docker data disk'
    & docker run --rm --privileged --pid=host alpine nsenter -t 1 -m -- fstrim -av
    if ($LASTEXITCODE -ne 0) { Write-Warning 'fstrim failed; compacting anyway (it may reclaim less)' }
}

# --- 3. stop Docker and WSL -------------------------------------------------------
if ($dockerWasRunning) {
    Write-Step 'Stopping Docker Desktop'
    & docker desktop stop --timeout 300
    if ($LASTEXITCODE -ne 0) { throw 'docker desktop stop failed; nothing has been changed.' }
}
Write-Step 'Shutting down WSL'
& wsl --shutdown
$deadline = (Get-Date).AddSeconds(90)
while (Get-Process -Name 'vmmem', 'vmmemWSL' -ErrorAction SilentlyContinue) {
    if ((Get-Date) -gt $deadline) { throw 'WSL did not stop within 90 seconds; nothing has been changed.' }
    Start-Sleep -Seconds 2
}
Write-Host '    stopped'

# --- 4. compact -------------------------------------------------------------------
Write-Step 'Compacting (several minutes)'
$select = "select vdisk file=`"$VhdxPath`""
$compactFailed = $false
try {
    $result = Invoke-DiskPart @($select, 'attach vdisk readonly', 'compact vdisk', 'detach vdisk')
    # drop diskpart's banner and its "NN percent completed" progress lines
    $result.Output -split "`n" | Where-Object { $_ -match '\S' -and $_ -notmatch 'percent completed|^(Microsoft DiskPart|Copyright|On computer)' } |
        ForEach-Object { Write-Host "    $($_.Trim())" }
    if ($result.ExitCode -ne 0) { $compactFailed = $true }
}
finally {
    # diskpart stops at the first error, which after a successful attach would leave the disk
    # attached and Docker unable to start: always detach again (noerr: fine if not attached)
    $null = Invoke-DiskPart @($select, 'detach vdisk noerr')
}
$sizeAfter = Get-SizeGB $VhdxPath
if ($compactFailed) {
    Write-Warning "diskpart reported an error (see above); the disk file is $sizeAfter GB."
}
else {
    Write-Host ("    {0} GB -> {1} GB (freed {2} GB)" -f $sizeBefore, $sizeAfter, [math]::Round($sizeBefore - $sizeAfter, 2))
}

# --- 5. restart Docker --------------------------------------------------------------
if ($dockerWasRunning -or $StartDocker) {
    Write-Step 'Starting Docker Desktop'
    & docker desktop start --timeout 300
    if ($LASTEXITCODE -ne 0) { Write-Warning 'docker desktop start did not confirm; check the Docker Desktop window.' }
    else { Write-Host '    running' }
}
else {
    Write-Host ''
    Write-Host 'Docker Desktop was not running before, so it is left stopped (-StartDocker starts it).'
}
