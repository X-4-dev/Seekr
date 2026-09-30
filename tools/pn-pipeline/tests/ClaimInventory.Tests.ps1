<#
    Claimed albums are invisible to every reader PN has (spec I3). The sweep is the trap:
    `-prune` is IGNORED when -depth is in effect and -delete implies -depth, so a pruned
    sweep would still descend into .pn-claim and delete slot scaffolding out from under
    another box's claim command.
#>

BeforeDiscovery {
    . "$PSScriptRoot\ClaimTestHelpers.ps1"
    $script:NoBash = ($null -eq (Get-PnTestBash))
}

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
    . "$PSScriptRoot\ClaimTestHelpers.ps1"
    $script:Bash = Get-PnTestBash
}

Describe 'Command strings' {
    It 'the inventory prunes .pn-* before it tags files' {
        $cmd = InModuleScope PnPipeline { Get-PnSourceInventoryCommand -Root '/completed' }
        $cmd | Should -Match ([regex]::Escape("-path '/completed/.pn-*' -prune -o"))
    }

    It 'the sweep excludes .pn-* by path test, NOT by -prune' {
        $cmd = InModuleScope PnPipeline { Get-PnSweepCommand -Root '/completed' }
        $cmd | Should -Match ([regex]::Escape("! -path '/completed/.pn-*' ! -path '/completed/.pn-*/*'"))
        $cmd | Should -Not -Match '-prune'
    }
}

Describe 'Executed in bash' -Skip:$script:NoBash {
    BeforeEach {
        $script:win  = Join-Path $TestDrive ('r' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $script:root = ConvertTo-PnMsysPath -Path $script:win
        New-PnTestAlbum -Path (Join-Path $script:win 'Artist\Album')
        New-PnTestAlbum -Path (Join-Path $script:win '.pn-claim\pnA\B1\a0001')
        New-PnTestAlbum -Path (Join-Path $script:win '.pn-failed\2026-09-13\pnA+B1+a0002')
        New-Item -ItemType Directory -Path (Join-Path $script:win '.pn-claim\pnA\B1\.committed\a0003') -Force | Out-Null
        New-Item -ItemType Directory -Path (Join-Path $script:win 'Empty\Shell') -Force | Out-Null
        $script:sess = New-PnBashSession -Bash $script:Bash
    }

    It 'lists only the unclaimed album, and counts no claimed files' {
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root } { param($r) Get-PnSourceInventoryCommand -Root $r }
        $out = $script:sess.ExecuteCommand($cmd).Output
        $albums = @(InModuleScope PnPipeline -Parameters @{ o = $out; r = $script:root } {
            param($o, $r) ConvertFrom-PnFindAggregate -Output $o -Root $r })
        @($albums).Count | Should -Be 1
        $albums[0].RelPath | Should -Be 'Artist\Album'
        $out | Should -Match 'PN_FILES 2'
    }

    It 'keeps a slow command talking, and never lets a tick into its rows' {
        # MEASURED 2026-09-30 on a storagebox at load ~190: the listing's find ran 115-120s
        # server-side, and awk prints nothing until END, so WinSCP heard nothing for 30s,
        # reported "Host is not communicating" and gave up at ~95s. The ticks keep the
        # channel talking; the rows are held until the ticker has stopped, so a tick can
        # never land inside one (awk writes in blocks).
        $body = "sleep 3; for i in `$(seq 1 2000); do printf '%d|1|1.0|/r/A%d\n' `$i `$i; done; echo 'PN_FILES 2000'; echo PN_OK"
        $cmd  = InModuleScope PnPipeline -Parameters @{ b = $body } { param($b) Get-PnKeepAliveCommand -Body $b -TickSeconds 1 }
        # The harness sends stderr to /dev/null; this puts it in a file we can read instead.
        $errWin = Join-Path $TestDrive 'keepalive.err'
        $r    = $script:sess.ExecuteCommand("{ $cmd`n} 2>'$(ConvertTo-PnMsysPath -Path $errWin)'")
        $r | Add-Member NoteProperty ErrorOutput ([IO.File]::ReadAllText($errWin)) -Force
        $lines = @(([string]$r.Output) -split "`r?`n" | Where-Object { $_ })
        $ticks = @($lines | Where-Object { $_ -eq 'PN_TICK' })
        $ticks.Count | Should -BeGreaterOrEqual 2 -Because 'a 3s command with a 1s tick must be heard from'
        $firstRow = [array]::IndexOf($lines, '1|1|1.0|/r/A1')
        $lastTick = [array]::LastIndexOf($lines, 'PN_TICK')
        $lastTick | Should -BeLessThan $firstRow -Because 'every tick comes before the first row'
        @($lines | Where-Object { $_ -match '^\d+\|1\|1\.0\|/r/A\d+$' }).Count | Should -Be 2000 -Because 'no row is damaged'
        $lines[-2] | Should -Be 'PN_FILES 2000'
        $lines[-1] | Should -Be 'PN_OK'
        ([string]$r.ErrorOutput).Trim() | Should -Be '' -Because 'a killed ticker must not print "Terminated", which Assemble logs as a WARN'
    }

    It 'Invoke-PnShellCommand hands back the reply without its ticks, and says how many there were' {
        $body = "sleep 3; echo 'WON|1'; echo PN_OK"
        $r = InModuleScope PnPipeline -Parameters @{ s = $script:sess; b = $body } {
            param($s, $b) Invoke-PnShellCommand -Session $s -Command $b -TickSeconds 1 }
        $r.Ticks | Should -BeGreaterOrEqual 2
        ([string]$r.Output) | Should -Not -Match 'PN_TICK' -Because 'no parser downstream ever sees one'
        @(([string]$r.Output) -split "`r?`n" | Where-Object { $_ }) | Should -Be @('WON|1', 'PN_OK')
    }

    It 'wraps a body with case patterns and a trailing semicolon, which $( ) alone would not parse everywhere' {
        # The claim templates are full of `case x in *) ...;; esac;` -- an unbalanced ')' that
        # older shells mis-read inside command substitution -- and every line ends in ';'.
        $body = 'x=/a/../b; case "/$x/" in */../*) echo BAD;; *) echo GOOD;; esac; case "$x" in /*) echo ABS;; esac;'
        $r = InModuleScope PnPipeline -Parameters @{ s = $script:sess; b = $body } {
            param($s, $b) Invoke-PnShellCommand -Session $s -Command $b -TickSeconds 1 }
        @(([string]$r.Output) -split "`r?`n" | Where-Object { $_ }) | Should -Be @('BAD', 'ABS')
    }

    It 'stops only its own ticker: a background job the shell already had keeps running' {
        # WinSCP keeps ONE shell per session, so $! can still name an earlier job. If the
        # ticker's fork ever failed, $! would be unchanged and a blind kill would hit that.
        $wrapped = InModuleScope PnPipeline { Get-PnKeepAliveCommand -Body 'echo PN_OK' -TickSeconds 1 }
        $out = [string]$script:sess.ExecuteCommand("sleep 5 & pn_mine=`$!; $wrapped; if kill -0 `$pn_mine 2>/dev/null; then echo MINE_ALIVE; fi; kill `$pn_mine 2>/dev/null").Output
        $out | Should -Match 'MINE_ALIVE'
    }

    It 'leaves no ticker behind' {
        $wrapped = InModuleScope PnPipeline { Get-PnKeepAliveCommand -Body 'sleep 2; echo PN_OK' -TickSeconds 1 }
        $out = [string]$script:sess.ExecuteCommand("$wrapped; echo JOBS=`$(jobs -p | wc -l | tr -d ' ')").Output
        $out | Should -Match 'JOBS=0'
    }

    It 'the listing still parses the same albums through the keep-alive' {
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root } { param($r) Get-PnSourceInventoryCommand -Root $r }
        $out = (InModuleScope PnPipeline -Parameters @{ s = $script:sess; c = $cmd } { param($s, $c) Invoke-PnShellCommand -Session $s -Command $c }).Output
        $out | Should -Match '(^|\n)PN_OK'
        @(InModuleScope PnPipeline -Parameters @{ o = $out; r = $script:root } {
            param($o, $r) ConvertFrom-PnFindAggregate -Output $o -Root $r }).Count | Should -Be 1
    }

    It 'a missing root is still PN_NO_ROOT through the keep-alive' {
        $cmd = InModuleScope PnPipeline -Parameters @{ r = ($script:root + '/nope') } { param($r) Get-PnSourceInventoryCommand -Root $r }
        ((InModuleScope PnPipeline -Parameters @{ s = $script:sess; c = $cmd } { param($s, $c) Invoke-PnShellCommand -Session $s -Command $c }).Output).Trim() |
            Should -Be 'PN_NO_ROOT'
    }

    It 'sweeps empty directories everywhere except under .pn-*' {
        $cmd = InModuleScope PnPipeline -Parameters @{ r = $script:root } { param($r) Get-PnSweepCommand -Root $r }
        $null = $script:sess.ExecuteCommand($cmd)
        Test-Path -LiteralPath (Join-Path $script:win 'Empty') | Should -BeFalse
        Test-Path -LiteralPath (Join-Path $script:win '.pn-claim\pnA\B1\.committed\a0003') | Should -BeTrue
    }
}

Describe 'ListUnitNames skips .pn-*' {
    It 'on the Local seam' {
        $win = Join-Path $TestDrive 'local'
        New-PnTestAlbum -Path (Join-Path $win 'Artist\Album')
        New-PnTestAlbum -Path (Join-Path $win '.pn-claim\pnA\B1\a0001')
        New-Item -ItemType Directory -Path (Join-Path $win '.pn-failed') -Force | Out-Null
        $names = InModuleScope PnPipeline -Parameters @{ w = $win } {
            param($w) (New-PnLocalTransfer -Config @{ LocalCompletedRoot = $w }).ListUnitNames()
        }
        @($names) | Should -Be @('Artist')
    }

    It 'on the WinSCP seam' {
        $names = InModuleScope PnPipeline {
            $t = New-PnWinScpTransfer -Config @{
                SshHost = 'h'; SshUser = 'u'; SshPassword = 'p'; AcceptAnySshHostKey = $true
                CompletedPath = '/completed'; MusicDownloadPath = '/music_download' }
            $sess = [PSCustomObject]@{}
            $sess | Add-Member ScriptMethod ListDirectory {
                param($p)
                [PSCustomObject]@{ Files = @(
                    [PSCustomObject]@{ Name = '.';         IsDirectory = $true },
                    [PSCustomObject]@{ Name = 'Artist';    IsDirectory = $true },
                    [PSCustomObject]@{ Name = '.pn-claim'; IsDirectory = $true },
                    [PSCustomObject]@{ Name = '.pn-failed'; IsDirectory = $true }) }
            }
            $sess | Add-Member ScriptMethod Dispose { }
            $t | Add-Member NoteProperty FakeSess $sess
            $t | Add-Member ScriptMethod OpenSession { return $this.FakeSess } -Force
            $t.ListUnitNames()
        }
        @($names) | Should -Be @('Artist')
    }
}
