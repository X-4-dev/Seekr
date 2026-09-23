<#
    The source is Linux; the staging directory is Windows. Linux allows characters in a
    filename that Windows cannot represent AT ALL -- ':' and '?' are ordinary in album
    titles, and '|' appears in artist names. There is no local path for such an album, so
    it cannot be pulled, mastered or shipped.

    Found by running a real batch: with the walk's [IO.Path] bug fixed, the enumeration
    correctly returned 'AC|DC\Back in Black' and Pull then died on

        [System.IO.Path]::Combine($Config.PnInputDir, $a.RelPath)
        Exception calling "Combine" with "2" argument(s): "Illegal characters in path."

    which takes the WHOLE BATCH down, not just that album. So these are filtered out at
    selection: they never enter a manifest, and the operator is told once rather than every
    poll. Renaming at the source is the only real fix, and that is a human decision.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Test-PnStageableRelPath' {

    It 'accepts the album names this pipeline normally sees' {
        $r = InModuleScope PnPipeline {
            @('Artist\Album', 'Artist 1\Album One [2019]', 'Flat Single',
              "Guns N' Roses\Appetite", 'Sigur Rós\( )', 'Mr. Bungle\Disco Volante',
              'Artist\Vol..2', 'Artist\...And Justice') |
                ForEach-Object { Test-PnStageableRelPath -RelPath $_ }
        }
        @($r) | Should -Not -Contain $false
    }

    It 'rejects every character Windows forbids in a name' {
        $r = InModuleScope PnPipeline {
            @('AC|DC\Back in Black', 'A\02: Shoot to Thrill', 'A\Whats That?',
              'A\Star*', 'A\Less<Than', 'A\More>Than', 'A\Quote"Mark') |
                ForEach-Object { Test-PnStageableRelPath -RelPath $_ }
        }
        @($r) | Should -Not -Contain $true
    }

    It 'rejects a segment Windows would silently rewrite' {
        # Windows strips a trailing dot or space, so the directory it creates is not the
        # name we asked for -- and Ship would then push the wrong path back.
        $r = InModuleScope PnPipeline {
            @('Artist \Album', 'Artist.\Album', 'Artist\Album ', 'Artist\Album.') |
                ForEach-Object { Test-PnStageableRelPath -RelPath $_ }
        }
        @($r) | Should -Not -Contain $true
    }

    It 'rejects a reserved device name' {
        $r = InModuleScope PnPipeline {
            @('CON\Album', 'Artist\NUL', 'Artist\COM1', 'Artist\lpt9', 'Artist\aux.flac') |
                ForEach-Object { Test-PnStageableRelPath -RelPath $_ }
        }
        @($r) | Should -Not -Contain $true
    }

    It 'accepts a name that merely contains a reserved word' {
        $r = InModuleScope PnPipeline {
            @('Artist\Console', 'Artist\Aux Records', 'Nullify\Album') |
                ForEach-Object { Test-PnStageableRelPath -RelPath $_ }
        }
        @($r) | Should -Not -Contain $false
    }
}

Describe 'Selection drops what Windows cannot stage' {

    BeforeEach {
        $script:cfg = @{
            StateDir = (Join-Path $TestDrive ('s' + [guid]::NewGuid().ToString('n')))
            BatchTargetTracks = 500; BatchMaxGB = 60; MaxTransientAttempts = 3
        }
        New-Item -ItemType Directory -Path $script:cfg.StateDir -Force | Out-Null

        $script:albums = @(
            [PSCustomObject]@{ RelPath = 'Good\Album';          TrackCount = 2; Bytes = [long]10
                               LastWriteTime = (Get-Date).AddDays(-3) }
            [PSCustomObject]@{ RelPath = 'AC|DC\Back in Black'; TrackCount = 2; Bytes = [long]10
                               LastWriteTime = (Get-Date).AddDays(-2) }
            [PSCustomObject]@{ RelPath = 'Also\Fine';           TrackCount = 2; Bytes = [long]10
                               LastWriteTime = (Get-Date).AddDays(-1) }
        )
    }

    It 'keeps the good albums and reports the one it cannot stage' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; a = $script:albums } {
            param($c, $a)
            $t = [PSCustomObject]@{}
            $t | Add-Member ScriptMethod BeginSourceScan { }
            $t | Add-Member ScriptMethod EndSourceScan   { }
            $t | Add-Member ScriptMethod TryGetSourceInventory { [PSCustomObject]@{ Albums = $a } }.GetNewClosure()
            $t | Add-Member ScriptMethod ListUnitNames  { @() }
            $t | Add-Member ScriptMethod ListUnitAlbums { param($n) @() }
            Get-PnBatchSelection -Config $c -Transfer $t
        }
        (@($r.Units.Name) | Sort-Object) | Should -Be @('Also', 'Good')
        @($r.Unstageable) | Should -Be @('AC|DC\Back in Black')
    }

    It 'drops it on the walk as well, not only on the inventory' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; a = $script:albums } {
            param($c, $a)
            $t = [PSCustomObject]@{}
            $t | Add-Member ScriptMethod BeginSourceScan { }
            $t | Add-Member ScriptMethod EndSourceScan   { }
            $t | Add-Member ScriptMethod ListUnitNames { @('Good', 'AC|DC', 'Also') }
            $t | Add-Member ScriptMethod ListUnitAlbums {
                param($n)
                return @($this.All | Where-Object { (Get-PnUnitName -AlbumKey $_.RelPath) -eq $n })
            }
            $t | Add-Member NoteProperty All $a
            Get-PnBatchSelection -Config $c -Transfer $t
        }
        $r.Source | Should -Be 'walk'
        (@($r.Units.Name) | Sort-Object) | Should -Be @('Also', 'Good')
    }

    It 'does not fail the batch just because one album is unstageable' {
        # The whole point: an album nobody can stage costs that album, not the run.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg; a = $script:albums } {
            param($c, $a)
            $t = [PSCustomObject]@{}
            $t | Add-Member ScriptMethod BeginSourceScan { }
            $t | Add-Member ScriptMethod EndSourceScan   { }
            $t | Add-Member ScriptMethod TryGetSourceInventory { [PSCustomObject]@{ Albums = $a } }.GetNewClosure()
            $t | Add-Member ScriptMethod ListUnitNames  { @() }
            $t | Add-Member ScriptMethod ListUnitAlbums { param($n) @() }
            @(Get-PnBatchSelection -Config $c -Transfer $t).Units.Count
        }
        $r | Should -Be 2
    }
}

Describe 'Assemble says which albums it cannot stage' {

    It 'logs and alerts once, not on every poll' {
        $root = Join-Path $TestDrive ('as' + [guid]::NewGuid().ToString('n'))
        $cfg = @{
            Root = $root; BatchesDir = (Join-Path $root 'b'); FailedDir = (Join-Path $root 'f')
            StateDir = (Join-Path $root 's'); LogDir = (Join-Path $root 'l')
            PnInputDir = (Join-Path $root 'i'); PnOutputDir = (Join-Path $root 'o')
            BatchTargetTracks = 500; BatchMaxGB = 60; MaxTransientAttempts = 3
            DiskMarginGB = 0; NtfyUrl = 'http://127.0.0.1:9/x'
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $cfg[$k] -Force | Out-Null
        }

        InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $script:PnLastUnstageable = ''
            $t = [PSCustomObject]@{}
            $t | Add-Member ScriptMethod BeginSourceScan { }
            $t | Add-Member ScriptMethod EndSourceScan   { }
            $t | Add-Member ScriptMethod TryGetSourceInventory {
                [PSCustomObject]@{ Albums = @(
                    [PSCustomObject]@{ RelPath = 'AC|DC\Back in Black'; TrackCount = 2
                                       Bytes = [long]10; LastWriteTime = (Get-Date) }) }
            }
            $t | Add-Member ScriptMethod ListUnitNames  { @() }
            $t | Add-Member ScriptMethod ListUnitAlbums { param($n) @() }

            1..3 | ForEach-Object { [void](Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)) }
        }

        $log = @(Get-Content -LiteralPath (Join-Path $cfg.LogDir "pipeline-$(Get-Date -f yyyy-MM-dd).log"))
        @($log | Where-Object { $_ -match 'cannot be staged' }).Count | Should -Be 1
        ($log -join "`n") | Should -Match ([regex]::Escape('AC|DC\Back in Black'))
    }
}
