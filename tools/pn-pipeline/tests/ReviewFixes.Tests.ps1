<#
    Four things a review of the SSH work turned up, none of them wrong answers -- all of
    them ways the pipeline does more work than it needs, or stops saying what it is doing.

      2. Assemble goes quiet again while the one-command inventory runs. This codebase
         deliberately fixed "Assemble is the ONE long phase that is entirely silent", and a
         measured 79.7s find on a large source put that straight back.
      3. The remote walk asks [IO.Path] about a POSIX filename, which throws for a name
         Windows forbids and Linux allows. One such file killed the whole enumeration.
      4. A worker rebuilds its session after EVERY failure. A batch of genuinely bad albums
         therefore pays a fresh handshake per album -- exactly what the pool removed.
      5. The attempt filter runs over every album in the source, hashing and stat-ing each
         one, on every tick, to answer a question that is almost always "no".
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Assemble reports the inventory it read' {

    It 'calls the progress callback on the inventory path, so a slow find is not silent' {
        $seen = New-Object System.Collections.ArrayList
        $t = [PSCustomObject]@{}
        $t | Add-Member ScriptMethod BeginSourceScan { }
        $t | Add-Member ScriptMethod EndSourceScan   { }
        $t | Add-Member ScriptMethod TryGetSourceInventory {
            return [PSCustomObject]@{ Albums = @(
                [PSCustomObject]@{ RelPath = 'A\One'; TrackCount = 3; Bytes = [long]100
                                   LastWriteTime = (Get-Date) }
                [PSCustomObject]@{ RelPath = 'B\Two'; TrackCount = 4; Bytes = [long]200
                                   LastWriteTime = (Get-Date) }) }
        }
        $t | Add-Member ScriptMethod ListUnitNames  { @() }
        $t | Add-Member ScriptMethod ListUnitAlbums { param($n) @() }

        $cfg = @{ StateDir = (Join-Path $TestDrive ('p' + [guid]::NewGuid().ToString('n')))
                  BatchTargetTracks = 500; BatchMaxGB = 60; MaxTransientAttempts = 3 }
        New-Item -ItemType Directory -Path $cfg.StateDir -Force | Out-Null

        $cb = { param($scanned, $units, $tracks, $bytes)
                [void]$seen.Add("$scanned/$units/$tracks/$bytes") }.GetNewClosure()

        InModuleScope PnPipeline -Parameters @{ c = $cfg; tt = $t; k = $cb } {
            param($c, $tt, $k); Get-PnBatchSelection -Config $c -Transfer $tt -OnProgress $k
        } | Out-Null

        @($seen).Count | Should -BeGreaterThan 0 -Because 'the inventory path must report too'
        @($seen)[0]    | Should -Be '2/2/7/300' -Because 'albums, units, tracks and bytes'
    }
}

Describe 'The remote walk survives a POSIX filename' {

    It 'does not ask [IO.Path] about a name Windows forbids' {
        # A colon, a tab or a '?' is legal on the server and illegal on Windows, and
        # [IO.Path]::GetExtension throws "Illegal characters in path" for it -- taking the
        # whole enumeration down over one file. Found while fixing the same bug in the
        # inventory parser; the walk still had it.
        $sess = [PSCustomObject]@{}
        $sess | Add-Member ScriptMethod ListDirectory {
            param($p)
            if ($p -eq '/completed/A') {
                return [PSCustomObject]@{ Files = @(
                    [PSCustomObject]@{ Name = 'Album'; IsDirectory = $true; Length = [long]0
                                       LastWriteTime = (Get-Date) }) }
            }
            return [PSCustomObject]@{ Files = @(
                [PSCustomObject]@{ Name = "Track: One?.flac"; IsDirectory = $false
                                   Length = [long]100; LastWriteTime = (Get-Date) }
                [PSCustomObject]@{ Name = "odd`tname.jpg"; IsDirectory = $false
                                   Length = [long]10; LastWriteTime = (Get-Date) }) }
        }
        $sess | Add-Member ScriptMethod Dispose { }

        $r = InModuleScope PnPipeline -Parameters @{ s = $sess } {
            param($s)
            $t = New-PnWinScpTransfer -Config @{
                SshHost = 'h'; SshUser = 'u'; SshPassword = 'p'; AcceptAnySshHostKey = $true
                CompletedPath = '/completed'; MusicDownloadPath = '/music_download' }
            $t | Add-Member ScriptMethod OpenSession { $this.F }.GetNewClosure() -Force
            $t | Add-Member NoteProperty F $s
            $t.ListUnitAlbums('A')
        }

        @($r).Count      | Should -Be 1
        $r[0].RelPath    | Should -Be 'A\Album'
        $r[0].TrackCount | Should -Be 1 -Because 'the .flac counts and the .jpg does not'
        $r[0].Bytes      | Should -Be 110
    }
}

Describe 'The worker pool bounds its session rebuilds' {

    It 'does not open a fresh session for every album that legitimately fails' {
        # A dead session and a bad album look identical from here, so a rebuild after a
        # failure is right -- but unbounded it means a batch of 80 bad albums pays 80
        # handshakes, which is precisely what the pool exists to avoid.
        $r = InModuleScope PnPipeline {
            $opens = New-Object 'System.Collections.Concurrent.ConcurrentQueue[object]'
            $mk = {
                param($ctx)
                $ctx.Enqueue('open')
                $s = [PSCustomObject]@{}
                $s | Add-Member ScriptMethod Dispose { } -PassThru
            }
            # Every album fails, and none of it is the session's fault.
            $items = 1..40 | ForEach-Object { [PSCustomObject]@{ RelPath = "A$_" } }
            $res = Invoke-PnParallelTransfer -Config @{ TransferWorkers = 1 } -Items $items `
                       -Work { param($session, $item) $false } -NewSession $mk -SessionContext $opens
            [PSCustomObject]@{ Opens = $opens.Count; Count = @($res).Count }
        }
        $r.Count | Should -Be 40
        $r.Opens | Should -BeLessThan 10 -Because '40 failures must not mean 40 handshakes'
    }

    It 'still rebuilds quickly enough to recover from a session that really did die' {
        # The first item kills the session; everything after it must still succeed.
        $r = InModuleScope PnPipeline {
            $state = [hashtable]::Synchronized(@{ Opens = 0 })
            $mk = {
                param($ctx)
                $ctx.Opens++
                $s = [PSCustomObject]@{ Gen = $ctx.Opens }
                $s | Add-Member ScriptMethod Dispose { } -PassThru
            }
            $items = 1..6 | ForEach-Object { [PSCustomObject]@{ RelPath = "A$_" } }
            # Only the very first session is bad.
            $res = Invoke-PnParallelTransfer -Config @{ TransferWorkers = 1 } -Items $items `
                       -Work { param($session, $item) return ($session.Gen -gt 1) } `
                       -NewSession $mk -SessionContext $state
            @($res | Where-Object { $_.Success }).Count
        }
        $r | Should -Be 5 -Because 'one album is lost to the dead session, the rest recover'
    }
}

Describe 'The attempt filter does not stat every album in the source' {

    It 'skips the per-album check entirely when nothing has ever failed' {
        # The common case by far. Each check is an MD5 plus a Test-Path, and the inventory
        # path runs it over the WHOLE source rather than just the units a walk would scan.
        $cfg = @{ StateDir = (Join-Path $TestDrive ('a' + [guid]::NewGuid().ToString('n')))
                  BatchTargetTracks = 500; BatchMaxGB = 60; MaxTransientAttempts = 3 }
        New-Item -ItemType Directory -Path $cfg.StateDir -Force | Out-Null

        $calls = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $script:pnChecks = 0
            Mock Test-PnAttemptExceeded { $script:pnChecks++; return $false }

            $t = [PSCustomObject]@{}
            $t | Add-Member ScriptMethod BeginSourceScan { }
            $t | Add-Member ScriptMethod EndSourceScan   { }
            $t | Add-Member ScriptMethod TryGetSourceInventory {
                return [PSCustomObject]@{ Albums = @(1..500 | ForEach-Object {
                    [PSCustomObject]@{ RelPath = "Artist $_\Album"; TrackCount = 1
                                       Bytes = [long]1; LastWriteTime = (Get-Date) } }) }
            }
            $t | Add-Member ScriptMethod ListUnitNames  { @() }
            $t | Add-Member ScriptMethod ListUnitAlbums { param($n) @() }

            [void](Get-PnBatchSelection -Config $c -Transfer $t)
            return $script:pnChecks
        }
        $calls | Should -Be 0 -Because 'an empty state directory answers for every album at once'
    }

    It 'still leaves out an album cooling off after a give-up' {
        $d = Join-Path $TestDrive ('b' + [guid]::NewGuid().ToString('n'))
        $cfg = @{ StateDir = (Join-Path $d 'state'); LogDir = (Join-Path $d 'logs')
                  BatchTargetTracks = 500; BatchMaxGB = 60; MaxTransientAttempts = 3 }
        New-Item -ItemType Directory -Path $cfg.StateDir -Force | Out-Null

        $names = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            # Against the RELEASE the fixture holds (1 track, 1 byte). A counter carrying
            # no release fingerprint belongs to no album and quarantines nothing, because
            # `Artist\Album` is not unique over time.
            $rel = Get-PnAlbumRelease -TrackCount 1 -Bytes ([long]1)
            # A give-up (2.51.0): a future NotBefore is what excludes it now, not a spent count.
            $null = Set-PnPullGiveUp -Config $c -Key 'Bad\Album' -Release $rel

            $t = [PSCustomObject]@{}
            $t | Add-Member ScriptMethod BeginSourceScan { }
            $t | Add-Member ScriptMethod EndSourceScan   { }
            $t | Add-Member ScriptMethod TryGetSourceInventory {
                return [PSCustomObject]@{ Albums = @(
                    [PSCustomObject]@{ RelPath = 'Bad\Album'; TrackCount = 1; Bytes = [long]1
                                       LastWriteTime = (Get-Date).AddDays(-30) }
                    [PSCustomObject]@{ RelPath = 'Fine\Album'; TrackCount = 1; Bytes = [long]1
                                       LastWriteTime = (Get-Date).AddDays(-1) }) }
            }
            $t | Add-Member ScriptMethod ListUnitNames  { @() }
            $t | Add-Member ScriptMethod ListUnitAlbums { param($n) @() }

            @((Get-PnBatchSelection -Config $c -Transfer $t).Units.Name)
        }
        @($names) | Should -Be @('Fine')
    }
}
