<#
    Pull and an outage (spec A, B, C). A dead link must cost no album an attempt; a source
    down longer than SourceDownCedeMinutes is ceded out of the batch so it cannot hold it;
    a release that did not land is retried every pass.
#>
BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
    . "$PSScriptRoot\ClaimTestHelpers.ps1"

    function New-OutageConfig {
        param([string]$Root, [int]$CedeMinutes = 30)
        $cfg = @{
            Root = $Root
            BatchesDir = (Join-Path $Root 'batches'); FailedDir = (Join-Path $Root 'failed')
            StateDir = (Join-Path $Root 'state'); LogDir = (Join-Path $Root 'logs')
            PnInputDir = (Join-Path $Root 'in'); PnOutputDir = (Join-Path $Root 'out')
            NtfyUrl = ''; BatchTargetTracks = 500; BatchMaxGB = 60; DiskMarginGB = 0
            MaxTransientAttempts = 3; CleanEmptySourceDirs = $true; MaxAlbumDisambiguation = 20
            PipelineName = 'pnA'; ClaimReleaseMinutes = 30; PullChunkGB = 0.0000001; StackFailedRetentionDays = 7
            SourceDownCedeMinutes = $CedeMinutes; PullCoolOffHours = @(1, 6, 24)
        }
        $s1 = Join-Path $Root 'stack1'; $s2 = Join-Path $Root 'stack2'
        $cfg['Sources'] = @(@{ Name = 'stack1'; CompletedPath = $s1; LocalCompletedRoot = $s1 },
                            @{ Name = 'stack2'; CompletedPath = $s2; LocalCompletedRoot = $s2 })
        $dest = Join-Path $Root 'dest'
        $cfg['Destination'] = @{ MusicDownloadPath = $dest; LocalMusicDownloadRoot = $dest }
        foreach ($d in @($cfg.BatchesDir, $cfg.FailedDir, $cfg.StateDir, $cfg.LogDir, $cfg.PnInputDir, $cfg.PnOutputDir, $s1, $s2, $dest)) {
            New-Item -ItemType Directory -Path $d -Force | Out-Null
        }
        foreach ($i in 1..2) { New-PnTestAlbum -Path (Join-Path $s1 "Down$i\Album") }
        New-PnTestAlbum -Path (Join-Path $s2 'Up1\Album')
        return $cfg
    }

    # Called INSIDE InModuleScope, so they are defined in the module's scope: a function from
    # this BeforeAll is not visible there.
    InModuleScope PnPipeline {
    # stack1's link is dead for transfers and touches; claims and releases still work on disk.
    function script:Set-DeadLink {
        param($Set)
        $t = $Set.Source('stack1')
        $t | Add-Member ScriptMethod PullAlbums {
            param($Items, $OnItemDone, $OnPoll)
            @(@($Items) | ForEach-Object { [PSCustomObject]@{ RelPath = $_.RelPath; Key = $_.RelPath; Success = $false; Reason = 'link down' } })
        } -Force
        $t | Add-Member ScriptMethod TouchClaim { param($Name, $BatchId) $false } -Force
    }

    function script:Get-Attempts {
        param($Cfg, $Manifest)
        $h = @{}
        foreach ($a in @($Manifest.Albums)) {
            $h[($a.RelPath -split '\\')[0]] = Get-PnAttempt -Config $Cfg -Key (Get-PnPullAttemptKey -Source $a.Source -RelPath $a.RelPath) `
                -Phase 'pull' -Release (Get-PnAlbumRelease -TrackCount ([int]$a.TrackCount) -Bytes ([long]$a.Bytes))
        }
        return $h
    }
    }
}

Describe 'A dead link inside the budget' {
    It 'costs no album an attempt, records when the source went down, and holds the batch' {
        $cfg = New-OutageConfig -Root (Join-Path $TestDrive 'o1')
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                Set-DeadLink -Set $set
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Pull = $p; Manifest = $m; Attempts = (Get-Attempts -Cfg $c -Manifest $m)
                                   Since = (Get-PnSourceDownSince -Manifest $m -Source 'stack1') }
            } finally { $set.Dispose() }
        }
        $r.Pull.Outcome | Should -Be 'transient'
        $r.Attempts['Down1'] | Should -Be 0
        $r.Attempts['Down2'] | Should -Be 0
        $r.Since | Should -Not -BeNullOrEmpty
        @($r.Manifest.Albums | Where-Object { $_.Source -eq 'stack2' -and $_.Committed }).Count | Should -Be 1 -Because 'the healthy stack still pulls'
    }

    It 'says so (spec H): one DOWN line with cause and cede time, a not-charged line per album, no "still DOWN" in the pass that found it, and a pass summary' {
        $cfg = New-OutageConfig -Root (Join-Path $TestDrive 'o1log')
        $lines = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                Set-DeadLink -Set $set
                $null = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
            } finally { $set.Dispose() }
            [PSCustomObject]@{
                Outage     = @(Get-PnDecisionLine -Config $c -Event 'outage')
                NotCharged = @(Get-PnDecisionLine -Config $c -Event 'not-charged')
                Attempt    = @(Get-PnDecisionLine -Config $c -Event 'attempt')
                Summary    = @(Get-PnDecisionLine -Config $c -Event 'pull' | Where-Object { $_.Message -like 'pass summary:*' })
            }
        }
        $down = @($lines.Outage | Where-Object { $_.Message -like "'stack1' is DOWN*" })
        $down.Count | Should -Be 1 -Because 'one line when the outage is found, not one per chunk'
        $down[0].Message | Should -Match "^'stack1' is DOWN \(since \d\d:\d\d\); cause: .*claim touch.*; next: its albums sit out the rest of this pass, uncounted; ceded out of this batch at \d\d:\d\d if it has not answered by then$"
        @($lines.Outage | Where-Object { $_.Message -like "'stack1' is still DOWN*" }).Count | Should -Be 0 -Because 'the DOWN line of this same pass already said it'
        $lines.NotCharged.Count | Should -BeGreaterOrEqual 1
        $lines.NotCharged[0].Album | Should -Match '^Down\d\\Album$'
        $lines.NotCharged[0].Message | Should -Match "^a failure NOT counted against this album; cause: .+'stack1' is down: .+; next: it stays pending with its attempts untouched"
        $lines.Attempt.Count | Should -Be 0 -Because 'nothing was charged'
        $lines.Summary.Count | Should -Be 1
        $lines.Summary[0].Message | Should -Match '^pass summary: 1 committed, 0 given up, 0 ceded, \d+ failure\(s\) not charged, 2 still pending; down: stack1; transient: '
    }

    It 'counts a claim route that cannot be reached as the source''s outage, not the albums''' {
        $cfg = New-OutageConfig -Root (Join-Path $TestDrive 'o2')
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                $set.Source('stack1') | Add-Member ScriptMethod SupportsClaims { $false } -Force
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Pull = $p; Attempts = (Get-Attempts -Cfg $c -Manifest $m); Since = (Get-PnSourceDownSince -Manifest $m -Source 'stack1') }
            } finally { $set.Dispose() }
        }
        $r.Attempts['Down1'] | Should -Be 0
        $r.Since | Should -Not -BeNullOrEmpty
    }

    It 'clears the record when the source answers again (Review Focus 3)' {
        $cfg = New-OutageConfig -Root (Join-Path $TestDrive 'o3')
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                $null = Set-PnSourceDown -Manifest $m -Source 'stack1' -Why 'earlier' -Now (Get-Date).AddMinutes(-10)
                Save-PnManifest -Config $c -Manifest $m
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Pull = $p; Manifest = $m; Since = (Get-PnSourceDownSince -Manifest $m -Source 'stack1') }
            } finally { $set.Dispose() }
        }
        $r.Pull.Outcome | Should -Be 'ok'
        $r.Since | Should -BeNullOrEmpty
        @($r.Manifest.Albums | Where-Object { $_.Status -eq 'ceded' }).Count | Should -Be 0
        $up = InModuleScope PnPipeline -Parameters @{ c = $cfg } { param($c) @(Get-PnDecisionLine -Config $c -Event 'outage') }
        @($up | Where-Object { $_.Message -match "^'stack1' is UP again after \d+ min down; cause: an album from it pulled and committed; next: " }).Count |
            Should -Be 1
    }
}

Describe 'A source down past SourceDownCedeMinutes' {
    It 'is ceded, uncounted, not asked again at the end of Pull, and its releases land once it answers' {
        $cfg = New-OutageConfig -Root (Join-Path $TestDrive 'o4')
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                $null = Set-PnSourceDown -Manifest $m -Source 'stack1' -Why 'earlier' -Now (Get-Date).AddMinutes(-31)
                Save-PnManifest -Config $c -Manifest $m
                Set-DeadLink -Set $set
                # Counts every claim call the end of Pull makes to the dead source; the Local
                # fake's own cleanup would otherwise answer where a dead box cannot.
                $calls = @{ Clean = 0 }
                $set.Source('stack1') | Add-Member ScriptMethod CleanClaimBatch { param($n, $b, $d, $k, $cap) $calls.Clean++; throw 'must not be asked' } -Force
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                $after = @($m.Albums | ForEach-Object { [PSCustomObject]@{ RelPath = $_.RelPath; Pending = [bool]$_.ReleasePending
                    OnStack = (Test-Path -LiteralPath (Join-Path $c.Sources[0].LocalCompletedRoot "$($_.RelPath)\01.mp3")) } })
                # The source answers again: what the next Pull pass does first (a later
                # Assemble's reconcile does the same for a batch that has left Pull).
                $landed = Invoke-PnRetryPendingRelease -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Pull = $p; Manifest = $m; Attempts = (Get-Attempts -Cfg $c -Manifest $m)
                                   Clean = $calls.Clean; After = $after; Landed = $landed
                                   Skip = @(Get-PnDecisionLine -Config $c -Event 'release' | Where-Object { $_.Message -like 'claim cleanup*' }) }
            } finally { $set.Dispose() }
        }
        $r.Pull.Outcome | Should -Be 'ok' -Because 'nothing retryable is left once the dead source is ceded'
        $r.Clean | Should -Be 0 -Because 'a source down in this pass is not asked again at its end'
        $r.Skip.Count | Should -Be 1
        $r.Skip[0].Message | Should -Match "^claim cleanup on 'stack1' skipped at the end of Pull \(2 uncommitted claim\(s\) still held there\); cause: it is down in this pass: .+; next: the next Assemble's reconcile returns them"
        foreach ($n in 'Down1', 'Down2') {
            $a = @($r.Manifest.Albums | Where-Object { $_.RelPath -like "$n*" })[0]
            $a.Status | Should -Be 'ceded'
            $r.Attempts[$n] | Should -Be 0
            $was = @($r.After | Where-Object { $_.RelPath -like "$n*" })[0]
            $was.Pending | Should -BeTrue -Because 'the release has not landed while the source is down'
            $was.OnStack | Should -BeFalse -Because 'still in its claim slot until the source answers'
            Test-Path -LiteralPath (Join-Path $cfg.Sources[0].LocalCompletedRoot "$n\Album\01.mp3") | Should -BeTrue -Because 'back on the stack for anyone once it answered'
        }
        $r.Landed | Should -Be 2
        $log = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c) [PSCustomObject]@{ Cede = @(Get-PnDecisionLine -Config $c -Event 'cede'); Summary = @(Get-PnDecisionLine -Config $c -Event 'pull' | Where-Object { $_.Message -like 'pass summary:*' }) }
        }
        $sum = @($log.Cede | Where-Object { -not $_.Album })
        $sum.Count | Should -Be 1
        $sum[0].Message | Should -Match "^ceded 2 album\(s\) from 'stack1' out of this batch; cause: it has not answered since \d\d:\d\d \(3\d min >= SourceDownCedeMinutes 30\); last: .+; next: the batch carries on without them"
        @($log.Cede | Where-Object { $_.Album -like 'Down*' }).Count | Should -Be 2 -Because 'each ceded album is traceable by its own line'
        $log.Summary[0].Message | Should -Match '2 ceded \(stack1 2\)'
        $log.Summary[0].Message | Should -Match 'Pull is complete$'
    }

    It 'is not ceded when SourceDownCedeMinutes is 0' {
        $cfg = New-OutageConfig -Root (Join-Path $TestDrive 'o5') -CedeMinutes 0
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                $null = Set-PnSourceDown -Manifest $m -Source 'stack1' -Why 'earlier' -Now (Get-Date).AddHours(-5)
                Save-PnManifest -Config $c -Manifest $m
                Set-DeadLink -Set $set
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Pull = $p; Manifest = $m }
            } finally { $set.Dispose() }
        }
        $r.Pull.Outcome | Should -Be 'transient'
        @($r.Manifest.Albums | Where-Object { $_.Status -eq 'ceded' }).Count | Should -Be 0
        # A CONTINUING outage (the record predates this pass): no new DOWN line, one "still DOWN".
        $out = InModuleScope PnPipeline -Parameters @{ c = $cfg } { param($c) @(Get-PnDecisionLine -Config $c -Event 'outage') }
        @($out | Where-Object { $_.Message -like "'stack1' is DOWN*" }).Count | Should -Be 0
        $still = @($out | Where-Object { $_.Message -like "'stack1' is still DOWN*" })
        $still.Count | Should -Be 1
        $still[0].Message | Should -Match "^'stack1' is still DOWN after 30\d min; cause: down since \d\d:\d\d; this pass: .+; next: the batch waits for it \(SourceDownCedeMinutes = 0\)$"
    }
}

Describe 'A release that did not land (Review Focus 5)' {
    It 'is retried at the start of the next pass and the flag cleared' {
        $cfg = New-OutageConfig -Root (Join-Path $TestDrive 'o6')
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                $a = @($m.Albums | Where-Object { $_.RelPath -like 'Down1*' })[0]
                $a.Status = 'ceded'
                Add-PnManifestProperty -Manifest $a -Name 'ReleasePending' -Value $true
                Save-PnManifest -Config $c -Manifest $m
                $n = Invoke-PnRetryPendingRelease -Config $c -TransferSet $set -Manifest $m
                $again = Invoke-PnRetryPendingRelease -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Landed = $n; Again = $again; Flag = $a.ReleasePending }
            } finally { $set.Dispose() }
        }
        $r.Landed | Should -Be 1
        $r.Flag | Should -BeFalse
        $r.Again | Should -Be 0 -Because 'nothing is pending any more'
        Test-Path -LiteralPath (Join-Path $cfg.Sources[0].LocalCompletedRoot 'Down1\Album\01.mp3') | Should -BeTrue
        $rel = @(InModuleScope PnPipeline -Parameters @{ c = $cfg } { param($c) @(Get-PnDecisionLine -Config $c -Event 'release' -Album 'Down1\Album') })
        $rel.Count | Should -Be 1
        $rel[0].Message | Should -Match "^its claim on 'stack1' is released \(RELEASED\); cause: .+; next: it is back on its stack for any pipeline$"
    }

    It 'warns ONCE per album while the release keeps failing, with what the stack answered' {
        $cfg = New-OutageConfig -Root (Join-Path $TestDrive 'o7')
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                $a = @($m.Albums | Where-Object { $_.RelPath -like 'Down1*' })[0]
                $a.Status = 'ceded'
                Add-PnManifestProperty -Manifest $a -Name 'ReleasePending' -Value $true
                $set.Source('stack1') | Add-Member ScriptMethod ReleaseAlbums { param($n, $b, $s, $cap) throw 'connection reset' } -Force
                $n1 = Invoke-PnRetryPendingRelease -Config $c -TransferSet $set -Manifest $m
                $n2 = Invoke-PnRetryPendingRelease -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Landed = ($n1 + $n2); Flag = $a.ReleasePending
                                   Lines = @(Get-PnDecisionLine -Config $c -Event 'release' -Album 'Down1\Album') }
            } finally { $set.Dispose() }
        }
        $r.Landed | Should -Be 0
        $r.Flag | Should -BeTrue
        $r.Lines.Count | Should -Be 1 -Because 'a source down for an hour must not repeat this every pass'
        $r.Lines[0].Level | Should -Be 'WARN'
        $r.Lines[0].Message | Should -Match "^its claim release on 'stack1' is still pending; cause: the release command threw: connection reset; next: "
    }
}

Describe 'What "still pending" counts' {
    It 'does not wait on a retry album whose staged copy is complete' {
        # The retry source does not claim: its album's staged copy IS the album, and it stays
        # 'pending' and uncommitted by design (Stage takes it from there). Counted as pending,
        # it kept the phase transient for one more poll after a dead source was ceded, and
        # the pass summary reported it as still pending beside "Pull is complete".
        $cfg = New-OutageConfig -Root (Join-Path $TestDrive 'p1')
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                # A complete staged copy: two 100-byte tracks, as New-PnTestAlbum writes.
                $staged = Join-Path $c.PnInputDir '_src_retry\Retried\Album'
                New-Item -ItemType Directory -Path $staged -Force | Out-Null
                foreach ($tr in '01.mp3', '02.mp3') { [IO.File]::WriteAllBytes((Join-Path $staged $tr), (New-Object byte[] 100)) }
                $m.Albums = @($m.Albums) + @([PSCustomObject]@{ RelPath = 'Retried\Album'; TrackCount = 2; Bytes = [long]200
                    Status = 'pending'; Source = 'retry'; ClaimSlot = $null; ClaimRelPath = $null; Committed = $false })
                $null = Set-PnSourceDown -Manifest $m -Source 'stack1' -Why 'earlier' -Now (Get-Date).AddMinutes(-31)
                Save-PnManifest -Config $c -Manifest $m
                Set-DeadLink -Set $set
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Pull = $p; Manifest = $m
                                   Summary = @(Get-PnDecisionLine -Config $c -Event 'pull' | Where-Object { $_.Message -like 'pass summary:*' }) }
            } finally { $set.Dispose() }
        }
        $retried = @($r.Manifest.Albums | Where-Object { $_.Source -eq 'retry' })
        $retried.Count | Should -Be 1
        $retried[0].Status | Should -Be 'pending' -Because 'this is the case being tested: pending, and not waiting on anything'
        $r.Pull.Outcome | Should -Be 'ok' -Because 'the only unfinished work was the ceded source'
        $r.Summary[-1].Message | Should -Match ', 0 still pending; down: stack1; Pull is complete$'
    }

    It 'still waits on a claimed album that is not committed' {
        $cfg = New-OutageConfig -Root (Join-Path $TestDrive 'p2')
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                Set-DeadLink -Set $set
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Pull = $p
                                   Summary = @(Get-PnDecisionLine -Config $c -Event 'pull' | Where-Object { $_.Message -like 'pass summary:*' }) }
            } finally { $set.Dispose() }
        }
        $r.Pull.Outcome | Should -Be 'transient'
        $r.Summary[-1].Message | Should -Match ', 2 still pending; '
    }

    It 'still waits on a claimed album whose claim route is down, even with its staged copy complete' {
        # The route down makes the seam read as not claiming, so the "staged copy IS the album"
        # rule (meant for the retry source) matched a claimed album whose copy is provisional
        # until its commit: Pull reported complete with those albums uncommitted.
        $cfg = New-OutageConfig -Root (Join-Path $TestDrive 'p3')
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                foreach ($a in @($m.Albums | Where-Object { $_.Source -eq 'stack1' })) {
                    $staged = Get-PnSourceStagePath -InputDir $c.PnInputDir -Source 'stack1' -RelPath $a.RelPath
                    New-Item -ItemType Directory -Path $staged -Force | Out-Null
                    foreach ($tr in '01.mp3', '02.mp3') { [IO.File]::WriteAllBytes((Join-Path $staged $tr), (New-Object byte[] 100)) }
                }
                $set.Source('stack1') | Add-Member ScriptMethod SupportsClaims { $false } -Force
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Pull = $p; Manifest = $m }
            } finally { $set.Dispose() }
        }
        @($r.Manifest.Albums | Where-Object { $_.Source -eq 'stack1' -and $_.ClaimRelPath -and $_.Status -eq 'pending' -and -not $_.Committed }).Count |
            Should -Be 2 -Because 'this is the case being tested: claimed, staged, not committed'
        $r.Pull.Outcome | Should -Be 'transient'
    }
}

Describe 'An unclaimed album while its source''s claim probe gets no answer' {
    It 'waits for the route, uncounted, instead of being pulled and deleted claim-free' {
        # No verdict (ClaimCapable $null, as the WinSCP seam leaves it on an outage) is not
        # "this source does not claim": the pre-claims pull-and-delete path is not for it.
        $cfg = New-OutageConfig -Root (Join-Path $TestDrive 'u1')
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                # Arrives after Assemble, so nothing has claimed it.
                $extra = Join-Path $c.Sources[0].LocalCompletedRoot 'Extra\Album'
                New-Item -ItemType Directory -Path $extra -Force | Out-Null
                foreach ($tr in '01.mp3', '02.mp3') { [IO.File]::WriteAllBytes((Join-Path $extra $tr), (New-Object byte[] 100)) }
                $m.Albums = @($m.Albums) + @([PSCustomObject]@{ RelPath = 'Extra\Album'; TrackCount = 2; Bytes = [long]200
                    Status = 'pending'; Source = 'stack1'; ClaimSlot = $null; ClaimRelPath = $null; Committed = $false })
                Save-PnManifest -Config $c -Manifest $m
                $t = $set.Source('stack1')
                $t | Add-Member NoteProperty ClaimCapable $null -Force
                $t | Add-Member ScriptMethod SupportsClaims { $false } -Force
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Pull = $p; Manifest = $m; Attempts = (Get-Attempts -Cfg $c -Manifest $m)
                                   Since = (Get-PnSourceDownSince -Manifest $m -Source 'stack1')
                                   Staged = (Get-PnSourceStagePath -InputDir $c.PnInputDir -Source 'stack1' -RelPath 'Extra\Album') }
            } finally { $set.Dispose() }
        }
        Test-Path -LiteralPath (Join-Path $cfg.Sources[0].LocalCompletedRoot 'Extra\Album\01.mp3') | Should -BeTrue -Because 'still on its stack for whoever claims it'
        Test-Path -LiteralPath $r.Staged | Should -BeFalse -Because 'not pulled'
        $r.Attempts['Extra'] | Should -Be 0
        $r.Since | Should -Not -BeNullOrEmpty
        $r.Pull.Outcome | Should -Be 'transient'
    }
}

Describe 'The unrecorded-claims check at the end of Pull' {
    It 'does not ask a source found down in the pass, and still asks the others' {
        $cfg = New-OutageConfig -Root (Join-Path $TestDrive 'uc1')
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                # No recorded claim on either stack, so both are this check's to visit.
                $m = [PSCustomObject]@{ BatchId = '2026-09-30T2330'; Albums = @() }
                $calls = @{ stack1 = 0; stack2 = 0 }
                foreach ($s in 'stack1', 'stack2') {
                    $t = $set.Source($s)
                    $t | Add-Member NoteProperty PnName $s -Force
                    $t | Add-Member ScriptMethod CleanClaimBatch { param($n, $b, $d, $k, $cap) $calls[$this.PnName]++
                        [PSCustomObject]@{ Status = 'ok'; Released = @(); Left = @() } } -Force
                }
                Invoke-PnReleaseUnrecordedClaims -Config $c -TransferSet $set -Manifest $m -Down @{ stack1 = 'its claim touch went unanswered' }
                $calls
            } finally { $set.Dispose() }
        }
        $r.stack1 | Should -Be 0
        $r.stack2 | Should -Be 1
    }
}

Describe 'A dead box whose claim commands THROW (the WinSCP seam once its probe has passed)' {
    BeforeAll {
        InModuleScope PnPipeline {
            # The WinSCP seam caches a passed SupportsClaims, then every claim command opens a
            # session -- and on a dead box the open throws, where the Local fake answers.
            function script:Set-ThrowingDeadBox {
                param($Set)
                Set-DeadLink -Set $Set
                $t = $Set.Source('stack1')
                $t | Add-Member ScriptMethod SlotStates { param($n, $b, $i) throw 'Connection failed.' } -Force
                $t | Add-Member ScriptMethod ClaimAlbums { param($n, $tk, $b, $i) throw 'Connection failed.' } -Force
                $t | Add-Member ScriptMethod CommitAlbums { param($n, $b, $s) throw 'Connection failed.' } -Force
                $t | Add-Member ScriptMethod ReleaseAlbums { param($n, $b, $s, $cap) throw 'Connection failed.' } -Force
                $t | Add-Member ScriptMethod CleanClaimBatch { param($n, $b, $d, $k, $cap) throw 'Connection failed.' } -Force
            }
        }
    }

    It 'is an outage, uncounted, not a fault of the phase' {
        $cfg = New-OutageConfig -Root (Join-Path $TestDrive 't1')
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                Set-ThrowingDeadBox -Set $set
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Pull = $p; Attempts = (Get-Attempts -Cfg $c -Manifest $m)
                                   Since = (Get-PnSourceDownSince -Manifest $m -Source 'stack1')
                                   NotCharged = @(Get-PnDecisionLine -Config $c -Event 'not-charged') }
            } finally { $set.Dispose() }
        }
        $r.Pull.Outcome | Should -Be 'transient'
        $r.Attempts['Down1'] | Should -Be 0
        $r.Attempts['Down2'] | Should -Be 0
        $r.Since | Should -Not -BeNullOrEmpty -Because 'the outage is recorded, so the cede budget runs'
        $r.NotCharged[0].Message | Should -Match 'the claim command threw: Connection failed\.'
    }

    It 'is ceded past SourceDownCedeMinutes, and the batch moves on' {
        $cfg = New-OutageConfig -Root (Join-Path $TestDrive 't2')
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                $null = Set-PnSourceDown -Manifest $m -Source 'stack1' -Why 'earlier' -Now (Get-Date).AddMinutes(-31)
                Save-PnManifest -Config $c -Manifest $m
                Set-ThrowingDeadBox -Set $set
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Pull = $p; Manifest = $m; Attempts = (Get-Attempts -Cfg $c -Manifest $m) }
            } finally { $set.Dispose() }
        }
        $r.Pull.Outcome | Should -Be 'ok'
        @($r.Manifest.Albums | Where-Object { $_.Source -eq 'stack1' -and $_.Status -eq 'ceded' }).Count | Should -Be 2
        $r.Attempts['Down1'] | Should -Be 0
    }

    It 'does not end Pull when only the commit throws, and charges nothing while the touch is silent too' {
        $cfg = New-OutageConfig -Root (Join-Path $TestDrive 't3')
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                # The link dies between the pull and the commit: pulls land, then nothing answers.
                $t = $set.Source('stack1')
                $t | Add-Member ScriptMethod CommitAlbums { param($n, $b, $s) throw 'Connection failed.' } -Force
                $t | Add-Member ScriptMethod TouchClaim { param($Name, $BatchId) $false } -Force
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Pull = $p; Manifest = $m; Attempts = (Get-Attempts -Cfg $c -Manifest $m)
                                   Warn = @(Get-PnDecisionLine -Config $c -Event 'pull' | Where-Object { $_.Message -like "the commit on 'stack1' threw*" }) }
            } finally { $set.Dispose() }
        }
        $r.Pull.Outcome | Should -Be 'transient'
        $r.Attempts['Down1'] | Should -Be 0
        @($r.Manifest.Albums | Where-Object { $_.Source -eq 'stack1' -and $_.Committed }).Count | Should -Be 0
        $r.Warn.Count | Should -BeGreaterOrEqual 1
        $r.Warn[0].Message | Should -Match 'none of its \d+ album\(s\) has a verdict: Connection failed\.$'
    }
}

Describe 'Ceding a source that does not claim' {
    It 'keeps an album whose staged copy is the only copy' {
        # The retry source deletes its original once a pull verifies. Its transfer throwing
        # (a full disk) for SourceDownCedeMinutes ceded every pending album of it -- and
        # ceding discards the local copy, the only one left of those already pulled.
        $cfg = New-OutageConfig -Root (Join-Path $TestDrive 'c1')
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $m = (Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now (Get-Date)).Manifest
                $staged = Get-PnSourceStagePath -InputDir $c.PnInputDir -Source 'retry' -RelPath 'Pulled\Album'
                New-Item -ItemType Directory -Path $staged -Force | Out-Null
                foreach ($tr in '01.mp3', '02.mp3') { [IO.File]::WriteAllBytes((Join-Path $staged $tr), (New-Object byte[] 100)) }
                $m.Albums = @($m.Albums) + @(
                    [PSCustomObject]@{ RelPath = 'Pulled\Album'; TrackCount = 2; Bytes = [long]200
                        Status = 'pending'; Source = 'retry'; ClaimSlot = $null; ClaimRelPath = $null; Committed = $false },
                    [PSCustomObject]@{ RelPath = 'NotYet\Album'; TrackCount = 2; Bytes = [long]200
                        Status = 'pending'; Source = 'retry'; ClaimSlot = $null; ClaimRelPath = $null; Committed = $false })
                $null = Set-PnSourceDown -Manifest $m -Source 'retry' -Why 'earlier' -Now (Get-Date).AddMinutes(-31)
                Save-PnManifest -Config $c -Manifest $m
                $set.Source('retry') | Add-Member ScriptMethod PullAlbums { param($Items, $OnItemDone, $OnPoll) throw 'There is not enough space on the disk.' } -Force
                $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
                [PSCustomObject]@{ Pull = $p; Manifest = $m; Staged = $staged }
            } finally { $set.Dispose() }
        }
        $pulled = @($r.Manifest.Albums | Where-Object { $_.RelPath -eq 'Pulled\Album' })[0]
        $notYet = @($r.Manifest.Albums | Where-Object { $_.RelPath -eq 'NotYet\Album' })[0]
        $notYet.Status | Should -Be 'ceded' -Because 'this is the case being tested: the source was ceded'
        $pulled.Status | Should -Be 'pending'
        Test-Path -LiteralPath (Join-Path $r.Staged '01.mp3') | Should -BeTrue -Because 'it is the only copy'
    }
}
