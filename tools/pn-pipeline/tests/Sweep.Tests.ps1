<#
    The last round-trip-per-directory loop in the pipeline. The sweep visits every
    top-level entry and descends the ones this batch consumed, costing one listing each --
    ~32s of an 85s batch on the dev link, and it scales with round-trip time, so more on
    the production one.

    `find -type d -empty -delete` does the whole thing in one command. -delete implies
    -depth, so children are visited before their parents and a nested shell collapses
    bottom-up in ONE pass: the album directory goes, which makes the artist directory read
    as empty, which then goes too.

    A DELIBERATE widening comes with it. The walk descends an unconsumed entry only while
    everything in it is a directory and abandons at the first file, so an empty directory
    nested inside a live artist survived until that artist was consumed. That narrowness
    existed purely to bound round trips -- "descending everywhere is the ~16-minute
    enumeration" -- and one command has none to bound. The fast path therefore reclaims
    empty directories ANYWHERE under the source; the walk underneath keeps the old
    narrower behaviour for a server with no shell.

    Sentinels, not exit codes, and no `exit` -- see [[winscp-executecommand-traps]] and
    Get-PnSourceInventoryCommand for why both matter.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

function New-SweepSession {
    param([string]$Output = "PN_OK", [scriptblock]$Handler)
    $s = [PSCustomObject]@{
        Commands = (New-Object System.Collections.ArrayList)
        Reply    = $Output
    }
    $s | Add-Member ScriptMethod ExecuteCommand {
        param([string]$Cmd)
        [void]$this.Commands.Add($Cmd)
        return [PSCustomObject]@{ ExitCode = 0; ErrorOutput = ''; Output = $this.Reply }
    }
    $s | Add-Member ScriptMethod Dispose { }
    return $s
}

function New-SweepTransfer {
    param($Session, [string]$CompletedPath = '/completed')
    $t = InModuleScope PnPipeline -Parameters @{ cp = $CompletedPath } {
        param($cp)
        New-PnWinScpTransfer -Config @{
            SshHost = 'h'; SshUser = 'u'; SshPassword = 'p'; AcceptAnySshHostKey = $true
            CompletedPath = $cp; MusicDownloadPath = '/music_download' }
    }
    $t | Add-Member NoteProperty Opens 0
    $t | Add-Member NoteProperty FakeSess $Session
    $t | Add-Member ScriptMethod OpenSession { $this.Opens++; return $this.FakeSess } -Force
    return $t
}
}

Describe 'Get-PnSweepCommand' {

    It 'never touches the source root itself' {
        # rm on /completed would take the drop zone with it.
        $cmd = InModuleScope PnPipeline { Get-PnSweepCommand -Root '/completed' }
        $cmd | Should -Match '\-mindepth 1'
    }

    It 'removes only empty directories' {
        $cmd = InModuleScope PnPipeline { Get-PnSweepCommand -Root '/completed' }
        $cmd | Should -Match '\-type d'
        $cmd | Should -Match '\-empty'
    }

    It 'prints only what it actually deleted' {
        # -delete before -print: -delete is false when removal fails, so a directory that
        # gained a file between the check and the unlink is not counted as removed.
        $cmd = InModuleScope PnPipeline { Get-PnSweepCommand -Root '/completed' }
        $cmd | Should -Match '\-delete\s+\-print'
    }

    It 'quotes the root and escapes an apostrophe in it' {
        $cmd = InModuleScope PnPipeline { Get-PnSweepCommand -Root "/srv/it's here" }
        $cmd | Should -Match ([regex]::Escape("'/srv/it'\''s here'"))
    }

    It 'answers with sentinels and never uses exit' {
        $cmd = InModuleScope PnPipeline { Get-PnSweepCommand -Root '/completed' }
        $cmd | Should -Match 'PN_OK'
        $cmd | Should -Match 'PN_NO_ROOT'
        $cmd | Should -Not -Match '\bexit\b'
    }
}

Describe 'TrySweepEmptySourceDirectories on the WinSCP seam' {

    It 'sweeps the whole source in one command and counts what went' {
        $sess = New-SweepSession -Output ("/completed/A/Album`n/completed/A`n/completed/B`nPN_OK")
        $t    = New-SweepTransfer -Session $sess

        $r = $t.TrySweepEmptySourceDirectories()

        @($sess.Commands).Count | Should -Be 1
        $r.Removed | Should -Be 3
        $r.Failed  | Should -Be 0
    }

    It 'reports nothing removed when the source was already tidy' {
        $sess = New-SweepSession -Output "PN_OK`n"
        $t    = New-SweepTransfer -Session $sess
        $r    = $t.TrySweepEmptySourceDirectories()
        $r.Removed | Should -Be 0
    }

    It 'returns nothing when the source directory is missing' {
        $sess = New-SweepSession -Output "PN_NO_ROOT`n"
        $t    = New-SweepTransfer -Session $sess
        $t.TrySweepEmptySourceDirectories() | Should -BeNullOrEmpty
    }

    It 'returns nothing when no sentinel comes back at all' {
        # No shell, no find, or a reply truncated in transit. The caller must walk.
        $sess = New-SweepSession -Output ''
        $t    = New-SweepTransfer -Session $sess
        $t.TrySweepEmptySourceDirectories() | Should -BeNullOrEmpty
    }

    It 'uses the pinned scan session rather than opening its own' {
        $sess = New-SweepSession -Output "PN_OK"
        $t    = New-SweepTransfer -Session $sess
        $t.BeginSourceScan()
        [void]$t.TrySweepEmptySourceDirectories()
        [void]$t.TrySweepEmptySourceDirectories()
        $t.Opens | Should -Be 1
        $t.EndSourceScan()
    }

    It 'does not count the sentinel as a removed directory' {
        $sess = New-SweepSession -Output ("/completed/Only`nPN_OK")
        $t    = New-SweepTransfer -Session $sess
        $t.TrySweepEmptySourceDirectories().Removed | Should -Be 1
    }
}

Describe 'Remove-PnEmptySourceDirectory prefers the one command' {

    BeforeAll {
        # The in-memory tree fake from Prune.Tests.ps1, minus the parts not needed here.
        function New-CountingSweepTransfer {
            param([switch]$NoFastPath, [object]$FastResult)
            $t = [PSCustomObject]@{ Walked = 0; Asked = 0; Began = 0; Ended = 0 }
            $t | Add-Member ScriptMethod BeginSourceScan { $this.Began++ }
            $t | Add-Member ScriptMethod EndSourceScan   { $this.Ended++ }
            $t | Add-Member ScriptMethod ListUnitNames   { $this.Walked++; return @() }
            $t | Add-Member ScriptMethod ListRemoteChildren { param($p) return @() }
            $t | Add-Member ScriptMethod RemoveRemoteDirectory { param($p) return $true }
            if (-not $NoFastPath) {
                $t | Add-Member NoteProperty Fast $FastResult
                $t | Add-Member ScriptMethod TrySweepEmptySourceDirectories {
                    $this.Asked++; return $this.Fast
                }
            }
            return $t
        }
    }

    It 'uses it, and never walks, when the server can answer' {
        $t = New-CountingSweepTransfer -FastResult ([PSCustomObject]@{ Removed = 7; Failed = 0 })
        $r = InModuleScope PnPipeline -Parameters @{ tt = $t } {
            param($tt); Remove-PnEmptySourceDirectory -Transfer $tt -DeepRoots @('A')
        }
        $r.Removed | Should -Be 7
        $t.Asked   | Should -Be 1
        $t.Walked  | Should -Be 0 -Because 'one command replaced the whole sweep'
    }

    It 'falls back to the walk when the server cannot' {
        $t = New-CountingSweepTransfer -FastResult $null
        $r = InModuleScope PnPipeline -Parameters @{ tt = $t } {
            param($tt); Remove-PnEmptySourceDirectory -Transfer $tt -DeepRoots @('A')
        }
        $t.Asked  | Should -Be 1
        $t.Walked | Should -Be 1
        $r.Removed | Should -Be 0
    }

    It 'falls back for a transfer that has no fast path at all' {
        # The Local seam, and every fake written before this existed.
        $t = New-CountingSweepTransfer -NoFastPath
        InModuleScope PnPipeline -Parameters @{ tt = $t } {
            param($tt); Remove-PnEmptySourceDirectory -Transfer $tt -DeepRoots @()
        } | Out-Null
        $t.Walked | Should -Be 1
    }

    It 'pins one session either way' {
        $t = New-CountingSweepTransfer -FastResult ([PSCustomObject]@{ Removed = 1; Failed = 0 })
        InModuleScope PnPipeline -Parameters @{ tt = $t } {
            param($tt); Remove-PnEmptySourceDirectory -Transfer $tt -DeepRoots @()
        } | Out-Null
        $t.Began | Should -Be 1
        $t.Ended | Should -Be 1
    }
}
