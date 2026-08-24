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
    .\pn-pipeline.ps1 run
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory, Position = 0)]
    [ValidateSet('status','enable','disable','retry','drain','run','scan-hostkey')]
    [string]$Command,

    [string]$Album,
    [string]$ConfigPath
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

Import-Module (Join-Path $PSScriptRoot 'PnPipeline.psd1') -Force

if ($Command -eq 'run') {
    Start-PnPipeline -ConfigPath $ConfigPath
    return
}

Invoke-PnCommand -ConfigPath $ConfigPath -Command $Command -Album $Album | Format-List
