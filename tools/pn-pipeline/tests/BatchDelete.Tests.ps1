<#
    Pull deletes each album from the source once its bytes are safely local. That was one
    RemoveFiles plus one FileExists per album, sequentially, on the watcher's thread --
    measured against a real server at 0.93s per album, 76.6s for an 82-album batch against
    20.2s of actual transfer. It is the slowest thing Pull does.

    One shell command deletes the lot, the same treatment Assemble's enumeration got. What
    makes this one different is that it is `rm -rf` on a remote server driven by paths out
    of a manifest, so the guard matters more than the speed:

      * every RelPath is checked BEFORE any command is composed, and one bad name sends the
        WHOLE batch down the per-album path rather than composing a command around it;
      * an empty RelPath would delete the source root itself, so it is rejected outright;
      * the verdict per album comes back by INDEX, never by parsing the path out of the
        output -- an album name can contain the separator, or a newline.

    And it stays a fast path with the per-album delete underneath it: a server with no
    shell still drains its source correctly, just slowly.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Test-PnSafeRelPath' {

    It 'accepts an ordinary album key' {
        InModuleScope PnPipeline { Test-PnSafeRelPath -RelPath 'Artist\Album' } | Should -BeTrue
    }

    It 'accepts the names this pipeline actually sees' {
        $r = InModuleScope PnPipeline {
            @('Artist 1\Album One [2019]', 'Flat Single', "Sigur Rós\\( )",
              "AC|DC\Back in Black", "Guns N' Roses\Appetite") |
                ForEach-Object { Test-PnSafeRelPath -RelPath $_ }
        }
        @($r) | Should -Not -Contain $false
    }

    It 'rejects an empty key, which would name the source root itself' {
        # rm -rf '<root>/' is the worst thing in this file. It must be impossible.
        $r = InModuleScope PnPipeline {
            @('', '   ', $null) | ForEach-Object { Test-PnSafeRelPath -RelPath $_ }
        }
        @($r) | Should -Not -Contain $true
    }

    It 'rejects any path that climbs out of the source' {
        $r = InModuleScope PnPipeline {
            @('..', '..\..\etc', 'Artist\..\..\etc', 'Artist/../../etc', 'Artist\..') |
                ForEach-Object { Test-PnSafeRelPath -RelPath $_ }
        }
        @($r) | Should -Not -Contain $true
    }

    It 'rejects an absolute path' {
        $r = InModuleScope PnPipeline {
            @('/etc', '\etc', '/', '\') | ForEach-Object { Test-PnSafeRelPath -RelPath $_ }
        }
        @($r) | Should -Not -Contain $true
    }

    It 'rejects a path made only of separators' {
        $r = InModuleScope PnPipeline {
            @('\\', '//', '\/') | ForEach-Object { Test-PnSafeRelPath -RelPath $_ }
        }
        @($r) | Should -Not -Contain $true
    }

    It 'accepts a name that merely contains dots' {
        # '..' is a SEGMENT, not a substring. 'Vol..2' and 'Mr. Bungle' are real names.
        $r = InModuleScope PnPipeline {
            @('Artist\Vol..2', 'Mr. Bungle\Disco Volante', 'Artist\...And Justice') |
                ForEach-Object { Test-PnSafeRelPath -RelPath $_ }
        }
        @($r) | Should -Not -Contain $false
    }
}

Describe 'Split-PnBatch' {
    <#
        Every assertion here exists because PowerShell unrolls a collection on output. A
        one-chunk result is a list holding ONE array, and returning that the obvious way
        hands the caller the array's 30 ITEMS instead -- so a batch of 30 albums became 30
        separate commands and the whole optimisation quietly did nothing.
    #>

    It 'keeps a short list as a single chunk' {
        $r = InModuleScope PnPipeline { Split-PnBatch -Items (1..30) -Size 40 }
        @($r).Count      | Should -Be 1
        @($r[0]).Count   | Should -Be 30
    }

    It 'splits a long list on the boundary' {
        $r = InModuleScope PnPipeline { Split-PnBatch -Items (1..100) -Size 40 }
        @($r).Count    | Should -Be 3
        @($r[0]).Count | Should -Be 40
        @($r[1]).Count | Should -Be 40
        @($r[2]).Count | Should -Be 20
    }

    It 'loses nothing across the split' {
        # Flattened by hand: piping the chunks would re-introduce exactly the unrolling
        # this function exists to control, and the test would prove nothing.
        $flat = InModuleScope PnPipeline {
            $acc = New-Object System.Collections.ArrayList
            foreach ($c in (Split-PnBatch -Items (1..97) -Size 40)) {
                foreach ($i in $c) { [void]$acc.Add($i) }
            }
            return ,$acc.ToArray()
        }
        @($flat).Count | Should -Be 97
        (@($flat) -join ',') | Should -Be ((1..97) -join ',')
    }

    It 'handles a single item and an empty list' {
        $one = InModuleScope PnPipeline { Split-PnBatch -Items @('x') -Size 40 }
        @($one).Count    | Should -Be 1
        @($one[0]).Count | Should -Be 1

        $none = InModuleScope PnPipeline { Split-PnBatch -Items @() -Size 40 }
        @($none).Count | Should -Be 0
    }
}

Describe 'RemoveRemoteAlbums on the WinSCP seam' {

    BeforeAll {
        function New-DeleteSession {
            param([int]$ChunkFailIndex = -1, [string[]]$Survives = @())
            $s = [PSCustomObject]@{
                Commands = (New-Object System.Collections.ArrayList)
                Survives = $Survives
                Removed  = (New-Object System.Collections.ArrayList)
            }
            $s | Add-Member ScriptMethod ExecuteCommand {
                param([string]$Cmd)
                [void]$this.Commands.Add($Cmd)
                # Pull the quoted paths back out in order, in the same order the command
                # lists them, and answer per index the way the real shell loop does.
                $paths = @([regex]::Matches($Cmd, "'((?:[^']|'\\\\'')*)'") |
                           ForEach-Object { $_.Groups[1].Value -replace "'\\''", "'" })
                # The command names each path twice (rm, then the verification loop).
                $half  = [int]($paths.Count / 2)
                $first = @($paths | Select-Object -First $half)
                $lines = @()
                for ($i = 0; $i -lt $first.Count; $i++) {
                    $leaf = ($first[$i] -split '/')[-1]
                    if ($this.Survives -contains $leaf) { $lines += ("LEFT|" + ($i + 1)) }
                    else { [void]$this.Removed.Add($first[$i]); $lines += ("GONE|" + ($i + 1)) }
                }
                return [PSCustomObject]@{ ExitCode = 0; ErrorOutput = ''; Output = ($lines -join "`n") }
            }
            $s | Add-Member ScriptMethod RemoveFiles { param($m) return $null }
            $s | Add-Member ScriptMethod FileExists  { param($p) return $false }
            $s | Add-Member ScriptMethod Dispose     { }
            return $s
        }

        function New-DeleteTransfer {
            param($Session)
            $t = InModuleScope PnPipeline {
                New-PnWinScpTransfer -Config @{
                    SshHost = 'h'; SshUser = 'u'; SshPassword = 'p'; AcceptAnySshHostKey = $true
                    CompletedPath = '/completed'; MusicDownloadPath = '/music_download' }
            }
            $t | Add-Member NoteProperty Opens 0
            $t | Add-Member NoteProperty FakeSess $Session
            $t | Add-Member ScriptMethod OpenSession { $this.Opens++; return $this.FakeSess } -Force
            return $t
        }
    }

    It 'deletes a whole batch in one command instead of one per album' {
        $sess = New-DeleteSession
        $t    = New-DeleteTransfer -Session $sess
        $rels = 1..30 | ForEach-Object { "Artist $_\Album" }

        $res = $t.RemoveRemoteAlbums([string[]]$rels)

        @($sess.Commands).Count | Should -Be 1 -Because '30 albums is one command, not 30 round trips'
        $res.Count | Should -Be 30
        @($res.Values | Where-Object { -not $_ }).Count | Should -Be 0
    }

    It 'reports per album, so one album that survived does not read as success' {
        $sess = New-DeleteSession -Survives @('Stuck')
        $t    = New-DeleteTransfer -Session $sess

        $res = $t.RemoveRemoteAlbums([string[]]@('Artist\One', 'Artist\Stuck', 'Artist\Two'))

        $res['Artist\One']   | Should -BeTrue
        $res['Artist\Two']   | Should -BeTrue
        $res['Artist\Stuck'] | Should -BeFalse -Because 'a delete that did not take must be reported'
    }

    It 'escapes an apostrophe rather than letting it end the shell argument' {
        $sess = New-DeleteSession
        $t    = New-DeleteTransfer -Session $sess
        [void]$t.RemoveRemoteAlbums([string[]]@("Guns N' Roses\Appetite"))
        @($sess.Commands)[0] | Should -Match ([regex]::Escape("Guns N'\'' Roses"))
    }

    It 'splits a large batch into several commands rather than one enormous one' {
        $sess = New-DeleteSession
        $t    = New-DeleteTransfer -Session $sess
        $rels = 1..180 | ForEach-Object { "Artist $_\Album Name That Is Reasonably Long [2019]" }

        $res = $t.RemoveRemoteAlbums([string[]]$rels)

        $res.Count | Should -Be 180
        @($sess.Commands).Count | Should -BeGreaterThan 1
        @($sess.Commands).Count | Should -BeLessThan 10 -Because '180 albums is a handful of commands, not 180'
        @($res.Values | Where-Object { -not $_ }).Count | Should -Be 0
    }

    It 'refuses the shell entirely when any one path fails the guard' {
        # One bad name must not be composed into a command with 81 good ones. The whole
        # batch drops to the per-album path, which does its own escaping and cannot be
        # made to name anything but the album it was given.
        $sess = New-DeleteSession
        $t    = New-DeleteTransfer -Session $sess
        InModuleScope PnPipeline { Add-Type -Path (Resolve-PnWinScpDll -Config @{}) -ErrorAction SilentlyContinue }

        $res = $t.RemoveRemoteAlbums([string[]]@('Artist\Good', '..\..\etc', 'Artist\Also Good'))

        @($sess.Commands).Count | Should -Be 0 -Because 'no rm -rf may be composed around a bad path'
        $res.Count | Should -Be 3
    }

    It 'falls back to the per-album delete on a server with no shell' {
        $sess = New-DeleteSession
        $t    = New-DeleteTransfer -Session $sess
        $t.NoRemoteShell = $true

        $res = $t.RemoveRemoteAlbums([string[]]@('Artist\One', 'Artist\Two'))

        @($sess.Commands).Count | Should -Be 0
        $res.Count | Should -Be 2
        $res['Artist\One'] | Should -BeTrue -Because 'FileExists says it is gone'
    }

    It 'falls back for anything the command did not report on' {
        # A truncated or garbled reply must not silently mark albums deleted.
        $sess = New-DeleteSession
        $t    = New-DeleteTransfer -Session $sess
        $sess | Add-Member ScriptMethod ExecuteCommand {
            param($Cmd)
            [void]$this.Commands.Add($Cmd)
            return [PSCustomObject]@{ ExitCode = 0; ErrorOutput = ''; Output = 'GONE|1' }
        } -Force

        $res = $t.RemoveRemoteAlbums([string[]]@('Artist\One', 'Artist\Two', 'Artist\Three'))

        $res.Count | Should -Be 3 -Because 'every album gets a verdict, one way or another'
    }

    It 'returns an empty result for an empty list without touching the server' {
        $sess = New-DeleteSession
        $t    = New-DeleteTransfer -Session $sess
        $res  = $t.RemoveRemoteAlbums([string[]]@())
        $res.Count | Should -Be 0
        $t.Opens   | Should -Be 0
    }

    It 'uses the pinned scan session when Pull has one open' {
        $sess = New-DeleteSession
        $t    = New-DeleteTransfer -Session $sess
        $t.BeginSourceScan()
        [void]$t.RemoveRemoteAlbums([string[]]@('Artist\One'))
        [void]$t.RemoveRemoteAlbums([string[]]@('Artist\Two'))
        $t.Opens | Should -Be 1
        $t.EndSourceScan()
    }
}
