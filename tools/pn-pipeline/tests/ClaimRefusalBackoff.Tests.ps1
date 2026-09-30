<#
    A stack that refuses claims is kept OUT of selection, re-checked on a backoff, and forgotten
    by a restart (operator decisions 2026-09-14, claims hand-off item 3.6).

    Before this, a refused stack's albums were still SELECTED -- they filled BatchTargetTracks /
    BatchMaxGB -- and then dropped at the claim step, and refill runs only on LOST. With the
    refused stack first in the source order and a backlog bigger than one batch, it took the
    whole batch every time: nothing was claimed, Assemble returned 'transient', and the
    healthy stacks never got a batch at all.

    The rules:
      - A refusal found by a CHECK (the capability probe, the owner check, or a claim that
        reports an owner collision) starts a backoff: re-checked after 1, 2, 5, 10, 15 and 30
        minutes, and after that not again for the rest of the run.
      - Between checks the stack is not probed, not selected, and still "held" (never drained).
      - A copied claim is never re-checked during the run: re-checking it means making a real
        claim that could copy again.
      - All of it lives in the watcher's memory. A restart starts clean and tries every stack.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
    . "$PSScriptRoot\ClaimTestHelpers.ps1"

    function New-RefusalConfig {
        param([string]$Root, [int]$Target = 500)
        $cfg = @{
            Root = $Root
            BatchesDir = (Join-Path $Root 'batches'); FailedDir = (Join-Path $Root 'failed')
            StateDir = (Join-Path $Root 'state'); LogDir = (Join-Path $Root 'logs')
            PnInputDir = (Join-Path $Root 'in'); PnOutputDir = (Join-Path $Root 'out')
            NtfyUrl = ''; BatchTargetTracks = $Target; BatchMaxGB = 60; DiskMarginGB = 0
            MaxTransientAttempts = 3; CleanEmptySourceDirs = $true; MaxAlbumDisambiguation = 20
            PipelineName = 'pnA'; ClaimReleaseMinutes = 30; PullChunkGB = 10; StackFailedRetentionDays = 7
        }
        $a = Join-Path $Root 'stackA'
        $b = Join-Path $Root 'stackB'
        # stackA FIRST: the order in which it could starve stackB.
        $cfg['Sources'] = @(@{ Name = 'stackA'; CompletedPath = $a; LocalCompletedRoot = $a },
                            @{ Name = 'stackB'; CompletedPath = $b; LocalCompletedRoot = $b })
        $dest = Join-Path $Root 'dest'
        $cfg['Destination'] = @{ MusicDownloadPath = $dest; LocalMusicDownloadRoot = $dest }
        foreach ($d in @($cfg.BatchesDir, $cfg.FailedDir, $cfg.StateDir, $cfg.LogDir, $cfg.PnInputDir, $cfg.PnOutputDir, $a, $b, $dest)) {
            New-Item -ItemType Directory -Path $d -Force | Out-Null
        }
        return $cfg
    }

    # Another box's token owns this pipeline's name on stackA: the owner check refuses it.
    function Set-ForeignOwner {
        param([hashtable]$Config)
        New-Item -ItemType Directory -Path (Join-Path $Config.Sources[0].LocalCompletedRoot ('.pn-claim\pnA\.owner-' + ('f' * 32))) -Force | Out-Null
    }
    function Remove-ForeignOwner {
        param([hashtable]$Config)
        Remove-Item -LiteralPath (Join-Path $Config.Sources[0].LocalCompletedRoot ('.pn-claim\pnA\.owner-' + ('f' * 32))) -Force
    }

    function Invoke-RefusalAssemble {
        param([hashtable]$Config, [datetime]$Now)
        InModuleScope PnPipeline -Parameters @{ c = $Config; n = $Now } {
            param($c, $n)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try { Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now $n } finally { $set.Dispose() }
        }
    }

    function Get-StackALines {
        param([hashtable]$Config)
        $p = Join-Path $Config.LogDir "pipeline-$(Get-Date -f yyyy-MM-dd).log"
        if (-not (Test-Path -LiteralPath $p)) { return @() }
        return @(Get-Content -LiteralPath $p | Where-Object { $_ -match "`tERROR`t" -and $_ -match "source 'stackA' was NOT gathered from" })
    }

    function Get-StackAAlerts {
        param([hashtable]$Config)
        $p = InModuleScope PnPipeline -Parameters @{ c = $Config } { param($c) Get-PnAlertQueuePath -Config $c }
        if (-not (Test-Path -LiteralPath $p)) { return @() }
        return @(Get-Content -LiteralPath $p | Where-Object { $_ -match 'stackA' })
    }
}

Describe 'A refused stack is kept out of selection' {
    BeforeEach {
        InModuleScope PnPipeline { $script:PnClaimRefusals = @{}; $script:PnClaimUnsafe = @{}; $script:PnLastClaimRefused = '' }
        $script:root = Join-Path $TestDrive ('r' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $script:t0 = [datetime]'2026-09-14T10:00:00'
    }

    It 'does not starve the healthy stacks when it is first in the source order' {
        # Two 2-track albums on stackA fill a 4-track batch on their own.
        $cfg = New-RefusalConfig -Root $script:root -Target 4
        foreach ($i in 1..2) { New-PnTestAlbum -Path (Join-Path $cfg.Sources[0].LocalCompletedRoot "ArtistA$i\Album") }
        New-PnTestAlbum -Path (Join-Path $cfg.Sources[1].LocalCompletedRoot 'ArtistB\Album')
        Set-ForeignOwner -Config $cfg

        $r = Invoke-RefusalAssemble -Config $cfg -Now $script:t0

        $r.Outcome | Should -Be 'ok' -Because 'the refused stack used to take the whole batch and leave nothing to claim'
        @($r.Manifest.Albums).Count | Should -Be 1
        @($r.Manifest.Albums)[0].Source | Should -Be 'stackB'
        Test-Path -LiteralPath (Join-Path $cfg.Sources[0].LocalCompletedRoot 'ArtistA1\Album\01.mp3') | Should -BeTrue
        @(Get-StackALines -Config $cfg).Count | Should -Be 1
    }

    It 'is excluded without ever being probed when its claims COPIED, however long the run' {
        $cfg = New-RefusalConfig -Root $script:root -Target 4
        foreach ($i in 1..2) { New-PnTestAlbum -Path (Join-Path $cfg.Sources[0].LocalCompletedRoot "ArtistA$i\Album") }
        New-PnTestAlbum -Path (Join-Path $cfg.Sources[1].LocalCompletedRoot 'ArtistB\Album')
        InModuleScope PnPipeline { $script:PnClaimUnsafe['stackA'] = $true }

        $r = Invoke-RefusalAssemble -Config $cfg -Now $script:t0.AddDays(1)

        @($r.Manifest.Albums).Count | Should -Be 1
        @($r.Manifest.Albums)[0].Source | Should -Be 'stackB'
        Test-Path -LiteralPath (Join-Path $cfg.Sources[0].LocalCompletedRoot '.pn-claim') | Should -BeFalse -Because 'nothing was attempted on stackA'
    }

    It 'keeps a stack whose claim maintenance FAULTED out of the batch, and asks it again at the next Assemble' {
        # A throw before the owner check completed left the stack neither capable nor refused, and
        # the claim step keeps an unconfirmed source's albums UNCLAIMED -- the path meant for the
        # retry source and transfers without claims. Treated as an outage now: refused for this
        # Assemble only, never backed off, never given up.
        $cfg = New-RefusalConfig -Root $script:root
        New-PnTestAlbum -Path (Join-Path $cfg.Sources[0].LocalCompletedRoot 'ArtistA\Album')
        New-PnTestAlbum -Path (Join-Path $cfg.Sources[1].LocalCompletedRoot 'ArtistB\Album')
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $script:faultOn = $true
                $set.Source('stackA') | Add-Member -MemberType ScriptMethod -Name ReconcileOwn -Force -Value {
                    param([string]$Name, [string]$Token, [int]$Cap)
                    if ($script:faultOn) { throw 'Connection reset by peer' }
                    Invoke-PnLocalReconcile -Root $this.Config.LocalCompletedRoot -Name $Name -Token $Token -Cap $Cap
                }
                # Different minutes, so the two batches do not share an id; 20s apart, inside any 1-minute backoff.
                $first = Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now ([datetime]'2026-09-14T10:00:50')
                $script:faultOn = $false
                $second = Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now ([datetime]'2026-09-14T10:01:10')
                [PSCustomObject]@{
                    First      = @(@($first.Manifest.Albums) | ForEach-Object { [string]$_.Source })
                    Unclaimed  = @(@($first.Manifest.Albums) | Where-Object { -not $_.ClaimSlot }).Count
                    Second     = @(@($second.Manifest.Albums) | ForEach-Object { [string]$_.Source })
                    Remembered = $script:PnClaimRefusals.Count }
            }
            finally { $set.Dispose() }
        }
        @($r.First) | Should -Be @('stackB') -Because 'an unconfirmed stack contributes nothing'
        $r.Unclaimed | Should -Be 0
        @($r.Second) | Should -Contain 'stackA' -Because 'a fault is asked again at the next Assemble, with no backoff'
        $r.Remembered | Should -Be 0
        (Get-Content -LiteralPath (Join-Path $cfg.LogDir "pipeline-$(Get-Date -f yyyy-MM-dd).log") -Raw) |
            Should -Match "source 'stackA' was NOT gathered from: claim maintenance failed"
    }

    It 'alerts ONCE for a fault that persists with a changing message, not on every Assemble' {
        # The alert fires when the refused set changes, and the set's signature carried each
        # reason -- which for a fault is the raw exception text. A timeout that reports its
        # elapsed milliseconds changed the signature on every Assemble and paged every time.
        $cfg = New-RefusalConfig -Root $script:root
        InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $script:faultN = 0
                $set.Source('stackA') | Add-Member -MemberType ScriptMethod -Name ReconcileOwn -Force -Value {
                    param([string]$Name, [string]$Token, [int]$Cap)
                    $script:faultN++
                    throw "Connection timed out after $($script:faultN * 1000) ms"
                }
                foreach ($m in 0..2) {
                    $null = Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now ([datetime]'2026-09-14T10:00:00').AddMinutes($m)
                }
            }
            finally { $set.Dispose() }
        }
        @(Get-StackALines -Config $cfg).Count | Should -Be 3 -Because 'each fault is still logged'
        @(Get-StackAAlerts -Config $cfg | Where-Object { $_ -match 'Claiming refused' }).Count | Should -Be 1
    }

    It 'the claim step never keeps albums from a claim-capable stack that maintenance did not confirm' {
        # Defence in depth behind the maintenance-fault fix: an unconfirmed stack reaching the
        # claim step by ANY route must not have its albums kept unclaimed.
        $cfg = New-RefusalConfig -Root $script:root
        New-PnTestAlbum -Path (Join-Path $cfg.Sources[0].LocalCompletedRoot 'ArtistA\Album')
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $sel = Get-PnBatchSelection -Config $c -TransferSet $set
                $ctx = [PSCustomObject]@{ Identity = (Get-PnPipelineIdentity -Config $c); Capable = @{}; Refused = @{}
                                          Held = @{}; Checked = @{}; Now = (Get-Date) }
                $out = Invoke-PnAssembleClaims -Config $c -TransferSet $set -Units @($sel.Units) -BatchId 'B1' -Context $ctx
                [PSCustomObject]@{ Selected = @($sel.Units).Count; Kept = @($out.Units).Count; Refused = $ctx.Refused.ContainsKey('stackA') }
            }
            finally { $set.Dispose() }
        }
        $r.Selected | Should -Be 1
        $r.Kept | Should -Be 0
        $r.Refused | Should -BeTrue
        Test-Path -LiteralPath (Join-Path $cfg.Sources[0].LocalCompletedRoot '.pn-claim') | Should -BeFalse -Because 'no claim was attempted'
    }

    It 'the claim step still passes through albums from a source that does not claim' {
        # The retry source and any transfer without SupportsClaims: unchanged.
        $kept = InModuleScope PnPipeline -Parameters @{ r = $script:root } {
            param($r)
            $set = [PSCustomObject]@{}
            $set | Add-Member ScriptMethod Source { param($n) return [PSCustomObject]@{ Name = $n } }
            $unit = [PSCustomObject]@{
                Name = 'Artist'; TrackCount = 2; Bytes = [long]200; OldestWrite = (Get-Date)
                Albums = @([PSCustomObject]@{ RelPath = 'Artist\Album'; TrackCount = 2; Bytes = [long]200; Source = 'plain' }) }
            $ctx = [PSCustomObject]@{ Identity = $null; Capable = @{}; Refused = @{}; Held = @{}; Checked = @{}; Now = (Get-Date) }
            @((Invoke-PnAssembleClaims -Config @{ StateDir = (Join-Path $r 'state'); LogDir = (Join-Path $r 'logs') } `
                -TransferSet $set -Units @($unit) -BatchId 'B1' -Context $ctx).Units).Count
        }
        $kept | Should -Be 1
    }

    It 'is never reported empty by selection, so it cannot be judged drained' {
        $cfg = New-RefusalConfig -Root $script:root
        New-PnTestAlbum -Path (Join-Path $cfg.Sources[1].LocalCompletedRoot 'ArtistB\Album')
        $sel = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try { Get-PnBatchSelection -Config $c -TransferSet $set -ClaimRefused @('stackA') } finally { $set.Dispose() }
        }
        @($sel.EmptySources) | Should -Not -Contain 'stackA'
        @($sel.Units).Count | Should -Be 1
    }
}

Describe 'A refused stack is re-checked on a backoff' {
    BeforeEach {
        InModuleScope PnPipeline { $script:PnClaimRefusals = @{}; $script:PnClaimUnsafe = @{}; $script:PnLastClaimRefused = '' }
        $script:root = Join-Path $TestDrive ('b' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $script:t0 = [datetime]'2026-09-14T10:00:00'
    }

    It 're-checks after 1, 2, 5, 10, 15 and 30 minutes, then not again this run, alerting twice' {
        $cfg = New-RefusalConfig -Root $script:root
        New-PnTestAlbum -Path (Join-Path $cfg.Sources[0].LocalCompletedRoot 'ArtistA\Album')
        Set-ForeignOwner -Config $cfg

        # Each check lands exactly when the last one said; the ones between must not check.
        $at = @(0, 0.98, 1, 3, 2.99, 8, 18, 33, 63, 64, 1440)
        foreach ($m in $at) { $null = Invoke-RefusalAssemble -Config $cfg -Now $script:t0.AddMinutes($m) }

        $lines = @(Get-StackALines -Config $cfg)
        $lines.Count | Should -Be 7 -Because 'checks at 0, +1, +3, +8, +18, +33 and +63 minutes only'
        $next = @($lines | ForEach-Object { if ($_ -match 'next check in (\d+) min') { $Matches[1] } elseif ($_ -match 'until the watcher restarts') { 'restart' } else { '?' } })
        $next | Should -Be @('1', '2', '5', '10', '15', '30', 'restart')

        @(Get-StackAAlerts -Config $cfg).Count | Should -Be 2 -Because 'one when it was refused, one when re-checking gave up'
        Test-Path -LiteralPath (Join-Path $cfg.Sources[0].LocalCompletedRoot 'ArtistA\Album\01.mp3') | Should -BeTrue
    }

    It 'is not gathered before its re-check even if it was fixed, and is gathered at the re-check' {
        $cfg = New-RefusalConfig -Root $script:root
        New-PnTestAlbum -Path (Join-Path $cfg.Sources[0].LocalCompletedRoot 'ArtistA\Album')
        Set-ForeignOwner -Config $cfg

        $first = Invoke-RefusalAssemble -Config $cfg -Now $script:t0
        $first.Outcome | Should -Be 'idle' -Because 'the only work is on a refused stack'

        Remove-ForeignOwner -Config $cfg
        $early = Invoke-RefusalAssemble -Config $cfg -Now $script:t0.AddSeconds(30)
        $early.Outcome | Should -Be 'idle' -Because 'nothing re-probes it before its backoff expires'

        $due = Invoke-RefusalAssemble -Config $cfg -Now $script:t0.AddMinutes(1)
        $due.Outcome | Should -Be 'ok'
        @($due.Manifest.Albums)[0].Source | Should -Be 'stackA'

        $log = Get-Content -LiteralPath (Join-Path $cfg.LogDir "pipeline-$(Get-Date -f yyyy-MM-dd).log") -Raw
        $log | Should -Match "claiming on 'stackA' works again"

        # Recovered means FORGOTTEN: the next Assemble is an ordinary one, not another recovery.
        $null = Invoke-RefusalAssemble -Config $cfg -Now $script:t0.AddMinutes(3)
        @(Get-StackAAlerts -Config $cfg | Where-Object { $_ -match 'works again' }).Count | Should -Be 1
    }

    It 'treats a probe that got no answer as an outage: refused this Assemble, never counted toward giving up' {
        $r = InModuleScope PnPipeline -Parameters @{ r = $script:root; t0 = $script:t0 } {
            param($r, $t0)
            $c = @{ StateDir = (Join-Path $r 'state'); LogDir = (Join-Path $r 'logs'); PipelineName = 'pnA'
                    ClaimReleaseMinutes = 30; StackFailedRetentionDays = 0; MaxAlbumDisambiguation = 20 }
            New-Item -ItemType Directory -Path $c.StateDir, $c.LogDir -Force | Out-Null
            $sess = [PSCustomObject]@{}
            $sess | Add-Member ScriptMethod ExecuteCommand { param($cmd) throw 'Connection reset by peer' }
            $sess | Add-Member ScriptMethod Dispose { }
            $t = New-PnWinScpTransfer -Config @{ SshHost = 'h'; SshUser = 'u'; SshPassword = 'p'; AcceptAnySshHostKey = $true
                                                 CompletedPath = '/completed'; MusicDownloadPath = '/music_download' }
            $t | Add-Member NoteProperty FakeSess $sess
            $t | Add-Member ScriptMethod OpenSession { return $this.FakeSess } -Force
            $set = ConvertTo-PnTransferSet -InputObject $t
            $refusedEach = @(foreach ($m in 0..9) {
                (Invoke-PnClaimMaintenance -Config $c -TransferSet $set -Now $t0.AddMinutes($m)).Refused.ContainsKey('default') })
            [PSCustomObject]@{ RefusedEach = $refusedEach; Remembered = $script:PnClaimRefusals.Count }
        }
        @($r.RefusedEach | Where-Object { $_ }).Count | Should -Be 10 -Because 'an unanswered probe is asked again every Assemble'
        $r.Remembered | Should -Be 0 -Because 'an outage never enters the backoff, so it can never give up on the stack'
    }

    It 'names what the unanswered probe hit in the refusal line, and alerts once while that text varies' {
        # 2026-09-30: overflow boxes logged only "the claim capability probe got no answer";
        # the session's own error -- which says whether it was the key, the host key or the
        # shell -- was thrown away.
        $r = InModuleScope PnPipeline -Parameters @{ r = $script:root; t0 = $script:t0 } {
            param($r, $t0)
            $c = @{ StateDir = (Join-Path $r 'state'); LogDir = (Join-Path $r 'logs'); PipelineName = 'pnA'
                    ClaimReleaseMinutes = 30; StackFailedRetentionDays = 0; MaxAlbumDisambiguation = 20; NtfyUrl = '' }
            New-Item -ItemType Directory -Path $c.StateDir, $c.LogDir -Force | Out-Null
            $t = New-PnWinScpTransfer -Config @{ SshHost = 'h'; SshUser = 'u'; SshPassword = 'p'; AcceptAnySshHostKey = $true
                                                 CompletedPath = '/completed'; MusicDownloadPath = '/music_download' }
            $t | Add-Member NoteProperty N 0
            $t | Add-Member ScriptMethod OpenSession { $this.N++; throw "Authentication failed (attempt $($this.N))" } -Force
            $set = ConvertTo-PnTransferSet -InputObject $t
            foreach ($m in 0..2) {
                $ctx = Invoke-PnClaimMaintenance -Config $c -TransferSet $set -Now $t0.AddMinutes($m)
                Write-PnClaimRefusals -Config $c -Context $ctx
            }
            [PSCustomObject]@{
                Log    = @(Get-Content -LiteralPath (Join-Path $c.LogDir "pipeline-$(Get-Date -f yyyy-MM-dd).log") |
                           Where-Object { $_ -match "source 'default' was NOT gathered from" })
                Alerts = @(Get-Content -LiteralPath (Get-PnAlertQueuePath -Config $c) | Where-Object { $_ -match 'Claiming refused' }) }
        }
        $r.Log.Count | Should -Be 3
        $r.Log[0] | Should -Match 'the claim capability probe got no answer \(Authentication failed \(attempt 1\)\); it did not answer'
        $r.Alerts.Count | Should -Be 1 -Because 'the fault text varies, but the class stays outage'
    }

    It 'is forgotten by a restart, which checks it again from the start of the schedule' {
        $cfg = New-RefusalConfig -Root $script:root
        Set-ForeignOwner -Config $cfg
        foreach ($m in @(0, 1, 3)) { $null = Invoke-RefusalAssemble -Config $cfg -Now $script:t0.AddMinutes($m) }

        # A new watcher process imports the module afresh.
        Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
        $null = Invoke-RefusalAssemble -Config $cfg -Now $script:t0.AddMinutes(3.5)

        $lines = @(Get-StackALines -Config $cfg)
        $lines.Count | Should -Be 4 -Because 'the restart re-checked it at once instead of waiting for +8'
        $lines[-1] | Should -Match 'next check in 1 min' -Because 'the schedule starts again'
    }

    It 'probes the WinSCP seam again on a re-check instead of trusting the cached refusal' {
        # SupportsClaims caches a negative verdict in ClaimCapable for the life of the transfer,
        # so a re-check that did not clear it would read the stale 'no' for ever.
        $ok = InModuleScope PnPipeline -Parameters @{ r = $script:root; t0 = $script:t0 } {
            param($r, $t0)
            $c = @{ StateDir = (Join-Path $r 'state'); LogDir = (Join-Path $r 'logs'); PipelineName = 'pnA'
                    ClaimReleaseMinutes = 30; StackFailedRetentionDays = 0; MaxAlbumDisambiguation = 20 }
            New-Item -ItemType Directory -Path $c.StateDir, $c.LogDir -Force | Out-Null
            $sess = [PSCustomObject]@{ CapOk = $false }
            $sess | Add-Member ScriptMethod ExecuteCommand {
                param($cmd)
                if ($cmd -match 'PN_CLAIM_CAP_OK') {
                    $o = 'PN_CAP_DONE'
                    if ($this.CapOk) { $o = "PN_CLAIM_CAP_OK`nPN_CAP_DONE" }
                    return [PSCustomObject]@{ Output = $o }
                }
                return [PSCustomObject]@{ Output = 'PN_OK' }
            }
            $sess | Add-Member ScriptMethod Dispose { }
            $t = New-PnWinScpTransfer -Config @{ SshHost = 'h'; SshUser = 'u'; SshPassword = 'p'; AcceptAnySshHostKey = $true
                                                 CompletedPath = '/completed'; MusicDownloadPath = '/music_download' }
            $t | Add-Member NoteProperty FakeSess $sess
            $t | Add-Member ScriptMethod OpenSession { return $this.FakeSess } -Force
            $set = ConvertTo-PnTransferSet -InputObject $t

            $before = Invoke-PnClaimMaintenance -Config $c -TransferSet $set -Now $t0
            $sess.CapOk = $true
            $after = Invoke-PnClaimMaintenance -Config $c -TransferSet $set -Now $t0.AddMinutes(1)
            [PSCustomObject]@{ RefusedBefore = $before.Refused.ContainsKey('default')
                               RefusedAfter = $after.Refused.ContainsKey('default'); CapableAfter = $after.Capable.ContainsKey('default') }
        }
        $ok.RefusedBefore | Should -BeTrue
        $ok.RefusedAfter | Should -BeFalse
        $ok.CapableAfter | Should -BeTrue
    }

    It 'does not read a re-check whose reconcile got no answer as a recovery' {
        # An empty reply parses as Status 'error'. It used to mark the stack capable, forget its
        # refusal and alert "works again" on a stack that had not answered at all.
        $cfg = New-RefusalConfig -Root $script:root
        New-PnTestAlbum -Path (Join-Path $cfg.Sources[0].LocalCompletedRoot 'ArtistA\Album')
        Set-ForeignOwner -Config $cfg
        $null = Invoke-RefusalAssemble -Config $cfg -Now $script:t0
        Remove-ForeignOwner -Config $cfg
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg; n = $script:t0.AddMinutes(1) } {
            param($c, $n)
            $set = New-PnTransferSet -Config $c -Kind 'Local'
            try {
                $set.Source('stackA') | Add-Member -MemberType ScriptMethod -Name ReconcileOwn -Force -Value {
                    param([string]$Name, [string]$Token, [int]$Cap)
                    [PSCustomObject]@{ Status = 'error'; Detail = 'the reply carried no sentinel'; Batches = @(); Released = @(); Left = @() }
                }
                $a = Invoke-PnAssemblePhase -Config $c -TransferSet $set -Now $n
                [PSCustomObject]@{
                    Sources    = @(@($a.Manifest.Albums) | Where-Object { $_ } | ForEach-Object { [string]$_.Source })
                    Remembered = $script:PnClaimRefusals.ContainsKey('stackA') }
            } finally { $set.Dispose() }
        }
        @($r.Sources) | Should -Not -Contain 'stackA'
        $r.Remembered | Should -BeTrue -Because 'an unanswered re-check is neither a recovery nor a new refusal'
        @(Get-StackAAlerts -Config $cfg | Where-Object { $_ -match 'works again' }).Count | Should -Be 0
    }
}
