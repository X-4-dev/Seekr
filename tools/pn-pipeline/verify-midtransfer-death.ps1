<#
    A REAL stack dying in the MIDDLE of a Pull transfer, through the real WinSCP seam and the
    real claim scripts (2.51.0 outage path). verify-dead-stack.ps1 covers a box that is dead
    before a call starts; this covers one that dies with transfers in flight.

    HOW THE BOX "DIES". It does not: the box stays up and nothing on it is disturbed but a
    scratch root. PN connects through a local TCP relay (127.0.0.1:<port> -> the box), and
    the relay is armed to go SILENT after a set number of bytes have come down: it stops
    passing traffic both ways and holds every connection open, and new connections are
    accepted and never answered -- what a partitioned or powered-off box looks like from
    this side. "Revive" switches it back to relaying.

    ISOLATION. Everything on the box lives under -RemoteRoot, which must be a fresh
    '<home>/pn-deadtest-*' path; the script refuses anything else, never touches the box's
    real overflow directory, counts that directory's entries before and after, and removes
    the scratch root at the end.

    Scenario A: dies mid-transfer, answers again inside SourceDownCedeMinutes -> pass 1
    transient, nothing charged, outage recorded; pass 2 after revival pulls and commits
    everything and closes the outage.
    Scenario B: dies mid-transfer and stays dead past the budget -> the pass that cedes
    finishes Pull with the releases pending; after revival the pending releases land and
    the albums are back where they started on the stack.

    Needs Windows PowerShell 5.1 and WinSCP, a .ppk key and the box's pinned host key.
    Run:  powershell.exe -NoProfile -File .\verify-midtransfer-death.ps1 -SshHost h -SshPort p `
              -SshUser u -SshKeyPath key.ppk -SshHostKeyFingerprint 'ssh-ed25519 255 ...' `
              -RemoteHome /home/u
#>
param(
    [Parameter(Mandatory)][string]$SshHost,
    [int]$SshPort = 22,
    [Parameter(Mandatory)][string]$SshUser,
    [Parameter(Mandatory)][string]$SshKeyPath,
    [Parameter(Mandatory)][string]$SshHostKeyFingerprint,
    [Parameter(Mandatory)][string]$RemoteHome,
    # Per track; each scenario makes 4 albums of 2 tracks.
    [int]$TrackMB = 15,
    # Where in the transfer the box dies: this fraction of the albums' bytes has come down.
    [double]$CutFraction = 0.35,
    [int]$TimeoutSeconds = 30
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

# ------------------------------------------------------------------ the relay
Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Net;
using System.Net.Sockets;
using System.Threading;

public static class PnDeathRelay {
    static TcpListener listener;
    static string upHost; static int upPort;
    static volatile int mode;            // 0 relaying, 1 silent
    static long down;                    // bytes relayed box -> PN
    static long armAt = -1;              // go silent once 'down' reaches this
    public static DateTime CutAt = DateTime.MinValue;
    public static long BytesAtCut;
    public static int Connections;
    public static int HeldSilent;

    public static int Start(string host, int port) {
        upHost = host; upPort = port;
        listener = new TcpListener(IPAddress.Loopback, 0);
        listener.Start();
        Thread t = new Thread(AcceptLoop); t.IsBackground = true; t.Start();
        return ((IPEndPoint)listener.LocalEndpoint).Port;
    }
    public static long Down { get { return Interlocked.Read(ref down); } }
    public static bool Silent { get { return mode != 0; } }
    public static void ArmAfter(long bytes) {
        CutAt = DateTime.MinValue; BytesAtCut = 0;
        Interlocked.Exchange(ref armAt, Interlocked.Read(ref down) + bytes);
    }
    public static void Revive() { Interlocked.Exchange(ref armAt, -1); mode = 0; }
    public static void Stop() { try { listener.Stop(); } catch { } }

    static void AcceptLoop() {
        while (true) {
            TcpClient c;
            try { c = listener.AcceptTcpClient(); } catch { return; }
            Interlocked.Increment(ref Connections);
            if (mode != 0) {
                // A dead box: the connect "succeeds" locally and nothing ever answers.
                Interlocked.Increment(ref HeldSilent);
                Thread h = new Thread(delegate() { Hold(c); }); h.IsBackground = true; h.Start();
                continue;
            }
            TcpClient u = new TcpClient();
            try { u.Connect(upHost, upPort); } catch { try { c.Close(); } catch { } continue; }
            Pump(c, u, false);
            Pump(u, c, true);
        }
    }
    static void Hold(TcpClient c) {
        while (mode != 0) Thread.Sleep(200);
        try { c.Close(); } catch { }      // revived: this connection never saw a server
    }
    static void Pump(TcpClient from, TcpClient to, bool isDown) {
        Thread t = new Thread(delegate() {
            byte[] buf = new byte[65536];
            try {
                NetworkStream fs = from.GetStream(), ts = to.GetStream();
                while (true) {
                    while (mode != 0) Thread.Sleep(200);
                    int n = fs.Read(buf, 0, buf.Length);
                    if (n <= 0) break;
                    // The cut landed while this read was in flight: the bytes are lost, as in
                    // a real partition, and the stream is broken for good.
                    if (mode != 0) continue;
                    ts.Write(buf, 0, n);
                    if (isDown) {
                        long d = Interlocked.Add(ref down, n);
                        long a = Interlocked.Read(ref armAt);
                        if (a >= 0 && d >= a && mode == 0) { mode = 1; CutAt = DateTime.Now; BytesAtCut = d; }
                    }
                }
            }
            catch { }
            try { from.Close(); } catch { }
            try { to.Close(); } catch { }
        });
        t.IsBackground = true;
        t.Start();
    }
}
'@

# ------------------------------------------------------------------ the box, direct
if ($RemoteHome -notmatch '^/[^\s''"]+$') { throw "RemoteHome '$RemoteHome' is not a plain absolute path." }
$tag        = [guid]::NewGuid().ToString('N').Substring(0, 8)
$remoteRoot = "$($RemoteHome.TrimEnd('/'))/pn-deadtest-$tag"
$local      = Join-Path $env:TEMP "pn-deadtest-$tag"
Write-Host "remote scratch: $remoteRoot"
Write-Host "local scratch:  $local"

$direct = @{
    SshProtocol = 'Sftp'; SshHost = $SshHost; SshPort = $SshPort; SshUser = $SshUser; SshKeyPath = $SshKeyPath
    SshHostKeyFingerprint = $SshHostKeyFingerprint; SshTimeoutSeconds = 60
    CompletedPath = "$remoteRoot/unused"; MusicDownloadPath = "$remoteRoot/unused"; LogDir = $env:TEMP
}
function Invoke-Box {
    # One command on the box over its own direct session (never through the relay).
    param([string]$Command)
    if ($Command -match 'rm -rf' -and $Command -notmatch [regex]::Escape("rm -rf -- '$remoteRoot'")) { throw 'refusing an rm outside the scratch root' }
    return (& $pn { param($c, $cmd)
        $t = New-PnWinScpTransfer -Config $c
        $s = $t.OpenSession()
        try { $r = $s.ExecuteCommand($cmd); return [string]$r.Output + [string]$r.ErrorOutput }
        finally { $s.Dispose() } } $direct $Command)
}
function New-BoxAlbums {
    param([string[]]$Names)
    $cmds = foreach ($n in $Names) {
        $d = "$remoteRoot/completed/$n/Album"
        "mkdir -p '$d' && head -c $($TrackMB * 1MB) /dev/urandom > '$d/01.mp3' && head -c $($TrackMB * 1MB) /dev/urandom > '$d/02.mp3'"
    }
    $out = Invoke-Box -Command (($cmds -join ' && ') + ' && echo PN_MADE')
    if ($out -notmatch 'PN_MADE') { throw "could not create the test albums: $out" }
}
function Get-BoxTree {
    # Every file under the scratch completed/, relative, sorted: what is on the stack now.
    $out = Invoke-Box -Command "cd '$remoteRoot/completed' 2>/dev/null && find . -type f -printf '%P\n' | LC_ALL=C sort; echo PN_END"
    return @(($out -split "`n") | ForEach-Object { $_.Trim() } | Where-Object { $_ -and $_ -ne 'PN_END' })
}

function New-RunConfig {
    param([string]$Name, [int]$RelayPort)
    $root = Join-Path $local $Name
    $c = @{
        Root = $root
        BatchesDir = (Join-Path $root 'batches'); FailedDir = (Join-Path $root 'failed')
        StateDir = (Join-Path $root 'state'); LogDir = (Join-Path $root 'logs')
        PnInputDir = (Join-Path $root 'in'); PnOutputDir = (Join-Path $root 'out')
        NtfyUrl = ''; BatchTargetTracks = 500; BatchMaxGB = 60; DiskMarginGB = 0
        MaxTransientAttempts = 3; CleanEmptySourceDirs = $true; MaxAlbumDisambiguation = 20
        PipelineName = 'pndeadtest'; ClaimReleaseMinutes = 30; PullChunkGB = 10; StackFailedRetentionDays = 7
        SourceDownCedeMinutes = 30; PullCoolOffHours = @(1, 6, 24)
        TransferWorkers = 2; TransferCeilingMinutes = 10
        SshProtocol = 'Sftp'; SshUser = $SshUser; SshKeyPath = $SshKeyPath; SshTimeoutSeconds = $TimeoutSeconds
        SshHostKeyFingerprint = $SshHostKeyFingerprint
        Sources = @(@{ Name = 'deadtest'; SshHost = '127.0.0.1'; SshPort = $RelayPort; CompletedPath = "$remoteRoot/completed" })
        Destination = @{ SshHost = '127.0.0.1'; SshPort = $RelayPort; MusicDownloadPath = "$remoteRoot/music" }
    }
    foreach ($d in @($c.BatchesDir, $c.FailedDir, $c.StateDir, $c.LogDir, $c.PnInputDir, $c.PnOutputDir)) {
        New-Item -ItemType Directory -Path $d -Force | Out-Null
    }
    return $c
}

# Every call below runs in the module's scope (private functions), timed.
function Invoke-Pn {
    param([scriptblock]$Body, [object[]]$ArgList)
    $sw = [Diagnostics.Stopwatch]::StartNew()
    $r = & $pn $Body @ArgList
    return [PSCustomObject]@{ Seconds = $sw.Elapsed.TotalSeconds; Value = $r }
}
$pullPass = {
    param($c, $set, $m)
    $p = $null; $threw = ''
    try { $p = Invoke-PnPullPhase -Config $c -TransferSet $set -Manifest $m } catch { $threw = $_.Exception.Message }
    [PSCustomObject]@{
        Outcome = $(if ($threw) { "THREW: $threw" } else { $p.Outcome }); Message = $(if ($p) { $p.Message } else { '' })
        Attempts = @(@($m.Albums) | ForEach-Object { Get-PnAttempt -Config $c -Key (Get-PnPullAttemptKey -Source 'deadtest' -RelPath $_.RelPath) `
                     -Phase 'pull' -Release (Get-PnAlbumRelease -TrackCount ([int]$_.TrackCount) -Bytes ([long]$_.Bytes)) })
        Since = (Get-PnSourceDownSince -Manifest $m -Source 'deadtest')
        Albums = @(@($m.Albums) | ForEach-Object { [PSCustomObject]@{ RelPath = $_.RelPath; Status = $_.Status; Committed = [bool]$_.Committed
                                                                      ReleasePending = [bool]$_.ReleasePending } })
    }
}
function Show-Albums { param($Pass) foreach ($a in $Pass.Albums) { Write-Host ("      {0,-16} {1,-8} committed={2} releasePending={3}" -f $a.RelPath, $a.Status, $a.Committed, $a.ReleasePending) } }
function Show-Decisions {
    param($Cfg)
    $lines = & $pn { param($c) @(Get-PnDecisionLine -Config $c | Where-Object {
        $_.Event -in 'outage', 'not-charged', 'cede', 'attempt', 'giveup', 'release' -or $_.Message -like 'pass summary*' -or $_.Message -like '*threw*' }) } $Cfg
    foreach ($l in $lines) { Write-Host ("      {0} {1,-5} {2,-11} {3} {4}" -f $l.Stamp, $l.Level, $l.Event, $l.Album, ($l.Message.Substring(0, [Math]::Min(260, $l.Message.Length)))) }
}

$overflowBefore = $null
$relayPort = 0
try {
    $overflowBefore = (Invoke-Box -Command "ls -A '$($RemoteHome.TrimEnd('/'))' | wc -l").Trim()
    $relayPort = [PnDeathRelay]::Start($SshHost, $SshPort)
    Write-Host "relay: 127.0.0.1:$relayPort -> ${SshHost}:$SshPort"
    $albumBytes = [long](4 * 2 * $TrackMB * 1MB)
    $cutBytes   = [long]($albumBytes * $CutFraction)

    foreach ($scenario in 'A', 'B') {
        Write-Host "`n== SCENARIO $scenario $(if ($scenario -eq 'A') { '(dies mid-transfer, back inside the budget)' } else { '(dies mid-transfer, stays dead past the budget)' }) =="
        [PnDeathRelay]::Revive()
        $names = @(1..4 | ForEach-Object { "$scenario$_" })
        New-BoxAlbums -Names $names
        $treeStart = Get-BoxTree
        Write-Host ("  on the box: {0} file(s) in {1} album(s), {2} MB" -f $treeStart.Count, $names.Count, ($albumBytes / 1MB))
        $cfg = New-RunConfig -Name $scenario -RelayPort $relayPort
        $set = & $pn { param($c) New-PnTransferSet -Config $c -Kind 'WinScp' } $cfg
        try {
            $asm = Invoke-Pn { param($c, $s) (Invoke-PnAssemblePhase -Config $c -TransferSet $s -Now (Get-Date)).Manifest } @($cfg, $set)
            $m = $asm.Value
            Write-Host ("  assemble: {0:n1}s, {1} album(s), {2} claimed" -f $asm.Seconds, @($m.Albums).Count, @($m.Albums | Where-Object { $_.ClaimRelPath }).Count)
            Check "$scenario : Assemble claimed all four albums on the real box" { @($m.Albums | Where-Object { $_.ClaimRelPath }).Count -eq 4 }

            [PnDeathRelay]::ArmAfter($cutBytes)
            $downAtStart = [PnDeathRelay]::Down
            $p1 = Invoke-Pn $pullPass @($cfg, $set, $m)
            $cutAt = [PnDeathRelay]::CutAt
            Write-Host ("  pass 1 (box dies after {0:n0} MB): {1:n1}s, {2} {3}" -f ($cutBytes / 1MB), $p1.Seconds, $p1.Value.Outcome, $p1.Value.Message)
            Write-Host ("    relay: cut at {0:HH:mm:ss} after {1:n1} MB down this pass; {2} connection(s) held silent" -f `
                $cutAt, (([PnDeathRelay]::BytesAtCut - $downAtStart) / 1MB), [PnDeathRelay]::HeldSilent)
            Show-Albums $p1.Value
            Check "$scenario : the box really died mid-transfer (the relay cut inside the pull)" { $cutAt -ne [datetime]::MinValue }
            Check "$scenario : pass 1 is transient, not a thrown phase" { $p1.Value.Outcome -eq 'transient' }
            Check "$scenario : pass 1 charges no album" { @($p1.Value.Attempts | Where-Object { $_ -ne 0 }).Count -eq 0 }
            Check "$scenario : pass 1 records the outage" { $null -ne $p1.Value.Since }

            if ($scenario -eq 'A') {
                [PnDeathRelay]::Revive()
                $p2 = Invoke-Pn $pullPass @($cfg, $set, $m)
                Write-Host ("  pass 2 (box answers again): {0:n1}s, {1} {2}" -f $p2.Seconds, $p2.Value.Outcome, $p2.Value.Message)
                Show-Albums $p2.Value
                Check 'A : pass 2 completes Pull' { $p2.Value.Outcome -eq 'ok' }
                Check 'A : every album committed, none charged' {
                    @($p2.Value.Albums | Where-Object { -not $_.Committed }).Count -eq 0 -and @($p2.Value.Attempts | Where-Object { $_ -ne 0 }).Count -eq 0 }
                Check 'A : the outage is closed' { $null -eq $p2.Value.Since }
                $staged = @($names | ForEach-Object {
                    & $pn { param($c, $n) @(Get-ChildItem -LiteralPath (Get-PnSourceStagePath -InputDir $c.PnInputDir -Source 'deadtest' -RelPath "$n\Album") -File -ErrorAction SilentlyContinue) } $cfg $_ })
                Check 'A : every staged track is whole (8 files, each the size on the box)' {
                    $staged.Count -eq 8 -and @($staged | Where-Object { $_.Length -ne ($TrackMB * 1MB) }).Count -eq 0 }
                $tree = Get-BoxTree
                # Anywhere under completed/, claim slots and the .committed area included: a
                # commit empties the album, so no track may be left on the stack.
                Check 'A : the committed albums are gone from the stack, claim area included' { @($tree | Where-Object { $_ -like '*.mp3' }).Count -eq 0 }
            }
            else {
                # 31 minutes later, as far as the budget can tell, and still dead.
                & $pn { param($c, $m) $null = Clear-PnSourceDown -Manifest $m -Source 'deadtest'
                        $null = Set-PnSourceDown -Manifest $m -Source 'deadtest' -Why 'pass 1' -Now (Get-Date).AddMinutes(-31)
                        Save-PnManifest -Config $c -Manifest $m } $cfg $m
                $p2 = Invoke-Pn $pullPass @($cfg, $set, $m)
                Write-Host ("  pass 2 (still dead, past SourceDownCedeMinutes): {0:n1}s, {1} {2}" -f $p2.Seconds, $p2.Value.Outcome, $p2.Value.Message)
                Show-Albums $p2.Value
                $wasCommitted = @($p2.Value.Albums | Where-Object { $_.Committed }).Count
                Check 'B : pass 2 finishes Pull by ceding what was not committed' {
                    $p2.Value.Outcome -eq 'ok' -and @($p2.Value.Albums | Where-Object { -not $_.Committed -and $_.Status -ne 'ceded' }).Count -eq 0 }
                Check 'B : ceded albums are uncounted and carry their release as pending' {
                    @($p2.Value.Albums | Where-Object { $_.Status -eq 'ceded' -and -not $_.ReleasePending }).Count -eq 0 -and
                    @($p2.Value.Attempts | Where-Object { $_ -ne 0 }).Count -eq 0 }
                Check 'B : a ceded album keeps no local copy' {
                    @($p2.Value.Albums | Where-Object { $_.Status -eq 'ceded' } | Where-Object {
                        & $pn { param($c, $r) Test-Path -LiteralPath (Get-PnSourceStagePath -InputDir $c.PnInputDir -Source 'deadtest' -RelPath $r) } $cfg $_.RelPath }).Count -eq 0 }

                # The box answers again: what the next Pull pass (or Assemble's reconcile) does first.
                [PnDeathRelay]::Revive()
                # A fresh set: the old one's sessions died with the box.
                $set.Dispose()
                $set = & $pn { param($c) New-PnTransferSet -Config $c -Kind 'WinScp' } $cfg
                $rel = Invoke-Pn { param($c, $s, $m) Invoke-PnRetryPendingRelease -Config $c -TransferSet $s -Manifest $m } @($cfg, $set, $m)
                $cededN = @($p2.Value.Albums | Where-Object { $_.Status -eq 'ceded' }).Count
                Write-Host ("  after revival: {0} of {1} pending release(s) landed in {2:n1}s" -f $rel.Value, $cededN, $rel.Seconds)
                Check 'B : every pending release lands once the box answers' { $rel.Value -eq $cededN }
                $tree = Get-BoxTree
                $back = @($treeStart | Where-Object { $tree -contains $_ })
                Write-Host ("  on the box now: {0} of the {1} original file(s) back in place ({2} album(s) were committed before the cut)" -f $back.Count, $treeStart.Count, $wasCommitted)
                Check 'B : every ceded album is back in completed/, whole, where it started' {
                    $expect = @($p2.Value.Albums | Where-Object { $_.Status -eq 'ceded' } | ForEach-Object { ($_.RelPath -replace '\\', '/') })
                    @($expect | Where-Object { ($tree -contains "$_/01.mp3") -and ($tree -contains "$_/02.mp3") }).Count -eq $expect.Count }
            }
            Write-Host '    decision lines:'
            Show-Decisions $cfg
        }
        finally { $set.Dispose() }
    }
}
finally {
    [PnDeathRelay]::Revive()
    [PnDeathRelay]::Stop()
    Write-Host "`n== teardown =="
    try {
        $out = Invoke-Box -Command "rm -rf -- '$remoteRoot'; test -e '$remoteRoot' && echo PN_STILL || echo PN_GONE"
        Write-Host "  scratch root: $(if ($out -match 'PN_GONE') { 'removed' } else { "NOT removed: $out" })"
        if ($null -ne $overflowBefore) {
            $after = (Invoke-Box -Command "ls -A '$($RemoteHome.TrimEnd('/'))' | wc -l").Trim()
            Check "the box's home holds what it held before ($overflowBefore entries)" { $after -eq $overflowBefore }
        }
    }
    catch { Write-Host "  TEARDOWN FAILED: $($_.Exception.Message) -- remove $remoteRoot by hand" -ForegroundColor Red; $fails++ }
    Remove-Item -LiteralPath $local -Recurse -Force -ErrorAction SilentlyContinue
}

Write-Host ''
if ($fails -gt 0) { Write-Host "RESULT: $fails check(s) FAILED" -ForegroundColor Red; exit 1 }
Write-Host 'RESULT: all checks passed' -ForegroundColor Green
