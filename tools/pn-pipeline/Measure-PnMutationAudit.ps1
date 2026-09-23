<#
    .SYNOPSIS
        Audits the MUTATION LIST itself: duplication, no-ops, orphans and bookkeeping drift.

    .DESCRIPTION
        Nobody had ever audited the thing that audits everything else. After four
        structural phases had each added, moved and orphaned mutations (2026-09-22), the
        list was worth checking as a whole rather than one -CheckAnchors at a time.

        READ-ONLY, FAST, AND RUNS ON A DIRTY TREE. It parses nothing into memory but the
        harness file. Run it whenever you add mutations, and always before quoting a count.

        BY AST, NOT BY GREP. The entries are hashtable literals full of quotes, backticks
        and embedded newlines; a regex over them gets the easy half and lies about the
        rest. This walks HashtableAst nodes and resolves each $X back to the path its
        Join-Path declared.

        WHAT EACH CHECK IS FOR:

          1 duplicate NAMES      -- two entries under one name make a survivor
                                    unattributable in the report.
          2 duplicate ANCHORS    -- USUALLY LEGITIMATE. Several mutations of one LINE, each
                                    breaking a different condition, share a From and differ
                                    in To. Read them before "fixing" anything.
          3 no-op mutations      -- From identical to To breaks nothing, always passes, and
                                    proves nothing.
          4 unresolved F= vars   -- the mutation silently never applies.
          5 ALIASED vars         -- two names for one path. This is how "ClaimsLocal and
                                    ClaimsRemote have zero mutations" survived a grep and
                                    reached the handoff's §3e and §12c: each name found
                                    half that file's mutations. Fixed 2026-09-22; the check
                                    stays so it cannot come back.
          6 per-file counts      -- by RESOLVED PATH, the only honest way to state scope.
          7 test sets            -- an undeclared Tests= runs the wrong suite. Entries with
                                    NO Tests= are fine: they fall back to $tests by design.
          8 harness bookkeeping  -- every mutated file must be in BOTH the $orig snapshot
                                    and the dirty-check list. An omission from $orig makes
                                    every anchor in that file report 0 MATCHES, which reads
                                    exactly like a mutation that cannot be expressed; an
                                    omission from the dirty list means a crash mid-run
                                    cannot be undone with git.
          9 docstring drift      -- the SCOPE paragraph has been wrong four times.

    .NOTES
        Run from tools/pn-pipeline:
            powershell.exe -NoProfile -File .\Measure-PnMutationAudit.ps1

        Exit code 1 if anything in 1, 3, 4, 5, 8 or 9 is wrong. Check 2 and the "no Tests="
        list are informational and never fail the run.
#>
[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$mod  = $PSScriptRoot
$path = Join-Path $mod 'Measure-PnMutationCoverage.ps1'
if (-not (Test-Path -LiteralPath $path)) { throw "Not found: $path" }

$src = Get-Content -LiteralPath $path -Raw
$ast = [System.Management.Automation.Language.Parser]::ParseFile($path, [ref]$null, [ref]$null)
$bad = 0

# $X = Join-Path $mod 'Private\Thing.ps1'
$fileVar = @{}
foreach ($line in (Get-Content -LiteralPath $path)) {
    if ($line -match "^\`$([A-Za-z]+)\s*=\s*Join-Path\s+\`$mod\s+'([^']+)'") { $fileVar[$Matches[1]] = $Matches[2] }
}
$testVar = @{}
foreach ($line in (Get-Content -LiteralPath $path)) {
    if ($line -match "^\`$(t[A-Za-z]+)\s*=") { $testVar[$Matches[1]] = $true }
}

$entries = @()
foreach ($h in $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.HashtableAst] }, $true)) {
    $keys = @($h.KeyValuePairs | ForEach-Object { $_.Item1.Extent.Text.Trim("'`"") })
    if ($keys -notcontains 'F' -or $keys -notcontains 'N') { continue }
    $e = @{ Line = $h.Extent.StartLineNumber }
    foreach ($kv in $h.KeyValuePairs) { $e[$kv.Item1.Extent.Text.Trim("'`"")] = $kv.Item2.Extent.Text }
    $entries += [PSCustomObject]$e
}

Write-Host ''
Write-Host ("MUTATION AUDIT -- {0} entries" -f $entries.Count)
Write-Host ('=' * 40)

function Show-Section { param([string]$T) Write-Host ''; Write-Host $T }

Show-Section '1. DUPLICATE NAMES'
$dupN = @($entries | Group-Object N | Where-Object { $_.Count -gt 1 })
if ($dupN) { $bad++; $dupN | ForEach-Object { Write-Warning ("   x{0}  {1}  (lines {2})" -f $_.Count, $_.Name, (($_.Group.Line) -join ', ')) } }
else { Write-Host '   (none)' }

Show-Section '2. SHARED ANCHORS (informational -- usually several mutations of one line)'
$dupF = @($entries | Group-Object { "$($_.F)|$($_.From)" } | Where-Object { $_.Count -gt 1 })
if ($dupF) { $dupF | ForEach-Object { Write-Host ("   x{0}  {1}" -f $_.Count, (($_.Group.N) -join ' / ')) } }
else { Write-Host '   (none)' }

Show-Section '3. NO-OP MUTATIONS (From == To)'
$noop = @($entries | Where-Object { $_.From -eq $_.To })
if ($noop) { $bad++; $noop | ForEach-Object { Write-Warning ("   line {0}: {1}" -f $_.Line, $_.N) } }
else { Write-Host '   (none)' }

Show-Section '4. FILE VARIABLES'
$used = @($entries | ForEach-Object { ($_.F -replace '^\$','') } | Sort-Object -Unique)
$unknown = @($used | Where-Object { -not $fileVar.ContainsKey($_) })
if ($unknown) { $bad++; Write-Warning ("   UNRESOLVED: {0}" -f ($unknown -join ', ')) }
else { Write-Host '   all F= vars resolve to a file' }

Show-Section '5. ALIASED FILE VARIABLES (two names, one path)'
$alias = @($fileVar.GetEnumerator() | Group-Object Value | Where-Object { $_.Count -gt 1 })
if ($alias) { $bad++; $alias | ForEach-Object { Write-Warning ("   {0}  <-  {1}" -f $_.Name, (($_.Group.Key) -join ', ')) } }
else { Write-Host '   (none)' }

Show-Section '6. MUTATIONS PER FILE (resolved path)'
$perFile = @{}
foreach ($e in $entries) {
    $v = $e.F -replace '^\$',''
    if ($fileVar.ContainsKey($v)) { $p = $fileVar[$v]; $perFile[$p] = [int]$perFile[$p] + 1 }
}
$perFile.GetEnumerator() | Sort-Object Value -Descending | ForEach-Object { Write-Host ("   {0,3}  {1}" -f $_.Value, $_.Key) }
$totalM = ($perFile.Values | Measure-Object -Sum).Sum
Write-Host ("   ---  {0} mutations across {1} files" -f $totalM, $perFile.Count)

Show-Section '7. TEST SETS'
$tUsed = @($entries | Where-Object { $_.Tests } | ForEach-Object { ($_.Tests -replace '^\$','') } | Sort-Object -Unique)
$tUnknown = @($tUsed | Where-Object { $_ -notmatch '^[a-zA-Z]+$' -eq $false -and -not $testVar.ContainsKey($_) })
if ($tUnknown) { $bad++; Write-Warning ("   UNDECLARED: {0}" -f ($tUnknown -join ', ')) }
else { Write-Host '   every simple Tests= var is declared (inline @(...) expressions are not checked)' }
Write-Host ("   entries with no Tests= (fall back to `$tests, by design): {0}" -f @($entries | Where-Object { -not $_.Tests }).Count)

Show-Section '8. HARNESS BOOKKEEPING'
$origLine  = ([regex]::Match($src, '(?m)^foreach \(\$f in @\((.*?)\)\) \{')).Groups[1].Value
$dirtyLine = ([regex]::Match($src, '(?m)^\$dirty = @\(& git -C \$mod status --porcelain -- (.*?) 2>\$null\)')).Groups[1].Value
$origVars  = @([regex]::Matches($origLine,  '\$([A-Za-z]+)') | ForEach-Object { $_.Groups[1].Value })
$dirtyVars = @([regex]::Matches($dirtyLine, '\$([A-Za-z]+)') | ForEach-Object { $_.Groups[1].Value } | Where-Object { $_ -notin @('mod','null') })
$missOrig  = @($used | Where-Object { $origVars  -notcontains $_ })
$missDirty = @($used | Where-Object { $dirtyVars -notcontains $_ })
if ($missOrig)  { $bad++; Write-Warning ("   NOT IN `$orig (every anchor will read 0): {0}" -f ($missOrig -join ', ')) }
else { Write-Host '   every mutated file is in $orig' }
if ($missDirty) { $bad++; Write-Warning ("   NOT DIRTY-CHECKED (crash unrecoverable): {0}" -f ($missDirty -join ', ')) }
else { Write-Host '   every mutated file is dirty-checked' }

Show-Section '9. DOCSTRING SCOPE'
$claim = [regex]::Match($src, '\*\*(\d+) mutations across (\d+) files\*\*')
if ($claim.Success) {
    $cm = [int]$claim.Groups[1].Value; $cf = [int]$claim.Groups[2].Value
    Write-Host ("   claims : {0} across {1}" -f $cm, $cf)
    Write-Host ("   actual : {0} across {1}" -f $totalM, $perFile.Count)
    if ($cm -ne $totalM -or $cf -ne $perFile.Count) { $bad++; Write-Warning '   >>> DRIFT -- update the SCOPE paragraph' }
    else { Write-Host '   matches' }
}
else { $bad++; Write-Warning '   no scope claim found in the docstring' }

Write-Host ''
if ($bad -eq 0) { Write-Host 'AUDIT CLEAN.' -ForegroundColor Green; exit 0 }
Write-Host ("{0} problem area(s) above." -f $bad) -ForegroundColor Yellow
exit 1
