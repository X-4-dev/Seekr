<#
.SYNOPSIS
    Control and run the Platinum Notes batch pipeline.

.EXAMPLE
    .\pn-pipeline.ps1 status
.EXAMPLE
    .\pn-pipeline.ps1 enable
.EXAMPLE
    .\pn-pipeline.ps1 retry -Album 'Artist\Album'
.EXAMPLE
    # Revive a whole batch the watcher abandoned. -Album cannot do this: Ship counts its
    # attempts against the BATCH id, and -Album clears only the per-album counter.
    .\pn-pipeline.ps1 retry -Batch '2026-08-27T0728'
.EXAMPLE
    # A batch's manifest was lost (Root deleted) but its files are still staged: put the
    # manifest back from the marker in PnInputDir. The watcher resumes it where it was.
    .\pn-pipeline.ps1 adopt
.EXAMPLE
    # After a known outage: make one stack's cooling albums selectable again at once.
    .\pn-pipeline.ps1 retry -Source ovf-5f14b193
.EXAMPLE
    # One album's whole history, or one source's, oldest first across the daily logs.
    .\pn-pipeline.ps1 trace -Album 'Artist\Album'
    .\pn-pipeline.ps1 trace -Source ovf-5f14b193 -Days 2
.EXAMPLE
    .\pn-pipeline.ps1 run
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory, Position = 0)]
    [ValidateSet('status','enable','disable','adopt','retry','drain','run','scan-hostkey','claims','release-claims','trace')]
    [string]$Command,

    [string]$Album,
    [string]$Batch,
    [string]$ConfigPath,

    # scan-hostkey: read one ad-hoc address instead of the config's endpoints.
    #
    #     .\pn-pipeline.ps1 scan-hostkey -SshHost 100.64.10.12
    #
    # NOT -Host. $Host is a read-only automatic variable, so a parameter of that
    # name fails at CALL time -- "Cannot overwrite variable Host because it is
    # read-only or constant" -- not at parse time, which is what makes it worth
    # writing down. Measured 2026-09-04.
    [string]$SshHost,

    # claims / release-claims:
    #     .\pn-pipeline.ps1 claims
    #     .\pn-pipeline.ps1 release-claims -Pipeline pn2            # only once pn2 has been idle ClaimReleaseMinutes
    #     .\pn-pipeline.ps1 release-claims -Pipeline pn2 -Force     # now; also frees the name for a rebuilt box
    [string]$Pipeline,
    [string]$Source,
    [switch]$Force,

    # drain: stop when the CURRENT PHASE returns, holding the batch where it is, instead of
    # the default -- finishing the batch in flight and stopping before another is assembled.
    # -Stage is the same switch under the name an operator is likelier to reach for.
    #
    #     .\pn-pipeline.ps1 drain            # finish this batch, then stop
    #     .\pn-pipeline.ps1 drain -Phase     # stop at the next phase boundary
    [Alias('Stage')]
    [switch]$Phase,

    # trace: how many days of pipeline-*.log to read (default 7).
    [int]$Days = 7
)

$ErrorActionPreference = 'Stop'

# MEASURED 2026-08-24 -- do NOT move this back into the param block.
#
# In an ADVANCED script -- one carrying [CmdletBinding()] or ANY [Parameter()] attribute,
# which this is -- $PSScriptRoot is EMPTY while param() defaults are evaluated under
# `powershell.exe -File`. It is populated normally here in the body, and in a plain
# param() block with no attributes, which is why this is easy to miss.
#
# `$ConfigPath = (Join-Path $PSScriptRoot 'config.psd1')` as a default therefore threw
# "Cannot bind argument to parameter 'Path' because it is an empty string" and exited 1
# on EVERY run of the at-logon scheduled task -- invisibly, because the task runs
# -WindowStyle Hidden, so the message went nowhere and only LastTaskResult 1 was left.
# Interactive `.\pn-pipeline.ps1 <cmd>` was unaffected, which is what hid it.
if ([string]::IsNullOrWhiteSpace($ConfigPath)) {
    $ConfigPath = Join-Path $PSScriptRoot 'config.psd1'
}

# ---------------------------------------------------------------------------------------
# The last resort, and the one the 2026-08-26 stall needed.
#
# The scheduled task runs this `-WindowStyle Hidden` with no redirection, so PowerShell's
# own report of a terminating error is written to a stderr that nothing reads. When the
# watcher died mid-batch, the ONLY trace left anywhere on the machine was a non-zero
# LastTaskResult -- the exception type, the message and the line were all discarded, and
# the fault had to be reconstructed from an arithmetic gap between manifest.json and the
# log. Everything above this line is now guarded, so this should never fire; that is
# exactly why it must exist, because what it catches is what nobody predicted.
#
# Deliberately NOT a module function. Import-Module is inside the try, and a crash writer
# that needs the module cannot report the module failing to load. Plain .NET, no
# dependencies, no config.
function Write-PnCrashRecord {
    param([string[]]$Candidates, $ErrorRecord, [string]$Context)

    $text = @(
        ''
        '=' * 78
        "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')  $Context"
        "  $($ErrorRecord.Exception.GetType().FullName): $($ErrorRecord.Exception.Message)"
        "  category   : $($ErrorRecord.CategoryInfo.Category)"
        "  at         : $($ErrorRecord.InvocationInfo.ScriptName):$($ErrorRecord.InvocationInfo.ScriptLineNumber)"
        "  line       : $(([string]$ErrorRecord.InvocationInfo.Line).Trim())"
        '  stack      :'
        (($ErrorRecord.ScriptStackTrace -split "`r?`n") | ForEach-Object { "    $_" })
    ) -join [Environment]::NewLine

    # First directory that accepts it wins. A crash whose cause is an unwritable LogDir
    # must still land somewhere, so the script's own folder is always the last candidate.
    foreach ($dir in @($Candidates)) {
        if ([string]::IsNullOrWhiteSpace($dir)) { continue }
        try {
            if (-not [System.IO.Directory]::Exists($dir)) { [void][System.IO.Directory]::CreateDirectory($dir) }
            [System.IO.File]::AppendAllText([System.IO.Path]::Combine($dir, 'crash.log'),
                $text + [Environment]::NewLine, (New-Object System.Text.UTF8Encoding($true)))
            return
        }
        catch { }
    }
}

try {
    Import-Module (Join-Path $PSScriptRoot 'PnPipeline.psd1') -Force

    # Resolved before the work so the catch does not have to reason about a config that
    # may be the very thing that failed. Get-PnConfig is private -- the module exports two
    # functions -- so it is reached through the module's own scope, as pn-control.ps1 does.
    $crashDirs = @()
    try {
        $pnModule   = Get-Module PnPipeline
        $crashDirs += (& $pnModule { param($p) Get-PnConfig -Path $p } $ConfigPath).LogDir
    }
    catch { }
    $crashDirs += $PSScriptRoot

    if ($Command -eq 'run') {
        Start-PnPipeline -ConfigPath $ConfigPath
        return
    }

    if ($Command -eq 'trace') {
        # One line per log line, not Format-List's one block per record.
        Invoke-PnCommand -ConfigPath $ConfigPath -Command trace -Album $Album -Source $Source -Days $Days |
            ForEach-Object { $_.Line }
        return
    }

    Invoke-PnCommand -ConfigPath $ConfigPath -Command $Command -Album $Album -Batch $Batch `
                     -SshHost $SshHost -Pipeline $Pipeline -Source $Source -Force:$Force `
                     -DrainMode $(if ($Phase) { 'phase' } else { 'batch' }) | Format-List
}
catch {
    if (-not $crashDirs) { $crashDirs = @($PSScriptRoot) }
    Write-PnCrashRecord -Candidates $crashDirs -ErrorRecord $_ -Context "pn-pipeline.ps1 $Command"
    # Rethrow: the exit code is what Task Scheduler's restart policy reads, and swallowing
    # it here would turn a crash into a silent success.
    throw
}
