<#
    What a batch does when it gives up on an album (spec C and D): it releases the claim at
    once and cools the album off on the ladder, and only a give-up past the ladder's end
    moves it to .pn-failed. The old "evidence" rule is gone: only album-level failures are
    counted now (spec A), which is the stronger evidence.
#>
BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-GuWorld {
        param([string]$Root, [string]$ReleaseVerdict = 'RELEASED', [switch]$NoClaimRoute)
        InModuleScope PnPipeline -Parameters @{ r = $Root; v = $ReleaseVerdict; nr = [bool]$NoClaimRoute } {
            param($r, $v, $nr)
            $c = @{ StateDir = (Join-Path $r 'state'); LogDir = (Join-Path $r 'logs'); BatchesDir = (Join-Path $r 'batches')
                    PnInputDir = (Join-Path $r 'in'); MaxTransientAttempts = 2; StackFailedRetentionDays = 7
                    PullCoolOffHours = @(1, 6); PipelineName = 'pnA'; MaxAlbumDisambiguation = 20 }
            foreach ($d in $c.StateDir, $c.LogDir, $c.BatchesDir, $c.PnInputDir) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
            $album = [PSCustomObject]@{ RelPath = 'Artist\Album'; Source = 'stack1'; TrackCount = 2; Bytes = 200
                                        Status = 'pending'; ClaimSlot = 'a0001'; Committed = $false }
            $man = [PSCustomObject]@{ BatchId = 'B1'; Phase = 'assembled'; Albums = @($album) }
            New-Item -ItemType Directory -Path (Join-Path $c.BatchesDir 'B1') -Force | Out-Null
            $t = [PSCustomObject]@{ Released = 0; Failed = 0; Verdict = $v }
            $t | Add-Member ScriptMethod SupportsClaims { $true }
            $t | Add-Member ScriptMethod ReleaseAlbums {
                param($n, $b, $slots, $cap)
                $this.Released++
                $vv = @{}; foreach ($s in @($slots)) { $vv[$s] = [PSCustomObject]@{ Verdict = $this.Verdict; Extra = '' } }
                [PSCustomObject]@{ Status = 'ok'; Detail = ''; Verdicts = $vv }
            }
            $t | Add-Member ScriptMethod FailAlbums {
                param($n, $b, $slots)
                $this.Failed++
                $vv = @{}; foreach ($s in @($slots)) { $vv[$s] = [PSCustomObject]@{ Verdict = 'MOVED'; Extra = '2026-09-30/pnA+B1+a0001' } }
                [PSCustomObject]@{ Status = 'ok'; Detail = ''; Verdicts = $vv }
            }
            $ts = [PSCustomObject]@{}
            if ($nr) { $ts | Add-Member ScriptMethod Source { param($n) throw 'no claim route' } }
            else { $ts | Add-Member ScriptMethod Source ({ param($n) $t }.GetNewClosure()) }
            [PSCustomObject]@{ Config = $c; Manifest = $man; Album = $album; Transfer = $t; Set = $ts }
        }
    }

    function Invoke-GuBatch {
        # One batch's worth of failures: MaxTransientAttempts (2) of them, the last one gives up.
        param($W)
        InModuleScope PnPipeline -Parameters @{ w = $W } {
            param($w)
            $w.Album.Status = 'pending'
            foreach ($i in 1..2) { $null = Invoke-PnPullFailure -Config $w.Config -TransferSet $w.Set -Manifest $w.Manifest -Album $w.Album -Cache @{} }
        }
    }

    function Get-GuCounter {
        param($W)
        InModuleScope PnPipeline -Parameters @{ w = $W } {
            param($w)
            $k = Get-PnPullAttemptKey -Source 'stack1' -RelPath 'Artist\Album'
            $p = Get-PnAttemptPath -Config $w.Config -Key $k
            if (Test-Path -LiteralPath $p) { Import-PowerShellDataFile -LiteralPath $p } else { $null }
        }
    }
}

Describe 'A give-up inside the ladder' {
    It 'releases the claim at once, cools the album off 1h, resets its count, and retires it from the batch' {
        $w = New-GuWorld -Root (Join-Path $TestDrive 'g1')
        $before = Get-Date
        Invoke-GuBatch -W $w
        $w.Transfer.Released | Should -Be 1
        $w.Transfer.Failed | Should -Be 0
        $w.Album.Status | Should -Be 'quarantined'
        $w.Album.PSObject.Properties['ReleasePending'] | Should -BeNullOrEmpty -Because 'the release answered RELEASED'
        $t = Get-GuCounter -W $w
        $t.GiveUps | Should -Be 1
        $t.pull | Should -Be 0
        ([datetime]::Parse($t.NotBefore)).ToUniversalTime() | Should -BeGreaterThan $before.ToUniversalTime().AddMinutes(59)
    }

    It 'marks the album ReleasePending when the release did not land' {
        $w = New-GuWorld -Root (Join-Path $TestDrive 'g2') -ReleaseVerdict 'STUCK'
        Invoke-GuBatch -W $w
        $w.Album.ReleasePending | Should -BeTrue
        $w.Album.Status | Should -Be 'quarantined'
    }
}

Describe 'Past the ladder' {
    It 'moves the album to .pn-failed on the give-up after the last step, and clears its counter' {
        $w = New-GuWorld -Root (Join-Path $TestDrive 'g3')
        foreach ($b in 1..3) { Invoke-GuBatch -W $w }   # ladder @(1, 6): give-ups 1, 2 cool off; 3 is past it
        $w.Transfer.Released | Should -Be 2
        $w.Transfer.Failed | Should -Be 1
        Get-GuCounter -W $w | Should -BeNullOrEmpty -Because 'the album left CompletedPath, so its counter guards nothing'
    }
}

Describe 'No claim route to move the album' {
    It 'cools it off where it is, keeps the counter, and flags the held slot for release' {
        $w = New-GuWorld -Root (Join-Path $TestDrive 'g4') -NoClaimRoute
        Invoke-GuBatch -W $w
        $t = Get-GuCounter -W $w
        $t.GiveUps | Should -Be 1
        $t.NotBefore | Should -Not -BeNullOrEmpty
        $w.Album.ReleasePending | Should -BeTrue
        $w.Album.Status | Should -Be 'quarantined'
    }
}

Describe 'The give-up path says what it decided and why (spec H)' {
    It 'logs each counted attempt, then the give-up with its cause, release outcome and not-before time' {
        $w = New-GuWorld -Root (Join-Path $TestDrive 'g6')
        Invoke-GuBatch -W $w
        $recs = InModuleScope PnPipeline -Parameters @{ w = $w } {
            param($w)
            [PSCustomObject]@{
                Attempts = @(Get-PnDecisionLine -Config $w.Config -Event 'attempt' -Album 'Artist\Album')
                GiveUp   = @(Get-PnDecisionLine -Config $w.Config -Event 'giveup' -Album 'Artist\Album')
            }
        }
        $recs.Attempts.Count | Should -Be 2
        $recs.Attempts[0].Message | Should -Match '^pull attempt 1 of 2 from ''stack1'' failed and is counted against this album; cause: pull failed \(the stack answered about this album\); next: retried in the next Pull pass$'
        $recs.Attempts[1].Message | Should -Match 'next: this batch gives up on it now$'
        $recs.GiveUp.Count | Should -Be 1
        $recs.GiveUp[0].Level | Should -Be 'WARN'
        $recs.GiveUp[0].Batch | Should -Be 'B1'
        $recs.GiveUp[0].Message | Should -Match '^this batch gave up on it \(give-up 1 of 2 before \.pn-failed\); cause: 2 counted failure\(s\) since it last pulled or was given up on; the last: pull failed; next: released back to ''stack1'' \(RELEASED\); it cools off 1h and is not selected on this box before '
    }

    It 'logs the move to .pn-failed at ERROR with how many batches it failed in' {
        $w = New-GuWorld -Root (Join-Path $TestDrive 'g7')
        foreach ($b in 1..3) { Invoke-GuBatch -W $w }
        $rec = InModuleScope PnPipeline -Parameters @{ w = $w } { param($w) @(Get-PnDecisionLine -Config $w.Config -Event 'pn-failed')[0] }
        $rec.Level | Should -Be 'ERROR'
        $rec.Message | Should -Match '^moved to \.pn-failed/.+; cause: give-up 3: it failed in 3 batches, past the last cool-off \(2 step\(s\)\); .+; next: it is deleted after 7 day\(s\)'
    }

    It 'keeps the counter and says so when the move to .pn-failed did not happen' {
        $w = New-GuWorld -Root (Join-Path $TestDrive 'g8')
        $w.Transfer | Add-Member ScriptMethod FailAlbums {
            param($n, $b, $slots)
            $vv = @{}; foreach ($s in @($slots)) { $vv[$s] = [PSCustomObject]@{ Verdict = 'FAILED'; Extra = '' } }
            [PSCustomObject]@{ Status = 'ok'; Detail = ''; Verdicts = $vv }
        } -Force
        foreach ($b in 1..3) { Invoke-GuBatch -W $w }
        $t = Get-GuCounter -W $w
        $t.GiveUps | Should -Be 3 -Because 'clearing it would give an album still on the stack a fresh ladder'
        $w.Album.ReleasePending | Should -BeTrue
        $rec = InModuleScope PnPipeline -Parameters @{ w = $w } { param($w) @(Get-PnDecisionLine -Config $w.Config -Event 'pn-failed')[0] }
        $rec.Message | Should -Match "^could NOT be moved to \.pn-failed on 'stack1' \(FAILED\); cause: give-up 3: .+; next: it cools off 6h .+ and is moved at its next give-up$"
    }
}

Describe 'A 2.50.x counter (Review Focus 1)' {
    It 'is given up onto the ladder at its next exhausted failure' {
        $w = New-GuWorld -Root (Join-Path $TestDrive 'g5')
        InModuleScope PnPipeline -Parameters @{ w = $w } {
            param($w)
            $k = Get-PnPullAttemptKey -Source 'stack1' -RelPath 'Artist\Album'
            Save-PnAttemptTable -Config $w.Config -Key $k -Table @{ pull = 5; Release = (Get-PnAlbumRelease -TrackCount 2 -Bytes 200); Key = $k }
            $null = Invoke-PnPullFailure -Config $w.Config -TransferSet $w.Set -Manifest $w.Manifest -Album $w.Album -Cache @{}
        }
        (Get-GuCounter -W $w).GiveUps | Should -Be 1
        $w.Transfer.Released | Should -Be 1
        # Its count is the 2.50.x total, not this batch's: the line must not claim otherwise.
        $g = InModuleScope PnPipeline -Parameters @{ w = $w } { param($w) @(Get-PnDecisionLine -Config $w.Config -Event 'giveup')[0] }
        $g.Message | Should -Match 'cause: 6 counted failure\(s\) since it last pulled or was given up on \(more than MaxTransientAttempts 2: a counter from before 2\.51\.0, or the setting was lowered\); the last: '
    }
}
