<#
    EVERY shell command PN sends through WinSCP carries a keep-alive (2026-09-30).

    WinSCP gives up on a command channel that has been silent for SshTimeoutSeconds:
    "Host is not communicating", then TimeoutException about a minute later. PN's commands
    print their answer at the END -- awk sums, sentinels come last, claim verdicts are
    collected -- so on a slow host a command that is working looks exactly like a dead one.
    Measured on the overflow storagebox at load ~190: the listing's find ran 115-120s and
    failed every time. A 130s command with the keep-alive completed; the same command
    silent threw at 98s.

    These tests pin the WIRING: a new command path that skips Invoke-PnShellCommand would
    be the next one to fail on a busy host, and nothing else would notice.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-CapturingSession {
        param([string]$Reply = 'PN_OK')
        $s = [PSCustomObject]@{ Commands = (New-Object System.Collections.ArrayList); Reply = $Reply }
        $s | Add-Member ScriptMethod ExecuteCommand {
            param([string]$Cmd)
            [void]$this.Commands.Add($Cmd)
            return [PSCustomObject]@{ ExitCode = 0; ErrorOutput = ''; Output = $this.Reply }
        }
        $s | Add-Member ScriptMethod Dispose { }
        return $s
    }
}

Describe 'Get-PnKeepAliveSeconds' {
    It 'ticks at a third of the no-data window, at most every 10s and at least every 1s: <Timeout> -> <Tick>' -ForEach @(
        @{ Timeout = 30; Tick = 10 }, @{ Timeout = 60; Tick = 10 }, @{ Timeout = 15; Tick = 5 },
        @{ Timeout = 9; Tick = 3 }, @{ Timeout = 2; Tick = 1 }, @{ Timeout = 0; Tick = 10 }
    ) {
        $t = $Timeout
        InModuleScope PnPipeline -Parameters @{ t = $t } { param($t) Get-PnKeepAliveSeconds -Config @{ SshTimeoutSeconds = $t } } |
            Should -Be $Tick
    }

    It 'uses 10s when the config does not say' {
        InModuleScope PnPipeline { Get-PnKeepAliveSeconds -Config @{} } | Should -Be 10
    }
}

Describe 'Invoke-PnShellCommand' {
    It 'sends the command inside the keep-alive, at the tick the session carries' {
        $s = New-CapturingSession
        $s | Add-Member NoteProperty PnTickSeconds 3
        $null = InModuleScope PnPipeline -Parameters @{ s = $s } { param($s) Invoke-PnShellCommand -Session $s -Command 'echo PN_OK' }
        $s.Commands[0] | Should -Match ([regex]::Escape('pn_body() { echo PN_OK ; }'))
        $s.Commands[0] | Should -Match '-ge 3 \]'
    }

    It 'strips tick lines from the reply and counts them' {
        $s = New-CapturingSession -Reply "PN_TICK`nPN_TICK`nWON|1`nPN_OK"
        $r = InModuleScope PnPipeline -Parameters @{ s = $s } { param($s) Invoke-PnShellCommand -Session $s -Command 'x' }
        $r.Ticks | Should -Be 2
        $r.Output | Should -Be "WON|1`nPN_OK"
    }

    It 'passes stderr and the exit code through' {
        $s = [PSCustomObject]@{}
        $s | Add-Member ScriptMethod ExecuteCommand { param($c) [PSCustomObject]@{ ExitCode = 3; ErrorOutput = 'find: denied'; Output = 'PN_OK' } }
        $r = InModuleScope PnPipeline -Parameters @{ s = $s } { param($s) Invoke-PnShellCommand -Session $s -Command 'x' }
        $r.ErrorOutput | Should -Be 'find: denied'
        $r.ExitCode | Should -Be 3
    }

    It 'lets a throw through untouched, so the callers'' outage handling still sees it' {
        $s = [PSCustomObject]@{}
        $s | Add-Member ScriptMethod ExecuteCommand { param($c) throw 'Session has unexpectedly closed' }
        { InModuleScope PnPipeline -Parameters @{ s = $s } { param($s) Invoke-PnShellCommand -Session $s -Command 'x' } } |
            Should -Throw '*unexpectedly closed*'
    }
}

Describe 'Every WinSCP seam command goes through the keep-alive' {
    BeforeEach {
        $script:sess = New-CapturingSession
        $script:t = InModuleScope PnPipeline -Parameters @{ s = $script:sess } {
            param($s)
            $t = New-PnWinScpTransfer -Config @{
                SshHost = 'h'; SshUser = 'u'; SshPassword = 'p'; AcceptAnySshHostKey = $true; SshTimeoutSeconds = 12
                CompletedPath = '/completed'; MusicDownloadPath = '/music_download' }
            $t | Add-Member NoteProperty FakeSess $s
            $t | Add-Member ScriptMethod OpenSession { $this.StampTick($this.FakeSess) } -Force
            $t
        }
    }

    It '<Name>' -ForEach @(
        @{ Name = 'the claim capability probe'; Call = { param($t) $null = $t.SupportsClaims() } }
        @{ Name = 'a claim';                    Call = { param($t) $null = $t.ClaimAlbums('pnA', ('a' * 32), 'B1', @([PSCustomObject]@{ Slot = 'a0001'; RelPath = 'A\B' })) } }
        @{ Name = 'a slot-state read';          Call = { param($t) $null = $t.SlotStates('pnA', 'B1', @([PSCustomObject]@{ Slot = 'a0001'; RelPath = 'A\B' })) } }
        @{ Name = 'a commit';                   Call = { param($t) $null = $t.CommitAlbums('pnA', 'B1', [string[]]@('a0001')) } }
        @{ Name = 'a release';                  Call = { param($t) $null = $t.ReleaseAlbums('pnA', 'B1', [string[]]@('a0001'), 5) } }
        @{ Name = 'the claim touch';            Call = { param($t) $null = $t.TouchClaim('pnA', 'B1') } }
        @{ Name = 'the reconcile';              Call = { param($t) $null = $t.ReconcileOwn('pnA', ('a' * 32), 5) } }
        @{ Name = 'the claim listing';          Call = { param($t) $null = $t.ListClaims() } }
        @{ Name = 'the batch cleanup';          Call = { param($t) $null = $t.CleanClaimBatch('pnA', 'B1', [string[]]@(), [string[]]@(), 5) } }
        @{ Name = 'the source listing';         Call = { param($t) $null = $t.TryGetSourceInventory() } }
        @{ Name = 'the empty-folder sweep';     Call = { param($t) $null = $t.TrySweepEmptySourceDirectories() } }
        @{ Name = 'the batch delete';           Call = { param($t) $null = $t.RemoveRemoteAlbums([string[]]@('Artist\Album')) } }
        @{ Name = 'the ship-temp sweep';        Call = { param($t) $null = $t.SweepShipTemps('pnA', ('a' * 32)) } }
    ) {
        & $Call $script:t
        $script:sess.Commands.Count | Should -BeGreaterThan 0
        foreach ($c in $script:sess.Commands) {
            $c | Should -Match ([regex]::Escape('pn_body() {')) -Because "every command $Name sends needs the keep-alive"
            $c | Should -Match '-ge 4 \]' -Because 'SshTimeoutSeconds 12 ticks every 4s'
        }
    }
}

Describe 'Ship''s worker runs its commands inside the keep-alive' {
    It 'PushAlbums hands each item the wrap template, built for this destination''s window' {
        $items = InModuleScope PnPipeline {
            $t = New-PnWinScpTransfer -Config @{
                SshHost = 'h'; SshUser = 'u'; SshPassword = 'p'; AcceptAnySshHostKey = $true; SshTimeoutSeconds = 30
                CompletedPath = '/completed'; MusicDownloadPath = '/m' }
            $t | Add-Member ScriptMethod SupportsClaims { $true } -Force
            Mock Invoke-PnParallelTransfer { $script:shipItems = @($Items); @() }
            $null = $t.PushAlbums(@([PSCustomObject]@{ RelPath = 'A\B'; LocalDir = 'C:\x'; TempLeaf = '.pn-ship+x' }), $null)
            $script:shipItems
        }
        $items[0].ShellWrap | Should -Match ([regex]::Escape('pn_body() { @@PN_BODY@@ ; }'))
        $items[0].ShellWrap | Should -Match '-ge 10 \]'
    }

    It 'the rename goes out wrapped, and a reply with ticks in it still reads as moved' {
        $r = InModuleScope PnPipeline {
            $sent = New-Object System.Collections.ArrayList
            $s = [PSCustomObject]@{ Dirs = @{ '/m/A' = @{} }; Sent = $sent }
            $s | Add-Member ScriptMethod FileExists { param($p) $this.Dirs.ContainsKey($p) }
            $s | Add-Member ScriptMethod CreateDirectory { param($p) $this.Dirs[$p] = @{} }
            $s | Add-Member ScriptMethod ListDirectory {
                param($p) [PSCustomObject]@{ Files = @(@($this.Dirs[$p].Keys) | ForEach-Object { [PSCustomObject]@{ Name = $_; Length = [long]5; IsDirectory = $false } }) } }
            $s | Add-Member ScriptMethod PutFiles { param($g, $d) $this.Dirs[$d.TrimEnd('/')] = @{ '01_pn.mp3' = 5 }; [PSCustomObject]@{ IsSuccess = $true; Failures = @() } }
            $s | Add-Member ScriptMethod ExecuteCommand {
                param($cmd)
                [void]$this.Sent.Add($cmd)
                $this.Dirs['/m/A/B'] = $this.Dirs['/m/A/.pn-ship+x']
                [void]$this.Dirs.Remove('/m/A/.pn-ship+x')
                [PSCustomObject]@{ Output = "PN_TICK`nPN_TICK`nPN_MOVED" }
            }
            $local = Join-Path $TestDrive 'shipsrc'
            New-Item -ItemType Directory -Path $local -Force | Out-Null
            [IO.File]::WriteAllBytes((Join-Path $local '01_pn.mp3'), (New-Object byte[] 5))
            $item = [PSCustomObject]@{
                RelPath = 'A\B'; LocalDir = $local; Remote = '/m/A/B'; Ancestors = @('/m/A')
                AudioExtensions = (Get-PnAudioExtension); MaxDisambiguation = 5; TempLeaf = '.pn-ship+x'; UseShellRename = $true
                ShellWrap = (Get-PnKeepAliveCommand -Body '@@PN_BODY@@' -TickSeconds 10) }
            $res = & (Get-PnPushWork) $s $item
            [PSCustomObject]@{ Success = $res.Success; Reason = $res.Reason; Sent = @($sent) }
        }
        $r.Success | Should -BeTrue -Because $r.Reason
        $r.Sent[0] | Should -Match ([regex]::Escape('pn_body() { if mv -T --'))
    }
}
