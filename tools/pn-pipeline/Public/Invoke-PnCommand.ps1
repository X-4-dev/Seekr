function Invoke-PnCommand {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$ConfigPath,
        [Parameter(Mandatory)][ValidateSet('status','enable','disable','retry','drain','scan-hostkey')][string]$Command,
        [string]$Album,
        [string]$Batch,
        # scan-hostkey only: one ad-hoc address instead of the config's endpoints.
        #
        # NOT named -Host, which is impossible rather than merely unwise: $Host is a
        # read-only automatic variable, and binding a parameter to it fails at call
        # time with "Cannot overwrite variable Host because it is read-only or
        # constant" -- measured 2026-09-04.
        [string]$SshHost
    )

    $Config = Get-PnConfig -Path $ConfigPath
    Initialize-PnDirectories -Config $Config

    switch ($Command) {
        'enable' {
            Set-PnEnabled -Config $Config -Enabled $true
            Set-PnDrainRequested -Config $Config -Requested $false
            Write-Host 'Pipeline enabled.'
            return
        }
        'disable' {
            Set-PnEnabled -Config $Config -Enabled $false
            Write-Host 'Pipeline disabled.'
            return
        }
        'drain' {
            Set-PnDrainRequested -Config $Config -Requested $true
            # Since 2.15.0 this lands on the next PHASE boundary, not the end of the batch:
            # a batch that cannot finish used to make a drain impossible.
            Write-Host 'Drain requested; the watcher stops when the current phase returns, and resumes there.'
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

            Write-Host ''
            if ([string]::IsNullOrWhiteSpace($SshHost) -and
                -not [string]::IsNullOrWhiteSpace([string]$Config['SeekrUrl'])) {
                Write-Host 'This config gets its sources from Seekr, so their host keys are already'
                Write-Host 'on their registry rows. For a stack that has NOT registered yet, scan it'
                Write-Host 'directly:  .\pn-pipeline.ps1 scan-hostkey -SshHost 100.64.10.12'
                Write-Host ''
            }
            foreach ($e in $endpoints) {
                $c = Get-PnEndpointConfig -Config $Config -Endpoint ([hashtable]$e.Endpoint)
                Write-Host "$($e.Label) - $($c.SshHost):$($c.SshPort)"
                try {
                    $fp = Get-PnHostKeyFingerprint -Config $c
                    # BOTH FORMS, because there are two destinations for this
                    # value and only one of them is PowerShell. Printing the
                    # .psd1 assignment alone got its QUOTES pasted into a
                    # stack's config.ini, where they are part of the value --
                    # Seekr then refused the stack for a malformed fingerprint
                    # that was, apart from the quotes, exactly right.
                    Write-Host "  config.psd1:  SshHostKeyFingerprint = '$fp'"
                    Write-Host "  config.ini :  ssh_host_key_fingerprint = $fp"
                }
                catch {
                    # One unreachable stack must not stop the others being scanned: an
                    # operator adding a host wants the fingerprints of the ones that answer.
                    Write-Host "  could not read it: $($_.Exception.Message)"
                }
                Write-Host ''
            }
            Write-Host 'Verify each against the server itself before trusting it, then paste the'
            Write-Host 'matching line: config.psd1 here for the destination, config.ini on the'
            Write-Host 'stack itself for a download host. The quotes belong to the .psd1 form only.'
            return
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

                Write-Host "Batch $Batch revived at phase '$($m.Phase)'; the watcher picks it up on the next tick."
                return
            }

            if ([string]::IsNullOrWhiteSpace($Album)) {
                throw "The retry command requires -Album <relative path> or -Batch <batch id>."
            }
            # BOTH counters, because they are deliberately in different files.
            #
            # Pull clears an album's counter by its bare RelPath on every successful pull,
            # and a retried album ALWAYS pulls -- the pull is a local copy out of failed\ --
            # so the quarantine budget has to be keyed apart from it or it would never be
            # reached. The cost of that separation is that an operator command clearing
            # only the first would restore the bytes, print "Restored ... for the next
            # batch", and leave the retry source still refusing the album.
            Clear-PnAttempt -Config $Config -Key $Album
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

            if ($restored) { Write-Host "Restored $Album to the staging folder for the next batch." }
            else           { Write-Host "Cleared counters for $Album; it will be picked up from /completed again." }
            return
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

            return [PSCustomObject]@{
                Enabled     = (Get-PnEnabled -Config $Config)
                Draining    = (Get-PnDrainRequested -Config $Config)
                BatchId     = $batchId
                Phase       = $phase
                Albums      = $albums
                Tracks      = $tracks
                Quarantined = $quarantined
                Ceded       = $ceded
                Failed      = $failed.Count
                Abandoned   = $abandoned.Count
                AbandonedBatches = $abandoned
            }
        }
    }
}
