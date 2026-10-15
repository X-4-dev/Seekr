<#
    THE BATCH MARKER AND ADOPT (2.53.0, spec 3.6). On 2026-10-14 a redeploy replaced the code
    folder, Root was inside it, and the in-flight batch's manifest went with it. Its 737
    albums stayed in C:\pn\in, owned by nothing. The marker is the manifest written beside
    the files; `adopt` puts it back. It never builds a manifest from folder names: that
    cannot know which stack still holds a claim.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-MarkerConfig {
        $root = Join-Path $TestDrive ('m' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $cfg = @{
            Root = $root
            BatchesDir = (Join-Path $root 'batches'); FailedDir = (Join-Path $root 'failed')
            StateDir   = (Join-Path $root 'state');   LogDir    = (Join-Path $root 'logs')
            PnInputDir = (Join-Path $root 'in');      PnOutputDir = (Join-Path $root 'out')
            NtfyUrl = 'http://127.0.0.1:9/x'; LogRetentionDays = 30
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $cfg[$k] -Force | Out-Null
        }
        return $cfg
    }

    function New-MarkerManifest {
        param([string]$BatchId = 'B1', [string]$Phase = 'assembled')
        [PSCustomObject]@{ BatchId = $BatchId; Phase = $Phase; CreatedUtc = [datetime]::UtcNow.ToString('o'); SourceDown = @()
            Albums = @([PSCustomObject]@{ RelPath = 'A\One'; Source = 'default'; Status = 'pending'; TrackCount = 1
                                          Bytes = 10; Committed = $false; ClaimSlot = $null; ClaimRelPath = $null }) }
    }

    function Get-MarkerPath { param([hashtable]$Config) Join-Path $Config.PnInputDir '.pn-batch.json' }

    # A config FILE for the adopt command, whose Root and staging trees are $Config's.
    function Write-CommandConfig {
        param([hashtable]$Config)
        $p = Join-Path $TestDrive ('c' + [guid]::NewGuid().ToString('n').Substring(0, 8) + '.psd1')
        @"
@{
    Root = '$($Config.Root)'; DownloadSession = 'x'; CompletedPath = '/completed'; MusicDownloadPath = '/music_download'
    PnExePath = 'C:\nope.exe'; PnInputDir = '$($Config.PnInputDir)'; PnOutputDir = '$($Config.PnOutputDir)'
    NtfyUrl = 'http://127.0.0.1:9/x'; DiskBrakeGB = 0
}
"@ | Set-Content -Path $p -Encoding UTF8
        return $p
    }
}

Describe 'Save-PnManifest and the marker' {
    It 'writes no marker at Assemble' {
        $c = New-MarkerConfig
        InModuleScope PnPipeline -Parameters @{ c = $c; m = (New-MarkerManifest) } { param($c, $m) Save-PnManifest -Config $c -Manifest $m }
        Test-Path -LiteralPath (Get-MarkerPath $c) | Should -BeFalse
    }

    It 'writes the manifest beside the files once the batch has staged, byte for byte' {
        $c = New-MarkerConfig
        InModuleScope PnPipeline -Parameters @{ c = $c; m = (New-MarkerManifest) } {
            param($c, $m)
            Add-PnManifestProperty -Manifest $m -Name 'Staged' -Value $true
            Save-PnManifest -Config $c -Manifest $m
        }
        $marker   = Get-Content -Raw -LiteralPath (Get-MarkerPath $c)
        $manifest = Get-Content -Raw -LiteralPath (Join-Path $c.BatchesDir 'B1\manifest.json')
        $marker | Should -BeExactly $manifest
    }

    It 'keeps writing it at every later phase, and not at done' {
        $c = New-MarkerConfig
        $r = InModuleScope PnPipeline -Parameters @{ c = $c; m = (New-MarkerManifest -Phase 'staged') } {
            param($c, $m)
            Save-PnManifest -Config $c -Manifest $m
            $a = Test-Path -LiteralPath (Get-PnStagingMarkerPath -Config $c)
            Remove-Item -LiteralPath (Get-PnStagingMarkerPath -Config $c)
            $m.Phase = 'done'
            Save-PnManifest -Config $c -Manifest $m
            @($a, (Test-Path -LiteralPath (Get-PnStagingMarkerPath -Config $c)))
        }
        $r | Should -Be @($true, $false)
    }

    It 'never writes over another batch''s marker' {
        $c = New-MarkerConfig
        $other = (New-MarkerManifest -BatchId 'LOST' -Phase 'staged') | ConvertTo-Json -Depth 5
        Set-Content -LiteralPath (Get-MarkerPath $c) -Value $other -Encoding UTF8
        InModuleScope PnPipeline -Parameters @{ c = $c; m = (New-MarkerManifest -Phase 'staged') } { param($c, $m) Save-PnManifest -Config $c -Manifest $m }
        (Get-Content -Raw -LiteralPath (Get-MarkerPath $c)) | Should -Match '"BatchId":\s*"LOST"'
    }

    It 'replaces the marker of a batch that is done or abandoned, never one whose manifest is gone' {
        $c = New-MarkerConfig
        $r = InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            $old = [PSCustomObject]@{ BatchId = 'OLD'; Phase = 'staged'; CreatedUtc = [datetime]::UtcNow.ToString('o'); Albums = @(); SourceDown = @()
                                      Abandoned = $true; AbandonedReason = 'x'; Staged = $true }
            Save-PnManifest -Config $c -Manifest $old          # writes OLD's marker
            $m = [PSCustomObject]@{ BatchId = 'B1'; Phase = 'staged'; CreatedUtc = [datetime]::UtcNow.ToString('o'); Albums = @(); SourceDown = @(); Staged = $true }
            Save-PnManifest -Config $c -Manifest $m
            (Read-PnStagingMarker -Config $c).BatchId
        }
        $r | Should -Be 'B1' -Because 'an abandoned batch''s marker protects nothing'
    }

    It 'keeps Staged, BrakeFired and BrakeRedoneUtc across a save' {
        $c = New-MarkerConfig
        $r = InModuleScope PnPipeline -Parameters @{ c = $c; m = (New-MarkerManifest -Phase 'processed') } {
            param($c, $m)
            Add-PnManifestProperty -Manifest $m -Name 'Staged'         -Value $true
            Add-PnManifestProperty -Manifest $m -Name 'BrakeFired'     -Value $true
            Add-PnManifestProperty -Manifest $m -Name 'BrakeRedoneUtc' -Value '2026-10-14T10:00:00.0000000Z'
            Save-PnManifest -Config $c -Manifest $m
            Get-PnManifest -Config $c -BatchId 'B1'
        }
        $r.Staged         | Should -BeTrue
        $r.BrakeFired     | Should -BeTrue
        [string]$r.BrakeRedoneUtc | Should -Be '2026-10-14T10:00:00.0000000Z'
    }
}

Describe 'Pull starts the marker' {
    It 'marks the batch staged before its first chunk' {
        $c = New-MarkerConfig
        $c['LocalCompletedRoot'] = Join-Path $c.Root 'completed'
        $c['LocalMusicDownloadRoot'] = Join-Path $c.Root 'dest'
        $c['BatchTargetTracks'] = 500; $c['BatchMaxGB'] = 60; $c['DiskMarginGB'] = 0; $c['MaxTransientAttempts'] = 5
        $d = Join-Path $c.LocalCompletedRoot 'Artist\Album'
        New-Item -ItemType Directory -Path $d -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $d '01.flac') -Value 'x' -NoNewline
        New-Item -ItemType Directory -Path $c.LocalMusicDownloadRoot -Force | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            Mock Invoke-RestMethod { }
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $a = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            $atAssemble = Test-Path -LiteralPath (Get-PnStagingMarkerPath -Config $c)
            Invoke-PnPullPhase -Config $c -Transfer $t -Manifest $a.Manifest | Out-Null
            [PSCustomObject]@{ AtAssemble = $atAssemble; AfterPull = (Read-PnStagingMarker -Config $c).BatchId; Id = $a.Manifest.BatchId }
        }
        $r.AtAssemble | Should -BeFalse
        $r.AfterPull  | Should -Be $r.Id
    }
}

Describe 'pn-pipeline.ps1 adopt' {
    It 'restores the manifest exactly, logs the decision and names the phase' {
        $c = New-MarkerConfig
        $p = Write-CommandConfig -Config $c
        $json = (New-MarkerManifest -BatchId '2026-10-13T173000' -Phase 'staged') | ConvertTo-Json -Depth 5
        Set-Content -LiteralPath (Get-MarkerPath $c) -Value $json -Encoding UTF8 -NoNewline
        $r = Invoke-PnCommand -ConfigPath $p -Command adopt -Quiet
        $r.BatchId | Should -Be '2026-10-13T173000'
        $r.Phase   | Should -Be 'staged'
        (Get-Content -Raw -LiteralPath (Join-Path $c.BatchesDir '2026-10-13T173000\manifest.json')) | Should -BeExactly $json
        $log = Get-Content -Raw (Get-ChildItem $c.LogDir -Filter 'pipeline-*.log').FullName
        $log | Should -Match 'adopted batch 2026-10-13T173000'
    }

    It 'refuses with no marker' {
        $c = New-MarkerConfig
        $p = Write-CommandConfig -Config $c
        { Invoke-PnCommand -ConfigPath $p -Command adopt -Quiet } | Should -Throw '*no batch marker*'
    }

    It 'refuses when the batch already has a manifest' {
        $c = New-MarkerConfig
        $p = Write-CommandConfig -Config $c
        InModuleScope PnPipeline -Parameters @{ c = $c; m = (New-MarkerManifest -Phase 'staged') } { param($c, $m) Save-PnManifest -Config $c -Manifest $m }
        { Invoke-PnCommand -ConfigPath $p -Command adopt -Quiet } | Should -Throw '*already has a manifest*'
    }

    It 'refuses while another batch is active' {
        $c = New-MarkerConfig
        $p = Write-CommandConfig -Config $c
        InModuleScope PnPipeline -Parameters @{ c = $c; m = (New-MarkerManifest -BatchId 'ACTIVE' -Phase 'pulled') } {
            param($c, $m)
            Save-PnManifest -Config $c -Manifest $m
            Remove-Item -LiteralPath (Get-PnStagingMarkerPath -Config $c)
        }
        Set-Content -LiteralPath (Get-MarkerPath $c) -Value ((New-MarkerManifest -BatchId 'LOST' -Phase 'staged') | ConvertTo-Json -Depth 5)
        { Invoke-PnCommand -ConfigPath $p -Command adopt -Quiet } | Should -Throw '*ACTIVE is active*'
    }
}
