BeforeDiscovery {
    . "$PSScriptRoot\ClaimTestHelpers.ps1"
    $script:NoBash = ($null -eq (Get-PnTestBash))
}

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
    . "$PSScriptRoot\ClaimTestHelpers.ps1"
    $script:Bash = Get-PnTestBash

    function New-RemoteTransfer {
        param([string]$Root, [object]$Session)
        $t = InModuleScope PnPipeline -Parameters @{ r = $Root } {
            param($r)
            New-PnWinScpTransfer -Config @{
                SshHost = 'h'; SshUser = 'u'; SshPassword = 'p'; AcceptAnySshHostKey = $true
                CompletedPath = $r; MusicDownloadPath = '/music_download' }
        }
        $t | Add-Member NoteProperty Opens 0
        $t | Add-Member NoteProperty FakeSess $Session
        $t | Add-Member ScriptMethod OpenSession { $this.Opens++; return $this.FakeSess } -Force
        return $t
    }

    function New-CannedSession {
        param([scriptblock]$Reply)
        $s = [PSCustomObject]@{ Commands = (New-Object System.Collections.ArrayList); Reply = $Reply }
        $s | Add-Member ScriptMethod ExecuteCommand {
            param([string]$Cmd)
            [void]$this.Commands.Add($Cmd)
            return [PSCustomObject]@{ ExitCode = 0; ErrorOutput = ''; Output = [string](& $this.Reply $Cmd $this.Commands.Count) }
        }
        $s | Add-Member ScriptMethod Dispose { }
        return $s
    }
}

Describe 'WinSCP claim seam, canned replies' {
    It 're-checks an album the claim reply did not cover instead of assuming' {
        $sess = New-CannedSession -Reply {
            param($cmd, $n)
            if ($cmd -match 'SLOT\|') { return "SLOT|1`nORIGIN|2`nPN_OK" }
            return "WON|1`nPN_OK"   # covers only the first of three
        }
        $t = New-RemoteTransfer -Root '/completed' -Session $sess
        $items = @('a0001', 'a0002', 'a0003') | ForEach-Object { [PSCustomObject]@{ Slot = $_; RelPath = "A\$_" } }
        $r = $t.ClaimAlbums('pnA', ('a' * 32), 'B1', $items)
        $r.Verdicts['a0001'] | Should -Be 'WON'
        $r.Verdicts['a0002'] | Should -Be 'WON' -Because 'the slot exists, so the claim landed'
        $r.Verdicts['a0003'] | Should -Be 'LOST' -Because 'ORIGIN means the rename never happened'
    }

    It 'reads a slot the state reply did not cover as UNKNOWN, never as held' {
        <#
            The fallback nobody was watching: a mutation turning this 'UNKNOWN' into 'SLOT'
            survived the whole suite (2026-09-22). It matters because every caller treats
            UNKNOWN as "not this pipeline's yet" and SLOT as "mine, already claimed" -- so
            a short reply would have this box believe it owned albums it had never claimed,
            and skip claiming them.
        #>
        $sess = New-CannedSession -Reply {
            param($cmd, $n)
            return "SLOT|1`nPN_OK"      # answers for the FIRST slot only, of two asked
        }
        $t = New-RemoteTransfer -Root '/completed' -Session $sess
        $items = @('a0001', 'a0002') | ForEach-Object { [PSCustomObject]@{ Slot = $_; RelPath = "A\$_" } }
        $states = $t.SlotStates('pnA', 'B1', $items)
        $states['a0001'] | Should -Be 'SLOT'
        $states['a0002'] | Should -Be 'UNKNOWN' -Because 'an unanswered slot is not an owned one'
    }

    It 'reports an owner collision with its detail and claims nothing' {
        $sess = New-CannedSession -Reply { param($cmd, $n) 'PN_OWNER|.owner-ffff' }
        $t = New-RemoteTransfer -Root '/completed' -Session $sess
        $r = $t.ClaimAlbums('pnA', ('a' * 32), 'B1', @([PSCustomObject]@{ Slot = 'a0001'; RelPath = 'A\B' }))
        $r.Status | Should -Be 'owner'
        $r.Detail | Should -Be '.owner-ffff'
        $r.Verdicts['a0001'] | Should -Be 'UNKNOWN'
    }

    It 'retries an uncovered commit once, then calls it UNKNOWN' {
        $sess = New-CannedSession -Reply { param($cmd, $n) if ($n -eq 1) { "COMMITTED|1`nPN_OK" } else { 'PN_OK' } }
        $t = New-RemoteTransfer -Root '/completed' -Session $sess
        $r = $t.CommitAlbums('pnA', 'B1', @('a0001', 'a0002'))
        $r.Verdicts['a0001'] | Should -Be 'COMMITTED'
        $r.Verdicts['a0002'] | Should -Be 'UNKNOWN'
        $sess.Commands.Count | Should -Be 2
    }

    It 'splits more than 40 slots into several commands' {
        $sess = New-CannedSession -Reply {
            param($cmd, $n)
            $count = ([regex]::Matches($cmd, 'a\d{4}')).Count
            ((1..$count | ForEach-Object { "COMMITTED|$_" }) + 'PN_OK') -join "`n"
        }
        $t = New-RemoteTransfer -Root '/completed' -Session $sess
        $slots = 1..90 | ForEach-Object { 'a{0:D4}' -f $_ }
        $r = $t.CommitAlbums('pnA', 'B1', [string[]]$slots)
        @($r.Verdicts.Values | Where-Object { $_ -ne 'COMMITTED' }).Count | Should -Be 0
        $sess.Commands.Count | Should -Be 3
    }

    It 'answers SupportsClaims false when the probe fails, and does not ask twice' {
        $sess = New-CannedSession -Reply { param($cmd, $n) 'PN_CAP_DONE' }
        $t = New-RemoteTransfer -Root '/completed' -Session $sess
        $t.SupportsClaims() | Should -BeFalse
        $t.SupportsClaims() | Should -BeFalse
        $sess.Commands.Count | Should -Be 1
    }

    It 'asks its own probe even when the listing concluded there is no remote shell' {
        # NoRemoteShell is the LISTING's verdict about find -printf and awk. Claims need a
        # different tool set and have a probe of their own. Letting the listing's flag
        # answer for them turned one dropped session during a listing into "cannot be
        # reached through its claim route" for every Pull until the watcher restarted, on a
        # storagebox that had just been claimed from (2026-09-30).
        $sess = New-CannedSession -Reply { param($cmd, $n) "PN_CLAIM_CAP_OK`nPN_CAP_DONE" }
        $t = New-RemoteTransfer -Root '/completed' -Session $sess
        $t.NoRemoteShell = $true
        $t.SupportsClaims() | Should -BeTrue
        $sess.Commands.Count | Should -Be 1
    }

    It 'keeps a capability already proven when the listing later sets NoRemoteShell' {
        $sess = New-CannedSession -Reply { param($cmd, $n) "PN_CLAIM_CAP_OK`nPN_CAP_DONE" }
        $t = New-RemoteTransfer -Root '/completed' -Session $sess
        $t.SupportsClaims() | Should -BeTrue
        $t.NoRemoteShell = $true
        $t.SupportsClaims() | Should -BeTrue
        $sess.Commands.Count | Should -Be 1 -Because 'the proven answer is cached'
    }

    It 'does not cache a probe that threw' {
        $sess = New-CannedSession -Reply { param($cmd, $n) if ($n -eq 1) { throw 'link down' } else { "PN_CLAIM_CAP_OK`nPN_CAP_DONE" } }
        $t = New-RemoteTransfer -Root '/completed' -Session $sess
        $t.SupportsClaims() | Should -BeFalse
        $t.SupportsClaims() | Should -BeTrue
    }

    It 'keeps WHY a probe got no answer, and forgets it once the probe answers' {
        # The outage path used to swallow the exception whole: an unauthorised key, a host-key
        # mismatch and a refused shell channel all logged the same "got no answer" (2026-09-30).
        $sess = New-CannedSession -Reply { param($cmd, $n) if ($n -eq 1) { throw "Authentication failed.`nServer refused our key" } else { "PN_CLAIM_CAP_OK`nPN_CAP_DONE" } }
        $t = New-RemoteTransfer -Root '/completed' -Session $sess
        $t.SupportsClaims() | Should -BeFalse
        $t.ClaimProbeFault | Should -Be 'Authentication failed. Server refused our key' -Because 'one line, whitespace collapsed'
        $t.SupportsClaims() | Should -BeTrue
        $t.ClaimProbeFault | Should -Be ''
    }

    It 'keeps WHY a probe got no answer when opening the session threw' {
        $t = New-RemoteTransfer -Root '/completed' -Session $null
        $t | Add-Member ScriptMethod OpenSession { throw 'Host key does not match configured key' } -Force
        $t.SupportsClaims() | Should -BeFalse
        $t.ClaimProbeFault | Should -Be 'Host key does not match configured key'
    }

    It 'quotes a reply that came back without PN_CAP_DONE' {
        $sess = New-CannedSession -Reply { param($cmd, $n) "jailshell: mktemp: command not found`n" }
        $t = New-RemoteTransfer -Root '/completed' -Session $sess
        $t.SupportsClaims() | Should -BeFalse
        $t.ClaimProbeFault | Should -Be "the reply carried no PN_CAP_DONE: 'jailshell: mktemp: command not found'"
    }

    It 'says so when that reply was empty, and caps a long one' {
        $sess = New-CannedSession -Reply { param($cmd, $n) if ($n -eq 1) { '' } else { 'x' * 1000 } }
        $t = New-RemoteTransfer -Root '/completed' -Session $sess
        $null = $t.SupportsClaims()
        $t.ClaimProbeFault | Should -Be 'the reply was empty'
        $null = $t.SupportsClaims()
        $t.ClaimProbeFault.Length | Should -BeLessOrEqual 300
        $t.ClaimProbeFault | Should -Match "\.\.\.'$"
    }

    It 'a touch that throws returns false and drops the touch session' {
        $sess = New-CannedSession -Reply { param($cmd, $n) throw 'gone' }
        $t = New-RemoteTransfer -Root '/completed' -Session $sess
        $t.TouchClaim('pnA', 'B1') | Should -BeFalse
        $t.TouchSession | Should -BeNullOrEmpty
    }
}

Describe 'WinSCP claim seam against a real tree (bash)' -Skip:$script:NoBash {
    BeforeEach {
        $script:win  = Join-Path $TestDrive ('r' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        New-PnTestAlbum -Path (Join-Path $script:win 'Artist\One')
        New-PnTestAlbum -Path (Join-Path $script:win 'Artist\Two')
        $script:t = New-RemoteTransfer -Root (ConvertTo-PnMsysPath -Path $script:win) -Session (New-PnBashSession -Bash $script:Bash)
        $script:tok = ('b' * 32)
    }

    It 'claims, commits, lists and cleans up' {
        $items = @(
            [PSCustomObject]@{ Slot = 'a0001'; RelPath = 'Artist\One' },
            [PSCustomObject]@{ Slot = 'a0002'; RelPath = 'Artist\Two' })
        $script:t.SupportsClaims() | Should -BeTrue
        $c = $script:t.ClaimAlbums('pnA', $script:tok, 'B1', $items)
        $c.Status | Should -Be 'ok'
        $c.Verdicts['a0001'] | Should -Be 'WON'

        $states = $script:t.SlotStates('pnA', 'B1', $items)
        $states['a0002'] | Should -Be 'SLOT'

        $m = $script:t.CommitAlbums('pnA', 'B1', @('a0001'))
        $m.Verdicts['a0001'] | Should -Be 'COMMITTED'

        $l = $script:t.ListClaims()
        $l.Batches[0].Slots | Should -Be 1

        $clean = $script:t.CleanClaimBatch('pnA', 'B1', @('a0001'), @(), 5)
        @($clean.Cleared) | Should -Be @('a0001')
        @($clean.Released | Where-Object Verdict -eq 'RELEASED').Count | Should -Be 1
        $clean.Removed | Should -BeTrue
        Test-Path -LiteralPath (Join-Path $script:win 'Artist\Two\01.mp3') | Should -BeTrue
    }

    It 'reaps another pipeline and reconciles its own' {
        $null = $script:t.ClaimAlbums('pnB', ('c' * 32), 'B9', @([PSCustomObject]@{ Slot = 'a0001'; RelPath = 'Artist\One' }))
        Set-PnTestDirAge -Path (Join-Path $script:win '.pn-claim\pnB\B9') -Minutes 120
        $r = $script:t.ReapBatch('pnB', 'B9', 30, 210, 5, $false)
        $r.Status | Should -Be 'ok'
        @($r.Released | Where-Object Verdict -eq 'RELEASED').Count | Should -Be 1

        $null = $script:t.ClaimAlbums('pnA', $script:tok, 'B1', @([PSCustomObject]@{ Slot = 'a0001'; RelPath = 'Artist\Two' }))
        $own = $script:t.ReconcileOwn('pnA', $script:tok, 5)
        $own.Status | Should -Be 'ok'
        @($own.Batches) | Should -Be @('B1')
        Test-Path -LiteralPath (Join-Path $script:win 'Artist\Two\01.mp3') | Should -BeTrue
    }

    It 'fails an album to .pn-failed and expires nothing young' {
        $null = $script:t.ClaimAlbums('pnA', $script:tok, 'B1', @([PSCustomObject]@{ Slot = 'a0001'; RelPath = 'Artist\One' }))
        $f = $script:t.FailAlbums('pnA', 'B1', @('a0001'))
        $f.Verdicts['a0001'].Verdict | Should -Be 'MOVED'
        (@($script:t.ExpireFailed(7).Expired)).Count | Should -Be 0
    }
}
