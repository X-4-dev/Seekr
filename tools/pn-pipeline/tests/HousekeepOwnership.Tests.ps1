<#
    HOUSEKEEP DELETES WHAT THE BATCH OWNS, AND NOTHING ELSE (2.53.0, spec 3.1). It used to
    empty both staging trees wholesale. On 2026-10-14 those trees also held 737 albums of a
    batch whose manifest was lost -- the only copies -- and the next Housekeep would have
    deleted them. Each album now goes through Remove-PnAlbumFiles with the reason its status
    earns; anything left after that is a stop, never a delete.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-HoConfig {
        $root = Join-Path $TestDrive ('h' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $cfg = @{
            Root = $root
            BatchesDir = (Join-Path $root 'batches'); FailedDir = (Join-Path $root 'failed')
            StateDir   = (Join-Path $root 'state');   LogDir    = (Join-Path $root 'logs')
            PnInputDir = (Join-Path $root 'in');      PnOutputDir = (Join-Path $root 'out')
            PnTempRoot = (Join-Path $root 'temp')
            NtfyUrl = 'http://127.0.0.1:9/x'; LogRetentionDays = 30; StallTimeoutSeconds = 180
            MaxTransientAttempts = 5; MaxQuarantineAttempts = 2
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir','PnTempRoot')) {
            New-Item -ItemType Directory -Path $cfg[$k] -Force | Out-Null
        }
        return $cfg
    }

    function Add-File {
        param([string]$Path, [string]$Text = 'xxxxxxxxxx')
        New-Item -ItemType Directory -Path (Split-Path -Parent $Path) -Force | Out-Null
        Set-Content -LiteralPath $Path -Value $Text -NoNewline
    }

    function New-HoAlbum {
        param([string]$RelPath, [string]$Status, [string]$Source = 'default', [bool]$Committed = $true, [int]$TrackCount = 1)
        [PSCustomObject]@{ RelPath = $RelPath; Source = $Source; Status = $Status; TrackCount = $TrackCount
                           Bytes = 10; Committed = $Committed; ClaimSlot = $null; ClaimRelPath = $null }
    }

    function New-HoManifest {
        param([object[]]$Albums)
        [PSCustomObject]@{ BatchId = 'B1'; Phase = 'shipped'; CreatedUtc = [datetime]::UtcNow.ToString('o')
                           Albums = @($Albums); SourceDown = @(); Staged = $true }
    }

    # A batch with one of every leftover Housekeep meets.
    function New-HoBatch {
        param([hashtable]$Config)
        $in = $Config.PnInputDir; $out = $Config.PnOutputDir; $f = Join-Path $Config.FailedDir 'B1'
        Add-File "$in\A\Shipped\01.flac";  Add-File "$out\A\Shipped\01_pn.mp3"
        Add-File "$in\A\Quar\01.flac";     Add-File "$f\A\Quar\input\01.flac"
        New-Item -ItemType Directory -Path "$f\A\Quar\output" -Force | Out-Null
        # Its outbox copy could not be saved: PN held a file when it was quarantined.
        Add-File "$in\A\Held\01.flac";     Add-File "$out\A\Held\01_pn.mp3"
        Add-File "$f\A\Held\input\01.flac"
        New-Item -ItemType Directory -Path "$f\A\Held\output" -Force | Out-Null
        Add-File "$in\_src_s1\A\Ceded\01.flac"
        $m = New-HoManifest -Albums @(
            (New-HoAlbum 'A\Shipped' 'shipped'),
            (New-HoAlbum 'A\Quar' 'quarantined'),
            (New-HoAlbum 'A\Held' 'quarantined'),
            (New-HoAlbum 'A\GaveUp' 'quarantined' -Committed $false),
            (New-HoAlbum 'A\Ceded' 'ceded' -Source 's1' -Committed $false))
        InModuleScope PnPipeline -Parameters @{ c = $Config; m = $m } { param($c, $m) Save-PnManifest -Config $c -Manifest $m }
        return $m
    }

    function Get-Log { param([hashtable]$Config) @(Get-Content (Get-ChildItem $Config.LogDir -Filter 'pipeline-*.log').FullName) }
}

Describe 'Invoke-PnHousekeepPhase' {
    It 'clears every album by its own reason, leaves failed\ alone, and removes the marker last' {
        $c = New-HoConfig
        $m = New-HoBatch -Config $c
        Test-Path -LiteralPath (Join-Path $c.PnInputDir '.pn-batch.json') | Should -BeTrue
        $r = InModuleScope PnPipeline -Parameters @{ c = $c; m = $m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            Invoke-PnHousekeepPhase -Config $c -Manifest $m
        }
        $r.Success | Should -BeTrue
        @(Get-ChildItem -LiteralPath $c.PnInputDir  -Recurse -Force).Count | Should -Be 0
        @(Get-ChildItem -LiteralPath $c.PnOutputDir -Recurse -Force).Count | Should -Be 0
        Test-Path -LiteralPath (Join-Path $c.FailedDir 'B1\A\Quar\input\01.flac') | Should -BeTrue
        $log = Get-Log -Config $c
        $lastDelete = [array]::FindLastIndex([string[]]$log, [Predicate[string]]{ param($l) $l -match "`tdeleting '" })
        $marker     = [array]::FindIndex([string[]]$log, [Predicate[string]]{ param($l) $l -match 'removed the batch marker' })
        $marker | Should -BeGreaterThan $lastDelete
    }

    It 'clears a quarantined album whose outbox copy could not be saved, without stopping (review focus 2)' {
        $c = New-HoConfig
        $m = New-HoBatch -Config $c
        $r = InModuleScope PnPipeline -Parameters @{ c = $c; m = $m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            Invoke-PnHousekeepPhase -Config $c -Manifest $m
        }
        $r.Success | Should -BeTrue
        Test-Path -LiteralPath (Join-Path $c.PnOutputDir 'A\Held') | Should -BeFalse
        (Get-Log -Config $c) -join "`n" | Should -Match ([regex]::Escape("A\Held' (SuspectOutput)"))
    }

    It 'clears an album retry -Batch left quarantined with a short inbox copy that PN mastered' {
        $c = New-HoConfig
        Add-File (Join-Path $c.PnInputDir 'A\Short\01.flac')
        Add-File (Join-Path $c.PnOutputDir 'A\Short\01_pn.mp3')
        Add-File (Join-Path $c.FailedDir 'B1\A\Short\input\01.flac'); Add-File (Join-Path $c.FailedDir 'B1\A\Short\input\02.flac')
        $m = New-HoManifest -Albums @((New-HoAlbum 'A\Short' 'quarantined' -TrackCount 2))
        $r = InModuleScope PnPipeline -Parameters @{ c = $c; m = $m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            Invoke-PnHousekeepPhase -Config $c -Manifest $m
        }
        $r.Success | Should -BeTrue
        Test-Path -LiteralPath (Join-Path $c.PnOutputDir 'A\Short') | Should -BeFalse
        Test-Path -LiteralPath (Join-Path $c.PnInputDir 'A\Short') | Should -BeFalse
        @(Get-ChildItem -LiteralPath (Join-Path $c.FailedDir 'B1\A\Short\input') -File).Count | Should -Be 2 -Because 'the kept copy is untouched'
    }

    It 'does not stop on the marker''s own atomic-write temporary, and clears it' {
        $c = New-HoConfig
        $m = New-HoBatch -Config $c
        Set-Content -LiteralPath (Join-Path $c.PnInputDir '.pn-batch.json.tmp') -Value '{ "BatchId": "B1"'
        $r = InModuleScope PnPipeline -Parameters @{ c = $c; m = $m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            Invoke-PnHousekeepPhase -Config $c -Manifest $m
        }
        $r.Success | Should -BeTrue
        @(Get-ChildItem -LiteralPath $c.PnInputDir -Recurse -Force).Count | Should -Be 0
    }

    It 'deletes the batch''s own albums, leaves a stray exactly as it was, and stops' {
        $c = New-HoConfig
        $m = New-HoBatch -Config $c
        Add-File (Join-Path $c.PnInputDir 'Lost\Album\01.flac')
        $before = (Get-Item -LiteralPath (Join-Path $c.PnInputDir 'Lost\Album\01.flac')).LastWriteTimeUtc
        $r = InModuleScope PnPipeline -Parameters @{ c = $c; m = $m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            Invoke-PnHousekeepPhase -Config $c -Manifest $m
        }
        $r.Outcome | Should -Be 'safety'
        $r.Key     | Should -Be ('strays:' + (Join-Path $c.PnInputDir 'Lost\Album'))
        (Get-Item -LiteralPath (Join-Path $c.PnInputDir 'Lost\Album\01.flac')).LastWriteTimeUtc | Should -Be $before
        Test-Path -LiteralPath (Join-Path $c.PnInputDir 'A\Shipped') | Should -BeFalse
        Test-Path -LiteralPath (Join-Path $c.PnInputDir '.pn-batch.json') | Should -BeTrue -Because 'the marker goes only when the trees are empty'
        $m.Phase | Should -Be 'shipped'
    }

    It 'refuses a retry album''s staged copy once its failed\ entry is gone (review focus 1)' {
        $c = New-HoConfig
        Add-File (Join-Path $c.PnInputDir '_src_retry\A\Retry\01.flac')
        $m = New-HoManifest -Albums @((New-HoAlbum 'A\Retry' 'quarantined' -Source 'retry' -Committed $false))
        $r = InModuleScope PnPipeline -Parameters @{ c = $c; m = $m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            $err = $null
            try { Invoke-PnHousekeepPhase -Config $c -Manifest $m | Out-Null } catch { $err = $_ }
            ConvertFrom-PnSafetyError -ErrorRecord $err
        }
        $r.Key | Should -Be 'delete:Duplicate'
        Test-Path -LiteralPath (Join-Path $c.PnInputDir '_src_retry\A\Retry\01.flac') | Should -BeTrue
    }

    It 'stops, deleting nothing, when an album is still pending' {
        $c = New-HoConfig
        Add-File (Join-Path $c.PnInputDir 'A\Shipped\01.flac')
        Add-File (Join-Path $c.PnInputDir 'A\Pending\01.flac')
        $m = New-HoManifest -Albums @((New-HoAlbum 'A\Shipped' 'shipped'), (New-HoAlbum 'A\Pending' 'pending'))
        $r = InModuleScope PnPipeline -Parameters @{ c = $c; m = $m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            Invoke-PnHousekeepPhase -Config $c -Manifest $m
        }
        $r.Outcome | Should -Be 'safety'
        $r.Key     | Should -Be 'count:B1'
        Test-Path -LiteralPath (Join-Path $c.PnInputDir 'A\Shipped\01.flac') | Should -BeTrue
    }

    It 'judges an album nested in another album''s folder on its own reason first' {
        $c = New-HoConfig
        Add-File (Join-Path $c.PnInputDir 'A\Album\01.flac')
        Add-File (Join-Path $c.PnInputDir 'A\Album\CD2\01.flac')
        # The nested album's failed\ copy is missing its track: its own delete must refuse,
        # and refuse BEFORE the outer album's recursive delete could take the folder.
        New-Item -ItemType Directory -Path (Join-Path $c.FailedDir 'B1\A\Album\CD2\input')  -Force | Out-Null
        New-Item -ItemType Directory -Path (Join-Path $c.FailedDir 'B1\A\Album\CD2\output') -Force | Out-Null
        $m = New-HoManifest -Albums @((New-HoAlbum 'A\Album' 'shipped'), (New-HoAlbum 'A\Album\CD2' 'quarantined'))
        $r = InModuleScope PnPipeline -Parameters @{ c = $c; m = $m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            $err = $null
            try { Invoke-PnHousekeepPhase -Config $c -Manifest $m | Out-Null } catch { $err = $_ }
            ConvertFrom-PnSafetyError -ErrorRecord $err
        }
        $r.Key | Should -Be 'delete:Duplicate'
        Test-Path -LiteralPath (Join-Path $c.PnInputDir 'A\Album\CD2\01.flac') | Should -BeTrue
        Test-Path -LiteralPath (Join-Path $c.PnInputDir 'A\Album\01.flac')     | Should -BeTrue
    }
}
