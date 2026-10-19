function Invoke-PnCommand {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$ConfigPath,
        [Parameter(Mandatory)][ValidateSet('status','enable','disable','adopt','retry','drain','scan-hostkey','claims','release-claims','trace')][string]$Command,
        [string]$Album,
        [string]$Batch,
        # scan-hostkey only: one ad-hoc address instead of the config's endpoints.
        #
        # NOT named -Host, which is impossible rather than merely unwise: $Host is a
        # read-only automatic variable, and binding a parameter to it fails at call
        # time with "Cannot overwrite variable Host because it is read-only or
        # constant" -- measured 2026-09-04.
        [string]$SshHost,
        # claims / release-claims (docs/superpowers/specs/2026-09-13-pn-parallel-pipeline-claims-design.md 5.12)
        [string]$Pipeline,
        [string]$Source,
        [switch]$Force,
        # trace only: how many days of pipeline-*.log to read.
        [int]$Days = 7,
        # drain only: which stop to ask for. 'batch' finishes the batch in flight and stops
        # before assembling another; 'phase' stops when the current phase returns, holding
        # the batch. The default is 'batch' so both front doors -- this and
        # pn-control.ps1 stop -- mean the same thing by an unqualified stop.
        [ValidateSet('batch', 'phase')][string]$DrainMode = 'batch',
        # The tests drive these commands through the Local seam; production is WinScp.
        [ValidateSet('WinScp', 'Local')][string]$TransferKind = 'WinScp',
        # status only: also look at the watcher PROCESS and the scheduled task.
        #
        # OPT-IN, DELIBERATELY, for a correctness reason before a cost one.
        # Get-ScheduledTaskInfo reads the machine's real task store, so a status call would
        # answer differently on a box where 'PnPipeline' happens to be registered -- which
        # is every developer box that has ever run Register-PnScheduledTask.ps1. Folding it
        # into every call would make ~95 test files environment-dependent.
        # The cost is the smaller reason: MEASURED 32ms for the process query and 106ms for
        # the task lookup, the ABSENT case being the slow one because it throws.
        # Without this switch the Watcher* fields are $null, meaning NOBODY LOOKED -- never
        # $false, which would mean "looked, and it is dead".
        [switch]$IncludeProcess,
        # Suppress the operator lines (§4f). `status` never printed any, so this changes
        # nothing for it; for the five commands that do, it is the difference between
        # driving them from a prompt and driving them from another program.
        [switch]$Quiet,
        # status -IncludeProcess only: the seams, so the process model can be driven
        # without a real watcher or a real scheduled task. See Private/WatcherProcess.ps1.
        [string]$TaskName = 'PnPipeline',
        [Parameter()][AllowNull()][scriptblock]$ListProcesses = $null,
        [Parameter()][AllowNull()][scriptblock]$GetTask = $null
    )

    $Config = Get-PnConfig -Path $ConfigPath
    Initialize-PnDirectories -Config $Config

    # RESTORED IN A finally, because this is module-scoped state and every command below
    # has `return` paths and can throw. Leaving it set would silence the NEXT caller --
    # exactly the kind of invisible cross-call coupling Phase D took out of the verdict.
    $wasQuiet = Set-PnQuiet -Quiet ([bool]$Quiet)
    try {

    switch ($Command) {
        'enable' {
            Set-PnEnabled -Config $Config -Enabled $true
            Set-PnDrainRequested -Config $Config -Requested $false
            Write-PnOperatorLine 'Pipeline enabled.'
            return
        }
        'disable' {
            Set-PnEnabled -Config $Config -Enabled $false
            Write-PnOperatorLine 'Pipeline disabled.'
            return
        }
        'drain' {
            Set-PnDrainRequested -Config $Config -Requested $true -Mode $DrainMode
            if ($DrainMode -eq 'phase') {
                # Since 2.15.0 this lands on the next PHASE boundary, not the end of the
                # batch: a batch that cannot finish used to make a drain impossible.
                Write-PnOperatorLine 'Drain requested; the watcher stops when the current phase returns, and resumes there.'
            }
            else {
                Write-PnOperatorLine 'Drain requested; the watcher finishes the batch in flight and stops before assembling another.'
            }
            return
        }
        'scan-hostkey' {
            # EVERY endpoint, not just the top-level connection.
            #
            # Assert-PnConnectionConfig requires a pinned fingerprint for each source and
            # for the destination, and this is the only command that produces one -- so
            # scanning only the top-level host left a fleet operator with a config the
            # pipeline refuses and no way to satisfy it. Each endpoint prints the line to
            # paste into its own block.
            $endpoints = New-Object System.Collections.ArrayList

            # -SshHost: ONE AD-HOC ADDRESS, and without it there is no supported way
            # to get the value a new stack's config.ini asks for. The config-driven
            # mode below scans endpoints PN already knows about, and under the
            # registry design a stack that has not registered is not one of them --
            # while it cannot register until it has been given this string.
            # Chicken-and-egg, closed here.
            #
            # It reuses the same renderer as every other mode, so the output is
            # BYTE-IDENTICAL. That matters: the string is pasted into config.ini,
            # travels to Seekr unchanged and comes back to WinSCP unchanged. Nothing
            # in this system reformats it, deliberately -- ed25519 is 255 bits to
            # WinSCP and 256 to `ssh-keygen -lf`, and a conversion is where that
            # mismatch would enter.
            if (-not [string]::IsNullOrWhiteSpace($SshHost)) {
                [void]$endpoints.Add([PSCustomObject]@{
                    Label = "$SshHost"; Endpoint = @{ SshHost = $SshHost } })
            }
            elseif ($Config.ContainsKey('Destination') -and $Config.Destination) {
                # A fleet config. Its SOURCES come from Seekr and already carry their
                # fingerprints on the row, so the only endpoint here to scan is the
                # destination -- plus any per-stack override the operator wrote.
                foreach ($s in @($Config.Sources) + @($Config['SourceOverrides'])) {
                    if ($null -eq $s) { continue }
                    [void]$endpoints.Add([PSCustomObject]@{ Label = "source '$($s.Name)'"; Endpoint = $s })
                }
                [void]$endpoints.Add([PSCustomObject]@{ Label = 'the destination'; Endpoint = $Config.Destination })
            }
            else {
                [void]$endpoints.Add([PSCustomObject]@{ Label = 'the Download Server'; Endpoint = @{} })
            }

            Write-PnOperatorLine ''
            if ([string]::IsNullOrWhiteSpace($SshHost) -and
                -not [string]::IsNullOrWhiteSpace([string]$Config['SeekrUrl'])) {
                Write-PnOperatorLine 'This config gets its sources from Seekr, so their host keys are already'
                Write-PnOperatorLine 'on their registry rows. For a stack that has NOT registered yet, scan it'
                Write-PnOperatorLine 'directly:  .\pn-pipeline.ps1 scan-hostkey -SshHost 100.64.10.12'
                Write-PnOperatorLine ''
            }
            foreach ($e in $endpoints) {
                $c = Get-PnEndpointConfig -Config $Config -Endpoint ([hashtable]$e.Endpoint)
                Write-PnOperatorLine "$($e.Label) - $($c.SshHost):$($c.SshPort)"
                try {
                    $fp = Get-PnHostKeyFingerprint -Config $c
                    # BOTH FORMS, because there are two destinations for this
                    # value and only one of them is PowerShell. Printing the
                    # .psd1 assignment alone got its QUOTES pasted into a
                    # stack's config.ini, where they are part of the value --
                    # Seekr then refused the stack for a malformed fingerprint
                    # that was, apart from the quotes, exactly right.
                    Write-PnOperatorLine "  config.psd1:  SshHostKeyFingerprint = '$fp'"
                    Write-PnOperatorLine "  config.ini :  ssh_host_key_fingerprint = $fp"
                }
                catch {
                    # One unreachable stack must not stop the others being scanned: an
                    # operator adding a host wants the fingerprints of the ones that answer.
                    Write-PnOperatorLine "  could not read it: $($_.Exception.Message)"
                }
                Write-PnOperatorLine ''
            }
            Write-PnOperatorLine 'Verify each against the server itself before trusting it, then paste the'
            Write-PnOperatorLine 'matching line: config.psd1 here for the destination, config.ini on the'
            Write-PnOperatorLine 'stack itself for a download host. The quotes belong to the .psd1 form only.'
            return
        }
        'adopt' {
            # A LOST MANIFEST, PUT BACK FROM THE MARKER (2.53.0, spec 3.6). Never built from
            # folder names: that cannot know which stack still holds a claim, so it could
            # ship an album twice. Without a marker the folders are cleared by hand.
            $marker = $null
            try { $marker = Read-PnStagingMarker -Config $Config }
            catch { throw "Cannot adopt: $($_.Exception.Message)." }
            if ($null -eq $marker) {
                throw ("Cannot adopt: there is no batch marker ($(Get-PnStagingMarkerPath -Config $Config)). Without one " +
                       "nothing records which stack still holds which album, so the staged folders must be cleared by hand.")
            }
            $id = [string]$marker.BatchId
            if (Test-Path -LiteralPath (Get-PnManifestPath -Config $Config -BatchId $id)) {
                throw "Cannot adopt: batch $id already has a manifest in $($Config.BatchesDir); there is nothing to restore."
            }
            $active = Get-PnActiveManifest -Config $Config
            if ($null -ne $active) {
                throw ("Cannot adopt: batch $($active.BatchId) is active. Let it finish, or abandon it, before adopting batch $id.")
            }
            $raw = Read-PnFileWithRetry -Path (Get-PnStagingMarkerPath -Config $Config)
            Write-PnFileAtomic -Path (Get-PnManifestPath -Config $Config -BatchId $id) -Content $raw
            Write-PnDecision -Config $Config -Level 'INFO' -Event 'operator' -Batch $id `
                -What "adopted batch $id at phase '$($marker.Phase)' from its staging marker" `
                -Cause 'pn-pipeline.ps1 adopt (operator)' `
                -Next 'the watcher resumes it at that phase on its next tick'
            Write-PnOperatorLine "Batch $id adopted at phase '$($marker.Phase)'; the watcher resumes it there."
            return [PSCustomObject]@{ BatchId = $id; Phase = [string]$marker.Phase }
        }
        'retry' {
            # -Batch revives a whole batch the watcher gave up on; -Album revives one
            # album. They were not interchangeable and had to be told apart, because the
            # attempt counters live in two different namespaces:
            #
            #   Pull  counts against the ALBUM   -> attempts-<relpath>-<hash>.psd1
            #   Ship  counts against the BATCH   -> attempts-<batchid>-<hash>.psd1
            #
            # `retry -Album` cleared only the first. On 2026-08-27 a batch whose Ship had
            # exhausted therefore had NO operator command that could clear it -- the
            # counter sat at 10 in a file `retry` never names -- and the only way out was
            # to delete state files by hand and ship the albums manually.
            #
            # ONE TARGET. -Batch, -Source and -Album are checked in that order, so a second
            # one was silently ignored -- and `retry -Album X -Source Y`, read as "X's counter
            # on Y", cleared every counter Y has, handing each cooling album a fresh ladder.
            $targets = @(@($Batch, $Source, $Album) | Where-Object { -not [string]::IsNullOrWhiteSpace($_) })
            if ($targets.Count -gt 1) {
                throw 'The retry command takes ONE of -Album, -Batch or -Source (-Album clears that album''s counters on every source).'
            }
            if (-not [string]::IsNullOrWhiteSpace($Batch)) {
                $m = Get-PnManifest -Config $Config -BatchId $Batch
                if ($null -eq $m) {
                    throw "No batch '$Batch' under $($Config.BatchesDir)."
                }

                # Both namespaces: the batch's own ship counter and the per-phase fault
                # counters Invoke-PnBatchCycle keys as '<batchid>|<activity>'.
                Clear-PnAttempt -Config $Config -Key $Batch
                foreach ($act in @('assemble','pull','stage','process','collect','ship','housekeep')) {
                    Clear-PnAttempt -Config $Config -Key "$Batch|$act" -Kind 'fault'
                }
                Clear-PnManifestAbandoned -Config $Config -Manifest $m

                # NOT YET COLLECTED: everything is still in the inbox, so the batch can go
                # back through Platinum Notes (2.52.0). Albums an outage quarantined from the
                # Process phase return to pending, and a batch Collect stopped for too many
                # short albums is rewound to Process -- PN masters only the missing tracks.
                if (@('staged', 'processed') -contains [string]$m.Phase) {
                    # THE BRAKE'S BOOKKEEPING STARTS AGAIN (2.53.0): an operator's rewind is a
                    # fresh attempt with its own automatic redo, not judged on a brake already
                    # dealt with.
                    Add-PnManifestProperty -Manifest $m -Name 'BrakeFired' -Value $false
                    Add-PnManifestProperty -Manifest $m -Name 'BrakeRedoneUtc' -Value ''
                    Save-PnManifest -Config $Config -Manifest $m
                    $brec = Get-PnBrakeRecord -Config $Config
                    if ($null -ne $brec -and [string]$brec.BatchId -eq $Batch) { Clear-PnBrakeRecord -Config $Config }
                    $rq = Restore-PnProcessQuarantine -Config $Config -Manifest $m
                    if ($rq.Restored -gt 0 -or $rq.Skipped -gt 0) {
                        Write-PnOperatorLine ("$($rq.Restored) album(s) quarantined by the Process phase are pending again" +
                            $(if ($rq.Skipped -gt 0) { "; $($rq.Skipped) left quarantined (staged input incomplete, see the log)" } else { '' }))
                    }
                    if ([string]$m.Phase -eq 'processed') {
                        # Before the rewind, and it throws if PN still holds a file: see
                        # Reset-PnSuspectOutput.
                        $redo = Reset-PnSuspectOutput -Config $Config -Manifest $m
                        if ($redo -gt 0) {
                            Write-PnOperatorLine "Cleared the mastered output of $redo incomplete album(s); Platinum Notes masters them again from the inbox."
                        }
                        Set-PnManifestPhase -Config $Config -Manifest $m -Phase 'staged'
                        Write-PnOperatorLine 'Rewound to Process: Platinum Notes is re-driven and masters only what is missing.'
                    }
                }

                Write-PnDecision -Config $Config -Level 'INFO' -Event 'operator' -Batch $Batch `
                    -What "revived batch $Batch at phase '$($m.Phase)'" `
                    -Cause "pn-pipeline.ps1 retry -Batch $Batch (operator)" `
                    -Next 'the watcher picks it up on the next tick'
                Write-PnOperatorLine "Batch $Batch revived at phase '$($m.Phase)'; the watcher picks it up on the next tick."
                return
            }

            # -Source: every pull counter of one stack (spec G). After a known outage, the
            # operator's way to make its penalised albums selectable at once, instead of
            # waiting out their cool-offs.
            if (-not [string]::IsNullOrWhiteSpace($Source)) {
                if ($Source -eq 'default' -or $Source -eq $script:PnRetrySource) {
                    throw "retry -Source needs a named fleet source; '$Source' has no per-source counters -- use retry -Album <path>."
                }
                $cleared = Clear-PnSourcePullAttempt -Config $Config -Source $Source
                Write-PnDecision -Config $Config -Level 'INFO' -Event 'operator' `
                    -What "cleared $cleared pull counter(s) for '$Source'" `
                    -Cause "pn-pipeline.ps1 retry -Source $Source (operator)" `
                    -Next 'its albums, cooling or not, are selectable again at the next Assemble'
                Write-PnOperatorLine "Cleared $cleared pull counter(s) for '$Source'; its albums are selectable again at the next Assemble."
                return
            }

            if ([string]::IsNullOrWhiteSpace($Album)) {
                throw "The retry command requires -Album <relative path>, -Batch <batch id> or -Source <source name>."
            }
            # BOTH counters, because they are deliberately in different files.
            #
            # Pull clears an album's counter by its bare RelPath on every successful pull,
            # and a retried album ALWAYS pulls -- the pull is a local copy out of failed\ --
            # so the quarantine budget has to be keyed apart from it or it would never be
            # reached. The cost of that separation is that an operator command clearing
            # only the first would restore the bytes, print "Restored ... for the next
            # batch", and leave the retry source still refusing the album.
            # The pull counter is PER STACK in a fleet (Get-PnPullAttemptKey), so all of them.
            Clear-PnPullAttempt -Config $Config -RelPath $Album
            Clear-PnAttempt -Config $Config -Key (Get-PnQuarantineAttemptKey -RelPath $Album)

            # A Collect-quarantined album is no longer in /completed, so restore the
            # saved input copy. One quarantined by record at Pull just needs the
            # counter cleared, which already happened above.
            #
            # EndsWith rather than -like: an album name such as 'Album [2019]' is a
            # character class to the wildcard matcher and would never match itself.
            $suffix   = [System.IO.Path]::Combine($Album, 'input')
            $restored = $false
            $saved = @(Get-ChildItem -LiteralPath $Config.FailedDir -Directory -Recurse -Filter 'input' -ErrorAction SilentlyContinue |
                       Where-Object { $_.FullName.EndsWith($suffix, [StringComparison]::OrdinalIgnoreCase) })
            foreach ($s in $saved) {
                # BACK WHERE IT WAS STAGED, which is not always PnInputDir\<album>.
                #
                # A fleet album stages under _src_<source>\, and Move-PnAlbumToFailed
                # saved it under failed\<batch>\_src_<source>\<album>\input. Restoring it
                # to the plain path would put it somewhere Process never looks, so the
                # retry would appear to work and the album would vanish again -- with the
                # source copy already deleted. The saved path already encodes the scope,
                # so it is read back off the path rather than looked up: the manifest that
                # knew the source may be long retired.
                $rel = $s.Parent.FullName.Substring($Config.FailedDir.Length).TrimStart('\', '/')
                # Drop the leading batch-id segment; what remains is the staging path.
                $cut = $rel.IndexOfAny([char[]]@('\', '/'))
                if ($cut -ge 0) { $rel = $rel.Substring($cut + 1) } else { $rel = $Album }

                $dest = [System.IO.Path]::Combine($Config.PnInputDir, $rel)
                Copy-PnDirectoryFile -SourcePath $s.FullName -DestinationPath $dest
                $restored = $true
            }

            Write-PnDecision -Config $Config -Level 'INFO' -Event 'operator' -Album $Album `
                -What "cleared the pull and quarantine counters for this album$(if ($restored) { ' and restored its saved input' })" `
                -Cause 'pn-pipeline.ps1 retry -Album (operator)' `
                -Next 'picked up again at the next batch'
            if ($restored) { Write-PnOperatorLine "Restored $Album to the staging folder for the next batch." }
            else           { Write-PnOperatorLine "Cleared counters for $Album; it will be picked up from /completed again." }
            return
        }
        'claims' {
            $active = Get-PnActiveManifest -Config $Config
            $set = New-PnCommandTransferSet -Config $Config -Kind $TransferKind -Manifest $active
            try {
                $id        = Get-PnPipelineIdentity -Config $Config
                $retention = [int]$Config['StackFailedRetentionDays']
                $rows = New-Object System.Collections.ArrayList
                foreach ($name in @($set.SourceNames())) {
                    if ($name -eq $script:PnRetrySource) { continue }
                    if ($Source -and $name -ne $Source) { continue }
                    $t = $null
                    try { $t = $set.Source($name) } catch { continue }
                    if (-not (Test-PnTransferClaims -Transfer $t)) { continue }
                    $l = $t.ListClaims()
                    foreach ($b in @($l.Batches)) {
                        [void]$rows.Add([PSCustomObject]@{
                            Source = $name; Kind = 'claim'; Pipeline = $b.Pipeline; Batch = $b.Batch; Slots = $b.Slots
                            CommittedContent = $b.Committed; IdleMinutes = [math]::Floor(($l.Now - $b.Mtime) / 60)
                            Mine = ($b.Pipeline -eq $id.Name)
                            Active = ($null -ne $active -and $b.Pipeline -eq $id.Name -and $b.Batch -eq $active.BatchId)
                            DaysLeft = $null })
                    }
                    foreach ($f in @($l.Failed)) {
                        $left = $null
                        $d = [datetime]::MinValue
                        if ($retention -gt 0 -and [datetime]::TryParseExact($f.Date, 'yyyy-MM-dd', [Globalization.CultureInfo]::InvariantCulture,
                                                                              [Globalization.DateTimeStyles]::None, [ref]$d)) {
                            $left = [int]($retention - ((Get-Date).Date - $d).TotalDays)
                        }
                        [void]$rows.Add([PSCustomObject]@{
                            Source = $name; Kind = 'failed'; Pipeline = ''; Batch = $f.Date; Slots = $f.Count
                            CommittedContent = $false; IdleMinutes = $null; Mine = $false; Active = $false; DaysLeft = $left })
                    }
                }
                return @($rows)
            }
            finally { $set.Dispose() }
        }
        'release-claims' {
            if ([string]::IsNullOrWhiteSpace($Pipeline)) { throw 'release-claims requires -Pipeline <name>.' }
            $active = Get-PnActiveManifest -Config $Config
            $set = New-PnCommandTransferSet -Config $Config -Kind $TransferKind -Manifest $active
            try {
                $id     = Get-PnPipelineIdentity -Config $Config
                $cap    = [int]$Config['MaxAlbumDisambiguation']; if ($cap -lt 1) { $cap = 20 }
                $min    = [int]$Config['ClaimReleaseMinutes']

                # PASS 1: every refusal is decided before anything is touched on any source.
                $plan = New-Object System.Collections.ArrayList
                foreach ($name in @($set.SourceNames())) {
                    if ($name -eq $script:PnRetrySource) { continue }
                    if ($Source -and $name -ne $Source) { continue }
                    $t = $null
                    try { $t = $set.Source($name) } catch { continue }
                    if (-not (Test-PnTransferClaims -Transfer $t)) { continue }
                    $l = $t.ListClaims()
                    foreach ($b in @($l.Batches | Where-Object { $_.Pipeline -eq $Pipeline -and (-not $Batch -or $_.Batch -eq $Batch) })) {
                        if ($Pipeline -eq $id.Name -and $null -ne $active -and $b.Batch -eq $active.BatchId) {
                            throw ("Refusing: batch $($b.Batch) is this pipeline's active batch and holds claims on '$name'. " +
                                   "Use retry, or let the batch finish; its claims end with its Pull.")
                        }
                        $idle = [math]::Floor(($l.Now - $b.Mtime) / 60)
                        if ($Pipeline -ne $id.Name -and -not $Force -and $idle -lt $min) {
                            throw ("Refusing: pipeline '$Pipeline' touched batch $($b.Batch) on '$name' $idle minute(s) ago " +
                                   "(ClaimReleaseMinutes is $min), so it may still be pulling. Add -Force to release anyway: " +
                                   "that costs its in-flight transfers but cannot duplicate an album.")
                        }
                        [void]$plan.Add([PSCustomObject]@{ Source = $name; Transfer = $t; Batch = $b.Batch })
                    }
                }

                # PASS 2: act.
                $rows = New-Object System.Collections.ArrayList
                foreach ($p in @($plan)) {
                    $r = $p.Transfer.ReapBatch($Pipeline, $p.Batch, $min, $min * 7, $cap, $true)
                    [void]$rows.Add([PSCustomObject]@{
                        Source = $p.Source; Pipeline = $Pipeline; Batch = $p.Batch
                        Released = @($r.Released | Where-Object Verdict -eq 'RELEASED').Count
                        Stuck    = @($r.Released | Where-Object { $_.Verdict -eq 'STUCK' -or $_.Verdict -eq 'NOREL' }).Count })
                }
                if ($Force) {
                    foreach ($name in @($set.SourceNames())) {
                        if ($name -eq $script:PnRetrySource) { continue }
                        if ($Source -and $name -ne $Source) { continue }
                        $t = $null
                        try { $t = $set.Source($name) } catch { continue }
                        if (-not (Test-PnTransferClaims -Transfer $t)) { continue }
                        if (@($t.ListClaims().Batches | Where-Object { $_.Pipeline -eq $Pipeline }).Count -eq 0) {
                            [void]$t.ExpireOwner($Pipeline, 0, $true)
                        }
                    }
                }
                return @($rows)
            }
            finally { $set.Dispose() }
        }
        'trace' {
            # Spec H: one album's or one source's whole history, oldest first, across days.
            if ([string]::IsNullOrWhiteSpace($Album) -and [string]::IsNullOrWhiteSpace($Source)) {
                throw 'The trace command requires -Album <relative path> or -Source <source name>.'
            }
            return @(Get-PnLogTrail -Config $Config -Album $Album -Source $Source -Days $Days)
        }
        'status' {
            $m = Get-PnActiveManifest -Config $Config
            $failed = @(Get-ChildItem -LiteralPath $Config.FailedDir -Directory -ErrorAction SilentlyContinue)

            $albums = 0; $tracks = 0; $quarantined = 0; $ceded = 0; $batchId = $null; $phase = $null
            if ($null -ne $m) {
                $batchId     = $m.BatchId
                $phase       = $m.Phase
                $albums      = @($m.Albums).Count
                $tracks      = [int](@($m.Albums | Measure-Object -Property TrackCount -Sum).Sum)
                $quarantined = @($m.Albums | Where-Object { $_.Status -eq 'quarantined' }).Count
                $ceded       = @($m.Albums | Where-Object { $_.Status -eq 'ceded' }).Count
            }

            # Abandoned batches are NOT active, so nothing above would mention them. A
            # batch that quietly stops existing is precisely the blind spot that made
            # 2026-08-27 expensive, so status names them and their ids.
            $abandoned = @(Get-PnAbandonedBatch -Config $Config)

            # The batch budget, read here so `status`, `watch` and pn-control see one answer.
            $budget = Get-PnBatchBudget -Config $Config

            # The last Assemble's conclusion, for the same reason: both views say why a box
            # with no batch is idle, and they must say the same thing.
            $asm = Read-PnAssembleState -Config $Config
            # THE SAFETY STOP IN FORCE (2.53.0), so status and watch say why nothing moves.
            $safety = Get-PnSafetyStop -Config $Config

            # Albums cooling off after a give-up, and the sources the batch in flight has
            # found down (spec G). Local reads only: status runs every 2s under `watch`.
            $cool = Get-PnPullCoolOffIndex -Config $Config
            $coolNext = ''
            if ($cool.Count -gt 0) { $coolNext = (@($cool.Values) | Sort-Object | Select-Object -First 1).ToString('o') }
            $down = @()
            if ($null -ne $m -and $m.PSObject.Properties['SourceDown']) { $down = @(@($m.SourceDown) | Where-Object { $null -ne $_ }) }

            # THE PROCESS, when asked for. Every field stays $null when it was not asked,
            # because "nobody looked" and "looked, and the watcher is dead" are different
            # answers and collapsing them is the blind spot this whole phase exists to
            # close: Enabled = True with a dead watcher looks exactly like a healthy idle
            # pipeline.
            $pv = $null
            if ($IncludeProcess) {
                $pv = Get-PnProcessView -TaskName $TaskName -ListProcesses $ListProcesses -GetTask $GetTask
            }

            return [PSCustomObject]@{
                AssembleOutcome    = $(if ($asm) { [string]$asm.Outcome } else { '' })
                AssembleKey        = $(if ($asm) { [string]$asm.Key } else { '' })
                AssembleMessage    = $(if ($asm) { [string]$asm.Message } else { '' })
                AssembleCheckedUtc = $(if ($asm) { [string]$asm.CheckedUtc } else { '' })
                SafetyKey          = $(if ($safety) { [string]$safety.Key } else { '' })
                SafetySince        = $(if ($safety) { [string]$safety.Since } else { '' })
                SafetyMessage      = $(if ($safety) { [string]$safety.Message } else { '' })
                BudgetActive     = $budget.Active
                BudgetUnit       = $budget.Unit
                BudgetGranted    = $budget.Granted
                BudgetAllotted   = $budget.Allotted
                BudgetRemaining  = $budget.Remaining
                BudgetUsed       = $budget.Used
                BatchesCompleted = $budget.Spent
                TracksCompleted  = $budget.TracksSpent
                Enabled     = (Get-PnEnabled -Config $Config)
                Draining    = (Get-PnDrainRequested -Config $Config)
                DrainMode   = (Get-PnDrainMode -Config $Config)
                BatchId     = $batchId
                Phase       = $phase
                Albums      = $albums
                Tracks      = $tracks
                Quarantined = $quarantined
                Ceded       = $ceded
                Cooling        = $cool.Count
                CoolingNextUtc = $coolNext
                SourcesDown    = $down
                Failed      = $failed.Count
                Abandoned   = $abandoned.Count
                AbandonedBatches = $abandoned
                # $null here means NOT ASKED (see -IncludeProcess), not "no watcher".
                WatcherAlive   = $(if ($pv) { $pv.WatcherAlive }   else { $null })
                WatcherCount   = $(if ($pv) { $pv.WatcherCount }   else { $null })
                WatcherPid     = $(if ($pv) { $pv.WatcherPid }     else { $null })
                TaskRegistered = $(if ($pv) { $pv.TaskRegistered } else { $null })
                TaskLastResult = $(if ($pv) { $pv.TaskLastResult } else { $null })
                TaskLastRunUtc = $(if ($pv) { $pv.TaskLastRunUtc } else { $null })
            }
        }
    }

    }
    finally { $null = Set-PnQuiet -Quiet $wasQuiet }
}
