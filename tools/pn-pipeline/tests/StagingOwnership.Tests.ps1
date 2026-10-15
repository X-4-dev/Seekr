<#
    RULE 2: NOTHING NO BATCH OWNS (2.53.0, spec 3.2). On 2026-10-14 a redeploy deleted the
    manifest of a batch still staged -- 737 albums, 4249 tracks, the only copies -- and the
    next batch treated the staging trees as its own: Stage moved the stray masters aside,
    ADD FOLDER re-mastered the stray inputs, Process counted them as its own outputs, and
    Housekeep would have deleted the lot. Files no batch owns are now a stop, never input.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-OwnConfig {
        $root = Join-Path $TestDrive ('o' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $cfg = @{
            Root = $root
            BatchesDir = (Join-Path $root 'batches'); FailedDir = (Join-Path $root 'failed')
            StateDir   = (Join-Path $root 'state');   LogDir    = (Join-Path $root 'logs')
            PnInputDir = (Join-Path $root 'in');      PnOutputDir = (Join-Path $root 'out')
            LocalCompletedRoot = (Join-Path $root 'completed'); LocalMusicDownloadRoot = (Join-Path $root 'dest')
            NtfyUrl = 'http://127.0.0.1:9/x'; LogRetentionDays = 30
            MaxTransientAttempts = 5; MaxQuarantineAttempts = 2
            BatchTargetTracks = 500; BatchMaxGB = 60; DiskMarginGB = 0
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir',
                         'LocalCompletedRoot','LocalMusicDownloadRoot')) {
            New-Item -ItemType Directory -Path $cfg[$k] -Force | Out-Null
        }
        return $cfg
    }

    function New-OwnAlbum {
        param([string]$RelPath, [string]$Source = 'default', [string]$Status = 'pending', [int]$TrackCount = 1)
        [PSCustomObject]@{ RelPath = $RelPath; Source = $Source; Status = $Status; TrackCount = $TrackCount
                           Bytes = 10; Committed = $true; ClaimSlot = $null; ClaimRelPath = $null }
    }

    function New-OwnManifest {
        param([string]$BatchId = 'B1', [string]$Phase = 'pulled', [object[]]$Albums = @())
        [PSCustomObject]@{ BatchId = $BatchId; Phase = $Phase; CreatedUtc = [datetime]::UtcNow.ToString('o')
                           Albums = @($Albums); SourceDown = @() }
    }

    function Add-File {
        param([string]$Path, [string]$Text = 'x')
        New-Item -ItemType Directory -Path (Split-Path -Parent $Path) -Force | Out-Null
        Set-Content -LiteralPath $Path -Value $Text -NoNewline
    }

    # Every file under both trees, with what would show a change.
    function Get-Snapshot {
        param([hashtable]$Config)
        @(foreach ($r in @($Config.PnInputDir, $Config.PnOutputDir)) {
            Get-ChildItem -LiteralPath $r -File -Recurse -Force | ForEach-Object {
                "$($_.FullName)|$($_.Length)|$($_.LastWriteTimeUtc.Ticks)" }
        }) | Sort-Object
    }

    function Save-Marker {
        param([hashtable]$Config, [object]$Manifest)
        Set-Content -LiteralPath (Join-Path $Config.PnInputDir '.pn-batch.json') `
                    -Value ($Manifest | ConvertTo-Json -Depth 5) -Encoding UTF8
    }
}

Describe 'Get-PnOwnershipStop' {
    It 'passes a batch whose inputs and outputs sit in its own album folders, any status' {
        $c = New-OwnConfig
        $m = New-OwnManifest -Albums @(
            (New-OwnAlbum -RelPath 'A\One'),
            (New-OwnAlbum -RelPath 'A\Two' -Source 'stack2' -Status 'quarantined'),
            (New-OwnAlbum -RelPath 'A\Three' -Status 'shipped'))
        Add-File (Join-Path $c.PnInputDir 'A\One\01.flac')
        Add-File (Join-Path $c.PnInputDir '_src_stack2\A\Two\01.mp3')
        Add-File (Join-Path $c.PnOutputDir 'A\Three\01_pn.mp3')
        Add-File (Join-Path $c.PnInputDir 'A\One\Scans\cover.jpg')     # not audio: not counted
        Save-Marker -Config $c -Manifest $m
        $r = InModuleScope PnPipeline -Parameters @{ c = $c; m = $m } { param($c, $m) Get-PnOwnershipStop -Config $c -Manifest $m }
        $r | Should -BeNullOrEmpty
    }

    It 'names stray input with no batch at all, and touches nothing' {
        $c = New-OwnConfig
        Add-File (Join-Path $c.PnInputDir '_src_downloader3\Lost\Album\01.flac')
        $before = Get-Snapshot -Config $c
        $r = InModuleScope PnPipeline -Parameters @{ c = $c } { param($c) Get-PnOwnershipStop -Config $c -Manifest $null }
        $r.Key     | Should -Be ('strays:' + (Join-Path $c.PnInputDir '_src_downloader3\Lost\Album'))
        $r.Message | Should -Match 'belong to no batch'
        $r.Message | Should -Match ([regex]::Escape('_src_downloader3\Lost\Album'))
        $r.Message | Should -Match 'pn-control start'
        Get-Snapshot -Config $c | Should -Be $before
    }

    It 'names stray output too' {
        $c = New-OwnConfig
        Add-File (Join-Path $c.PnOutputDir 'Old\Album\01_pn.mp3')
        $r = InModuleScope PnPipeline -Parameters @{ c = $c } { param($c) Get-PnOwnershipStop -Config $c -Manifest $null }
        $r.Key | Should -Be ('strays:' + (Join-Path $c.PnOutputDir 'Old\Album'))
    }

    It 'says the manifest is missing, and points at adopt, when a marker names a batch with none' {
        $c = New-OwnConfig
        $lost = New-OwnManifest -BatchId '2026-10-13T173000' -Albums @((New-OwnAlbum 'A\One'), (New-OwnAlbum 'A\Two'))
        Save-Marker -Config $c -Manifest $lost
        Add-File (Join-Path $c.PnInputDir 'A\One\01.flac')
        $r = InModuleScope PnPipeline -Parameters @{ c = $c } { param($c) Get-PnOwnershipStop -Config $c -Manifest $null }
        $r.Key     | Should -Be 'manifest-missing:2026-10-13T173000'
        $r.Message | Should -Match "Batch 2026-10-13T173000's manifest is missing; its 2 album\(s\) are still staged"
        $r.Message | Should -Match 'pn-pipeline\.ps1 adopt'
    }

    It 'names what the active batch does not own beside what it does' {
        $c = New-OwnConfig
        $m = New-OwnManifest -Albums @((New-OwnAlbum 'A\One'))
        Save-Marker -Config $c -Manifest $m
        Add-File (Join-Path $c.PnInputDir 'A\One\01.flac')
        Add-File (Join-Path $c.PnInputDir 'B\Stray\01.flac')
        $r = InModuleScope PnPipeline -Parameters @{ c = $c; m = $m } { param($c, $m) Get-PnOwnershipStop -Config $c -Manifest $m }
        $r.Message | Should -Match "Batch B1's staging folders also hold 1 folder\(s\) it does not own"
        $r.Message | Should -Match ([regex]::Escape('B\Stray'))
    }

    It 'does not let a disc folder below an owned album through' {
        $c = New-OwnConfig
        $m = New-OwnManifest -Albums @((New-OwnAlbum 'A\One'))
        Add-File (Join-Path $c.PnInputDir 'A\One\01.flac')
        Add-File (Join-Path $c.PnInputDir 'A\One\CD2\01.flac')
        $r = InModuleScope PnPipeline -Parameters @{ c = $c; m = $m } { param($c, $m) Get-PnOwnershipStop -Config $c -Manifest $m }
        $r.Key | Should -Be ('strays:' + (Join-Path $c.PnInputDir 'A\One\CD2'))
    }

    It 'stops, naming the folder, when part of a tree cannot be listed -- never reads it as clean' {
        # Review focus 4. Access denied and path-too-long both arrive as a non-terminating
        # error from the recursive listing; the mock produces one the same way.
        $c = New-OwnConfig
        $r = InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            Mock Get-ChildItem {
                Write-Error -Message 'Access to the path is denied.' -TargetObject 'C:\pn\in\Locked\Album'
            } -ParameterFilter { $Recurse }
            Get-PnOwnershipStop -Config $c -Manifest $null
        }
        $r.Key     | Should -Be 'strays:unlistable'
        $r.Message | Should -Match ([regex]::Escape('C:\pn\in\Locked\Album'))
        $r.Message | Should -Match 'Access to the path is denied'
    }

    It 'matches files to folders when the configured root is an 8.3 short name' {
        $c = New-OwnConfig
        $long = Join-Path $TestDrive 'Long Folder Name For Short'
        New-Item -ItemType Directory -Path $long -Force | Out-Null
        $short = (New-Object -ComObject Scripting.FileSystemObject).GetFolder($long).ShortPath
        $short | Should -Not -Be $long -Because 'this test needs 8.3 names on the TestDrive volume'
        $c.PnInputDir = $short
        $m = New-OwnManifest -Albums @((New-OwnAlbum 'A\One'))
        Add-File (Join-Path $long 'A\One\01.flac')
        $r = InModuleScope PnPipeline -Parameters @{ c = $c; m = $m } { param($c, $m) Get-PnOwnershipStop -Config $c -Manifest $m }
        $r | Should -BeNullOrEmpty
    }
}

Describe 'The gate and the staging trees' {
    It 'Assemble stops before claim maintenance when a stray is staged' {
        $c = New-OwnConfig
        Add-File (Join-Path $c.PnInputDir 'Lost\Album\01.flac')
        $r = InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            Mock Invoke-RestMethod { }
            Mock Invoke-PnClaimMaintenance { throw 'claim maintenance must not run' }
            $t = New-PnTransfer -Config $c -Kind 'Local'
            Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
        }
        $r.Outcome | Should -Be 'safety'
        $r.Key     | Should -Match '^strays:'
    }

    It 'the cycle holds a batch at its phase and Stage never runs' {
        $c = New-OwnConfig
        $m = New-OwnManifest -Phase 'pulled' -Albums @((New-OwnAlbum 'A\One'))
        Add-File (Join-Path $c.PnInputDir 'A\One\01.flac')
        Add-File (Join-Path $c.PnOutputDir 'Old\Album\01_pn.mp3')
        $r = InModuleScope PnPipeline -Parameters @{ c = $c; m = $m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            Mock Invoke-PnStagePhase { throw 'Stage must not run with a stray staged' }
            $res = Invoke-PnBatchCycle -Config $c -TransferSet ([PSCustomObject]@{}) -Worker ([PSCustomObject]@{}) -Manifest $m
            [PSCustomObject]@{ Res = $res; Stop = (Get-PnSafetyStop -Config $c); Phase = $m.Phase }
        }
        $r.Res.Outcome | Should -Be 'safety'
        $r.Stop.Key    | Should -Be ('strays:' + (Join-Path $c.PnOutputDir 'Old\Album'))
        $r.Phase       | Should -Be 'pulled'
    }

    It 'clears the stop, and says so, once the stray is gone' {
        $c = New-OwnConfig
        Add-File (Join-Path $c.PnInputDir 'Lost\Album\01.flac')
        $r = InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            Mock Invoke-RestMethod { }
            $g = Invoke-PnSafetyCheck -Config $c -Manifest $null
            $null = Set-PnSafetyStop -Config $c -Key $g.Key -Message $g.Message
            Remove-Item -LiteralPath (Join-Path $c.PnInputDir 'Lost') -Recurse -Force
            [PSCustomObject]@{ Second = (Invoke-PnSafetyCheck -Config $c -Manifest $null); Left = (Get-PnSafetyStop -Config $c) }
        }
        $r.Second | Should -BeNullOrEmpty
        $r.Left   | Should -BeNullOrEmpty
    }
}

Describe 'Invoke-PnStagePhase' {
    It 'leaves stray output where it is: the gate stops on it, Stage never moves it' {
        $c = New-OwnConfig
        Add-File (Join-Path $c.PnOutputDir 'Old\Album\01_pn.mp3')
        $m = New-OwnManifest -Albums @()
        InModuleScope PnPipeline -Parameters @{ c = $c; m = $m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            Invoke-PnStagePhase -Config $c -Manifest $m | Out-Null
        }
        Test-Path -LiteralPath (Join-Path $c.PnOutputDir 'Old\Album\01_pn.mp3') | Should -BeTrue
        @(Get-ChildItem -LiteralPath $c.FailedDir -Directory -Filter 'orphaned-output-*').Count | Should -Be 0
    }
}
