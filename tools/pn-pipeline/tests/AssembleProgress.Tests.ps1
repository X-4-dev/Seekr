<#
    Assemble is the one long phase that used to be entirely silent. Enumerating the
    backlog costs an SFTP round trip per top-level entry, so on a real source it can run
    for many minutes -- and until it finished there was no log line, no manifest and no
    batch. An operator watching `status` saw "Enabled / BatchId (none)" throughout, which
    looks exactly like a watcher doing nothing.

    These pin the feedback: a line on entry, throttled progress while it runs, and the
    existing completion line.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Assemble reports what it is doing' {

    BeforeEach {
        $script:root = Join-Path $TestDrive ('r' + [guid]::NewGuid().ToString('n'))
        New-Item -ItemType Directory -Path $script:root -Force | Out-Null
        $script:cfgPath = Join-Path $script:root 'config.psd1'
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
    BatchTargetTracks = 4
    BatchMaxGB        = 100
}
"@ | Set-Content -LiteralPath $script:cfgPath -Encoding UTF8
    }

    It 'logs an entry line naming the source before it starts enumerating' {
        InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c

            # A transfer that yields nothing: Assemble must STILL have announced itself.
            $t = [PSCustomObject]@{}
            $t | Add-Member ScriptMethod BeginSourceScan { }
            $t | Add-Member ScriptMethod EndSourceScan   { }
            $t | Add-Member ScriptMethod ListUnitNames  { @() }
            $t | Add-Member ScriptMethod ListUnitAlbums { param($n) @() }

            $r = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            $r.Outcome | Should -Be 'idle'

            $log = Get-Content -LiteralPath ([IO.Path]::Combine($c.LogDir, "pipeline-$(Get-Date -f yyyy-MM-dd).log")) -Raw
            $log | Should -Match 'enumerating /completed'
            $log | Should -Match 'target 4 track\(s\)'
        }
    }

    It 'logs throttled progress while enumerating' {
        InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c

            # Drop the throttle so every entry reports, instead of waiting 30s.
            $script:PnAssembleProgressSeconds = 0

            $names = 1..5 | ForEach-Object { "Artist $_" }
            $t = [PSCustomObject]@{}
            $t | Add-Member ScriptMethod BeginSourceScan { }
            $t | Add-Member ScriptMethod EndSourceScan   { }
            $t | Add-Member ScriptMethod ListUnitNames { $names }.GetNewClosure()
            $t | Add-Member ScriptMethod ListUnitAlbums {
                param($n)
                @([PSCustomObject]@{ RelPath = "$n\Album"; TrackCount = 1; Bytes = 1024; OldestWrite = (Get-Date) })
            }

            $r = Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
            $script:PnAssembleProgressSeconds = 30

            $r.Success | Should -BeTrue

            $log = @(Get-Content -LiteralPath ([IO.Path]::Combine($c.LogDir, "pipeline-$(Get-Date -f yyyy-MM-dd).log")))
            $scan = @($log | Where-Object { $_ -match 'scanning:' })
            $scan.Count | Should -BeGreaterThan 0 -Because 'a long enumeration must report progress, not run silently'
            ($scan -join "`n") | Should -Match 'entr\(ies\) checked'
            ($scan -join "`n") | Should -Match 'track\(s\)'
        }
    }

    It 'names the enumeration route once, not on every tick' {
        # Assemble runs every poll interval, and on an empty source that is forever. The
        # loop already logs 'idle' only on TRANSITION for exactly this reason; a route line
        # on every tick would put the noise straight back.
        InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            $script:PnLastAssembleRoute = ''

            $t = [PSCustomObject]@{}
            $t | Add-Member ScriptMethod BeginSourceScan { }
            $t | Add-Member ScriptMethod EndSourceScan   { }
            $t | Add-Member ScriptMethod TryGetSourceInventory { [PSCustomObject]@{ Albums = @() } }
            $t | Add-Member ScriptMethod ListUnitNames  { @() }
            $t | Add-Member ScriptMethod ListUnitAlbums { param($n) @() }

            1..3 | ForEach-Object { [void](Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)) }

            $log = @(Get-Content -LiteralPath ([IO.Path]::Combine($c.LogDir, "pipeline-$(Get-Date -f yyyy-MM-dd).log")))
            @($log | Where-Object { $_ -match 'one command' }).Count | Should -Be 1
        }
    }

    It 'says so when the source stops answering the one-command listing' {
        # The regression that would otherwise hide: the fast path quietly stops working and
        # every batch goes back to hundreds of round trips with nothing to show for it.
        InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            $script:PnLastAssembleRoute = ''

            $t = [PSCustomObject]@{ Ok = $true }
            $t | Add-Member ScriptMethod BeginSourceScan { }
            $t | Add-Member ScriptMethod EndSourceScan   { }
            $t | Add-Member ScriptMethod TryGetSourceInventory {
                if (-not $this.Ok) { return $null }
                return [PSCustomObject]@{ Albums = @() }
            }
            $t | Add-Member ScriptMethod ListUnitNames  { @() }
            $t | Add-Member ScriptMethod ListUnitAlbums { param($n) @() }

            [void](Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date))
            $t.Ok = $false
            [void](Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date))
            [void](Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date))

            $log = @(Get-Content -LiteralPath ([IO.Path]::Combine($c.LogDir, "pipeline-$(Get-Date -f yyyy-MM-dd).log")))
            @($log | Where-Object { $_ -match 'one command' }).Count      | Should -Be 1
            @($log | Where-Object { $_ -match 'directory by directory' }).Count | Should -Be 1
        }
    }

    It 'stays quiet when enumeration is fast enough not to need progress' {
        InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c

            # Default 30s throttle: a handful of instant entries must not spam the log.
            $names = 1..5 | ForEach-Object { "Artist $_" }
            $t = [PSCustomObject]@{}
            $t | Add-Member ScriptMethod BeginSourceScan { }
            $t | Add-Member ScriptMethod EndSourceScan   { }
            $t | Add-Member ScriptMethod ListUnitNames { $names }.GetNewClosure()
            $t | Add-Member ScriptMethod ListUnitAlbums {
                param($n)
                @([PSCustomObject]@{ RelPath = "$n\Album"; TrackCount = 1; Bytes = 1024; OldestWrite = (Get-Date) })
            }

            [void](Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date))

            $log = @(Get-Content -LiteralPath ([IO.Path]::Combine($c.LogDir, "pipeline-$(Get-Date -f yyyy-MM-dd).log")))
            @($log | Where-Object { $_ -match 'scanning:' }).Count | Should -Be 0
        }
    }
}
