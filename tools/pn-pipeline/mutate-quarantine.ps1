<#
    .SYNOPSIS
        Mutation-tests the quarantine retry and condemned-sweep suites.

    .DESCRIPTION
        A GREEN TEST THAT HAS NEVER BEEN RED IS AN ASSERTION ABOUT NOTHING.

        The quarantine-record tests were written alongside their implementation and passed
        on their first run, so none had ever been observed to fail. Running this found
        three that survived the mutation of the very behaviour they named:

          * "reads the timestamp back as UTC whatever ConvertFrom-Json made of it" never
            executed the [datetime] branch at all. MEASURED 2026-09-12: Windows PowerShell
            5.1's ConvertFrom-Json returns a STRING for an ISO-8601 field, while PowerShell
            7 returns a [datetime] in Local kind. The test fed it a live ConvertFrom-Json
            result, so on 5.1 it only ever exercised the string path -- and deleting the
            .ToUniversalTime() from the datetime path left it green.
          * "reads a fleet entry back to its ORIGINAL RelPath" could not tell the verdict
            from the path, because Move-PnAlbumToFailed derives one from the other and they
            agree for every entry it writes.
          * Nothing at all covered the input+output PAIR requirement, which is what stops
            an album legitimately named 'input' being read as an entry whose parent is the
            artist directory.

        Each mutation breaks one specific behaviour, runs the suites, and records which
        tests died. Two reports come out: mutations that KILLED NOTHING (a behaviour under
        no observation), and tests that NO mutation could kill (an assertion under no
        pressure). Both should be empty. They were, at 56/56, on 2026-09-12.

        Line endings are normalised per file before matching. This repo has both -- the
        newer Private/*.ps1 are LF, Config.ps1 and Phases.ps1 are CRLF -- and a multi-line
        mutation written with the wrong one silently matches nothing, which looks exactly
        like a mutation that cannot be expressed.

    .NOTES
        THIS EDITS SOURCE FILES IN PLACE and restores them from their original bytes in a
        finally. It refuses to start unless those files are clean in git, so that a crash
        mid-run is always recoverable with `git checkout -- tools/pn-pipeline`.

        Run from tools/pn-pipeline:
            powershell.exe -NoProfile -Command "Import-Module Pester -MinimumVersion 5.0; .\mutate-quarantine.ps1"
#>
[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$mod = $PSScriptRoot

$Q = Join-Path $mod 'Private\Quarantine.ps1'
$T = Join-Path $mod 'Private\Transfer.ps1'
$C = Join-Path $mod 'Private\Config.ps1'
$P = Join-Path $mod 'Private\Phases.ps1'
$D = Join-Path $mod 'Private\Disk.ps1'
$I = Join-Path $mod 'Public\Invoke-PnCommand.ps1'

# EVERY test file the 2.29.0 work added to or changed. Covering only the two new files
# would have left twelve tests unmeasured -- four of which had never been observed to
# fail either, because they happened to assert something the OLD code also satisfied.
$tests = @((Join-Path $mod 'tests\QuarantineRetry.Tests.ps1'),
           (Join-Path $mod 'tests\CondemnedSweep.Tests.ps1'),
           (Join-Path $mod 'tests\Disk.Tests.ps1'),
           (Join-Path $mod 'tests\Command.Tests.ps1'),
           (Join-Path $mod 'tests\TransferSet.Tests.ps1'))

# REFUSES TO RUN ON A DIRTY TREE. The restore below is belt and braces; git is the
# braces, and it only works if there was nothing uncommitted to lose.
$dirty = @(& git -C $mod status --porcelain -- $Q $T $C $P $D $I 2>$null)
if ($dirty.Count -gt 0) {
    throw ("Refusing to mutate: these files have uncommitted changes, so a crash " +
           "mid-run could not be undone with git. Commit or stash first.`n  " +
           ($dirty -join "`n  "))
}

$orig = @{}
foreach ($f in @($Q, $T, $C, $P, $D, $I)) {
    $orig[$f] = @{ Bytes = [System.IO.File]::ReadAllBytes($f); Text = [System.IO.File]::ReadAllText($f) }
}

$mutations = @(
    # ---------------------------------------------------------- Quarantine.ps1
    @{ F=$Q; N='attempt key not composite';       From='return "quarantine|$RelPath"'; To='return $RelPath' }
    @{ F=$Q; N='max default not 2';               From='    if ($n -lt 1) { return 2 }'; To='    if ($n -lt 1) { return 5 }' }
    @{ F=$Q; N='max ignores config';              From="    if (`$n -lt 1) { return 2 }`n    return `$n"; To="    if (`$n -lt 1) { return 2 }`n    return 2" }
    @{ F=$Q; N='no UTC convert for [datetime]';   From='    if ($Value -is [datetime]) { return ([datetime]$Value).ToUniversalTime() }'; To='    if ($Value -is [datetime]) { return ([datetime]$Value) }' }
    @{ F=$Q; N='zoneless string assumed UTC';     From='    if ($ok) { return $out.ToUniversalTime() }'; To='    if ($ok) { return $out }' }
    @{ F=$Q; N='bad timestamp no fallback';       From="RoundtripKind, [ref]`$out)`n    if (`$ok) { return `$out.ToUniversalTime() }"; To="RoundtripKind, [ref]`$out)`n    return `$out.ToUniversalTime()" }
    @{ F=$Q; N='missing verdict throws';          From='    if (-not (Test-Path -LiteralPath $p)) { return $null }'; To='    if (-not (Test-Path -LiteralPath $p)) { throw "no verdict" }' }
    @{ F=$Q; N='verdict written empty';           From='                       -Content ($Verdict | ConvertTo-Json -Depth 4)'; To='                       -Content ''{}''' }
    @{ F=$Q; N='orphaned-output is an entry';     From="        if (`$batch.Name -like 'orphaned-output-*') { continue }"; To='        if ($false) { continue }' }
    @{ F=$Q; N='blank FailedDir unguarded';       From='    if ([string]::IsNullOrWhiteSpace($root) -or -not (Test-Path -LiteralPath $root)) { return @() }'; To='    if (-not (Test-Path -LiteralPath $root)) { return @() }' }
    @{ F=$Q; N='missing failed/ neither guarded nor absorbed'
       From="    if ([string]::IsNullOrWhiteSpace(`$root) -or -not (Test-Path -LiteralPath `$root)) { return @() }`n`n    foreach (`$batch in @(Get-ChildItem -LiteralPath `$root -Directory -ErrorAction SilentlyContinue)) {"
       To  ="    if ([string]::IsNullOrWhiteSpace(`$root)) { return @() }`n`n    foreach (`$batch in @(Get-ChildItem -LiteralPath `$root -Directory)) {" }
    @{ F=$Q; N='input/output pair not required';  From="            if (-not (Test-Path -LiteralPath ([System.IO.Path]::Combine(`$d.FullName, 'output')))) { continue }"; To='            if ($false) { continue }' }
    @{ F=$Q; N='_src_ not stripped';              From='            $relPath = $Matches[2]'; To='            $relPath = $stageRel' }
    @{ F=$Q; N='verdict RelPath ignored';         From='        $relPath   = [string]$v.RelPath'; To='        $relPath   = ''''' }
    @{ F=$Q; N='verdict Source ignored';          From='        $source    = [string]$v.Source'; To='        $source    = ''''' }
    @{ F=$Q; N='uncounted album reads 0';         From='    if ($n -lt 1) { return 1 }'; To='    if ($false) { return 1 }' }
    @{ F=$Q; N='attempt table never read';        From="    if (`$n -lt 1) { return 1 }`n    return [int]`$n"; To="    if (`$n -lt 1) { return 1 }`n    return 1" }
    @{ F=$Q; N='release key dropped';             From='                       -Release (Get-PnAlbumRelease -TrackCount $TrackCount -Bytes $Bytes)'; To='                       ' }
    @{ F=$Q; N='TrackCount counts wrong files';   From='    $tracks  = @($content.AudioFiles).Count'; To='    $tracks  = @($content.OtherFiles).Count' }
    @{ F=$Q; N='Bytes reports zero';              From='    $bytes   = [long]$content.TotalBytes'; To='    $bytes   = [long]0' }
    @{ F=$Q; N='HasVerdict always true';          From='        HasVerdict     = ($null -ne $v)'; To='        HasVerdict     = $true' }
    @{ F=$Q; N='Permanent never read';            From='        $permanent = [bool]$v.Permanent'; To='        $permanent = $false' }
    @{ F=$Q; N='permanent filter dropped';        From='        (-not $_.Permanent) -and $_.TrackCount -gt 0 -and $_.Attempts -lt $max'; To='        $_.TrackCount -gt 0 -and $_.Attempts -lt $max' }
    @{ F=$Q; N='audio filter dropped';            From='        (-not $_.Permanent) -and $_.TrackCount -gt 0 -and $_.Attempts -lt $max'; To='        (-not $_.Permanent) -and $_.Attempts -lt $max' }
    @{ F=$Q; N='budget filter dropped';           From='        (-not $_.Permanent) -and $_.TrackCount -gt 0 -and $_.Attempts -lt $max'; To='        (-not $_.Permanent) -and $_.TrackCount -gt 0' }
    @{ F=$Q; N='collision dedupe dropped';        From='        if ($seen.ContainsKey($k)) { continue }'; To='        if ($false) { continue }' }
    @{ F=$Q; N='oldest-first sort dropped';       From='    foreach ($e in @($ok | Sort-Object -Property QuarantinedUtc, Path)) {'; To='    foreach ($e in @($ok | Sort-Object -Property Path -Descending)) {' }
    @{ F=$Q; N='husk parents not removed';        From='        Remove-PnEmptyQuarantineParent -Config $Config -Path $e.Path'; To='        ' }
    @{ F=$Q; N='no-audio entry is kept';          From='        elseif ($e.TrackCount -le 0) {'; To='        elseif ($false) {' }
    @{ F=$Q; N='orphaned outputs never swept';    From='    $orph = Remove-PnOrphanedOutput -Config $Config -BatchId $batchId'; To='    $orph = [PSCustomObject]@{ Removed = 0; Bytes = [long]0; Failed = 0 }' }

    # ------------------------------------------------------------ Transfer.ps1
    @{ F=$T; N='inventory Files is 0 not -1';     From='            Files    = -1'; To='            Files    = 0' }
    @{ F=$T; N='retry source not offered first';  From='        return @($script:PnRetrySource) +'; To='        return @() +' }
    @{ F=$T; N='retry pull copies nothing';       From='        Copy-PnDirectoryFile -SourcePath $e.InputDir -DestinationPath $LocalDir'; To='        ' }
    @{ F=$T; N='already-gone reported as failure';From='        if ($null -eq $e) { return $true }'; To='        if ($null -eq $e) { return $false }' }
    @{ F=$T; N='husk cleanup skipped on delete';  From='        Remove-PnEmptyQuarantineParent -Config $this.Config -Path $e.Path'; To='        ' }
    @{ F=$T; N='ListUnitNames exposes batches';   From='    $obj | Add-Member -MemberType ScriptMethod -Name ListUnitNames -Value { return @() }'; To='    $obj | Add-Member -MemberType ScriptMethod -Name ListUnitNames -Value { return @(''B1'') }' }
    @{ F=$T; N='scan index never used';           From='        if ($null -ne $this.Index) {'; To='        if ($false) {' }

    # -------------------------------------------------------------- Config.ps1
    @{ F=$C; N='retry name not reserved';         From='    if ($Name.ToLowerInvariant() -eq $script:PnRetrySource) {'; To='    if ($false) {' }
    @{ F=$C; N='reserved name is case sensitive'; From='    if ($Name.ToLowerInvariant() -eq $script:PnRetrySource) {'; To='    if ($Name -ceq $script:PnRetrySource) {' }
    @{ F=$C; N='every source name is refused';    From="    return ''`n}"; To="    return 'nope'`n}" }

    # -------------------------------------------------------------- Phases.ps1
    @{ F=$P; N='retry-source seed dropped';       From='        if ($srcName -eq $script:PnRetrySource -and'; To='        if ($false -and' }
    @{ F=$P; N='-Permanent still counts';         From='    if (-not $Permanent) {'; To='    if ($true) {' }
    @{ F=$P; N='verdict never written';           From='    Write-PnQuarantineVerdict -Config $Config -Path $base -Verdict ([PSCustomObject]@{'; To='    $null = ([PSCustomObject]@{' }
    @{ F=$P; N='sweep is not wrapped in Housekeep'
       From="    try { Invoke-PnCondemnedSweep -Config `$Config -Manifest `$Manifest | Out-Null }`n    catch {"
       To  ="    if (`$true) { Invoke-PnCondemnedSweep -Config `$Config -Manifest `$Manifest | Out-Null }`n    if (`$false) {" }

    # ---------------------------------------------------------------- Disk.ps1
    # The headroom half of 2.29.0. Two of its tests had never been observed red: they
    # expect a REFUSAL, and the old 2x arithmetic refused those cases too.
    @{ F=$D; N='OutputSizeRatio ignored, always 1.0'; From='    if ($val -gt 0) { return [double]$val }'; To='    if ($false) { return [double]$val }' }
    @{ F=$D; N='a missing ratio key is reported as a mistake'; From="    if (-not `$Config.ContainsKey('OutputSizeRatio')) { return [double]1.0 }"; To='    if ($false) { return [double]1.0 }' }
    @{ F=$D; N='the warn-once latch is dropped';  From='    if (-not $script:PnOutputRatioWarned -and'; To='    if ($true -and' }
    @{ F=$D; N='a bad ratio is read as 0, not 1.0'; From='    try { if ($null -ne $raw) { $val = [double]$raw } } catch { $val = [double]0 }'; To='    $val = [double]0' }
    @{ F=$D; N='output charged a full copy, not the ratio'; From='        @{ Dir = [string]$Config[''PnOutputDir'']; Share = [double]$ratio })) {'; To='        @{ Dir = [string]$Config[''PnOutputDir'']; Share = [double]1.0 })) {' }
    @{ F=$D; N='the no-staging fallback still doubles'; From='        $want = [long][math]::Ceiling([double]$Bytes * (1.0 + $ratio)) + $margin'; To='        $want = ($Bytes * 2) + $margin' }
    @{ F=$D; N='the margin is not applied';       From='        if ((Get-PnFreeBytes -Path "$vol\") -lt ($need[$vol] + $margin)) { return $false }'; To='        if ((Get-PnFreeBytes -Path "$vol\") -lt ($need[$vol])) { return $false }' }
    @{ F=$D; N='the headroom comparison is inverted'; From='        if ((Get-PnFreeBytes -Path "$vol\") -lt ($need[$vol] + $margin)) { return $false }'; To='        if ((Get-PnFreeBytes -Path "$vol\") -gt ($need[$vol] + $margin)) { return $false }' }
    @{ F=$D; N='the ratio fallback is not 1.0';   From="    return [double]1.0`n}"; To="    return [double]0.5`n}" }

    # ------------------------------------------------- Public/Invoke-PnCommand.ps1
    @{ F=$I; N='retry -Album leaves the quarantine counter'; From='            Clear-PnAttempt -Config $Config -Key (Get-PnQuarantineAttemptKey -RelPath $Album)'; To='            ' }
    @{ F=$I; N='retry -Album clears nothing at all';         From='            Clear-PnAttempt -Config $Config -Key $Album'; To='            ' }

    # ------------------------------------------- Transfer.ps1, the retry registration
    @{ F=$T; N='Source() does not answer for retry'; From='        if ($Name -eq $script:PnRetrySource) {'; To='        if ($false) {' }
)

$killed = @{}
$rows   = @()
try {
    $i = 0
    foreach ($m in $mutations) {
        $i++
        Write-Progress -Activity 'Mutation testing' -Status $m.N -PercentComplete (100 * $i / $mutations.Count)
        $f  = $m.F
        $nl = $(if ($orig[$f].Text.Contains("`r`n")) { "`r`n" } else { "`n" })
        $from = (($m.From -replace "`r`n", "`n")).Replace("`n", $nl)
        $to   = (($m.To   -replace "`r`n", "`n")).Replace("`n", $nl)

        if (-not $orig[$f].Text.Contains($from)) {
            # Not a passing grade. The mutation never ran, so it proves nothing -- and it
            # is indistinguishable from a survivor unless it is reported separately.
            $rows += [PSCustomObject]@{ Mutation = $m.N; Result = '!! DID NOT APPLY !!' }
            continue
        }

        [System.IO.File]::WriteAllText($f, $orig[$f].Text.Replace($from, $to), (New-Object System.Text.UTF8Encoding($false)))
        try {
            $r = Invoke-Pester -Path $tests -PassThru -Output None -ErrorAction SilentlyContinue
            # ExpandedName, NOT a split of ExpandedPath on '.'. Pester joins Describe and
            # It with a dot, but an It name may CONTAIN one -- "reads a missing key as 1.0
            # and says nothing" truncates to "0 and says nothing" -- and a mangled name
            # never matches the full list below, so a test that was killed is reported as
            # unkillable. Three of this suite's names have a dot in them.
            $fails = @($r.Failed | ForEach-Object { $_.ExpandedName })
            foreach ($t in $fails) { $killed[$t] = $true }
            $rows += [PSCustomObject]@{ Mutation = $m.N; Result = $(if ($fails.Count) { "killed $($fails.Count)" } else { '!! SURVIVED !!' }) }
        }
        finally { [System.IO.File]::WriteAllBytes($f, $orig[$f].Bytes) }
    }
}
finally {
    foreach ($k in @($orig.Keys)) { [System.IO.File]::WriteAllBytes($k, $orig[$k].Bytes) }
    Write-Progress -Activity 'Mutation testing' -Completed
}

$all   = @((Invoke-Pester -Path $tests -PassThru -Output None).Tests | ForEach-Object { $_.ExpandedName })
$never = @($all | Where-Object { -not $killed.ContainsKey($_) })
$bad   = @($rows | Where-Object { $_.Result -notlike 'killed*' })

Write-Host ''
Write-Host '== mutations that killed nothing (a behaviour under no observation) =='
if ($bad.Count -eq 0) { Write-Host '  (none)' }
else { $bad | ForEach-Object { Write-Host ("  - {0}  [{1}]" -f $_.Mutation, $_.Result) } }

Write-Host ''
Write-Host ("== tests: {0}, killed by at least one mutation: {1} ==" -f $all.Count, $killed.Count)
Write-Host '== tests no mutation could kill (an assertion under no pressure) =='
if ($never.Count -eq 0) { Write-Host '  (none)' }
else { $never | ForEach-Object { Write-Host "  - $_" } }

Write-Host ''
if ($bad.Count -eq 0 -and $never.Count -eq 0) { Write-Host 'CLEAN.' -ForegroundColor Green }
else { Write-Host 'GAPS ABOVE.' -ForegroundColor Yellow }
