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
        if (-not (Test-Path -LiteralPath $root)) { return @() }
        return @(Get-ChildItem -LiteralPath $root -Directory -ErrorAction SilentlyContinue |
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
        param([object[]]$Items, [scriptblock]$OnItemDone)
        $out = New-Object System.Collections.ArrayList
        $n = 0; $total = @($Items).Count
        foreach ($i in @($Items)) {
            $ok = $false
            try { $ok = $this.PullAlbum($i.RelPath, $i.LocalDir) } catch { $ok = $false }
            [void]$out.Add([PSCustomObject]@{ RelPath = $i.RelPath; Success = $ok })
            $n++
            if ($OnItemDone) { try { & $OnItemDone $n $total $i $ok } catch { } }
        }
        return @($out)
    }

    $obj | Add-Member -MemberType ScriptMethod -Name PushAlbums -Value {
        param([object[]]$Items, [scriptblock]$OnItemDone)
        $out = New-Object System.Collections.ArrayList
        $n = 0; $total = @($Items).Count
        foreach ($i in @($Items)) {
            $ok = $false
            try { $ok = $this.PushAlbum($i.LocalDir, $i.RelPath) } catch { $ok = $false }
            [void]$out.Add([PSCustomObject]@{ RelPath = $i.RelPath; Success = $ok })
            $n++
            if ($OnItemDone) { try { & $OnItemDone $n $total $i $ok } catch { } }
        }
        return @($out)
    }

    $obj | Add-Member -MemberType ScriptMethod -Name RemoveRemoteAlbum -Value {
        param([string]$RelPath)
        $src = [System.IO.Path]::Combine($this.Config.LocalCompletedRoot, $RelPath)
        if (-not (Test-Path -LiteralPath $src)) { return $true }
        Remove-Item -LiteralPath $src -Recurse -Force
        return (-not (Test-Path -LiteralPath $src))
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
        try { [System.IO.Directory]::Delete($p, $false) } catch { return $false }
        return (-not (Test-Path -LiteralPath $p))
    }

    $obj | Add-Member -MemberType ScriptMethod -Name PushAlbum -Value {
        param([string]$LocalDir, [string]$RelPath)
        $dst = [System.IO.Path]::Combine($this.Config.LocalMusicDownloadRoot, $RelPath)
        Copy-PnDirectoryFile -SourcePath $LocalDir -DestinationPath $dst
        return (Test-PnCopyVerified -SourcePath $LocalDir -DestinationPath $dst)
    }

    return $obj
}

function Invoke-PnParallelTransfer {
    <#
        Runs one WinSCP Session per worker, in its own runspace, over a list of items.

        WinSCP's .NET assembly has no parallel-transfer option and a Session is not
        thread-safe, so concurrency means several Sessions. Measured on the deployment
        link 2026-08-23: 200MB took 40.0s through one session (5.0 MB/s) and 8.5s through
        eight (23.4 MB/s) -- 4.7x, because a single stream does not fill the pipe. On a
        slower link it buys nothing; the probe is Measure-PnTransfer.ps1.

        Only the byte movement runs here. Attempt counters, quarantine, the remote delete,
        manifest status and the log all stay on the caller's thread -- they append to
        shared files and rewrite manifest.json, and concurrent writers would interleave or
        corrupt them.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][AllowEmptyCollection()][object[]]$Items,
        [Parameter(Mandatory)][scriptblock]$Work,
        # Called on THIS thread as each item lands, with (done, total, item, success).
        # Optional, so callers that only want the results are unaffected. It runs on the
        # calling thread deliberately: all bookkeeping in this pipeline stays off the
        # workers, because the log and manifest.json are shared files that concurrent
        # writers corrupt.
        [scriptblock]$OnItemDone
    )

    if (@($Items).Count -eq 0) { return @() }

    $workers = [int]$Config['TransferWorkers']
    if ($workers -le 0) { $workers = 8 }

    $dll  = Resolve-PnWinScpDll -Config $Config
    $spec = Get-PnSessionSpec   -Config $Config

    $pool = [RunspaceFactory]::CreateRunspacePool(1, $workers)
    $pool.Open()
    try {
        $running = @()
        foreach ($item in @($Items)) {
            $ps = [PowerShell]::Create()
            $ps.RunspacePool = $pool
            [void]$ps.AddScript($Work).AddArgument($dll).AddArgument($spec).AddArgument($item)
            $running += [PSCustomObject]@{ Item = $item; Ps = $ps; Handle = $ps.BeginInvoke() }
        }

        # Collect by POLLING for completion rather than EndInvoke-ing in submission order.
        #
        # The in-order wait was correct but blind: EndInvoke on a slow first item blocks
        # until it returns, so every fast item queued behind it is invisible until then
        # and they all appear at once. Polling reports each item at the moment it
        # actually lands, which is what makes in-flight progress possible at all.
        #
        # Results are still one per item. Order is completion order now, not submission
        # order, which is safe: both callers index them by RelPath into a hashtable.
        $out     = New-Object System.Collections.ArrayList
        $pending = [System.Collections.ArrayList]@($running)
        $total   = @($running).Count
        $done    = 0

        while ($pending.Count -gt 0) {
            $landed = @($pending | Where-Object { $_.Handle.IsCompleted })

            foreach ($r in $landed) {
                $ok = $false
                try   { $ok = [bool](@($r.Ps.EndInvoke($r.Handle)) | Select-Object -Last 1) }
                catch { $ok = $false }
                finally { $r.Ps.Dispose() }

                [void]$out.Add([PSCustomObject]@{ RelPath = $r.Item.RelPath; Success = $ok })
                $pending.Remove($r)
                $done++

                if ($OnItemDone) {
                    # A reporting fault must never sink a transfer that is working.
                    try { & $OnItemDone $done $total $r.Item $ok }
                    catch { Write-Verbose "progress callback failed: $($_.Exception.Message)" }
                }
            }

            if ($pending.Count -gt 0 -and $landed.Count -eq 0) { Start-Sleep -Milliseconds 200 }
        }
        return @($out)
    }
    finally { $pool.Close(); $pool.Dispose() }
}

function New-PnWinScpTransfer {
    param([Parameter(Mandatory)][hashtable]$Config)

    # Validate at construction, which the watcher does at startup: a bad connection must
    # surface before any album has been pulled and deleted from /completed. This is pure
    # checking -- it does not need the WinSCP assembly or a reachable server.
    Assert-PnConnectionConfig -Config $Config

    $obj = [PSCustomObject]@{ Config = $Config }

    # One session serves both directions: the Download Server hosts CompletedPath
    # and MusicDownloadPath alike.
    $obj | Add-Member -MemberType ScriptMethod -Name OpenSession -Value {
        # Load BEFORE naming the type: New-Object resolves WinSCP.Session as it runs,
        # not after its arguments are evaluated.
        Import-PnWinScpAssembly -Config $this.Config
        $opts    = New-PnSessionOptions -Config $this.Config
        $session = New-Object WinSCP.Session
        $session.Open($opts)
        return $session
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
                    if ($f.IsDirectory) { $stack.Push("$dir/$($f.Name)"); continue }
                    $bytes += [long]$f.Length
                    if ($f.LastWriteTime -gt $newest) { $newest = $f.LastWriteTime }
                    if ($exts -contains ([IO.Path]::GetExtension($f.Name).ToLower())) { $tracks++ }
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

    $obj | Add-Member -MemberType ScriptMethod -Name ListUnitNames -Value {
        $s = $this.OpenSession()
        try {
            return @($s.ListDirectory($this.Config.CompletedPath).Files |
                     Where-Object { $_.IsDirectory -and $_.Name -ne '.' -and $_.Name -ne '..' } |
                     ForEach-Object { $_.Name })
        }
        finally { $s.Dispose() }
    }

    $obj | Add-Member -MemberType ScriptMethod -Name ListUnitAlbums -Value {
        param([string]$Name)
        $s = $this.OpenSession()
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
                    if ($exts -contains ([IO.Path]::GetExtension($f.Name).ToLower())) { $tracks++ }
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
        finally { $s.Dispose() }
    }

    $obj | Add-Member -MemberType ScriptMethod -Name PullAlbum -Value {
        param([string]$RelPath, [string]$LocalDir)
        $s = $this.OpenSession()
        try {
            if (-not (Test-Path -LiteralPath $LocalDir)) {
                New-Item -ItemType Directory -Path $LocalDir -Force | Out-Null
            }
            $remote = $this.ToRemote($this.Config.CompletedPath, $RelPath)
            $r = $s.GetFiles("$remote/*", (Join-Path $LocalDir '*'))
            if (-not $r.IsSuccess) { return $false }
            # Verify against the remote listing: same names, same sizes.
            $remoteFiles = @($s.ListDirectory($remote).Files | Where-Object { -not $_.IsDirectory })
            $localFiles  = @(Get-ChildItem -LiteralPath $LocalDir -File)
            if ($remoteFiles.Count -ne $localFiles.Count) { return $false }
            $localByName = @{}
            foreach ($f in $localFiles) { $localByName[$f.Name] = $f.Length }
            foreach ($f in $remoteFiles) {
                if (-not $localByName.ContainsKey($f.Name)) { return $false }
                if ($localByName[$f.Name] -ne $f.Length)    { return $false }
            }
            return $true
        }
        finally { $s.Dispose() }
    }

    $obj | Add-Member -MemberType ScriptMethod -Name PullAlbums -Value {
        param([object[]]$Items, [scriptblock]$OnItemDone)
        $base = $this.Config.CompletedPath
        foreach ($i in @($Items)) {
            $i | Add-Member -NotePropertyName Remote -NotePropertyValue ($this.ToRemote($base, $i.RelPath)) -Force
        }
        return Invoke-PnParallelTransfer -Config $this.Config -Items $Items -OnItemDone $OnItemDone -Work {
            param($Dll, $Spec, $Item)
            Add-Type -Path $Dll
            if ($Spec.ContainsKey('SavedSession')) { $o = [WinSCP.SessionOptions]::Parse($Spec.SavedSession) }
            else {
                $o = New-Object WinSCP.SessionOptions
                foreach ($kv in $Spec.GetEnumerator()) {
                    if ($kv.Key -eq 'Protocol') { $o.Protocol = [WinSCP.Protocol]::$($kv.Value) }
                    else { $o.$($kv.Key) = $kv.Value }
                }
            }
            $s = New-Object WinSCP.Session
            try {
                $s.Open($o)
                if (-not (Test-Path -LiteralPath $Item.LocalDir)) {
                    New-Item -ItemType Directory -Path $Item.LocalDir -Force | Out-Null
                }
                $r = $s.GetFiles("$($Item.Remote)/*", (Join-Path $Item.LocalDir '*'))
                if (-not $r.IsSuccess) { return $false }

                $remoteFiles = @($s.ListDirectory($Item.Remote).Files | Where-Object { -not $_.IsDirectory })
                $localFiles  = @(Get-ChildItem -LiteralPath $Item.LocalDir -File)
                if ($remoteFiles.Count -ne $localFiles.Count) { return $false }
                $byName = @{}
                foreach ($f in $localFiles) { $byName[$f.Name] = $f.Length }
                foreach ($f in $remoteFiles) {
                    if (-not $byName.ContainsKey($f.Name)) { return $false }
                    if ($byName[$f.Name] -ne $f.Length)    { return $false }
                }
                return $true
            }
            catch { return $false }
            finally { $s.Dispose() }
        }
    }

    $obj | Add-Member -MemberType ScriptMethod -Name PushAlbums -Value {
        param([object[]]$Items, [scriptblock]$OnItemDone)
        $base = $this.Config.MusicDownloadPath
        foreach ($i in @($Items)) {
            $i | Add-Member -NotePropertyName Remote    -NotePropertyValue ($this.ToRemote($base, $i.RelPath)) -Force
            $i | Add-Member -NotePropertyName Ancestors -NotePropertyValue ($this.RemoteAncestors($base, $i.RelPath)) -Force
        }
        return Invoke-PnParallelTransfer -Config $this.Config -Items $Items -OnItemDone $OnItemDone -Work {
            param($Dll, $Spec, $Item)
            Add-Type -Path $Dll
            if ($Spec.ContainsKey('SavedSession')) { $o = [WinSCP.SessionOptions]::Parse($Spec.SavedSession) }
            else {
                $o = New-Object WinSCP.SessionOptions
                foreach ($kv in $Spec.GetEnumerator()) {
                    if ($kv.Key -eq 'Protocol') { $o.Protocol = [WinSCP.Protocol]::$($kv.Value) }
                    else { $o.$($kv.Key) = $kv.Value }
                }
            }
            $s = New-Object WinSCP.Session
            try {
                $s.Open($o)
                # Two workers shipping siblings both see the artist directory missing and
                # both try to create it; the loser throws. Tolerate it and re-check.
                foreach ($level in @($Item.Ancestors)) {
                    if (-not $s.FileExists($level)) {
                        try { $s.CreateDirectory($level) | Out-Null } catch { }
                        if (-not $s.FileExists($level)) { return $false }
                    }
                }
                $r = $s.PutFiles((Join-Path $Item.LocalDir '*'), "$($Item.Remote)/")
                if (-not $r.IsSuccess) { return $false }

                $remoteFiles = @($s.ListDirectory($Item.Remote).Files | Where-Object { -not $_.IsDirectory })
                $localFiles  = @(Get-ChildItem -LiteralPath $Item.LocalDir -File)
                if ($remoteFiles.Count -ne $localFiles.Count) { return $false }
                $byName = @{}
                foreach ($f in $remoteFiles) { $byName[$f.Name] = $f.Length }
                foreach ($f in $localFiles) {
                    if (-not $byName.ContainsKey($f.Name)) { return $false }
                    if ($byName[$f.Name] -ne $f.Length)    { return $false }
                }
                return $true
            }
            catch { return $false }
            finally { $s.Dispose() }
        }
    }

    $obj | Add-Member -MemberType ScriptMethod -Name RemoveRemoteAlbum -Value {
        param([string]$RelPath)
        $s = $this.OpenSession()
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
        finally { $s.Dispose() }
    }

    # The sweep makes one small call per directory, and OpenSession builds a whole new SSH
    # session each time. Pinning one for the duration turns a handshake per directory into
    # a handshake per sweep.
    $obj | Add-Member -MemberType NoteProperty -Name ScanSession -Value $null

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
        param([string]$LocalDir, [string]$RelPath)
        $s = $this.OpenSession()
        try {
            $remote = $this.ToRemote($this.Config.MusicDownloadPath, $RelPath)
            foreach ($level in $this.RemoteAncestors($this.Config.MusicDownloadPath, $RelPath)) {
                if (-not $s.FileExists($level)) { $s.CreateDirectory($level) | Out-Null }
            }
            $r = $s.PutFiles((Join-Path $LocalDir '*'), "$remote/")
            if (-not $r.IsSuccess) { return $false }
            $remoteFiles = @($s.ListDirectory($remote).Files | Where-Object { -not $_.IsDirectory })
            $localFiles  = @(Get-ChildItem -LiteralPath $LocalDir -File)
            if ($remoteFiles.Count -ne $localFiles.Count) { return $false }
            $remoteByName = @{}
            foreach ($f in $remoteFiles) { $remoteByName[$f.Name] = $f.Length }
            foreach ($f in $localFiles) {
                if (-not $remoteByName.ContainsKey($f.Name)) { return $false }
                if ($remoteByName[$f.Name] -ne $f.Length)    { return $false }
            }
            return $true
        }
        finally { $s.Dispose() }
    }

    return $obj
}
