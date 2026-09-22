<#
    Reading Platinum Notes' own error log, so that a short album can say WHY.

    Collect's diagnosis has always been a count against a count -- `found < TrackCount`
    -> "expected 12 output(s), found 11". That is true, useless, and identical for three
    unrelated causes: a path over MAX_PATH (Stage already guards it), a PN crash mid-batch
    (genuinely transient), and a track PN simply cannot decode (permanent, and no number
    of retries will change it).

    At the same instant, on the same machine, PN has written the file path and the reason
    into its own trace log. Nothing read it. MEASURED from a copy of that log covering
    2026-03-24 to 2026-08-27:

        898  FileNotFoundException @ AnalysisStep.AddFilePropertiesToState   (MAX_PATH -- guarded)
        156  MixedInKeyException "Unable to decode audio file: <path>"       (permanent, WAS retried)
         23  TagLib.CorruptFileException                                     (permanent, WAS retried)
        272  COMException in the DirectShow graph                            (transient -- NOT claimed permanent)
          3  LicensingService / CheckLicense                                 (whole-batch, see below)

    The 179 permanent ones spanned 35 album directories -- 18 of them with three or more
    failing tracks, the worst with 24 -- and each cost TWO full Platinum Notes passes,
    taken ahead of new downloads, before the album was condemned and deleted.

    FAILS OPEN, ALWAYS. Every entry point returns "I don't know" rather than throwing: a
    log that is missing, locked, truncated or in an unexpected shape must leave the
    pipeline exactly as it was before this file existed. The evidence only ever ADDS a
    permanent verdict; it can never withhold one, and it can never fail a batch.
#>

function Get-PnAppErrorLogPath {
    <#
        Where PN writes its trace log. `PnErrorLogPath` in config.psd1 wins; otherwise the
        documented default beside the executable, then the per-user data directory.

        Returns '' when there is none, which every caller reads as "no evidence".

        MEASURED 2026-09-23, the first time this ran against a real install (§13 item 1,
        open since the feature was written). Platinum Notes 10.5.395.0 writes to

            %LOCALAPPDATA%\Mixed In Key\PlatinumNotes\10.0\PlatinumNotesErrorLog.xml

        and every candidate this function had missed it, for two reasons at once:
        `PlatinumNotes` has NO SPACE, and there is a VERSION DIRECTORY beneath it. The
        version is not the file version -- `10.0` for a 10.5.395.0 build -- so it cannot
        be composed from anything the pipeline knows and has to be enumerated. The
        FILENAME was right, which settles the standing doubt about whether
        `PlatinumNotesErrorLog.xml` was an artifact of the hand-copy into the repo.

        The old candidates are all kept. None of them was observed anywhere, but none
        costs more than a Test-Path either, and a build that uses one is exactly the case
        this cannot afford to be narrow about.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    $explicit = [string]$Config['PnErrorLogPath']
    if (-not [string]::IsNullOrWhiteSpace($explicit)) {
        if (Test-Path -LiteralPath $explicit) { return $explicit }
        return ''
    }

    $candidates = New-Object System.Collections.ArrayList
    $exe = [string]$Config['PnExePath']
    if (-not [string]::IsNullOrWhiteSpace($exe)) {
        $dir = Split-Path -Parent $exe
        if ($dir) { [void]$candidates.Add([System.IO.Path]::Combine($dir, 'PlatinumNotesErrorLog.xml')) }
    }
    foreach ($base in @($env:LOCALAPPDATA, $env:APPDATA)) {
        if ([string]::IsNullOrWhiteSpace($base)) { continue }
        [void]$candidates.Add([System.IO.Path]::Combine($base, 'Platinum Notes\PlatinumNotesErrorLog.xml'))
        [void]$candidates.Add([System.IO.Path]::Combine($base, 'Mixed In Key\Platinum Notes\PlatinumNotesErrorLog.xml'))

        # THE SHAPE A REAL INSTALL USES -- see the header. Recursive because the version
        # directory cannot be composed, and NEWEST WRITE FIRST because an upgrade leaves
        # the old one behind: version order is not install order, and the live file is
        # the one being appended to. Bounded in practice to a handful of directories.
        foreach ($product in @('PlatinumNotes', 'Platinum Notes')) {
            foreach ($root in @([System.IO.Path]::Combine($base, 'Mixed In Key', $product),
                                [System.IO.Path]::Combine($base, $product))) {
                foreach ($f in @(Get-ChildItem -LiteralPath $root -Filter 'PlatinumNotesErrorLog.xml' `
                                     -File -Recurse -ErrorAction SilentlyContinue |
                                 Sort-Object LastWriteTimeUtc -Descending)) {
                    [void]$candidates.Add($f.FullName)
                }
            }
        }
    }
    foreach ($c in $candidates) {
        if (Test-Path -LiteralPath $c) { return $c }
    }
    return ''
}

function Read-PnAppErrorTail {
    <#
        The last $MaxBytes of the log, as text, starting at an event boundary.

        The file is append-only and reaches megabytes; a batch only ever cares about what
        PN wrote during it. Reading the tail bounds the cost whatever the log has grown to.

        Opened FileShare::ReadWrite|Delete so a live PN holding it for writing cannot make
        this throw -- the one thing this must never do.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Path,
        [int]$MaxBytes = 4194304
    )
    if ([string]::IsNullOrWhiteSpace($Path) -or -not (Test-Path -LiteralPath $Path)) { return '' }
    try {
        $fs = [System.IO.File]::Open($Path, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read,
                                     ([System.IO.FileShare]::ReadWrite -bor [System.IO.FileShare]::Delete))
        try {
            if ($fs.Length -gt $MaxBytes) { [void]$fs.Seek(-$MaxBytes, [System.IO.SeekOrigin]::End) }
            $sr = New-Object System.IO.StreamReader($fs)
            try { $text = $sr.ReadToEnd() } finally { $sr.Dispose() }
        }
        finally { $fs.Dispose() }
    }
    catch { return '' }

    # Start at the first whole event, so a half-record at the seek point cannot be parsed.
    $i = $text.IndexOf('<E2ETraceEvent')
    if ($i -gt 0) { return $text.Substring($i) }
    return $text
}

function Get-PnAppFailureIndex {
    <#
        PN's verdict on individual FILES, read once per Collect and consulted per album.

        Returns:
          Files      lowercased full path -> the reason PN gave (permanent classes only)
          Licensing  a licensing/activation failure was logged in the window
          Read       whether a log was found and parsed at all

        -Since bounds it to this batch. An event older than the batch describes a previous
        run and must not condemn an album this one merely failed to master. An event whose
        SystemTime is missing or unparseable is treated as OUT of window for the same
        reason: its time cannot be established, so it cannot be shown to belong to this
        batch, and the burden of proof sits on the side that deletes.

        PASSING NO -Since MEANS NO WINDOW, so every event in the log is eligible. That is
        for unit callers that supply their own -Text. The production caller
        (Invoke-PnCollectPhase) does NOT consult this index at all when it cannot establish
        the batch's start time -- the same rule Invoke-PnAppTempSweep states as "no batch
        start time, so nothing is provably stale".

        ONLY THE CLASSES THAT REPRODUCE. MixedInKey "unable to decode" and TagLib's corrupt
        file are properties of the file. DirectShow COMExceptions are NOT included: graph
        construction genuinely fails transiently, and this index's output marks albums
        permanent, which deletes them.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter()][AllowNull()][Nullable[datetime]]$Since = $null,
        # Injected by the tests in place of a real log on disk.
        [Parameter()][AllowEmptyString()][AllowNull()][string]$Text = $null
    )

    $index = [PSCustomObject]@{ Files = @{}; Licensing = $false; Read = $false }

    # $PSBoundParameters, NOT a $null test on $Text. A [string]-typed parameter COERCES
    # $null to the empty string -- at the default, and even when $null is passed explicitly,
    # and [AllowNull()] does not change it. So `if ($null -eq $Text)` is never true, and
    # this function silently never opened the log: every caller but a test got an empty
    # index, the feature was inert in production, and the whole suite passed because every
    # test injects -Text. MEASURED 2026-09-22 by running Collect end to end and finding
    # Read=False with the log present and PnErrorLogPath set.
    # Add-PnAttempt -Reason uses this same idiom, for this same reason.
    $raw = $Text
    if (-not $PSBoundParameters.ContainsKey('Text')) {
        $p = Get-PnAppErrorLogPath -Config $Config
        if ([string]::IsNullOrWhiteSpace($p)) { return $index }
        $raw = Read-PnAppErrorTail -Path $p
    }
    if ([string]::IsNullOrWhiteSpace($raw)) { return $index }
    $index.Read = $true

    foreach ($m in [regex]::Matches($raw, '<E2ETraceEvent.*?</E2ETraceEvent>', 'Singleline')) {
        $t = $m.Value

        # AN EVENT WHOSE TIME CANNOT BE ESTABLISHED IS OUT OF WINDOW, never in it.
        #
        # Both failure branches below USED to fall through to keeping the event, which is
        # the wrong way round for a path that ends in `-Permanent` and a deleted album. An
        # unreadable timestamp is absence of evidence, and absence of evidence must not
        # condemn: the file's own contract is that the log only ever ADDS a permanent
        # verdict, and adding one on an event that might predate the batch breaks the very
        # thing -Since exists for -- "an event older than the batch describes a previous
        # run and must not condemn an album this one merely failed to master."
        #
        # It is not academic, because the STAGED PATH is the join key. An album that failed
        # to decode in an earlier batch, was re-downloaded, and is staged to the same path
        # would be condemned on its first attempt on the strength of the old run's event.
        if ($null -ne $Since) {
            $ts = [regex]::Match($t, 'SystemTime="([^"]+)"')
            if (-not $ts.Success) { continue }
            $when = [datetime]::MinValue
            # Round-trip, invariant: the attribute is ISO-8601 UTC and must not be read
            # through the machine's culture. See the ConvertFrom-Json datetime note.
            if (-not [datetime]::TryParse($ts.Groups[1].Value, [Globalization.CultureInfo]::InvariantCulture,
                                          [Globalization.DateTimeStyles]::RoundtripKind, [ref]$when)) { continue }
            if ($when.ToUniversalTime() -lt $Since.ToUniversalTime()) { continue }
        }

        if ($t -match 'LicensingService|CheckLicense') { $index.Licensing = $true }

        $d = [regex]::Match($t, 'Unable to decode audio file:\s*([^&<\r\n]+)')
        if ($d.Success) {
            $index.Files[$d.Groups[1].Value.Trim().ToLowerInvariant()] =
                'Platinum Notes cannot decode this file'
            continue
        }
        if ($t -match 'CorruptFileException') {
            # AN AUDIO EXTENSION, NOT "the first drive-letter path in the event". A TagLib
            # CorruptFileException arrives with a .NET stack trace, and a trace built from a
            # PDB carries the SOURCE file of every frame -- `c:\...\TagLib\File.cs:line 214`
            # sorts ahead of the audio path in the XML and matched the old pattern, so the
            # index was keyed on a path no staged album could ever prefix-match and this
            # whole class quietly never fired. Matching the extensions the pipeline actually
            # stages makes the key the track, and anything else is simply not indexed --
            # which is this file's contract: it only ever ADDS a permanent verdict.
            $c = [regex]::Match($t,
                '([A-Za-z]:\\[^&<\r\n"]+\.(?:flac|mp3|m4a|aac|ogg|opus|wma|wav|aif|aiff|alac|ape))(?![A-Za-z0-9])',
                'IgnoreCase')
            if ($c.Success) {
                $index.Files[$c.Groups[1].Value.Trim().ToLowerInvariant()] =
                    'its tags are unreadable (corrupt file)'
            }
        }
    }
    return $index
}

function Get-PnAppAlbumFailure {
    <#
        The permanent failures the index holds for tracks UNDER $StagedDir, or @() for none.

        Scoped by path prefix, so evidence about a different album can never mark this one
        permanent -- which is the whole reason the index is keyed on the full path.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][object]$Index,
        [Parameter(Mandatory)][string]$StagedDir
    )
    if ($null -eq $Index -or @($Index.Files.Keys).Count -eq 0) { return @() }
    if ([string]::IsNullOrWhiteSpace($StagedDir)) { return @() }

    $prefix = $StagedDir.TrimEnd('\', '/').ToLowerInvariant() + '\'
    $out = New-Object System.Collections.ArrayList
    foreach ($k in @($Index.Files.Keys)) {
        if ($k.StartsWith($prefix)) {
            [void]$out.Add([PSCustomObject]@{ Path = $k; Reason = [string]$Index.Files[$k] })
        }
    }
    return @($out)
}

function Format-PnAppAlbumFailureReason {
    <#
        One quarantine reason naming what PN actually refused, and how many.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Failures)

    $n = @($Failures).Count
    if ($n -eq 0) { return '' }
    $first = @($Failures)[0]
    $name  = Split-Path -Leaf ([string]$first.Path)
    $tail  = if ($n -gt 1) { " (and $($n - 1) other track(s) in this album)" } else { '' }
    return ("Platinum Notes reported: $($first.Reason) -- '$name'$tail. " +
            "Its own error log names the file, so a retry would fail identically: " +
            "NOT retried, and DELETED when this batch retires. Re-download it, or convert it first.")
}
