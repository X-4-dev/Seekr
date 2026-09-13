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

# --- shell primitives ---------------------------------------------------------------

function ConvertTo-PnShellQuote {
    [CmdletBinding()]
    param([Parameter(Mandatory)][AllowEmptyString()][string]$Value)
    return "'" + ($Value -replace "'", "'\''") + "'"
}

function ConvertTo-PnPosixRelPath {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$RelPath)
    return (($RelPath -replace '\\', '/').Trim('/'))
}

function Assert-PnClaimRoot {
    [CmdletBinding()]
    param([Parameter(Mandatory)][AllowEmptyString()][string]$Root)
    $r = $Root.TrimEnd('/')
    if ([string]::IsNullOrWhiteSpace($r) -or -not $r.StartsWith('/')) {
        throw "Claim root '$Root' must be an absolute POSIX path."
    }
    if ($r -match '[\*\?\[\]\\]') {
        throw "Claim root '$Root' contains a glob character (* ? [ ] \); find -path and shell globs would misread it."
    }
    return $r
}

function Assert-PnShellWord {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][AllowEmptyString()][string]$Value,
        [Parameter(Mandatory)][string]$What
    )
    if ($Value -cnotmatch '^[A-Za-z0-9][A-Za-z0-9._-]*$') {
        throw "$What '$Value' is not safe to place unquoted in a shell command."
    }
}

function Format-PnClaimSlot {
    [CmdletBinding()]
    param([Parameter(Mandatory)][int]$Index)
    return ('a{0:D4}' -f $Index)
}

function Get-PnClaimSlotIndex {
    [CmdletBinding()]
    param([AllowNull()][AllowEmptyString()][string]$Slot)
    if ($Slot -cmatch '^a(\d+)$') { return [int]$Matches[1] }
    return 0
}

function Get-PnClaimRelPath {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][string]$BatchId,
        [Parameter(Mandatory)][string]$Slot
    )
    return ".pn-claim/$Name/$BatchId/$Slot"
}

function Get-PnAudioFindExpression {
    return ((Get-PnAudioExtension | ForEach-Object { "-iname '*$_'" }) -join ' -o ')
}

function ConvertTo-PnOneLineScript {
    <#
        Templates are written one statement per line so they can be read. ExecuteCommand
        is handed ONE line, so the lines are joined with spaces -- which is why every
        template line ends in `;`, `then`, `do` or `else` and never relies on a newline to
        terminate a command. ClaimShell.Tests.ps1 runs every command, because a missing `;`
        is invisible to a string test.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Template,
        [Parameter(Mandatory)][hashtable]$Values
    )
    # Placeholders are checked against the TEMPLATE, the template is flattened to one line
    # FIRST, and the values go in with ONE regex pass. Replacing key by key would re-scan
    # inserted text, so an album literally named '@@NAME@@' would be rewritten by a later
    # key; flattening after insertion would split a quoted name that contains a newline.
    # A value that is itself a template (the release loop) must be flattened by its builder.
    $missing = @([regex]::Matches($Template, '@@([A-Z_]+)@@') | ForEach-Object { $_.Groups[1].Value } |
                 Where-Object { -not $Values.ContainsKey($_) } | Select-Object -Unique)
    if ($missing.Count -gt 0) { throw "Unfilled placeholder in claim command: @@$($missing[0])@@" }
    $flat = (@($Template -split "`r?`n") | ForEach-Object { $_.Trim() } | Where-Object { $_ -ne '' }) -join ' '
    return [regex]::Replace($flat, '@@([A-Z_]+)@@',
                            [System.Text.RegularExpressions.MatchEvaluator]{ param($m) [string]$Values[$m.Groups[1].Value] })
}

function Get-PnClaimItemWords {
    [CmdletBinding()]
    param([Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Items)
    if (@($Items).Count -eq 0) { throw 'A claim command needs at least one album.' }
    $words = foreach ($i in @($Items)) {
        $slot = [string]$i.Slot
        Assert-PnShellWord -Value $slot -What 'slot'
        $rel = [string]$i.RelPath
        if (-not (Test-PnSafeRelPath -RelPath $rel)) {
            throw "Refusing to compose a claim command around unsafe path '$rel'."
        }
        ConvertTo-PnShellQuote -Value ($slot + '|' + (ConvertTo-PnPosixRelPath -RelPath $rel))
    }
    return (@($words) -join ' ')
}

function Get-PnClaimSlotWords {
    [CmdletBinding()]
    param([Parameter(Mandatory)][AllowEmptyCollection()][string[]]$Slots, [switch]$AllowEmpty)
    if (@($Slots).Count -eq 0) {
        if ($AllowEmpty) { return "''" }
        throw 'This claim command needs at least one slot.'
    }
    foreach ($s in @($Slots)) { Assert-PnShellWord -Value $s -What 'slot' }
    return (@($Slots) -join ' ')
}

# --- parsers ------------------------------------------------------------------------

function ConvertFrom-PnIndexedVerdict {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][AllowEmptyString()][string]$Output,
        [Parameter(Mandatory)][string[]]$Allowed,
        [Parameter(Mandatory)][int]$Count
    )
    $out = @{}
    foreach ($line in @($Output -split "`r?`n")) {
        $parts = $line.Split('|', 3)
        if ($parts.Count -lt 2) { continue }
        if ($Allowed -cnotcontains $parts[0]) { continue }
        $n = 0
        if (-not [int]::TryParse($parts[1], [ref]$n)) { continue }
        if ($n -lt 1 -or $n -gt $Count) { continue }
        $extra = ''
        if ($parts.Count -eq 3) { $extra = $parts[2] }
        $out[$n] = [PSCustomObject]@{ Verdict = $parts[0]; Extra = $extra }
    }
    return $out
}

function ConvertFrom-PnKeyedVerdict {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][AllowEmptyString()][string]$Output,
        [Parameter(Mandatory)][string[]]$Allowed
    )
    $out = New-Object System.Collections.ArrayList
    foreach ($line in @($Output -split "`r?`n")) {
        $parts = $line.Split('|', 3)
        if ($parts.Count -lt 2) { continue }
        if ($Allowed -cnotcontains $parts[0]) { continue }
        $extra = ''
        if ($parts.Count -eq 3) { $extra = $parts[2] }
        [void]$out.Add([PSCustomObject]@{ Verdict = $parts[0]; Key = $parts[1]; Extra = $extra })
    }
    return @($out)
}

function Get-PnClaimSentinel {
    [CmdletBinding()]
    param([Parameter(Mandatory)][AllowEmptyString()][string]$Output)
    foreach ($s in @('PN_NO_ROOT', 'PN_XDEV', 'PN_FRESH', 'PN_GONE')) {
        if ($Output -match "(^|\r?\n)$s\s*(\r?\n|$)") { return [PSCustomObject]@{ Name = $s; Detail = '' } }
    }
    if ($Output -match '(^|\r?\n)PN_OWNER\|([^\r\n]*)') {
        return [PSCustomObject]@{ Name = 'PN_OWNER'; Detail = $Matches[2] }
    }
    if ($Output -match '(^|\r?\n)PN_OK\s*(\r?\n|$)') { return [PSCustomObject]@{ Name = 'PN_OK'; Detail = '' } }
    return [PSCustomObject]@{ Name = ''; Detail = '' }
}

# --- commands: capability, claim, slot state, commit ---------------------------------

function Get-PnClaimCapabilityCommand {
    $t = @'
d=$(mktemp -d 2>/dev/null);
if [ -n "$d" ] && mkdir "$d/a" && mv -T -- "$d/a" "$d/b" && stat -c %d:%i "$d/b" >/dev/null && touch -c "$d/b" && [ -n "$(find "$d/b" -maxdepth 0 -mmin -60)" ] && date -d '-1 days' +%Y%m%d >/dev/null && du -sb "$d" >/dev/null; then echo PN_CLAIM_CAP_OK; fi;
if [ -n "$d" ]; then rm -rf -- "$d"; fi;
echo PN_CAP_DONE
'@
    return (ConvertTo-PnOneLineScript -Template $t -Values @{})
}

function Get-PnClaimCommand {
    <#
        Spec 5.3. The owner check (5.2, deviation 2) runs first; then, per album, the device
        check BEFORE mv (GNU mv silently copies across filesystems, and two copies would
        both "win") and the inode check after it. A slot or .rel that already exists is
        FAILED, never overwritten (deviation 8).
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Root,
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][string]$Token,
        [Parameter(Mandatory)][string]$BatchId,
        [Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Items
    )
    $r = Assert-PnClaimRoot -Root $Root
    Assert-PnShellWord -Value $Name -What 'PipelineName'
    Assert-PnShellWord -Value $Token -What 'token'
    Assert-PnShellWord -Value $BatchId -What 'BatchId'
    $words = Get-PnClaimItemWords -Items $Items

    $t = @'
R=@@ROOT@@; P="$R/.pn-claim"; B="$P/@@NAME@@"; C="$B/@@BATCH@@";
if [ ! -d "$R" ]; then echo PN_NO_ROOT;
else
mkdir -p "$P" 2>/dev/null;
if [ "$(stat -c %d "$R")" != "$(stat -c %d "$P")" ]; then echo PN_XDEV;
else
mkdir -p "$B" 2>/dev/null;
if [ -z "$(ls -A "$B" 2>/dev/null | grep '^\.owner-')" ]; then mkdir "$B/.owner-@@TOKEN@@" 2>/dev/null; fi;
o=$(ls -A "$B" 2>/dev/null | grep '^\.owner-' | grep -v '^\.owner-@@TOKEN@@$' | head -n 1);
if [ ! -d "$B/.owner-@@TOKEN@@" ] || [ -n "$o" ]; then echo "PN_OWNER|$o";
else
rd=$(stat -c %d "$R"); mkdir -p "$C/.committed"; touch -c "$C"; i=0;
for x in @@ITEMS@@; do
i=$((i+1)); slot=${x%%|*}; rel=${x#*|}; s="$R/$rel"; d="$C/$slot";
if [ ! -d "$s" ]; then echo "LOST|$i";
elif [ -e "$d" ] || [ -e "$d.rel" ]; then echo "FAILED|$i";
elif [ "$(stat -c %d "$s")" != "$rd" ]; then echo "XDEV|$i";
elif [ -n "$(find "$s" -mindepth 2 -type f \( @@AUDIO@@ \) -print -quit 2>/dev/null)" ]; then echo "NESTED|$i";
else
ino=$(stat -c %i "$s"); printf '%s' "$rel" > "$d.rel";
if mv -T -- "$s" "$d" 2>/dev/null; then
if [ "$(stat -c %d:%i "$d" 2>/dev/null)" = "$rd:$ino" ]; then echo "WON|$i"; else echo "COPIED|$i"; fi;
else
rm -f -- "$d.rel";
if [ -d "$s" ]; then echo "FAILED|$i"; else echo "LOST|$i"; fi;
fi;
fi;
done;
echo PN_OK;
fi;
fi;
fi
'@
    return (ConvertTo-PnOneLineScript -Template $t -Values @{
        ROOT = (ConvertTo-PnShellQuote -Value $r); NAME = $Name; TOKEN = $Token; BATCH = $BatchId
        ITEMS = $words; AUDIO = (Get-PnAudioFindExpression) })
}

function Get-PnSlotStateCommand {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Root,
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][string]$BatchId,
        [Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Items
    )
    $r = Assert-PnClaimRoot -Root $Root
    Assert-PnShellWord -Value $Name -What 'PipelineName'
    Assert-PnShellWord -Value $BatchId -What 'BatchId'
    $words = Get-PnClaimItemWords -Items $Items
    $t = @'
R=@@ROOT@@; C="$R/.pn-claim/@@NAME@@/@@BATCH@@";
if [ ! -d "$R" ]; then echo PN_NO_ROOT;
else i=0;
for x in @@ITEMS@@; do
i=$((i+1)); slot=${x%%|*}; rel=${x#*|};
if [ -d "$C/$slot" ]; then echo "SLOT|$i";
elif [ -d "$C/.committed/$slot" ]; then echo "TOMB|$i";
elif [ -d "$R/$rel" ]; then echo "ORIGIN|$i";
else echo "NONE|$i"; fi;
done;
echo PN_OK;
fi
'@
    return (ConvertTo-PnOneLineScript -Template $t -Values @{
        ROOT = (ConvertTo-PnShellQuote -Value $r); NAME = $Name; BATCH = $BatchId; ITEMS = $words })
}

function Get-PnCommitCommand {
    <#
        Spec 5.7. The commit rename and a reaper's release rename compete for the SAME
        source path, so exactly one wins (I4). rm only ever runs under .committed/, which
        no release touches, so a release can never hand out a half-deleted album.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Root,
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][string]$BatchId,
        [Parameter(Mandatory)][AllowEmptyCollection()][string[]]$Slots
    )
    $r = Assert-PnClaimRoot -Root $Root
    Assert-PnShellWord -Value $Name -What 'PipelineName'
    Assert-PnShellWord -Value $BatchId -What 'BatchId'
    $words = Get-PnClaimSlotWords -Slots $Slots
    $t = @'
R=@@ROOT@@; C="$R/.pn-claim/@@NAME@@/@@BATCH@@";
if [ ! -d "$R" ]; then echo PN_NO_ROOT;
else
mkdir -p "$C/.committed" 2>/dev/null; touch -c "$C"; i=0;
for slot in @@SLOTS@@; do
i=$((i+1));
if mv -T -- "$C/$slot" "$C/.committed/$slot" 2>/dev/null; then
rm -f -- "$C/$slot.rel"; find "$C/.committed/$slot" -mindepth 1 -delete 2>/dev/null;
if [ -z "$(ls -A "$C/.committed/$slot" 2>/dev/null)" ]; then echo "COMMITTED|$i"; else echo "COMMITTED_LEFT|$i"; fi;
elif [ -d "$C/.committed/$slot" ]; then echo "ALREADY|$i";
elif [ -d "$C/$slot" ]; then echo "FAILED|$i";
else echo "CEDED|$i"; fi;
done;
echo PN_OK;
fi
'@
    return (ConvertTo-PnOneLineScript -Template $t -Values @{
        ROOT = (ConvertTo-PnShellQuote -Value $r); NAME = $Name; BATCH = $BatchId; SLOTS = $words })
}
