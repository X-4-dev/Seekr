<#
    What the progress file is allowed to claim.

    On 2026-08-26 progress.json read Done 530 / Total 530 and 28301544053 of 28301544053
    bytes for a Ship phase that had NOT shipped everything -- the operator's first read of
    the incident was "it finished shipping and then stopped", which is the opposite of
    what happened. Pull and Ship both handed the pool a callback that took ($done, $total,
    $item, $ok) and never looked at $ok, so a failed album advanced the bar by its full
    size exactly like a successful one. A bar that reaches 100% whether or not the work
    happened is not a progress bar.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Progress counts only what actually moved' {
    BeforeEach {
        $script:root      = Join-Path $TestDrive 'pipe'
        $script:completed = Join-Path $TestDrive 'completed'
        $script:musicDl   = Join-Path $TestDrive 'music_download'

        foreach ($d in @($script:root, $script:completed, $script:musicDl)) {
            if (Test-Path $d) { Remove-Item $d -Recurse -Force }
        }

        $script:cfg = @{
            Root                   = $script:root
            BatchesDir             = (Join-Path $script:root 'batches')
            FailedDir              = (Join-Path $script:root 'failed')
            StateDir               = (Join-Path $script:root 'state')
            LogDir                 = (Join-Path $script:root 'logs')
            PnInputDir             = (Join-Path $script:root '2process')
            PnOutputDir            = (Join-Path $script:root 'processed')
            LocalCompletedRoot     = $script:completed
            LocalMusicDownloadRoot = $script:musicDl
            BatchTargetTracks      = 500
            BatchMaxGB             = 60
            MaxTransientAttempts   = 5
            DiskMarginGB           = 0
            StallTimeoutSeconds    = 5
            PnBatchCeilingHours    = 1
            LogRetentionDays       = 30
            SummaryTime            = '08:00'
            NtfyUrl                = 'http://127.0.0.1:9/x'
            CleanEmptySourceDirs   = $true
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $script:cfg[$k] -Force | Out-Null
        }
        New-Item -ItemType Directory -Path $script:musicDl -Force | Out-Null

        # Two albums of very different sizes, so a bar that counted the failed one is
        # obvious rather than a rounding argument.
        foreach ($pair in @(@('Big', 4000), @('Small', 10))) {
            $dir = Join-Path $script:completed "Artist\$($pair[0])"
            New-Item -ItemType Directory -Path $dir -Force | Out-Null
            ('a' * $pair[1]) | Set-Content (Join-Path $dir '01.flac') -NoNewline
        }
    }

    It 'does not count an album Ship failed to push' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }

            $t = New-PnTransfer -Config $c -Kind 'Local'
            $w = New-PnWorker   -Config $c -Kind 'Mock'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            Invoke-PnPullPhase    -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            Invoke-PnStagePhase   -Config $c -Manifest $a.Manifest              | Out-Null
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $a.Manifest   | Out-Null
            Invoke-PnCollectPhase -Config $c -Manifest $a.Manifest              | Out-Null

            # The big album fails to push, the small one lands.
            $fake = [PSCustomObject]@{}
            $fake | Add-Member -MemberType ScriptMethod -Name PushAlbums -Value {
                param([object[]]$Items, [scriptblock]$OnItemDone)
                $n = 0
                $out = foreach ($i in @($Items)) {
                    $n++
                    $ok = ([string]$i.RelPath -notmatch 'Big')
                    if ($OnItemDone) { & $OnItemDone $n @($Items).Count $i $ok }
                    [PSCustomObject]@{ RelPath = $i.RelPath; Success = $ok }
                }
                return @($out)
            }

            Invoke-PnShipPhase -Config $c -Transfer $fake -Manifest $a.Manifest | Out-Null
        }

        $p = Get-Content (Join-Path $script:cfg.StateDir 'progress.json') -Raw | ConvertFrom-Json
        $p.Phase | Should -Be 'ship'
        # Two albums were attempted, one moved. The bar must say one.
        $p.Total     | Should -Be 2
        $p.Done      | Should -Be 1
        $p.BytesDone | Should -BeLessThan $p.BytesTotal
        $p.BytesDone | Should -BeGreaterThan 0
    }

    It 'does not count an album Pull failed to fetch' {
        InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Mock Invoke-RestMethod { }

            $real = New-PnTransfer -Config $c -Kind 'Local'
            $a    = Invoke-PnAssemblePhase -Config $c -Transfer $real -Now (Get-Date)

            $fake = [PSCustomObject]@{ Inner = $real }
            # Since 2.30.0 Assemble CLAIMS these albums through $real, and Pull refuses to
            # fetch a claimed album through a transfer that cannot reach its claim. Only the
            # TRANSFER is faked here, so every claim operation goes to the real Local seam.
            $fake | Add-Member -MemberType ScriptMethod -Name SupportsClaims -Value { $this.Inner.SupportsClaims() }
            $fake | Add-Member -MemberType ScriptMethod -Name SlotStates -Value {
                param($pName, $pBatch, $pItems) $this.Inner.SlotStates($pName, $pBatch, $pItems) }
            $fake | Add-Member -MemberType ScriptMethod -Name ClaimAlbums -Value {
                param($pName, $pToken, $pBatch, $pItems) $this.Inner.ClaimAlbums($pName, $pToken, $pBatch, $pItems) }
            $fake | Add-Member -MemberType ScriptMethod -Name CommitAlbums -Value {
                param($pName, $pBatch, $pSlots) $this.Inner.CommitAlbums($pName, $pBatch, $pSlots) }
            $fake | Add-Member -MemberType ScriptMethod -Name ReleaseAlbums -Value {
                param($pName, $pBatch, $pSlots, $pCap) $this.Inner.ReleaseAlbums($pName, $pBatch, $pSlots, $pCap) }
            $fake | Add-Member -MemberType ScriptMethod -Name FailAlbums -Value {
                param($pName, $pBatch, $pSlots) $this.Inner.FailAlbums($pName, $pBatch, $pSlots) }
            $fake | Add-Member -MemberType ScriptMethod -Name TouchClaim -Value {
                param($pName, $pBatch) $this.Inner.TouchClaim($pName, $pBatch) }
            $fake | Add-Member -MemberType ScriptMethod -Name CleanClaimBatch -Value {
                param($pName, $pBatch, $pDone, $pKeep, $pCap) $this.Inner.CleanClaimBatch($pName, $pBatch, $pDone, $pKeep, $pCap) }
            $fake | Add-Member -MemberType ScriptMethod -Name PullAlbums -Value {
                param([object[]]$Items, [scriptblock]$OnItemDone)
                $n = 0
                $out = foreach ($i in @($Items)) {
                    $n++
                    $ok = ([string]$i.RelPath -notmatch 'Big')
                    if ($OnItemDone) { & $OnItemDone $n @($Items).Count $i $ok }
                    [PSCustomObject]@{ RelPath = $i.RelPath; Success = $ok }
                }
                return @($out)
            }
            $fake | Add-Member -MemberType ScriptMethod -Name BeginSourceScan -Value { }
            $fake | Add-Member -MemberType ScriptMethod -Name EndSourceScan   -Value { }
            $fake | Add-Member -MemberType ScriptMethod -Name RemoveRemoteAlbums -Value {
                param([string[]]$RelPaths)
                $h = @{}; foreach ($r in $RelPaths) { $h[$r] = $true }; return $h
            }

            Invoke-PnPullPhase -Config $c -Transfer $fake -Manifest $a.Manifest | Out-Null
        }

        $p = Get-Content (Join-Path $script:cfg.StateDir 'progress.json') -Raw | ConvertFrom-Json
        $p.Phase     | Should -Be 'pull'
        $p.Total     | Should -Be 2
        $p.Done      | Should -Be 1
        $p.BytesDone | Should -BeLessThan $p.BytesTotal
    }
}
