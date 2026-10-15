<#
    THE DISK BRAKE, OUTSIDE PROCESS (2.53.0, spec 3.3). 10-07 filled C: by copying a whole
    batch into failed\, and PN's own log holds 59 'not enough space on the disk' events.
    Nothing watched free space after Assemble sized the batch. Below DiskBrakeGB the batch is
    held: nothing copied, moved or charged. It releases by itself at DiskBrakeGB + 5 GB.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
    $script:vol = (Split-Path -Path $TestDrive -Qualifier).ToUpperInvariant()

    function New-BrakeConfig {
        param([int]$DiskBrakeGB = 5, [switch]$NoBrakeKey)
        $root = Join-Path $TestDrive ('b' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $cfg = @{
            Root = $root
            BatchesDir = (Join-Path $root 'batches'); FailedDir = (Join-Path $root 'failed')
            StateDir   = (Join-Path $root 'state');   LogDir    = (Join-Path $root 'logs')
            PnInputDir = (Join-Path $root 'in');      PnOutputDir = (Join-Path $root 'out')
            LocalCompletedRoot = (Join-Path $root 'completed'); LocalMusicDownloadRoot = (Join-Path $root 'dest')
            NtfyUrl = 'http://127.0.0.1:9/x'; LogRetentionDays = 30
            MaxTransientAttempts = 5; MaxQuarantineAttempts = 2
            BatchTargetTracks = 500; BatchMaxGB = 60; DiskMarginGB = 0
            PnTempRoot = (Join-Path $root 'temp')
        }
        if (-not $NoBrakeKey) { $cfg['DiskBrakeGB'] = $DiskBrakeGB }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir',
                         'LocalCompletedRoot','LocalMusicDownloadRoot','PnTempRoot')) {
            New-Item -ItemType Directory -Path $cfg[$k] -Force | Out-Null
        }
        return $cfg
    }

    function Add-Album {
        param([string]$Root, [string]$RelPath, [int]$Bytes = 10)
        $d = Join-Path $Root $RelPath
        New-Item -ItemType Directory -Path $d -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $d '01.flac') -Value ('x' * $Bytes) -NoNewline
    }

    function Get-Alerts {
        param([hashtable]$Config)
        $p = Join-Path $Config.StateDir 'pending-alerts.txt'
        if (-not (Test-Path -LiteralPath $p)) { return @() }
        return @(Get-Content -LiteralPath $p)
    }
}

Describe 'Get-PnBrakeState' {
    It 'is off when DiskBrakeGB is absent (a hand-built config) or 0' {
        $r = InModuleScope PnPipeline -Parameters @{ a = (New-BrakeConfig -NoBrakeKey); z = (New-BrakeConfig -DiskBrakeGB 0) } {
            param($a, $z)
            Mock Get-PnFreeBytes { [long]1 }
            @((Get-PnBrakeState -Config $a).Enabled, (Get-PnBrakeState -Config $z).Enabled)
        }
        $r | Should -Be @($false, $false)
    }

    It 'is below the floor under DiskBrakeGB, and released only at DiskBrakeGB + 5' {
        $c = New-BrakeConfig -DiskBrakeGB 5
        $r = InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            $script:free = 0
            Mock Get-PnFreeBytes { [long]$script:free }
            foreach ($gb in @(4, 6, 10)) {
                $script:free = [long]($gb * 1GB)
                $s = Get-PnBrakeState -Config $c
                [PSCustomObject]@{ GB = $gb; Below = $s.Below; Released = $s.Released; Volume = $s.Volume }
            }
        }
        ($r | Where-Object GB -eq 4).Below     | Should -BeTrue
        ($r | Where-Object GB -eq 6).Below     | Should -BeFalse
        ($r | Where-Object GB -eq 6).Released  | Should -BeFalse
        ($r | Where-Object GB -eq 10).Released | Should -BeTrue
        ($r | Where-Object GB -eq 4).Volume    | Should -Be $script:vol
    }

    It 'treats free space it cannot read as below the floor, and says so once' {
        $c = New-BrakeConfig
        $below = InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            $script:PnBrakeUnreadableWarned = @{}
            Mock Get-PnFreeBytes { [long]0 }
            $a = (Get-PnBrakeState -Config $c).Below
            $b = (Get-PnBrakeState -Config $c).Below
            $a -and $b
        }
        $below | Should -BeTrue
        $log = Get-Content -Raw (Get-ChildItem $c.LogDir -Filter 'pipeline-*.log').FullName
        ([regex]::Matches($log, 'could not be read')).Count | Should -Be 1
    }
}

Describe 'Invoke-PnSafetyCheck and the brake' {
    It 'holds below the floor, stays held until floor + 5, then clears and says so' {
        $c = New-BrakeConfig -DiskBrakeGB 5
        $r = InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            Mock Invoke-RestMethod { }
            $script:free = [long](3GB)
            Mock Get-PnFreeBytes { [long]$script:free }
            $g1 = Invoke-PnSafetyCheck -Config $c -Manifest $null
            $null = Set-PnSafetyStop -Config $c -Key $g1.Key -Message $g1.Message
            $script:free = [long](6GB)
            $g2 = Invoke-PnSafetyCheck -Config $c -Manifest $null
            $script:free = [long](11GB)
            $g3 = Invoke-PnSafetyCheck -Config $c -Manifest $null
            [PSCustomObject]@{ G1 = $g1; G2 = $g2; G3 = $g3; Left = (Get-PnSafetyStop -Config $c) }
        }
        $r.G1.Outcome | Should -Be 'safety'
        $r.G1.Key     | Should -Be "brake:$($script:vol)"
        $r.G1.Message | Should -Match 'below DiskBrakeGB \(5GB\)'
        $r.G2.Outcome | Should -Be 'safety' -Because 'held until floor + 5 GB, not floor'
        $r.G3         | Should -BeNullOrEmpty
        $r.Left       | Should -BeNullOrEmpty
        @(Get-Alerts -Config $c)[-1] | Should -Match '^Cleared, resuming'
    }

    It 'stops the cycle before the phase runs' {
        $c = New-BrakeConfig
        $m = [PSCustomObject]@{ BatchId = 'B1'; Phase = 'pulled'; CreatedUtc = [datetime]::UtcNow.ToString('o'); Albums = @(); SourceDown = @() }
        $r = InModuleScope PnPipeline -Parameters @{ c = $c; m = $m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            Mock Get-PnFreeBytes { [long](1GB) }
            Mock Invoke-PnStagePhase { throw 'must not run under the brake' }
            Invoke-PnBatchCycle -Config $c -TransferSet ([PSCustomObject]@{}) -Worker ([PSCustomObject]@{}) -Manifest $m
        }
        $r.Outcome | Should -Be 'safety'
        $r.Message | Should -Match 'DiskBrakeGB'
    }
}

Describe 'Housekeep and the brake' {
    It 'lets Housekeep run below the floor -- it only deletes -- and leaves the brake stop in force' {
        $c = New-BrakeConfig -DiskBrakeGB 5
        $m = [PSCustomObject]@{ BatchId = 'B1'; Phase = 'shipped'; CreatedUtc = [datetime]::UtcNow.ToString('o'); Albums = @(); SourceDown = @() }
        $r = InModuleScope PnPipeline -Parameters @{ c = $c; m = $m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            Mock Get-PnFreeBytes { [long](1GB) }
            $null = Set-PnSafetyStop -Config $c -Key "brake:$((Get-PnBrakeState -Config $c).Volume)" -Message 'low'
            [PSCustomObject]@{ Gate = (Invoke-PnSafetyCheck -Config $c -Manifest $m); Left = (Get-PnSafetyStop -Config $c) }
        }
        $r.Gate     | Should -BeNullOrEmpty -Because 'Housekeep is what frees the space'
        $r.Left.Key | Should -Match '^brake:' -Because 'the disk is still low; the next braked check judges it'
    }
}

Describe 'Invoke-PnAssemblePhase and the brake' {
    It 'holds before claim maintenance runs' {
        $c = New-BrakeConfig
        $r = InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            Mock Invoke-RestMethod { }
            Mock Get-PnFreeBytes { [long](1GB) }
            Mock Invoke-PnClaimMaintenance { throw 'claim maintenance must not run under the brake' }
            $t = New-PnTransfer -Config $c -Kind 'Local'
            Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
        }
        $r.Outcome | Should -Be 'safety'
    }
}

Describe 'Pull and the brake' {
    It 'pulls nothing and throws a brake stop before a chunk when the volume is under the floor' {
        $c = New-BrakeConfig
        Add-Album -Root $c.LocalCompletedRoot -RelPath 'Artist\Album'
        $r = InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            Mock Invoke-RestMethod { }
            $script:free = [long](100GB)
            Mock Get-PnFreeBytes { [long]$script:free }
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            $script:free = [long](1GB)
            $err = $null
            try { Invoke-PnPullPhase -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null } catch { $err = $_ }
            [PSCustomObject]@{ Assembled = $a.Success; Safety = (ConvertFrom-PnSafetyError -ErrorRecord $err) }
        }
        $r.Assembled  | Should -BeTrue
        $r.Safety.Key | Should -Be "brake:$($script:vol)"
        @(Get-ChildItem -LiteralPath $c.PnInputDir -Recurse -File -Filter '*.flac').Count | Should -Be 0
        # Assemble moved the album into its claim slot (.pn-*); the source still holds it.
        @(Get-ChildItem -LiteralPath $c.LocalCompletedRoot -Recurse -File -Filter '01.flac').Count | Should -Be 1
    }

    It 'sizes a chunk on what it will write: an album already staged whole costs nothing' {
        # On a resume the batch itself fills the disk; a whole-chunk sum refused a pass that
        # writes nothing.
        $c = New-BrakeConfig
        $r = InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            Mock Invoke-RestMethod { }
            Mock Get-PnFreeBytes { [long](20GB) }
            Mock Get-PnClaimingTransfer { $null }
            $dir = Get-PnSourceStagePath -InputDir $c.PnInputDir -Source 'default' -RelPath 'Artist\Album'
            New-Item -ItemType Directory -Path $dir -Force | Out-Null
            Set-Content -LiteralPath (Join-Path $dir '01.flac') -Value 'xxxxxxxxxx' -NoNewline
            $m = [PSCustomObject]@{ BatchId = 'B1'; Phase = 'assembled'; CreatedUtc = [datetime]::UtcNow.ToString('o'); SourceDown = @()
                Albums = @([PSCustomObject]@{ RelPath = 'Artist\Album'; Source = 'default'; Status = 'pending'; TrackCount = 1
                                              Bytes = [long](50GB); Committed = $false }) }
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $err = $null
            try { Invoke-PnPullPhase -Config $c -Transfer $t -Manifest $m | Out-Null } catch { $err = $_ }
            ConvertFrom-PnSafetyError -ErrorRecord $err
        }
        $r | Should -BeNullOrEmpty -Because '20GB free less a 5GB floor holds a pass that writes 0 bytes'
    }
}

Describe 'Move-PnAlbumToFailed and the brake' {
    BeforeEach {
        $script:c = New-BrakeConfig
        Add-Album -Root $script:c.PnInputDir -RelPath 'A\B' -Bytes 100
        $script:m = [PSCustomObject]@{ BatchId = 'B1'; Phase = 'processed'; CreatedUtc = [datetime]::UtcNow.ToString('o'); SourceDown = @()
            Albums = @([PSCustomObject]@{ RelPath = 'A\B'; Source = 'default'; Status = 'pending'; TrackCount = 1; Bytes = 100; Committed = $true }) }
    }

    It 'completes the quarantine, leaving the outbox copy, when that copy no longer matches the saved one' {
        # PN may still be writing the output (Collect's still-open case): the copy lands, the
        # file grows, and the duplicate check refuses. That is not a safety stop.
        Add-Album -Root $script:c.PnOutputDir -RelPath 'A\B' -Bytes 50
        Rename-Item -LiteralPath (Join-Path $script:c.PnOutputDir 'A\B\01.flac') -NewName '01_pn.mp3'
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:c; m = $script:m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            Mock Get-PnFreeBytes { [long](100GB) }
            Mock Get-PnAlbumDeleteRefusal { "the kept copy lacks 1 audio file(s) this one holds, first '01_pn.mp3'" } -ParameterFilter { $Reason -eq 'Duplicate' }
            $err = $null
            try { Move-PnAlbumToFailed -Config $c -Manifest $m -RelPath 'A\B' -Source 'default' -Reason 'x' } catch { $err = $_ }
            $err
        }
        $r | Should -BeNullOrEmpty
        $script:m.Albums[0].Status | Should -Be 'quarantined'
        Test-Path -LiteralPath (Join-Path $script:c.PnOutputDir 'A\B\01_pn.mp3') | Should -BeTrue
        Test-Path -LiteralPath (Join-Path $script:c.FailedDir 'B1\A\B\input\01.flac') | Should -BeTrue
    }

    It 'copies nothing into failed\ when the volume is under the floor' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:c; m = $script:m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            Mock Get-PnFreeBytes { [long](1GB) }
            $err = $null
            try { Move-PnAlbumToFailed -Config $c -Manifest $m -RelPath 'A\B' -Source 'default' -Reason 'x' } catch { $err = $_ }
            ConvertFrom-PnSafetyError -ErrorRecord $err
        }
        $r.Key | Should -Be "brake:$($script:vol)"
        Test-Path -LiteralPath (Join-Path $script:c.FailedDir 'B1') | Should -BeFalse
        $script:m.Albums[0].Status | Should -Be 'pending'
    }

    It 'does not start a copy bigger than the free space above the floor, even with the brake off' {
        $script:c['DiskBrakeGB'] = 0
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:c; m = $script:m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            Mock Get-PnFreeBytes { [long]50 }
            $err = $null
            try { Move-PnAlbumToFailed -Config $c -Manifest $m -RelPath 'A\B' -Source 'default' -Reason 'x' } catch { $err = $_ }
            ConvertFrom-PnSafetyError -ErrorRecord $err
        }
        $r.Key     | Should -Be "room:$($script:vol)"
        $r.Message | Should -Match 'not started'
    }

    It 'keeps a copy refused for size in force past the gate: it clears when the phase completes, not at floor + 5' {
        # 10GB to copy, 12GB free, floor 5. Under the brake's key the gate cleared it at every
        # restart ("Cleared, resuming") and the copy threw it again: two alerts per watchdog cycle.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:c; m = $script:m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            Mock Get-PnFreeBytes { [long](12GB) }
            $err = $null
            try { Assert-PnBrakeRoom -Config $c -Bytes ([long](10GB)) -Path $c.FailedDir -What 'the copy' } catch { $err = $_ }
            $s = ConvertFrom-PnSafetyError -ErrorRecord $err
            $null = Set-PnSafetyStop -Config $c -Key $s.Key -Message $s.Message -Batch 'B1'
            $gate = Invoke-PnSafetyCheck -Config $c -Manifest $m
            [PSCustomObject]@{ Gate = $gate; Held = (Get-PnSafetyStop -Config $c) }
        }
        $r.Gate     | Should -BeNullOrEmpty -Because 'the brake itself is not on: 12GB is above the floor'
        $r.Held.Key | Should -Be "room:$($script:vol)"
    }
}

Describe 'DiskBrakeGB in the config' {
    It 'defaults to 5 and reloads live' {
        $root = Join-Path $TestDrive 'cfg-brake'
        $p = Join-Path $TestDrive 'cfg-brake.psd1'
        @"
@{
    Root = '$root'; DownloadSession = 'x'; CompletedPath = '/completed'; MusicDownloadPath = '/music_download'
    PnExePath = 'C:\nope.exe'; PnInputDir = '$(Join-Path $root 'in')'; PnOutputDir = '$(Join-Path $root 'out')'
    NtfyUrl = 'http://127.0.0.1:9/x'
}
"@ | Set-Content -Path $p -Encoding UTF8
        $r = InModuleScope PnPipeline -Parameters @{ p = $p } {
            param($p)
            [PSCustomObject]@{ Default = (Get-PnConfig -Path $p).DiskBrakeGB; Live = ($script:PnLiveConfigKeys -contains 'DiskBrakeGB') }
        }
        $r.Default | Should -Be 5
        $r.Live    | Should -BeTrue
    }
}
