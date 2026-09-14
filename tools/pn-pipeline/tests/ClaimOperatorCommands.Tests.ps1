BeforeDiscovery {
    . "$PSScriptRoot\ClaimTestHelpers.ps1"
    $script:NoBash = ($null -eq (Get-PnTestBash))
}

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
    . "$PSScriptRoot\ClaimTestHelpers.ps1"

    # The operator commands over the REAL WinSCP seam (ListClaims, ReapBatch, ExpireOwner and
    # their remote parsers), with only the session replaced by Git Bash. The Describe below
    # used to run them on the Local seam alone.
    function Invoke-PnCommandOverBash {
        param([string]$ConfigPath, [string]$RootMsys, $Session, [hashtable]$Arguments)
        InModuleScope PnPipeline -Parameters @{ p = $ConfigPath; r = $RootMsys; s = $Session; a = $Arguments } {
            param($p, $r, $s, $a)
            $script:obRoot = $r
            $script:obSess = $s
            Mock New-PnCommandTransferSet {
                $t = New-PnWinScpTransfer -Config @{
                    SshHost = 'h'; SshUser = 'u'; SshPassword = 'p'; AcceptAnySshHostKey = $true
                    CompletedPath = $script:obRoot; MusicDownloadPath = '/music_download' }
                $t | Add-Member NoteProperty FakeSess $script:obSess
                $t | Add-Member ScriptMethod OpenSession { return $this.FakeSess } -Force
                ConvertTo-PnTransferSet -InputObject $t
            }
            @(Invoke-PnCommand -ConfigPath $p -TransferKind WinScp @a)
        }
    }

    function New-CommandWorld {
        param([string]$Dir)
        $stack = Join-Path $Dir 'stack'
        New-PnTestAlbum -Path (Join-Path $stack 'Artist\One')
        New-PnTestAlbum -Path (Join-Path $stack 'Artist\Two')
        $cfgPath = Join-Path $Dir 'config.psd1'
        @(
            '@{'
            "    Root = '$Dir\root'"
            "    DownloadSession = 'x'"
            "    CompletedPath = '/completed'"
            "    MusicDownloadPath = '/music_download'"
            "    LocalCompletedRoot = '$stack'"
            "    LocalMusicDownloadRoot = '$Dir\dest'"
            "    PnExePath = 'C:\Windows\System32\notepad.exe'"
            "    PnInputDir = '$Dir\in'"
            "    PnOutputDir = '$Dir\out'"
            "    NtfyUrl = 'http://127.0.0.1:9/x'"
            "    PipelineName = 'pnA'"
            '}'
        ) -join "`r`n" | Set-Content -LiteralPath $cfgPath -Encoding UTF8
        return [PSCustomObject]@{ Config = $cfgPath; Stack = $stack }
    }
}

Describe 'claims and release-claims' {
    BeforeEach {
        $script:dir = Join-Path $TestDrive ('o' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $script:w = New-CommandWorld -Dir $script:dir
        $null = InModuleScope PnPipeline -Parameters @{ s = $script:w.Stack } {
            param($s)
            Invoke-PnLocalClaim -Root $s -Name 'pnB' -Token ('b' * 32) -BatchId 'B9' `
                -Items @([PSCustomObject]@{ Slot = 'a0001'; RelPath = 'Artist\One' })
        }
    }

    It 'lists another pipeline''s batch' {
        $rows = @(Invoke-PnCommand -ConfigPath $script:w.Config -Command claims -TransferKind Local)
        $row = @($rows | Where-Object { $_.Kind -eq 'claim' })[0]
        $row.Pipeline | Should -Be 'pnB'
        $row.Slots | Should -Be 1
        $row.Mine | Should -BeFalse
    }

    It 'refuses to release a fresh foreign batch without -Force, and releases it with -Force' {
        { Invoke-PnCommand -ConfigPath $script:w.Config -Command release-claims -Pipeline pnB -TransferKind Local } |
            Should -Throw '*-Force*'
        Test-Path -LiteralPath (Join-Path $script:w.Stack 'Artist\One') | Should -BeFalse
        $rows = @(Invoke-PnCommand -ConfigPath $script:w.Config -Command release-claims -Pipeline pnB -Force -TransferKind Local)
        $rows[0].Released | Should -Be 1
        Test-Path -LiteralPath (Join-Path $script:w.Stack 'Artist\One\01.mp3') | Should -BeTrue
    }

    It 'releases a stale foreign batch without -Force' {
        Set-PnTestDirAge -Path (Join-Path $script:w.Stack '.pn-claim\pnB\B9') -Minutes 120
        $rows = @(Invoke-PnCommand -ConfigPath $script:w.Config -Command release-claims -Pipeline pnB -TransferKind Local)
        $rows[0].Released | Should -Be 1
    }

    It 'refuses to release this pipeline''s claims while its batch is active' {
        $cfg = InModuleScope PnPipeline -Parameters @{ p = $script:w.Config } { param($p) Get-PnConfig -Path $p }
        $null = InModuleScope PnPipeline -Parameters @{ c = $cfg; s = $script:w.Stack } {
            param($c, $s)
            Initialize-PnDirectories -Config $c
            $id = Get-PnPipelineIdentity -Config $c
            $null = Invoke-PnLocalClaim -Root $s -Name $id.Name -Token $id.Token -BatchId 'ACTIVE' `
                -Items @([PSCustomObject]@{ Slot = 'a0001'; RelPath = 'Artist\Two' })
            $alb = [PSCustomObject]@{ RelPath = 'Artist\Two'; TrackCount = 2; Bytes = [long]200; Source = 'default'
                                      ClaimSlot = 'a0001'; ClaimRelPath = ".pn-claim/$($id.Name)/ACTIVE/a0001" }
            $u = [PSCustomObject]@{ Name = 'Artist'; Albums = @($alb); TrackCount = 2; Bytes = [long]200; OldestWrite = (Get-Date) }
            Save-PnManifest -Config $c -Manifest (New-PnManifest -BatchId 'ACTIVE' -Units @($u) -Now (Get-Date))
        }
        { Invoke-PnCommand -ConfigPath $script:w.Config -Command release-claims -Pipeline pnA -TransferKind Local } |
            Should -Throw '*active*'
    }
}

Describe 'claims and release-claims through the WinSCP seam' -Skip:$script:NoBash {
    BeforeEach {
        $script:dir  = Join-Path $TestDrive ('r' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $script:w    = New-CommandWorld -Dir $script:dir
        $script:msys = ConvertTo-PnMsysPath -Path $script:w.Stack
        $script:bash = New-PnBashSession -Bash (Get-PnTestBash)
        # The foreign claim is made through the WinSCP seam as well.
        $null = InModuleScope PnPipeline -Parameters @{ r = $script:msys; s = $script:bash } {
            param($r, $s)
            $t = New-PnWinScpTransfer -Config @{
                SshHost = 'h'; SshUser = 'u'; SshPassword = 'p'; AcceptAnySshHostKey = $true
                CompletedPath = $r; MusicDownloadPath = '/music_download' }
            $t | Add-Member NoteProperty FakeSess $s
            $t | Add-Member ScriptMethod OpenSession { return $this.FakeSess } -Force
            $t.ClaimAlbums('pnB', ('b' * 32), 'B9', @([PSCustomObject]@{ Slot = 'a0001'; RelPath = 'Artist\One' }))
        }
    }

    It 'lists another pipeline''s batch' {
        $rows = @(Invoke-PnCommandOverBash -ConfigPath $script:w.Config -RootMsys $script:msys -Session $script:bash -Arguments @{ Command = 'claims' })
        $row = @($rows | Where-Object { $_.Kind -eq 'claim' })[0]
        $row.Pipeline | Should -Be 'pnB'
        $row.Batch | Should -Be 'B9'
        $row.Slots | Should -Be 1
        $row.Mine | Should -BeFalse
        $row.IdleMinutes | Should -BeGreaterOrEqual 0
    }

    It 'refuses a fresh foreign batch without -Force; with -Force releases its albums and KEEPS its tombstoned directory' {
        # -Force releases the ALBUMS at once. It does not remove the batch directory or the
        # owner marker: the reap's own renames refresh the directory's mtime, so it only expires
        # after 7 x ClaimReleaseMinutes idle, and ExpireOwner waits for that. That is the safety
        # property, not a gap -- the .committed tombstones are what tell a box that is still
        # alive ALREADY rather than CEDED, and CEDED makes it discard what may be the only copy.
        { Invoke-PnCommandOverBash -ConfigPath $script:w.Config -RootMsys $script:msys -Session $script:bash `
              -Arguments @{ Command = 'release-claims'; Pipeline = 'pnB' } } | Should -Throw '*-Force*'
        Test-Path -LiteralPath (Join-Path $script:w.Stack 'Artist\One') | Should -BeFalse

        $rows = @(Invoke-PnCommandOverBash -ConfigPath $script:w.Config -RootMsys $script:msys -Session $script:bash `
                      -Arguments @{ Command = 'release-claims'; Pipeline = 'pnB'; Force = $true })
        $rows[0].Released | Should -Be 1
        Test-Path -LiteralPath (Join-Path $script:w.Stack 'Artist\One\01.mp3') | Should -BeTrue

        $after = @(Invoke-PnCommandOverBash -ConfigPath $script:w.Config -RootMsys $script:msys -Session $script:bash -Arguments @{ Command = 'claims' })
        $b9 = @($after | Where-Object { $_.Kind -eq 'claim' -and $_.Batch -eq 'B9' })
        $b9.Count | Should -Be 1 -Because 'the emptied batch directory is kept until it has been idle 7 x ClaimReleaseMinutes'
        $b9[0].Slots | Should -Be 0
        Test-Path -LiteralPath (Join-Path $script:w.Stack ('.pn-claim\pnB\.owner-' + ('b' * 32))) | Should -BeTrue
    }

    It 'releases a stale foreign batch without -Force' {
        Set-PnTestDirAge -Path (Join-Path $script:w.Stack '.pn-claim\pnB\B9') -Minutes 120
        $rows = @(Invoke-PnCommandOverBash -ConfigPath $script:w.Config -RootMsys $script:msys -Session $script:bash `
                      -Arguments @{ Command = 'release-claims'; Pipeline = 'pnB' })
        $rows[0].Released | Should -Be 1
        Test-Path -LiteralPath (Join-Path $script:w.Stack 'Artist\One\01.mp3') | Should -BeTrue
    }
}
