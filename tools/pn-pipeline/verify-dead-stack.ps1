<#
    The quarantine-throughput outage path (2.51.0) against the REAL WinSCP seam, on a stack
    that does not answer.

    Every outage test in tests\ fakes the dead link on the Local seam, and the Local seam
    ANSWERS where WinSCP throws -- which hid a Pull-ending throw (review fix 6be06202). This
    drives the production seam at an address that never answers and one that refuses, so
    it touches no server and no data:

      blackhole  192.0.2.1:22   (TEST-NET-1, RFC 5737: packets are dropped -> connect timeout,
                                 what a powered-off or partitioned box looks like)
      refused    127.0.0.1:1    (nothing listens -> an immediate RST, what a box whose sshd
                                 is down looks like)

    PART 1 times every claim-seam call and records whether it RETURNS or THROWS, first with
    a fresh transfer (the capability probe has never answered: ClaimCapable $null) and then
    as after a probe that passed (ClaimCapable $true, cached by the seam).
    PART 2 runs Invoke-PnPullPhase end to end over a claimed batch on the blackhole: pass 1
    must record the outage and charge nothing; pass 2, with the outage backdated past
    SourceDownCedeMinutes, must cede the albums and finish Pull. Wall time is the number
    the review could not measure: every claim call on a dead box pays the connect timeout.
    PART 3 is the probe-outage pass (fresh transfer): an unclaimed album must wait, not be
    pulled claim-free.

    Needs Windows PowerShell 5.1 (WinSCPnet.dll) and WinSCP installed.
    Run:  powershell.exe -NoProfile -File .\verify-dead-stack.ps1 [-TimeoutSeconds 30]
#>
param(
    # SshTimeoutSeconds. 30 is the shipped default; the blackhole's cost scales with it.
    [int]$TimeoutSeconds = 30,
    [string]$BlackholeHost = '192.0.2.1'
)

$ErrorActionPreference = 'Stop'
Import-Module "$PSScriptRoot\PnPipeline.psd1" -Force
$pn = Get-Module PnPipeline

$fails = 0
function Check {
    param([string]$What, [scriptblock]$Test)
    try {
        $r = & $Test
        if ($r) { Write-Host "  PASS  $What" -ForegroundColor Green }
        else { Write-Host "  FAIL  $What" -ForegroundColor Red; $script:fails++ }
    }
    catch {
        Write-Host "  FAIL  $What -- $($_.Exception.Message)" -ForegroundColor Red
        $script:fails++
    }
}

$root = Join-Path $env:TEMP ('pn-deadstack-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
Write-Host "workspace: $root"

function New-DeadConfig {
    # $Part: each part gets its own directories, so one part's log lines are not read as
    # another's (Get-PnDecisionLine reads the day's whole log).
    param([string]$SshHost, [int]$Port, [string]$Part)
    $root = Join-Path $script:root $Part
    $c = @{
        Root = $root
        BatchesDir = (Join-Path $root 'batches'); FailedDir = (Join-Path $root 'failed')
        StateDir = (Join-Path $root 'state'); LogDir = (Join-Path $root 'logs')
        PnInputDir = (Join-Path $root 'in'); PnOutputDir = (Join-Path $root 'out')
        NtfyUrl = ''; BatchTargetTracks = 500; BatchMaxGB = 60; DiskMarginGB = 0
        MaxTransientAttempts = 3; CleanEmptySourceDirs = $true; MaxAlbumDisambiguation = 20
        PipelineName = 'pndeadtest'; ClaimReleaseMinutes = 30; PullChunkGB = 10; StackFailedRetentionDays = 7
        SourceDownCedeMinutes = 30; PullCoolOffHours = @(1, 6, 24)
        TransferWorkers = 2; TransferCeilingMinutes = 5
        # Well-formed, belongs to no server: nothing ever gets far enough to compare it.
        SshProtocol = 'Sftp'; SshUser = 'pn'; SshPassword = 'unused'; SshPort = $Port; SshTimeoutSeconds = $TimeoutSeconds
        SshHostKeyFingerprint = 'ssh-ed25519 255 AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA'
        Sources = @(@{ Name = 'deadbox'; SshHost = $SshHost; CompletedPath = '/srv/pn-dead/completed' })
        Destination = @{ SshHost = $SshHost; MusicDownloadPath = '/srv/pn-dead/music' }
    }
    foreach ($d in @($c.BatchesDir, $c.FailedDir, $c.StateDir, $c.LogDir, $c.PnInputDir, $c.PnOutputDir)) {
        New-Item -ItemType Directory -Path $d -Force | Out-Null
    }
    return $c
}

function Measure-Call {
    param([string]$Name, [scriptblock]$Call)
    $sw = [Diagnostics.Stopwatch]::StartNew()
    $out = ''; $threw = $false
    try { $r = & $Call; $out = "returned $(if ($null -eq $r) { '$null' } elseif ($r -is [bool]) { $r } else { $r.GetType().Name })" }
    catch {
        $threw = $true
        $ex = $_.Exception
        while ($null -ne $ex.InnerException -and $ex.Message -like 'Exception calling "*') { $ex = $ex.InnerException }
        $out = "THREW: $(($ex.Message -split "`n")[0])"
    }
    $sw.Stop()
    Write-Host ("    {0,-16} {1,8:n1}s  {2}" -f $Name, $sw.Elapsed.TotalSeconds, $out)
    return [PSCustomObject]@{ Name = $Name; Seconds = $sw.Elapsed.TotalSeconds; Threw = $threw; Out = $out }
}

try {
    # ---------------------------------------------------------------- PART 1
    $cases = @(@{ Kind = 'blackhole'; Host = $BlackholeHost; Port = 22 }, @{ Kind = 'refused'; Host = '127.0.0.1'; Port = 1 })
    $part1 = @{}
    foreach ($case in $cases) {
        Write-Host "`n== PART 1: claim seam on a $($case.Kind) stack ($($case.Host):$($case.Port), SshTimeoutSeconds $TimeoutSeconds) =="
        $cfg = New-DeadConfig -SshHost $case.Host -Port $case.Port -Part "p1-$($case.Kind)"
        # Built in the module's scope (a private function); its ScriptMethods keep that scope.
        $set = & $pn { param($c) New-PnTransferSet -Config $c -Kind 'WinScp' } $cfg
        try {
            $t = $set.Source('deadbox')
            $rows = @()
            Write-Host '  fresh transfer (probe never answered):'
            $rows += Measure-Call 'SupportsClaims' { $t.SupportsClaims() }
            Write-Host ("    ClaimCapable = {0}; ClaimProbeFault = {1}" -f $(if ($null -eq $t.ClaimCapable) { '$null' } else { $t.ClaimCapable }), $t.ClaimProbeFault)
            $probeCapable = $t.ClaimCapable; $probeFault = [string]$t.ClaimProbeFault

            Write-Host '  as after a probe that passed (ClaimCapable $true):'
            $t.ClaimCapable = $true
            $item = [PSCustomObject]@{ Slot = 'a0001'; RelPath = 'Artist/Album' }
            $rows += Measure-Call 'TouchClaim'      { $t.TouchClaim('pndeadtest', 'B1') }
            $rows += Measure-Call 'SlotStates'      { $t.SlotStates('pndeadtest', 'B1', @($item)) }
            $rows += Measure-Call 'ClaimAlbums'     { $t.ClaimAlbums('pndeadtest', 'ffff', 'B1', @($item)) }
            $rows += Measure-Call 'CommitAlbums'    { $t.CommitAlbums('pndeadtest', 'B1', [string[]]@('a0001')) }
            $rows += Measure-Call 'ReleaseAlbums'   { $t.ReleaseAlbums('pndeadtest', 'B1', [string[]]@('a0001'), 40) }
            $rows += Measure-Call 'FailAlbums'      { $t.FailAlbums('pndeadtest', 'B1', [string[]]@('a0001')) }
            $rows += Measure-Call 'CleanClaimBatch' { $t.CleanClaimBatch('pndeadtest', 'B1', [string[]]@(), [string[]]@(), 40) }
            $pullItem = [PSCustomObject]@{ RelPath = 'Artist\Album'; Bytes = [long]1; Source = 'deadbox'
                                           LocalDir = (Join-Path $cfg.PnInputDir 'x'); RemoteRelPath = '.pn-claim/pndeadtest/B1/a0001' }
            $rows += Measure-Call 'PullAlbums'      { @($t.PullAlbums(@($pullItem), $null, $null)) }
            $part1[$case.Kind] = [PSCustomObject]@{ Rows = $rows; Capable = $probeCapable; Fault = $probeFault }
        }
        finally { $set.Dispose() }
    }
    foreach ($k in $part1.Keys) {
        $p = $part1[$k]
        # The harness's own guard: a session that fails while BUILDING its options never
        # reached the network, and would pass every check below while measuring nothing.
        Check "$k : the probe reached the network (its fault is not a session-options error)" { $p.Fault -and $p.Fault -notmatch 'Exception setting|Cannot convert' }
        Check "$k : a failed probe is an outage, not a verdict (ClaimCapable stays `$null, the fault is named)" { $null -eq $p.Capable -and $p.Fault }
        Check "$k : SupportsClaims and TouchClaim answer false, never throw" {
            @($p.Rows | Where-Object { $_.Name -in 'SupportsClaims', 'TouchClaim' -and ($_.Threw -or $_.Out -ne 'returned False') }).Count -eq 0 }
    }

    # ---------------------------------------------------------------- PART 2
    Write-Host "`n== PART 2: Pull over a claimed batch on the blackhole ($BlackholeHost) =="
    $cfg = New-DeadConfig -SshHost $BlackholeHost -Port 22 -Part 'p2'
    $r2 = & $pn {
        param($c)
        $set = New-PnTransferSet -Config $c -Kind 'WinScp'
        try {
            $set.Source('deadbox').ClaimCapable = $true     # the probe passed before the box died
            $id = Get-PnPipelineIdentity -Config $c
            $units = @([PSCustomObject]@{ Albums = @(
                [PSCustomObject]@{ RelPath = 'Dead1\Album'; TrackCount = 2; Bytes = [long]200; Source = 'deadbox' },
                [PSCustomObject]@{ RelPath = 'Dead2\Album'; TrackCount = 2; Bytes = [long]200; Source = 'deadbox' }) })
            $m = New-PnManifest -BatchId '2026-09-30T2300' -Units $units -Now (Get-Date)
            $i = 1
            foreach ($a in @($m.Albums)) {
                $slot = Format-PnClaimSlot -Index $i; $i++
                Add-PnManifestProperty -Manifest $a -Name 'ClaimSlot' -Value $slot
                Add-PnManifestProperty -Manifest $a -Name 'ClaimRelPath' -Value (Get-PnClaimRelPath -Name $id.Name -BatchId $m.BatchId -Slot $slot)
            }
            Save-PnManifest -Config $c -Manifest $m

            $sw = [Diagnostics.Stopwatch]::StartNew()
            $p1 = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
            $t1 = $sw.Elapsed.TotalSeconds
            $att = @($m.Albums | ForEach-Object {
                Get-PnAttempt -Config $c -Key (Get-PnPullAttemptKey -Source 'deadbox' -RelPath $_.RelPath) -Phase 'pull' `
                    -Release (Get-PnAlbumRelease -TrackCount 2 -Bytes 200) })
            $since1 = Get-PnSourceDownSince -Manifest $m -Source 'deadbox'

            # 31 minutes later, as far as the budget can tell.
            $null = Clear-PnSourceDown -Manifest $m -Source 'deadbox'
            $null = Set-PnSourceDown -Manifest $m -Source 'deadbox' -Why 'pass 1' -Now (Get-Date).AddMinutes(-31)
            Save-PnManifest -Config $c -Manifest $m
            $sw.Restart()
            $p2 = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
            $t2 = $sw.Elapsed.TotalSeconds
            [PSCustomObject]@{ P1 = $p1; T1 = $t1; Attempts = $att; Since1 = $since1; P2 = $p2; T2 = $t2
                               Status = @($m.Albums | ForEach-Object { $_.Status }); Pending = @($m.Albums | ForEach-Object { [bool]$_.ReleasePending })
                               Log = @(Get-PnDecisionLine -Config $c | Where-Object { $_.Event -in 'outage', 'not-charged', 'cede', 'attempt', 'release' -or $_.Message -like 'pass summary*' }) }
        }
        finally { $set.Dispose() }
    } $cfg
    Write-Host ("  pass 1: {0:n1}s, outcome {1}: {2}" -f $r2.T1, $r2.P1.Outcome, $r2.P1.Message)
    Write-Host ("  pass 2: {0:n1}s, outcome {1}: {2}" -f $r2.T2, $r2.P2.Outcome, $r2.P2.Message)
    Write-Host '  decision lines:'
    foreach ($l in $r2.Log) { Write-Host ("    {0,-5} {1,-11} {2} {3}" -f $l.Level, $l.Event, $l.Album, $l.Message) }
    Check 'pass 1 is transient, not a thrown phase' { $r2.P1.Outcome -eq 'transient' }
    Check 'pass 1 charges no album' { @($r2.Attempts | Where-Object { $_ -ne 0 }).Count -eq 0 }
    Check 'pass 1 records the outage' { $null -ne $r2.Since1 }
    Check 'pass 2 cedes both albums and finishes Pull' { $r2.P2.Outcome -eq 'ok' -and @($r2.Status | Where-Object { $_ -ne 'ceded' }).Count -eq 0 }
    Check 'pass 2 leaves their releases pending for the next Assemble (the box cannot take them)' { @($r2.Pending | Where-Object { -not $_ }).Count -eq 0 }

    # ---------------------------------------------------------------- PART 3
    Write-Host "`n== PART 3: probe outage (fresh transfer) with a claimed and an UNCLAIMED album =="
    $cfg = New-DeadConfig -SshHost '127.0.0.1' -Port 1 -Part 'p3'
    $r3 = & $pn {
        param($c)
        $set = New-PnTransferSet -Config $c -Kind 'WinScp'
        try {
            $id = Get-PnPipelineIdentity -Config $c
            $units = @([PSCustomObject]@{ Albums = @(
                [PSCustomObject]@{ RelPath = 'Claimed\Album'; TrackCount = 2; Bytes = [long]200; Source = 'deadbox' },
                [PSCustomObject]@{ RelPath = 'Unclaimed\Album'; TrackCount = 2; Bytes = [long]200; Source = 'deadbox' }) })
            $m = New-PnManifest -BatchId '2026-09-30T2301' -Units $units -Now (Get-Date)
            $a = @($m.Albums)[0]
            Add-PnManifestProperty -Manifest $a -Name 'ClaimSlot' -Value 'a0001'
            Add-PnManifestProperty -Manifest $a -Name 'ClaimRelPath' -Value (Get-PnClaimRelPath -Name $id.Name -BatchId $m.BatchId -Slot 'a0001')
            Save-PnManifest -Config $c -Manifest $m
            $sw = [Diagnostics.Stopwatch]::StartNew()
            $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m
            [PSCustomObject]@{ P = $p; T = $sw.Elapsed.TotalSeconds
                               NotCharged = @(Get-PnDecisionLine -Config $c -Event 'not-charged')
                               Attempts = @(Get-PnDecisionLine -Config $c -Event 'attempt') }
        }
        finally { $set.Dispose() }
    } $cfg
    Write-Host ("  {0:n1}s, outcome {1}" -f $r3.T, $r3.P.Outcome)
    foreach ($l in $r3.NotCharged) { Write-Host "    $($l.Album): $($l.Message)" }
    Check 'both albums wait as route failures, uncounted' {
        $r3.P.Outcome -eq 'transient' -and $r3.Attempts.Count -eq 0 -and
        @($r3.NotCharged | Where-Object { $_.Message -like '*(route)*' }).Count -eq 2 }
}
finally {
    Remove-Item -LiteralPath $root -Recurse -Force -ErrorAction SilentlyContinue
}

Write-Host ''
if ($fails -gt 0) { Write-Host "RESULT: $fails check(s) FAILED" -ForegroundColor Red; exit 1 }
Write-Host 'RESULT: all checks passed' -ForegroundColor Green
