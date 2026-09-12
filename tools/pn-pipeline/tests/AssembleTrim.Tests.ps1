<#
    THE DISK TRIM MUST SAY SO, AND THE LINE MUST COUNT THE BATCH IT SHIPPED.

    Assemble selects against BatchTargetTracks/BatchMaxGB and then trims whole units off
    the tail until Test-PnDiskHeadroom passes. That trim wrote no line at all, and the
    completion line counted TRACKS from before it -- `$tracks` was measured above the trim
    loop while `$bytes` and the album count were measured below it. So one line reported
    two different batches, and the disk ceiling was invisible in both.

    MEASURED on the production box, 2026-09-11. The operator had set BatchTargetTracks =
    5000 / BatchMaxGB = 100 and every batch stopped near 3,000 tracks, which reads exactly
    like a hard-coded cap:

        log      2026-09-11T2245   264 album(s), 4046 track(s), 70.57GB
        manifest 2026-09-11T2245   264 albums,   2926 tracks,   70.57GB

    Albums and GB agreed because both are measured after the trim; the 1,120-track gap is
    the trim, reported by nothing else. C: had ~150GB free and both staging trees on it, so
    the real ceiling was (150 - 10) / 2 = ~70GB -- never BatchMaxGB, and never announced.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Assemble says when the disk, not the config, sized the batch' {

    BeforeEach {
        $script:root = Join-Path $TestDrive ('r' + [guid]::NewGuid().ToString('n'))
        New-Item -ItemType Directory -Path $script:root -Force | Out-Null
        $script:cfgPath = Join-Path $script:root 'config.psd1'
        # Limits deliberately far out of reach: nothing here may stop the batch except
        # the disk, so a batch that comes back short can only have been trimmed.
        @"
@{
    Root              = '$($script:root)\state'
    DownloadSession   = 'x'
    CompletedPath     = '/completed'
    MusicDownloadPath = '/music_download'
    PnExePath         = 'C:\Windows\System32\notepad.exe'
    PnInputDir        = '$($script:root)\in'
    PnOutputDir       = '$($script:root)\out'
    NtfyUrl           = 'http://127.0.0.1:9/x'
    BatchTargetTracks = 5000
    BatchMaxGB        = 100
    DiskMarginGB      = 2
}
"@ | Set-Content -LiteralPath $script:cfgPath -Encoding UTF8
    }

    # Four units, 10 tracks and 10GB each: 40 tracks / 40GB selected against a 5000-track,
    # 100GB budget. Input and output share a volume, so the batch needs 2x + 2GB free;
    # 50GB free therefore permits (50 - 2) / 2 = 24GB, which is two units.
    #
    # A SCRIPTBLOCK, not a function reference: `${function:...}` handed across
    # InModuleScope's -Parameters boundary arrives as something `&` refuses to invoke.
    BeforeAll {
        $script:mkTransfer = {
            $names = 1..4 | ForEach-Object { "Artist $_" }
            $t = [PSCustomObject]@{}
            $t | Add-Member ScriptMethod BeginSourceScan { }
            $t | Add-Member ScriptMethod EndSourceScan   { }
            $t | Add-Member ScriptMethod ListUnitNames { $names }.GetNewClosure()
            $t | Add-Member ScriptMethod ListUnitAlbums {
                param($n)
                @([PSCustomObject]@{
                    RelPath = "$n\Album"; TrackCount = 10
                    Bytes = [long]10GB; OldestWrite = (Get-Date) })
            }
            return $t
        }
    }

    It 'counts the tracks it SHIPPED, not the tracks it selected before trimming' {
        InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath; mk = $script:mkTransfer } {
            param($p, $mk)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            Mock Get-PnFreeBytes { return [long]50GB }

            $r = Invoke-PnAssemblePhase -Config $c -Transfer (& $mk) -Now (Get-Date)
            $r.Outcome | Should -Be 'ok'

            # The trim itself: two units survived, so twenty tracks did.
            $albums = @($r.Manifest.Albums)
            $albums.Count | Should -Be 2
            ([int](($albums | Measure-Object -Property TrackCount -Sum).Sum)) | Should -Be 20

            $log = Get-Content -LiteralPath ([IO.Path]::Combine($c.LogDir, "pipeline-$(Get-Date -f yyyy-MM-dd).log")) -Raw

            # The completion line must describe ONE batch. It used to say 40 track(s)
            # beside 2 album(s) and 20GB -- the selection's track count against the
            # shipped batch's albums and bytes.
            $log | Should -Match '2 album\(s\), 20 track\(s\), 20GB'
            # Anchored on the completion line's shape, not on '40 track(s)' anywhere: the
            # trim warning names the selection's 40 tracks on purpose, and must not be
            # read as the defect it exists to report.
            $log | Should -Not -Match 'album\(s\), 40 track\(s\)'
        }
    }

    It 'says out loud that disk headroom, not BatchMaxGB, sized the batch' {
        InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath; mk = $script:mkTransfer } {
            param($p, $mk)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            Mock Get-PnFreeBytes { return [long]50GB }

            Invoke-PnAssemblePhase -Config $c -Transfer (& $mk) -Now (Get-Date) | Out-Null

            $log = Get-Content -LiteralPath ([IO.Path]::Combine($c.LogDir, "pipeline-$(Get-Date -f yyyy-MM-dd).log")) -Raw

            # WARN, because a batch half the configured size is not a normal event -- and
            # naming both numbers is the whole point: the operator needs to see that the
            # limit they set is not the limit that applied.
            $log | Should -Match 'WARN'
            $log | Should -Match 'disk headroom trimmed'
            # What was dropped, and what actually bound.
            $log | Should -Match '2 unit\(s\)'
            $log | Should -Match '20 track\(s\)'
            $log | Should -Match 'BatchMaxGB'
        }
    }

    It 'stays silent about trimming when the disk was never the limit' {
        InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath; mk = $script:mkTransfer } {
            param($p, $mk)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            # Room for the whole 40GB selection twice over, plus margin.
            Mock Get-PnFreeBytes { return [long]200GB }

            $r = Invoke-PnAssemblePhase -Config $c -Transfer (& $mk) -Now (Get-Date)
            @($r.Manifest.Albums).Count | Should -Be 4

            $log = Get-Content -LiteralPath ([IO.Path]::Combine($c.LogDir, "pipeline-$(Get-Date -f yyyy-MM-dd).log")) -Raw
            $log | Should -Match '4 album\(s\), 40 track\(s\), 40GB'
            $log | Should -Not -Match 'disk headroom trimmed'
        }
    }
}
