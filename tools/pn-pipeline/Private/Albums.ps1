function Get-PnAudioExtension {
    return @('.wav', '.mp3', '.m4a', '.flac', '.aiff', '.aif')
}

function Get-PnProspectiveOutputLength {
    <#
        How long the path of the MASTERED file will be, given the track that produces it.

        The output is the one that matters, not the input: Platinum Notes mirrors the
        input tree and writes `<name>_pn.<ext>`, three characters longer than it read. An
        album can therefore stage perfectly and still have outputs PN cannot create.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$OutputRoot,
        [Parameter(Mandatory)][string]$RelPath,
        [Parameter(Mandatory)][string]$FileName
    )
    $ext  = Get-PnNameExtension -Name $FileName
    $base = if ($ext) { $FileName.Substring(0, $FileName.Length - $ext.Length) } else { $FileName }
    return ([System.IO.Path]::Combine($OutputRoot, $RelPath, "${base}_pn$ext")).Length
}

function Get-PnOverlongTrack {
    <#
        The tracks Platinum Notes would silently skip, because their mastered path reaches
        MAX_PATH.

        MEASURED from PlatinumNotesErrorLog.xml (2026-03-24 to 2026-08-27): 898
        FileNotFoundException events out of AnalysisStep.AddFilePropertiesToState, over
        882 distinct paths. 882 of 882 were >= 260 characters and the SHORTEST WAS EXACTLY
        260. 130 albums affected. PN 10.5.395.0 is a .NET Framework app with no long-path
        support, so FileInfo.get_Length() throws and the track is dropped -- without PN
        raising anything against the album.

        All the pipeline ever saw was the consequence: Collect counting fewer outputs than
        tracks. "expected 8 output(s), found 4" is true, names none of the cause, and a
        retry reproduces it exactly.

        >= rather than >, because 260 is where it was measured to break, not where it was
        measured to still work.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$OutputRoot,
        [Parameter(Mandatory)][string]$RelPath,
        [Parameter(Mandatory)][AllowEmptyCollection()][string[]]$FileName,
        [int]$Limit = 260
    )
    $out = New-Object System.Collections.ArrayList
    if ($Limit -le 0) { return @() }
    foreach ($f in $FileName) {
        $n = Get-PnProspectiveOutputLength -OutputRoot $OutputRoot -RelPath $RelPath -FileName $f
        if ($n -ge $Limit) { [void]$out.Add([PSCustomObject]@{ Name = $f; Length = $n }) }
    }
    return @($out)
}

function Get-PnShortAlbumReason {
    <#
        "expected N output(s), found M", plus the input tracks that produced no output.

        The count alone never said WHICH file was at fault. MEASURED on the 2026-09-28
        live drive: three albums were condemned over one bad track each, and the reason
        that survived them named none of the three. Pairing is by name: Platinum Notes
        writes `<base>_pn.<ext>` for the input `<base>.<ext>`. The extension is ignored,
        so a format change on the way through still pairs.

        DETERMINISTIC ON PURPOSE. Test-PnAttemptReasonRepeated compares reasons byte for
        byte, so the names are sorted ordinally and capped at a fixed count. Naming them
        makes that check sharper, not looser: the same track failing twice still reads
        identically, while a different track failing now reads differently.

        When the input half is gone or every track pairs, the count stands alone.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][int]$Expected,
        [Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Outputs,
        [Parameter(Mandatory)][string]$InputDir,
        [int]$MaxNames = 5
    )
    $why = "expected $Expected output(s), found $(@($Outputs).Count)"
    if (-not (Test-Path -LiteralPath $InputDir)) { return $why }

    $made = @{}
    foreach ($o in @($Outputs)) {
        $name = [string]$o.Name
        $ext  = Get-PnNameExtension -Name $name
        $base = if ($ext) { $name.Substring(0, $name.Length - $ext.Length) } else { $name }
        if ($base.EndsWith('_pn', [System.StringComparison]::OrdinalIgnoreCase)) {
            $made[$base.Substring(0, $base.Length - 3).ToLowerInvariant()] = $true
        }
    }

    $missing = New-Object System.Collections.Generic.List[string]
    foreach ($f in @((Get-PnAlbumContent -Path $InputDir).AudioFiles)) {
        $name = [string]$f.Name
        $ext  = Get-PnNameExtension -Name $name
        $base = if ($ext) { $name.Substring(0, $name.Length - $ext.Length) } else { $name }
        if (-not $made.ContainsKey($base.ToLowerInvariant())) { $missing.Add($name) }
    }
    if ($missing.Count -eq 0) { return $why }

    $sorted = $missing.ToArray()
    [Array]::Sort($sorted, [System.StringComparer]::Ordinal)
    $shown = @($sorted | Select-Object -First $MaxNames | ForEach-Object { "'$_'" })
    $more  = if ($sorted.Count -gt $MaxNames) { " and $($sorted.Count - $MaxNames) more" } else { '' }
    return "$why; no output for $($shown -join ', ')$more"
}

function Get-PnAlbumRelease {
    <#
        Which RELEASE is sitting at an `Artist\Album` path right now.

        That path is not a unique key -- Soularr can file two different releases under one
        name -- and the retry counters were keyed on it alone. So the counter release A
        filled up was read as release B's, and B inherited a budget it never spent. The
        sharp end is Assemble, not the retry: an exhausted PULL counter excludes an album
        from every future batch, so a counter left behind by a release that is long gone
        made the pipeline silently ignore a different album for ever.

        Track count and total bytes, because they are what Assemble already measures for
        every candidate -- no extra listing, no hashing of audio. Two releases that agree
        on both are the same release for every purpose this counter serves.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][int]$TrackCount,
        [Parameter(Mandatory)][long]$Bytes
    )
    return ('t{0}b{1}' -f $TrackCount, $Bytes)
}

function Get-PnNameExtension {
    <#
        The extension of a BARE FILENAME, lowercased, or '' if it has none.

        Hand-rolled rather than [System.IO.Path]::GetExtension because these names come
        off a Linux server: that method throws ArgumentException on characters that are
        illegal in a Windows path but perfectly legal in a POSIX filename. Same family of
        trap as the one in the WinSCP ExecuteCommand notes.

        A leading dot is a dotfile, not an extension -- '.nfo' as a whole filename has no
        extension, hence `-lt 1` rather than `-lt 0`.
    #>
    param([string]$Name)
    if ([string]::IsNullOrEmpty($Name)) { return '' }
    $i = $Name.LastIndexOf('.')
    if ($i -lt 1) { return '' }
    return $Name.Substring($i).ToLowerInvariant()
}

function Get-PnShipTempLeaf {
    <#
        The hidden sibling an album is uploaded into before it is renamed into place (claims
        spec 6.1): `.pn-ship+<PipelineName>+<token8>+<BatchId>+<slot>`. '+' separates the
        fields because a pipeline name may contain '-' and may not contain '+', so one
        pipeline's cleanup pattern can never match another's.

        THE TOKEN (its first 8 hex) is what a name cannot give. Two boxes given one
        PipelineName by mistake are refused by the claims -- but the one that loses keeps
        running Assemble, and a sweep bounded by name alone would delete the OTHER box's
        uploads while it was still shipping them. Whichever box won the owner marker.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$PipelineName,
        [Parameter(Mandatory)][string]$Token,
        [Parameter(Mandatory)][string]$BatchId,
        [Parameter(Mandatory)][object]$Album,
        [Parameter(Mandatory)][int]$Index
    )
    if ($Token -cnotmatch '^[0-9a-f]{8}') { throw "Token '$Token' is not a pipeline token." }
    $slot = ''
    if ($Album.PSObject.Properties['ClaimSlot']) { $slot = [string]$Album.ClaimSlot }
    if ([string]::IsNullOrWhiteSpace($slot)) { $slot = ('i{0:D4}' -f $Index) }
    return ".pn-ship+$PipelineName+$($Token.Substring(0, 8))+$BatchId+$slot"
}

function Get-PnShipSweepCommand {
    <#
        Removes this pipeline's ship temporaries from the destination (claims spec 6.3).
        -prune is correct here: this find has no -delete, so it is not under -depth. The
        name is bounded by '+' on BOTH sides, so 'box' never matches 'box-2' or 'boxer'.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Root,
        [Parameter(Mandatory)][string]$PipelineName,
        [Parameter(Mandatory)][string]$Token
    )
    if ($PipelineName -cnotmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$') { throw "PipelineName '$PipelineName' is not safe for the ship sweep." }
    # Name AND token: see Get-PnShipTempLeaf for why a name alone is not this box.
    if ($Token -cnotmatch '^[0-9a-f]{8}') { throw "Token '$Token' is not a pipeline token." }
    $tok = $Token.Substring(0, 8)
    $r = "'" + ($Root.TrimEnd('/') -replace "'", "'\''") + "'"
    return ("if [ -d $r ]; then find $r -mindepth 1 -maxdepth 6 -type d -name '.pn-ship+$PipelineName+$tok+*' -prune " +
            "-print -exec rm -rf -- {} + 2>/dev/null; fi; echo PN_OK")
}

function Get-PnDestinationCandidate {
    <#
        The sequence of directories an album may be shipped to, preferred first.

        `Artist\Album` is NOT a unique key -- Soularr can file two different releases
        under one name (2026-08-27) -- but the destination is a beets inbox, and beets
        treats one directory as one album candidate. Two releases sharing a directory is
        a single album with mixed tracks in the library: silent, and worse than stuck.

        The first candidate is the plain path, unchanged, because that is what all but a
        fraction of a percent of albums use. The suffix is the conventional human-readable
        form; it never reaches the collection, because beets re-files from the tags.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Preferred,
        [int]$Cap = 20
    )
    if ($Cap -lt 1) { $Cap = 1 }
    $out = New-Object System.Collections.ArrayList
    [void]$out.Add($Preferred)
    for ($i = 2; $i -le $Cap; $i++) { [void]$out.Add("$Preferred ($i)") }
    return @($out)
}

function Test-PnDestinationFree {
    <#
        May this album be shipped into a directory that already holds $PresentNames?

        Free means: nothing here belongs to a DIFFERENT release. Our own files are fine --
        that is precisely what makes a retry idempotent, because a partial ship leaves our
        files behind and the next attempt has to choose the same directory again.

        AUDIO ONLY. A stray .nfo or folder.jpg is not another release, and treating it as
        one would push a perfectly ordinary album into a suffixed directory for ever. It
        is also what the old whole-directory count check got wrong in the other direction:
        it failed the TRANSFER over a leftover sidecar.

        Case-insensitive, because the far end need not agree with us about case.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][AllowEmptyCollection()][string[]]$PresentNames,
        [Parameter(Mandatory)][AllowEmptyCollection()][string[]]$OwnNames,
        [Parameter(Mandatory)][AllowEmptyCollection()][string[]]$AudioExtensions
    )
    $own = @{}
    foreach ($n in $OwnNames) { $own[$n.ToLowerInvariant()] = $true }
    foreach ($n in $PresentNames) {
        $ext = Get-PnNameExtension -Name $n
        if ($ext -eq '') { continue }
        if ($AudioExtensions -notcontains $ext) { continue }
        if (-not $own.ContainsKey($n.ToLowerInvariant())) { return $false }
    }
    return $true
}

function Get-PnAlbumDirectory {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Root)

    if (-not (Test-Path -LiteralPath $Root)) { return @() }

    $exts = Get-PnAudioExtension

    # `.pn-*` DIRECTLY UNDER THE ROOT IS CLAIM STATE, NEVER AN ALBUM. The same rule, at the
    # same depth, as Get-PnSourceInventoryCommand's `-path "$root/.pn-*" -prune` and
    # ListUnitNames' StartsWith('.pn-') (claims spec I3): a slot another pipeline is holding,
    # or one of ours that has not committed yet, must not list as a free album -- that hands
    # one album to two pipelines. This was the third enumeration path and the only one
    # without the rule; found by running verify-fleet-gather, not by reading (handoff §14s).
    #
    # Root depth only, and the walk stops before entering: an operator tool pointed AT the
    # claim tree must still see inside it, and the claim tree is the one directory that can
    # hold thousands of slots nothing here will ever want.
    $tops = @(Get-ChildItem -LiteralPath $Root -Directory -ErrorAction SilentlyContinue |
              Where-Object { -not $_.Name.StartsWith('.pn-') })
    $dirs = New-Object System.Collections.ArrayList
    foreach ($top in $tops) {
        [void]$dirs.Add($top)
        foreach ($d in @(Get-ChildItem -LiteralPath $top.FullName -Directory -Recurse -ErrorAction SilentlyContinue)) {
            [void]$dirs.Add($d)
        }
    }

    # A leaf album is any directory that DIRECTLY contains audio. Checking direct
    # children (not recursing) is what stops the parent artist directory from
    # also matching.
    $result = foreach ($d in $dirs) {
        $hasAudio = Get-ChildItem -LiteralPath $d.FullName -File -ErrorAction SilentlyContinue |
                    Where-Object { $exts -contains $_.Extension.ToLower() } |
                    Select-Object -First 1
        if ($hasAudio) { $d }
    }

    return @($result | Sort-Object LastWriteTime | ForEach-Object { $_.FullName })
}

function Get-PnAlbumContent {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Path)

    $exts  = Get-PnAudioExtension
    $files = @(Get-ChildItem -LiteralPath $Path -File -ErrorAction SilentlyContinue)

    $audio = @($files | Where-Object { $exts -contains $_.Extension.ToLower() })
    $other = @($files | Where-Object { $exts -notcontains $_.Extension.ToLower() })

    return [PSCustomObject]@{
        AudioFiles = $audio
        OtherFiles = $other
        TotalBytes = [long](($files | Measure-Object -Property Length -Sum).Sum)
    }
}

function Get-PnAlbumKey {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Root,
        [Parameter(Mandatory)][string]$Path
    )

    $r = $Root.TrimEnd('\', '/')
    $p = $Path.TrimEnd('\', '/')
    if ($p.StartsWith($r, [StringComparison]::OrdinalIgnoreCase)) {
        return $p.Substring($r.Length).TrimStart('\', '/')
    }
    return (Split-Path $p -Leaf)
}

function Get-PnUnitName {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$AlbumKey)

    # The packing unit is the top-level entry under /completed: an artist directory
    # for nested layouts, the album itself for flat ones.
    # @() is load-bearing: a flat album key has one component, and an unrolled scalar
    # string would make $parts[0] index a CHARACTER ('S' out of 'Some Single').
    $parts = @($AlbumKey -split '[\\/]' | Where-Object { $_ -ne '' })
    if ($parts.Count -eq 0) { return $AlbumKey }
    return $parts[0]
}

function Get-PnAlbumIdentity {
    <#
        The key for one album INSIDE ONE BATCH: its source and its path together.

        RelPath alone stopped being unique the moment a batch could hold albums from
        two stacks, and every per-album map in Pull -- pulled, removed, the byte
        table -- would otherwise report one album's outcome for both.

        Separated by NUL, which cannot occur in a source name or a path, so no album
        name can ever be mistaken for a key boundary.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][AllowEmptyString()][string]$Source,
        [Parameter(Mandatory)][string]$RelPath
    )
    $s = $Source
    if ([string]::IsNullOrWhiteSpace($s)) { $s = 'default' }
    return ($s + "`0" + $RelPath)
}

function Get-PnStageRelPath {
    <#
        An album's path WITHIN the local staging trees -- the one relative path that
        PnInputDir, PnOutputDir and FailedDir all hang off.

        This is the album's local identity and it belongs to the album, not to Pull.
        Pull scoped the input directory and every phase after it went on recomputing
        Combine(PnInputDir, RelPath), so a fleet album staged at `_src_stack2\A\B` was
        invisible to Process, produced no outputs, and killed the batch at Collect with
        "no outputs found" -- after Pull had already deleted it from its stack. Measured
        2026-09-01 by driving a two-source batch through the whole cycle.

        'default' -- the name a single-host config's one source gets -- keeps the plain
        path it has always had. That is not cosmetic: Pull reconciles an already-present
        copy by testing this path, so changing it for existing deployments would make
        every in-flight batch across the upgrade re-pull everything it had already
        fetched.

        Any other source gets a directory of its own, because two stacks can both hold
        `Artist/Album` and staging them together merges two different releases into one
        album of mixed tracks -- silent, and wrong in the library rather than merely
        stuck. PN is the only component that can see both copies.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][AllowEmptyString()][string]$Source,
        [Parameter(Mandatory)][string]$RelPath
    )

    if ([string]::IsNullOrWhiteSpace($Source) -or $Source -eq 'default') { return $RelPath }

    # A source name is operator-chosen config, not a validated path segment.
    # Resolve-PnSourceTopology refuses a name that is not one, so this is the second
    # line of defence rather than the first -- but a manifest can outlive the config
    # that made it, and anything Windows cannot put in a directory name becomes '_'
    # here rather than throwing three phases later inside Path.Combine.
    $safe = ($Source -replace '[\\/:*?"<>|]', '_')
    return [System.IO.Path]::Combine("_src_$safe", $RelPath)
}

function Get-PnBatchOutputCount {
    <#
        How many mastered outputs already exist for THIS batch's pending albums.

        The question it answers is "did Platinum Notes already run against this staging
        tree", and it is the difference between two states the process phase used to
        conflate: nothing was enqueued, and nothing NEW was enqueued because most of the
        batch is already done. Only the first justifies holding the batch at 'staged'.

        Scoped per album rather than counting PnOutputDir wholesale, and that matters in
        both directions. A plain Combine(PnOutputDir, RelPath) misses every fleet album,
        which stages under _src_<source>\ -- the 2026-09-01 defect. Counting the whole
        tree would answer for albums this batch does not own.

        Same lookup Collect uses, deliberately: whatever this counts is exactly what
        Collect will find when the batch advances.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][object]$Manifest
    )

    $n = 0
    foreach ($a in @($Manifest.Albums)) {
        if ($a.Status -ne 'pending') { continue }
        $rel = Get-PnStageRelPath -Source (Get-PnAlbumSource -Album $a) -RelPath $a.RelPath
        $dir = [System.IO.Path]::Combine($Config.PnOutputDir, $rel)
        $n  += @(Get-ChildItem -LiteralPath $dir -File -Filter '*_pn.*' -ErrorAction SilentlyContinue).Count
    }
    return $n
}

function Get-PnSourceStagePath {
    <#
        Where one source's copy of an album lives under a given staging root. The same
        relative path is used under PnInputDir, PnOutputDir and FailedDir, so every
        phase reaches the same directory Pull created.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$InputDir,
        [Parameter(Mandatory)][AllowEmptyString()][string]$Source,
        [Parameter(Mandatory)][string]$RelPath
    )

    return [System.IO.Path]::Combine($InputDir, (Get-PnStageRelPath -Source $Source -RelPath $RelPath))
}

function Get-PnAlbumSource {
    <#
        An album's source name, with the single-host default applied once instead of at
        the twenty call sites that need it. A manifest written before the field existed
        has no Source at all, and that world had exactly one source, named 'default'.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][AllowNull()][object]$Album)

    if ($null -eq $Album) { return 'default' }
    $s = [string]$Album.Source
    if ([string]::IsNullOrWhiteSpace($s)) { return 'default' }
    return $s
}

function Get-PnSourceInventoryCommand {
    <#
        Builds the one command that describes the whole source.

        find tags each file A (audio) or F (anything else) and prints size, mtime and its
        DIRECTORY; awk sums per directory and prints one line per album:

            tracks|bytes|mtime|/absolute/album/directory

        The summing is on the SERVER on purpose. Asking for one line per file and totalling
        them here meant carrying every filename across the wire: measured at 3,000 albums /
        30,000 files, the server did the work in 2.5s and WinSCP then spent 77s posting
        2.05MB back, because ExecuteCommand moves output at roughly 27 KB/s. Aggregated, the
        same answer is 0.19MB and 1.4s.

        The directory is the LAST field and awk strips exactly three fields off the front to
        recover it, so a name containing the separator -- 'AC|DC' is a real one -- cannot
        shift the columns. find, not awk, decides what counts as audio, using this module's
        own extension list, so the two cannot drift apart.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Root)

    $root   = $Root.TrimEnd('/')
    $quoted = "'" + ($root -replace "'", "'\''") + "'"

    # -iname so an upper-case .FLAC counts, exactly as the walk's ToLower() comparison does.
    $names = @(Get-PnAudioExtension | ForEach-Object { "-iname '*$_'" }) -join ' -o '

    # Single-quoted in PowerShell so $1..$3, $0 and the braces reach awk untouched.
    #
    # printf, NOT print, and the format string is OURS. This cost the fleet every
    # album over 2.147GB for as long as the inventory route has existed.
    #
    # `b[d] += $2` makes b[d] a NUMBER, and `print` renders a number through CONVFMT
    # ('%.6g'). mawk -- Debian's awk, so the awk on every download stack -- only
    # short-circuits to integer form when the value fits a 32-bit int, so a 2.6GB
    # album arrived as '2.63586e+09' and [long]::TryParse refused it. Every such
    # album was dropped by ConvertFrom-PnFindAggregate, silently, and a host holding
    # nothing but oversized albums listed as EMPTY -- which the fleet reads as
    # 'drained', the one irreversible verdict in this design.
    #
    # '%.0f' renders a double in full decimal at any magnitude, and doubles are exact
    # for integers below 2^53 (9 petabytes). '%d' is NOT the fix: awk's %d goes
    # through a C integer conversion whose width is implementation-defined, which is
    # the same class of bug one layer down.
    #
    # m[d] never needed this and must NOT be given %.0f: `m[d] = $3` assigns a FIELD,
    # which keeps its original string, so %s reproduces find's full-precision %T@
    # exactly as before. That asymmetry is what the production capture showed -- a
    # full-precision mtime beside a byte count in scientific notation.
    #
    # n counts every line find produced. It is the corroboration the drained verdict
    # never had: zero albums beside a non-zero file count is a listing that FAILED,
    # not a host that is empty.
    $awk = 'awk -F''|'' ''{ n++; d = $0; sub(/^[^|]*\|[^|]*\|[^|]*\|/, "", d); b[d] += $2; ' +
           'if ($3 > m[d]) m[d] = $3; if ($1 == "A") t[d]++ } ' +
           'END { for (d in b) if (t[d] > 0) printf "%d|%.0f|%s|%s\n", t[d], b[d], m[d], d; ' +
           'printf "PN_FILES %d\n", n }'''

    # Sentinels, NOT exit codes. Two measurements forced this:
    #
    #   * a pipeline exits with the status of its LAST command, so awk masks a find that
    #     failed because the source was not mounted -- and WinSCP reported ExitCode 0 even
    #     for an explicit `exit 9`. An empty inventory then reads downstream as "the source
    #     is empty", and Assemble sits IDLE against an unreachable source instead of
    #     falling back to the walk and reporting the fault.
    #
    #   * `exit` must never appear here at all: it closes the shell channel, and the NEXT
    #     ExecuteCommand on that session throws "Session has unexpectedly closed" -- which
    #     on the pinned scan session would take Pull's delete loop down with it.
    #
    # PN_OK is written last, so a reply that arrives truncated is detectable rather than
    # looking like a smaller but perfectly healthy source.
    # CLAIMED ALBUMS ARE NOT INVENTORY (claims spec I3). Everything under a top-level .pn-*
    # entry belongs to a pipeline's claim or to .pn-failed, and listing it would hand one
    # album to two pipelines. -prune is correct HERE because this find has no -delete; see
    # Get-PnSweepCommand for why the sweep cannot use it.
    $prune = "'" + (($root + '/.pn-*') -replace "'", "'\''") + "'"
    $find = ("find $quoted -mindepth 1 -path $prune -prune -o -type f " +
             "\( $names \) -printf 'A|%s|%T@|%h\n' -o " +
             "-type f -printf 'F|%s|%T@|%h\n'")

    # Sent through Invoke-PnShellCommand, which wraps it in the keep-alive.
    return "if [ -d $quoted ]; then $find | $awk; echo PN_OK; else echo PN_NO_ROOT; fi"
}

function Get-PnKeepAliveCommand {
    <#
        Wraps Body so the channel hears a PN_TICK line every TickSeconds while Body runs, then
        gets Body's whole output. Nothing is added to that output: Body's own sentinels are
        still what says it reached its end, so a truncated reply stays detectable.

        WHY (2026-09-30, overflow storagebox, load ~190). WinSCP gives up on a channel silent
        for SshTimeoutSeconds, and every PN command prints its answer at the END -- awk sums,
        sentinels last, verdicts collected. The listing's find ran 115-120s and failed every
        time. A 130s command wrapped like this completed; the same command silent threw at 98s.

        HOW, and each part is a trap avoided:
          * Body becomes a FUNCTION defined at top level and is captured as $(pn_body). The
            claim templates are full of `case x in *) ...;; esac` -- an unbalanced ')' that
            older shells mis-read inside $( ) written out literally. A trailing ';' is
            stripped first: `{ ...; ; }` is a syntax error.
          * Body's output is HELD until the ticker has stopped. Printed as it came, a tick
            could land inside a row: awk writes in blocks, not lines.
          * The ticker sleeps ONE second at a time and ticks every TickSeconds. A killed
            ticker leaves its current sleep behind; at 1s that orphan is gone almost at once
            instead of holding a process slot for 10s after every command, which matters on
            a host with a per-account process limit. The sleep has its own stdio, so it can
            never hold an exec channel open either.
          * The ticker is killed only if $! CHANGED. WinSCP keeps one shell per session, so
            $! can still name an earlier job; if the ticker's fork failed (the same process
            limit), a blind kill would hit that PID, which by then could be anything.
          * Killing it prints nothing on stderr (bash and sh checked), which Assemble would
            otherwise log as a WARN on every listing. Body's own stderr is untouched.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Body, [ValidateRange(1, 3600)][int]$TickSeconds = 10)
    $b = $Body.TrimEnd()
    while ($b.EndsWith(';')) { $b = $b.Substring(0, $b.Length - 1).TrimEnd() }
    return ("pn_body() { $b ; }; pn_p=`$!; " +
            "( pn_n=0; while sleep 1 </dev/null >/dev/null 2>&1; do pn_n=`$((pn_n+1)); " +
            "if [ `$pn_n -ge $TickSeconds ]; then echo PN_TICK; pn_n=0; fi; done ) & pn_k=`$!; " +
            "pn_o=`$(pn_body); " +
            "if [ `"`$pn_k`" != `"`$pn_p`" ]; then kill `$pn_k 2>/dev/null; wait `$pn_k 2>/dev/null; fi; " +
            "printf '%s\n' `"`$pn_o`"")
}

function Get-PnKeepAliveSeconds {
    <#
        How often to tick: a third of WinSCP's no-data window (SshTimeoutSeconds), so at
        least two ticks land inside it; no slower than 10s, no faster than 1s. A missing or
        zero timeout reads as WinSCP's default, 30.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    $window = [int]$Config['SshTimeoutSeconds']
    if ($window -le 0) { $window = 30 }
    return [math]::Max(1, [math]::Min(10, [int][math]::Floor($window / 3)))
}

function Invoke-PnShellCommand {
    <#
        THE way PN runs a shell command over WinSCP: inside the keep-alive, with the ticks
        taken back out, so no parser anywhere ever sees one. Returns Output, ErrorOutput,
        ExitCode and Ticks. A throw goes through untouched: every caller's outage handling
        depends on seeing it.

        The tick comes from the session (PnTickSeconds, stamped by the transfer that opened
        it from its own SshTimeoutSeconds), else from -TickSeconds, else 10.

        The one command path that cannot call this is Ship's worker runspace, where module
        functions do not exist; PushAlbums hands it the same wrapper as a template instead.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][object]$Session,
        [Parameter(Mandatory)][string]$Command,
        [int]$TickSeconds = 0
    )
    $tick = $TickSeconds
    if ($tick -le 0 -and $null -ne $Session.PSObject.Properties['PnTickSeconds']) { $tick = [int]$Session.PnTickSeconds }
    if ($tick -le 0) { $tick = 10 }

    $r = $Session.ExecuteCommand((Get-PnKeepAliveCommand -Body $Command -TickSeconds $tick))
    $ticks = 0
    $kept = New-Object System.Collections.ArrayList
    foreach ($line in ([string]$r.Output -split "`r?`n")) {
        if ($line.Trim() -eq 'PN_TICK') { $ticks++; continue }
        [void]$kept.Add($line)
    }
    return [PSCustomObject]@{
        Output      = (@($kept) -join "`n").TrimEnd("`n")
        ErrorOutput = [string]$r.ErrorOutput
        ExitCode    = $r.ExitCode
        Ticks       = $ticks
    }
}

function Get-PnSweepCommand {
    <#
        Reclaims every empty directory under the source in one command, and prints what it
        removed so the caller can report a count.

        `-delete` implies `-depth`, so children are visited before their parents: a nested
        shell collapses bottom-up in ONE pass, the album directory going first and the
        artist directory above it reading as empty by the time find gets to it. That is the
        same result the recursive walk produced, at one round trip instead of one per
        directory -- ~32s of an 85s batch on the dev link, and worse on a slower one.

        `-delete -print` and NOT `-print -delete`: -delete is false when the removal fails,
        so a directory that gained a file between the emptiness check and the unlink is not
        counted as removed. `-mindepth 1` keeps the source root itself, which must survive.

        Sentinels rather than exit codes, and no `exit` anywhere -- both for the reasons in
        Get-PnSourceInventoryCommand.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Root)

    $root   = $Root.TrimEnd('/')
    $quoted = "'" + ($root -replace "'", "'\''") + "'"

    # NOT -prune. -delete implies -depth, and -prune has no effect under -depth (GNU find
    # manual), so a pruned sweep would still descend into .pn-claim and delete empty slot
    # scaffolding while another pipeline's claim command is creating it. A path test
    # excludes by name at every depth instead.
    $pn     = "'" + (($root + '/.pn-*') -replace "'", "'\''") + "'"
    $pnDeep = "'" + (($root + '/.pn-*/*') -replace "'", "'\''") + "'"
    return ("if [ -d $quoted ]; then " +
            "find $quoted -mindepth 1 -type d -empty ! -path $pn ! -path $pnDeep -delete -print 2>/dev/null; " +
            "echo PN_OK; else echo PN_NO_ROOT; fi")
}

function ConvertFrom-PnFindAggregate {
    <#
        Parses what Get-PnSourceInventoryCommand returns -- one line per album directory,
        `tracks|bytes|mtime|dir` -- into the album records the walk produces.

        Tolerant by design: a line that does not parse costs that album, not the batch. The
        directory is taken as everything after the third separator, so a name containing a
        '|' survives; the first three fields are numeric and cannot contain one.

        TOLERANT IS NOT SILENT, and the difference is what the 2026-09-07 incident cost.
        Skipping a line is right; saying nothing about it is not. When EVERY line fails --
        which is what a wire-format defect looks like, as opposed to one corrupt album --
        the caller receives a clean, healthy, empty inventory and the fleet retires the
        host as drained. $Unparsed carries the count out so "no albums" and "nothing I
        could read" stop being the same answer.

        Deliberately NOT counted: the source root itself and a directory with no tracks.
        Those are EXCLUSIONS, decided here on purpose, and counting them would make every
        healthy source look suspect and train the operator past the warning.

        The separator is a '|' and NOT a tab. A tab does not survive WinSCP's
        ExecuteCommand -- it arrives as a space, every line fails to parse, and the result
        is a healthy-looking inventory of ZERO albums, which reads downstream as "the source
        is empty" rather than as an error. Found against a real server; unit tests cannot
        see it because they feed this function text directly.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][AllowEmptyString()][string]$Output,
        [Parameter(Mandatory)][string]$Root,
        # Out: how many lines looked like album rows and could not be read.
        [ref]$Unparsed
    )

    $bad = 0
    if ($null -ne $Unparsed) { $Unparsed.Value = 0 }
    if ([string]::IsNullOrWhiteSpace($Output)) { return @() }

    $root = $Root.TrimEnd('/')
    $out  = New-Object System.Collections.ArrayList

    foreach ($line in ($Output -split "`r?`n")) {
        if ([string]::IsNullOrWhiteSpace($line)) { continue }

        # The command's own sentinels share the stream with the album rows. They are
        # not damage and must not be counted as any.
        if ($line -match '^\s*PN_[A-Z_]+') { continue }

        $parts = $line.Split('|', 4)
        if ($parts.Count -lt 4) { $bad++; continue }

        $tracks = 0; $bytes = [long]0; $epoch = [double]0
        if (-not [int]::TryParse($parts[0], [ref]$tracks))  { $bad++; continue }
        # NOT widened to accept '2.63586e+09'. A number this cannot read exactly is a
        # number it must not invent: Bytes keys the pull attempt counter through
        # Get-PnAlbumRelease and is compared against the walk route's exact figure, so
        # a value rounded to six significant digits would quietly disagree with itself
        # depending on which route ran. Get-PnSourceInventoryCommand now formats the
        # sum itself, and anything still arriving in that shape is a fault to report,
        # not to approximate.
        if (-not [long]::TryParse($parts[1], [ref]$bytes))  { $bad++; continue }
        if (-not [double]::TryParse($parts[2], [Globalization.NumberStyles]::Float,
                                    [Globalization.CultureInfo]::InvariantCulture, [ref]$epoch)) { $bad++; continue }
        if ($tracks -le 0) { continue }

        $dir = $parts[3]
        if (-not $dir.StartsWith("$root/")) { continue }   # also excludes the root itself

        [void]$out.Add([PSCustomObject]@{
            RelPath       = ($dir.Substring($root.Length).Trim('/') -replace '/', '\')
            TrackCount    = $tracks
            Bytes         = $bytes
            LastWriteTime = [DateTimeOffset]::FromUnixTimeSeconds([long]$epoch).LocalDateTime
        })
    }

    if ($null -ne $Unparsed) { $Unparsed.Value = $bad }
    return @($out | Sort-Object LastWriteTime)
}

function Test-PnSafeRelPath {
    <#
        Is this album key safe to compose into a remote shell command?

        The one caller is the batch delete, which builds `rm -rf` arguments out of manifest
        paths. Quoting alone is not enough: a correctly quoted '../../etc' is still
        '../../etc'. This decides whether the key can name anything other than a directory
        beneath the source root.

        Rejected:
          * empty or whitespace -- it would name the SOURCE ROOT ITSELF, and rm -rf on that
            is the worst thing this codebase could do;
          * any '..' SEGMENT, which climbs out of the root;
          * anything absolute, which ignores the root;
          * anything with no real segments at all.

        Deliberately NOT rejected: dots inside a name. '..' is a path segment, not a
        substring -- 'Vol..2', 'Mr. Bungle' and '...And Justice For All' are real album and
        artist names, and a substring check would refuse to ever delete them.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][AllowEmptyString()][AllowNull()][string]$RelPath)

    if ([string]::IsNullOrWhiteSpace($RelPath)) { return $false }
    if ($RelPath.StartsWith('/') -or $RelPath.StartsWith('\')) { return $false }

    $segments = @($RelPath -split '[\\/]' | Where-Object { $_ -ne '' })
    if ($segments.Count -eq 0) { return $false }
    foreach ($s in $segments) {
        if ($s.Trim() -eq '..') { return $false }
    }
    return $true
}

function Join-PnRelPath {
    <#
        Joins two components of a REMOTE album key.

        Deliberately NOT [IO.Path]::Combine. These keys describe directories on a Linux
        server, where ':', '?' and '|' are ordinary characters -- and Combine applies
        WINDOWS rules and throws "Illegal characters in path" for every one of them. In the
        empty-directory sweep that exception was caught by a best-effort handler and the
        ENTIRE sweep was silently lost, so the source refilled with the empty artist
        directories the sweep exists to remove. Reproduced against a real server.

        The separator is '\' because that is the convention every RelPath in this module
        uses; ToRemote converts it back on the way out.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][AllowEmptyString()][string]$Parent,
        [Parameter(Mandatory)][string]$Child
    )

    if ([string]::IsNullOrEmpty($Parent)) { return $Child }
    return ($Parent.TrimEnd('\', '/') + '\' + $Child)
}

function Test-PnStageableRelPath {
    <#
        Can this album key become a real directory under PnInputDir?

        The source is Linux and the staging directory is Windows, and Linux allows
        characters Windows cannot represent at all: ':' and '?' are ordinary in album
        titles and '|' turns up in artist names. There is no local path for such an album,
        so it can never be pulled, mastered or shipped.

        Found by running a real batch. With the walk's [IO.Path] bug fixed the enumeration
        correctly returned 'AC|DC\Back in Black', and Pull then died on Path.Combine with
        "Illegal characters in path" -- taking the WHOLE BATCH down rather than the one
        album. Selection drops these instead, and Assemble names them once.

        Also rejected: a segment Windows would silently REWRITE. A trailing dot or space is
        stripped on creation, so the directory would not be the one we asked for and Ship
        would push the wrong path back. And the reserved device names, which cannot be
        directories at all.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][AllowEmptyString()][AllowNull()][string]$RelPath)

    if ([string]::IsNullOrWhiteSpace($RelPath)) { return $false }

    $reserved = @('CON','PRN','AUX','NUL',
                  'COM1','COM2','COM3','COM4','COM5','COM6','COM7','COM8','COM9',
                  'LPT1','LPT2','LPT3','LPT4','LPT5','LPT6','LPT7','LPT8','LPT9')

    foreach ($seg in @($RelPath -split '[\\/]' | Where-Object { $_ -ne '' })) {
        # < > : " | ? * and the control characters. '/' and '\' are separators and have
        # already been split on, so they are structural rather than part of a name.
        if ($seg -match '[<>:"|?*]') { return $false }
        if ($seg -match '[\x00-\x1f]') { return $false }
        if ($seg.EndsWith(' ') -or $seg.EndsWith('.')) { return $false }

        # 'CON' is reserved; 'Console' is not. The device name is the part before the
        # first dot, so 'aux.flac' is reserved too.
        $stem = ($seg -split '\.')[0]
        if ($reserved -contains $stem.ToUpperInvariant()) { return $false }
    }
    return $true
}

function Split-PnBatch {
    <#
        Splits a list into chunks of at most $Size, so a command line built from it stays a
        sane length.

        `return ,$out` and NOT `return @($out)`. PowerShell enumerates a collection on
        output: a one-chunk result is a list holding a single array, and returning it the
        obvious way hands the caller that array's ITEMS instead of one chunk. Measured
        consequence -- a 30-album batch became 30 separate shell commands and the
        optimisation silently did nothing at all. The leading comma wraps it so exactly one
        level is unrolled on the way out.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Items,
        [Parameter(Mandatory)][ValidateRange(1, 10000)][int]$Size
    )
    $out = New-Object System.Collections.ArrayList
    for ($i = 0; $i -lt $Items.Count; $i += $Size) {
        $end = [Math]::Min($i + $Size, $Items.Count) - 1
        [void]$out.Add(@($Items[$i..$end]))
    }
    return ,$out
}

function Group-PnPackingUnit {
    [CmdletBinding()]
    param([Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Albums)

    if ($Albums.Count -eq 0) { return @() }

    $groups = $Albums | Group-Object -Property { Get-PnUnitName -AlbumKey $_.RelPath }

    $units = foreach ($g in $groups) {
        [PSCustomObject]@{
            Name        = $g.Name
            Albums      = @($g.Group)
            TrackCount  = [int](($g.Group | Measure-Object -Property TrackCount -Sum).Sum)
            Bytes       = [long](($g.Group | Measure-Object -Property Bytes -Sum).Sum)
            OldestWrite = ($g.Group | Sort-Object LastWriteTime | Select-Object -First 1).LastWriteTime
        }
    }

    return @($units | Sort-Object OldestWrite)
}
