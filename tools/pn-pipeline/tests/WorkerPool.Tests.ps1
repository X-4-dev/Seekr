<#
    Invoke-PnParallelTransfer used to create one [PowerShell] instance PER ITEM on a
    runspace pool, and the work block each caller supplied opened its own WinSCP session.
    So a 180-album batch opened 180 SSH sessions to move 180 albums, and Ship opened 180
    more -- a process spawn, a connect, a key exchange and an authentication apiece, all
    to move bytes that a session already open could have carried.

    It now starts N long-lived workers that share a queue, each holding ONE session for as
    long as it has items to take. Session count becomes a property of the POOL, not of the
    batch: 8 workers move 8 albums or 800 on 8 sessions.

    Two things that fall out of that and are tested here:

      * a worker holds its session for the whole batch, so a session that DIES stops being
        one failed album and starts being every album that worker would have taken. A
        worker therefore rebuilds its session after any failure, and steps aside when it
        cannot -- leaving its items for a worker that still has one.

      * the caller still gets exactly one result per item, even for items no worker ever
        managed to take. Pull reads that result to decide whether to delete the album from
        /completed; a missing result would read as "not pulled" only by luck.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Invoke-PnParallelTransfer session lifetime' {

    BeforeEach {
        # No WinSCP anywhere in these tests: the session factory is injected, so the pool
        # can be exercised on any machine and without a server.
        $script:cfg = @{ TransferWorkers = 3 }
    }

    It 'opens one session per worker, not one per item' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $opens = New-Object 'System.Collections.Concurrent.ConcurrentQueue[object]'
            $items = 1..9 | ForEach-Object { [PSCustomObject]@{ RelPath = "A$_" } }

            $mk = {
                param($ctx)
                $ctx.Enqueue('open')
                $s = [PSCustomObject]@{}
                $s | Add-Member ScriptMethod Dispose { } -PassThru
            }
            $work = { param($session, $item) $true }

            $res = Invoke-PnParallelTransfer -Config $c -Items $items -Work $work `
                       -NewSession $mk -SessionContext $opens
            [PSCustomObject]@{ Results = @($res); Opens = $opens.Count }
        }

        @($r.Results).Count | Should -Be 9
        @($r.Results | Where-Object { $_.Success }).Count | Should -Be 9
        $r.Opens | Should -Be 3 -Because 'three workers move nine items on three sessions'
    }

    It 'never opens more sessions than there are items' {
        $opens = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $opens = New-Object 'System.Collections.Concurrent.ConcurrentQueue[object]'
            $mk = {
                param($ctx)
                $ctx.Enqueue('open')
                $s = [PSCustomObject]@{}
                $s | Add-Member ScriptMethod Dispose { } -PassThru
            }
            [void](Invoke-PnParallelTransfer -Config $c `
                -Items @([PSCustomObject]@{ RelPath = 'only' }) `
                -Work { param($session, $item) $true } -NewSession $mk -SessionContext $opens)
            $opens.Count
        }
        $opens | Should -Be 1 -Because 'a one-album batch must not start three sessions'
    }

    It 'hands the work block the session its worker opened' {
        # The contract change: the work block no longer builds a session, it is given one.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $mk = {
                param($ctx)
                $s = [PSCustomObject]@{ Tag = 'real-session' }
                $s | Add-Member ScriptMethod Dispose { } -PassThru
            }
            $work = { param($session, $item) return ($session.Tag -eq 'real-session') }
            @(Invoke-PnParallelTransfer -Config $c -Items @(
                [PSCustomObject]@{ RelPath = 'a' }, [PSCustomObject]@{ RelPath = 'b' }
            ) -Work $work -NewSession $mk -SessionContext $null)
        }
        @($r).Count | Should -Be 2
        @($r | Where-Object { $_.Success }).Count | Should -Be 2
    }

    It 'rebuilds a worker session after a failure, so one bad album does not poison the rest' {
        # A worker keeps its session for the whole batch. If that session has died, every
        # remaining item it takes fails too -- silently, and attributed to the albums
        # rather than to the connection. One rebuild after any failure bounds that.
        $r = InModuleScope PnPipeline {
            $opens = New-Object 'System.Collections.Concurrent.ConcurrentQueue[object]'
            $mk = {
                param($ctx)
                $ctx.Enqueue('open')
                $s = [PSCustomObject]@{}
                $s | Add-Member ScriptMethod Dispose { } -PassThru
            }
            $work = { param($session, $item) return ($item.RelPath -ne 'bad') }

            # One worker, so the order the items are taken in is the order given.
            $res = Invoke-PnParallelTransfer -Config @{ TransferWorkers = 1 } -Items @(
                [PSCustomObject]@{ RelPath = 'first' }
                [PSCustomObject]@{ RelPath = 'bad' }
                [PSCustomObject]@{ RelPath = 'after' }
            ) -Work $work -NewSession $mk -SessionContext $opens
            [PSCustomObject]@{ Results = @($res); Opens = $opens.Count }
        }

        (@($r.Results) | Where-Object { $_.RelPath -eq 'bad'   }).Success | Should -BeFalse
        (@($r.Results) | Where-Object { $_.RelPath -eq 'after' }).Success | Should -BeTrue
        $r.Opens | Should -Be 2 -Because 'the failure costs one rebuild, not one per item'
    }

    It 'returns a failed result for every item when no session can be opened at all' {
        # The server is down. This must come back promptly with a verdict on every album,
        # not hang and not silently drop the items no worker could take -- Pull reads these
        # results to decide what to delete from /completed.
        $r = InModuleScope PnPipeline {
            $items = 1..5 | ForEach-Object { [PSCustomObject]@{ RelPath = "A$_" } }
            $mk    = { param($ctx) throw 'connection refused' }
            @(Invoke-PnParallelTransfer -Config @{ TransferWorkers = 2 } -Items $items `
                -Work { param($session, $item) $true } -NewSession $mk -SessionContext $null)
        }

        @($r).Count | Should -Be 5
        @($r | Where-Object { $_.Success }).Count | Should -Be 0
        (@($r.RelPath) | Sort-Object) | Should -Be @('A1','A2','A3','A4','A5')
    }

    It 'disposes every session it opened' {
        $disposed = InModuleScope PnPipeline {
            $log = New-Object 'System.Collections.Concurrent.ConcurrentQueue[object]'
            $mk = {
                param($ctx)
                $s = [PSCustomObject]@{ Log = $ctx }
                $s | Add-Member ScriptMethod Dispose { $this.Log.Enqueue('disposed') } -PassThru
            }
            [void](Invoke-PnParallelTransfer -Config @{ TransferWorkers = 3 } `
                -Items (1..6 | ForEach-Object { [PSCustomObject]@{ RelPath = "A$_" } }) `
                -Work { param($session, $item) $true } -NewSession $mk -SessionContext $log)
            $log.Count
        }
        $disposed | Should -Be 3
    }
}

Describe 'The pool with the real session factory' {

    It 'builds its session context from a saved-session config without throwing' {
        # Production may connect through a WinSCP saved session (DownloadSession) instead
        # of host/user/key, and the default factory branches on that. The live verification
        # against store5 exercises only the host/user/key branch, so this pins the other:
        # the pool must resolve the spec, reach the factory, and report every item as
        # FAILED when the session cannot be opened -- never throw, and never silently
        # return fewer results than items.
        $r = InModuleScope PnPipeline {
            $items = 1..3 | ForEach-Object { [PSCustomObject]@{ RelPath = "A$_" } }
            Invoke-PnParallelTransfer -Config @{
                TransferWorkers = 2
                DownloadSession = 'no-such-saved-session-exists'
            } -Items $items -Work { param($session, $item) $true }
        }
        @($r).Count | Should -Be 3
        @($r | Where-Object { $_.Success }).Count | Should -Be 0
        (@($r.RelPath) | Sort-Object) | Should -Be @('A1','A2','A3')
    }
}

Describe 'The work the pool actually runs' {
    <#
        The two real work blocks. They used to build their own session, so nothing could
        reach them without WinSCP and a server; now they are handed one, which makes them
        ordinary functions of a session and an item -- and testable with a fake.

        Worth testing precisely BECAUSE they are the halves that changed: a stale
        reference to the session variable they used to open would be invisible until a
        batch was already running.
    #>

    BeforeAll {
        # A session that writes what GetFiles would have downloaded and then reports the
        # remote listing the verification compares against.
        function New-TransferSession {
            param([hashtable]$Remote, [bool]$FailTransfer = $false, [string[]]$Existing = @())
            $s = [PSCustomObject]@{
                Remote   = $Remote           # name -> length, what the remote listing shows
                Fail     = $FailTransfer
                Existing = [System.Collections.ArrayList]@($Existing)
                Created  = (New-Object System.Collections.ArrayList)
                Put      = 0
                Disposed = 0
                ThrowOnCreate = ''
            }
            $s | Add-Member ScriptMethod GetFiles {
                param($src, $dst)
                # $dst is '<dir>\*'; drop the mask and write what the remote holds.
                $dir = Split-Path -Parent $dst
                if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
                foreach ($kv in $this.Remote.GetEnumerator()) {
                    Set-Content -LiteralPath ([IO.Path]::Combine($dir, $kv.Key)) `
                        -Value ('x' * $kv.Value) -NoNewline
                }
                return [PSCustomObject]@{ IsSuccess = (-not $this.Fail) }
            }
            $s | Add-Member ScriptMethod PutFiles {
                param($src, $dst)
                $this.Put++
                return [PSCustomObject]@{ IsSuccess = (-not $this.Fail) }
            }
            $s | Add-Member ScriptMethod ListDirectory {
                param($path)
                $files = @($this.Remote.GetEnumerator() | ForEach-Object {
                    [PSCustomObject]@{ Name = $_.Key; Length = [long]$_.Value; IsDirectory = $false } })
                return [PSCustomObject]@{ Files = $files }
            }
            $s | Add-Member ScriptMethod FileExists { param($p) return ($this.Existing -contains $p) }
            $s | Add-Member ScriptMethod CreateDirectory {
                param($p)
                [void]$this.Created.Add($p)
                if ($this.ThrowOnCreate -eq $p) { throw 'File exists' }
                [void]$this.Existing.Add($p)
            }
            $s | Add-Member ScriptMethod Dispose { $this.Disposed++ }
            return $s
        }
    }

    BeforeEach {
        $script:dest = Join-Path $TestDrive ('w' + [guid]::NewGuid().ToString('n'))
    }

    It 'pulls an album and verifies it name for name, size for size' {
        $s = New-TransferSession -Remote @{ '01.flac' = 5; 'cover.jpg' = 3 }
        $work = InModuleScope PnPipeline { Get-PnPullWork }
        $r = & $work $s ([PSCustomObject]@{ Remote = '/completed/A/Album'; LocalDir = $script:dest })

        # .Success, not the object. Since 2.17.0 a work block answers with
        # { Success; Reason } so a failure can name itself, and EVERY object is truthy --
        # `$r | Should -BeTrue` would now pass on a failed transfer.
        $r.Success | Should -BeTrue
        (Get-ChildItem -LiteralPath $script:dest -File).Count | Should -Be 2
        $s.Disposed | Should -Be 0 -Because 'the worker owns the session, not the work block'
    }

    It 'fails the pull when the remote holds a file the local copy does not' {
        $s = New-TransferSession -Remote @{ '01.flac' = 5 }
        $work = InModuleScope PnPipeline { Get-PnPullWork }

        # The download lands, then the remote listing grows a second file.
        $r = & $work $s ([PSCustomObject]@{ Remote = '/r'; LocalDir = $script:dest })
        $r.Success | Should -BeTrue

        $s2 = New-TransferSession -Remote @{ '01.flac' = 5 }
        $s2 | Add-Member ScriptMethod ListDirectory {
            param($path)
            return [PSCustomObject]@{ Files = @(
                [PSCustomObject]@{ Name = '01.flac'; Length = [long]5;  IsDirectory = $false }
                [PSCustomObject]@{ Name = '02.flac'; Length = [long]99; IsDirectory = $false }) }
        } -Force
        $d2 = Join-Path $TestDrive ('w' + [guid]::NewGuid().ToString('n'))
        $bad = & $work $s2 ([PSCustomObject]@{ Remote = '/r'; LocalDir = $d2 })
        $bad.Success | Should -BeFalse
        # The reason is the point of the object: a bare $false is what made the
        # 2026-08-27 ship loop undiagnosable from the log.
        $bad.Reason  | Should -Match 'remote has 2 file\(s\), local has 1'
    }

    It 'fails the pull when the transfer itself reported failure' {
        $s = New-TransferSession -Remote @{ '01.flac' = 5 } -FailTransfer $true
        $work = InModuleScope PnPipeline { Get-PnPullWork }
        $r = & $work $s ([PSCustomObject]@{ Remote = '/r'; LocalDir = $script:dest })
        $r.Success | Should -BeFalse
        $r.Reason  | Should -Match 'GetFiles failed'
    }

    It 'ships an album, creating the artist directory above it first' {
        New-Item -ItemType Directory -Path $script:dest -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $script:dest '01.flac') -Value 'xxxxx' -NoNewline

        $s = New-TransferSession -Remote @{ '01.flac' = 5 }
        $work = InModuleScope PnPipeline { Get-PnPushWork }
        $r = & $work $s ([PSCustomObject]@{
            Remote = '/music_download/A/Album'; LocalDir = $script:dest
            Ancestors = @('/music_download/A', '/music_download/A/Album') })

        $r.Success | Should -BeTrue
        @($s.Created) | Should -Be @('/music_download/A', '/music_download/A/Album')
        $s.Put        | Should -Be 1
        $s.Disposed   | Should -Be 0
    }

    It 'tolerates the sibling race, where another worker created the artist directory first' {
        # Two workers shipping albums by the same artist both find it missing and both try.
        New-Item -ItemType Directory -Path $script:dest -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $script:dest '01.flac') -Value 'xxxxx' -NoNewline

        $s = New-TransferSession -Remote @{ '01.flac' = 5 }
        $s.ThrowOnCreate = '/music_download/A'
        # The loser's CreateDirectory throws, and the directory is there anyway.
        $s | Add-Member ScriptMethod CreateDirectory {
            param($p)
            [void]$this.Created.Add($p)
            [void]$this.Existing.Add($p)          # the winner already made it
            if ($this.ThrowOnCreate -eq $p) { throw 'File exists' }
        } -Force

        $work = InModuleScope PnPipeline { Get-PnPushWork }
        (& $work $s ([PSCustomObject]@{
            Remote = '/music_download/A/Album'; LocalDir = $script:dest
            Ancestors = @('/music_download/A', '/music_download/A/Album') })).Success | Should -BeTrue
    }

    It 'fails the ship when an ancestor still is not there after trying to create it' {
        New-Item -ItemType Directory -Path $script:dest -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $script:dest '01.flac') -Value 'xxxxx' -NoNewline

        $s = New-TransferSession -Remote @{ '01.flac' = 5 }
        $s | Add-Member ScriptMethod CreateDirectory { param($p) throw 'Permission denied' } -Force

        $work = InModuleScope PnPipeline { Get-PnPushWork }
        $r = & $work $s ([PSCustomObject]@{
            Remote = '/music_download/A/Album'; LocalDir = $script:dest
            Ancestors = @('/music_download/A') })
        $r.Success | Should -BeFalse
        $r.Reason  | Should -Match "could not create the remote directory '/music_download/A'"
        $s.Put | Should -Be 0 -Because 'nothing may be uploaded into a directory that is not there'
    }
}

Describe 'Invoke-PnParallelTransfer ordering' {

    It 'takes the largest items first, so the tail is not one big album transferring alone' {
        # With equal-sized work the last album of a batch runs by itself at single-stream
        # speed while every other worker idles -- measured on this link at 5.0 MB/s against
        # 23.4 aggregate. Starting the big ones first lets the small ones fill in around
        # them.
        $order = InModuleScope PnPipeline {
            $taken = New-Object 'System.Collections.Concurrent.ConcurrentQueue[object]'
            $items = @(
                [PSCustomObject]@{ RelPath = 'small';  Bytes = [long]1MB }
                [PSCustomObject]@{ RelPath = 'huge';   Bytes = [long]900MB }
                [PSCustomObject]@{ RelPath = 'medium'; Bytes = [long]40MB }
            )
            $mk   = { param($ctx) $s = [PSCustomObject]@{ Log = $ctx }
                      $s | Add-Member ScriptMethod Dispose { } -PassThru }
            $work = { param($session, $item) $session.Log.Enqueue($item.RelPath); $true }

            # One worker: the order it takes items in IS the queue order.
            [void](Invoke-PnParallelTransfer -Config @{ TransferWorkers = 1 } -Items $items `
                -Work $work -NewSession $mk -SessionContext $taken)
            @($taken.ToArray())
        }
        @($order) | Should -Be @('huge', 'medium', 'small')
    }

    It 'leaves items in the order given when none of them carry a size' {
        # Sort-Object is not stable, so sorting a batch whose items all compare equal would
        # shuffle them for no reason. Ship's items have no Bytes until they are measured.
        $order = InModuleScope PnPipeline {
            $taken = New-Object 'System.Collections.Concurrent.ConcurrentQueue[object]'
            $items = 1..5 | ForEach-Object { [PSCustomObject]@{ RelPath = "A$_" } }
            $mk    = { param($ctx) $s = [PSCustomObject]@{ Log = $ctx }
                       $s | Add-Member ScriptMethod Dispose { } -PassThru }
            $work  = { param($session, $item) $session.Log.Enqueue($item.RelPath); $true }
            [void](Invoke-PnParallelTransfer -Config @{ TransferWorkers = 1 } -Items $items `
                -Work $work -NewSession $mk -SessionContext $taken)
            @($taken.ToArray())
        }
        @($order) | Should -Be @('A1','A2','A3','A4','A5')
    }
}
