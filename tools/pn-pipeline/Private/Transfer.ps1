function Resolve-PnWinScpDll {
    <#
        The assembly location is not fixed: WinSCP installs per-machine under
        Program Files (x86) by default, but a 64-bit or per-user install puts it
        elsewhere. Hardcoding one path turns a wrong install location into an
        exception on the first real transfer, which is the worst time to find out.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    if (-not [string]::IsNullOrWhiteSpace([string]$Config['WinScpDllPath'])) {
        if (Test-Path -LiteralPath $Config.WinScpDllPath) { return $Config.WinScpDllPath }
        throw "WinScpDllPath is set to '$($Config.WinScpDllPath)' but no file is there."
    }

    $candidates = @(
        'C:\Program Files (x86)\WinSCP\WinSCPnet.dll',
        'C:\Program Files\WinSCP\WinSCPnet.dll',
        [System.IO.Path]::Combine($env:LOCALAPPDATA, 'Programs\WinSCP\WinSCPnet.dll')
    )
    foreach ($c in $candidates) {
        if (Test-Path -LiteralPath $c) { return $c }
    }

    throw ("WinSCPnet.dll not found. Looked in: {0}. Set WinScpDllPath in config.psd1." -f ($candidates -join '; '))
}

function Import-PnWinScpAssembly {
    <#
        Loads WinSCPnet.dll into the current process, once.

        Every place that names a WinSCP type must call this FIRST. `New-Object
        WinSCP.Session` resolves its type at the moment it runs, so loading the assembly
        as a side effect of a later argument -- which is what OpenSession used to do --
        is too late: the type is looked up before the argument is ever evaluated.

        That defect only showed itself in a fresh process. Interactive testing always ran
        `scan-hostkey` first, which loads the assembly and leaves it loaded for the
        lifetime of that session, so every subsequent call worked. A scheduled-task `run`
        starts clean and would have failed on its first tick with "Cannot find type
        [WinSCP.Session]".
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    if ('WinSCP.Session' -as [type]) { return }
    Add-Type -Path (Resolve-PnWinScpDll -Config $Config) -ErrorAction Stop
}

function New-PnSessionOptions {
    <#
        Applies the spec from Get-PnSessionSpec to a real WinSCP.SessionOptions. This is
        the only connection code that needs the assembly loaded, which is why the
        decisions live in Get-PnSessionSpec where they can be tested.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    Import-PnWinScpAssembly -Config $Config

    $spec = Get-PnSessionSpec -Config $Config

    # A saved session still carries its own stored credentials and host key.
    if ($spec.ContainsKey('SavedSession')) {
        return [WinSCP.SessionOptions]::Parse($spec.SavedSession)
    }

    $opts = New-Object WinSCP.SessionOptions
    foreach ($kv in $spec.GetEnumerator()) {
        if ($kv.Key -eq 'Protocol') {
            $opts.Protocol = [WinSCP.Protocol]::$($kv.Value)
        }
        else {
            $opts.$($kv.Key) = $kv.Value
        }
    }
    return $opts
}

function Get-PnHostKeyFingerprint {
    <#
        Reads the server's host key so the operator can pin it in config.psd1.
        Deliberately a separate, explicitly-invoked command: fetching a fingerprint over
        an unverified connection is only safe as a one-off on a trusted network, and
        must never happen silently as part of a normal run.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    # Before touching the assembly, so a config mistake is reported as a config mistake.
    # A saved session already carries its own trusted host key and ignores
    # SshHostKeyFingerprint entirely, so there is nothing here for this command to fill in.
    if (Test-PnUsesSavedSession -Config $Config) {
        throw ("This config connects through the WinSCP saved session '$($Config.DownloadSession)', " +
               "which carries its own trusted host key -- SshHostKeyFingerprint is ignored, and " +
               "scan-hostkey has nothing to pin. Remove DownloadSession and describe the connection " +
               "with SshHost/SshUser/SshKeyPath if you want an explicitly pinned fingerprint.")
    }

    Import-PnWinScpAssembly -Config $Config

    $probe = @{}
    foreach ($kv in $Config.GetEnumerator()) { $probe[$kv.Key] = $kv.Value }
    $probe['SshHostKeyFingerprint'] = $null
    $probe['AcceptAnySshHostKey']   = $true

    $opts    = New-PnSessionOptions -Config $probe
    $session = New-Object WinSCP.Session
    try   { return $session.ScanFingerprint($opts, 'SHA-256') }
    finally { $session.Dispose() }
}

function New-PnTransfer {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][ValidateSet('Local', 'WinScp')][string]$Kind
    )

    if ($Kind -eq 'Local') { return New-PnLocalTransfer -Config $Config }
    return New-PnWinScpTransfer -Config $Config
}

function Get-PnTransferItemKey {
    <#
        What identifies one item of transfer work, and one result of it.

        RelPath, unless the caller supplied a Key of its own. Ship is the caller that
        has to: two stacks delivering `Artist/Album` give it two albums with one
        RelPath, and every map keyed on the path then applies one transfer's verdict to
        both -- marking an album shipped that was never sent.

        Both transfer seams echo the key back on their results, so a caller can map a
        result to the album that produced it. A seam that predates this echoes only the
        path, which is exactly what a single-source batch needs.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][object]$Item)

    if ($Item.PSObject.Properties['Key'] -and -not [string]::IsNullOrWhiteSpace([string]$Item.Key)) {
        return [string]$Item.Key
    }
    return [string]$Item.RelPath
}

function ConvertTo-PnTransferSet {
    <#
        Accept either a transfer set or a single transfer, and always return a set.

        A bare transfer IS a one-source fleet: the single-host config produces exactly
        one source and names it 'default', so wrapping one under that name is not a
        compatibility shim, it is the same statement the config normaliser makes.

        Keeping this means every caller that hands a phase one transfer -- and there
        are many, inside this repo and out -- goes on working with no change, while the
        phases themselves only ever deal in sets.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][object]$InputObject)

    if ($InputObject.PSObject.Methods['SourceNames']) { return $InputObject }

    $set = [PSCustomObject]@{ Inner = $InputObject }
    $set | Add-Member -MemberType ScriptMethod -Name SourceNames -Value { return @('default') }
    $set | Add-Member -MemberType ScriptMethod -Name Built       -Value { return 1 }
    $set | Add-Member -MemberType ScriptMethod -Name Destination -Value { return $this.Inner }
    $set | Add-Member -MemberType ScriptMethod -Name Source -Value {
        param([string]$Name)
        # Any other name means a manifest built against a fleet config is being run
        # against a single connection. Saying so beats silently pulling every stack's
        # albums down one host.
        if ([string]::IsNullOrWhiteSpace($Name) -or $Name -eq 'default') { return $this.Inner }
        throw "No download source named '$Name': this run has a single transfer, known as 'default'."
    }
    $set | Add-Member -MemberType ScriptMethod -Name Dispose -Value { }
    return $set
}

function New-PnTransferSet {
    <#
        Every connection one batch needs: a transfer per source, plus one for the
        destination.

        Each is the EXISTING transfer object, built over a per-endpoint projection of
        the config (Get-PnEndpointConfig). That is the whole trick: `$this.Config.
        CompletedPath` inside a transfer already means "this endpoint's completed
        path" once the config it holds is the endpoint's. No method signature changes,
        so every fake transfer in the existing suite stays valid.

        LAZY on purpose. Building a WinSCP transfer runs Assert-PnConnectionConfig and,
        on first use, opens an SSH session; a batch with no work on stack2 must not
        open one to stack2, or an unreachable stack fails a batch it had nothing to do
        with. See the design's 10.3 -- a source that is down is skipped, not fatal.

        CLOSED TOGETHER. Dispose() ends every pinned scan session it opened. Callers
        bracket a whole batch in try/finally around this, not around each transfer.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][ValidateSet('Local', 'WinScp')][string]$Kind
    )

    # EAGERLY, even though the transfers themselves are lazy, and the two are not in
    # tension: this reads config and opens nothing.
    #
    # New-PnWinScpTransfer asserts its own endpoint at construction, and while the
    # pipeline built one transfer up front that ran at watcher startup -- a missing
    # fingerprint or a key path pointing nowhere was a startup error, by design. Once
    # every transfer became lazy that assertion moved inside Assemble, where
    # Get-PnBatchSelection catches a throwing source and reports it SKIPPED. A config
    # mistake would then present as an unreachable stack, for ever, on every tick.
    if ($Kind -eq 'WinScp') { Assert-PnConnectionConfig -Config $Config }

    $obj = [PSCustomObject]@{
        Config = $Config
        Kind   = $Kind
        Cache  = @{}
    }

    $obj | Add-Member -MemberType ScriptMethod -Name SourceNames -Value {
        # THE RESERVED RETRY SOURCE COMES FIRST, before the remote stacks. A batch fills
        # from the oldest quarantine forward, so a retry cannot be starved by a large
        # backlog on the stacks -- and it is subject to the same union-wide track and byte
        # budget as any other source, so it cannot monopolise a batch either.
        #
        # It is NOT in $Config.Sources and never appears in the Seekr registry. A
        # registry-driven config rewrites Config.Sources on every fleet change; a retry
        # source living there would be wiped by the next one.
        return @($script:PnRetrySource) +
               @(@($this.Config.Sources) | ForEach-Object { [string]$_.Name })
    }

    # How many transfers have actually been built. Only the laziness test reads it,
    # but that property is the difference between one dead stack costing a batch and
    # costing nothing.
    $obj | Add-Member -MemberType ScriptMethod -Name Built -Value {
        return $this.Cache.Count
    }

    $obj | Add-Member -MemberType ScriptMethod -Name Source -Value {
        param([string]$Name)
        $key = "source:$Name"
        if ($this.Cache.ContainsKey($key)) { return $this.Cache[$key] }

        # Local-backed whatever $this.Kind is: failed\ is on this box. Built from the
        # BASE config rather than through Get-PnEndpointConfig -- it has no endpoint, and
        # it reads FailedDir, StateDir and MaxQuarantineAttempts, all top-level.
        #
        # Answered even when SourceNames would not offer it, so a manifest naming 'retry'
        # still pulls after the residue that produced it has been cleared.
        if ($Name -eq $script:PnRetrySource) {
            $rt = New-PnRetryTransfer -Config $this.Config
            $this.Cache[$key] = $rt
            return $rt
        }

        $spec = @(@($this.Config.Sources) | Where-Object { [string]$_.Name -eq $Name })
        if ($spec.Count -eq 0) {
            # Naming it beats a null reference surfacing three frames into Pull. A
            # manifest can outlive the config that made it: an operator removing a
            # stack mid-batch lands exactly here.
            throw ("No download source named '$Name' in this config. Known sources: " +
                   ((@($this.SourceNames()) -join ', ')) + '.')
        }
        $t = New-PnTransfer -Config (Get-PnEndpointConfig -Config $this.Config -Endpoint $spec[0]) `
                            -Kind $this.Kind
        $this.Cache[$key] = $t
        return $t
    }

    $obj | Add-Member -MemberType ScriptMethod -Name Destination -Value {
        if ($this.Cache.ContainsKey('destination')) { return $this.Cache['destination'] }
        $t = New-PnTransfer -Config (Get-PnEndpointConfig -Config $this.Config -Endpoint $this.Config.Destination) `
                            -Kind $this.Kind
        $this.Cache['destination'] = $t
        return $t
    }

    $obj | Add-Member -MemberType ScriptMethod -Name Dispose -Value {
        foreach ($k in @($this.Cache.Keys)) {
            $t = $this.Cache[$k]
            # A transfer that never began a scan has nothing pinned; EndSourceScan is
            # a no-op on the Local seam and idempotent on the WinSCP one. Swallowed per
            # transfer so one wedged session cannot strand the others.
            try { if ($t.PSObject.Methods['EndSourceScan']) { $t.EndSourceScan() } } catch { }
            try { if ($t.PSObject.Methods['EndTouch']) { $t.EndTouch() } } catch { }
        }
        $this.Cache = @{}
    }

    return $obj
}

function Copy-PnDirectoryFile {
    # Copies the files (not subdirectories) of one directory into another.
    #
    # Deliberately NOT 'Copy-Item -Path <dir>\*': album directories are full of
    # characters PowerShell's globber treats as wildcards -- '[2019]', '[FLAC]' --
    # and a bracketed name silently matches nothing. Enumerating and copying each
    # file by LiteralPath is the only form that is safe for real album names.
    param(
        [Parameter(Mandatory)][string]$SourcePath,
        [Parameter(Mandatory)][string]$DestinationPath
    )

    if (-not (Test-Path -LiteralPath $DestinationPath)) {
        New-Item -ItemType Directory -Path $DestinationPath -Force | Out-Null
    }
    foreach ($f in @(Get-ChildItem -LiteralPath $SourcePath -File -ErrorAction SilentlyContinue)) {
        Copy-Item -LiteralPath $f.FullName `
            -Destination ([System.IO.Path]::Combine($DestinationPath, $f.Name)) -Force
    }
}

function New-PnLocalTransfer {
    param([Parameter(Mandatory)][hashtable]$Config)

    $obj = [PSCustomObject]@{ Config = $Config }

    $obj | Add-Member -MemberType ScriptMethod -Name ListAlbums -Value {
        $root = $this.Config.LocalCompletedRoot
        $out  = New-Object System.Collections.ArrayList
        foreach ($dir in (Get-PnAlbumDirectory -Root $root)) {
            $content = Get-PnAlbumContent -Path $dir
            [void]$out.Add([PSCustomObject]@{
                RelPath       = (Get-PnAlbumKey -Root $root -Path $dir)
                TrackCount    = @($content.AudioFiles).Count
                Bytes         = [long]$content.TotalBytes
                LastWriteTime = (Get-Item -LiteralPath $dir).LastWriteTime
            })
        }
        return @($out)
    }

    $obj | Add-Member -MemberType ScriptMethod -Name ListUnitNames -Value {
        $root = $this.Config.LocalCompletedRoot
        # A root that is NOT THERE is a fault, not an empty source. Returning @() for
        # it is the failure-converted-into-a-plausible-value shape the design's 10.3
        # forbids: across a fleet, a mistyped or unmounted source root would then
        # contribute nothing while every batch still looked healthy, and the fleet
        # would run at reduced capacity with no signal anywhere. Throwing lets
        # Get-PnBatchSelection report it as a SKIPPED source.
        #
        # A root that exists and is empty still lists as empty, which is the truth.
        if (-not (Test-Path -LiteralPath $root)) {
            throw "Source root '$root' does not exist."
        }
        # .pn-* is claim state, never a unit (claims spec I3).
        return @(Get-ChildItem -LiteralPath $root -Directory -Force -ErrorAction SilentlyContinue |
                 Where-Object { -not $_.Name.StartsWith('.pn-') } |
                 ForEach-Object { $_.Name })
    }

    $obj | Add-Member -MemberType ScriptMethod -Name ListUnitAlbums -Value {
        param([string]$Name)
        $root  = $this.Config.LocalCompletedRoot
        $entry = [System.IO.Path]::Combine($root, $Name)
        $out   = New-Object System.Collections.ArrayList

        # Get-PnAlbumDirectory never returns its own root, so a flat album -- audio
        # sitting directly in the top-level entry -- would otherwise vanish.
        $dirs = New-Object System.Collections.ArrayList
        if (@((Get-PnAlbumContent -Path $entry).AudioFiles).Count -gt 0) { [void]$dirs.Add($entry) }
        foreach ($d in (Get-PnAlbumDirectory -Root $entry)) { [void]$dirs.Add($d) }

        foreach ($dir in $dirs) {
            $content = Get-PnAlbumContent -Path $dir
            [void]$out.Add([PSCustomObject]@{
                RelPath       = (Get-PnAlbumKey -Root $root -Path $dir)
                TrackCount    = @($content.AudioFiles).Count
                Bytes         = [long]$content.TotalBytes
                LastWriteTime = (Get-Item -LiteralPath $dir).LastWriteTime
            })
        }
        return @($out)
    }

    $obj | Add-Member -MemberType ScriptMethod -Name PullAlbum -Value {
        param([string]$RelPath, [string]$LocalDir)
        $src = [System.IO.Path]::Combine($this.Config.LocalCompletedRoot, $RelPath)
        if (-not (Test-Path -LiteralPath $src)) { return $false }
        Copy-PnDirectoryFile -SourcePath $src -DestinationPath $LocalDir
        return (Test-PnCopyVerified -SourcePath $src -DestinationPath $LocalDir)
    }

    # Batch forms. The Local seam stays deliberately SEQUENTIAL: it is the seam the phase
    # tests run against, so keeping it simple means those tests still prove the phase
    # logic rather than the concurrency.
    $obj | Add-Member -MemberType ScriptMethod -Name PullAlbums -Value {
        param([object[]]$Items, [scriptblock]$OnItemDone, [scriptblock]$OnPoll)
        $out = New-Object System.Collections.ArrayList
        $n = 0; $total = @($Items).Count
        foreach ($i in @($Items)) {
            # Sequential seam: poll once per item, first call unguarded (same rule as the pool).
            if ($OnPoll) {
                if ($n -eq 0) { & $OnPoll } else { try { & $OnPoll } catch { } }
            }
            $ok = $false; $why = ''
            # A claimed album is read from its SLOT; RelPath still keys the result.
            $from = [string]$i.RelPath
            if ($i.PSObject.Properties['RemoteRelPath'] -and -not [string]::IsNullOrWhiteSpace([string]$i.RemoteRelPath)) {
                $from = [string]$i.RemoteRelPath
            }
            try { $ok = $this.PullAlbum($from, $i.LocalDir) }
            catch { $ok = $false; $why = "threw $($_.Exception.GetType().Name): $($_.Exception.Message)" }
            if (-not $ok -and -not $why) { $why = 'the local copy did not verify against its source' }
            [void]$out.Add([PSCustomObject]@{
                RelPath = $i.RelPath; Key = (Get-PnTransferItemKey -Item $i)
                Success = $ok; Reason = $why })
            $n++
            # First call unguarded, later ones guarded -- the same rule as Wait-PnOutput,
            # and for the same reason. This seam is what every phase test runs against, so
            # a progress callback that is structurally broken (a closure that cannot see a
            # module-private function, say) must fail HERE, loudly, in the tests. Swallowing
            # it would let the tests pass over exactly the class of defect this seam exists
            # to catch. A transient fault on a later item still must not sink a transfer.
            if ($OnItemDone) {
                if ($n -eq 1) { & $OnItemDone $n $total $i $ok }
                else { try { & $OnItemDone $n $total $i $ok } catch { } }
            }
        }
        return @($out)
    }

    $obj | Add-Member -MemberType ScriptMethod -Name PushAlbums -Value {
        param([object[]]$Items, [scriptblock]$OnItemDone)
        $out = New-Object System.Collections.ArrayList
        $n = 0; $total = @($Items).Count
        foreach ($i in @($Items)) {
            $ok = $false; $why = ''; $where = ''
            try {
                $leaf = ''
                if ($i.PSObject.Properties['TempLeaf']) { $leaf = [string]$i.TempLeaf }
                $res   = $this.PushAlbum($i.LocalDir, $i.RelPath, $leaf)
                $ok    = [bool]$res.Success
                $why   = [string]$res.Reason
                $where = [string]$res.RemotePath
            }
            catch { $ok = $false; $why = "threw $($_.Exception.GetType().Name): $($_.Exception.Message)" }
            if (-not $ok -and -not $why) { $why = 'the destination copy did not verify against the local original' }
            [void]$out.Add([PSCustomObject]@{
                RelPath = $i.RelPath; Key = (Get-PnTransferItemKey -Item $i)
                Success = $ok; Reason = $why; RemotePath = $where })
            $n++
            # First call unguarded, later ones guarded -- the same rule as Wait-PnOutput,
            # and for the same reason. This seam is what every phase test runs against, so
            # a progress callback that is structurally broken (a closure that cannot see a
            # module-private function, say) must fail HERE, loudly, in the tests. Swallowing
            # it would let the tests pass over exactly the class of defect this seam exists
            # to catch. A transient fault on a later item still must not sink a transfer.
            if ($OnItemDone) {
                if ($n -eq 1) { & $OnItemDone $n $total $i $ok }
                else { try { & $OnItemDone $n $total $i $ok } catch { } }
            }
        }
        return @($out)
    }

    $obj | Add-Member -MemberType ScriptMethod -Name RemoveRemoteAlbum -Value {
        param([string]$RelPath)
        $src = [System.IO.Path]::Combine($this.Config.LocalCompletedRoot, $RelPath)
        if (-not (Test-Path -LiteralPath $src)) { return $true }
        Remove-Item -LiteralPath $src -Recurse -Force   # safety-allow: local seam: the source delete on the stack side
        return (-not (Test-Path -LiteralPath $src))
    }

    # There is nothing to batch locally -- no round trip to save -- but the seam has to
    # answer the same contract as the WinSCP one, or the phase tests would exercise a code
    # path production never takes. Same guard, so a bad key is refused on both seams.
    $obj | Add-Member -MemberType ScriptMethod -Name RemoveRemoteAlbums -Value {
        param([string[]]$RelPaths)
        $out = @{}
        foreach ($r in @($RelPaths)) {
            if ([string]::IsNullOrWhiteSpace($r)) { continue }
            if (-not (Test-PnSafeRelPath -RelPath $r)) { $out[$r] = $false; continue }
            $v = $false
            try { $v = $this.RemoveRemoteAlbum($r) } catch { if (Test-PnSafetyError -ErrorRecord $_) { throw }; $v = $false }
            $out[$r] = $v
        }
        return $out
    }

    # No sessions to pin locally; the sweep calls these on both transfer kinds.
    $obj | Add-Member -MemberType ScriptMethod -Name BeginSourceScan -Value { }
    $obj | Add-Member -MemberType ScriptMethod -Name EndSourceScan   -Value { }

    $obj | Add-Member -MemberType ScriptMethod -Name ListRemoteChildren -Value {
        param([string]$RelPath)
        $p = $this.Config.LocalCompletedRoot
        if (-not [string]::IsNullOrEmpty($RelPath)) { $p = [System.IO.Path]::Combine($p, $RelPath) }
        if (-not (Test-Path -LiteralPath $p)) { return @() }

        # -Force so hidden entries count. A directory holding nothing but a hidden .nfo is
        # not empty, and reporting it as empty would delete the file.
        return @(Get-ChildItem -LiteralPath $p -Force -ErrorAction SilentlyContinue |
                 ForEach-Object { [PSCustomObject]@{ Name = $_.Name; IsDirectory = $_.PSIsContainer } })
    }

    $obj | Add-Member -MemberType ScriptMethod -Name RemoveRemoteDirectory -Value {
        param([string]$RelPath)
        if ([string]::IsNullOrEmpty($RelPath)) { return $false }
        $p = [System.IO.Path]::Combine($this.Config.LocalCompletedRoot, $RelPath)
        if (-not (Test-Path -LiteralPath $p)) { return $true }

        # Directory.Delete with recursive:$false, NOT Remove-Item: the OS itself refuses a
        # non-empty directory, so a download that lands between the caller's emptiness
        # check and this line cannot be deleted by it. Remove-Item -Recurse would have no
        # such guarantee, and without -Recurse it prompts.
        try { [System.IO.Directory]::Delete($p, $false) } catch { return $false }   # safety-allow: local seam: empty source folder
        return (-not (Test-Path -LiteralPath $p))
    }

    $obj | Add-Member -MemberType ScriptMethod -Name PushAlbum -Value {
        param([string]$LocalDir, [string]$RelPath, [string]$TempLeaf = '')

        # The same destination rule as Get-PnPushWork, over the filesystem instead of a
        # session. The two are held together by the mirror test in
        # tests/AlbumPathCollision.Tests.ps1; the WinSCP half cannot share this code
        # because its work block runs in a runspace with no module loaded.
        # A ROOTED DESTINATION OR NOTHING.
        #
        # Path.Combine($null, 'Artist\Album') does not throw and does not return null -- it
        # returns 'Artist\Album', a RELATIVE path. So an unset or mistyped
        # LocalMusicDownloadRoot had Ship copy the batch into whatever directory the
        # process happened to be started from, VERIFY IT THERE, report success, and let
        # Housekeep delete the staging copies. The albums are not lost, but they are not
        # where anything will ever look for them again.
        #
        # Found 2026-09-12 by a mutation that broke Get-PnEndpointConfig's projection: it
        # left three albums sitting in tools\pn-pipeline\Artist\, committed by accident.
        # Nothing in the seam had noticed, because every step of it succeeded.
        $destRoot = [string]$this.Config.LocalMusicDownloadRoot
        if ([string]::IsNullOrWhiteSpace($destRoot) -or -not [System.IO.Path]::IsPathRooted($destRoot)) {
            return [PSCustomObject]@{
                Success = $false; RemotePath = ''
                Reason  = ("LocalMusicDownloadRoot is '$destRoot', which is not an absolute " +
                           "path. Refusing to push: the album would land relative to " +
                           "wherever this process was started and be reported as shipped.") }
        }
        $preferred = [System.IO.Path]::Combine($destRoot, $RelPath)
        $ownNames  = @(@(Get-ChildItem -LiteralPath $LocalDir -File -ErrorAction SilentlyContinue) |
                       ForEach-Object { $_.Name })
        $audio     = Get-PnAudioExtension
        $cap       = [int]$this.Config['MaxAlbumDisambiguation']
        if ($cap -lt 1) { $cap = 20 }

        # EXCLUSIVE DESTINATION (claims spec Part B), mirroring Get-PnPushWork. Directory.Move
        # refuses ANY existing target where POSIX rename replaces an empty one, so an empty
        # candidate is deleted non-recursively first -- which the OS refuses if anything
        # landed in it meanwhile (deviation 2).
        if (-not [string]::IsNullOrWhiteSpace($TempLeaf)) {
            $parent = [System.IO.Path]::GetDirectoryName($preferred)
            [void][System.IO.Directory]::CreateDirectory($parent)
            $temp  = [System.IO.Path]::Combine($parent, $TempLeaf)
            $cands = @(Get-PnDestinationCandidate -Preferred $preferred -Cap $cap)
            # OUR files by name AND size, mirroring Get-PnPushWork: two releases of one album
            # routinely share track names, and a name-only match wrote over the other release.
            $ownSizes = @{}
            foreach ($lf in @(Get-ChildItem -LiteralPath $LocalDir -File -ErrorAction SilentlyContinue)) {
                $ownSizes[$lf.Name.ToLowerInvariant()] = $lf.Length
            }
            $legacy = $false
            if (-not (Test-Path -LiteralPath $temp)) {
                foreach ($cand in $cands) {
                    if (-not (Test-Path -LiteralPath $cand)) { continue }
                    if (Test-PnFilesLanded -SourcePath $LocalDir -DestinationPath $cand) {
                        return [PSCustomObject]@{ Success = $true; RemotePath = $cand; Reason = '' }
                    }
                    $audioHere = @(@(Get-ChildItem -LiteralPath $cand -File -ErrorAction SilentlyContinue) |
                                   Where-Object { $audio -contains (Get-PnNameExtension -Name $_.Name) })
                    $foreignHere = @($audioHere | Where-Object {
                        $nm = $_.Name.ToLowerInvariant()
                        (-not $ownSizes.ContainsKey($nm)) -or ($ownSizes[$nm] -ne $_.Length) })
                    if ($audioHere.Count -gt 0 -and $foreignHere.Count -eq 0) {
                        $legacy = $true; break
                    }
                }
            }
            if (-not $legacy) {
                Copy-PnDirectoryFile -SourcePath $LocalDir -DestinationPath $temp
                if (-not (Test-PnFilesLanded -SourcePath $LocalDir -DestinationPath $temp)) {
                    return [PSCustomObject]@{ Success = $false; RemotePath = ''; Reason = "the files did not verify at '$temp'" }
                }
                foreach ($cand in $cands) {
                    if ([System.IO.Directory]::Exists($cand) -and @([System.IO.Directory]::GetFileSystemEntries($cand)).Count -eq 0) {
                        try { [System.IO.Directory]::Delete($cand, $false) } catch { }   # safety-allow: ship temporary on the destination
                    }
                    try { [System.IO.Directory]::Move($temp, $cand) }
                    catch {
                        # ONE COPY OF ONE RELEASE, mirroring Get-PnPushWork: a candidate that
                        # already holds our exact files is where this release landed.
                        $landedHere = Test-PnFilesLanded -SourcePath $LocalDir -DestinationPath $cand
                        if ($landedHere) {
                            Remove-Item -LiteralPath $temp -Recurse -Force -ErrorAction SilentlyContinue   # safety-allow: ship temporary on the destination
                            return [PSCustomObject]@{ Success = $true; RemotePath = $cand; Reason = '' }
                        }
                        if (Test-Path -LiteralPath $cand) { continue }
                        return [PSCustomObject]@{ Success = $false; RemotePath = ''; Reason = "renaming '$temp' to '$cand' failed: $($_.Exception.Message)" }
                    }
                    $ok = Test-PnFilesLanded -SourcePath $LocalDir -DestinationPath $cand
                    return [PSCustomObject]@{ Success = $ok; RemotePath = $cand; Reason = $(if ($ok) { '' } else { "the files did not verify at '$cand'" }) }
                }
                return [PSCustomObject]@{ Success = $false; RemotePath = ''
                    Reason = "all $cap candidate destinations under '$preferred' are held by other release(s); the copy waits in '$temp'" }
            }
        }

        $chosen = ''
        foreach ($cand in (Get-PnDestinationCandidate -Preferred $preferred -Cap $cap)) {
            if (-not (Test-Path -LiteralPath $cand)) { $chosen = $cand; break }
            $present = @(@(Get-ChildItem -LiteralPath $cand -File -ErrorAction SilentlyContinue) |
                         ForEach-Object { $_.Name })
            if (Test-PnDestinationFree -PresentNames $present -OwnNames $ownNames -AudioExtensions $audio) {
                $chosen = $cand; break
            }
        }
        if ($chosen -eq '') {
            return [PSCustomObject]@{
                Success = $false; RemotePath = ''
                Reason  = "all $cap candidate destinations under '$preferred' are held by other release(s)" }
        }

        Copy-PnDirectoryFile -SourcePath $LocalDir -DestinationPath $chosen
        # Only what we sent, not the whole directory -- see Get-PnPushWork.
        $ok = (Test-PnFilesLanded -SourcePath $LocalDir -DestinationPath $chosen)
        return [PSCustomObject]@{
            Success    = $ok
            RemotePath = $chosen
            Reason     = $(if ($ok) { '' } else { "the files did not verify at '$chosen'" })
        }
    }

    # --- claims: the filesystem twin of the WinSCP seam (ClaimsLocal.ps1) ---
    $obj | Add-Member -MemberType ScriptMethod -Name SupportsClaims -Value { return $true }
    $obj | Add-Member -MemberType ScriptMethod -Name ClaimAlbums -Value {
        param([string]$Name, [string]$Token, [string]$BatchId, [object[]]$Items)
        Invoke-PnLocalClaim -Root $this.Config.LocalCompletedRoot -Name $Name -Token $Token -BatchId $BatchId -Items @($Items)
    }
    $obj | Add-Member -MemberType ScriptMethod -Name SlotStates -Value {
        param([string]$Name, [string]$BatchId, [object[]]$Items)
        Invoke-PnLocalSlotState -Root $this.Config.LocalCompletedRoot -Name $Name -BatchId $BatchId -Items @($Items)
    }
    $obj | Add-Member -MemberType ScriptMethod -Name CommitAlbums -Value {
        param([string]$Name, [string]$BatchId, [string[]]$Slots)
        Invoke-PnLocalCommit -Root $this.Config.LocalCompletedRoot -Name $Name -BatchId $BatchId -Slots @($Slots)
    }
    $obj | Add-Member -MemberType ScriptMethod -Name ReleaseAlbums -Value {
        param([string]$Name, [string]$BatchId, [string[]]$Slots, [int]$Cap)
        Invoke-PnLocalRelease -Root $this.Config.LocalCompletedRoot -Name $Name -BatchId $BatchId -Slots @($Slots) -Cap $Cap
    }
    $obj | Add-Member -MemberType ScriptMethod -Name FailAlbums -Value {
        param([string]$Name, [string]$BatchId, [string[]]$Slots)
        Invoke-PnLocalFail -Root $this.Config.LocalCompletedRoot -Name $Name -BatchId $BatchId -Slots @($Slots)
    }
    $obj | Add-Member -MemberType ScriptMethod -Name ListClaims -Value {
        Invoke-PnLocalListClaims -Root $this.Config.LocalCompletedRoot
    }
    $obj | Add-Member -MemberType ScriptMethod -Name ReapBatch -Value {
        param([string]$Other, [string]$BatchId, [int]$Minutes, [int]$ExpireMinutes, [int]$Cap, [bool]$Force)
        Invoke-PnLocalReap -Root $this.Config.LocalCompletedRoot -Other $Other -BatchId $BatchId -Minutes $Minutes `
            -ExpireMinutes $ExpireMinutes -Cap $Cap -Force:$Force
    }
    $obj | Add-Member -MemberType ScriptMethod -Name ReconcileOwn -Value {
        param([string]$Name, [string]$Token, [int]$Cap)
        Invoke-PnLocalReconcile -Root $this.Config.LocalCompletedRoot -Name $Name -Token $Token -Cap $Cap
    }
    $obj | Add-Member -MemberType ScriptMethod -Name ExpireFailed -Value {
        param([int]$Days)
        Invoke-PnLocalExpireFailed -Root $this.Config.LocalCompletedRoot -Days $Days
    }
    $obj | Add-Member -MemberType ScriptMethod -Name ExpireOwner -Value {
        param([string]$Other, [int]$Minutes, [bool]$Force)
        Invoke-PnLocalExpireOwner -Root $this.Config.LocalCompletedRoot -Other $Other -Minutes $Minutes -Force:$Force
    }
    $obj | Add-Member -MemberType ScriptMethod -Name TouchClaim -Value {
        param([string]$Name, [string]$BatchId)
        Invoke-PnLocalTouch -Root $this.Config.LocalCompletedRoot -Name $Name -BatchId $BatchId
    }
    $obj | Add-Member -MemberType ScriptMethod -Name EndTouch -Value { }
    $obj | Add-Member -MemberType ScriptMethod -Name CleanClaimBatch -Value {
        param([string]$Name, [string]$BatchId, [string[]]$Done, [string[]]$Keep, [int]$Cap)
        Invoke-PnLocalCleanup -Root $this.Config.LocalCompletedRoot -Name $Name -BatchId $BatchId -Done @($Done) -Keep @($Keep) -Cap $Cap
    }

    # --- ship temporaries (claims spec Part B, 6.3), mirroring the WinSCP seam ---
    $obj | Add-Member -MemberType ScriptMethod -Name RemoveShipTemp -Value {
        param([string]$RelPath, [string]$TempLeaf)
        $preferred = [System.IO.Path]::Combine([string]$this.Config.LocalMusicDownloadRoot, $RelPath)
        $temp = [System.IO.Path]::Combine([System.IO.Path]::GetDirectoryName($preferred), $TempLeaf)
        if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp -Recurse -Force -ErrorAction SilentlyContinue }   # safety-allow: ship temporary on the destination
        return (-not (Test-Path -LiteralPath $temp))
    }

    $obj | Add-Member -MemberType ScriptMethod -Name SweepShipTemps -Value {
        param([string]$PipelineName, [string]$Token)
        # Name AND token, mirroring Get-PnShipSweepCommand.
        if ($Token -cnotmatch '^[0-9a-f]{8}') { throw "Token '$Token' is not a pipeline token." }
        $prefix = ".pn-ship+$PipelineName+$($Token.Substring(0, 8))+"
        $root = [string]$this.Config.LocalMusicDownloadRoot
        if ([string]::IsNullOrWhiteSpace($root) -or -not (Test-Path -LiteralPath $root)) { return 0 }
        $n = 0
        foreach ($d in @(Get-ChildItem -LiteralPath $root -Directory -Recurse -Force -Depth 5 -ErrorAction SilentlyContinue |
                         Where-Object { $_.Name.StartsWith($prefix, [StringComparison]::Ordinal) })) {
            Remove-Item -LiteralPath $d.FullName -Recurse -Force -ErrorAction SilentlyContinue   # safety-allow: ship temporary on the destination
            if (-not (Test-Path -LiteralPath $d.FullName)) { $n++ }
        }
        return $n
    }

    return $obj
}

function New-PnRetryTransfer {
    <#
        failed/ as a download source.

        WHY A SOURCE RATHER THAN A REQUEUE LIST. Every phase after Assemble already
        understands "an album that came from a named source": Source is stamped on the
        album, Get-PnStageRelPath scopes its staging directory, Pull picks a transfer per
        source group, Prune sweeps per source. Re-entering through that machinery makes a
        retried album an ORDINARY MANIFEST ENTRY, so Process, Collect, Ship and Housekeep
        need no special case at all -- a parallel requeue path would need every one of
        them to tolerate an album with no source.

        It also fixes the residue leak for free. Pull deletes from a source once a copy
        verifies, so a successfully retried album removes its own failed/ entry through
        the path that already exists, rather than leaving the copy behind the way
        `retry -Album` does.

        It answers the INVENTORY seam rather than the walk. Get-PnSourceSelection takes
        TryGetSourceInventory whenever it returns non-null, so the bounded walk is never
        reached here and does not have to describe failed/'s shape -- which is
        <batch>\<stageRel>\{input,output,verdict.json} and nothing like a completed root.

        Backed by the local filesystem WHATEVER KIND the transfer set was built with:
        failed/ is on this box, and a WinSCP session to it would be nonsense.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    # Index is the SCAN CACHE, and it is a performance requirement rather than a nicety.
    #
    # Resolving one album means enumerating failed/ -- a recursive directory walk that
    # reads every verdict, sizes every entry, and costs an MD5 plus an
    # Import-PowerShellDataFile per entry to read its counter. Pull resolves each album
    # TWICE, once to copy it and once to delete it, so an uncached seam is O(n^2) in the
    # size of failed/ -- measured 2.49s per enumeration at 200 entries, which is ~16.6
    # minutes of pure overhead for a 200-album retry batch, and worst on exactly the
    # large-residue first run this feature exists for.
    #
    # Held only for the duration of a scan, so the disk stays the source of truth across
    # phases: a watcher restarting mid-batch builds a fresh one. Safe across the delete
    # loop too, because deleting one entry cannot change another entry's path, and an
    # index row for something already gone still resolves to the right (absent) path.
    $obj = [PSCustomObject]@{ Config = $Config; Index = $null }

    $obj | Add-Member -MemberType ScriptMethod -Name ResolveEntry -Value {
        param([string]$RelPath)
        if ($null -ne $this.Index) {
            $k = ([string]$RelPath).ToLowerInvariant()
            if ($this.Index.ContainsKey($k)) { return $this.Index[$k] }
            return $null
        }
        return (Get-PnRetryEntryForRelPath -Config $this.Config -RelPath $RelPath)
    }

    $obj | Add-Member -MemberType ScriptMethod -Name TryGetSourceInventory -Value {
        $cand = @(Select-PnRetryCandidate -Config $this.Config)
        $albums = @($cand | ForEach-Object {
            [PSCustomObject]@{
                RelPath       = $_.RelPath
                TrackCount    = [int]$_.TrackCount
                Bytes         = [long]$_.Bytes
                # Drives Group-PnPackingUnit's OldestWrite and therefore the unit sort, so
                # a batch fills from the oldest quarantine forward.
                LastWriteTime = ([datetime]$_.QuarantinedUtc).ToLocalTime()
            }
        })
        return [PSCustomObject]@{
            Albums   = @($albums)
            Unparsed = 0
            # -1 means UNKNOWN, and it must not be a count. Get-PnBatchSelection reads a
            # positive Files against a zero listing as a SUSPECT source -- an ERROR line
            # every tick and an ntfy alert -- and a failed/ holding nothing but condemned
            # entries is exactly that shape while being neither suspect nor a machine
            # anybody should be sent to look at.
            Files    = -1
        }
    }

    # Deliberately EMPTY. Remove-PnEmptySourceDirectory walks every source's unit names
    # looking for husks; failed/'s hygiene belongs to Invoke-PnCondemnedSweep, which knows
    # what an entry is. Returning the batch-id directories here would have the prune
    # descend a tree it does not understand.
    $obj | Add-Member -MemberType ScriptMethod -Name ListUnitNames -Value { return @() }

    $obj | Add-Member -MemberType ScriptMethod -Name PullAlbum -Value {
        param([string]$RelPath, [string]$LocalDir)
        $e = $this.ResolveEntry($RelPath)
        if ($null -eq $e) { return $false }
        Copy-PnDirectoryFile -SourcePath $e.InputDir -DestinationPath $LocalDir
        return (Test-PnCopyVerified -SourcePath $e.InputDir -DestinationPath $LocalDir)
    }

    # Sequential, exactly like the Local seam: there is no round trip to save, and the
    # first callback is left unguarded so a structurally broken progress callback fails
    # loudly here rather than being swallowed.
    $obj | Add-Member -MemberType ScriptMethod -Name PullAlbums -Value {
        param([object[]]$Items, [scriptblock]$OnItemDone, [scriptblock]$OnPoll)
        # Its own scan, because Pull deliberately does NOT bracket PullAlbums in
        # Begin/EndSourceScan -- the WinSCP seam opens its own sessions there. $own is the
        # same idiom that seam uses: build the index only if nobody above us already did,
        # so a nested call cannot tear down its caller's.
        $own = ($null -eq $this.Index)
        if ($own) { $this.BeginSourceScan() }
        try {
            $out = New-Object System.Collections.ArrayList
            $n = 0; $total = @($Items).Count
            foreach ($i in @($Items)) {
                if ($OnPoll) {
                    if ($n -eq 0) { & $OnPoll } else { try { & $OnPoll } catch { } }
                }
                $ok = $false; $why = ''
                try { $ok = $this.PullAlbum($i.RelPath, $i.LocalDir) }
                catch { $ok = $false; $why = "threw $($_.Exception.GetType().Name): $($_.Exception.Message)" }
                if (-not $ok -and -not $why) { $why = 'the saved input half did not verify against the staging copy' }
                [void]$out.Add([PSCustomObject]@{
                    RelPath = $i.RelPath; Key = (Get-PnTransferItemKey -Item $i)
                    Success = $ok; Reason = $why })
                $n++
                if ($OnItemDone) {
                    if ($n -eq 1) { & $OnItemDone $n $total $i $ok }
                    else { try { & $OnItemDone $n $total $i $ok } catch { } }
                }
            }
            return @($out)
        }
        finally { if ($own) { $this.EndSourceScan() } }
    }

    $obj | Add-Member -MemberType ScriptMethod -Name RemoveRemoteAlbum -Value {
        param([string]$RelPath)
        # THIS IS THE RESIDUE FIX. Pull calls it on every album whose copy verified, so a
        # successfully retried album deletes its own failed/ entry through machinery that
        # already existed -- rather than leaving the copy behind for ever, which is what
        # `retry -Album` does because it copies instead of moving.
        $e = $this.ResolveEntry($RelPath)
        # ALREADY GONE IS SUCCESS. Reporting it as a failed delete would have Pull log
        # "could not delete it from the source" and raise an alert on every retry.
        if ($null -eq $e) { return $true }
        # A DUPLICATE (2.53.0): the copy Pull staged and verified holds every track, so the
        # failed\ entry is redundant. Kept = where Pull staged it under the retry source.
        $kept = Get-PnSourceStagePath -InputDir ([string]$this.Config.PnInputDir) -Source $script:PnRetrySource -RelPath $RelPath
        $del  = Remove-PnAlbumFiles -Config $this.Config -Reason 'Duplicate' -Path $e.Path -ComparePath $e.InputDir `
                    -KeptPath $kept -MinTracks ([int]$e.TrackCount) -Name $RelPath
        if (-not $del.Removed) { return $false }
        Remove-PnEmptyQuarantineParent -Config $this.Config -Path $e.Path
        return $true
    }

    $obj | Add-Member -MemberType ScriptMethod -Name RemoveRemoteAlbums -Value {
        param([string[]]$RelPaths)
        $out = @{}
        foreach ($r in @($RelPaths)) {
            if ([string]::IsNullOrWhiteSpace($r)) { continue }
            if (-not (Test-PnSafeRelPath -RelPath $r)) { $out[$r] = $false; continue }
            $v = $false
            # A REFUSED DELETE IS NOT A FAILED ONE (2.53.0). RemoveRemoteAlbum goes through
            # Remove-PnAlbumFiles, and a PN-SAFETY refusal must stop the pipeline -- read as
            # $false it became "could not delete it from the source" and the entry was offered
            # again, so the album was mastered and shipped twice.
            try { $v = $this.RemoveRemoteAlbum($r) } catch { if (Test-PnSafetyError -ErrorRecord $_) { throw }; $v = $false }
            $out[$r] = $v
        }
        return $out
    }

    # No sessions to pin locally -- but the SAME seam, used for the same purpose. The
    # WinSCP transfer pins an SSH session here so a sweep does not pay a handshake per
    # directory; this pins the failed/ enumeration so a batch does not pay a full
    # directory walk per album. Pull already brackets its delete loop with these, so that
    # loop gets the cache with no change to the phase.
    $obj | Add-Member -MemberType ScriptMethod -Name BeginSourceScan -Value {
        $m = @{}
        foreach ($e in @(Select-PnRetryCandidate -Config $this.Config)) {
            $m[([string]$e.RelPath).ToLowerInvariant()] = $e
        }
        $this.Index = $m
    }
    $obj | Add-Member -MemberType ScriptMethod -Name EndSourceScan -Value { $this.Index = $null }

    return $obj
}

function Invoke-PnParallelTransfer {
    <#
        Runs N long-lived workers over a shared queue of items, one WinSCP Session each.

        WinSCP's .NET assembly has no parallel-transfer option and a Session is not
        thread-safe, so concurrency means several Sessions. Measured on the deployment
        link 2026-08-23: 200MB took 40.0s through one session (5.0 MB/s) and 8.5s through
        eight (23.4 MB/s) -- 4.7x, because a single stream does not fill the pipe. On a
        slower link it buys nothing; the probe is Measure-PnTransfer.ps1.

        The session count is a property of the POOL, not of the batch. This used to submit
        one runspace job PER ITEM and let each work block open its own session, so a
        180-album batch opened 180 sessions to move 180 albums and Ship opened 180 more --
        a process spawn, a connect, a key exchange and an authentication apiece. Eight
        workers now move eight albums or eight hundred on eight sessions. That is a real
        cost at the far end too: every one of those was a fresh sshd child and an auth line
        in the server's log.

        A worker holds its session for the whole batch, which makes a DEAD session
        expensive: every item that worker takes afterwards fails, and the failures look
        like bad albums rather than a bad connection. So a worker rebuilds its session
        after any failure, and steps aside if it cannot -- leaving its remaining items in
        the queue for a worker that still has one. Items nobody could take are reported as
        failures by the caller's thread, because Pull decides what to delete from
        /completed on the strength of these results and a missing one must never read as
        success.

        Only the byte movement runs here. Attempt counters, quarantine, the remote delete,
        manifest status and the log all stay on the caller's thread -- they append to
        shared files and rewrite manifest.json, and concurrent writers would interleave or
        corrupt them.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Items,
        # Called in a worker runspace as ($Session, $Item). It is HANDED a live session and
        # must not open or dispose one.
        [Parameter(Mandatory)][scriptblock]$Work,
        # Called on THIS thread as each item lands, with (done, total, item, success).
        # Optional, so callers that only want the results are unaffected. It runs on the
        # calling thread deliberately: all bookkeeping in this pipeline stays off the
        # workers, because the log and manifest.json are shared files that concurrent
        # writers corrupt.
        [scriptblock]$OnItemDone,
        # Called on THIS thread on every pass of the wait loop (~100ms), so a caller can do
        # small periodic work while the workers move bytes -- Pull refreshes its claim here
        # (claims spec 5.6). The first call is UNGUARDED so a structurally broken callback
        # fails loudly in the tests; later ones are swallowed, like the item callback.
        [scriptblock]$OnPoll,
        # Builds one session, called as ($SessionContext) inside a worker runspace. The
        # default opens a real WinSCP session; the tests inject their own, which is what
        # lets the pool be exercised with no WinSCP and no server.
        [scriptblock]$NewSession,
        [object]$SessionContext
    )

    if (@($Items).Count -eq 0) { return @() }

    $workers = [int]$Config['TransferWorkers']
    if ($workers -le 0) { $workers = 8 }

    if (-not $NewSession) {
        # Resolved only for the real factory: an injected one must not need WinSCP present.
        $SessionContext = @{
            Dll  = (Resolve-PnWinScpDll -Config $Config)
            Spec = (Get-PnSessionSpec   -Config $Config)
        }
        $NewSession = {
            param($ctx)
            Add-Type -Path $ctx.Dll
            if ($ctx.Spec.ContainsKey('SavedSession')) {
                $o = [WinSCP.SessionOptions]::Parse($ctx.Spec.SavedSession)
            }
            else {
                $o = New-Object WinSCP.SessionOptions
                foreach ($kv in $ctx.Spec.GetEnumerator()) {
                    if ($kv.Key -eq 'Protocol') { $o.Protocol = [WinSCP.Protocol]::$($kv.Value) }
                    else { $o.$($kv.Key) = $kv.Value }
                }
            }
            $s = New-Object WinSCP.Session
            $s.Open($o)
            return $s
        }
    }

    # Largest first. The tail of a batch is otherwise one big album transferring alone at
    # single-stream speed while every other worker sits idle -- 5.0 MB/s against 23.4
    # aggregate on this link. Starting the big ones first lets the small ones fill in
    # around them. Only when the items actually carry a size: Sort-Object is not stable,
    # so sorting a set that compares equal throughout would shuffle it for nothing.
    $ordered = @($Items)
    if (@($ordered | Where-Object {
            $_.PSObject.Properties['Bytes'] -and [long]$_.Bytes -gt 0 }).Count -gt 0) {
        $ordered = @($ordered | Sort-Object -Property @{ Expression = { [long]$_.Bytes } } -Descending)
    }

    $queue   = New-Object 'System.Collections.Concurrent.ConcurrentQueue[object]'
    foreach ($i in $ordered) { $queue.Enqueue($i) }
    $results = New-Object 'System.Collections.Concurrent.ConcurrentQueue[object]'

    # The callback is handed the original item, so results have to map back to it.
    #
    # $pnItemByRel, and the prefix is deliberate. $OnItemDone is a scriptblock written in
    # the CALLER's function and invoked from here, and PowerShell resolves a variable it
    # does not define by walking the runtime call stack -- so every local name in this
    # function is visible inside somebody else's callback, and shadows theirs. This map was
    # $byRel, Pull's byte map was also $byRel, and Pull's progress bar therefore never
    # worked: the callback read THIS map and threw casting an item object to a long.
    # Anything declared here that a callback might also name needs a name a caller would
    # never pick.
    #
    # Keyed on the item's KEY, not its RelPath. Ship can hold two albums with one
    # RelPath -- two stacks delivering `Artist/Album` -- and a path-keyed map hands the
    # progress callback the wrong one of the pair, so its bytes are billed twice to one
    # album and never to the other. An item with no Key of its own keys on its path,
    # which is what every caller but Ship has.
    $pnItemByRel = @{}
    foreach ($i in $ordered) { $pnItemByRel[(Get-PnTransferItemKey -Item $i)] = $i }

    $total = @($ordered).Count
    $count = [Math]::Min($workers, $total)

    # Scriptblocks do not cross a runspace boundary as scriptblocks -- they carry their
    # origin's session state -- so both are passed as text and rebuilt on the far side.
    $body = {
        param($MkText, $WorkText, $Queue, $Results, $Ctx)

        $mk   = [scriptblock]::Create($MkText)
        $work = [scriptblock]::Create($WorkText)

        $sess = $null
        try { $sess = & $mk $Ctx } catch { $sess = $null }

        # A dead session and a genuinely bad album are indistinguishable from here, so a
        # rebuild after a failure is the only way to recover -- but it must be BOUNDED. A
        # batch of albums that all legitimately fail would otherwise pay one full handshake
        # each, which is exactly the cost this pool exists to remove. Three is enough to
        # ride out a dropped connection and few enough that 8 workers cost at most 24.
        $rebuilds    = 0
        $maxRebuilds = 3

        try {
            $item = $null
            while ($Queue.TryDequeue([ref]$item)) {
                $ok    = $false
                $why   = ''
                $where = ''
                if ($null -ne $sess) {
                    # A work block may answer with a plain bool or with a
                    # { Success; Reason } object. BOTH shapes are load-bearing: every
                    # injected work block in the tests returns a bool, and the real
                    # Get-PnPushWork returns the object so a failure can say why.
                    #
                    # The bool test comes FIRST and the cast is never applied to the
                    # object form, because [bool]$anyObject is $true -- an object saying
                    # Success=$false would have read as a SUCCESSFUL transfer, which is
                    # worse than the silence this change removes.
                    try {
                        $res = @(& $work $sess $item) | Select-Object -Last 1
                        if ($res -is [bool])  { $ok = $res }
                        elseif ($null -eq $res) { $why = 'the work block returned nothing' }
                        else {
                            $ok  = [bool]$res.Success
                            $why = [string]$res.Reason
                            if ($res.PSObject.Properties['RemotePath']) { $where = [string]$res.RemotePath }
                        }
                    }
                    catch {
                        # Swallowed entirely before 2.17.0. A work block that threw was
                        # indistinguishable from an album that simply would not transfer,
                        # and the exception -- the one thing that named the cause -- was
                        # discarded inside a runspace nobody could see into.
                        $ok  = $false
                        $why = "threw $($_.Exception.GetType().Name): $($_.Exception.Message)"
                    }
                }
                else { $why = 'no session could be opened for this worker' }

                # Exactly one result per item taken, whatever happened. Key is echoed
                # because RelPath is not unique across a fleet -- see the note on
                # $pnItemByRel. Read inline: this block runs in a runspace with no
                # module loaded, so Get-PnTransferItemKey does not exist here.
                $itemKey = [string]$item.RelPath
                if ($item.PSObject.Properties['Key'] -and
                    -not [string]::IsNullOrWhiteSpace([string]$item.Key)) {
                    $itemKey = [string]$item.Key
                }
                $Results.Enqueue([PSCustomObject]@{
                    RelPath = $item.RelPath; Key = $itemKey
                    Success = $ok; Reason = $why; RemotePath = $where })

                if (-not $ok) {
                    if ($rebuilds -ge $maxRebuilds) { continue }   # keep going on this one
                    $rebuilds++
                    try { if ($null -ne $sess) { $sess.Dispose() } } catch { }
                    $sess = $null
                    try { $sess = & $mk $Ctx } catch { $sess = $null }
                    # Cannot reconnect: leave the rest of the queue to a worker that can.
                    if ($null -eq $sess) { break }
                }
            }
        }
        finally { if ($null -ne $sess) { try { $sess.Dispose() } catch { } } }
    }

    # Declared BEFORE the try so the finally can always read it, whatever went wrong.
    $abandoned = $false

    $pool = [RunspaceFactory]::CreateRunspacePool(1, $count)
    $pool.Open()
    try {
        $running = @()
        for ($w = 0; $w -lt $count; $w++) {
            $ps = [PowerShell]::Create()
            $ps.RunspacePool = $pool
            [void]$ps.AddScript($body).
                AddArgument($NewSession.ToString()).
                AddArgument($Work.ToString()).
                AddArgument($queue).
                AddArgument($results).
                AddArgument($SessionContext)
            $running += [PSCustomObject]@{ Ps = $ps; Handle = $ps.BeginInvoke() }
        }

        # Drain results as they land rather than waiting on the workers, so progress is
        # reported at the moment an item finishes instead of when its worker runs dry.
        $out  = New-Object System.Collections.ArrayList
        $done = 0

        # A LAST-RESORT ceiling. This loop exits only when every worker runspace completes,
        # so before this a worker that never returned parked Pull or Ship for ever.
        #
        # Nothing here is known to wedge: every call in the work block is WinSCP, and
        # WinSCP bounds its own waits -- read off the assembly the pipeline loads,
        # SessionOptions.Timeout 15s (the pipeline sets 30s from SshTimeoutSeconds),
        # Session.Timeout 60s, Session.ReconnectTime 2 min. The reason to bound it anyway
        # is that a HANG is the one failure with no recovery at all: 2.14.0's watchdog
        # restarts a watcher that died, and MultipleInstances=IgnoreNew means it can do
        # nothing for one that is hung but alive.
        #
        # A wall clock, and deliberately NOT a no-progress detector: one large album on a
        # degraded link can legitimately run for hours with no result landing, and no
        # per-file progress reaches this loop to tell that apart from a wedge. Measured
        # real phases are 28.2 min (pull, 74.85GB) and 11.2 min (ship, 26.99GB), so the
        # 12-hour default sits about 25x above the worst observed and cannot plausibly
        # fire on work that is merely slow.
        $ceilingMin = [double]$Config['TransferCeilingMinutes']
        if ($ceilingMin -le 0) { $ceilingMin = [double]([int]$Config['PnBatchCeilingHours'] * 60) }
        if ($ceilingMin -le 0) { $ceilingMin = 720 }
        $poolDeadline = (Get-Date).AddMinutes($ceilingMin)
        $pnPollCalls = 0

        while ($true) {
            # This loop can legitimately run for the whole of a long transfer, so it has to
            # beat -- otherwise a healthy Pull or Ship would read as a hung watcher.
            # Write-PnHeartbeat throttles itself, so calling it every 100ms costs nothing.
            Write-PnHeartbeat -Config $Config -Activity 'transfer'

            if ($OnPoll) {
                $pnPollCalls++
                if ($pnPollCalls -eq 1) { & $OnPoll }
                else {
                    try { & $OnPoll } catch { Write-Verbose "poll callback failed: $($_.Exception.Message)" }
                }
            }

            $landed = $false
            $r = $null
            while ($results.TryDequeue([ref]$r)) {
                $landed = $true
                [void]$out.Add($r)
                $done++
                if ($OnItemDone) {
                    # A reporting fault must never sink a transfer that is working.
                    try { & $OnItemDone $done $total $pnItemByRel[(Get-PnTransferItemKey -Item $r)] $r.Success }
                    catch { Write-Verbose "progress callback failed: $($_.Exception.Message)" }
                }
            }

            # Only safe to stop when every worker has exited AND nothing is left waiting:
            # a worker enqueues its last result before it completes, so checking the queue
            # after the handles closes that window.
            $alive = @($running | Where-Object { -not $_.Handle.IsCompleted }).Count
            if ($alive -eq 0 -and $results.IsEmpty) { break }

            if ((Get-Date) -gt $poolDeadline) {
                $abandoned = $true
                Write-PnLog -Config $Config -Level 'ERROR' -Event 'transfer' `
                    -Message ("abandoned the transfer pool after $ceilingMin min: $alive of $($running.Count) " +
                              "worker(s) never returned, $done of $total item(s) reported. " +
                              'Unreported items are recorded as failed and will be retried.')
                break
            }

            if (-not $landed) { Start-Sleep -Milliseconds 100 }
        }

        # Teardown, and the order matters. MEASURED against a runspace blocked in a native
        # call: PowerShell.Stop() was STILL BLOCKED after 6013ms, because it waits for the
        # runspace to reach a stoppable point that a native block never reaches;
        # RunspacePool.Close() returned in 48ms. So a straggler gets BeginStop and is left
        # undisposed -- disposing a running PowerShell blocks for the same reason -- and
        # EndInvoke is called ONLY on handles that actually completed. Leaking one runspace
        # and its winscp.com child is the price of getting out at all.
        foreach ($h in $running) {
            if ($h.Handle.IsCompleted) {
                try { [void]$h.Ps.EndInvoke($h.Handle) } catch { }
                $h.Ps.Dispose()
            }
            elseif ($abandoned) {
                try { [void]$h.Ps.BeginStop($null, $null) } catch { }
            }
        }

        # Anything no worker could take -- every session refused, say. One result per item
        # is the contract Pull's delete decision rests on.
        $seen = @{}
        foreach ($r in $out) { $seen[(Get-PnTransferItemKey -Item $r)] = $true }
        foreach ($i in $ordered) {
            if ($seen.ContainsKey((Get-PnTransferItemKey -Item $i))) { continue }
            [void]$out.Add([PSCustomObject]@{
                RelPath = $i.RelPath; Key = (Get-PnTransferItemKey -Item $i)
                Success = $false; RemotePath = ''
                Reason  = 'no worker ever took this item (every session refused, or the pool was abandoned)' })
            $done++
            if ($OnItemDone) {
                try { & $OnItemDone $done $total $i $false }
                catch { Write-Verbose "progress callback failed: $($_.Exception.Message)" }
            }
        }

        return @($out)
    }
    finally {
        # An abandoned pool is LEAKED, deliberately, and this is the whole difficulty of
        # escaping a wedged runspace.
        #
        # Both teardown calls wait for the runspaces to return, and the abandoned one never
        # does. Measured against the real function with the ceiling firing at 3s: the
        # abandon was logged on time and the call still took 90.3s -- the full length of the
        # blocked work -- entirely inside teardown. Close() and Dispose() each do it, so
        # either one reintroduces the hang the ceiling exists to escape, immediately after
        # escaping it. (An early API-level probe suggested Close() returned in 48ms; it had
        # been preceded by a Stop() attempt on the same pool, which changed the state it
        # saw. The function is the measurement that counts.)
        #
        # So: BeginStop the stragglers -- asynchronous, 27ms, and they unwind on their own
        # if they ever become stoppable -- and then simply let go. The cost is one
        # RunspacePool and its winscp.com children held until the watcher process exits.
        # Those children are wedged anyway, which is what got us here, and the ceiling is
        # 12 hours: if this ever fires, a leaked pool is not the problem worth solving.
        if (-not $abandoned) { $pool.Close(); $pool.Dispose() }
    }
}

function Get-PnPullWork {
    <#
        What one worker does with one album, given a live session it does not own.

        A named function rather than a scriptblock buried in the method body, so it can be
        driven directly against a fake session: this is the half that talks to WinSCP and
        it was previously unreachable without a server.
    #>
    return {
        param($Session, $Item)

        # Same contract as Get-PnPushWork, and for the same reason: a worker runspace
        # cannot log, so a refusal has to carry its own explanation home.
        $no = { param($Why) [PSCustomObject]@{ Success = $false; Reason = $Why } }

        try {
            if (-not (Test-Path -LiteralPath $Item.LocalDir)) {
                New-Item -ItemType Directory -Path $Item.LocalDir -Force | Out-Null
            }
            $r = $Session.GetFiles("$($Item.Remote)/*", (Join-Path $Item.LocalDir '*'))
            if (-not $r.IsSuccess) {
                $detail = ''
                try { $detail = (@($r.Failures | ForEach-Object { $_.Message }) -join '; ') } catch { }
                if ([string]::IsNullOrWhiteSpace($detail)) { $detail = 'no detail reported' }
                return (& $no "GetFiles failed: $detail")
            }

            # Verify against the remote listing: same names, same sizes.
            $remoteFiles = @($Session.ListDirectory($Item.Remote).Files | Where-Object { -not $_.IsDirectory })
            $localFiles  = @(Get-ChildItem -LiteralPath $Item.LocalDir -File)
            if ($remoteFiles.Count -ne $localFiles.Count) {
                return (& $no "remote has $($remoteFiles.Count) file(s), local has $($localFiles.Count) after the pull")
            }
            $byName = @{}
            foreach ($f in $localFiles) { $byName[$f.Name] = $f.Length }
            foreach ($f in $remoteFiles) {
                if (-not $byName.ContainsKey($f.Name)) {
                    return (& $no "'$($f.Name)' did not arrive locally")
                }
                if ($byName[$f.Name] -ne $f.Length) {
                    return (& $no "'$($f.Name)' is $($byName[$f.Name]) byte(s) locally, $($f.Length) remotely")
                }
            }
            return [PSCustomObject]@{ Success = $true; Reason = '' }
        }
        catch { return (& $no "threw $($_.Exception.GetType().Name): $($_.Exception.Message)") }
    }
}

function Get-PnPushWork {
    <#
        Every refusal NAMES ITSELF.

        This block had six bare `return $false` paths, and on 2026-08-27 that cost a
        50-minute, 6.8GB loop that the log could describe only as "ship failed (attempt
        N)". The verdict was correct every time -- the destination held a leftover file
        from an earlier release of the same album, so the whole-directory comparison below
        could never pass -- and it was impossible to learn that from anything the pipeline
        wrote down.

        It runs inside a worker runspace, so it CANNOT call Write-PnLog or any other
        module-private function. Returning the reason is the only way out; the caller's
        thread does the logging.
    #>
    return {
        param($Session, $Item)

        $no = { param($Why) [PSCustomObject]@{ Success = $false; Reason = $Why; RemotePath = '' } }

        # Get-PnNameExtension / Test-PnDestinationFree INLINED, deliberately. This block is
        # serialised to text and rebuilt inside a worker runspace, where module-private
        # functions do not exist. tests/AlbumPathCollision.Tests.ps1 drives the same
        # scenarios through here and through the Local seam and demands the same answer --
        # that mirror test is what stops the two copies drifting.
        $extOf = {
            param($n)
            if ([string]::IsNullOrEmpty($n)) { return '' }
            $i = $n.LastIndexOf('.')
            if ($i -lt 1) { return '' }
            return $n.Substring($i).ToLowerInvariant()
        }

        try {
            $localFiles = @(Get-ChildItem -LiteralPath $Item.LocalDir -File)
            $ownNames = @{}
            foreach ($f in $localFiles) { $ownNames[$f.Name.ToLowerInvariant()] = $true }
            $audio = @($Item.AudioExtensions)

            # The PARENT chain only. The leaf is chosen below, so it cannot be created here.
            # Two workers shipping siblings both see the artist directory missing and both
            # try to create it; the loser throws. Tolerate it and re-check.
            foreach ($level in @($Item.Ancestors)) {
                if (-not $Session.FileExists($level)) {
                    try { $Session.CreateDirectory($level) | Out-Null } catch { }
                    if (-not $Session.FileExists($level)) {
                        return (& $no "could not create the remote directory '$level'")
                    }
                }
            }

            # EXCLUSIVE DESTINATION (claims spec Part B, I8). With a TempLeaf the album is
            # uploaded BESIDE its destination and renamed into place with `mv -T`, which fails
            # when the target is a non-empty directory. Two boxes can both see `Album` free;
            # only one rename lands, and the other moves to `Album (2)`. Without a TempLeaf, or
            # with no shell rename, everything below this block runs exactly as before.
            $leaf = ''
            if ($Item.PSObject.Properties['TempLeaf']) { $leaf = [string]$Item.TempLeaf }
            $shellRename = ($Item.PSObject.Properties['UseShellRename'] -and [bool]$Item.UseShellRename)
            if ($leaf -and $shellRename) {
                $cap = [int]$Item.MaxDisambiguation
                if ($cap -lt 1) { $cap = 20 }
                $q = { param($v) "'" + ($v -replace "'", "'\''") + "'" }
                # Invoke-PnShellCommand, as far as a worker runspace can have it: module
                # functions do not exist here, so PushAlbums hands over the keep-alive as a
                # template (ShellWrap) and this fills it and takes the ticks back out. No
                # template (a caller from before 2.50.5, a test) sends the command bare.
                $sh = {
                    param($c)
                    $send = $c
                    if ($Item.PSObject.Properties['ShellWrap'] -and $Item.ShellWrap) { $send = ([string]$Item.ShellWrap).Replace('@@PN_BODY@@', $c) }
                    $o = [string]$Session.ExecuteCommand($send).Output
                    (@($o -split "`r?`n" | Where-Object { $_.Trim() -ne 'PN_TICK' }) -join "`n")
                }
                $cut    = ([string]$Item.Remote).LastIndexOf('/')
                $parent = ([string]$Item.Remote).Substring(0, $cut)
                $temp   = "$parent/$leaf"
                $cands  = @(for ($n = 1; $n -le $cap; $n++) { if ($n -eq 1) { [string]$Item.Remote } else { "$($Item.Remote) ($n)" } })

                # '' when every local file is at $dir with its size, else why not.
                $verify = {
                    param($dir)
                    $byName = @{}
                    foreach ($f in @($Session.ListDirectory($dir).Files | Where-Object { -not $_.IsDirectory })) {
                        $byName[$f.Name.ToLowerInvariant()] = $f.Length
                    }
                    foreach ($f in $localFiles) {
                        $k = $f.Name.ToLowerInvariant()
                        if (-not $byName.ContainsKey($k)) { return "'$($f.Name)' is missing from '$dir'" }
                        if ($byName[$k] -ne $f.Length) { return "'$($f.Name)' is $($byName[$k]) byte(s) at '$dir', $($f.Length) locally" }
                    }
                    return ''
                }

                # OUR files by name AND size. Name alone is not ours: two releases of one album
                # routinely share track names, and reading the other release as our interrupted
                # ship sent it down the pre-2.31.0 path, which wrote our files over it. An
                # interrupted upload's COMPLETED files are full size (WinSCP writes a file in
                # progress under a .filepart name, which is not audio), so a size that differs
                # is another release.
                $ownSize = @{}
                foreach ($f in $localFiles) { $ownSize[$f.Name.ToLowerInvariant()] = $f.Length }

                $legacy = $false
                if (-not $Session.FileExists($temp)) {
                    foreach ($cand in $cands) {
                        if (-not $Session.FileExists($cand)) { continue }
                        # A previous attempt already renamed into place and lost its result.
                        if ((& $verify $cand) -eq '') { return [PSCustomObject]@{ Success = $true; Reason = ''; RemotePath = $cand } }
                        # Only OUR audio, by name and size, but incomplete: an interrupted pre-2.31.0 ship.
                        $present = @($Session.ListDirectory($cand).Files | Where-Object { -not $_.IsDirectory })
                        $audioHere = @($present | Where-Object { $e = & $extOf $_.Name; ($e -ne '') -and ($audio -contains $e) })
                        $foreignHere = @($audioHere | Where-Object {
                            $nm = $_.Name.ToLowerInvariant()
                            (-not $ownSize.ContainsKey($nm)) -or ($ownSize[$nm] -ne $_.Length) })
                        if ($audioHere.Count -gt 0 -and $foreignHere.Count -eq 0) { $legacy = $true; break }
                    }
                }

                if (-not $legacy) {
                    if (-not $Session.FileExists($temp)) {
                        try { $Session.CreateDirectory($temp) | Out-Null } catch { }
                        if (-not $Session.FileExists($temp)) { return (& $no "could not create the temporary directory '$temp'") }
                    }
                    $up = $Session.PutFiles((Join-Path $Item.LocalDir '*'), "$temp/")
                    if (-not $up.IsSuccess) {
                        $detail = ''
                        try { $detail = (@($up.Failures | ForEach-Object { $_.Message }) -join '; ') } catch { }
                        if ([string]::IsNullOrWhiteSpace($detail)) { $detail = 'no detail reported' }
                        return (& $no "PutFiles to '$temp' failed: $detail")
                    }
                    $why = & $verify $temp
                    if ($why) { return (& $no $why) }

                    foreach ($cand in $cands) {
                        $cmd = "if mv -T -- $(& $q $temp) $(& $q $cand) 2>/dev/null; then echo PN_MOVED; " +
                               "elif [ -e $(& $q $cand) ]; then echo PN_HELD; else echo PN_FAILED; fi"
                        $out = [string](& $sh $cmd)
                        if ($out -match 'PN_MOVED') {
                            $why = & $verify $cand
                            if ($why) { return (& $no $why) }
                            return [PSCustomObject]@{ Success = $true; Reason = ''; RemotePath = $cand }
                        }
                        if ($out -match 'PN_HELD') {
                            # ONE COPY OF ONE RELEASE (operator, 2026-09-14). The candidate may hold
                            # our exact files, by name and size, because another box shipped the
                            # same release there after our "already landed" check ran -- a
                            # same-moment race, or an upload resumed from a temp, which skips that
                            # check. That is landed, not taken: stepping aside to (2) put a
                            # duplicate in beets' inbox. Our temp is then redundant.
                            $sameRelease = ((& $verify $cand) -eq '')
                            if ($sameRelease) {
                                try { $null = & $sh "rm -rf -- $(& $q $temp); echo PN_OK" } catch { }
                                return [PSCustomObject]@{ Success = $true; Reason = ''; RemotePath = $cand }
                            }
                            continue
                        }
                        return (& $no "renaming '$temp' to '$cand' failed: $out")
                    }
                    return (& $no ("all $cap candidate destinations under '$($Item.Remote)' are held by other " +
                                   "release(s); the upload waits in '$temp'"))
                }
            }

            # CHOOSE THE DESTINATION. `Artist\Album` is not unique -- Soularr can file two
            # different releases under one name -- and /music_download is a beets inbox
            # where one directory means one album. Sharing a directory would hand beets a
            # single album with mixed tracks.
            #
            # Idempotent by construction: our OWN files never make a directory unusable, so
            # a retry (or a resumed partial ship) re-selects the directory it chose before
            # instead of inventing (3), (4), (5)...
            $cap = [int]$Item.MaxDisambiguation
            if ($cap -lt 1) { $cap = 20 }
            $chosen = ''
            $taken  = New-Object System.Collections.ArrayList
            for ($n = 1; $n -le $cap; $n++) {
                $cand = if ($n -eq 1) { [string]$Item.Remote } else { "$($Item.Remote) ($n)" }
                if (-not $Session.FileExists($cand)) { $chosen = $cand; break }

                $present = @($Session.ListDirectory($cand).Files | Where-Object { -not $_.IsDirectory })
                $foreign = @($present | Where-Object {
                    $e = & $extOf $_.Name
                    ($e -ne '') -and ($audio -contains $e) -and (-not $ownNames.ContainsKey($_.Name.ToLowerInvariant()))
                })
                if ($foreign.Count -eq 0) { $chosen = $cand; break }
                if ($taken.Count -lt 3) { [void]$taken.Add("'$($foreign[0].Name)' in $cand") }
            }

            if ($chosen -eq '') {
                return (& $no ("all $cap candidate destinations under '$($Item.Remote)' are held by other " +
                               "release(s): $($taken -join '; ')"))
            }

            if (-not $Session.FileExists($chosen)) {
                try { $Session.CreateDirectory($chosen) | Out-Null } catch { }
                if (-not $Session.FileExists($chosen)) {
                    return (& $no "could not create the remote directory '$chosen'")
                }
            }

            $r = $Session.PutFiles((Join-Path $Item.LocalDir '*'), "$chosen/")
            if (-not $r.IsSuccess) {
                # $r.Failures is the transfer's OWN account of what went wrong and was
                # thrown away wholesale.
                $detail = ''
                try { $detail = (@($r.Failures | ForEach-Object { $_.Message }) -join '; ') } catch { }
                if ([string]::IsNullOrWhiteSpace($detail)) { $detail = 'no detail reported' }
                return (& $no "PutFiles failed: $detail")
            }

            # VERIFY ONLY WHAT WE SENT. The old check demanded the remote directory equal
            # the local one file for file, which is the wrong assertion for a destination
            # other software writes to and consumes from: a sidecar nobody had cleaned up
            # failed the transfer, and a leftover release failed it for ever.
            $remoteFiles = @($Session.ListDirectory($chosen).Files | Where-Object { -not $_.IsDirectory })
            $byName = @{}
            foreach ($f in $remoteFiles) { $byName[$f.Name.ToLowerInvariant()] = $f.Length }
            foreach ($f in $localFiles) {
                $k = $f.Name.ToLowerInvariant()
                if (-not $byName.ContainsKey($k)) {
                    return (& $no "'$($f.Name)' is missing from '$chosen' after the transfer reported success")
                }
                if ($byName[$k] -ne $f.Length) {
                    return (& $no ("'$($f.Name)' is $($byName[$k]) byte(s) at the destination, " +
                                   "$($f.Length) locally"))
                }
            }
            return [PSCustomObject]@{ Success = $true; Reason = ''; RemotePath = $chosen }
        }
        catch { return (& $no "threw $($_.Exception.GetType().Name): $($_.Exception.Message)") }
    }
}

function ConvertTo-PnProbeFaultText {
    # One log line: WinSCP's errors run over several lines, and a garbled reply can be long.
    [CmdletBinding()]
    param([AllowNull()][AllowEmptyString()][string]$Text, [int]$Max = 240)
    $one = ([regex]::Replace([string]$Text, '\s+', ' ')).Trim()
    if ($one.Length -gt $Max) { $one = $one.Substring(0, $Max - 3) + '...' }
    return $one
}

function New-PnWinScpTransfer {
    param([Parameter(Mandatory)][hashtable]$Config)

    # Validate at construction, which the watcher does at startup: a bad connection must
    # surface before any album has been pulled and deleted from /completed. This is pure
    # checking -- it does not need the WinSCP assembly or a reachable server.
    Assert-PnConnectionConfig -Config $Config

    $obj = [PSCustomObject]@{ Config = $Config }

    # --- the scan pin --------------------------------------------------------
    # OpenSession builds a WHOLE new SSH session -- a winscp.com process, a connect, a key
    # exchange, an authentication -- and disposes it on the way out. That is right for a
    # one-off call and wrong for a loop, and five of the methods below are called in loops:
    # ListUnitNames and ListUnitAlbums per top-level entry Assemble scans, RemoveRemoteAlbum
    # per album Pull takes, ListRemoteChildren and RemoveRemoteDirectory per directory the
    # sweep visits. Each of them uses this session when one is pinned and opens its own when
    # none is, so a caller that loops brackets itself in BeginSourceScan/EndSourceScan and a
    # caller that does not is unaffected.
    #
    # Do not nest the brackets. EndSourceScan disposes unconditionally, so an inner End
    # would close the session the outer scope is still holding.
    $obj | Add-Member -MemberType NoteProperty -Name ScanSession -Value $null

    # WHY THE SINGULAR PullAlbum/PushAlbum REFUSALS ARE READABLE AND THE BOOL STAYS.
    # Those two methods return $true/$false and always did, and the bool is the shape
    # PullAlbum/PushAlbum share across all three seams. They are NOT on the batch path:
    # PullAlbums and PushAlbums on this seam go through Invoke-PnParallelTransfer with
    # Get-PnPullWork / Get-PnPushWork, which carry their own reasons. That is exactly how
    # these two came to be the last place in the file still refusing with a bare
    # `return $false` -- eight of them, the same shape that on 2026-08-27 produced a
    # 50-minute, 6.8GB loop the log could only call "ship failed (attempt N)".
    # LastRefusal holds the most recent one's explanation. It is cleared at the top of each
    # call, so it never describes an older failure, and it changes no control flow.
    $obj | Add-Member -MemberType NoteProperty -Name LastRefusal -Value ''

    # One session serves both directions: the Download Server hosts CompletedPath
    # and MusicDownloadPath alike.
    $obj | Add-Member -MemberType ScriptMethod -Name OpenSession -Value {
        # Load BEFORE naming the type: New-Object resolves WinSCP.Session as it runs,
        # not after its arguments are evaluated.
        Import-PnWinScpAssembly -Config $this.Config
        $opts    = New-PnSessionOptions -Config $this.Config
        $session = New-Object WinSCP.Session
        $session.Open($opts)
        return $this.StampTick($session)
    }

    # Every session this transfer opens carries its keep-alive interval, so each command
    # sent on it -- by whichever caller, on whichever session -- ticks inside THIS
    # endpoint's no-data window (Invoke-PnShellCommand reads it).
    $obj | Add-Member -MemberType ScriptMethod -Name StampTick -Value {
        param([object]$Session)
        $Session | Add-Member -MemberType NoteProperty -Name PnTickSeconds -Value (Get-PnKeepAliveSeconds -Config $this.Config) -Force
        return $Session
    }

    $obj | Add-Member -MemberType ScriptMethod -Name ToRemote -Value {
        param([string]$Base, [string]$RelPath)
        return ($Base.TrimEnd('/')) + '/' + ($RelPath -replace '\\', '/')
    }

    # WinSCP's CreateDirectory does not create intermediate levels, so the first album
    # by a new artist would fail to push. Enumerate each level below the base instead.
    $obj | Add-Member -MemberType ScriptMethod -Name RemoteAncestors -Value {
        param([string]$Base, [string]$RelPath)
        $parts = @(($RelPath -replace '\\', '/') -split '/' | Where-Object { $_ -ne '' })
        $out   = New-Object System.Collections.ArrayList
        $cur   = $Base.TrimEnd('/')
        foreach ($p in $parts) {
            $cur = "$cur/$p"
            [void]$out.Add($cur)
        }
        return @($out)
    }

    $obj | Add-Member -MemberType ScriptMethod -Name ListAlbums -Value {
        $s = $this.OpenSession()
        try {
            $root  = $this.Config.CompletedPath
            $exts  = Get-PnAudioExtension
            $out   = New-Object System.Collections.ArrayList
            $stack = New-Object System.Collections.Stack
            $stack.Push($root)
            while ($stack.Count -gt 0) {
                $dir     = $stack.Pop()
                $listing = $s.ListDirectory($dir)
                $tracks  = 0
                $bytes   = [long]0
                $newest  = [datetime]::MinValue
                foreach ($f in $listing.Files) {
                    if ($f.Name -eq '.' -or $f.Name -eq '..') { continue }
                    if ($f.IsDirectory) {
                        # `.pn-*` directly under the root is claim state, never an album --
                        # the same rule, at the same depth, as this seam's own
                        # TryGetSourceInventory (`-path "$root/.pn-*" -prune`) and
                        # ListUnitNames (claims spec I3). Without it this walk hands a slot
                        # another pipeline is holding back as a free album, and spends a
                        # round trip per slot doing it. Third copy: Get-PnAlbumDirectory.
                        if ($dir -eq $root -and $f.Name.StartsWith('.pn-')) { continue }
                        $stack.Push("$dir/$($f.Name)"); continue
                    }
                    $bytes += [long]$f.Length
                    if ($f.LastWriteTime -gt $newest) { $newest = $f.LastWriteTime }

                    # By hand, not [IO.Path]: see ListUnitAlbums below.
                    $dot = $f.Name.LastIndexOf('.')
                    $ext = ''
                    if ($dot -ge 0) { $ext = $f.Name.Substring($dot).ToLower() }
                    if ($exts -contains $ext) { $tracks++ }
                }
                if ($tracks -gt 0 -and $dir -ne $root) {
                    [void]$out.Add([PSCustomObject]@{
                        RelPath       = ($dir.Substring($root.Length).Trim('/') -replace '/', '\')
                        TrackCount    = $tracks
                        Bytes         = $bytes
                        LastWriteTime = $newest
                    })
                }
            }
            return @($out | Sort-Object LastWriteTime)
        }
        finally { $s.Dispose() }
    }

    # --- bounded enumeration -------------------------------------------------
    # One round trip for the top-level listing, then one subtree at a time, so
    # Assemble's cost scales with the batch instead of with the backlog.
    #
    # Get-PnBoundedBatchUnit pins the scan session around this pair. A directory round trip
    # is ~0.83s on the deployment link and a handshake is several of those, so unpinned a
    # batch spanning 120 artists paid 120 handshakes before a byte moved.

    # --- the whole source in one round trip ----------------------------------
    # A shell can answer in one command what the walk below needs hundreds of round trips
    # for. Returns $null when that is not possible -- an SFTP-only chroot has no shell, and
    # a non-GNU find has no -printf -- so Get-PnBatchSelection can fall back to the walk.
    #
    # $null and "no albums" are deliberately different answers: an empty source is a
    # complete answer and must not send the caller off to walk it again.
    # Set once the command has RUN and failed, which is a verdict about the server rather
    # than about this attempt. Assemble runs every poll interval; without this, a server
    # that cannot answer collects a connect and an exec from us for ever, to say the same
    # thing each time. A throw is deliberately NOT remembered -- an unreachable server and
    # a server with no exec channel look identical from here, and treating an outage as a
    # permanent verdict would demote the pipeline to the slow walk until the watcher was
    # restarted.
    $obj | Add-Member -MemberType NoteProperty -Name NoRemoteShell -Value $false

    $obj | Add-Member -MemberType ScriptMethod -Name TryGetSourceInventory -Value {
        if ($this.NoRemoteShell) { return $null }

        $s   = $this.ScanSession
        $own = ($null -eq $s)
        if ($own) { $s = $this.OpenSession() }
        try {
            $root = ([string]$this.Config.CompletedPath).TrimEnd('/')
            $cmd  = Get-PnSourceInventoryCommand -Root $root

            $r   = Invoke-PnShellCommand -Session $s -Command $cmd
            $out = [string]$r.Output

            # Sentinels, not ExitCode -- see Get-PnSourceInventoryCommand for why that is
            # not usable. Three distinct answers:
            #
            #   PN_NO_ROOT  the source directory is not there. A PATH fault, not a server
            #               one: fall back, report, and never cache a verdict about find.
            #   PN_OK       the command ran to completion. Zero albums then genuinely
            #               means an empty source.
            #   neither     nothing usable came back -- no shell, no find, no awk, or a
            #               reply truncated in transit. Fall back, and let the capability
            #               probe below decide whether it is worth asking again.
            if ($out -match '(^|\r?\n)PN_NO_ROOT\s*($|\r?\n)') {
                return $null
            }
            if ($out -match '(^|\r?\n)PN_OK\s*($|\r?\n)') {
                # PN_OK proves the command REACHED ITS END. It does not prove find ran
                # cleanly, and for a year nothing here asked. Three facts now come back
                # instead of one, so the caller can tell an empty host from a listing
                # that failed while looking exactly like one:
                #
                #   Albums    what parsed
                #   Unparsed  what did not -- a wire-format fault fails EVERY line
                #   Files     what find actually saw, which no filter of ours can hide
                #
                # Files is -1 when the reply predates PN_FILES: unknown, never zero.
                $unparsed = 0
                $albums   = @(ConvertFrom-PnFindAggregate -Output $out -Root $root -Unparsed ([ref]$unparsed))

                $files = -1
                if ($out -match '(^|\r?\n)PN_FILES\s+(\d+)\s*($|\r?\n)') { $files = [int]$Matches[2] }

                # stderr, which this used to discard entirely. A find that cannot
                # descend writes here, returns no rows, and still lets PN_OK through --
                # a permission change on the source presenting as a drained host.
                $stderr = [string]$r.ErrorOutput
                if (-not [string]::IsNullOrWhiteSpace($stderr)) {
                    Write-PnLog -Config $this.Config -Level 'WARN' -Event 'assemble' -Message (
                        "listing $root wrote to stderr, so its inventory may be incomplete: " +
                        (($stderr -split "`r?`n" | Where-Object { $_ } | Select-Object -First 3) -join '; '))
                }

                return [PSCustomObject]@{
                    Albums   = $albums
                    Unparsed = [int]$unparsed
                    Files    = [int]$files
                    Stderr   = $stderr
                }
            }

            # Neither sentinel came back. Before blaming the server, ask whether find can
            # do the job at all -- a capable server whose reply was merely garbled must not
            # be written off permanently, or one bad tick demotes it to the walk until the
            # watcher restarts. One extra round trip, only on a path that already failed.
            #
            # ONLY AN ANSWER IS A VERDICT. A probe that THREW got no answer: the session died,
            # most likely taking the listing's reply with it. The overflow storagebox closes
            # live sessions mid-command now and then, and remembering that throw demoted it
            # for the life of the watcher (2026-09-30). The same rule as the outer catch.
            $capable = $true
            try {
                $probe   = Invoke-PnShellCommand -Session $s -Command "find /dev/null -maxdepth 0 -printf 'PN_CAP_OK\n'"
                $capable = ([string]$probe.Output -match 'PN_CAP_OK')
            }
            catch { $capable = $true }

            if (-not $capable) { $this.NoRemoteShell = $true }
            return $null
        }
        catch { return $null }
        finally { if ($own) { $s.Dispose() } }
    }

    # Reclaims every empty directory under the source in one command. $null when that is
    # not possible, so Remove-PnEmptySourceDirectory falls back to walking it.
    $obj | Add-Member -MemberType ScriptMethod -Name TrySweepEmptySourceDirectories -Value {
        if ($this.NoRemoteShell) { return $null }

        $s   = $this.ScanSession
        $own = ($null -eq $s)
        if ($own) { $s = $this.OpenSession() }
        try {
            $root = ([string]$this.Config.CompletedPath).TrimEnd('/')
            $r    = Invoke-PnShellCommand -Session $s -Command (Get-PnSweepCommand -Root $root)
            $out  = [string]$r.Output

            if ($out -match '(^|\r?\n)PN_NO_ROOT\s*($|\r?\n)') { return $null }
            if ($out -notmatch '(^|\r?\n)PN_OK\s*($|\r?\n)')    { return $null }

            # Every line but the sentinel is a directory that was actually removed --
            # find only prints the ones whose -delete succeeded.
            $removed = @($out -split "`r?`n" |
                         Where-Object { $_.Trim() -ne '' -and $_.Trim() -ne 'PN_OK' }).Count

            return [PSCustomObject]@{ Removed = $removed; Failed = 0 }
        }
        catch { return $null }
        finally { if ($own) { $s.Dispose() } }
    }

    $obj | Add-Member -MemberType ScriptMethod -Name ListUnitNames -Value {
        $s   = $this.ScanSession
        $own = ($null -eq $s)
        if ($own) { $s = $this.OpenSession() }
        try {
            return @($s.ListDirectory($this.Config.CompletedPath).Files |
                     Where-Object { $_.IsDirectory -and $_.Name -ne '.' -and $_.Name -ne '..' -and
                                    -not $_.Name.StartsWith('.pn-') } |
                     ForEach-Object { $_.Name })
        }
        finally { if ($own) { $s.Dispose() } }
    }

    $obj | Add-Member -MemberType ScriptMethod -Name ListUnitAlbums -Value {
        param([string]$Name)
        $s   = $this.ScanSession
        $own = ($null -eq $s)
        if ($own) { $s = $this.OpenSession() }
        try {
            $root  = $this.Config.CompletedPath
            $entry = ($root.TrimEnd('/')) + '/' + $Name
            $exts  = Get-PnAudioExtension
            $out   = New-Object System.Collections.ArrayList
            $stack = New-Object System.Collections.Stack
            $stack.Push($entry)
            while ($stack.Count -gt 0) {
                $dir     = $stack.Pop()
                $listing = $s.ListDirectory($dir)
                $tracks  = 0
                $bytes   = [long]0
                $newest  = [datetime]::MinValue
                foreach ($f in $listing.Files) {
                    if ($f.Name -eq '.' -or $f.Name -eq '..') { continue }
                    if ($f.IsDirectory) { $stack.Push("$dir/$($f.Name)"); continue }
                    $bytes += [long]$f.Length
                    if ($f.LastWriteTime -gt $newest) { $newest = $f.LastWriteTime }

                    # Split the extension by hand. These are REMOTE, POSIX names, and
                    # [IO.Path] applies WINDOWS rules: it throws "Illegal characters in
                    # path" for a name holding a colon, a tab or a '?', all of which are
                    # legal on the server -- taking the entire enumeration down over one
                    # file. Same reason as ConvertFrom-PnFindAggregate.
                    $dot = $f.Name.LastIndexOf('.')
                    $ext = ''
                    if ($dot -ge 0) { $ext = $f.Name.Substring($dot).ToLower() }
                    if ($exts -contains $ext) { $tracks++ }
                }
                # Unlike ListAlbums there is no "-and $dir -ne $root" guard here: the
                # walk starts at the ENTRY, and an entry that directly holds audio is
                # a flat album that must not be dropped.
                if ($tracks -gt 0) {
                    [void]$out.Add([PSCustomObject]@{
                        RelPath       = ($dir.Substring($root.Length).Trim('/') -replace '/', '\')
                        TrackCount    = $tracks
                        Bytes         = $bytes
                        LastWriteTime = $newest
                    })
                }
            }
            return @($out)
        }
        finally { if ($own) { $s.Dispose() } }
    }

    $obj | Add-Member -MemberType ScriptMethod -Name PullAlbum -Value {
        <#
            EVERY REFUSAL NAMES ITSELF -- via LastRefusal, because the RETURN TYPE cannot
            change. Get-PnPushWork learned this on 2026-08-27, when six bare `return $false`
            paths cost a 50-minute, 6.8GB loop the log could only call "ship failed
            (attempt N)": the verdict was right every time and unreadable every time.

            That lesson was applied to the EXTRACTED work functions (Get-PnPullWork,
            Get-PnPushWork) and not here, because this method is off the batch path --
            PullAlbums on this seam goes through Invoke-PnParallelTransfer + Get-PnPullWork.
            This one is reached from the verify-* scripts and any external caller of the
            singular API, which is exactly where an unexplained $false is hardest to chase.

            The bool stays because it is the SHARED SHAPE of PullAlbum across all three
            seams -- Local, Retry and this one -- and the Local/Retry PullAlbums branch on
            their own seam's version of it. Changing this one's return type alone would
            make the three disagree, which is the very thing that let these refusals rot.
            LastRefusal is additive and carries no control flow.
        #>
        param([string]$RelPath, [string]$LocalDir)
        $this.LastRefusal = ''
        $s = $this.OpenSession()
        try {
            if (-not (Test-Path -LiteralPath $LocalDir)) {
                New-Item -ItemType Directory -Path $LocalDir -Force | Out-Null
            }
            $remote = $this.ToRemote($this.Config.CompletedPath, $RelPath)
            $r = $s.GetFiles("$remote/*", (Join-Path $LocalDir '*'))
            if (-not $r.IsSuccess) {
                $detail = ''
                try { $detail = (@($r.Failures | ForEach-Object { $_.Message }) -join '; ') } catch { }
                if ([string]::IsNullOrWhiteSpace($detail)) { $detail = 'no detail reported' }
                $this.LastRefusal = "GetFiles failed: $detail"
                return $false
            }
            # Verify against the remote listing: same names, same sizes.
            $remoteFiles = @($s.ListDirectory($remote).Files | Where-Object { -not $_.IsDirectory })
            $localFiles  = @(Get-ChildItem -LiteralPath $LocalDir -File)
            if ($remoteFiles.Count -ne $localFiles.Count) {
                $this.LastRefusal = "remote has $($remoteFiles.Count) file(s), local has $($localFiles.Count) after the pull"
                return $false
            }
            $localByName = @{}
            foreach ($f in $localFiles) { $localByName[$f.Name] = $f.Length }
            foreach ($f in $remoteFiles) {
                if (-not $localByName.ContainsKey($f.Name)) {
                    $this.LastRefusal = "'$($f.Name)' did not arrive locally"
                    return $false
                }
                if ($localByName[$f.Name] -ne $f.Length) {
                    $this.LastRefusal = "'$($f.Name)' is $($localByName[$f.Name]) byte(s) locally, $($f.Length) remotely"
                    return $false
                }
            }
            return $true
        }
        finally { $s.Dispose() }
    }

    $obj | Add-Member -MemberType ScriptMethod -Name PullAlbums -Value {
        param([object[]]$Items, [scriptblock]$OnItemDone, [scriptblock]$OnPoll)
        $base = $this.Config.CompletedPath
        foreach ($i in @($Items)) {
            # A claimed album is fetched from its SLOT; RelPath still keys the result and the
            # local staging directory (claims spec 5.6).
            $from = [string]$i.RelPath
            if ($i.PSObject.Properties['RemoteRelPath'] -and -not [string]::IsNullOrWhiteSpace([string]$i.RemoteRelPath)) {
                $from = [string]$i.RemoteRelPath
            }
            $i | Add-Member -NotePropertyName Remote -NotePropertyValue ($this.ToRemote($base, $from)) -Force
        }
        return Invoke-PnParallelTransfer -Config $this.Config -Items $Items `
                   -OnItemDone $OnItemDone -OnPoll $OnPoll -Work (Get-PnPullWork)
    }

    $obj | Add-Member -MemberType ScriptMethod -Name PushAlbums -Value {
        param([object[]]$Items, [scriptblock]$OnItemDone)
        $base = $this.Config.MusicDownloadPath
        $cap  = [int]$this.Config['MaxAlbumDisambiguation']
        if ($cap -lt 1) { $cap = 20 }
        # Probed only when an item asks for the temp-and-rename path, so a Ship pass without
        # TempLeaf (every pre-2.31.0 caller, every test fake) opens no extra session. A
        # destination that cannot run the probe ships the pre-2.31.0 way; Ship says so.
        $shellRename = $false
        $wantsTemp = (@(@($Items) | Where-Object {
            $_.PSObject.Properties['TempLeaf'] -and -not [string]::IsNullOrWhiteSpace([string]$_.TempLeaf) }).Count -gt 0)
        if ($wantsTemp) { try { $shellRename = [bool]$this.SupportsClaims() } catch { $shellRename = $false } }
        foreach ($i in @($Items)) {
            # PARENTS ONLY -- RemoteAncestors includes the leaf, and the leaf is no longer
            # ours to assume: Get-PnPushWork picks it, because the preferred one may be
            # held by a different release under the same Artist\Album.
            $anc     = @($this.RemoteAncestors($base, $i.RelPath))
            $parents = if ($anc.Count -gt 1) { @($anc[0..($anc.Count - 2)]) } else { @() }

            $i | Add-Member -NotePropertyName Remote            -NotePropertyValue ($this.ToRemote($base, $i.RelPath)) -Force
            $i | Add-Member -NotePropertyName Ancestors         -NotePropertyValue $parents -Force
            $i | Add-Member -NotePropertyName AudioExtensions   -NotePropertyValue (Get-PnAudioExtension) -Force
            $i | Add-Member -NotePropertyName MaxDisambiguation -NotePropertyValue $cap -Force
            $i | Add-Member -NotePropertyName UseShellRename    -NotePropertyValue ([bool]$shellRename) -Force
            # The keep-alive as a template, for the worker runspace (see Get-PnPushWork).
            $i | Add-Member -NotePropertyName ShellWrap         -NotePropertyValue (Get-PnKeepAliveCommand -Body '@@PN_BODY@@' -TickSeconds (Get-PnKeepAliveSeconds -Config $this.Config)) -Force
        }
        return Invoke-PnParallelTransfer -Config $this.Config -Items $Items `
                   -OnItemDone $OnItemDone -Work (Get-PnPushWork)
    }

    # Deletes a whole batch of albums in one shell command, and reports per album.
    #
    # The per-album method below is one RemoveFiles plus one FileExists -- two round trips
    # each, measured against a real server at 0.93s per album, 76.6s for an 82-album batch
    # against 20.2s of actual transfer. It was the slowest thing Pull did.
    #
    # `rm -rf` on a remote server, built from manifest paths, so the ORDER here matters:
    # every key is checked before any command is composed, and one bad key sends the whole
    # batch down the per-album path rather than composing a command around it. Quoting
    # alone would not save us -- a correctly quoted '../../etc' is still '../../etc'.
    #
    # Verdicts come back BY INDEX. Parsing the path out of the reply would break on an
    # album name containing the separator or a newline, and this is the one place where
    # misreading "still there" as "deleted" loses the album silently.
    $obj | Add-Member -MemberType ScriptMethod -Name RemoveRemoteAlbums -Value {
        param([string[]]$RelPaths)

        $out  = @{}
        $rels = @(@($RelPaths) | Where-Object { -not [string]::IsNullOrWhiteSpace($_) })
        if ($rels.Count -eq 0) { return $out }

        $fallback = {
            param($keys)
            foreach ($k in @($keys)) {
                $v = $false
                try { $v = $this.RemoveRemoteAlbum($k) } catch { $v = $false }
                $out[$k] = $v
            }
        }

        # No shell here, or a key that must never be composed into one.
        $unsafe = @($rels | Where-Object { -not (Test-PnSafeRelPath -RelPath $_) })
        if ($this.NoRemoteShell -or $unsafe.Count -gt 0) {
            & $fallback $rels
            return $out
        }

        $base = ([string]$this.Config.CompletedPath).TrimEnd('/')
        $s    = $this.ScanSession
        $own  = ($null -eq $s)
        if ($own) { $s = $this.OpenSession() }
        try {
            # 40 at a time keeps the command a few KB rather than tens of KB.
            foreach ($chunk in (Split-PnBatch -Items $rels -Size 40)) {
                $quoted = @(@($chunk) | ForEach-Object {
                    $p = $base + '/' + ($_ -replace '\\', '/')
                    "'" + ($p -replace "'", "'\''") + "'"
                })
                $list = $quoted -join ' '

                # Single-quoted on the PowerShell side so $p and $((i+1)) reach the shell
                # intact rather than being interpolated here.
                $cmd = "rm -rf -- $list 2>/dev/null; i=0; for p in $list" +
                       '; do i=$((i+1)); if [ -e "$p" ]; then echo "LEFT|$i"; else echo "GONE|$i"; fi; done'

                $seen = @{}
                try {
                    $r = Invoke-PnShellCommand -Session $s -Command $cmd
                    foreach ($line in ([string]$r.Output -split "`r?`n")) {
                        if ($line -notmatch '^(GONE|LEFT)\|(\d+)$') { continue }
                        $idx = [int]$Matches[2] - 1
                        if ($idx -lt 0 -or $idx -ge @($chunk).Count) { continue }
                        $seen[@($chunk)[$idx]] = ($Matches[1] -eq 'GONE')
                    }
                }
                catch { $seen = @{} }

                foreach ($k in @($chunk)) {
                    if ($seen.ContainsKey($k)) { $out[$k] = $seen[$k]; continue }
                    # Never assume. Anything the reply did not cover is re-checked the slow
                    # way, because a missing verdict read as success loses the album.
                    & $fallback @($k)
                }
            }
            return $out
        }
        finally { if ($own) { $s.Dispose() } }
    }

    # The per-album delete, still used on its own and as the batch method's fallback.
    # Pull pins the scan session around its delete loop, so unpinned a 180-album batch
    # spent 180 handshakes here with nothing on the progress bar.
    $obj | Add-Member -MemberType ScriptMethod -Name RemoveRemoteAlbum -Value {
        param([string]$RelPath)
        $s   = $this.ScanSession
        $own = ($null -eq $s)
        if ($own) { $s = $this.OpenSession() }
        try {
            $remote = $this.ToRemote($this.Config.CompletedPath, $RelPath)

            # RemoveFiles takes a file MASK, not a literal path, and '[2019]' is a
            # character set in WinSCP's mask syntax. An unescaped bracketed album name
            # therefore matches nothing and the delete silently removes NOTHING -- while
            # GetFiles("$remote/*") works, because there the mask component is '*' and the
            # directory part is literal. Measured against a real server 2026-08-23: the
            # album stayed in CompletedPath and was reprocessed on the next tick.
            #
            # EscapeFileMask escapes only the final component, which is exactly the part
            # treated as a mask -- verified for a bracketed parent directory too.
            $s.RemoveFiles([WinSCP.RemotePath]::EscapeFileMask($remote)) | Out-Null

            # FileExists takes a literal path, so the unescaped form is correct here.
            return (-not $s.FileExists($remote))
        }
        finally { if ($own) { $s.Dispose() } }
    }

    $obj | Add-Member -MemberType ScriptMethod -Name BeginSourceScan -Value {
        if ($null -eq $this.ScanSession) { $this.ScanSession = $this.OpenSession() }
    }

    $obj | Add-Member -MemberType ScriptMethod -Name EndSourceScan -Value {
        if ($null -ne $this.ScanSession) {
            $this.ScanSession.Dispose()
            $this.ScanSession = $null
        }
    }

    $obj | Add-Member -MemberType ScriptMethod -Name ListRemoteChildren -Value {
        param([string]$RelPath)
        $s   = $this.ScanSession
        $own = ($null -eq $s)
        if ($own) { $s = $this.OpenSession() }
        try {
            $remote = $this.Config.CompletedPath
            if (-not [string]::IsNullOrEmpty($RelPath)) {
                $remote = $this.ToRemote($this.Config.CompletedPath, $RelPath)
            }
            return @($s.ListDirectory($remote).Files |
                     Where-Object { $_.Name -ne '.' -and $_.Name -ne '..' } |
                     ForEach-Object { [PSCustomObject]@{ Name = $_.Name; IsDirectory = $_.IsDirectory } })
        }
        finally { if ($own) { $s.Dispose() } }
    }

    $obj | Add-Member -MemberType ScriptMethod -Name RemoveRemoteDirectory -Value {
        param([string]$RelPath)
        if ([string]::IsNullOrEmpty($RelPath)) { return $false }
        $s   = $this.ScanSession
        $own = ($null -eq $s)
        if ($own) { $s = $this.OpenSession() }
        try {
            $remote = $this.ToRemote($this.Config.CompletedPath, $RelPath)

            # RemoveFiles, and it is RECURSIVE. That is not the primitive this wants -- the
            # local side gets an OS-level refusal from Directory.Delete -- but the WinSCP
            # .NET API offers nothing better: RemoveFile takes a literal path and THROWS
            # when that path is a directory ("The method removes files only"), and there is
            # no non-recursive rmdir. So the caller's emptiness check is the only guard, and
            # it is re-done immediately before this call for that reason.
            #
            # EscapeFileMask because RemoveFiles takes a MASK: a bracketed name is a
            # character set that matches nothing. Same trap as RemoveRemoteAlbum.
            $s.RemoveFiles([WinSCP.RemotePath]::EscapeFileMask($remote)) | Out-Null
            return (-not $s.FileExists($remote))
        }
        catch { return $false }
        finally { if ($own) { $s.Dispose() } }
    }

    $obj | Add-Member -MemberType ScriptMethod -Name PushAlbum -Value {
        # Refusals name themselves through LastRefusal -- see PullAlbum above for why the
        # bool return stays and why this seam was the one that never got the 2026-08-27
        # treatment. The direction is mirrored here: the LOCAL files are the truth and the
        # REMOTE listing is what has to match, because this is the sending half.
        param([string]$LocalDir, [string]$RelPath)
        $this.LastRefusal = ''
        $s = $this.OpenSession()
        try {
            $remote = $this.ToRemote($this.Config.MusicDownloadPath, $RelPath)
            foreach ($level in $this.RemoteAncestors($this.Config.MusicDownloadPath, $RelPath)) {
                if (-not $s.FileExists($level)) { $s.CreateDirectory($level) | Out-Null }
            }
            $r = $s.PutFiles((Join-Path $LocalDir '*'), "$remote/")
            if (-not $r.IsSuccess) {
                $detail = ''
                try { $detail = (@($r.Failures | ForEach-Object { $_.Message }) -join '; ') } catch { }
                if ([string]::IsNullOrWhiteSpace($detail)) { $detail = 'no detail reported' }
                $this.LastRefusal = "PutFiles failed: $detail"
                return $false
            }
            $remoteFiles = @($s.ListDirectory($remote).Files | Where-Object { -not $_.IsDirectory })
            $localFiles  = @(Get-ChildItem -LiteralPath $LocalDir -File)
            if ($remoteFiles.Count -ne $localFiles.Count) {
                $this.LastRefusal = "sent $($localFiles.Count) file(s), the destination lists $($remoteFiles.Count)"
                return $false
            }
            $remoteByName = @{}
            foreach ($f in $remoteFiles) { $remoteByName[$f.Name] = $f.Length }
            foreach ($f in $localFiles) {
                if (-not $remoteByName.ContainsKey($f.Name)) {
                    $this.LastRefusal = "'$($f.Name)' is not at the destination after the push"
                    return $false
                }
                if ($remoteByName[$f.Name] -ne $f.Length) {
                    $this.LastRefusal = "'$($f.Name)' is $($f.Length) byte(s) locally, $($remoteByName[$f.Name]) at the destination"
                    return $false
                }
            }
            return $true
        }
        finally { $s.Dispose() }
    }

    # --- claims (docs/superpowers/specs/2026-09-13-pn-parallel-pipeline-claims-design.md) ---
    # Every method follows the scan-pin idiom: use the pinned session if there is one, else
    # open and dispose its own. The TOUCH uses a session of its own, because it runs from
    # the transfer pool's wait loop while the pool's workers hold theirs and Pull must not
    # pin ScanSession around PullAlbums (Phases.Tests.ps1 pins that pair to one per phase).
    $obj | Add-Member -MemberType NoteProperty -Name ClaimCapable -Value $null
    $obj | Add-Member -MemberType NoteProperty -Name TouchSession -Value $null

    $obj | Add-Member -MemberType ScriptMethod -Name WithClaimSession -Value {
        param([scriptblock]$Body)
        $s = $this.ScanSession
        $own = ($null -eq $s)
        if ($own) { $s = $this.OpenSession() }
        try { return (& $Body $s ([string]$this.Config.CompletedPath)) }
        finally { if ($own) { $s.Dispose() } }
    }

    # WHY the last probe got no answer, one line, '' once one answers. An outage is not a
    # verdict, but it has a cause -- a refused key, a host-key mismatch, a shell channel the
    # server will not open -- and Invoke-PnClaimMaintenance puts it in the refusal line.
    # Dropped whole, all of those logged the same "got no answer" (2026-09-30).
    $obj | Add-Member -MemberType NoteProperty -Name ClaimProbeFault -Value ''

    # NOT gated on NoRemoteShell. That flag is the LISTING's verdict about find -printf and
    # awk; claims need other tools and this probe asks for exactly those. Gated, one session
    # the host dropped during a listing refused every claim route until the watcher restarted
    # -- both pipelines' Pulls on a storagebox they had just claimed from (2026-09-30).
    $obj | Add-Member -MemberType ScriptMethod -Name SupportsClaims -Value {
        if ($null -ne $this.ClaimCapable) { return [bool]$this.ClaimCapable }
        try {
            $text = $this.WithClaimSession({ param($s, $root) Invoke-PnRemoteText -Session $s -Command (Get-PnClaimCapabilityCommand) })
        }
        catch {
            # an outage is not a verdict about the server; ask again next time
            # Each ScriptMethod hop (WithClaimSession, OpenSession, ExecuteCommand) wraps the
            # real error in 'Exception calling "X" with "n" argument(s)'. Peel those off -- by
            # that text, not by type: a hop through a function arrives as a RuntimeException.
            $e = $_.Exception
            while ($null -ne $e.InnerException -and $e.Message -like 'Exception calling "*') { $e = $e.InnerException }
            $this.ClaimProbeFault = ConvertTo-PnProbeFaultText -Text $e.Message
            return $false
        }
        if ($text -notmatch 'PN_CAP_DONE') {
            $quoted = ConvertTo-PnProbeFaultText -Text $text
            if ($quoted) { $this.ClaimProbeFault = "the reply carried no PN_CAP_DONE: '$quoted'" }
            else { $this.ClaimProbeFault = 'the reply was empty' }
            return $false
        }
        $this.ClaimProbeFault = ''
        $this.ClaimCapable = ($text -match 'PN_CLAIM_CAP_OK')
        return [bool]$this.ClaimCapable
    }

    $obj | Add-Member -MemberType ScriptMethod -Name ClaimAlbums -Value {
        param([string]$Name, [string]$Token, [string]$BatchId, [object[]]$Items)
        return $this.WithClaimSession({ param($s, $root)
            Invoke-PnRemoteClaim -Session $s -Root $root -Name $Name -Token $Token -BatchId $BatchId -Items $Items })
    }

    $obj | Add-Member -MemberType ScriptMethod -Name SlotStates -Value {
        param([string]$Name, [string]$BatchId, [object[]]$Items)
        return $this.WithClaimSession({ param($s, $root)
            Invoke-PnRemoteSlotState -Session $s -Root $root -Name $Name -BatchId $BatchId -Items $Items })
    }

    $obj | Add-Member -MemberType ScriptMethod -Name CommitAlbums -Value {
        param([string]$Name, [string]$BatchId, [string[]]$Slots)
        return $this.WithClaimSession({ param($s, $root)
            Invoke-PnRemoteIndexed -Session $s -Slots $Slots `
                -Allowed @('COMMITTED', 'COMMITTED_LEFT', 'ALREADY', 'FAILED', 'CEDED') `
                -Build { param($x) Get-PnCommitCommand -Root $root -Name $Name -BatchId $BatchId -Slots $x } })
    }

    $obj | Add-Member -MemberType ScriptMethod -Name ReleaseAlbums -Value {
        param([string]$Name, [string]$BatchId, [string[]]$Slots, [int]$Cap)
        return $this.WithClaimSession({ param($s, $root)
            Invoke-PnRemoteIndexed -Session $s -Slots $Slots -Objects `
                -Allowed @('RELEASED', 'GONE', 'STUCK', 'NOREL') `
                -Build { param($x) Get-PnReleaseCommand -Root $root -Name $Name -BatchId $BatchId -Slots $x -Cap $Cap } })
    }

    $obj | Add-Member -MemberType ScriptMethod -Name FailAlbums -Value {
        param([string]$Name, [string]$BatchId, [string[]]$Slots)
        return $this.WithClaimSession({ param($s, $root)
            Invoke-PnRemoteIndexed -Session $s -Slots $Slots -Objects `
                -Allowed @('MOVED', 'FAILED', 'GONE') `
                -Build { param($x) Get-PnFailCommand -Root $root -Name $Name -BatchId $BatchId -Slots $x } })
    }

    $obj | Add-Member -MemberType ScriptMethod -Name ListClaims -Value {
        return $this.WithClaimSession({ param($s, $root)
            ConvertFrom-PnClaimListing -Output (Invoke-PnRemoteTextSafe -Session $s -Command (Get-PnClaimListCommand -Root $root)) })
    }

    $obj | Add-Member -MemberType ScriptMethod -Name ReapBatch -Value {
        param([string]$Other, [string]$BatchId, [int]$Minutes, [int]$ExpireMinutes, [int]$Cap, [bool]$Force)
        return $this.WithClaimSession({ param($s, $root)
            Invoke-PnRemoteReap -Session $s -Root $root -Other $Other -BatchId $BatchId -Minutes $Minutes `
                -ExpireMinutes $ExpireMinutes -Cap $Cap -Force $Force })
    }

    $obj | Add-Member -MemberType ScriptMethod -Name ReconcileOwn -Value {
        param([string]$Name, [string]$Token, [int]$Cap)
        return $this.WithClaimSession({ param($s, $root)
            Invoke-PnRemoteReconcile -Session $s -Root $root -Name $Name -Token $Token -Cap $Cap })
    }

    $obj | Add-Member -MemberType ScriptMethod -Name ExpireFailed -Value {
        param([int]$Days)
        return $this.WithClaimSession({ param($s, $root) Invoke-PnRemoteExpireFailed -Session $s -Root $root -Days $Days })
    }

    $obj | Add-Member -MemberType ScriptMethod -Name ExpireOwner -Value {
        param([string]$Other, [int]$Minutes, [bool]$Force)
        return $this.WithClaimSession({ param($s, $root)
            (Invoke-PnRemoteTextSafe -Session $s -Command (Get-PnExpireOwnerCommand -Root $root -Other $Other -Minutes $Minutes -Force:$Force)) -match 'OWNER_EXPIRED' })
    }

    $obj | Add-Member -MemberType ScriptMethod -Name TouchClaim -Value {
        param([string]$Name, [string]$BatchId)
        try {
            if ($null -eq $this.TouchSession) { $this.TouchSession = $this.OpenSession() }
            $text = Invoke-PnRemoteText -Session $this.TouchSession -Command (Get-PnTouchCommand -Root ([string]$this.Config.CompletedPath) -Name $Name -BatchId $BatchId)
            return ($text -match 'PN_TOUCHED')
        }
        catch {
            # A touch that fails costs, at worst, wasted transfer (spec I5). Never throw into
            # the pool's wait loop; drop the session so the next touch reconnects.
            try { if ($null -ne $this.TouchSession) { $this.TouchSession.Dispose() } } catch { }
            $this.TouchSession = $null
            return $false
        }
    }

    $obj | Add-Member -MemberType ScriptMethod -Name EndTouch -Value {
        if ($null -ne $this.TouchSession) {
            try { $this.TouchSession.Dispose() } catch { }
            $this.TouchSession = $null
        }
    }

    $obj | Add-Member -MemberType ScriptMethod -Name CleanClaimBatch -Value {
        param([string]$Name, [string]$BatchId, [string[]]$Done, [string[]]$Keep, [int]$Cap)
        return $this.WithClaimSession({ param($s, $root)
            Invoke-PnRemoteCleanup -Session $s -Root $root -Name $Name -BatchId $BatchId -Done @($Done) -Keep @($Keep) -Cap $Cap })
    }

    # --- ship temporaries (claims spec Part B, 6.3) ---
    $obj | Add-Member -MemberType ScriptMethod -Name RemoveShipTemp -Value {
        param([string]$RelPath, [string]$TempLeaf)
        $remote = $this.ToRemote($this.Config.MusicDownloadPath, $RelPath)
        $temp = $remote.Substring(0, $remote.LastIndexOf('/')) + '/' + $TempLeaf
        $s = $this.OpenSession()
        try {
            if (-not $s.FileExists($temp)) { return $true }
            # A MASK, not a path: an album name with brackets would otherwise delete nothing.
            $s.RemoveFiles([WinSCP.RemotePath]::EscapeFileMask($temp)) | Out-Null
            return (-not $s.FileExists($temp))
        }
        catch { return $false }
        finally { $s.Dispose() }
    }

    $obj | Add-Member -MemberType ScriptMethod -Name SweepShipTemps -Value {
        param([string]$PipelineName, [string]$Token)
        $s = $this.OpenSession()
        try {
            $out = [string](Invoke-PnShellCommand -Session $s -Command (Get-PnShipSweepCommand -Root ([string]$this.Config.MusicDownloadPath) -PipelineName $PipelineName -Token $Token)).Output
            return @($out -split "`r?`n" | Where-Object { $_ -match '/\.pn-ship\+' }).Count
        }
        finally { $s.Dispose() }
    }

    return $obj
}
