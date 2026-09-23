<#
    Get-PnPullWork -- the half of Pull that talks to WinSCP.

    Its own docstring says it was made a named function rather than a scriptblock buried
    in the method body "so it can be driven directly against a fake session: this is the
    half that talks to WinSCP and it was previously unreachable without a server."
    NOTHING EVER DROVE IT. Get-PnPushWork got exactly that treatment in
    AlbumPathCollision.Tests.ps1 and its twin did not, so the verification half of Pull --
    the part that decides an album arrived intact -- had no test of its own.

    Transfer.ps1 is the largest single coverage gap in the module (209 missed lines,
    78.9%) and §11e of the 2026-09-21 handoff ranks it the most likely home of the next
    defect: three recorded production bugs came out of this file, and only ~14% of it had
    been read.

    WHY THE REFUSAL TEXT IS ASSERTED AND NOT JUST THE BOOLEAN. A worker runspace cannot
    log, so a refusal has to carry its own explanation home -- the same rule Get-PnPushWork
    had to learn on 2026-08-27, when six bare `return $false` paths cost a 50-minute,
    6.8GB loop the log could only describe as "ship failed (attempt N)". A verification
    that says only "no" turns a bad transfer into an unreadable one.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    # A remote server as: path -> @{ filename = length }. $Deliver is what GetFiles
    # actually writes locally, defaulting to the truth -- so a pull that loses a file or
    # truncates one can be expressed, which is the whole point of the verification.
    function New-PnFakePullServer {
        param(
            [hashtable]$Dirs     = @{},
            [hashtable]$Deliver  = $null,
            [switch]  $FailGet,
            [string[]]$Failures  = @(),
            [switch]  $ThrowOnList,
            # Names the listing reports with IsDirectory = $true. GetFiles never creates
            # them locally, so a verification that counted them would fail every album
            # with a subdirectory.
            [string[]]$Subdirs   = @()
        )

        $s = [PSCustomObject]@{
            Dirs = @{}; Deliver = $null; FailGet = [bool]$FailGet
            Failures = @($Failures); ThrowOnList = [bool]$ThrowOnList
            Subdirs = @($Subdirs); Gets = 0
        }
        foreach ($k in $Dirs.Keys) { $s.Dirs[$k] = $Dirs[$k] }
        if ($null -ne $Deliver) { $s.Deliver = $Deliver }

        $s | Add-Member ScriptMethod GetFiles {
            param($remoteGlob, $localGlob)
            $this.Gets++
            if ($this.FailGet) {
                return [PSCustomObject]@{
                    IsSuccess = $false
                    Failures  = @($this.Failures | ForEach-Object { [PSCustomObject]@{ Message = $_ } })
                }
            }
            $remote = $remoteGlob -replace '/\*$', ''
            $localDir = Split-Path -Parent $localGlob
            if (-not (Test-Path -LiteralPath $localDir)) {
                New-Item -ItemType Directory -Path $localDir -Force | Out-Null
            }
            $src = $(if ($null -ne $this.Deliver) { $this.Deliver } else { $this.Dirs[$remote] })
            if ($null -ne $src) {
                foreach ($n in $src.Keys) {
                    $bytes = New-Object byte[] ([int]$src[$n])
                    [System.IO.File]::WriteAllBytes((Join-Path $localDir $n), $bytes)
                }
            }
            return [PSCustomObject]@{ IsSuccess = $true; Failures = @() }
        }

        $s | Add-Member ScriptMethod ListDirectory {
            param($p)
            if ($this.ThrowOnList) { throw [System.IO.IOException]::new('the listing blew up') }
            $files = New-Object System.Collections.ArrayList
            if ($this.Dirs.ContainsKey($p)) {
                foreach ($n in $this.Dirs[$p].Keys) {
                    [void]$files.Add([PSCustomObject]@{
                        Name = $n; Length = [long]$this.Dirs[$p][$n]; IsDirectory = $false })
                }
            }
            foreach ($d in $this.Subdirs) {
                [void]$files.Add([PSCustomObject]@{ Name = $d; Length = [long]0; IsDirectory = $true })
            }
            return [PSCustomObject]@{ Files = @($files) }
        }
        return $s
    }

    function Invoke-PullWork {
        param($Server, $Item)
        InModuleScope PnPipeline -Parameters @{ s = $Server; i = $Item } {
            param($s, $i)
            & (Get-PnPullWork) $s $i
        }
    }
}

Describe 'Get-PnPullWork verifies what actually arrived' {
    BeforeEach {
        $script:local = Join-Path $TestDrive ('pull-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
        $script:item  = [PSCustomObject]@{ Remote = '/completed/Artist/Album'; LocalDir = $script:local }
    }

    It 'succeeds when every file arrives at the right size' {
        # TWO files, per the rule that any loop-over-items function needs a test with two
        # or more: the name and size comparisons are both loops.
        $s = New-PnFakePullServer -Dirs @{ '/completed/Artist/Album' = @{ '01.flac' = 100; '02.flac' = 250 } }
        $r = Invoke-PullWork -Server $s -Item $script:item
        $r.Success | Should -BeTrue
        $r.Reason  | Should -Be ''
        @(Get-ChildItem -LiteralPath $script:local -File).Count | Should -Be 2
    }

    It 'creates the local directory when it does not exist yet' {
        (Test-Path -LiteralPath $script:local) | Should -BeFalse
        $s = New-PnFakePullServer -Dirs @{ '/completed/Artist/Album' = @{ '01.flac' = 10 } }
        (Invoke-PullWork -Server $s -Item $script:item).Success | Should -BeTrue
        (Test-Path -LiteralPath $script:local) | Should -BeTrue
    }

    It 'reports the transfer library''s own failure text when GetFiles fails' {
        $s = New-PnFakePullServer -FailGet -Failures @('permission denied', 'connection reset')
        $r = Invoke-PullWork -Server $s -Item $script:item
        $r.Success | Should -BeFalse
        # BOTH messages, joined -- a multi-failure transfer that reported only the first
        # would hide the one that mattered.
        $r.Reason | Should -Match 'GetFiles failed'
        $r.Reason | Should -Match 'permission denied'
        $r.Reason | Should -Match 'connection reset'
    }

    It 'still says something when GetFiles fails with no detail at all' {
        # The path that exists so a refusal is never the empty string.
        $s = New-PnFakePullServer -FailGet -Failures @()
        $r = Invoke-PullWork -Server $s -Item $script:item
        $r.Success | Should -BeFalse
        $r.Reason  | Should -Match 'no detail reported'
    }

    It 'refuses when fewer files arrived than the remote holds, and says the counts' {
        $s = New-PnFakePullServer `
                -Dirs    @{ '/completed/Artist/Album' = @{ '01.flac' = 100; '02.flac' = 250 } } `
                -Deliver @{ '01.flac' = 100 }
        $r = Invoke-PullWork -Server $s -Item $script:item
        $r.Success | Should -BeFalse
        $r.Reason  | Should -Match 'remote has 2 file\(s\), local has 1'
    }

    It 'refuses when a file is MISSING by name, and names it' {
        # Same count, different names -- the case a count check alone cannot see.
        $s = New-PnFakePullServer `
                -Dirs    @{ '/completed/Artist/Album' = @{ '01.flac' = 100; '02.flac' = 250 } } `
                -Deliver @{ '01.flac' = 100; 'something-else.flac' = 250 }
        $r = Invoke-PullWork -Server $s -Item $script:item
        $r.Success | Should -BeFalse
        $r.Reason  | Should -Match "'02\.flac' did not arrive locally"
    }

    It 'refuses a TRUNCATED file, and gives both sizes' {
        # The one a name-and-count check cannot see, and the one that matters most: a
        # short audio file is a silently corrupt album.
        $s = New-PnFakePullServer `
                -Dirs    @{ '/completed/Artist/Album' = @{ '01.flac' = 100; '02.flac' = 250 } } `
                -Deliver @{ '01.flac' = 100; '02.flac' = 9 }
        $r = Invoke-PullWork -Server $s -Item $script:item
        $r.Success | Should -BeFalse
        $r.Reason  | Should -Match "'02\.flac' is 9 byte\(s\) locally, 250 remotely"
    }

    It 'carries an exception home as a reason instead of throwing into the runspace' {
        # A worker runspace cannot log; an escaping exception is a transfer that failed
        # for no recorded cause.
        #
        # The TYPE asserted loosely on purpose. PowerShell wraps anything thrown out of an
        # Add-Member ScriptMethod in a MethodInvocationException, so the fake cannot
        # reproduce the exact type WinSCP's own Session throws -- that wrapper is a
        # property of the stand-in, not of the code. What this proves is the contract that
        # matters: the catch turns a throw into a Success=$false carrying a type name and
        # the original message, rather than letting it escape the worker.
        $s = New-PnFakePullServer -Dirs @{ '/completed/Artist/Album' = @{ '01.flac' = 10 } } -ThrowOnList
        $r = Invoke-PullWork -Server $s -Item $script:item
        $r.Success | Should -BeFalse
        $r.Reason  | Should -Match 'threw \w*Exception'
        $r.Reason  | Should -Match 'the listing blew up'
    }

    It 'ignores subdirectories in the remote listing, which GetFiles never brings down' {
        # Two real files and two directory entries. Counting listing ROWS rather than
        # files would read this as "remote has 4, local has 2" and refuse every album
        # that happens to contain a folder.
        $s = New-PnFakePullServer `
                -Dirs    @{ '/completed/Artist/Album' = @{ '01.flac' = 100; '02.flac' = 250 } } `
                -Subdirs @('Artwork', 'Scans')
        $r = Invoke-PullWork -Server $s -Item $script:item
        $r.Success | Should -BeTrue -Because 'a directory is not a file that failed to arrive'
        $r.Reason  | Should -Be ''
    }

    It 'an empty remote album verifies as complete rather than failing' {
        # Nothing to compare is not a mismatch. Collect is what decides an empty album is
        # wrong; Pull's job is only to say the copy matches the source.
        $s = New-PnFakePullServer -Dirs @{ '/completed/Artist/Album' = @{} }
        (Invoke-PullWork -Server $s -Item $script:item).Success | Should -BeTrue
    }
}
