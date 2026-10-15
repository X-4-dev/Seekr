<#
    The claim operations over the local filesystem: the twin of ClaimsRemote.ps1, with the
    same result shapes, so every phase test that runs on the Local seam exercises the claim
    path production takes (the rule at Transfer.ps1's Local RemoveRemoteAlbums). Outside the
    tests only the verify-*.ps1 harness scripts build a Local transfer.

    A WINDOWS RENAME IS NOT AN EXCLUSIVE CLAIM. MoveFile opens the source and renames through
    that handle, so when two processes open the same directory before either renames, the
    second rename follows the directory to wherever the first put it and BOTH succeed.
    Measured 2026-09-13, Windows PowerShell 5.1, two processes moving the same 300
    directories: 155, 189 and 185 were "won" by both. POSIX rename(2) resolves the path at
    the instant of the rename, which is what the shell commands in Claims.ps1 rely on.

    So every operation here that MUTATES claim state runs under one machine-wide mutex per
    completed root (Enter-PnLocalClaimLock). That is what makes the Local seam exactly-once;
    the renames alone do not. Reads (SlotStates, ListClaims) take no lock, as on the shell.

    [IO.Directory]::Move also refuses an existing target, where POSIX rename replaces an
    EMPTY directory -- see Invoke-PnLocalReleaseSlot.

    PowerShell variable names are CASE-INSENSITIVE. $C, $K, $B, $P and $F below name batch,
    .committed, pipeline, claim-root and failed directories; never introduce a $c, $k, $b, $p
    or $f beside one of them in the same function -- it is the SAME variable. A per-slot $k
    once overwrote $K, so every commit after the first went INSIDE the first tombstone.
#>

function Get-PnLocalClaimLockName {
    # One name per completed root, case-folded because Windows paths are. Hashed because a
    # mutex name may not contain '\'. Global\ so a scheduled-task watcher in another session
    # on the same box shares it.
    param([Parameter(Mandatory)][string]$Root)
    $full = [IO.Path]::GetFullPath($Root).TrimEnd('\', '/').ToLowerInvariant()
    $sha = [Security.Cryptography.SHA256]::Create()
    try { $hash = $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($full)) }
    finally { $sha.Dispose() }
    return ('Global\PnLocalClaims-' + (-join @($hash[0..15] | ForEach-Object { $_.ToString('x2') })))
}

function Enter-PnLocalClaimLock {
    # Returns the HELD mutex; hand it to Exit-PnLocalClaimLock in a finally.
    param([Parameter(Mandatory)][string]$Root)
    $mutex = New-Object System.Threading.Mutex($false, (Get-PnLocalClaimLockName -Root $Root))
    $held = $false
    try { $held = $mutex.WaitOne([TimeSpan]::FromMinutes(10)) }
    catch {
        # A holder that died mid-operation leaves the mutex ABANDONED, and this caller now owns
        # it. Classified with -is rather than a typed catch, which is unreliable in this
        # environment (see Start-PnPipeline's AbandonedMutexException handler).
        $e = $_.Exception
        while ($e -is [System.Management.Automation.MethodInvocationException] -and $e.InnerException) { $e = $e.InnerException }
        if ($e -is [System.Threading.AbandonedMutexException]) { $held = $true }
        else { $mutex.Dispose(); throw }
    }
    if (-not $held) {
        $mutex.Dispose()
        throw "Timed out after 10 minutes waiting for the Local claim lock on '$Root'."
    }
    return $mutex
}

function Exit-PnLocalClaimLock {
    param([Parameter(Mandatory)][System.Threading.Mutex]$Lock)
    try { $Lock.ReleaseMutex() } finally { $Lock.Dispose() }
}

function Get-PnLocalMtime {
    param([Parameter(Mandatory)][string]$Path)
    $utc = [DateTime]::SpecifyKind([IO.Directory]::GetLastWriteTimeUtc($Path), [DateTimeKind]::Utc)
    return [long]([DateTimeOffset]::new($utc).ToUnixTimeSeconds())
}

function Get-PnLocalNow {
    return [long]([DateTimeOffset]::UtcNow.ToUnixTimeSeconds())
}

function Get-PnLocalSlotNames {
    param([Parameter(Mandatory)][string]$Dir)
    if (-not [IO.Directory]::Exists($Dir)) { return @() }
    return @([IO.Directory]::GetDirectories($Dir) | ForEach-Object { [IO.Path]::GetFileName($_) } |
             Where-Object { $_ -cmatch '^a\d+$' } | Sort-Object)
}

function Test-PnLocalOwner {
    param([Parameter(Mandatory)][string]$PipelineDir, [Parameter(Mandatory)][string]$Token, [switch]$Create)
    if ($Create -and -not [IO.Directory]::Exists($PipelineDir)) { [void][IO.Directory]::CreateDirectory($PipelineDir) }
    $mine = ".owner-$Token"
    $markers = @()
    if ([IO.Directory]::Exists($PipelineDir)) {
        $markers = @([IO.Directory]::GetDirectories($PipelineDir, '.owner-*') | ForEach-Object { [IO.Path]::GetFileName($_) })
    }
    if ($Create -and $markers.Count -eq 0) {
        [void][IO.Directory]::CreateDirectory([IO.Path]::Combine($PipelineDir, $mine))
        $markers = @($mine)
    }
    $foreign = @($markers | Where-Object { $_ -cne $mine })
    return [PSCustomObject]@{ Mine = ($markers -ccontains $mine); Foreign = [string]($foreign | Select-Object -First 1); Any = ($markers.Count -gt 0) }
}

function Clear-PnLocalContent {
    # Deletes everything INSIDE a directory; answers whether it is now empty.
    param([Parameter(Mandatory)][string]$Dir)
    foreach ($e in @(Get-ChildItem -LiteralPath $Dir -Force -ErrorAction SilentlyContinue)) {
        Remove-Item -LiteralPath $e.FullName -Recurse -Force -ErrorAction SilentlyContinue   # safety-allow: local seam: claim bookkeeping on the stack side
    }
    return (@(Get-ChildItem -LiteralPath $Dir -Force -ErrorAction SilentlyContinue).Count -eq 0)
}

function Get-PnLocalBytes {
    param([Parameter(Mandatory)][string]$Dir)
    if (-not [IO.Directory]::Exists($Dir)) { return [long]0 }
    return [long](@(Get-ChildItem -LiteralPath $Dir -File -Recurse -Force -ErrorAction SilentlyContinue) |
                  Measure-Object -Property Length -Sum).Sum
}

function Invoke-PnLocalReleaseSlot {
    # Called only from functions that already hold the claim lock.
    param(
        [Parameter(Mandatory)][string]$Root, [Parameter(Mandatory)][string]$SlotDir,
        [Parameter(Mandatory)][string]$Tag, [Parameter(Mandatory)][int]$Cap, [Parameter(Mandatory)][string]$Key
    )
    $sn = [IO.Path]::GetFileName($SlotDir)
    $relFile = "$SlotDir.rel"
    $rel = ''
    # GUARDED: an unreadable .rel is read as empty, and the directory test below then answers
    # GONE if the slot is gone, or sends it to .pn-failed rather than guessing a path.
    if ([IO.File]::Exists($relFile)) { try { $rel = ([IO.File]::ReadAllText($relFile)).Trim() } catch { $rel = '' } }
    if ($rel -and (("/$rel/") -like '*/../*' -or $rel.StartsWith('/'))) { $rel = '' }

    if (-not [IO.Directory]::Exists($SlotDir)) { return [PSCustomObject]@{ Verdict = 'GONE'; Key = $Key; Extra = '' } }

    if (-not $rel) {
        $today = (Get-Date).ToString('yyyy-MM-dd')
        $fd = [IO.Path]::Combine($Root, '.pn-failed', $today)
        [void][IO.Directory]::CreateDirectory($fd)
        $f = [IO.Path]::Combine($fd, "$Tag+$sn")
        try {
            [IO.Directory]::Move($SlotDir, $f)
            if ([IO.File]::Exists($relFile)) { Move-Item -LiteralPath $relFile -Destination "$f.rel" -Force -ErrorAction SilentlyContinue }   # safety-allow: local seam: claim bookkeeping on the stack side
            return [PSCustomObject]@{ Verdict = 'NOREL'; Key = $Key; Extra = "$today/$Tag+$sn" }
        }
        catch {
            if ([IO.Directory]::Exists($SlotDir)) { return [PSCustomObject]@{ Verdict = 'STUCK'; Key = $Key; Extra = '' } }
            return [PSCustomObject]@{ Verdict = 'GONE'; Key = $Key; Extra = '' }
        }
    }

    $target = [IO.Path]::Combine($Root, ($rel -replace '/', '\'))
    [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($target))
    for ($n = 1; $n -le [math]::Max($Cap, 1); $n++) {
        $cand = $target; $sfx = ''
        if ($n -gt 1) { $cand = "$target ($n)"; $sfx = " ($n)" }
        # POSIX rename replaces an EMPTY directory; Directory.Move refuses. Deleting it
        # non-recursively first makes the seams agree, and cannot delete an album: the OS
        # refuses a directory that gained anything in between.
        if ([IO.Directory]::Exists($cand) -and @([IO.Directory]::GetFileSystemEntries($cand)).Count -eq 0) {
            try { [IO.Directory]::Delete($cand, $false) } catch { }   # safety-allow: local seam: claim bookkeeping on the stack side
        }
        try {
            [IO.Directory]::Move($SlotDir, $cand)
            Remove-Item -LiteralPath $relFile -Force -ErrorAction SilentlyContinue   # safety-allow: local seam: claim bookkeeping on the stack side
            return [PSCustomObject]@{ Verdict = 'RELEASED'; Key = $Key; Extra = $sfx }
        }
        catch { }
        if (-not [IO.Directory]::Exists($SlotDir)) { return [PSCustomObject]@{ Verdict = 'GONE'; Key = $Key; Extra = '' } }
    }
    return [PSCustomObject]@{ Verdict = 'STUCK'; Key = $Key; Extra = '' }
}

function Invoke-PnLocalClaim {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Root, [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][string]$Token, [Parameter(Mandatory)][string]$BatchId,
        [Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Items
    )
    $lock = Enter-PnLocalClaimLock -Root $Root
    try {
        $res = New-PnClaimResult
        $unknown = { foreach ($i in @($Items)) { $res.Verdicts[[string]$i.Slot] = 'UNKNOWN' } }
        if (-not [IO.Directory]::Exists($Root)) { $res.Status = 'no-root'; & $unknown; return $res }

        $P = [IO.Path]::Combine($Root, '.pn-claim')
        $B = [IO.Path]::Combine($P, $Name)
        $C = [IO.Path]::Combine($B, $BatchId)
        [void][IO.Directory]::CreateDirectory($P)
        $o = Test-PnLocalOwner -PipelineDir $B -Token $Token -Create
        if (-not $o.Mine -or $o.Foreign) { $res.Status = 'owner'; $res.Detail = $o.Foreign; & $unknown; return $res }

        [void][IO.Directory]::CreateDirectory([IO.Path]::Combine($C, '.committed'))
        [IO.Directory]::SetLastWriteTimeUtc($C, [DateTime]::UtcNow)
        $audio = Get-PnAudioExtension
        $rootVol = [IO.Path]::GetPathRoot($Root)

        foreach ($i in @($Items)) {
            $slot = [string]$i.Slot
            $rel  = [string]$i.RelPath
            if (-not (Test-PnSafeRelPath -RelPath $rel)) { $res.Verdicts[$slot] = 'FAILED'; continue }
            $s = [IO.Path]::Combine($Root, ($rel -replace '/', '\'))
            $d = [IO.Path]::Combine($C, $slot)
            if (-not [IO.Directory]::Exists($s)) { $res.Verdicts[$slot] = 'LOST'; continue }
            if ([IO.Directory]::Exists($d) -or [IO.File]::Exists($d) -or [IO.File]::Exists("$d.rel")) { $res.Verdicts[$slot] = 'FAILED'; continue }
            if ([IO.Path]::GetPathRoot($s) -ne $rootVol) { $res.Verdicts[$slot] = 'XDEV'; continue }

            $nested = $false
            try {
                foreach ($sub in @([IO.Directory]::GetDirectories($s, '*', [IO.SearchOption]::AllDirectories))) {
                    foreach ($file in @([IO.Directory]::GetFiles($sub))) {
                        if ($audio -contains ([IO.Path]::GetExtension($file).ToLowerInvariant())) { $nested = $true; break }
                    }
                    if ($nested) { break }
                }
            }
            catch {
                # The album can leave between the Exists test above and this walk (something
                # other than a claimer -- the lock serializes those), and GetDirectories then
                # throws. Unguarded, that abandoned every album after this one. Classified by
                # re-testing the path rather than by exception type, which is unreliable here.
                if ([IO.Directory]::Exists($s)) { $res.Verdicts[$slot] = 'FAILED' } else { $res.Verdicts[$slot] = 'LOST' }
                continue
            }
            if ($nested) { $res.Verdicts[$slot] = 'NESTED'; continue }

            [IO.File]::WriteAllText("$d.rel", (ConvertTo-PnPosixRelPath -RelPath $rel), (New-Object System.Text.UTF8Encoding($false)))
            try {
                [IO.Directory]::Move($s, $d)
                $res.Verdicts[$slot] = 'WON'
            }
            catch {
                Remove-Item -LiteralPath "$d.rel" -Force -ErrorAction SilentlyContinue   # safety-allow: local seam: claim bookkeeping on the stack side
                if ([IO.Directory]::Exists($s)) { $res.Verdicts[$slot] = 'FAILED' } else { $res.Verdicts[$slot] = 'LOST' }
            }
        }
        return $res
    }
    finally { Exit-PnLocalClaimLock -Lock $lock }
}

function Invoke-PnLocalSlotState {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Root, [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][string]$BatchId, [Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Items
    )
    $C = [IO.Path]::Combine($Root, '.pn-claim', $Name, $BatchId)
    $out = @{}
    foreach ($i in @($Items)) {
        $slot = [string]$i.Slot
        if ([IO.Directory]::Exists([IO.Path]::Combine($C, $slot))) { $out[$slot] = 'SLOT' }
        elseif ([IO.Directory]::Exists([IO.Path]::Combine($C, '.committed', $slot))) { $out[$slot] = 'TOMB' }
        elseif ([IO.Directory]::Exists([IO.Path]::Combine($Root, ([string]$i.RelPath -replace '/', '\')))) { $out[$slot] = 'ORIGIN' }
        else { $out[$slot] = 'NONE' }
    }
    return $out
}

function Invoke-PnLocalCommit {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Root, [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][string]$BatchId, [Parameter(Mandatory)][AllowEmptyCollection()][string[]]$Slots
    )
    $lock = Enter-PnLocalClaimLock -Root $Root
    try {
        $res = New-PnClaimResult
        if (-not [IO.Directory]::Exists($Root)) {
            $res.Status = 'no-root'
            foreach ($s in @($Slots)) { $res.Verdicts[$s] = 'UNKNOWN' }
            return $res
        }
        $C = [IO.Path]::Combine($Root, '.pn-claim', $Name, $BatchId)
        $K = [IO.Path]::Combine($C, '.committed')
        [void][IO.Directory]::CreateDirectory($K)
        try { [IO.Directory]::SetLastWriteTimeUtc($C, [DateTime]::UtcNow) } catch { }
        foreach ($slot in @($Slots)) {
            $s = [IO.Path]::Combine($C, $slot)
            # $tomb, NEVER $k: it would be $K (see the file header).
            $tomb = [IO.Path]::Combine($K, $slot)
            $moved = $false
            $why   = ''
            try { [IO.Directory]::Move($s, $tomb); $moved = $true } catch { $moved = $false; $why = $_.Exception.Message }
            if ($moved) {
                Remove-Item -LiteralPath "$s.rel" -Force -ErrorAction SilentlyContinue   # safety-allow: local seam: claim bookkeeping on the stack side
                if (Clear-PnLocalContent -Dir $tomb) { $res.Verdicts[$slot] = 'COMMITTED' } else { $res.Verdicts[$slot] = 'COMMITTED_LEFT' }
            }
            elseif ([IO.Directory]::Exists($tomb)) { $res.Verdicts[$slot] = 'ALREADY' }
            elseif ([IO.Directory]::Exists($s)) {
                $res.Verdicts[$slot] = 'FAILED'
                # WHY, not just the verdict. On the first real fleet gather (handoff §14s)
                # one album of 45 answered FAILED and nothing anywhere recorded a cause, so
                # a transient Windows handle was indistinguishable from a logic error until
                # the move was retried by hand a minute later and succeeded: an open READ
                # handle on one track is enough to make Directory.Move of its slot throw
                # "Access to the path ... is denied". That is §2b's shape -- diagnose by
                # count, never by cause -- one layer down.
                #
                # First reason wins: a chunk of fifteen slots failing for one cause should
                # say it once, and the slot is named so it can be looked at.
                if ($why -and -not $res.Detail) { $res.Detail = "${slot}: $why" }
            }
            else { $res.Verdicts[$slot] = 'CEDED' }
        }
        return $res
    }
    finally { Exit-PnLocalClaimLock -Lock $lock }
}

function Invoke-PnLocalRelease {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Root, [Parameter(Mandatory)][string]$Name, [Parameter(Mandatory)][string]$BatchId,
        [Parameter(Mandatory)][AllowEmptyCollection()][string[]]$Slots, [Parameter(Mandatory)][int]$Cap
    )
    $lock = Enter-PnLocalClaimLock -Root $Root
    try {
        $res = New-PnClaimResult
        $C = [IO.Path]::Combine($Root, '.pn-claim', $Name, $BatchId)
        foreach ($slot in @($Slots)) {
            $res.Verdicts[$slot] = Invoke-PnLocalReleaseSlot -Root $Root -SlotDir ([IO.Path]::Combine($C, $slot)) -Tag "$Name+$BatchId" -Cap $Cap -Key $slot
        }
        if ([IO.Directory]::Exists($C)) { try { [IO.Directory]::SetLastWriteTimeUtc($C, [DateTime]::UtcNow) } catch { } }
        return $res
    }
    finally { Exit-PnLocalClaimLock -Lock $lock }
}

function Invoke-PnLocalFail {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Root, [Parameter(Mandatory)][string]$Name, [Parameter(Mandatory)][string]$BatchId,
        [Parameter(Mandatory)][AllowEmptyCollection()][string[]]$Slots
    )
    $lock = Enter-PnLocalClaimLock -Root $Root
    try {
        $res = New-PnClaimResult
        $C = [IO.Path]::Combine($Root, '.pn-claim', $Name, $BatchId)
        $today = (Get-Date).ToString('yyyy-MM-dd')
        $fd = [IO.Path]::Combine($Root, '.pn-failed', $today)
        [void][IO.Directory]::CreateDirectory($fd)
        foreach ($slot in @($Slots)) {
            $s = [IO.Path]::Combine($C, $slot)
            $dest = [IO.Path]::Combine($fd, "$Name+$BatchId+$slot")
            try {
                [IO.Directory]::Move($s, $dest)
                Move-Item -LiteralPath "$s.rel" -Destination "$dest.rel" -Force -ErrorAction SilentlyContinue   # safety-allow: local seam: claim bookkeeping on the stack side
                $res.Verdicts[$slot] = [PSCustomObject]@{ Verdict = 'MOVED'; Extra = "$today/$Name+$BatchId+$slot" }
            }
            catch {
                $v = 'GONE'
                if ([IO.Directory]::Exists($s)) { $v = 'FAILED' }
                $res.Verdicts[$slot] = [PSCustomObject]@{ Verdict = $v; Extra = '' }
            }
        }
        return $res
    }
    finally { Exit-PnLocalClaimLock -Lock $lock }
}

function Invoke-PnLocalListClaims {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Root)
    if (-not [IO.Directory]::Exists($Root)) {
        return [PSCustomObject]@{ Status = 'no-root'; Now = [long]0; Batches = @(); Owners = @(); Failed = @() }
    }
    $batches = New-Object System.Collections.ArrayList
    $owners  = New-Object System.Collections.ArrayList
    $failed  = New-Object System.Collections.ArrayList
    $P = [IO.Path]::Combine($Root, '.pn-claim')
    if ([IO.Directory]::Exists($P)) {
        foreach ($pipelineDir in @([IO.Directory]::GetDirectories($P))) {
            $pn = [IO.Path]::GetFileName($pipelineDir)
            if ($pn.StartsWith('.')) { continue }
            $nb = 0
            foreach ($batchDir in @([IO.Directory]::GetDirectories($pipelineDir))) {
                $bn = [IO.Path]::GetFileName($batchDir)
                if ($bn.StartsWith('.')) { continue }
                $nb++
                $committedDir = [IO.Path]::Combine($batchDir, '.committed')
                $hasContent = $false
                if ([IO.Directory]::Exists($committedDir)) {
                    foreach ($tomb in @([IO.Directory]::GetDirectories($committedDir))) {
                        if (@([IO.Directory]::GetFileSystemEntries($tomb)).Count -gt 0) { $hasContent = $true; break }
                    }
                }
                [void]$batches.Add([PSCustomObject]@{
                    Pipeline = $pn; Batch = $bn; Slots = @(Get-PnLocalSlotNames -Dir $batchDir).Count
                    Committed = $hasContent; Mtime = (Get-PnLocalMtime -Path $batchDir) })
            }
            [void]$owners.Add([PSCustomObject]@{ Pipeline = $pn; Batches = $nb; Mtime = (Get-PnLocalMtime -Path $pipelineDir) })
        }
    }
    $F = [IO.Path]::Combine($Root, '.pn-failed')
    if ([IO.Directory]::Exists($F)) {
        foreach ($dayDir in @([IO.Directory]::GetDirectories($F))) {
            [void]$failed.Add([PSCustomObject]@{ Date = [IO.Path]::GetFileName($dayDir); Count = @([IO.Directory]::GetDirectories($dayDir)).Count })
        }
    }
    return [PSCustomObject]@{ Status = 'ok'; Now = (Get-PnLocalNow); Batches = @($batches); Owners = @($owners); Failed = @($failed) }
}

function Invoke-PnLocalReap {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Root, [Parameter(Mandatory)][string]$Other, [Parameter(Mandatory)][string]$BatchId,
        [int]$Minutes, [int]$ExpireMinutes, [int]$Cap, [switch]$Force
    )
    $lock = Enter-PnLocalClaimLock -Root $Root
    try {
        $out = [PSCustomObject]@{ Status = 'ok'; Released = @(); FreedBytes = [long]0; Expired = $false }
        if (-not [IO.Directory]::Exists($Root)) { $out.Status = 'no-root'; return $out }
        $C = [IO.Path]::Combine($Root, '.pn-claim', $Other, $BatchId)
        if (-not [IO.Directory]::Exists($C)) { $out.Status = 'gone'; return $out }
        # Re-checked UNDER the lock, so a touch that landed after the listing wins.
        if (-not $Force -and ((Get-PnLocalNow) - (Get-PnLocalMtime -Path $C)) -lt ($Minutes * 60)) { $out.Status = 'fresh'; return $out }

        $released = New-Object System.Collections.ArrayList
        foreach ($sn in @(Get-PnLocalSlotNames -Dir $C)) {
            [void]$released.Add((Invoke-PnLocalReleaseSlot -Root $Root -SlotDir ([IO.Path]::Combine($C, $sn)) -Tag "$Other+$BatchId" -Cap $Cap -Key $sn))
        }
        $out.Released = @($released)
        $K = [IO.Path]::Combine($C, '.committed')
        if ([IO.Directory]::Exists($K)) {
            $out.FreedBytes = Get-PnLocalBytes -Dir $K
            foreach ($tomb in @([IO.Directory]::GetDirectories($K))) { $null = Clear-PnLocalContent -Dir $tomb }
        }
        $idle = (Get-PnLocalNow) - (Get-PnLocalMtime -Path $C)
        $contentLeft = $false
        if ([IO.Directory]::Exists($K)) {
            foreach ($tomb in @([IO.Directory]::GetDirectories($K))) {
                if (@([IO.Directory]::GetFileSystemEntries($tomb)).Count -gt 0) { $contentLeft = $true }
            }
        }
        if ($idle -ge ($ExpireMinutes * 60) -and @(Get-PnLocalSlotNames -Dir $C).Count -eq 0 -and -not $contentLeft) {
            if ([IO.Directory]::Exists($K)) {
                foreach ($tomb in @([IO.Directory]::GetDirectories($K))) { try { [IO.Directory]::Delete($tomb, $false) } catch { } }   # safety-allow: local seam: claim bookkeeping on the stack side
                try { [IO.Directory]::Delete($K, $false) } catch { }   # safety-allow: local seam: claim bookkeeping on the stack side
            }
            try { [IO.Directory]::Delete($C, $false); $out.Expired = $true } catch { }   # safety-allow: local seam: claim bookkeeping on the stack side
        }
        return $out
    }
    finally { Exit-PnLocalClaimLock -Lock $lock }
}

function Invoke-PnLocalReconcile {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Root, [Parameter(Mandatory)][string]$Name, [Parameter(Mandatory)][string]$Token, [int]$Cap)
    $lock = Enter-PnLocalClaimLock -Root $Root
    try {
        $out = [PSCustomObject]@{ Status = 'ok'; Detail = ''; Batches = @(); Released = @(); Left = @() }
        if (-not [IO.Directory]::Exists($Root)) { $out.Status = 'no-root'; return $out }
        $B = [IO.Path]::Combine($Root, '.pn-claim', $Name)
        if (-not [IO.Directory]::Exists($B)) { return $out }
        $o = Test-PnLocalOwner -PipelineDir $B -Token $Token
        if (-not $o.Mine -and $o.Any) { $out.Status = 'owner'; $out.Detail = $o.Foreign; return $out }

        $batches = New-Object System.Collections.ArrayList
        $released = New-Object System.Collections.ArrayList
        $left = New-Object System.Collections.ArrayList
        foreach ($batchDir in @([IO.Directory]::GetDirectories($B))) {
            $bn = [IO.Path]::GetFileName($batchDir)
            if ($bn.StartsWith('.')) { continue }
            [void]$batches.Add($bn)
            foreach ($sn in @(Get-PnLocalSlotNames -Dir $batchDir)) {
                [void]$released.Add((Invoke-PnLocalReleaseSlot -Root $Root -SlotDir ([IO.Path]::Combine($batchDir, $sn)) -Tag "$Name+$bn" -Cap $Cap -Key "$bn/$sn"))
            }
            $K = [IO.Path]::Combine($batchDir, '.committed')
            if ([IO.Directory]::Exists($K)) {
                foreach ($tomb in @([IO.Directory]::GetDirectories($K))) {
                    $null = Clear-PnLocalContent -Dir $tomb
                    try { [IO.Directory]::Delete($tomb, $false) } catch { [void]$left.Add("$bn/$([IO.Path]::GetFileName($tomb))") }   # safety-allow: local seam: claim bookkeeping on the stack side
                }
                try { [IO.Directory]::Delete($K, $false) } catch { }   # safety-allow: local seam: claim bookkeeping on the stack side
            }
            try { [IO.Directory]::Delete($batchDir, $false) } catch { }   # safety-allow: local seam: claim bookkeeping on the stack side
        }
        $out.Batches = @($batches); $out.Released = @($released); $out.Left = @($left)
        return $out
    }
    finally { Exit-PnLocalClaimLock -Lock $lock }
}

function Invoke-PnLocalExpireFailed {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Root, [Parameter(Mandatory)][int]$Days)
    $lock = Enter-PnLocalClaimLock -Root $Root
    try {
        $out = [PSCustomObject]@{ Status = 'ok'; Expired = @() }
        $F = [IO.Path]::Combine($Root, '.pn-failed')
        if (-not [IO.Directory]::Exists($F)) { return $out }
        $cut = (Get-Date).Date.AddDays(-$Days)
        $expired = New-Object System.Collections.ArrayList
        foreach ($dayDir in @([IO.Directory]::GetDirectories($F))) {
            $dn = [IO.Path]::GetFileName($dayDir)
            $date = [datetime]::MinValue
            if (-not [datetime]::TryParseExact($dn, 'yyyy-MM-dd', [Globalization.CultureInfo]::InvariantCulture,
                                                [Globalization.DateTimeStyles]::None, [ref]$date)) { continue }
            if ($date -ge $cut) { continue }
            $rels = @([IO.Directory]::GetFiles($dayDir, '*.rel') | ForEach-Object { ([IO.File]::ReadAllText($_)).Trim() })
            $row = [PSCustomObject]@{ Date = $dn; Count = @([IO.Directory]::GetDirectories($dayDir)).Count; Bytes = (Get-PnLocalBytes -Dir $dayDir); RelPaths = $rels }
            Remove-Item -LiteralPath $dayDir -Recurse -Force -ErrorAction SilentlyContinue   # safety-allow: local seam: claim bookkeeping on the stack side
            if (-not [IO.Directory]::Exists($dayDir)) { [void]$expired.Add($row) }
        }
        $out.Expired = @($expired)
        return $out
    }
    finally { Exit-PnLocalClaimLock -Lock $lock }
}

function Invoke-PnLocalExpireOwner {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Root, [Parameter(Mandatory)][string]$Other, [int]$Minutes, [switch]$Force)
    $lock = Enter-PnLocalClaimLock -Root $Root
    try {
        $B = [IO.Path]::Combine($Root, '.pn-claim', $Other)
        if (-not [IO.Directory]::Exists($B)) { return $false }
        $visible = @([IO.Directory]::GetFileSystemEntries($B) | Where-Object { -not ([IO.Path]::GetFileName($_)).StartsWith('.') })
        if ($visible.Count -gt 0) { return $false }
        if (-not $Force -and ((Get-PnLocalNow) - (Get-PnLocalMtime -Path $B)) -lt ($Minutes * 60)) { return $false }
        foreach ($o in @([IO.Directory]::GetDirectories($B, '.owner-*'))) { try { [IO.Directory]::Delete($o, $false) } catch { } }   # safety-allow: local seam: claim bookkeeping on the stack side
        try { [IO.Directory]::Delete($B, $false); return $true } catch { return $false }   # safety-allow: local seam: claim bookkeeping on the stack side
    }
    finally { Exit-PnLocalClaimLock -Lock $lock }
}

function Invoke-PnLocalTouch {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Root, [Parameter(Mandatory)][string]$Name, [Parameter(Mandatory)][string]$BatchId)
    # Locked, so a reap's staleness check and its renames see the touch either before or after.
    $lock = Enter-PnLocalClaimLock -Root $Root
    try {
        $C = [IO.Path]::Combine($Root, '.pn-claim', $Name, $BatchId)
        if (-not [IO.Directory]::Exists($C)) { return $false }
        try { [IO.Directory]::SetLastWriteTimeUtc($C, [DateTime]::UtcNow); return $true } catch { return $false }
    }
    finally { Exit-PnLocalClaimLock -Lock $lock }
}

function Invoke-PnLocalCleanup {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Root, [Parameter(Mandatory)][string]$Name, [Parameter(Mandatory)][string]$BatchId,
        [AllowEmptyCollection()][string[]]$Done = @(), [AllowEmptyCollection()][string[]]$Keep = @(), [int]$Cap = 20
    )
    $lock = Enter-PnLocalClaimLock -Root $Root
    try {
        $out = [PSCustomObject]@{ Status = 'ok'; Cleared = @(); Left = @(); Released = @(); Removed = $false }
        $C = [IO.Path]::Combine($Root, '.pn-claim', $Name, $BatchId)
        if (-not [IO.Directory]::Exists($C)) { return $out }
        $K = [IO.Path]::Combine($C, '.committed')
        $cleared = New-Object System.Collections.ArrayList
        $left = New-Object System.Collections.ArrayList
        foreach ($sn in @($Done)) {
            if ([string]::IsNullOrWhiteSpace($sn)) { continue }
            # $tomb, NEVER $k: it would be $K, and .committed would then never be removed.
            $tomb = [IO.Path]::Combine($K, $sn)
            if (-not [IO.Directory]::Exists($tomb)) { continue }
            $null = Clear-PnLocalContent -Dir $tomb
            try { [IO.Directory]::Delete($tomb, $false); [void]$cleared.Add($sn) } catch { [void]$left.Add($sn) }   # safety-allow: local seam: claim bookkeeping on the stack side
        }
        $released = New-Object System.Collections.ArrayList
        foreach ($sn in @(Get-PnLocalSlotNames -Dir $C)) {
            if (@($Keep) -contains $sn) { continue }
            [void]$released.Add((Invoke-PnLocalReleaseSlot -Root $Root -SlotDir ([IO.Path]::Combine($C, $sn)) -Tag "$Name+$BatchId" -Cap $Cap -Key $sn))
        }
        if ([IO.Directory]::Exists($K)) { try { [IO.Directory]::Delete($K, $false) } catch { } }   # safety-allow: local seam: claim bookkeeping on the stack side
        try { [IO.Directory]::Delete($C, $false); $out.Removed = $true } catch { }   # safety-allow: local seam: claim bookkeeping on the stack side
        $out.Cleared = @($cleared); $out.Left = @($left); $out.Released = @($released)
        return $out
    }
    finally { Exit-PnLocalClaimLock -Lock $lock }
}
