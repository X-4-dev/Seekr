<#
    Two things found by RUNNING verify-fleet-gather.ps1 against the two test-environment
    stacks on 2026-09-22 (handoff §14s), neither of which reading had shown.

    1. `.pn-claim` IS PRUNED BY TWO OF THE THREE ENUMERATION PATHS, AND NOT BY THE THIRD.
       Get-PnSourceInventoryCommand prunes `$root/.pn-*` with a comment saying that listing
       it "would hand one album to two pipelines"; ListUnitNames prunes `.pn-*` citing
       claims spec I3. ListAlbums -- the whole-source walk on BOTH seams -- prunes nothing,
       so a slot another pipeline is holding, or one of ours that has not committed yet,
       lists as an ordinary album available to be claimed again.

       It has no production caller today, which is the only reason this is a latent trap
       rather than a live defect. That is not a reason to leave it: the two live paths agree
       and this one silently disagrees, so the next caller inherits the disagreement.

    2. A COMMIT THAT FAILS MUST SAY WHY. On the real run one album of 45 answered FAILED
       and nothing anywhere recorded a reason, so the verdict was indistinguishable from a
       logic error until the move was retried by hand a minute later and succeeded. The
       cause is reproduced here exactly as it happened: an open read handle on one track
       blocks Directory.Move of the slot with "Access to the path ... is denied".
#>
BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'ListAlbums does not walk into the claim tree' {
    BeforeEach {
        $script:root = Join-Path $TestDrive 'completed'
        if (Test-Path $script:root) { Remove-Item $script:root -Recurse -Force }
        # One real album, and one claim slot holding real audio -- which is what an
        # uncommitted slot looks like on disk.
        foreach ($d in @("$script:root\Artist\Album",
                         "$script:root\.pn-claim\BOX\BATCH\a0001",
                         "$script:root\.pn-failed\2026-09-22\a0002")) {
            New-Item -ItemType Directory -Path $d -Force | Out-Null
            'audio' | Set-Content (Join-Path $d '01.flac') -NoNewline
        }
    }

    It 'the Local seam lists the album and NOT the claimed or failed slots' {
        $r = InModuleScope PnPipeline -Parameters @{ c = @{ LocalCompletedRoot = $script:root } } {
            param($c); (New-PnTransfer -Config $c -Kind 'Local').ListAlbums()
        }
        @(@($r).RelPath) | Should -Be @('Artist\Album')
    }

    It 'Get-PnAlbumDirectory skips a .pn-* subtree of the root it is given' {
        $r = @(InModuleScope PnPipeline -Parameters @{ r = $script:root } {
            param($r); Get-PnAlbumDirectory -Root $r
        })
        $r.Count | Should -Be 1
        $r[0]    | Should -BeLike '*\Artist\Album'
    }

    It 'but a .pn-* directory the caller names EXPLICITLY is still enumerated' {
        # The prune is about not straying into claim state while walking a source. An
        # operator tool pointed AT the claim tree must still be able to see inside it,
        # which is what the claim-state listings do.
        $r = @(InModuleScope PnPipeline -Parameters @{ r = "$script:root\.pn-claim" } {
            param($r); Get-PnAlbumDirectory -Root $r
        })
        $r.Count | Should -Be 1
        $r[0]    | Should -BeLike '*\a0001'
    }

    It 'the WinSCP seam lists the album and NOT the claimed slot' {
        $sess = [PSCustomObject]@{ Listed = (New-Object System.Collections.ArrayList) }
        $sess | Add-Member -MemberType ScriptMethod -Name ListDirectory -Value {
            param([string]$Path)
            [void]$this.Listed.Add($Path)
            $dir = { param($n) [PSCustomObject]@{ Name = $n; IsDirectory = $true; Length = [long]0; LastWriteTime = (Get-Date) } }
            $fil = { param($n) [PSCustomObject]@{ Name = $n; IsDirectory = $false; Length = [long]1024; LastWriteTime = (Get-Date) } }
            switch ($Path) {
                '/completed'                     { return [PSCustomObject]@{ Files = @((& $dir 'Artist'), (& $dir '.pn-claim'), (& $dir '.pn-failed')) } }
                '/completed/Artist'              { return [PSCustomObject]@{ Files = @((& $dir 'Album')) } }
                '/completed/Artist/Album'        { return [PSCustomObject]@{ Files = @((& $fil '01.flac')) } }
                '/completed/.pn-claim'           { return [PSCustomObject]@{ Files = @((& $dir 'BOX')) } }
                '/completed/.pn-claim/BOX'       { return [PSCustomObject]@{ Files = @((& $fil '01.flac')) } }
                '/completed/.pn-failed'          { return [PSCustomObject]@{ Files = @((& $fil '01.flac')) } }
            }
            return [PSCustomObject]@{ Files = @() }
        }
        $sess | Add-Member -MemberType ScriptMethod -Name Dispose -Value { }

        $t = InModuleScope PnPipeline {
            New-PnWinScpTransfer -Config @{
                SshHost = 'h'; SshUser = 'u'; SshPassword = 'p'; AcceptAnySshHostKey = $true
                CompletedPath = '/completed'; MusicDownloadPath = '/music_download'
            }
        }
        $t | Add-Member -MemberType NoteProperty -Name FakeSess -Value $sess
        $t | Add-Member -MemberType ScriptMethod -Name OpenSession -Value { return $this.FakeSess } -Force

        $r = $t.ListAlbums()
        @(@($r).RelPath) | Should -Be @('Artist\Album')
        # And it did not spend round trips walking a subtree it was going to discard.
        @($sess.Listed | Where-Object { $_ -like '*/.pn-*' }) | Should -BeNullOrEmpty
    }
}

Describe 'a local commit that fails records why' {
    It 'carries the reason the slot could not be moved' {
        $root = Join-Path $TestDrive 'commitfail'
        $slot = Join-Path $root '.pn-claim\BOX\BATCH\a0001'
        New-Item -ItemType Directory -Path $slot -Force | Out-Null
        $track = Join-Path $slot '01.flac'
        'audio' | Set-Content $track -NoNewline

        # EXACTLY the production cause (§14s): an open read handle on one track makes
        # Directory.Move of the slot throw "Access to the path ... is denied".
        $fs = [IO.File]::Open($track, 'Open', 'Read', 'Read')
        try {
            $r = InModuleScope PnPipeline -Parameters @{ r = $root } {
                param($r) Invoke-PnLocalCommit -Root $r -Name 'BOX' -BatchId 'BATCH' -Slots @('a0001')
            }
        }
        finally { $fs.Dispose() }

        $r.Verdicts['a0001'] | Should -Be 'FAILED'
        $r.Detail            | Should -Not -BeNullOrEmpty
        $r.Detail            | Should -BeLike '*a0001*'
        $r.Detail            | Should -BeLike '*denied*'
    }

    It 'says nothing when every slot commits' {
        $root = Join-Path $TestDrive 'commitok'
        New-Item -ItemType Directory -Path (Join-Path $root '.pn-claim\BOX\BATCH\a0001') -Force | Out-Null
        $r = InModuleScope PnPipeline -Parameters @{ r = $root } {
            param($r) Invoke-PnLocalCommit -Root $r -Name 'BOX' -BatchId 'BATCH' -Slots @('a0001')
        }
        $r.Verdicts['a0001'] | Should -Be 'COMMITTED'
        $r.Detail            | Should -BeNullOrEmpty
    }
}

Describe 'Invoke-PnCommitChunk surfaces the seam detail' {
    It 'logs the reason a commit failed, rather than only the verdict' {
        $cfg = @{
            Root = $TestDrive; StateDir = (Join-Path $TestDrive 'st'); LogDir = (Join-Path $TestDrive 'lg')
            BatchesDir = (Join-Path $TestDrive 'b'); NtfyUrl = ''
        }
        foreach ($k in @('StateDir', 'LogDir', 'BatchesDir')) { New-Item -ItemType Directory -Path $cfg[$k] -Force | Out-Null }

        $t = [PSCustomObject]@{}
        $t | Add-Member -MemberType ScriptMethod -Name SupportsClaims -Value { return $true }
        $t | Add-Member -MemberType ScriptMethod -Name CommitAlbums -Value {
            param([string]$Name, [string]$BatchId, [string[]]$Slots)
            $r = [PSCustomObject]@{ Status = 'ok'; Detail = "a0001: the handle was held"; Verdicts = @{} }
            foreach ($s in @($Slots)) { $r.Verdicts[$s] = 'FAILED' }
            return $r
        }
        $set = [PSCustomObject]@{}
        $set | Add-Member -MemberType ScriptMethod -Name Source -Value { param([string]$n) return $t }

        InModuleScope PnPipeline -Parameters @{ c = $cfg; ts = $set } {
            param($c, $ts)
            $m = New-PnManifest -BatchId 'BATCH' -Units @(@{
                Name = 'Artist'
                Albums = @([PSCustomObject]@{ RelPath = 'Artist\Album'; TrackCount = 1; Bytes = 10; Source = 'stack1' })
            }) -Now (Get-Date)
            foreach ($a in @($m.Albums)) {
                Add-PnManifestProperty -Manifest $a -Name 'ClaimSlot'    -Value 'a0001'
                Add-PnManifestProperty -Manifest $a -Name 'ClaimRelPath' -Value '.pn-claim/BOX/BATCH/a0001'
            }
            $null = Invoke-PnCommitChunk -Config $c -TransferSet $ts -Manifest $m -Albums @($m.Albums) -Cache @{}
        }

        $log = @(Get-ChildItem -LiteralPath $cfg.LogDir -Filter '*.log' | ForEach-Object { Get-Content -LiteralPath $_.FullName })
        ($log -join "`n") | Should -BeLike '*the handle was held*'
    }
}
