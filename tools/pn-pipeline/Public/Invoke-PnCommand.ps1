function Invoke-PnCommand {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$ConfigPath,
        [Parameter(Mandatory)][ValidateSet('status','enable','disable','retry','drain','scan-hostkey')][string]$Command,
        [string]$Album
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
            $fp = Get-PnHostKeyFingerprint -Config $Config
            Write-Host ''
            Write-Host "Host key fingerprint for $($Config.SshHost):$($Config.SshPort)"
            Write-Host "  $fp"
            Write-Host ''
            Write-Host 'Verify this against the server itself before trusting it, then put it in'
            Write-Host "config.psd1 as:  SshHostKeyFingerprint = '$fp'"
            return
        }
        'retry' {
            if ([string]::IsNullOrWhiteSpace($Album)) {
                throw "The retry command requires -Album <relative path>."
            }
            Clear-PnAttempt -Config $Config -Key $Album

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
                $dest = [System.IO.Path]::Combine($Config.PnInputDir, $Album)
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

            $albums = 0; $tracks = 0; $quarantined = 0; $batchId = $null; $phase = $null
            if ($null -ne $m) {
                $batchId     = $m.BatchId
                $phase       = $m.Phase
                $albums      = @($m.Albums).Count
                $tracks      = [int](@($m.Albums | Measure-Object -Property TrackCount -Sum).Sum)
                $quarantined = @($m.Albums | Where-Object { $_.Status -eq 'quarantined' }).Count
            }

            return [PSCustomObject]@{
                Enabled     = (Get-PnEnabled -Config $Config)
                Draining    = (Get-PnDrainRequested -Config $Config)
                BatchId     = $batchId
                Phase       = $phase
                Albums      = $albums
                Tracks      = $tracks
                Quarantined = $quarantined
                Failed      = $failed.Count
            }
        }
    }
}
