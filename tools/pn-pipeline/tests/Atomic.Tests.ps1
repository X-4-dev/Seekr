<#
    `Private\Atomic.ps1` had NO dedicated tests and NO mutations, and it is the most
    widely depended-on file in the module: `Write-PnFileAtomic` is called from twelve
    files and `Read-PnFileWithRetry` from ten. Every piece of state this pipeline keeps --
    manifests, budget, heartbeat, progress, quarantine, claims -- passes through it.

    Four test files touch it incidentally (StateFileTorn, Concurrency, DrainMode,
    Heartbeat) but none pins its contract, so nothing said whether those incidental tests
    would notice it breaking. That is the gap this closes.

    ITS DOCSTRINGS ARE A LIST OF MEASURED CLAIMS, and each claim below is one of them.
    They were paid for -- 863 of 8782 reads failing, 469 of 2737 writes failing, 40 of
    1030 reads returning $null, 48 of ~4950 reads reporting "there is no batch" -- so the
    tests name the measurement they protect rather than merely asserting a value.

    THE ONE CONTRACT THAT MATTERS MOST is Read-PnFileWithRetry's: a file that is there but
    unreadable must THROW, never return $null. Get-PnActiveManifest reads $null as "no
    batch is running", and the watcher then assembles a second batch on top of a live one.
#>
BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Initialize-PnNativeMove' {
    It 'short-circuits on the already-compiled type rather than calling Add-Type again' {
        # The type is added to the AppDomain and can never be removed, so once anything
        # in this process has compiled it the short circuit is the only path left. Clear
        # the CACHE only, and make a recompile fatal.
        $r = InModuleScope PnPipeline {
            $null = Initialize-PnNativeMove          # guarantee the type exists
            $script:PnNativeMoveReady = $null        # clear the cache, not the type
            Mock Add-Type { throw 'Initialize-PnNativeMove recompiled an existing type' }
            $first  = Initialize-PnNativeMove
            $second = Initialize-PnNativeMove
            [PSCustomObject]@{ First = $first; Second = $second }
        }
        $r.First  | Should -BeTrue
        $r.Second | Should -BeTrue
    }

    It 'returns a cached FALSE without re-probing the type' {
        # The cache check precedes the type check on purpose: a host that could not
        # compile must not be asked again on every write. If those two tests were
        # reordered a cached $false would be overwritten by the type probe.
        $r = InModuleScope PnPipeline {
            $null = Initialize-PnNativeMove
            $script:PnNativeMoveReady = $false
            $v = Initialize-PnNativeMove
            # Leave the module as we found it for every later test in the run.
            $script:PnNativeMoveReady = $null
            $null = Initialize-PnNativeMove
            $v
        }
        $r | Should -BeFalse
    }
}

Describe 'Move-PnFileOverwrite' {
    BeforeEach {
        $script:src = Join-Path $TestDrive 'src.txt'
        $script:dst = Join-Path $TestDrive 'dst.txt'
        foreach ($p in @($script:src, $script:dst)) {
            if (Test-Path -LiteralPath $p) { Remove-Item -LiteralPath $p -Force }
        }
    }

    It 'renames onto a MISSING destination and leaves no source' {
        [IO.File]::WriteAllText($script:src, 'fresh')
        InModuleScope PnPipeline -Parameters @{ s = $script:src; d = $script:dst } {
            param($s, $d) Move-PnFileOverwrite -Source $s -Destination $d
        }
        [IO.File]::ReadAllText($script:dst) | Should -Be 'fresh'
        Test-Path -LiteralPath $script:src  | Should -BeFalse
    }

    It 'replaces an EXISTING destination with the source content' {
        [IO.File]::WriteAllText($script:src, 'new')
        [IO.File]::WriteAllText($script:dst, 'old content, longer than the new')
        InModuleScope PnPipeline -Parameters @{ s = $script:src; d = $script:dst } {
            param($s, $d) Move-PnFileOverwrite -Source $s -Destination $d
        }
        # Exactly the new content: a partial overwrite would leave the old tail behind.
        [IO.File]::ReadAllText($script:dst) | Should -Be 'new'
        Test-Path -LiteralPath $script:src  | Should -BeFalse
    }

    It 'replaces a destination a reader holds open SHARING DELETE' {
        # The measured row that forced the two-primitive design: MoveFileEx answers
        # ACCESS_DENIED here whatever the reader shares, and File.Replace succeeds. This
        # is the case Read-PnFileWithRetry's own handle creates, so the pipeline depends
        # on the fallback existing.
        [IO.File]::WriteAllText($script:src, 'replacement')
        [IO.File]::WriteAllText($script:dst, 'being read')
        $share = [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete
        $fs = [IO.File]::Open($script:dst, [IO.FileMode]::Open, [IO.FileAccess]::Read, $share)
        try {
            InModuleScope PnPipeline -Parameters @{ s = $script:src; d = $script:dst } {
                param($s, $d) Move-PnFileOverwrite -Source $s -Destination $d
            }
        }
        finally { $fs.Dispose() }
        [IO.File]::ReadAllText($script:dst) | Should -Be 'replacement'
    }

    It 'throws when a reader holds the destination WITHOUT sharing delete' {
        # The other measured row: neither primitive can do this. It must throw rather
        # than silently do nothing, because Write-PnFileAtomic's retry loop is what
        # absorbs it and a swallowed failure would lose the write instead.
        [IO.File]::WriteAllText($script:src, 'replacement')
        [IO.File]::WriteAllText($script:dst, 'exclusively held')
        $fs = [IO.File]::Open($script:dst, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::None)
        try {
            {
                InModuleScope PnPipeline -Parameters @{ s = $script:src; d = $script:dst } {
                    param($s, $d) Move-PnFileOverwrite -Source $s -Destination $d
                }
            } | Should -Throw
        }
        finally { $fs.Dispose() }
        [IO.File]::ReadAllText($script:dst) | Should -Be 'exclusively held'
    }

    It 'throws when the source does not exist' {
        {
            InModuleScope PnPipeline -Parameters @{ s = $script:src; d = $script:dst } {
                param($s, $d) Move-PnFileOverwrite -Source $s -Destination $d
            }
        } | Should -Throw
    }
}

Describe 'Write-PnFileAtomic' {
    BeforeEach {
        $script:path = Join-Path $TestDrive 'state\file.json'
        $dir = Split-Path -Parent $script:path
        if (Test-Path -LiteralPath $dir) { Remove-Item -LiteralPath $dir -Recurse -Force }
    }

    It 'creates the directory when it is not there' {
        InModuleScope PnPipeline -Parameters @{ p = $script:path } {
            param($p) Write-PnFileAtomic -Path $p -Content 'hello'
        }
        [IO.File]::ReadAllText($script:path) | Should -Be 'hello'
    }

    It 'writes UTF-8 WITH a byte-order mark' {
        # Load-bearing compatibility, not taste: it matches what `Set-Content -Encoding
        # UTF8` wrote before this function existed, so files on disk do not change shape
        # under anything that already reads them.
        InModuleScope PnPipeline -Parameters @{ p = $script:path } {
            param($p) Write-PnFileAtomic -Path $p -Content 'hello'
        }
        $b = [IO.File]::ReadAllBytes($script:path)
        $b[0] | Should -Be 0xEF
        $b[1] | Should -Be 0xBB
        $b[2] | Should -Be 0xBF
    }

    It 'round-trips an empty string' {
        # AllowEmptyString is on the parameter, so an empty state file is legal and must
        # not become a no-op or a throw.
        InModuleScope PnPipeline -Parameters @{ p = $script:path } {
            param($p) Write-PnFileAtomic -Path $p -Content ''
        }
        Test-Path -LiteralPath $script:path | Should -BeTrue
        # The BOM alone, and nothing else.
        (Get-Item -LiteralPath $script:path).Length | Should -Be 3
    }

    It 'fully replaces longer previous content' {
        InModuleScope PnPipeline -Parameters @{ p = $script:path } {
            param($p)
            Write-PnFileAtomic -Path $p -Content ('x' * 500)
            Write-PnFileAtomic -Path $p -Content 'short'
        }
        [IO.File]::ReadAllText($script:path) | Should -Be 'short'
    }

    It 'leaves no .tmp behind on success' {
        InModuleScope PnPipeline -Parameters @{ p = $script:path } {
            param($p) Write-PnFileAtomic -Path $p -Content 'hello'
        }
        Test-Path -LiteralPath "$($script:path).tmp" | Should -BeFalse
    }

    It 'stages through <Path>.tmp in the SAME directory' {
        # Same directory is what keeps the replace a rename within one volume, and so
        # atomic. A temp file in %TEMP% would be a cross-volume copy and would lose that.
        $seen = InModuleScope PnPipeline -Parameters @{ p = $script:path } {
            param($p)
            $script:seenSource = ''
            Mock Move-PnFileOverwrite { $script:seenSource = $Source }
            Write-PnFileAtomic -Path $p -Content 'hello'
            $script:seenSource
        }
        $seen | Should -Be "$($script:path).tmp"
        Split-Path -Parent $seen | Should -Be (Split-Path -Parent $script:path)
    }

    It 'retries a failing replace and returns once it succeeds' {
        $calls = InModuleScope PnPipeline -Parameters @{ p = $script:path } {
            param($p)
            $script:moveCalls = 0
            Mock Move-PnFileOverwrite {
                $script:moveCalls++
                if ($script:moveCalls -lt 3) { throw [IO.IOException]::new('busy') }
            }
            Write-PnFileAtomic -Path $p -Content 'hello' -Attempts 5 -DelayMs 0
            $script:moveCalls
        }
        $calls | Should -Be 3
    }

    It 'removes the stale .tmp and rethrows when the budget runs out' {
        $threw = InModuleScope PnPipeline -Parameters @{ p = $script:path } {
            param($p)
            Mock Move-PnFileOverwrite { throw [IO.IOException]::new('always busy') }
            try { Write-PnFileAtomic -Path $p -Content 'hello' -Attempts 2 -DelayMs 0; $false }
            catch { $true }
        }
        $threw | Should -BeTrue
        # A stale .tmp would be read by nothing and accumulate for ever.
        Test-Path -LiteralPath "$($script:path).tmp" | Should -BeFalse
    }
}

Describe 'Open-PnSharedText' {
    It 'returns the text without the byte-order mark' {
        $p = Join-Path $TestDrive 'bom.txt'
        [IO.File]::WriteAllText($p, 'payload', (New-Object System.Text.UTF8Encoding($true)))
        $r = InModuleScope PnPipeline -Parameters @{ p = $p } { param($p) Open-PnSharedText -Path $p }
        # Not "\uFEFFpayload": every caller compares or parses this, and a leading BOM
        # breaks ConvertFrom-Json.
        #
        # NOTE WHAT THIS DOES *NOT* WATCH, because a survived mutation proved it: the
        # StreamReader's detectEncodingFromByteOrderMarks flag is irrelevant here.
        # MEASURED 2026-09-22 -- a UTF-8 BOM is stripped either way, because StreamReader
        # always skips a preamble matching the encoding it was given. Flipping that flag
        # to $false leaves this assertion passing. The test below is the one that watches
        # it.
        $r | Should -Be 'payload'
    }

    It 'honours a BOM that says the file is NOT UTF-8' {
        # THE INPUT THAT DISCRIMINATES. detectEncodingFromByteOrderMarks = $true is what
        # makes the reader switch encoding on the BOM it finds. MEASURED 2026-09-22 on
        # UTF-16LE + BOM: $true returns 'payload' (7 chars), $false decodes the UTF-16
        # bytes as UTF-8 and returns 16 characters of mojibake -- silently.
        #
        # Worth pinning rather than dropping, because Read-PnFileWithRetry is what
        # pn-report.ps1 and diagnose-clicks.ps1 read state with too, and a state file a
        # human opened in Notepad and saved as "Unicode" is exactly this file.
        #
        # ASSERT THE LENGTH, AND NOT ONLY THE VALUE. `Should -Be` is PowerShell's `-eq`,
        # which is a CULTURE-SENSITIVE comparison that ignores code points it considers
        # collation-ignorable -- and the mojibake here is
        # U+FFFD U+FFFD p NUL a NUL y NUL l NUL o NUL a NUL d NUL, whose NULs and
        # replacement characters are all ignorable.
        # MEASURED under 5.1 on 2026-09-22: that 16-character string
        # compares EQUAL to 'payload', and `$t -ne $f` is $false for two strings of
        # different length. A value-only assertion cannot see this defect at all, which
        # is how the mutation over it survived twice.
        $p = Join-Path $TestDrive 'utf16.txt'
        [IO.File]::WriteAllText($p, 'payload', (New-Object System.Text.UnicodeEncoding($false, $true)))
        $r = InModuleScope PnPipeline -Parameters @{ p = $p } { param($p) Open-PnSharedText -Path $p }
        $r.Length | Should -Be 7
        $r        | Should -Be 'payload'
    }

    It 'reads a file another handle has open for writing' {
        $p = Join-Path $TestDrive 'concurrent.txt'
        [IO.File]::WriteAllText($p, 'while held')
        $fs = [IO.File]::Open($p, [IO.FileMode]::Open, [IO.FileAccess]::ReadWrite, [IO.FileShare]::ReadWrite)
        try {
            $r = InModuleScope PnPipeline -Parameters @{ p = $p } { param($p) Open-PnSharedText -Path $p }
            $r | Should -Be 'while held'
        }
        finally { $fs.Dispose() }
    }

    It 'throws a not-found for a file that is not there' {
        # Read-PnFileWithRetry classifies on this exception, so its TYPE is the contract.
        $p = Join-Path $TestDrive 'missing.txt'
        $type = InModuleScope PnPipeline -Parameters @{ p = $p } {
            param($p)
            try { $null = Open-PnSharedText -Path $p; '' }
            catch {
                $e = $_.Exception
                while ($e -is [System.Management.Automation.MethodInvocationException] -and $e.InnerException) { $e = $e.InnerException }
                $e.GetType().Name
            }
        }
        $type | Should -BeIn @('FileNotFoundException', 'DirectoryNotFoundException')
    }
}

Describe 'Read-PnFileWithRetry' {
    It 'returns the text of a file that is there' {
        $p = Join-Path $TestDrive 'present.txt'
        [IO.File]::WriteAllText($p, 'content', (New-Object System.Text.UTF8Encoding($true)))
        $r = InModuleScope PnPipeline -Parameters @{ p = $p } { param($p) Read-PnFileWithRetry -Path $p }
        $r | Should -Be 'content'
    }

    It 'returns null for a file that is genuinely absent' {
        $p = Join-Path $TestDrive 'never.txt'
        $r = InModuleScope PnPipeline -Parameters @{ p = $p } {
            param($p) Read-PnFileWithRetry -Path $p -Attempts 4 -DelayMs 0 -MissingProbes 3
        }
        $r | Should -BeNull
    }

    It 'does NOT believe a single not-found: two misses then a hit reads the file' {
        # THE MEASURED TRAP. A file mid-replace does not merely fail to open, it fails
        # with DirectoryNotFoundException -- Windows reports the transition as
        # ERROR_PATH_NOT_FOUND -- for a directory that is plainly there. Believing one
        # such answer was worth 48 of every ~4950 cross-process reads coming back
        # "there is no batch".
        $r = InModuleScope PnPipeline {
            $script:opens = 0
            Mock Open-PnSharedText {
                $script:opens++
                if ($script:opens -le 2) { throw [IO.FileNotFoundException]::new('mid-replace') }
                return 'recovered'
            }
            Read-PnFileWithRetry -Path 'X:\irrelevant' -Attempts 6 -DelayMs 0 -MissingProbes 3
        }
        $r | Should -Be 'recovered'
    }

    It 'concludes absence only after MissingProbes consecutive misses' {
        $r = InModuleScope PnPipeline {
            $script:opens = 0
            Mock Open-PnSharedText {
                $script:opens++
                throw [IO.FileNotFoundException]::new('gone')
            }
            $v = Read-PnFileWithRetry -Path 'X:\irrelevant' -Attempts 10 -DelayMs 0 -MissingProbes 3
            [PSCustomObject]@{ Value = $v; Opens = $script:opens }
        }
        $r.Value | Should -BeNull
        # Exactly three: it must not give up sooner, and must not keep probing after.
        $r.Opens | Should -Be 3
    }

    It 'THROWS rather than returning null when the file is there but unreadable' {
        # The contract's whole point. $null means "no batch is running" to
        # Get-PnActiveManifest, and the watcher would assemble a second batch over a
        # live one. A loud failure is recoverable; that is not.
        $p = Join-Path $TestDrive 'locked.txt'
        [IO.File]::WriteAllText($p, 'held exclusively')
        $fs = [IO.File]::Open($p, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::None)
        try {
            $outcome = InModuleScope PnPipeline -Parameters @{ p = $p } {
                param($p)
                try { $v = Read-PnFileWithRetry -Path $p -Attempts 2 -DelayMs 0; "returned:$v" }
                catch { 'threw' }
            }
            $outcome | Should -Be 'threw'
        }
        finally { $fs.Dispose() }
    }

    It 'resets the missing counter when a non-missing error interrupts the run' {
        # Otherwise two misses, an unrelated sharing violation, and one more miss would
        # add up to "absent" -- concluding absence from probes that were never
        # consecutive. Observable in the CALL COUNT: with the reset, nothing ever reaches
        # three in a row, so it spends the whole budget.
        $r = InModuleScope PnPipeline {
            $script:opens = 0
            Mock Open-PnSharedText {
                $script:opens++
                if ($script:opens -eq 3) { throw [IO.IOException]::new('sharing violation') }
                throw [IO.FileNotFoundException]::new('gone')
            }
            $v = Read-PnFileWithRetry -Path 'X:\irrelevant' -Attempts 5 -DelayMs 0 -MissingProbes 3
            [PSCustomObject]@{ Value = $v; Opens = $script:opens }
        }
        $r.Value | Should -BeNull
        $r.Opens | Should -Be 5
    }

    It 'unwraps a MethodInvocationException to classify the exception inside it' {
        # Not style. OBSERVED 2026-08-27: in some Pester run compositions a
        # `catch [DirectoryNotFoundException]` clause matched a plain IOException -- a
        # sharing violation on a file present the whole time -- and three of those made
        # this function return $null, the one answer its contract forbids. Classifying by
        # hand cannot be fooled that way, and this pins it: wrapped not-found must count
        # as MISSING (so, null), not as "there but unreadable" (which would throw).
        $outcome = InModuleScope PnPipeline {
            Mock Open-PnSharedText {
                $inner = [IO.FileNotFoundException]::new('wrapped')
                throw [System.Management.Automation.MethodInvocationException]::new('outer', $inner)
            }
            try {
                $v = Read-PnFileWithRetry -Path 'X:\irrelevant' -Attempts 4 -DelayMs 0 -MissingProbes 3
                if ($null -eq $v) { 'null' } else { "returned:$v" }
            }
            catch { 'threw' }
        }
        $outcome | Should -Be 'null'
    }
}
