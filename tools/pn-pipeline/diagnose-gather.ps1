<#
    Why does a source report EMPTY when its /completed is not?

    READ-ONLY. It lists; it never pulls, deletes, sweeps, retires or writes state.
    Safe to run against production while the watcher is running.

    It answers, per source, the three questions the log cannot:

      1. WHICH MACHINE does PN resolve this name to?  The `enumerating ...` line
         prints names and paths but not hosts, so a name pointing at the wrong box
         is invisible in the log.
      2. WHAT DOES THAT MACHINE SAY through WinSCP's ExecuteCommand -- the exact
         inventory command, with stderr and exit code, which TryGetSourceInventory
         discards.
      3. WHAT DOES THE PIPELINE MAKE OF IT -- the same call the real Assemble makes,
         so a server that answers correctly and a parse that drops every line are
         told apart.

    A source whose raw output holds album lines but whose parsed count is 0 is a
    seam defect. A source whose raw output is empty is a server-side answer, and
    `hostname` in the same session says which server gave it.

    Usage:
      .\diagnose-gather.ps1
      .\diagnose-gather.ps1 -OnlySource downloader2
      .\diagnose-gather.ps1 -ConfigPath D:\pn\config.psd1 -ShowRaw
#>
[CmdletBinding()]
param(
    [string]$ConfigPath,
    [string[]]$OnlySource = @(),
    # Print the whole inventory reply rather than the first few lines.
    [switch]$ShowRaw,
    [int]$MaxOutputChars = 4000
)

$ErrorActionPreference = 'Stop'

# Join-Path against $PSScriptRoot, and $PSScriptRoot is empty when this file is run
# by other means -- the same trap the entry script documents.
if ([string]::IsNullOrWhiteSpace($ConfigPath)) {
    $ConfigPath = Join-Path $PSScriptRoot 'config.psd1'
}

Import-Module (Join-Path $PSScriptRoot 'PnPipeline.psd1') -Force
$pnModule = Get-Module PnPipeline

# Everything below runs INSIDE the module: Get-PnConfig, Get-PnFleet,
# Get-PnEndpointConfig and Get-PnSourceInventoryCommand are all private.
& $pnModule {
    param($ConfigPath, $OnlySource, $ShowRaw, $MaxOutputChars)

    function Write-Section { param([string]$Text) Write-Host ''; Write-Host "== $Text ==" }

    $cfg = Get-PnConfig -Path $ConfigPath

    Write-Section 'config'
    Write-Host ("  ConfigPath        : {0}" -f $ConfigPath)
    Write-Host ("  SeekrUrl          : {0}" -f $cfg.SeekrUrl)
    Write-Host ("  BatchTargetTracks : {0}   BatchMaxGB: {1}" -f $cfg.BatchTargetTracks, $cfg.BatchMaxGB)
    Write-Host ("  top-level SshUser : {0}   SshPort: {1}" -f $cfg.SshUser, $cfg.SshPort)
    Write-Host ("  top-level Completed: {0}" -f $cfg.CompletedPath)

    Write-Section 'fleet (Seekr registry)'
    $fleet = $null
    try { $fleet = Get-PnFleet -Config $cfg }
    catch { Write-Host ("  Get-PnFleet threw: {0}" -f $_.Exception.Message) }

    $sources = @()
    if ($null -ne $fleet) {
        Write-Host ("  Ok        : {0}   FromCache: {1}" -f $fleet.Ok, $fleet.FromCache)
        if (-not [string]::IsNullOrWhiteSpace([string]$fleet.Error)) {
            Write-Host ("  Error     : {0}" -f $fleet.Error)
        }
        Write-Host ("  Present   : {0}" -f ((@($fleet.Present) -join ', ')))
        Write-Host ("  Departed  : {0}" -f ((@($fleet.Departed) -join ', ')))
        Write-Host ("  Disabled  : {0}" -f ((@($fleet.Disabled) -join ', ')))
        $sources = @($fleet.Sources)
    }

    # A file-driven config has no registry; fall back to what the normaliser built.
    if ($sources.Count -eq 0) { $sources = @($cfg.Sources) }

    Write-Section 'resolved sources -- WHICH HOST EACH NAME MEANS'
    foreach ($s in $sources) {
        $fp = [string]$s['SshHostKeyFingerprint']
        if ($fp.Length -gt 24) { $fp = $fp.Substring(0, 24) + '...' }
        Write-Host ("  {0,-14} {1}@{2}:{3}  path={4}" -f `
            [string]$s['Name'], [string]$s['SshUser'], [string]$s['SshHost'],
            [string]$s['SshPort'], [string]$s['CompletedPath'])
        Write-Host ("  {0,-14} fingerprint={1}" -f '', $fp)
    }

    # The retired set is per-process and in memory, so a fresh load is always empty.
    # Printed anyway, because a reader who does not know that will otherwise take
    # this listing as proof the WATCHER has nothing retired -- which is exactly the
    # state that stops it gathering.
    Write-Section 'retired set (THIS process only)'
    $retired = Get-PnRetired
    if ($retired.Count -eq 0) {
        Write-Host '  empty -- note this says nothing about the running watcher,'
        Write-Host '  whose retired set lives in ITS memory. Check the log for'
        Write-Host '  "is drained" / "retired UNCONFIRMED" lines instead.'
    }
    else {
        foreach ($k in $retired.Keys) { Write-Host ("  {0} = {1}" -f $k, $retired[$k]) }
    }

    foreach ($s in $sources) {
        $name = [string]$s['Name']
        if ($OnlySource.Count -gt 0 -and ($OnlySource -notcontains $name)) { continue }

        Write-Section ("source '{0}'" -f $name)

        $endpoint = Get-PnEndpointConfig -Config $cfg -Endpoint ([hashtable]$s)
        $root     = ([string]$endpoint.CompletedPath).TrimEnd('/')

        $session = $null
        try {
            Import-PnWinScpAssembly -Config $endpoint
            $opts    = New-PnSessionOptions -Config $endpoint
            $session = New-Object WinSCP.Session
            $session.Open($opts)
        }
        catch {
            Write-Host ("  SESSION FAILED: {0}" -f $_.Exception.Message)
            if ($null -ne $session) { try { $session.Dispose() } catch { } }
            continue
        }

        try {
            # WHICH BOX ANSWERED. The whole point: a name can be right, a config can
            # look right, and the session can still land somewhere else.
            $who = $session.ExecuteCommand('hostname; id -un; echo "--"; ls -ld ' +
                                           ("'" + ($root -replace "'", "'\''") + "'"))
            Write-Host '  -- who answered --'
            foreach ($line in ([string]$who.Output -split "`r?`n")) {
                if (-not [string]::IsNullOrWhiteSpace($line)) { Write-Host ("    {0}" -f $line.Trim()) }
            }
            if (-not [string]::IsNullOrWhiteSpace([string]$who.ErrorOutput)) {
                Write-Host ("    stderr: {0}" -f ([string]$who.ErrorOutput).Trim())
            }

            # A plain count, independent of find -printf and of awk, so a zero from
            # the inventory can be checked against something simpler.
            $tally = $session.ExecuteCommand(
                'find ' + ("'" + ($root -replace "'", "'\''") + "'") +
                ' -mindepth 1 -type f | wc -l')
            Write-Host ("  -- plain file count: {0}" -f ([string]$tally.Output).Trim())
            if (-not [string]::IsNullOrWhiteSpace([string]$tally.ErrorOutput)) {
                Write-Host ("    stderr: {0}" -f ([string]$tally.ErrorOutput).Trim())
            }

            # THE ACTUAL INVENTORY COMMAND, byte for byte what Assemble sends.
            $cmd = Get-PnSourceInventoryCommand -Root $root
            $r   = $session.ExecuteCommand($cmd)
            $out = [string]$r.Output

            Write-Host '  -- inventory command --'
            Write-Host ("    ExitCode   : {0}   (WinSCP reports 0 even for an explicit exit; do not trust it)" -f $r.ExitCode)
            Write-Host ("    stdout len : {0} chars" -f $out.Length)
            $stderr = [string]$r.ErrorOutput
            if ([string]::IsNullOrWhiteSpace($stderr)) {
                Write-Host '    stderr     : (empty)'
            }
            else {
                # THE FIELD TryGetSourceInventory NEVER READS. A find that cannot
                # descend prints here, returns no rows, and still lets PN_OK through.
                Write-Host '    stderr     : NON-EMPTY -- find did not run cleanly:'
                foreach ($line in ($stderr -split "`r?`n" | Select-Object -First 10)) {
                    if (-not [string]::IsNullOrWhiteSpace($line)) { Write-Host ("      {0}" -f $line.Trim()) }
                }
            }

            $sentinel = 'NEITHER (falls back to the walk)'
            if ($out -match '(^|\r?\n)PN_NO_ROOT\s*($|\r?\n)') { $sentinel = 'PN_NO_ROOT (directory missing)' }
            elseif ($out -match '(^|\r?\n)PN_OK\s*($|\r?\n)')  { $sentinel = 'PN_OK (command reached its end)' }
            Write-Host ("    sentinel   : {0}" -f $sentinel)

            $shown = $out
            if (-not $ShowRaw -and $shown.Length -gt $MaxOutputChars) {
                $shown = $shown.Substring(0, $MaxOutputChars) + "`n      ...truncated, re-run with -ShowRaw"
            }
            Write-Host '    raw reply  :'
            foreach ($line in ($shown -split "`r?`n")) {
                if (-not [string]::IsNullOrWhiteSpace($line)) { Write-Host ("      {0}" -f $line) }
            }

            # WHAT THE PIPELINE MAKES OF IT. Album lines in the raw reply above and a
            # zero here is a parse defect; zero in both is the server's own answer.
            $unparsed = 0
            $parsed   = @(ConvertFrom-PnFindAggregate -Output $out -Root $root -Unparsed ([ref]$unparsed))
            Write-Host ("  -- parsed albums: {0}   unreadable lines: {1}" -f $parsed.Count, $unparsed)
            if ($out -match '(^|\r?\n)PN_FILES\s+(\d+)\s*($|\r?\n)') {
                Write-Host ("  -- find saw {0} file(s)" -f $Matches[2])
            }
            if ($unparsed -gt 0) {
                Write-Host '    >> ROWS THIS COULD NOT READ. A wire-format fault fails EVERY row and'
                Write-Host '    >> produces the healthiest-looking answer there is: no albums, no error.'
            }
            foreach ($a in ($parsed | Select-Object -First 5)) {
                Write-Host ("      {0}  ({1} track(s), {2}MB)" -f `
                    $a.RelPath, $a.TrackCount, [math]::Round($a.Bytes / 1MB, 1))
            }

            if ($parsed.Count -eq 0) {
                Write-Host ''
                Write-Host '    >> THIS SOURCE CONTRIBUTES NO ALBUMS.'
                if ($unparsed -gt 0 -or ($out -match 'PN_FILES\s+[1-9]')) {
                    Write-Host '    >> Since 2.27.0 it is reported SUSPECT rather than empty, so the'
                    Write-Host '    >> fleet will not retire it -- but nothing is gathered from it either.'
                }
                else {
                    Write-Host '    >> find saw no files, so this reads as genuinely empty. If the source'
                    Write-Host '    >> has departed in Seekr, Assemble retires it as DRAINED and never'
                    Write-Host '    >> contacts it again until Seekr reports it present.'
                }
            }
        }
        catch {
            Write-Host ("  COMMAND FAILED: {0}" -f $_.Exception.Message)
        }
        finally {
            try { $session.Dispose() } catch { }
        }
    }

    Write-Host ''
} $ConfigPath $OnlySource $ShowRaw.IsPresent $MaxOutputChars
