<#
    Pull deletes the album directory it took and nothing else, so the artist directory
    above it is left behind empty once the pipeline has consumed the whole unit. Those
    shells are not merely untidy: Get-PnBoundedBatchUnit lists every top-level entry on
    every tick, and ListUnitAlbums on an empty one still costs an SFTP round trip -- ~0.83s
    measured, forever, for a directory that will never hold work again.

    The sweep is deliberately NOT a full recursive walk of CompletedPath. That is the
    ~16-minute enumeration Private/Batch.ps1 exists to avoid, and it grows with the backlog
    rather than with the batch. Instead it descends only into the units this batch actually
    consumed -- which are empty, so the descent is one listing each -- and gives every other
    top-level entry a single listing with no descent. The cost is bounded by the batch plus
    the WIDTH of the source, never by its depth. The deliberate gap: an empty directory
    nested inside an artist that still holds other albums survives until that artist is
    consumed.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

# A transfer whose source is an in-memory tree, so the algorithm can be tested without a
# server and -- more to the point -- so the tests can assert what it did NOT list.
# Defined in BeforeAll because that is the scope Pester makes visible to the It blocks.
function New-FakeSourceTransfer {
    param([hashtable]$Tree, [string[]]$FailRemovalOf = @())

    # $Tree maps a relative path to its children: @{ '' = @('Artist'); 'Artist' = @('Album')
    # ... } with a name ending in '/' meaning a subdirectory. Absent key = empty directory.
    $obj = [PSCustomObject]@{
        Tree     = $Tree
        Listed   = (New-Object System.Collections.ArrayList)
        Removed  = (New-Object System.Collections.ArrayList)
        FailList = $FailRemovalOf
    }

    $obj | Add-Member -MemberType NoteProperty -Name Began -Value 0
    $obj | Add-Member -MemberType NoteProperty -Name Ended -Value 0
    $obj | Add-Member -MemberType NoteProperty -Name ThrowOnList -Value ''

    $obj | Add-Member -MemberType ScriptMethod -Name BeginSourceScan -Value { $this.Began++ }
    $obj | Add-Member -MemberType ScriptMethod -Name EndSourceScan   -Value { $this.Ended++ }

    $obj | Add-Member -MemberType ScriptMethod -Name ListUnitNames -Value {
        [void]$this.Listed.Add('')
        return @(@($this.Tree['']) | Where-Object { $_ -like '*/' } | ForEach-Object { $_.TrimEnd('/') })
    }

    $obj | Add-Member -MemberType ScriptMethod -Name ListRemoteChildren -Value {
        param([string]$RelPath)
        [void]$this.Listed.Add($RelPath)
        if ($this.ThrowOnList -and $this.ThrowOnList -eq $RelPath) { throw "listing failed for $RelPath" }
        $kids = @($this.Tree[$RelPath])
        return @($kids | Where-Object { $null -ne $_ } | ForEach-Object {
            [PSCustomObject]@{ Name = $_.TrimEnd('/'); IsDirectory = $_.EndsWith('/') }
        })
    }

    $obj | Add-Member -MemberType ScriptMethod -Name RemoveRemoteDirectory -Value {
        param([string]$RelPath)
        if ($this.FailList -contains $RelPath) { return $false }
        [void]$this.Removed.Add($RelPath)

        # Removing it really removes it, so a re-listing of the parent sees the truth.
        $this.Tree.Remove($RelPath)
        $leaf   = ($RelPath -split '\\')[-1]
        $parent = ''
        if ($RelPath -match '\\') { $parent = $RelPath.Substring(0, $RelPath.LastIndexOf('\')) }
        if ($this.Tree.ContainsKey($parent)) {
            $this.Tree[$parent] = @(@($this.Tree[$parent]) | Where-Object { $_ -ne "$leaf/" })
        }
        return $true
    }

    return $obj
}
}

Describe 'Remove-PnEmptySourceDirectory' {

    It 'removes a top-level entry that holds nothing' {
        $t = New-FakeSourceTransfer -Tree @{ '' = @('Gone/') }
        $r = InModuleScope PnPipeline -Parameters @{ tt = $t } {
            param($tt); Remove-PnEmptySourceDirectory -Transfer $tt -DeepRoots @()
        }
        $t.Removed | Should -Be @('Gone')
        $r.Removed | Should -Be 1
    }

    It 'keeps a top-level entry that still holds a file' {
        $t = New-FakeSourceTransfer -Tree @{ '' = @('Keep/'); 'Keep' = @('01.flac') }
        $r = InModuleScope PnPipeline -Parameters @{ tt = $t } {
            param($tt); Remove-PnEmptySourceDirectory -Transfer $tt -DeepRoots @()
        }
        @($t.Removed).Count | Should -Be 0
        $r.Removed | Should -Be 0
    }

    It 'never removes the root of the source itself' {
        # An empty CompletedPath must stay: it is the directory the pipeline reads from.
        $t = New-FakeSourceTransfer -Tree @{ '' = @() }
        InModuleScope PnPipeline -Parameters @{ tt = $t } {
            param($tt); Remove-PnEmptySourceDirectory -Transfer $tt -DeepRoots @()
        } | Out-Null
        $t.Removed | Should -Not -Contain ''
        @($t.Removed).Count | Should -Be 0
    }

    It 'collapses a nested shell bottom-up in one pass, for a unit the batch consumed' {
        # Artist\Album is what Pull emptied; Artist is what it left behind.
        $t = New-FakeSourceTransfer -Tree @{ '' = @('Artist/'); 'Artist' = @('Album/') }
        $r = InModuleScope PnPipeline -Parameters @{ tt = $t } {
            param($tt); Remove-PnEmptySourceDirectory -Transfer $tt -DeepRoots @('Artist')
        }
        $t.Removed | Should -Be @('Artist\Album', 'Artist')
        $r.Removed | Should -Be 2
    }

    It 'keeps a consumed unit that still has an album with files in it' {
        # A delete that failed leaves its album behind; the artist must survive with it.
        $t = New-FakeSourceTransfer -Tree @{
            '' = @('Artist/'); 'Artist' = @('Empty/', 'Left/'); 'Artist\Left' = @('01.flac') }
        InModuleScope PnPipeline -Parameters @{ tt = $t } {
            param($tt); Remove-PnEmptySourceDirectory -Transfer $tt -DeepRoots @('Artist')
        } | Out-Null
        $t.Removed | Should -Be @('Artist\Empty')
    }

    It 'removes a shell several levels deep even in an entry the batch did not consume' {
        # The shape earlier batches left behind: a multi-disc artist whose albums were all
        # taken leaves Artist\Album\ with nothing in it. That artist is empty, so Assemble
        # never selects it again, so it is never a deep root -- and a one-level check would
        # see "has a child" and skip it forever. Self-perpetuating clutter.
        $t = New-FakeSourceTransfer -Tree @{
            '' = @('Old/'); 'Old' = @('Album/'); 'Old\Album' = @('CD1/') }
        $r = InModuleScope PnPipeline -Parameters @{ tt = $t } {
            param($tt); Remove-PnEmptySourceDirectory -Transfer $tt -DeepRoots @()
        }
        $t.Removed | Should -Be @('Old\Album\CD1', 'Old\Album', 'Old')
        $r.Removed | Should -Be 3
    }

    It 'abandons an entry the batch did not consume as soon as it finds a file' {
        # The bounded-cost property, and the reason this is not simply a recursive walk:
        # descending everywhere is the ~16-minute enumeration Get-PnBoundedBatchUnit was
        # written to avoid. A file anywhere in an entry means the entry is live, so there
        # is nothing to reclaim at its root and the descent stops there.
        $t = New-FakeSourceTransfer -Tree @{
            '' = @('Other/')
            'Other'        = @('Album/', 'Later/')
            'Other\Album'  = @('01.flac')
            'Other\Later'  = @('Disc/')
        }
        InModuleScope PnPipeline -Parameters @{ tt = $t } {
            param($tt); Remove-PnEmptySourceDirectory -Transfer $tt -DeepRoots @()
        } | Out-Null
        $t.Listed  | Should -Not -Contain 'Other\Later\Disc'
        @($t.Removed).Count | Should -Be 0
    }

    It 'still descends a consumed unit past a sibling that holds files' {
        # A deep root is expected to be empty, so it gets the thorough treatment: a live
        # album next door must not stop the shell beside it being reclaimed.
        $t = New-FakeSourceTransfer -Tree @{
            '' = @('Artist/')
            'Artist'       = @('Live/', 'Shell/')
            'Artist\Live'  = @('01.flac')
            'Artist\Shell' = @('CD1/')
        }
        InModuleScope PnPipeline -Parameters @{ tt = $t } {
            param($tt); Remove-PnEmptySourceDirectory -Transfer $tt -DeepRoots @('Artist')
        } | Out-Null
        $t.Removed | Should -Be @('Artist\Shell\CD1', 'Artist\Shell')
    }

    It 'sweeps past a name that is legal on the server and illegal on Windows' {
        # These are REMOTE keys, not local paths, and the source is Linux: 'AC|DC' and
        # 'Album: Live?' are ordinary there. Joining them with [IO.Path]::Combine threw
        # "Illegal characters in path", the phase's best-effort catch swallowed it, and the
        # ENTIRE sweep was silently lost -- so /completed refilled with empty artist
        # directories, which is the exact fault the sweep was added to fix. Reproduced
        # against a real server.
        $t = New-FakeSourceTransfer -Tree @{
            '' = @('AC|DC/', 'Artist 1/')
            'AC|DC'          = @('Album: Live?/')
            'AC|DC\Album: Live?' = @()
            'Artist 1'       = @()
        }
        $r = InModuleScope PnPipeline -Parameters @{ tt = $t } {
            param($tt); Remove-PnEmptySourceDirectory -Transfer $tt -DeepRoots @('AC|DC')
        }
        $r.Removed | Should -Be 3
        $t.Removed | Should -Contain 'AC|DC\Album: Live?'
        $t.Removed | Should -Contain 'AC|DC'
        $t.Removed | Should -Contain 'Artist 1'
    }

    It 'opens one scan session for the whole sweep' {
        # Not a detail: the WinSCP transfer's OpenSession builds a NEW SSH session every
        # call and disposes it, so a per-directory primitive would pay a full handshake per
        # directory. That is far more than the round trip this sweep is budgeted for.
        $t = New-FakeSourceTransfer -Tree @{ '' = @('A/', 'B/', 'C/') }
        InModuleScope PnPipeline -Parameters @{ tt = $t } {
            param($tt); Remove-PnEmptySourceDirectory -Transfer $tt -DeepRoots @('A')
        } | Out-Null
        $t.Began | Should -Be 1
        $t.Ended | Should -Be 1
    }

    It 'closes the scan session, and REPORTS, when a listing throws' {
        # The contract changed with the fleet. A listing failure used to propagate out
        # of the sweep; with N sources that would let one dead stack stop the others
        # being swept at all. It is now reported as a skipped source, and the session
        # is still closed on the way out.
        $t = New-FakeSourceTransfer -Tree @{ '' = @('A/') }
        $t.ThrowOnList = 'A'
        $r = InModuleScope PnPipeline -Parameters @{ tt = $t } {
            param($tt); Remove-PnEmptySourceDirectory -Transfer $tt -DeepRoots @('A')
        }
        @($r.Skipped) | Should -Be @('default')
        $t.Ended      | Should -Be 1
    }

    It 'counts a removal it could not make and carries on to the next entry' {
        $t = New-FakeSourceTransfer -Tree @{ '' = @('Stuck/', 'Fine/') } -FailRemovalOf @('Stuck')
        $r = InModuleScope PnPipeline -Parameters @{ tt = $t } {
            param($tt); Remove-PnEmptySourceDirectory -Transfer $tt -DeepRoots @()
        }
        $r.Failed  | Should -Be 1
        $r.Removed | Should -Be 1
        $t.Removed | Should -Be @('Fine')
    }
}

Describe 'Both transfer kinds answer the sweep' {

    It 'exposes the same four methods on Local and WinScp' {
        # The WinSCP half cannot be exercised without a server, so this at least pins that
        # it EXISTS. A sweep that works locally and typos its way through the remote branch
        # would otherwise reach production untested.
        $missing = InModuleScope PnPipeline {
            $local = New-PnTransfer -Config @{ LocalCompletedRoot = 'x'; LocalMusicDownloadRoot = 'y' } -Kind 'Local'
            $remote = New-PnWinScpTransfer -Config @{
                SshHost = 'h'; SshUser = 'u'; SshPassword = 'p'; AcceptAnySshHostKey = $true
                CompletedPath = '/c'; MusicDownloadPath = '/m' }

            $out = @()
            foreach ($m in @('BeginSourceScan', 'EndSourceScan', 'ListRemoteChildren', 'RemoveRemoteDirectory')) {
                if (-not $local.PSObject.Methods[$m])  { $out += "Local.$m" }
                if (-not $remote.PSObject.Methods[$m]) { $out += "WinScp.$m" }
            }
            return $out
        }
        @($missing) | Should -BeNullOrEmpty
    }
}

Describe 'Local source primitives' {

    BeforeEach {
        $script:src = Join-Path $TestDrive ('src' + [guid]::NewGuid().ToString('n'))
        New-Item -ItemType Directory -Path $script:src -Force | Out-Null
        $script:cfg = @{ LocalCompletedRoot = $script:src }
    }

    It 'lists files and directories apart' {
        New-Item -ItemType Directory -Path (Join-Path $script:src 'Artist\Album') -Force | Out-Null
        'x' | Set-Content -LiteralPath (Join-Path $script:src 'Artist\note.txt') -NoNewline

        $kids = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $t = New-PnTransfer -Config $c -Kind 'Local'
            @($t.ListRemoteChildren('Artist'))
        }
        @($kids).Count | Should -Be 2
        ($kids | Where-Object { $_.Name -eq 'Album' }).IsDirectory   | Should -BeTrue
        ($kids | Where-Object { $_.Name -eq 'note.txt' }).IsDirectory | Should -BeFalse
    }

    It 'counts a hidden file, so a directory holding only one is not called empty' {
        $d = Join-Path $script:src 'Hidden'
        New-Item -ItemType Directory -Path $d -Force | Out-Null
        $f = Join-Path $d '.nfo'
        'x' | Set-Content -LiteralPath $f -NoNewline
        (Get-Item -LiteralPath $f -Force).Attributes = 'Hidden'

        $kids = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $t = New-PnTransfer -Config $c -Kind 'Local'
            @($t.ListRemoteChildren('Hidden'))
        }
        @($kids).Count | Should -Be 1
    }

    It 'removes an empty directory' {
        New-Item -ItemType Directory -Path (Join-Path $script:src 'Empty') -Force | Out-Null
        $ok = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $t.RemoveRemoteDirectory('Empty')
        }
        $ok | Should -BeTrue
        Test-Path -LiteralPath (Join-Path $script:src 'Empty') | Should -BeFalse
    }

    It 'refuses to remove a directory that is not empty, rather than deleting its contents' {
        # The guarantee that makes the sweep safe against a download landing between the
        # listing and the removal: the OS itself refuses a non-empty rmdir.
        $d = Join-Path $script:src 'Full'
        New-Item -ItemType Directory -Path $d -Force | Out-Null
        'x' | Set-Content -LiteralPath (Join-Path $d '01.flac') -NoNewline

        $ok = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $t = New-PnTransfer -Config $c -Kind 'Local'
            $t.RemoveRemoteDirectory('Full')
        }
        $ok | Should -BeFalse
        Test-Path -LiteralPath (Join-Path $d '01.flac') | Should -BeTrue
    }
}
