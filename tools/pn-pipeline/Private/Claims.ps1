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

function Get-PnHostName {
    # The machine's name, which the claim token is derived from. A function of its own so a test
    # can stand in for a second machine.
    return [string]$env:COMPUTERNAME
}

function Get-PnPipelineIdentity {
    <#
        This pipeline's name AND token. Two boxes left with one name carry different tokens, so
        each refuses the other's claim directory instead of releasing its live claims (spec 5.2).

        THE TOKEN IS DERIVED FROM THE HOSTNAME, NEVER STORED (2026-09-14). It was a random GUID
        kept in StateDir\pipeline-token, and the operator deletes StateDir at redeploys: a single
        production box then came back with a new token and was refused by its OWN old marker for
        good -- no pipeline reaps or expires its own name, and a single box has no other to. A
        derived token is the same after any redeploy, restart or wiped StateDir, and still differs
        between two machines. Accepted blind spot: two machines sharing a hostname AND a
        PipelineName read as one (a duplicate hostname is exposed elsewhere, e.g. on the Tailnet).
        Any pipeline-token file an older build left behind is ignored.

        Hex only, so it is safe to compose into shell commands, as the owner marker and the
        .pn-ship+ temporaries do.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    $name = [string]$Config['PipelineName']
    if ([string]::IsNullOrWhiteSpace($name)) { $name = [string]$env:COMPUTERNAME }
    $problem = Get-PnPipelineNameProblem -Name $name
    if ($problem) { throw $problem }

    # Upper-cased: Windows reports one machine's name in either case.
    $machine = ([string](Get-PnHostName)).Trim().ToUpperInvariant()
    if ([string]::IsNullOrWhiteSpace($machine)) {
        throw 'The computer name is empty, so this pipeline has no identity to claim with.'
    }
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try { $digest = $sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes("pn-pipeline-token:$machine")) }
    finally { $sha.Dispose() }
    $token = (-join @($digest | ForEach-Object { $_.ToString('x2') })).Substring(0, 32)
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

# --- commands: release family --------------------------------------------------------

function Get-PnReleaseSlotScript {
    <#
        The one release loop, shared by explicit release, reap, own-reconcile and cleanup.
        Expects shell variables: R (root), s (slot dir), sn (slot name), key (verdict key),
        tag (<pipeline>+<batch>).

        A .rel that is absent, absolute or climbs out with '..' cannot name where the album
        came from, so the slot goes to .pn-failed -- still bounded by retention -- rather
        than to a guessed path (spec 5.8 NOREL).
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][int]$Cap)
    if ($Cap -lt 1) { $Cap = 1 }
    $t = @'
rel=; if [ -f "$s.rel" ]; then rel=$(cat "$s.rel"); fi;
case "/$rel/" in */../*) rel=;; esac;
case "$rel" in /*) rel=;; esac;
if [ ! -d "$s" ]; then echo "GONE|$key";
elif [ -z "$rel" ]; then
today=$(date +%F); mkdir -p "$R/.pn-failed/$today"; f="$R/.pn-failed/$today/$tag+$sn";
if mv -T -- "$s" "$f" 2>/dev/null; then mv -f -- "$s.rel" "$f.rel" 2>/dev/null; echo "NOREL|$key|$today/$tag+$sn";
elif [ -d "$s" ]; then echo "STUCK|$key"; else echo "GONE|$key"; fi;
else
t="$R/$rel"; mkdir -p "$(dirname "$t")"; n=1; res=;
while [ $n -le @@CAP@@ ]; do
if [ $n -eq 1 ]; then c="$t"; sfx=; else c="$t ($n)"; sfx=" ($n)"; fi;
if mv -T -- "$s" "$c" 2>/dev/null; then rm -f -- "$s.rel"; res="RELEASED|$key|$sfx"; break; fi;
if [ ! -d "$s" ]; then res="GONE|$key"; break; fi;
n=$((n+1));
done;
if [ -z "$res" ]; then res="STUCK|$key"; fi;
echo "$res";
fi;
'@
    # Flattened HERE: ConvertTo-PnOneLineScript inserts values verbatim, so a fragment
    # inserted into another template must already be one line.
    return (ConvertTo-PnOneLineScript -Template $t -Values @{ CAP = [string]$Cap })
}

function Get-PnReleaseCommand {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Root,
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][string]$BatchId,
        [Parameter(Mandatory)][AllowEmptyCollection()][string[]]$Slots,
        [Parameter(Mandatory)][int]$Cap
    )
    $r = Assert-PnClaimRoot -Root $Root
    Assert-PnShellWord -Value $Name -What 'PipelineName'
    Assert-PnShellWord -Value $BatchId -What 'BatchId'
    $t = @'
R=@@ROOT@@; C="$R/.pn-claim/@@NAME@@/@@BATCH@@"; tag='@@NAME@@+@@BATCH@@';
if [ ! -d "$R" ]; then echo PN_NO_ROOT;
elif [ -d "$R/.pn-claim" ] && [ "$(stat -c %d "$R")" != "$(stat -c %d "$R/.pn-claim")" ]; then echo PN_XDEV;
else i=0;
for sn in @@SLOTS@@; do
i=$((i+1)); key=$i; s="$C/$sn";
@@RELEASE@@
done;
touch -c "$C" 2>/dev/null;
echo PN_OK;
fi
'@
    return (ConvertTo-PnOneLineScript -Template $t -Values @{
        ROOT = (ConvertTo-PnShellQuote -Value $r); NAME = $Name; BATCH = $BatchId
        SLOTS = (Get-PnClaimSlotWords -Slots $Slots); RELEASE = (Get-PnReleaseSlotScript -Cap $Cap) })
}

function Get-PnFailCommand {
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
    $t = @'
R=@@ROOT@@; C="$R/.pn-claim/@@NAME@@/@@BATCH@@"; tag='@@NAME@@+@@BATCH@@';
if [ ! -d "$R" ]; then echo PN_NO_ROOT;
else today=$(date +%F); mkdir -p "$R/.pn-failed/$today"; i=0;
for sn in @@SLOTS@@; do
i=$((i+1)); s="$C/$sn"; f="$R/.pn-failed/$today/$tag+$sn";
if mv -T -- "$s" "$f" 2>/dev/null; then mv -f -- "$s.rel" "$f.rel" 2>/dev/null; echo "MOVED|$i|$today/$tag+$sn";
elif [ -d "$s" ]; then echo "FAILED|$i"; else echo "GONE|$i"; fi;
done;
touch -c "$C" 2>/dev/null;
echo PN_OK;
fi
'@
    return (ConvertTo-PnOneLineScript -Template $t -Values @{
        ROOT = (ConvertTo-PnShellQuote -Value $r); NAME = $Name; BATCH = $BatchId
        SLOTS = (Get-PnClaimSlotWords -Slots $Slots) })
}

function Get-PnReapCommand {
    <#
        Spec 5.9. Staleness is re-checked INSIDE the command, immediately before the
        renames: the listing that nominated this batch may be seconds old. Committed content
        is deleted; TOMBSTONES ARE KEPT, because they are what tells a returning owner
        ALREADY rather than CEDED. The batch directory itself only goes once it has been
        idle for ExpireMinutes with nothing left in it.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Root,
        [Parameter(Mandatory)][string]$Other,
        [Parameter(Mandatory)][string]$BatchId,
        [Parameter(Mandatory)][int]$Minutes,
        [Parameter(Mandatory)][int]$ExpireMinutes,
        [Parameter(Mandatory)][int]$Cap,
        [switch]$Force
    )
    $r = Assert-PnClaimRoot -Root $Root
    Assert-PnShellWord -Value $Other -What 'PipelineName'
    Assert-PnShellWord -Value $BatchId -What 'BatchId'
    $fresh = 'false'
    if (-not $Force) { $fresh = '[ -z "$(find "$C" -maxdepth 0 -mmin +' + [int]$Minutes + ' 2>/dev/null)" ]' }
    $t = @'
R=@@ROOT@@; C="$R/.pn-claim/@@OTHER@@/@@BATCH@@"; tag='@@OTHER@@+@@BATCH@@';
if [ ! -d "$R" ]; then echo PN_NO_ROOT;
elif [ ! -d "$C" ]; then echo PN_GONE;
elif [ "$(stat -c %d "$R")" != "$(stat -c %d "$R/.pn-claim")" ]; then echo PN_XDEV;
elif @@FRESH@@; then echo PN_FRESH;
else
for s in "$C"/a[0-9]*; do
[ -d "$s" ] || continue; sn=$(basename "$s"); key=$sn;
@@RELEASE@@
done;
f=0;
if [ -d "$C/.committed" ]; then
f=$(du -sb "$C/.committed" 2>/dev/null | cut -f1);
for k in "$C"/.committed/a[0-9]*; do if [ -d "$k" ]; then find "$k" -mindepth 1 -delete 2>/dev/null; fi; done;
fi;
echo "FREED|$f";
if [ -n "$(find "$C" -maxdepth 0 -mmin +@@EXPIRE@@ 2>/dev/null)" ] && [ -z "$(find "$C" -mindepth 1 -maxdepth 1 -type d -name 'a[0-9]*' -print -quit)" ] && [ -z "$(find "$C/.committed" -mindepth 2 -print -quit 2>/dev/null)" ]; then
for k in "$C"/.committed/a[0-9]*; do rmdir "$k" 2>/dev/null; done;
rmdir "$C/.committed" 2>/dev/null;
if rmdir "$C" 2>/dev/null; then echo EXPIRED; fi;
fi;
echo PN_OK;
fi
'@
    return (ConvertTo-PnOneLineScript -Template $t -Values @{
        ROOT = (ConvertTo-PnShellQuote -Value $r); OTHER = $Other; BATCH = $BatchId
        FRESH = $fresh; EXPIRE = [string][int]$ExpireMinutes; RELEASE = (Get-PnReleaseSlotScript -Cap $Cap) })
}

function Get-PnReconcileCommand {
    <#
        This pipeline's OWN leftovers, run only by Assemble -- which only runs with no active
        batch, so every claim found here is orphaned by definition (spec 5.8). Refuses a
        directory whose owner marker is someone else's.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Root,
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][string]$Token,
        [Parameter(Mandatory)][int]$Cap
    )
    $r = Assert-PnClaimRoot -Root $Root
    Assert-PnShellWord -Value $Name -What 'PipelineName'
    Assert-PnShellWord -Value $Token -What 'token'
    $t = @'
R=@@ROOT@@; B="$R/.pn-claim/@@NAME@@";
if [ ! -d "$R" ]; then echo PN_NO_ROOT;
elif [ ! -d "$B" ]; then echo PN_OK;
elif [ ! -d "$B/.owner-@@TOKEN@@" ] && [ -n "$(ls -A "$B" 2>/dev/null | grep '^\.owner-')" ]; then echo "PN_OWNER|$(ls -A "$B" 2>/dev/null | grep '^\.owner-' | head -n 1)";
elif [ "$(stat -c %d "$R")" != "$(stat -c %d "$R/.pn-claim")" ]; then echo PN_XDEV;
else
for C in "$B"/*/; do
C=${C%/}; [ -d "$C" ] || continue; bn=$(basename "$C"); tag="@@NAME@@+$bn"; echo "BATCH|$bn";
for s in "$C"/a[0-9]*; do
[ -d "$s" ] || continue; sn=$(basename "$s"); key="$bn/$sn";
@@RELEASE@@
done;
if [ -d "$C/.committed" ]; then
for k in "$C"/.committed/a[0-9]*; do if [ -d "$k" ]; then find "$k" -mindepth 1 -delete 2>/dev/null; if ! rmdir "$k" 2>/dev/null; then echo "LEFT|$bn/$(basename "$k")"; fi; fi; done;
rmdir "$C/.committed" 2>/dev/null;
fi;
rmdir "$C" 2>/dev/null;
done;
echo PN_OK;
fi
'@
    return (ConvertTo-PnOneLineScript -Template $t -Values @{
        ROOT = (ConvertTo-PnShellQuote -Value $r); NAME = $Name; TOKEN = $Token
        RELEASE = (Get-PnReleaseSlotScript -Cap $Cap) })
}

function Get-PnClaimListCommand {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Root)
    $r = Assert-PnClaimRoot -Root $Root
    $t = @'
R=@@ROOT@@;
if [ ! -d "$R" ]; then echo PN_NO_ROOT;
else echo "PN_NOW $(date +%s)";
for b in "$R"/.pn-claim/*/; do
[ -d "$b" ] || continue; b=${b%/}; pn=$(basename "$b"); nb=0;
for c in "$b"/*/; do
[ -d "$c" ] || continue; c=${c%/}; nb=$((nb+1));
s=$(find "$c" -mindepth 1 -maxdepth 1 -type d -name 'a[0-9]*' | wc -l);
k=$(find "$c/.committed" -mindepth 2 -print -quit 2>/dev/null | wc -l);
echo "C|$pn|$(basename "$c")|$s|$k|$(stat -c %Y "$c")";
done;
echo "O|$pn|$nb|$(stat -c %Y "$b")";
done;
for f in "$R"/.pn-failed/*/; do
[ -d "$f" ] || continue; f=${f%/};
echo "X|$(basename "$f")|$(find "$f" -mindepth 1 -maxdepth 1 -type d | wc -l)";
done;
echo PN_OK;
fi
'@
    return (ConvertTo-PnOneLineScript -Template $t -Values @{ ROOT = (ConvertTo-PnShellQuote -Value $r) })
}

function ConvertFrom-PnClaimListing {
    [CmdletBinding()]
    param([Parameter(Mandatory)][AllowEmptyString()][string]$Output)
    $now     = [long]0
    $batches = New-Object System.Collections.ArrayList
    $owners  = New-Object System.Collections.ArrayList
    $failed  = New-Object System.Collections.ArrayList
    foreach ($line in @($Output -split "`r?`n")) {
        if ($line -match '^PN_NOW\s+(\d+)\s*$') { $now = [long]$Matches[1]; continue }
        $p = $line.Split('|')
        if ($p[0] -ceq 'C' -and $p.Count -eq 6) {
            $s = 0; $k = 0; $m = [long]0
            if ([int]::TryParse($p[3].Trim(), [ref]$s) -and [int]::TryParse($p[4].Trim(), [ref]$k) -and
                [long]::TryParse($p[5].Trim(), [ref]$m)) {
                [void]$batches.Add([PSCustomObject]@{
                    Pipeline = $p[1]; Batch = $p[2]; Slots = $s; Committed = ($k -gt 0); Mtime = $m })
            }
        }
        elseif ($p[0] -ceq 'O' -and $p.Count -eq 4) {
            $n = 0; $m = [long]0
            if ([int]::TryParse($p[2].Trim(), [ref]$n) -and [long]::TryParse($p[3].Trim(), [ref]$m)) {
                [void]$owners.Add([PSCustomObject]@{ Pipeline = $p[1]; Batches = $n; Mtime = $m })
            }
        }
        elseif ($p[0] -ceq 'X' -and $p.Count -eq 3) {
            $n = 0
            if ([int]::TryParse($p[2].Trim(), [ref]$n)) {
                [void]$failed.Add([PSCustomObject]@{ Date = $p[1]; Count = $n })
            }
        }
    }
    $sent   = (Get-PnClaimSentinel -Output $Output).Name
    $status = 'error'
    if ($sent -eq 'PN_OK') { $status = 'ok' }
    elseif ($sent -eq 'PN_NO_ROOT') { $status = 'no-root' }
    return [PSCustomObject]@{
        Status = $status; Now = $now; Batches = @($batches); Owners = @($owners); Failed = @($failed) }
}

function Get-PnTouchCommand {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Root,
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][string]$BatchId
    )
    $r = Assert-PnClaimRoot -Root $Root
    Assert-PnShellWord -Value $Name -What 'PipelineName'
    Assert-PnShellWord -Value $BatchId -What 'BatchId'
    $t = @'
R=@@ROOT@@; C="$R/.pn-claim/@@NAME@@/@@BATCH@@";
if [ -d "$C" ]; then touch -c "$C" && echo PN_TOUCHED; fi;
echo PN_OK
'@
    return (ConvertTo-PnOneLineScript -Template $t -Values @{
        ROOT = (ConvertTo-PnShellQuote -Value $r); NAME = $Name; BATCH = $BatchId })
}

function Get-PnClaimCleanupCommand {
    <#
        End of a successful Pull (spec 5.6). Done = slots the manifest records as committed,
        whose tombstones may now go. Keep = slots still pending. Any OTHER slot in this
        batch directory is one the manifest never recorded -- a claim whose verdict was
        lost -- and is released rather than left hidden.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Root,
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][string]$BatchId,
        [Parameter(Mandatory)][AllowEmptyCollection()][string[]]$Done,
        [Parameter(Mandatory)][AllowEmptyCollection()][string[]]$Keep,
        [Parameter(Mandatory)][int]$Cap
    )
    $r = Assert-PnClaimRoot -Root $Root
    Assert-PnShellWord -Value $Name -What 'PipelineName'
    Assert-PnShellWord -Value $BatchId -What 'BatchId'
    foreach ($k in @($Keep)) { Assert-PnShellWord -Value $k -What 'slot' }
    $t = @'
R=@@ROOT@@; C="$R/.pn-claim/@@NAME@@/@@BATCH@@"; tag='@@NAME@@+@@BATCH@@';
if [ ! -d "$R" ]; then echo PN_NO_ROOT;
elif [ ! -d "$C" ]; then echo PN_OK;
else
for sn in @@DONE@@; do
[ -n "$sn" ] || continue; k="$C/.committed/$sn";
if [ -d "$k" ]; then find "$k" -mindepth 1 -delete 2>/dev/null; if rmdir "$k" 2>/dev/null; then echo "CLEARED|$sn"; else echo "LEFT|$sn"; fi; fi;
done;
for s in "$C"/a[0-9]*; do
[ -d "$s" ] || continue; sn=$(basename "$s");
case " @@KEEP@@ " in *" $sn "*) continue;; esac;
key=$sn;
@@RELEASE@@
done;
rmdir "$C/.committed" 2>/dev/null;
if rmdir "$C" 2>/dev/null; then echo REMOVED; fi;
echo PN_OK;
fi
'@
    return (ConvertTo-PnOneLineScript -Template $t -Values @{
        ROOT = (ConvertTo-PnShellQuote -Value $r); NAME = $Name; BATCH = $BatchId
        DONE = (Get-PnClaimSlotWords -Slots $Done -AllowEmpty); KEEP = (@($Keep) -join ' ')
        RELEASE = (Get-PnReleaseSlotScript -Cap $Cap) })
}

function Get-PnExpireFailedCommand {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Root,
        [Parameter(Mandatory)][int]$Days
    )
    $r = Assert-PnClaimRoot -Root $Root
    if ($Days -lt 1) { throw 'Get-PnExpireFailedCommand needs Days >= 1; 0 means keep for ever and must not reach here.' }
    $t = @'
R=@@ROOT@@; F="$R/.pn-failed";
if [ ! -d "$R" ]; then echo PN_NO_ROOT;
else cut=$(date -d "-@@DAYS@@ days" +%Y%m%d);
for d in "$F"/*/; do
[ -d "$d" ] || continue; d=${d%/}; dn=$(basename "$d");
case "$dn" in [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]) ;; *) continue;; esac;
if [ "$(echo "$dn" | tr -d -)" -lt "$cut" ]; then
for rf in "$d"/*.rel; do if [ -f "$rf" ]; then printf 'REL|%s|%s\n' "$dn" "$(cat "$rf")"; fi; done;
n=$(find "$d" -mindepth 1 -maxdepth 1 -type d | wc -l); b=$(du -sb "$d" 2>/dev/null | cut -f1);
if rm -rf -- "$d"; then echo "EXPIRED|$dn|$n|$b"; fi;
fi;
done;
echo PN_OK;
fi
'@
    return (ConvertTo-PnOneLineScript -Template $t -Values @{
        ROOT = (ConvertTo-PnShellQuote -Value $r); DAYS = [string]$Days })
}

function Get-PnExpireOwnerCommand {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Root,
        [Parameter(Mandatory)][string]$Other,
        [Parameter(Mandatory)][int]$Minutes,
        [switch]$Force
    )
    $r = Assert-PnClaimRoot -Root $Root
    Assert-PnShellWord -Value $Other -What 'PipelineName'
    $stale = 'true'
    if (-not $Force) { $stale = '[ -n "$(find "$B" -maxdepth 0 -mmin +' + [int]$Minutes + ' 2>/dev/null)" ]' }
    $t = @'
R=@@ROOT@@; B="$R/.pn-claim/@@OTHER@@";
if [ ! -d "$R" ]; then echo PN_NO_ROOT;
else
if [ -d "$B" ] && [ -z "$(ls "$B" 2>/dev/null)" ] && @@STALE@@; then
for o in "$B"/.owner-*; do rmdir "$o" 2>/dev/null; done;
if rmdir "$B" 2>/dev/null; then echo OWNER_EXPIRED; fi;
fi;
echo PN_OK;
fi
'@
    return (ConvertTo-PnOneLineScript -Template $t -Values @{
        ROOT = (ConvertTo-PnShellQuote -Value $r); OTHER = $Other; STALE = $stale })
}
