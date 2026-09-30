<#
    The WinSCP seam's OpenSession builds a WHOLE NEW SSH session -- a winscp.com process,
    a TCP connect, a key exchange and an authentication -- and disposes it on the way out.
    That is the right shape for a one-off call and completely the wrong shape for a loop.

    Three methods are called in loops: ListUnitNames and ListUnitAlbums drive Assemble's
    enumeration (once per top-level entry scanned) and RemoveRemoteAlbum drives Pull's
    delete (once per album, sequentially, on the caller's thread). On the deployment link a
    directory round trip is ~0.83s and a handshake is several of those, so a 180-album
    batch across ~120 artists was paying ~300 handshakes for work that needs one session.

    ListRemoteChildren and RemoveRemoteDirectory already honour the ScanSession pin the
    sweep sets. These tests pin the other three to the same contract.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    # Resolved AGAIN here, not reused from the discovery-time copy below: Pester 5 runs
    # discovery in its own scope, so a variable set out there is visible to -Skip: and
    # invisible inside an It body.
    $script:winScpDllPath = @(
        'C:\Program Files (x86)\WinSCP\WinSCPnet.dll',
        'C:\Program Files\WinSCP\WinSCPnet.dll',
        (Join-Path $env:LOCALAPPDATA 'Programs\WinSCP\WinSCPnet.dll')
    ) | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1

# A session that records what it was asked to do and never touches a network. Defined in
# BeforeAll because that is the scope Pester makes visible to the It blocks.
function New-FakeSession {
    $s = [PSCustomObject]@{
        Disposed = 0
        Listed   = (New-Object System.Collections.ArrayList)
        Removed  = (New-Object System.Collections.ArrayList)
    }
    $s | Add-Member -MemberType ScriptMethod -Name ListDirectory -Value {
        param([string]$Path)
        [void]$this.Listed.Add($Path)
        return [PSCustomObject]@{ Files = @() }
    }
    $s | Add-Member -MemberType ScriptMethod -Name RemoveFiles -Value {
        param([string]$Mask)
        [void]$this.Removed.Add($Mask)
        return $null
    }
    $s | Add-Member -MemberType ScriptMethod -Name FileExists -Value { param([string]$Path) return $false }
    $s | Add-Member -MemberType ScriptMethod -Name Dispose     -Value { $this.Disposed++ }
    return $s
}

# The real WinSCP transfer with its session factory replaced by a counter. Everything
# else -- path building, the escaping, the pin logic -- is the production code.
function New-CountingWinScpTransfer {
    param($Session, [string]$CompletedPath = '/completed')
    $t = InModuleScope PnPipeline -Parameters @{ cp = $CompletedPath } {
        param($cp)
        New-PnWinScpTransfer -Config @{
            SshHost = 'h'; SshUser = 'u'; SshPassword = 'p'
            AcceptAnySshHostKey = $true
            CompletedPath = $cp; MusicDownloadPath = '/music_download'
        }
    }
    $t | Add-Member -MemberType NoteProperty -Name Opens    -Value 0
    $t | Add-Member -MemberType NoteProperty -Name FakeSess -Value $Session
    $t | Add-Member -MemberType ScriptMethod -Name OpenSession -Value {
        $this.Opens++
        return $this.FakeSess
    } -Force
    return $t
}
}

# Discovery-time: RemoveRemoteAlbum names [WinSCP.RemotePath] for its mask escaping, so
# that one test needs the assembly present. The rest run on any machine.
$winScpDll = @(
    'C:\Program Files (x86)\WinSCP\WinSCPnet.dll',
    'C:\Program Files\WinSCP\WinSCPnet.dll',
    (Join-Path $env:LOCALAPPDATA 'Programs\WinSCP\WinSCPnet.dll')
) | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1

Describe 'The WinSCP seam honours a pinned scan session' {

    It 'enumerates a whole batch of top-level entries on one session' {
        $sess = New-FakeSession
        $t    = New-CountingWinScpTransfer -Session $sess

        $t.BeginSourceScan()
        $t.ListUnitNames()      | Out-Null
        $t.ListUnitAlbums('A')  | Out-Null
        $t.ListUnitAlbums('B')  | Out-Null
        $t.ListUnitAlbums('C')  | Out-Null

        $t.Opens       | Should -Be 1      # the pin, and nothing else
        $sess.Disposed | Should -Be 0      # still open for the next entry
        @($sess.Listed).Count | Should -Be 4

        $t.EndSourceScan()
        $sess.Disposed | Should -Be 1
    }

    It 'deletes a whole batch of albums on one session' -Skip:(-not $winScpDll) {
        Add-Type -Path $script:winScpDllPath
        $sess = New-FakeSession
        $t    = New-CountingWinScpTransfer -Session $sess

        $t.BeginSourceScan()
        foreach ($rel in @('Artist\One', 'Artist\Two', 'Artist\Album [2019]')) {
            $t.RemoveRemoteAlbum($rel) | Out-Null
        }

        $t.Opens       | Should -Be 1
        $sess.Disposed | Should -Be 0
        @($sess.Removed).Count | Should -Be 3

        # The bracketed name must still be escaped: RemoveFiles takes a MASK, and '[2019]'
        # is a character class that silently matches nothing. Pinning the session must not
        # quietly drop the escaping that makes that delete work at all.
        @($sess.Removed)[2] | Should -Not -Be '/completed/Artist/Album [2019]'

        $t.EndSourceScan()
        $sess.Disposed | Should -Be 1
    }

    It 'scans a whole batch through the real enumerator on one session' {
        # The composition the other tests leave open: Get-PnBoundedBatchUnit is proved
        # against a spy and the seam is proved against a fake session, but production runs
        # the two together. A pin the driver sets and the seam ignores -- or the reverse --
        # passes both halves and regresses anyway.
        $sess = New-FakeSession
        $t    = New-CountingWinScpTransfer -Session $sess

        # Four top-level entries, each one album of one track, so the batch never fills
        # and every entry is scanned.
        $sess | Add-Member -MemberType ScriptMethod -Name ListDirectory -Value {
            param([string]$Path)
            [void]$this.Listed.Add($Path)
            if ($Path -eq '/completed') {
                return [PSCustomObject]@{ Files = @('A','B','C','D' | ForEach-Object {
                    [PSCustomObject]@{ Name = $_; IsDirectory = $true; Length = [long]0
                                       LastWriteTime = (Get-Date) } }) }
            }
            return [PSCustomObject]@{ Files = @([PSCustomObject]@{
                Name = '01.flac'; IsDirectory = $false; Length = [long]1024
                LastWriteTime = (Get-Date) }) }
        } -Force

        $cfg = @{ StateDir = (Join-Path $TestDrive 'pinstate'); BatchTargetTracks = 500
                  BatchMaxGB = 60; MaxTransientAttempts = 3 }
        New-Item -ItemType Directory -Path $cfg.StateDir -Force | Out-Null

        $units = InModuleScope PnPipeline -Parameters @{ c = $cfg; tt = $t } {
            param($c, $tt); Get-PnBoundedBatchUnit -Config $c -Transfer $tt
        }

        @($units).Count | Should -Be 4      # it really did enumerate all of them
        $t.Opens        | Should -Be 1      # on exactly one session
        $sess.Disposed  | Should -Be 1      # which was closed on the way out
    }

    It 'reads the whole source inventory with one command on the pinned session' {
        $sess = New-FakeSession
        $t    = New-CountingWinScpTransfer -Session $sess

        $sess | Add-Member -MemberType NoteProperty -Name Commands -Value (New-Object System.Collections.ArrayList)
        $sess | Add-Member -MemberType ScriptMethod -Name ExecuteCommand -Value {
            param([string]$Cmd)
            [void]$this.Commands.Add($Cmd)
            return [PSCustomObject]@{
                ExitCode    = 0
                ErrorOutput = ''
                Output      = ("2|3000|1755000000|/completed/Artist/Album`n" +
                               "1|3000|1755000002|/completed/Other/Disc`n" + "PN_OK")
            }
        } -Force

        $t.BeginSourceScan()
        $inv = $t.TryGetSourceInventory()

        $t.Opens | Should -Be 1
        @($sess.Commands).Count | Should -Be 1 -Because 'the whole backlog costs ONE round trip'
        # Inside the keep-alive since 2.50.5: the listing is the wrapper's body.
        @($sess.Commands)[0]    | Should -Match ([regex]::Escape("pn_body() { if [ -d '/completed' ]"))
        @($sess.Commands)[0]    | Should -Match "find '/completed'"
        @($sess.Commands)[0]    | Should -Match '\-type f'
        # Pipe-separated, NOT tab: a tab does not survive ExecuteCommand. See the
        # regression test in Inventory.Tests.ps1.
        @($sess.Commands)[0]    | Should -Match ([regex]::Escape("-printf 'A|%s|%T@|%h"))
        @($sess.Commands)[0]    | Should -Not -Match "`t"

        @($inv.Albums).Count | Should -Be 2
        (@($inv.Albums.RelPath) | Sort-Object) | Should -Be @('Artist\Album', 'Other\Disc')
        (@($inv.Albums) | Where-Object { $_.RelPath -eq 'Artist\Album' }).TrackCount | Should -Be 2

        $t.EndSourceScan()
    }

    It 'quotes a source path so the shell cannot reinterpret it' {
        $sess = New-FakeSession
        $t    = New-CountingWinScpTransfer -Session $sess -CompletedPath "/srv/it's here"
        $sess | Add-Member -MemberType NoteProperty -Name Commands -Value (New-Object System.Collections.ArrayList)
        $sess | Add-Member -MemberType ScriptMethod -Name ExecuteCommand -Value {
            param([string]$Cmd)
            [void]$this.Commands.Add($Cmd)
            return [PSCustomObject]@{ ExitCode = 0; ErrorOutput = ''; Output = '' }
        } -Force

        [void]$t.TryGetSourceInventory()
        # The apostrophe must be escaped out of the single-quoted argument, not left to
        # end it early and turn the rest of the path into further shell words.
        @($sess.Commands)[0] | Should -Match "it'\\''s here"
    }

    It 'reports no inventory when the server has no shell to run find in' {
        # An SFTP-only chroot. The caller has to be able to tell this from an empty source,
        # because the answer is "use the walk", not "there is nothing to do".
        $sess = New-FakeSession
        $t    = New-CountingWinScpTransfer -Session $sess
        $sess | Add-Member -MemberType ScriptMethod -Name ExecuteCommand -Value {
            param([string]$Cmd); throw 'Command execution is not supported'
        } -Force

        $t.TryGetSourceInventory() | Should -BeNullOrEmpty
    }

    It 'reports no inventory when find failed and produced nothing' {
        # A non-GNU find has no -printf: it exits non-zero with an empty stdout.
        $sess = New-FakeSession
        $t    = New-CountingWinScpTransfer -Session $sess
        $sess | Add-Member -MemberType ScriptMethod -Name ExecuteCommand -Value {
            param([string]$Cmd)
            return [PSCustomObject]@{ ExitCode = 1; ErrorOutput = 'find: unknown predicate'; Output = '' }
        } -Force

        $t.TryGetSourceInventory() | Should -BeNullOrEmpty
    }

    It 'keeps a partial listing when find could not read one directory' {
        # find exits 1 for an unreadable directory but still prints everything else. That
        # is strictly better than the walk, which throws on the same directory -- so the
        # exit code alone must not throw the good half away.
        $sess = New-FakeSession
        $t    = New-CountingWinScpTransfer -Session $sess
        $sess | Add-Member -MemberType ScriptMethod -Name ExecuteCommand -Value {
            param([string]$Cmd)
            return [PSCustomObject]@{
                ExitCode    = 1
                ErrorOutput = "find: '/completed/locked': Permission denied"
                Output      = "1|10|1755000000|/completed/Artist/Album`nPN_OK"
            }
        } -Force

        $inv = $t.TryGetSourceInventory()
        @($inv.Albums).Count | Should -Be 1
    }

    It 'reports an empty source as an empty inventory, not as no inventory' {
        # PN_OK and nothing else: the command ran to completion over a source with no
        # albums in it. That is a complete answer, not a reason to go and walk it.
        $sess = New-FakeSession
        $t    = New-CountingWinScpTransfer -Session $sess
        $sess | Add-Member -MemberType ScriptMethod -Name ExecuteCommand -Value {
            param([string]$Cmd)
            return [PSCustomObject]@{ ExitCode = 0; ErrorOutput = ''; Output = "PN_OK`n" }
        } -Force

        $inv = $t.TryGetSourceInventory()
        $inv                 | Should -Not -BeNullOrEmpty
        @($inv.Albums).Count | Should -Be 0
    }

    It 'reports a missing source directory as no inventory at all' {
        # Distinct from an empty source: Assemble must fall back and report rather than
        # sit idle believing there is nothing to do.
        $sess = New-FakeSession
        $t    = New-CountingWinScpTransfer -Session $sess
        $sess | Add-Member -MemberType ScriptMethod -Name ExecuteCommand -Value {
            param([string]$Cmd)
            return [PSCustomObject]@{ ExitCode = 0; ErrorOutput = ''; Output = "PN_NO_ROOT`n" }
        } -Force

        $t.TryGetSourceInventory() | Should -BeNullOrEmpty
        $t.NoRemoteShell | Should -BeFalse -Because 'the server is fine; the path is not'
    }

    It 'stops re-probing a server whose find definitively does not work' {
        # Assemble runs every poll interval. Against an SFTP server whose find cannot do
        # the job, re-asking forever is a connect and an exec per tick, for ever, to be
        # told the same thing -- a connection and a log line on the Download Server each
        # time. The command RAN and failed, so the answer will not change.
        $sess = New-FakeSession
        $t    = New-CountingWinScpTransfer -Session $sess
        $sess | Add-Member -MemberType NoteProperty -Name Tries -Value 0
        $sess | Add-Member -MemberType ScriptMethod -Name ExecuteCommand -Value {
            param([string]$Cmd)
            $this.Tries++
            return [PSCustomObject]@{ ExitCode = 1; ErrorOutput = 'find: unknown predicate'; Output = '' }
        } -Force

        1..4 | ForEach-Object { $t.TryGetSourceInventory() | Should -BeNullOrEmpty }

        # Two commands on the first attempt: the listing, then the capability probe that
        # decides whether the server or the path is at fault. Nothing after that.
        $sess.Tries | Should -Be 2 -Because 'the verdict is remembered, not re-earned every tick'
        $t.Opens    | Should -Be 1 -Because 'and no session is opened to re-ask'
    }

    It 'does not blame the server when it is the source path that is missing' {
        # REPRODUCED AGAINST A REAL SERVER 2026-08-25. A missing CompletedPath -- an
        # unmounted volume, a path typo -- makes find exit non-zero with no output, which
        # is character for character what a server with no usable find looks like. Caching
        # that verdict permanently demoted a perfectly healthy server to the walk: when the
        # directory came back, the inventory was never attempted again.
        $sess = New-FakeSession
        $t    = New-CountingWinScpTransfer -Session $sess
        $sess | Add-Member -MemberType NoteProperty -Name Tries -Value 0
        $sess | Add-Member -MemberType ScriptMethod -Name ExecuteCommand -Value {
            param([string]$Cmd)
            $this.Tries++
            # find itself is perfectly capable here; only the source path is absent.
            if ($Cmd -match 'find /dev/null -maxdepth') {
                return [PSCustomObject]@{ ExitCode = 0; ErrorOutput = ''; Output = "PN_CAP_OK`n" }
            }
            return [PSCustomObject]@{
                ExitCode = 1; Output = ''
                ErrorOutput = "find: '/completed': No such file or directory" }
        } -Force

        $t.TryGetSourceInventory() | Should -BeNullOrEmpty
        $t.NoRemoteShell | Should -BeFalse -Because 'the server can run find; the path was the problem'

        # And the next tick must genuinely try again, so recovery is automatic.
        $before = $sess.Tries
        $t.TryGetSourceInventory() | Should -BeNullOrEmpty
        $sess.Tries | Should -BeGreaterThan $before
    }

    It 'recovers on its own once the missing source path comes back' {
        $sess = New-FakeSession
        $t    = New-CountingWinScpTransfer -Session $sess
        $sess | Add-Member -MemberType NoteProperty -Name Present -Value $false
        $sess | Add-Member -MemberType ScriptMethod -Name ExecuteCommand -Value {
            param([string]$Cmd)
            # ^find: the listing itself mentions /dev/null too (its keep-alive's redirects).
            if ($Cmd -match 'find /dev/null -maxdepth') {
                return [PSCustomObject]@{ ExitCode = 0; ErrorOutput = ''; Output = "PN_CAP_OK`n" }
            }
            if (-not $this.Present) {
                return [PSCustomObject]@{ ExitCode = 0; Output = "PN_NO_ROOT`n"; ErrorOutput = '' }
            }
            return [PSCustomObject]@{ ExitCode = 0; ErrorOutput = ''
                                      Output = "1|10|1755000000|/completed/A/Album`nPN_OK" }
        } -Force

        $t.TryGetSourceInventory() | Should -BeNullOrEmpty
        $sess.Present = $true
        $inv = $t.TryGetSourceInventory()
        $inv                 | Should -Not -BeNullOrEmpty
        @($inv.Albums).Count | Should -Be 1
    }

    It 'keeps re-probing when the failure might just be the connection' {
        # A throw is ambiguous -- an unreachable server looks exactly like a server with no
        # exec channel -- so this one must NOT be remembered, or an outage would demote the
        # pipeline to the slow walk until someone restarted the watcher.
        $sess = New-FakeSession
        $t    = New-CountingWinScpTransfer -Session $sess
        $sess | Add-Member -MemberType NoteProperty -Name Tries -Value 0
        $sess | Add-Member -MemberType ScriptMethod -Name ExecuteCommand -Value {
            param([string]$Cmd); $this.Tries++; throw 'connection lost'
        } -Force

        1..3 | ForEach-Object { $t.TryGetSourceInventory() | Should -BeNullOrEmpty }
        $sess.Tries | Should -Be 3
    }

    It 'does not remember a capability probe that threw after the listing was cut short' {
        # MEASURED 2026-09-30 on the overflow storagebox: the host closes a live session
        # mid-command now and then. The listing came back with no sentinel, the find probe
        # then threw "Session has unexpectedly closed", and that throw was read as "no usable
        # find" -- NoRemoteShell for the life of the watcher, which also switched claiming off
        # and left both pipelines' Pulls failing on a box whose listing works.
        $sess = New-FakeSession
        $t    = New-CountingWinScpTransfer -Session $sess
        $sess | Add-Member -MemberType NoteProperty -Name Tries -Value 0
        $sess | Add-Member -MemberType ScriptMethod -Name ExecuteCommand -Value {
            param([string]$Cmd)
            $this.Tries++
            if ($Cmd -match 'find /dev/null -maxdepth') { throw 'Session has unexpectedly closed' }
            return [PSCustomObject]@{ ExitCode = 0; ErrorOutput = ''; Output = "1|10|1755000000|/completed/A/Al" }
        } -Force

        $t.TryGetSourceInventory() | Should -BeNullOrEmpty
        $t.NoRemoteShell | Should -BeFalse -Because 'a dropped session says nothing about the server''s find'
        $before = $sess.Tries
        $t.TryGetSourceInventory() | Should -BeNullOrEmpty
        $sess.Tries | Should -BeGreaterThan $before -Because 'the next tick asks again'
    }

    It 'still opens and disposes its own session when nothing is pinned' {
        # Every one of these is also called outside a scan -- PullAlbum's sibling paths,
        # a manual invocation from the console. Unpinned behaviour must not change.
        $sess = New-FakeSession
        $t    = New-CountingWinScpTransfer -Session $sess

        $t.ListUnitNames()     | Out-Null
        $t.ListUnitAlbums('A') | Out-Null

        $t.Opens       | Should -Be 2
        $sess.Disposed | Should -Be 2
    }
}
