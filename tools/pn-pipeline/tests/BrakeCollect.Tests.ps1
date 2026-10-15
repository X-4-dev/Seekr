<#
    COLLECT AND THE BRAKE (2.53.0, spec 3.3). An album short because the disk was full is not
    a bad album: a batch the brake fired in is treated like a licensing failure -- no strike,
    nothing to failed\ -- and rewound to Process once. A second short Collect without the
    brake follows the normal rules; with it, the batch is held.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-CollectConfig {
        $root = Join-Path $TestDrive ('k' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $cfg = @{
            Root = $root; BatchesDir = (Join-Path $root 'batches'); FailedDir = (Join-Path $root 'failed')
            StateDir = (Join-Path $root 'state'); LogDir = (Join-Path $root 'logs')
            PnInputDir = (Join-Path $root 'in'); PnOutputDir = (Join-Path $root 'out')
            NtfyUrl = 'http://127.0.0.1:9/x'; LogRetentionDays = 30; MaxTransientAttempts = 5; MaxQuarantineAttempts = 2
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $cfg[$k] -Force | Out-Null
        }
        return $cfg
    }

    function Add-File {
        param([string]$Path)
        New-Item -ItemType Directory -Path (Split-Path -Parent $Path) -Force | Out-Null
        Set-Content -LiteralPath $Path -Value 'xxxxxxxxxx' -NoNewline
    }

    # Three albums of two tracks: One mastered whole, Two half, Three not at all.
    function New-CollectBatch {
        param([hashtable]$Config, [bool]$BrakeFired = $true, [string]$RedoneUtc = '')
        foreach ($n in @('One', 'Two', 'Three')) { Add-File "$($Config.PnInputDir)\A\$n\01.flac"; Add-File "$($Config.PnInputDir)\A\$n\02.flac" }
        Add-File "$($Config.PnOutputDir)\A\One\01_pn.mp3"; Add-File "$($Config.PnOutputDir)\A\One\02_pn.mp3"
        Add-File "$($Config.PnOutputDir)\A\Two\01_pn.mp3"
        $m = [PSCustomObject]@{ BatchId = 'B1'; Phase = 'processed'; CreatedUtc = [datetime]::UtcNow.ToString('o'); SourceDown = @()
            Staged = $true; BrakeFired = $BrakeFired; BrakeRedoneUtc = $RedoneUtc
            Albums = @(foreach ($n in @('One', 'Two', 'Three')) {
                [PSCustomObject]@{ RelPath = "A\$n"; Source = 'default'; Status = 'pending'; TrackCount = 2; Bytes = 20; Committed = $true } }) }
        InModuleScope PnPipeline -Parameters @{ c = $Config; m = $m } { param($c, $m) Save-PnManifest -Config $c -Manifest $m }
        return $m
    }

    function Invoke-Collect {
        param([hashtable]$Config, [object]$Manifest, [object]$DiskFullUtc = $null)
        InModuleScope PnPipeline -Parameters @{ c = $Config; m = $Manifest; d = $DiskFullUtc } {
            param($c, $m, $d)
            Mock Invoke-RestMethod { }
            $script:diskFullUtc = $d
            Mock Get-PnAppFailureIndex { [PSCustomObject]@{ Files = @{}; Licensing = $false; Read = $true; DiskFullLastUtc = $script:diskFullUtc } }
            Invoke-PnCollectPhase -Config $c -Manifest $m
        }
    }
}

Describe 'Invoke-PnCollectPhase in a batch the brake fired in' {
    It 'charges nothing and rewinds to Process, once' {
        $c = New-CollectConfig
        $m = New-CollectBatch -Config $c
        InModuleScope PnPipeline -Parameters @{ c = $c } { param($c) Set-PnBrakeRecord -Config $c -BatchId 'B1' -Paused $false -Volume 'C:' }
        $r = Invoke-Collect -Config $c -Manifest $m
        $r.Success | Should -BeTrue
        $m.Phase   | Should -Be 'staged'
        [string]$m.BrakeRedoneUtc | Should -Match '^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+Z$'
        $m.BrakeFired | Should -BeFalse
        @(Get-ChildItem -LiteralPath $c.FailedDir -Recurse -Force).Count | Should -Be 0 -Because 'nothing is quarantined'
        @(Get-ChildItem -LiteralPath $c.StateDir -Filter 'attempts-*').Count | Should -Be 0 -Because 'no strike is charged'
        Test-Path -LiteralPath (Join-Path $c.PnOutputDir 'A\Two') | Should -BeFalse -Because 'a short album''s output is mastered again from scratch'
        Test-Path -LiteralPath (Join-Path $c.PnOutputDir 'A\One\02_pn.mp3') | Should -BeTrue
        Test-Path -LiteralPath (Join-Path $c.StateDir 'brake.json') | Should -BeFalse
    }

    It 'holds the batch, charging nothing, when the brake fired again after its one redo' {
        $c = New-CollectConfig
        $m = New-CollectBatch -Config $c -RedoneUtc ([datetime]::UtcNow.AddHours(-2).ToString('o'))
        $r = Invoke-Collect -Config $c -Manifest $m
        $r.Outcome | Should -Be 'safety'
        $r.Key     | Should -Be 'brake-short:B1'
        @(Get-ChildItem -LiteralPath $c.FailedDir -Recurse -Force).Count | Should -Be 0
        Test-Path -LiteralPath (Join-Path $c.PnOutputDir 'A\Two\01_pn.mp3') | Should -BeTrue
        @($m.Albums | Where-Object { $_.PSObject.Properties['RedoOutput'] -and $_.RedoOutput }).Count | Should -Be 2
    }

    It 'follows the normal rules on a second short Collect without the brake' {
        $c = New-CollectConfig
        $m = New-CollectBatch -Config $c -BrakeFired $false -RedoneUtc ([datetime]::UtcNow.AddHours(-2).ToString('o'))
        $r = Invoke-Collect -Config $c -Manifest $m
        $r.Success | Should -BeTrue
        @($m.Albums | Where-Object Status -eq 'quarantined').Count | Should -Be 2
        Test-Path -LiteralPath (Join-Path $c.FailedDir 'B1\A\Two\input\01.flac') | Should -BeTrue
    }

    It 'treats PN''s own disk-full event as the brake' {
        $c = New-CollectConfig
        $m = New-CollectBatch -Config $c -BrakeFired $false
        $r = Invoke-Collect -Config $c -Manifest $m -DiskFullUtc ([datetime]::UtcNow)
        $r.Success | Should -BeTrue
        $m.Phase   | Should -Be 'staged'
        @(Get-ChildItem -LiteralPath $c.FailedDir -Recurse -Force).Count | Should -Be 0
    }

    It 'does not count a disk-full event from before the last redo again' {
        $c = New-CollectConfig
        $m = New-CollectBatch -Config $c -BrakeFired $false -RedoneUtc ([datetime]::UtcNow.ToString('o'))
        $r = Invoke-Collect -Config $c -Manifest $m -DiskFullUtc ([datetime]::UtcNow.AddHours(-1))
        $r.Success | Should -BeTrue
        $m.Phase   | Should -Be 'collected'
        @($m.Albums | Where-Object Status -eq 'quarantined').Count | Should -Be 2
    }

    It 'reads a BrakeRedoneUtc that arrived as a [datetime] in its own zone, not as a zoneless string' {
        # ConvertFrom-Json on PowerShell 7 hands back a UTC-kind [datetime]; [string] of it drops
        # the kind, the text is read as LOCAL, and the redo moves by the UTC offset -- so on a
        # box east of UTC an older disk-full event counted again. (Unseen on a UTC box.)
        $c = New-CollectConfig
        $m = New-CollectBatch -Config $c -BrakeFired $false
        $redone = [datetime]::UtcNow.AddMinutes(-30)
        $m.BrakeRedoneUtc = $redone
        $r = Invoke-Collect -Config $c -Manifest $m -DiskFullUtc $redone.AddMinutes(-20)
        $r.Success | Should -BeTrue
        $m.Phase   | Should -Be 'collected' -Because 'the disk-full event is from before the redo'
    }

    It 'only clears the record when nothing came back short' {
        $c = New-CollectConfig
        $m = New-CollectBatch -Config $c
        Add-File "$($c.PnOutputDir)\A\Two\02_pn.mp3"
        Add-File "$($c.PnOutputDir)\A\Three\01_pn.mp3"; Add-File "$($c.PnOutputDir)\A\Three\02_pn.mp3"
        InModuleScope PnPipeline -Parameters @{ c = $c } { param($c) Set-PnBrakeRecord -Config $c -BatchId 'B1' -Paused $false -Volume 'C:' }
        $r = Invoke-Collect -Config $c -Manifest $m
        $r.Success | Should -BeTrue
        $m.Phase   | Should -Be 'collected'
        Test-Path -LiteralPath (Join-Path $c.StateDir 'brake.json') | Should -BeFalse
    }
}

Describe 'retry -Batch and the brake' {
    It 'starts the brake''s bookkeeping again' {
        $c = New-CollectConfig
        $m = New-CollectBatch -Config $c -RedoneUtc ([datetime]::UtcNow.ToString('o'))
        InModuleScope PnPipeline -Parameters @{ c = $c } { param($c) Set-PnBrakeRecord -Config $c -BatchId 'B1' -Paused $false -Volume 'C:' }
        $p = Join-Path $TestDrive ('r' + [guid]::NewGuid().ToString('n').Substring(0, 8) + '.psd1')
        @"
@{
    Root = '$($c.Root)'; DownloadSession = 'x'; CompletedPath = '/completed'; MusicDownloadPath = '/music_download'
    PnExePath = 'C:\nope.exe'; PnInputDir = '$($c.PnInputDir)'; PnOutputDir = '$($c.PnOutputDir)'
    NtfyUrl = 'http://127.0.0.1:9/x'; DiskBrakeGB = 0
}
"@ | Set-Content -Path $p -Encoding UTF8
        Invoke-PnCommand -ConfigPath $p -Command retry -Batch 'B1' -Quiet | Out-Null
        $after = InModuleScope PnPipeline -Parameters @{ c = $c } { param($c) Get-PnManifest -Config $c -BatchId 'B1' }
        $after.BrakeFired | Should -BeFalse
        [string]$after.BrakeRedoneUtc | Should -Be ''
        $after.Phase | Should -Be 'staged'
        Test-Path -LiteralPath (Join-Path $c.StateDir 'brake.json') | Should -BeFalse
    }
}
