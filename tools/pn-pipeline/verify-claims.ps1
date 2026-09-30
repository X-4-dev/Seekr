<#
    Claims against a REAL download stack, through the real WinSCP seam, on a SCRATCH root.

    The unit suite runs the claim commands in Git Bash, whose rename semantics are MSYS's,
    not Linux's. This is the authority for what matters on the server: two sessions racing
    for one album, a commit racing a reaper, `find -prune` vs `-delete`, `touch -c` moving
    mtime on the real filesystem, and the capability probe.

    NEVER point -ScratchRoot at a live completed path. It is created and removed here.

    Run:
      powershell.exe -NoProfile -File .\verify-claims.ps1 -ConfigPath .\config.psd1 -Source stack1 -ScratchRoot /mnt/data/soularr_downloads/completed-claimtest

    -ScratchRoot is a SIBLING of that source's CompletedPath: same filesystem, never inside it.
    The script refuses either mistake before measuring anything.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$ConfigPath,
    [Parameter(Mandatory)][string]$Source,
    [Parameter(Mandatory)][string]$ScratchRoot,
    [int]$Albums = 200
)

$ErrorActionPreference = 'Stop'
# In the BODY, never a param default: $PSScriptRoot is empty in an advanced script's
# param() under `powershell.exe -File` (FileInvocation.Tests.ps1).
$here = $PSScriptRoot
Import-Module (Join-Path $here 'PnPipeline.psd1') -Force
$m = Get-Module PnPipeline

if ($ScratchRoot -notmatch '^/[A-Za-z0-9._/-]+$' -or $ScratchRoot -match '(^|/)(completed|music_download)/?$') {
    throw "ScratchRoot '$ScratchRoot' must be a plain absolute path and must not be a live completed or music_download root."
}

$fails = 0
function Check {
    param([string]$What, [scriptblock]$Test)
    try {
        if (& $Test) { Write-Host "  PASS  $What" -ForegroundColor Green }
        else { Write-Host "  FAIL  $What" -ForegroundColor Red; $script:fails++ }
    }
    catch { Write-Host "  FAIL  $What -- $($_.Exception.Message)" -ForegroundColor Red; $script:fails++ }
}

# THE RACERS ARE JOBS, AND A JOB THAT DIES MUST SAY WHY. `Receive-Job -Wait -AutoRemoveJob`
# rethrew a racer's failure as PowerShell's own "cannot remove the job because it does not
# exist or because it is a child job", which named nothing (2026-09-30, box1: the host was
# refusing logins past its per-account limit). Each job is waited for, its state and errors
# are printed and counted as a FAIL, and it is removed -- always.
function Wait-VerifyGate {
    # Until every job is at the gate -- or has already finished, which only a failure does
    # before the gate opens. Waiting the full deadline for a dead job cost three minutes.
    param([object[]]$Jobs, [string]$Gate, [int]$Minutes = 3)
    $deadline = (Get-Date).AddMinutes($Minutes)
    while ((Get-Date) -lt $deadline) {
        if (@(Get-ChildItem -Path "$Gate.ready-*" -ErrorAction SilentlyContinue).Count -ge $Jobs.Count) { return }
        if (@($Jobs | Where-Object { $_.State -ne 'Running' -and $_.State -ne 'NotStarted' }).Count -gt 0) { return }
        Start-Sleep -Milliseconds 100
    }
}
function Receive-VerifyJob {
    param([Parameter(Mandatory)][object]$Job, [Parameter(Mandatory)][string]$What)
    try {
        $null = Wait-Job -Job $Job
        $out = @(Receive-Job -Job $Job -ErrorAction SilentlyContinue -ErrorVariable jobErrors)
        # .Message, not the object: a Reason's ToString() adds its type name, and the same
        # error then printed twice.
        $why = @(@($jobErrors | ForEach-Object { $_.Exception.Message }) +
                 @($Job.ChildJobs | ForEach-Object { if ($_.JobStateInfo.Reason) { $_.JobStateInfo.Reason.Message } }) |
                 Where-Object { $_ } | ForEach-Object { ([string]$_) -replace '\s+', ' ' } | Select-Object -Unique)
        if ($Job.State -ne 'Completed' -or $why.Count -gt 0) {
            Write-Host ("  FAIL  {0} ended {1}: {2}" -f $What, $Job.State, $(if ($why.Count) { $why -join ' || ' } else { 'no error recorded' })) -ForegroundColor Red
            $script:fails++
        }
        return $out
    }
    finally { Remove-Job -Job $Job -Force -ErrorAction SilentlyContinue }
}

$built = & $m { param($p, $s, $r) New-PnVerifyTransfer -ConfigPath $p -Source $s -ScratchRoot $r } $ConfigPath $Source $ScratchRoot
$t = $built.Transfer

# The source's REAL CompletedPath, which the transfer above no longer carries. Rename
# exclusivity is a property of a filesystem: a scratch root on another mount (the example
# `/completed-claimtest` sits on / when the stack's path is /mnt/data/.../completed)
# measures the wrong one and passes with false confidence. And a scratch root INSIDE the
# live path would put 200 synthetic albums in the pipeline's inventory.
$realCompleted = $built.RealPath
if ($ScratchRoot.TrimEnd('/') -eq $realCompleted -or $ScratchRoot.StartsWith($realCompleted + '/')) {
    throw "ScratchRoot '$ScratchRoot' is, or is inside, the live CompletedPath '$realCompleted'. Use a sibling such as '$realCompleted-claimtest'."
}

$q = "'" + $ScratchRoot + "'"
$sess = $t.OpenSession()
try {
    Write-Host "building $Albums synthetic albums under $ScratchRoot"
    [void]$sess.ExecuteCommand("rm -rf -- $q; mkdir -p $q && cd $q && for i in `$(seq 1 $Albums); do mkdir -p A`$i/Album && head -c 1000 /dev/zero > A`$i/Album/01.mp3; done; echo PN_OK")

    $rq = "'" + ($realCompleted -replace "'", "'\''") + "'"
    $devs = ([string]$sess.ExecuteCommand("echo PN_DEV `$(stat -c %d $q 2>/dev/null) `$(stat -c %d $rq 2>/dev/null)").Output).Trim()
    if ($devs -notmatch '^PN_DEV (\d+) (\d+)$' -or $Matches[1] -ne $Matches[2]) {
        throw ("ScratchRoot '$ScratchRoot' is not on the same filesystem as CompletedPath '$realCompleted' " +
               "(stat says: $devs), so nothing measured here would be about that filesystem. Use a sibling such as '$realCompleted-claimtest'.")
    }
    Write-Host "  ok    scratch root shares a filesystem with $realCompleted"

    Check 'the capability probe passes' { $t.SupportsClaims() }

    $items = 1..$Albums | ForEach-Object { [PSCustomObject]@{ Slot = ('a{0:D4}' -f $_); RelPath = "A$_\Album" } }

    # 1. Two sessions claim the same albums at once.
    $job = {
        param($ModulePath, $CfgPath, $Src, $Root, $Name, $Token, $Items, $Gate)
        Import-Module $ModulePath -Force
        $mm = Get-Module PnPipeline
        $tt = (& $mm { param($p, $s, $r) New-PnVerifyTransfer -ConfigPath $p -Source $s -ScratchRoot $r } $CfgPath $Src $Root).Transfer
        $tt.BeginSourceScan()
        [IO.File]::WriteAllText("$Gate.ready-$Name", '')
        while (-not (Test-Path -LiteralPath "$Gate.go")) { Start-Sleep -Milliseconds 20 }
        $r = $tt.ClaimAlbums($Name, $Token, 'VERIFY', $Items)
        $tt.EndSourceScan()
        # One item per won slot: a single returned array would come back as ONE object.
        @($r.Verdicts.GetEnumerator() | Where-Object { $_.Value -eq 'WON' } | ForEach-Object { [string]$_.Key })
    }
    $gate = Join-Path $env:TEMP ('pn-claimgate-' + [guid]::NewGuid().ToString('N'))
    $modPath = Join-Path $here 'PnPipeline.psd1'
    $j1 = Start-Job -ScriptBlock $job -ArgumentList $modPath, (Resolve-Path $ConfigPath).Path, $Source, $ScratchRoot, 'verifyA', ('a' * 32), $items, $gate
    $j2 = Start-Job -ScriptBlock $job -ArgumentList $modPath, (Resolve-Path $ConfigPath).Path, $Source, $ScratchRoot, 'verifyB', ('b' * 32), $items, $gate
    Wait-VerifyGate -Jobs @($j1, $j2) -Gate $gate
    [IO.File]::WriteAllText("$gate.go", '')
    $wonA = @(Receive-VerifyJob -Job $j1 -What 'claimer A' | ForEach-Object { [string]$_ })
    $wonB = @(Receive-VerifyJob -Job $j2 -What 'claimer B' | ForEach-Object { [string]$_ })
    Remove-Item -Path "$gate*" -Force -ErrorAction SilentlyContinue
    Check "two racing claimers won $Albums albums between them" { ($wonA.Count + $wonB.Count) -eq $Albums }
    Check 'no album was won by both' { @($wonA | Where-Object { $wonB -contains $_ }).Count -eq 0 }
    Check 'no album was lost' {
        ([string]$sess.ExecuteCommand("find $q/.pn-claim -name 01.mp3 | wc -l").Output).Trim() -eq [string]$Albums
    }

    # 2. The inventory hides claims; the sweep leaves the claim tree intact.
    [void]$sess.ExecuteCommand("mkdir -p $q/Visible/Album $q/Empty/Shell && head -c 10 /dev/zero > $q/Visible/Album/01.mp3; mkdir -p $q/.pn-claim/verifyA/VERIFY/.committed/a9999; echo PN_OK")
    # Sent exactly as Assemble sends them: through Invoke-PnShellCommand, keep-alive and all.
    $invOut = [string](& $m { param($s, $r) (Invoke-PnShellCommand -Session $s -Command (Get-PnSourceInventoryCommand -Root $r)).Output } $sess $ScratchRoot)
    $inv = @(& $m { param($o, $r) ConvertFrom-PnFindAggregate -Output $o -Root $r } $invOut $ScratchRoot)
    Check 'the inventory lists only the unclaimed album' { $inv.Count -eq 1 -and $inv[0].RelPath -eq 'Visible\Album' }
    $null = & $m { param($s, $r) Invoke-PnShellCommand -Session $s -Command (Get-PnSweepCommand -Root $r) } $sess $ScratchRoot
    Check 'the sweep removed an ordinary empty directory' { ([string]$sess.ExecuteCommand("[ -d $q/Empty ] && echo Y || echo N").Output).Trim() -eq 'N' }
    Check 'the sweep left the empty tombstone under .pn-claim' { ([string]$sess.ExecuteCommand("[ -d $q/.pn-claim/verifyA/VERIFY/.committed/a9999 ] && echo Y || echo N").Output).Trim() -eq 'Y' }

    # 3. touch -c moves mtime and find -mmin sees it on this filesystem.
    [void]$sess.ExecuteCommand("touch -d '2 hours ago' $q/.pn-claim/verifyA/VERIFY")
    Check 'find -mmin +30 sees a two-hour-old batch as stale' {
        ([string]$sess.ExecuteCommand("find $q/.pn-claim/verifyA/VERIFY -maxdepth 0 -mmin +30").Output).Trim() -ne ''
    }
    Check 'TouchClaim refreshes it' { $t.TouchClaim('verifyA', 'VERIFY') }
    Check 'find -mmin +30 now sees it as fresh' {
        ([string]$sess.ExecuteCommand("find $q/.pn-claim/verifyA/VERIFY -maxdepth 0 -mmin +30").Output).Trim() -eq ''
    }

    # 4. A committer racing a reaper: every slot ends committed XOR released.
    $slotsA = [string[]]@($wonA)
    $commitJob = {
        param($ModulePath, $CfgPath, $Src, $Root, $Slots, $Gate, $Mode)
        Import-Module $ModulePath -Force
        $mm = Get-Module PnPipeline
        $tt = (& $mm { param($p, $s, $r) New-PnVerifyTransfer -ConfigPath $p -Source $s -ScratchRoot $r } $CfgPath $Src $Root).Transfer
        $tt.BeginSourceScan()
        [IO.File]::WriteAllText("$Gate.ready-$Mode", '')
        while (-not (Test-Path -LiteralPath "$Gate.go")) { Start-Sleep -Milliseconds 20 }
        if ($Mode -eq 'commit') { $null = $tt.CommitAlbums('verifyA', 'VERIFY', $Slots) }
        else { $null = $tt.ReapBatch('verifyA', 'VERIFY', 1, 100000, 5, $true) }
        $tt.EndSourceScan()
    }
    $gate2 = Join-Path $env:TEMP ('pn-claimgate-' + [guid]::NewGuid().ToString('N'))
    $k1 = Start-Job -ScriptBlock $commitJob -ArgumentList $modPath, (Resolve-Path $ConfigPath).Path, $Source, $ScratchRoot, $slotsA, $gate2, 'commit'
    $k2 = Start-Job -ScriptBlock $commitJob -ArgumentList $modPath, (Resolve-Path $ConfigPath).Path, $Source, $ScratchRoot, $slotsA, $gate2, 'reap'
    Wait-VerifyGate -Jobs @($k1, $k2) -Gate $gate2
    [IO.File]::WriteAllText("$gate2.go", '')
    $null = Receive-VerifyJob -Job $k1 -What 'committer'
    $null = Receive-VerifyJob -Job $k2 -What 'reaper'
    Remove-Item -Path "$gate2*" -Force -ErrorAction SilentlyContinue
    $bad = [string]$sess.ExecuteCommand(
        "cd $q; bad=0; for s in $($slotsA -join ' '); do n=`$(expr `"`${s#a}`" + 0); rel=A`$n/Album; " +
        "c=0; r=0; [ -d .pn-claim/verifyA/VERIFY/.committed/`$s ] && c=1; [ -f `$rel/01.mp3 ] && r=1; " +
        "[ `$((c+r)) -eq 1 ] || bad=`$((bad+1)); done; echo BAD=`$bad").Output
    # A race over zero slots passes trivially: claimer B winning all of them is possible.
    Check "every slot of the commit/reap race ($($slotsA.Count) slots) ended committed XOR released" { $slotsA.Count -gt 0 -and $bad -match 'BAD=0' }
}
finally {
    try { [void]$sess.ExecuteCommand("rm -rf -- $q; echo PN_OK") } catch { }
    $sess.Dispose()
    # TouchClaim above keeps its own session open for the next touch, as the watcher's does.
    try { $t.EndTouch() } catch { }
}

Write-Host ''
if ($fails -gt 0) { Write-Host "$fails check(s) FAILED" -ForegroundColor Red; exit 1 }
Write-Host 'all claim checks passed' -ForegroundColor Green
