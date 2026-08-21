# Preflight validation of Platinum Notes' OWN settings.
#
# Three of PN's settings are load-bearing for this pipeline, and every one of them fails
# silently at runtime rather than at startup:
#
#   OutputFolder                must equal PnOutputDir, or Collect looks in an empty
#                               directory and reports a systemic stop for a whole batch
#   MirrorInputFolderStructure  must be True, or outputs land flat in the output folder
#                               and identically named tracks across albums overwrite
#                               one another (measured 2026-08-21)
#   SameFolder                  must be False, or output is written beside the input
#                               and never reaches PnOutputDir at all
#
# Checking them costs one file read and turns a guaranteed lost batch into a startup
# error that names the mismatch.

function Read-PnSettingsFile {
    <#
        Parses a .NET settings XML file (either Platinum Notes.exe.config or a
        user.config) into a plain name -> value hashtable. Returns an empty hashtable
        for a missing or unparseable file: an unreadable file must degrade to
        "unknown", never to a false mismatch.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Path)

    $out = @{}
    if (-not (Test-Path -LiteralPath $Path)) { return $out }

    try {
        [xml]$xml = Get-Content -LiteralPath $Path -Raw
    }
    catch { return $out }

    foreach ($node in $xml.SelectNodes('//setting')) {
        $name = $node.GetAttribute('name')
        if ([string]::IsNullOrWhiteSpace($name)) { continue }
        # $node.value is the child <value> ELEMENT; its text is what we want. Reading
        # $node.value directly yields the element, not the string.
        $valueNode = $node.SelectSingleNode('value')
        if ($null -ne $valueNode) { $out[$name] = $valueNode.InnerText }
    }
    return $out
}

function Get-PnUserConfigPath {
    <#
        %LOCALAPPDATA%\Mixed_In_Key_LLC\Platinum_Notes.exe_Url_<hash>\<version>\user.config
        The hash is derived from the executable's path and the version changes on
        upgrade, so this globs and takes the most recently written one.
    #>
    [CmdletBinding()]
    param([string]$BaseDir = ([System.IO.Path]::Combine($env:LOCALAPPDATA, 'Mixed_In_Key_LLC')))

    if (-not (Test-Path -LiteralPath $BaseDir)) { return $null }
    $found = @(Get-ChildItem -LiteralPath $BaseDir -Recurse -Filter 'user.config' -ErrorAction SilentlyContinue |
               Sort-Object LastWriteTime -Descending)
    if ($found.Count -eq 0) { return $null }
    return $found[0].FullName
}

function Get-PnApplicationSetting {
    <#
        Effective settings: the exe.config defaults, overlaid with anything the user
        has actually changed (which is all user.config contains).
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [string]$ExeConfigPath,
        [string]$UserConfigPath
    )

    if ([string]::IsNullOrWhiteSpace($ExeConfigPath)) {
        $ExeConfigPath = "$($Config.PnExePath).config"
    }
    if (-not $PSBoundParameters.ContainsKey('UserConfigPath')) {
        $UserConfigPath = Get-PnUserConfigPath
    }

    $merged = Read-PnSettingsFile -Path $ExeConfigPath
    if (-not [string]::IsNullOrWhiteSpace($UserConfigPath)) {
        foreach ($kv in (Read-PnSettingsFile -Path $UserConfigPath).GetEnumerator()) {
            if (-not [string]::IsNullOrWhiteSpace([string]$kv.Value)) { $merged[$kv.Key] = $kv.Value }
        }
    }
    return $merged
}

function Test-PnApplicationConfig {
    <#
        Returns Ok / Checked / Issues. Checked is false when PN's settings could not be
        read at all -- that is a warning, not a failure, because refusing to run on a
        failed READ would be worse than the risk it guards against.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [hashtable]$Settings
    )

    if (-not $PSBoundParameters.ContainsKey('Settings')) {
        $Settings = Get-PnApplicationSetting -Config $Config
    }

    if ($null -eq $Settings -or $Settings.Count -eq 0) {
        return [PSCustomObject]@{
            Ok = $true; Checked = $false
            Issues = @("Could not read Platinum Notes' settings; skipping preflight checks.")
        }
    }

    $issues = New-Object System.Collections.ArrayList

    $outputFolder = [string]$Settings['OutputFolder']
    if ([string]::IsNullOrWhiteSpace($outputFolder)) {
        [void]$issues.Add("Platinum Notes has no OutputFolder set; set it to $($Config.PnOutputDir).")
    }
    elseif ($outputFolder.TrimEnd('\') -ne ([string]$Config.PnOutputDir).TrimEnd('\')) {
        [void]$issues.Add("Platinum Notes writes to '$outputFolder' but PnOutputDir is '$($Config.PnOutputDir)'. Collect would find nothing.")
    }

    if ($Settings.ContainsKey('MirrorInputFolderStructure') -and
        [string]$Settings['MirrorInputFolderStructure'] -ne 'True') {
        [void]$issues.Add("MirrorInputFolderStructure is '$($Settings['MirrorInputFolderStructure'])'; it must be True or outputs land flat and same-named tracks overwrite each other.")
    }

    if ($Settings.ContainsKey('SameFolder') -and [string]$Settings['SameFolder'] -eq 'True') {
        [void]$issues.Add("SameFolder is True, so Platinum Notes writes beside the input instead of into PnOutputDir.")
    }

    return [PSCustomObject]@{
        Ok      = ($issues.Count -eq 0)
        Checked = $true
        Issues  = @($issues)
    }
}
