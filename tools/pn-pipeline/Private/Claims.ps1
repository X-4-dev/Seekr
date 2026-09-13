<#
    CLAIM-BY-RENAME: how N Platinum Notes pipelines share the same download stacks
    without two of them pulling, mastering or shipping one album.

    Design: docs/superpowers/specs/2026-09-13-pn-parallel-pipeline-claims-design.md

    This file holds the PURE parts: the pipeline's identity, the shell commands the WinSCP
    seam runs, and the parsers for their replies. Nothing here opens a session.
    ClaimsRemote.ps1 runs these commands; ClaimsLocal.ps1 is the filesystem twin the phase
    tests run against; ClaimFlow.ps1 is what Assemble and Pull call.

    Every command obeys what Get-PnSourceInventoryCommand learned against a real server:
    sentinels, never exit codes; never `exit`, which closes the pinned session; verdicts
    by INDEX or slot name, never by echoing a path back.
#>

function Get-PnPipelineNameProblem {
    <#
        Why this PipelineName cannot be used, or ''. It becomes a directory name placed
        UNQUOTED inside remote shell commands, so the character set is deliberately small.
        '+' in particular must never be allowed: it is the separator in .pn-failed and
        .pn-ship names, and a name containing it would make one pipeline's cleanup
        pattern match another's entries.
    #>
    [CmdletBinding()]
    param([AllowNull()][AllowEmptyString()][string]$Name)

    if ([string]::IsNullOrWhiteSpace($Name)) {
        return ("PipelineName is empty. It names this pipeline's claim directory on every " +
                "download stack, so it must be set (it defaults to the computer name).")
    }
    if ($Name -cnotmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$') {
        return ("PipelineName '$Name' cannot be used. It becomes a directory name inside a " +
                "remote shell command, so it must be 1-32 characters of A-Z a-z 0-9 . _ - " +
                "and start with a letter or digit.")
    }
    return ''
}

function Get-PnPipelineIdentity {
    <#
        This pipeline's name AND token. The token lives in StateDir and is written once:
        two boxes left with one name each carry a different token, so each refuses the
        other's claim directory instead of releasing its live claims (spec 5.2).

        A token file that does not hold 32 hex characters is REPLACED, not trusted -- it is
        composed into shell commands. Replacing it changes this pipeline's identity, so its
        old claims read as foreign; the reaper returns them within ClaimReleaseMinutes.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    $name = [string]$Config['PipelineName']
    if ([string]::IsNullOrWhiteSpace($name)) { $name = [string]$env:COMPUTERNAME }
    $problem = Get-PnPipelineNameProblem -Name $name
    if ($problem) { throw $problem }

    $stateDir = [string]$Config['StateDir']
    if ([string]::IsNullOrWhiteSpace($stateDir)) {
        throw 'StateDir is not set, so this pipeline has nowhere to keep its claim token.'
    }
    $path  = [System.IO.Path]::Combine($stateDir, 'pipeline-token')
    $token = ''
    if (Test-Path -LiteralPath $path) {
        $token = ([System.IO.File]::ReadAllText($path)).Trim()
    }
    if ($token -cnotmatch '^[0-9a-f]{32}$') {
        $token = [guid]::NewGuid().ToString('N')
        Write-PnFileAtomic -Path $path -Content $token
    }
    return [PSCustomObject]@{ Name = $name; Token = $token }
}
