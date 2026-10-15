function Get-PnEnabledPath {
    param([Parameter(Mandatory)][hashtable]$Config)
    return ([System.IO.Path]::Combine($Config.StateDir, 'enabled'))
}

function Get-PnEnabled {
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    return (Test-Path -LiteralPath (Get-PnEnabledPath -Config $Config))
}

function Set-PnEnabled {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][bool]$Enabled
    )
    $path = Get-PnEnabledPath -Config $Config
    if ($Enabled) {
        if (-not (Test-Path -LiteralPath $Config.StateDir)) {
            New-Item -ItemType Directory -Path $Config.StateDir -Force | Out-Null
        }
        Set-Content -LiteralPath $path -Value (Get-Date).ToString('o') -Encoding UTF8
    }
    else {
        if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Force }   # safety-allow: state file
    }
}

function Get-PnAttemptPath {
    <#
        $Kind is a NAMESPACE, and it is load-bearing.

        Two different questions are counted here. 'attempt' counts album retries, and
        Test-PnAnyAttemptRecorded below gates a whole expensive filter on whether any of
        them exist -- one directory listing standing in for an MD5 and a Test-Path per
        album across the entire source, on every poll. 'fault' counts unhandled throws per
        phase, for the watcher's backstop.

        Fault counters were first written through this same function, so they landed as
        `attempts-fault_<batch>_<phase>-<hash>.psd1` and matched the `attempts-*.psd1`
        glob. One fault anywhere then told Assemble that album retry records existed, and
        it ran thousands of hashes per poll to answer "no" every time. Correctness was
        never affected -- a fault key cannot match an album key -- which is precisely what
        made it invisible.
    #>
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Key,
        [ValidateSet('attempt','fault')][string]$Kind = 'attempt'
    )
    # Keys contain path separators; flatten them into a single safe file name. The hash
    # suffix keeps two different keys that flatten to the same characters (say
    # 'Artist A\Album' and 'Artist_A\Album') in separate counter files -- a collision
    # would let one album's retry cap silently quarantine another.
    $safe = $Key -replace '[\\/:*?"<>|]', '_'
    if ($safe.Length -gt 80) { $safe = $safe.Substring(0, 80) }

    $md5   = [System.Security.Cryptography.MD5]::Create()
    $bytes = $md5.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($Key))
    $md5.Dispose()
    $hash  = [System.BitConverter]::ToString($bytes).Replace('-', '').Substring(0, 8)

    # The hash is over the KEY alone, so the same key in both namespaces differs only by
    # the prefix -- which is what keeps them apart on disk and legible to a human reading
    # the state directory.
    $prefix = if ($Kind -eq 'fault') { 'faults' } else { 'attempts' }
    return ([System.IO.Path]::Combine($Config.StateDir, "$prefix-$safe-$hash.psd1"))
}

function Get-PnAttemptTable {
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Key,
        [ValidateSet('attempt','fault')][string]$Kind = 'attempt'
    )
    $path = Get-PnAttemptPath -Config $Config -Key $Key -Kind $Kind
    if (-not (Test-Path -LiteralPath $path)) { return @{} }
    try { return (Import-PowerShellDataFile -LiteralPath $path) } catch { return @{} }
}

function Save-PnAttemptTable {
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Key,
        [Parameter(Mandatory)][hashtable]$Table,
        [ValidateSet('attempt','fault')][string]$Kind = 'attempt'
    )
    if (-not (Test-Path -LiteralPath $Config.StateDir)) {
        New-Item -ItemType Directory -Path $Config.StateDir -Force | Out-Null
    }
    # Counts are integers; the reserved 'Release' field is a STRING, and writing it with
    # the [int] cast every value used to get would have stored 0 for every release --
    # making all of them look identical, which is the exact bug the field exists to fix.
    #
    # ESCAPED BY THE LANGUAGE'S OWN RULE, not by doubling the ASCII quote. The tokenizer
    # also closes a '...' string on U+2018..U+201B, so 'Al<U+2019>Tarba' ended early, the
    # file failed to parse, and the counter read back 0 on every quarantine -- measured
    # 2026-09-25 as two albums retried ~13 times each against a budget of 2.
    $lines = foreach ($k in $Table.Keys) {
        $v = $Table[$k]
        if ($v -is [string]) { "    $k = '$([System.Management.Automation.Language.CodeGeneration]::EscapeSingleQuotedStringContent($v))'" }
        else                 { "    $k = $([int]$v)" }
    }
    $body  = "@{`n" + ($lines -join "`n") + "`n}"

    # Atomic for the same reason manifest.json is. Get-PnAttemptTable reads this back
    # through Import-PowerShellDataFile inside a try/catch, so a torn one is not fatal --
    # it is worse than fatal in a quiet way: it parses as nothing, reports zero attempts,
    # and silently resets a retry budget that was counting up towards a quarantine.
    Write-PnFileAtomic -Path (Get-PnAttemptPath -Config $Config -Key $Key -Kind $Kind) -Content $body
}

function Resolve-PnAttemptTable {
    <#
        The counter table for this key, AS IT APPLIES TO THIS RELEASE.

        `Artist\Album` is not unique over time, so counts recorded against one release
        must not be read as another's. A table whose stored Release does not match comes
        back empty -- the new release starts at zero, and the old counts are simply
        overwritten the moment it records one of its own.

        With no -Release the table is returned as-is, which is what Ship (keyed on the
        batch id) and the fault counters (keyed on batch|phase) need: those keys are
        already unique and have no release to speak of.
    #>
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Key,
        [ValidateSet('attempt','fault')][string]$Kind = 'attempt',
        [string]$Release
    )
    $t = Get-PnAttemptTable -Config $Config -Key $Key -Kind $Kind
    if ([string]::IsNullOrEmpty($Release)) { return $t }

    # A table written before this field existed has no Release, so it matches nothing and
    # resets once on upgrade -- which clears exactly the stale counters this fixes.
    if ([string]$t['Release'] -ne $Release) { return @{ Release = $Release } }
    return $t
}

function Get-PnAttempt {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Key,
        [Parameter(Mandatory)][string]$Phase,
        [ValidateSet('attempt','fault')][string]$Kind = 'attempt',
        [string]$Release
    )
    $t = Resolve-PnAttemptTable -Config $Config -Key $Key -Kind $Kind -Release $Release
    if ($t.ContainsKey($Phase)) { return [int]$t[$Phase] }
    return 0
}

function Add-PnAttempt {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Key,
        [Parameter(Mandatory)][string]$Phase,
        [ValidateSet('attempt','fault')][string]$Kind = 'attempt',
        [string]$Release,
        # WHY it failed this time. Recorded so the NEXT failure can tell "it went wrong
        # again" from "it went wrong the SAME WAY again" -- see Test-PnAttemptReasonRepeated.
        [Parameter()][AllowEmptyString()][string]$Reason
    )
    $t = Resolve-PnAttemptTable -Config $Config -Key $Key -Kind $Kind -Release $Release
    $n = 0
    if ($t.ContainsKey($Phase)) { $n = [int]$t[$Phase] }
    $n++
    $t[$Phase] = $n
    if (-not [string]::IsNullOrEmpty($Release)) { $t['Release'] = $Release }
    # THE REASON IS RECORDED, and nothing is inferred here. Recognising a repeat is
    # Test-PnAttemptReasonRepeated's job and it takes both reasons as arguments; the
    # caller reads the previous one with Get-PnAttemptReason BEFORE calling this, which
    # is the only moment both exist. This used to set a module-script flag that
    # Test-PnAttemptReasonRepeated read with no arguments -- see that function's note.
    if ($PSBoundParameters.ContainsKey('Reason')) { $t['Reason'] = [string]$Reason }
    # The key itself, because the file name only carries a flattened, truncated copy of it.
    # Clear-PnPullAttempt finds an album's per-stack counters by this field.
    $t['Key'] = $Key
    Save-PnAttemptTable -Config $Config -Key $Key -Table $t -Kind $Kind
    return $n
}

function Get-PnPullAttemptKey {
    <#
        The counter key for an album's PULL attempts, PER STACK.

        One counter file holds one release fingerprint. Keyed on the path alone, two stacks
        holding different releases at one path reset each other's count on every failed
        attempt, so neither ever reached MaxTransientAttempts and the batch stayed transient
        for ever. A success on one stack also cleared the other's count.

        The bare RelPath where a path has only one copy to count: a single-source config
        ('default') and the retry source. Their counters, and the quarantine key built beside
        them, are exactly as before.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][AllowEmptyString()][string]$Source,
        [Parameter(Mandatory)][string]$RelPath
    )
    if ([string]::IsNullOrWhiteSpace($Source) -or $Source -eq 'default' -or $Source -eq $script:PnRetrySource) {
        return $RelPath
    }
    return "pull|$Source|$RelPath"
}

function Clear-PnPullAttempt {
    <#
        Every pull counter for one album path: the path-keyed one and each stack's.

        Found through the Key each counter records (Add-PnAttempt), not a list of stacks: a
        registry-driven config only learns its stacks from Seekr, and `retry -Album` must not
        need the network to clear a counter.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config, [Parameter(Mandatory)][string]$RelPath)
    Clear-PnAttempt -Config $Config -Key $RelPath
    if ([string]::IsNullOrWhiteSpace([string]$Config['StateDir']) -or -not (Test-Path -LiteralPath $Config.StateDir)) { return }
    # Get-PnAttemptPath flattens '|' to '_', so every per-stack pull counter starts 'attempts-pull_'.
    foreach ($f in @(Get-ChildItem -LiteralPath $Config.StateDir -Filter 'attempts-pull_*.psd1' -File -ErrorAction SilentlyContinue)) {
        $table = $null
        try { $table = Import-PowerShellDataFile -LiteralPath $f.FullName } catch { continue }
        $parts = @(([string]$table['Key']) -split '\|', 3)
        if ($parts.Count -eq 3 -and $parts[0] -eq 'pull' -and $parts[2] -ieq $RelPath) {
            Remove-Item -LiteralPath $f.FullName -Force   # safety-allow: state file
        }
    }
}

function Get-PnPullCoolOffLadder {
    <#
        PullCoolOffHours as numbers (spec D). Get-PnConfig validates the key; this falls back
        to the default for a hand-built config that has none, so no caller has to.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    $h = @(@($Config['PullCoolOffHours']) | Where-Object { $null -ne $_ } | ForEach-Object { [double]$_ } | Where-Object { $_ -gt 0 })
    if ($h.Count -eq 0) { $h = @([double]1, [double]6, [double]24) }
    return $h
}

function Set-PnPullGiveUp {
    <#
        A batch has given up on this album (MaxTransientAttempts failed pulls): record the
        give-up and when it may be selected again (spec D).

        The batch count is RESET to 0 so the next batch that selects it gets its full
        MaxTransientAttempts; GiveUps is what carries across batches. Give-up k within the
        ladder cools off ladder[k] hours; past the end, Exhausted is true (the caller moves
        the album to .pn-failed where it can) and the cool-off repeats the last step, which
        is what bounds an album that cannot be moved.

        Against THIS release, like every pull counter: Resolve-PnAttemptTable hands back an
        empty table for a different release at the same path, so it starts at give-up 1.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Key,
        [Parameter(Mandatory)][AllowEmptyString()][string]$Release,
        [datetime]$Now = (Get-Date)
    )
    $t = Resolve-PnAttemptTable -Config $Config -Key $Key -Release $Release
    $g = 0
    if ($t.ContainsKey('GiveUps')) { $g = [int]$t['GiveUps'] }
    $g++
    $ladder    = @(Get-PnPullCoolOffLadder -Config $Config)
    $exhausted = ($g -gt $ladder.Count)
    $hours     = $(if ($exhausted) { $ladder[$ladder.Count - 1] } else { $ladder[$g - 1] })
    $notBefore = $Now.ToUniversalTime().AddHours($hours)

    $t['GiveUps']   = $g
    $t['pull']      = 0
    $t['NotBefore'] = $notBefore.ToString('o')
    $t['Key']       = $Key
    if (-not [string]::IsNullOrEmpty($Release)) { $t['Release'] = $Release }
    Save-PnAttemptTable -Config $Config -Key $Key -Table $t
    return [PSCustomObject]@{ GiveUps = $g; Exhausted = $exhausted; Hours = [double]$hours; NotBeforeUtc = $notBefore }
}

# The counter-file reader's pieces, built ONCE per session (see ConvertFrom-PnAttemptText).
# From code points: this file has no BOM, so Windows PowerShell 5.1 reads it as ANSI and a
# literal curly quote here would arrive as three garbage characters.
$script:PnQuoteChars = [char[]]@([char]0x27, [char]0x2018, [char]0x2019, [char]0x201A, [char]0x201B)
$script:PnAttemptLineRx = & {
    $quotes = -join $script:PnQuoteChars
    $q = "[$quotes]"
    [regex]::new("^\s*(\w+)\s*=\s*(?:$q((?:[^$quotes]|$q$q)*)$q|(-?\d+))\s*$", [System.Text.RegularExpressions.RegexOptions]::Compiled)
}
$script:PnQuotePairRx = [regex]::new("([$(-join $script:PnQuoteChars)])\1", [System.Text.RegularExpressions.RegexOptions]::Compiled)

function ConvertFrom-PnAttemptText {
    <#
        A counter file read as TEXT, in the one shape Save-PnAttemptTable writes: '@{', then
        one `name = 'string'` or `name = <int>` per line, then '}'. $null for anything else
        -- a torn write, a hand edit, a value with a line break -- for which the caller
        falls back to the parser.

        WHY NOT Import-PowerShellDataFile. It runs the PowerShell parser, MEASURED 2026-09-30
        at ~2 ms per file (60 counters: 123 ms; 300: 604 ms), and the cool-off index reads
        every counter on every Assemble poll and every `status`. A plain function, no
        pipeline and precompiled regexes, because in 5.1 the per-call overhead of an
        advanced function and a pipeline cost more than the parse itself (a first text
        version with both still spent ~1 ms per file). MEASURED after, same box, whole index:
        60 cooling counters 29 ms, 300 counters 114 ms (was 123 and 604) -- and built once
        per selection now, not once per source.

        THE QUOTES. Save-PnAttemptTable escapes with EscapeSingleQuotedStringContent, which
        DOUBLES every character the tokenizer treats as a single quote: the ASCII one and
        U+2018..U+201B (2026-09-25, an album named Al<U+2019>Tarba). Undone here the same way.
    #>
    param([AllowNull()][string]$Text)
    if ([string]::IsNullOrEmpty($Text)) { return $null }
    $body = $Text.Trim([char[]]@([char]0xFEFF, ' ', "`t", "`r", "`n"))
    if ($body.Length -lt 3 -or -not $body.StartsWith('@{') -or -not $body.EndsWith('}')) { return $null }
    $t = @{}
    foreach ($line in $body.Substring(2, $body.Length - 3).Split("`n")) {
        if ($line.Trim().Length -eq 0) { continue }
        $m = $script:PnAttemptLineRx.Match($line.TrimEnd("`r"))
        if (-not $m.Success) { return $null }
        if ($m.Groups[3].Success) { $t[$m.Groups[1].Value] = [int]$m.Groups[3].Value; continue }
        $v = $m.Groups[2].Value
        if ($v.IndexOfAny($script:PnQuoteChars) -ge 0) { $v = $script:PnQuotePairRx.Replace($v, '$1') }
        $t[$m.Groups[1].Value] = $v
    }
    return $t
}

function Get-PnPullCoolOffIndex {
    <#
        Every album cooling off right now: "<Key>|<Release>" -> NotBefore (UTC). ONE read of
        the counter files per selection (spec F), replacing an MD5 and a Test-Path per album
        that ran whenever any counter existed -- MEASURED 2026-09-21 at 5,394 ms per poll
        over 3,000 albums with a single counter present. Its cost is per COUNTER FILE, not
        per album, and a healthy StateDir holds few.

        Only a FUTURE NotBefore counts. A counter from 2.50.x (an exhausted 'pull' count and
        no NotBefore) does not exclude its album any more: under the ladder, that album's
        next exhausted failure is simply give-up 1.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config, [datetime]$Now = (Get-Date))
    $idx = @{}
    $dir = [string]$Config['StateDir']
    if ([string]::IsNullOrWhiteSpace($dir) -or -not (Test-Path -LiteralPath $dir)) { return $idx }
    $nowUtc = $Now.ToUniversalTime()
    foreach ($f in @(Get-ChildItem -LiteralPath $dir -Filter 'attempts-*.psd1' -File -ErrorAction SilentlyContinue)) {
        $text = $null
        try { $text = [System.IO.File]::ReadAllText($f.FullName) } catch { continue }
        # Most counters are not cooling (a failure or two, no give-up yet): skip them unparsed.
        if ($text.IndexOf('NotBefore', [StringComparison]::Ordinal) -lt 0) { continue }
        $t = ConvertFrom-PnAttemptText -Text $text
        # The fast reader only knows one-line values. Save-PnAttemptTable does not escape a
        # line break, so a value holding one (a Reason, a Key) is valid data the fast reader
        # refuses -- and a skipped counter is an album that stops cooling off. The parser
        # pays for that rare file only; a torn one fails here too and is skipped.
        if ($null -eq $t) {
            try { $t = Import-PowerShellDataFile -LiteralPath $f.FullName } catch { $t = $null }
        }
        if ($null -eq $t -or -not $t.ContainsKey('NotBefore') -or -not $t.ContainsKey('Key')) { continue }
        # Inline, as ConvertFrom-PnManifestTime reads it: a function call per file is most of
        # the cost in 5.1.
        $nb = [datetime]::MinValue
        if (-not [datetime]::TryParse([string]$t['NotBefore'], [Globalization.CultureInfo]::InvariantCulture,
                                      [Globalization.DateTimeStyles]::RoundtripKind, [ref]$nb)) { continue }
        $nb = $nb.ToUniversalTime()
        if ($nb -le $nowUtc) { continue }
        $idx["$([string]$t['Key'])|$([string]$t['Release'])"] = $nb
    }
    return $idx
}

function Test-PnPullCoolingOff {
    # One hashtable lookup; see Get-PnPullCoolOffIndex. @{} keys compare case-insensitively.
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][AllowEmptyCollection()][hashtable]$Index,
        [Parameter(Mandatory)][AllowEmptyString()][string]$Source,
        [Parameter(Mandatory)][string]$RelPath,
        [Parameter(Mandatory)][int]$TrackCount,
        [Parameter(Mandatory)][long]$Bytes
    )
    if ($Index.Count -eq 0) { return $false }
    $k = (Get-PnPullAttemptKey -Source $Source -RelPath $RelPath) + '|' + (Get-PnAlbumRelease -TrackCount $TrackCount -Bytes $Bytes)
    return $Index.ContainsKey($k)
}

function Get-PnPullCoolOffUntil {
    # The album's NotBefore (UTC) when it is cooling off, else $null. The lookup
    # Test-PnPullCoolingOff makes, for a caller that also needs WHEN it comes back.
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][AllowEmptyCollection()][hashtable]$Index,
        [Parameter(Mandatory)][AllowEmptyString()][string]$Source,
        [Parameter(Mandatory)][string]$RelPath,
        [Parameter(Mandatory)][int]$TrackCount,
        [Parameter(Mandatory)][long]$Bytes
    )
    if ($Index.Count -eq 0) { return $null }
    $k = (Get-PnPullAttemptKey -Source $Source -RelPath $RelPath) + '|' + (Get-PnAlbumRelease -TrackCount $TrackCount -Bytes $Bytes)
    if ($Index.ContainsKey($k)) { return $Index[$k] }
    return $null
}

function Clear-PnSourcePullAttempt {
    <#
        Every pull counter of ONE stack (spec G, `retry -Source`): after a known outage, the
        operator's way to make that stack's penalised albums selectable at once. Found by the
        Key each counter records, like Clear-PnPullAttempt; per-stack keys are
        'pull|<source>|<relpath>'.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config, [Parameter(Mandatory)][string]$Source)
    $n = 0
    $dir = [string]$Config['StateDir']
    if ([string]::IsNullOrWhiteSpace($dir) -or -not (Test-Path -LiteralPath $dir)) { return $n }
    foreach ($f in @(Get-ChildItem -LiteralPath $dir -Filter 'attempts-pull_*.psd1' -File -ErrorAction SilentlyContinue)) {
        $table = $null
        try { $table = Import-PowerShellDataFile -LiteralPath $f.FullName } catch { continue }
        $parts = @(([string]$table['Key']) -split '\|', 3)
        if ($parts.Count -eq 3 -and $parts[0] -eq 'pull' -and $parts[1] -ieq $Source) {
            [System.IO.File]::Delete($f.FullName)   # safety-allow: state file
            $n++
        }
    }
    return $n
}

function Clear-PnAttempt {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Key,
        [ValidateSet('attempt','fault')][string]$Kind = 'attempt'
    )
    $path = Get-PnAttemptPath -Config $Config -Key $Key -Kind $Kind
    if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Force }   # safety-allow: state file
}

function Get-PnAttemptReason {
    <#
        The reason stored against this counter by the LAST Add-PnAttempt -Reason, or ''.

        Read it BEFORE recording the new attempt -- that call overwrites it, and the
        instant before is the only moment both reasons exist.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Key,
        [ValidateSet('attempt','fault')][string]$Kind = 'attempt',
        [string]$Release
    )
    $t = Resolve-PnAttemptTable -Config $Config -Key $Key -Kind $Kind -Release $Release
    if ($null -eq $t -or -not $t.ContainsKey('Reason')) { return '' }
    return [string]$t['Reason']
}

function Test-PnAttemptReasonRepeated {
    <#
        Did this failure happen for the BYTE-IDENTICAL reason as the one before it?

        BOTH REASONS ARE ARGUMENTS, and that is the point. This used to take no parameters
        and return a module-script flag that Add-PnAttempt set as a side effect one line
        earlier. It was correct, and it decided whether an album is marked permanent and
        DESTROYED from state that was invisible at the call site: anyone inserting an
        Add-PnAttempt between the two lines would have silently changed a deleting
        decision, and no test would have failed. A comment warned about it, and a comment
        cannot fail. Now the caller reads the previous reason with Get-PnAttemptReason and
        passes both, so the decision is a pure function of its inputs.

        An EMPTY previous reason is never a repeat: no evidence is not evidence of
        sameness, and the first failure of an album has nothing to compare against.

        THE GENERAL FORM OF THE MAX_PATH RULE. Stage already refuses to retry an album
        whose mastered path is too long, because "the path length is the same every run"
        -- retrying could only fail identically. That reasoning is not specific to
        MAX_PATH: MEASURED from PlatinumNotesErrorLog.xml (2026-03-24 to 2026-08-27), 156
        MixedInKeyException "Unable to decode audio file" events over 154 files in 35
        album directories, plus 23 TagLib CorruptFileException, are all properties of the
        FILE and reproduce exactly. Every one of them cost two full Platinum Notes passes,
        twice ahead of new downloads, before the album was condemned and deleted.

        An identical reason is the cheapest available evidence that a failure is a
        property of the input rather than of the moment, and it needs nothing from PN.

        DELIBERATELY BYTE-IDENTICAL, not a fuzzy match. Every reason this pipeline writes
        embeds its figures ("expected 12 output(s), found 11"), so a genuinely different
        failure reads differently, and a transient one that happens to repeat its counts
        exactly is indistinguishable from a permanent one BY THE EVIDENCE AVAILABLE --
        which is the honest place to draw the line. The album still gets its first retry
        either way; what this removes is the second, provably-futile pass.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][AllowEmptyString()][string]$Previous,
        [Parameter(Mandatory)][AllowEmptyString()][string]$Current
    )
    if ([string]::IsNullOrEmpty($Previous)) { return $false }
    return ($Previous -ceq $Current)
}

function Invoke-PnStaleAttemptSweep {
    <#
        Deletes attempt and fault counters nothing can clear any more.

        THE BRACES. Every counter has an owner that clears it on success, and since 2.45.0
        the give-up paths clear theirs too -- but a counter whose album vanished between
        the two (a batch abandoned mid-pull, a source removed from the config, a crash
        between the stack move and the clear) has no owner left, and there was nothing in
        the pipeline that ever removed one. Nothing swept StateDir at all: Prune.ps1 is
        about the REMOTE CompletedPath shells, and the only recorded way to empty this
        directory was the operator deleting it at a redeploy, which also takes the
        pipeline token.

        WHY A LEFTOVER COSTS SOMETHING. Test-PnAnyAttemptRecorded is one directory listing
        standing in for a per-album MD5 and Test-Path over the whole source, and its answer
        is "no" only while this directory is empty of attempt records. MEASURED 2026-09-21
        over 3,000 albums: 2.28 ms per Assemble poll empty, 5,394 ms with a single file
        present.

        AGE, NOT ORPHANHOOD, and deliberately so. Deciding a counter is orphaned needs the
        source listing this sweep exists to make cheap. Age is answerable from the file
        alone, and a counter older than the window has by definition not been touched by a
        pull, a quarantine or a fault in that time -- so either its album is gone, or it is
        healthy and the counter is about to be rewritten anyway.

        The window is StackFailedRetentionDays, doubled: that key already says how long an
        unpullable album survives on the stack, so a counter outliving twice that is
        counting something that no longer exists. Minimum 7 days, so a misconfigured 0
        cannot sweep live counters.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter()][AllowNull()][Nullable[datetime]]$Now = $null
    )

    $result = [PSCustomObject]@{ Removed = 0; Kept = 0 }
    if ([string]::IsNullOrWhiteSpace([string]$Config['StateDir']))  { return $result }
    if (-not (Test-Path -LiteralPath $Config.StateDir))             { return $result }

    $days = [int]$Config['StackFailedRetentionDays']
    if ($days -lt 1) { $days = 7 }
    $window = [math]::Max($days * 2, 7)
    # AND PAST THE LONGEST COOL-OFF, plus a week for the album to be selected again and give
    # up once more. A give-up counter is written once and then sits untouched while its album
    # cools off; a PullCoolOffHours step longer than the window swept it mid-cool-off, so the
    # album came back early, its GiveUps were lost, and it never climbed to .pn-failed.
    $longest = [double](@(Get-PnPullCoolOffLadder -Config $Config) | Measure-Object -Maximum).Maximum
    $window  = [math]::Max($window, [int][math]::Ceiling($longest / 24) + 7)
    $cut    = $(if ($null -ne $Now) { $Now } else { Get-Date }).AddDays(-$window)

    foreach ($f in @(Get-ChildItem -LiteralPath $Config.StateDir -File -ErrorAction SilentlyContinue |
                     Where-Object { $_.Name -like 'attempts-*.psd1' -or $_.Name -like 'faults-*.psd1' })) {
        if ($f.LastWriteTime -ge $cut) { $result.Kept++; continue }
        try {
            # [IO.File]::Delete, not Remove-Item: Clear-PnPullAttempt's own Remove-Item line
            # is a mutation anchor, and `-Force` there is a substring of `-Force
            # -ErrorAction Stop` here, so the two collided and the older anchor stopped
            # being unique. Distinct calls keep both mutations addressable.
            [System.IO.File]::Delete($f.FullName)   # safety-allow: state file
            $result.Removed++
        }
        catch { $result.Kept++ }   # Best effort: a locked counter is swept next time.
    }
    return $result
}

function Test-PnAnyAttemptRecorded {
    <#
        Has ANYTHING ever failed enough to be counted? One directory listing answers for
        every album at once.

        Test-PnAttemptExceeded costs an MD5 and a Test-Path per album, and the inventory
        path applies it to the WHOLE source rather than to the handful of units a walk
        would have scanned -- 3,000 hashes and stats on every poll to answer "no" 3,000
        times. The state directory is empty on a healthy pipeline, which is the answer for
        all of them.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    if ([string]::IsNullOrWhiteSpace([string]$Config['StateDir']))  { return $false }
    if (-not (Test-Path -LiteralPath $Config.StateDir))             { return $false }
    return (@(Get-ChildItem -LiteralPath $Config.StateDir -Filter 'attempts-*.psd1' -File `
                            -ErrorAction SilentlyContinue).Count -gt 0)
}

function Test-PnAttemptExceeded {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$Key,
        [Parameter(Mandatory)][string]$Phase,
        [ValidateSet('attempt','fault')][string]$Kind = 'attempt',
        [string]$Release
    )
    return ((Get-PnAttempt -Config $Config -Key $Key -Phase $Phase -Kind $Kind -Release $Release) `
            -ge [int]$Config.MaxTransientAttempts)
}
