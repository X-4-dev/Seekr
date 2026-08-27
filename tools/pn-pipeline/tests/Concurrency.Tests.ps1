<#
    Two processes share every state file: the watcher writes them, and `pn-control.ps1`
    (status / watch) and `pn-report.ps1` read them. Windows does not let those overlap by
    default -- a plain `Set-Content` holds the destination open with FileShare.Read, so a
    reader that opens in that window is REFUSED, not delayed:

        Get-Content : The process cannot access the file '...\manifest.json'
        because it is being used by another process.

    Measured 2026-08-25 with a writer and a reader looping against one file: 863 of 8782
    reads failed that way, and the error aborted the whole `status` command.

    Two things fix it, and both are needed:
      * the writer never touches the destination in place -- it writes a temp file and
        atomically Replaces the destination, so a reader sees the old file or the new one
        and never a torn or absent one;
      * the reader shares Delete, so it does not block that Replace, and retries the
        microsecond window in which Replace itself holds the destination.

    Measured with both: 0 read failures, 0 write failures, 0 torn reads.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Write-PnFileAtomic' {

    BeforeEach {
        $script:dir  = Join-Path $TestDrive ('a' + [guid]::NewGuid().ToString('n'))
        New-Item -ItemType Directory -Path $script:dir -Force | Out-Null
        $script:path = Join-Path $script:dir 'thing.json'
    }

    It 'creates a file that does not exist yet' {
        # File.Replace throws for a missing destination, so the first write is its own case.
        InModuleScope PnPipeline -Parameters @{ p = $script:path } {
            param($p)
            Write-PnFileAtomic -Path $p -Content '{"a":1}'
            (Get-Content -LiteralPath $p -Raw).Trim() | Should -Be '{"a":1}'
        }
    }

    It 'replaces existing content' {
        InModuleScope PnPipeline -Parameters @{ p = $script:path } {
            param($p)
            Write-PnFileAtomic -Path $p -Content 'first'
            Write-PnFileAtomic -Path $p -Content 'second'
            (Get-Content -LiteralPath $p -Raw).Trim() | Should -Be 'second'
        }
    }

    It 'leaves no temp file behind' {
        InModuleScope PnPipeline -Parameters @{ p = $script:path } {
            param($p)
            Write-PnFileAtomic -Path $p -Content 'x'
            Write-PnFileAtomic -Path $p -Content 'y'
            Test-Path -LiteralPath "$p.tmp" | Should -BeFalse
        }
    }

    It 'succeeds while a reader holds the destination open, and that reader keeps its own consistent view' {
        # This is the whole point. Move-Item -Force unlinks the destination first, so it
        # both fails here and exposes a window in which the file does not exist at all.
        InModuleScope PnPipeline -Parameters @{ p = $script:path } {
            param($p)
            Write-PnFileAtomic -Path $p -Content 'old'

            $share = [System.IO.FileShare]::ReadWrite -bor [System.IO.FileShare]::Delete
            $fs = [System.IO.File]::Open($p, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, $share)
            try {
                { Write-PnFileAtomic -Path $p -Content 'new' } | Should -Not -Throw

                # The open handle still sees the file it opened -- old, complete, not torn.
                $sr = New-Object System.IO.StreamReader($fs)
                $sr.ReadToEnd().Trim() | Should -Be 'old'
                $sr.Dispose()
            }
            finally { $fs.Dispose() }

            # ...and a reader opening afterwards sees the new one.
            (Get-Content -LiteralPath $p -Raw).Trim() | Should -Be 'new'
        }
    }
}

Describe 'Read-PnFileWithRetry' {

    BeforeEach {
        $script:dir  = Join-Path $TestDrive ('r' + [guid]::NewGuid().ToString('n'))
        New-Item -ItemType Directory -Path $script:dir -Force | Out-Null
        $script:path = Join-Path $script:dir 'thing.json'
        Set-Content -LiteralPath $script:path -Value 'payload' -Encoding UTF8
    }

    It 'returns null for a file that is genuinely absent' {
        InModuleScope PnPipeline -Parameters @{ d = $script:dir } {
            param($d)
            Read-PnFileWithRetry -Path (Join-Path $d 'nope.json') | Should -BeNullOrEmpty
        }
    }

    It 'returns the content when the first attempt succeeds' {
        InModuleScope PnPipeline -Parameters @{ p = $script:path } {
            param($p)
            (Read-PnFileWithRetry -Path $p).Trim() | Should -Be 'payload'
        }
    }

    It 'retries past a transient lock instead of failing the caller' {
        InModuleScope PnPipeline -Parameters @{ p = $script:path } {
            param($p)
            $script:n = 0
            Mock Open-PnSharedText {
                $script:n++
                if ($script:n -lt 3) { throw [System.IO.IOException]::new('used by another process') }
                return 'payload'
            }
            (Read-PnFileWithRetry -Path $p -Attempts 5 -DelayMs 1) | Should -Be 'payload'
            $script:n | Should -Be 3
        }
    }

    It 'throws rather than reporting a locked file as absent' {
        # A locked manifest read as $null would tell Get-PnActiveManifest there is no
        # active batch -- and the watcher would start a second one over the top.
        InModuleScope PnPipeline -Parameters @{ p = $script:path } {
            param($p)
            $fs = [System.IO.File]::Open($p, [System.IO.FileMode]::Open,
                                         [System.IO.FileAccess]::Read, [System.IO.FileShare]::None)
            try {
                { Read-PnFileWithRetry -Path $p -Attempts 3 -DelayMs 1 } | Should -Throw
            }
            finally { $fs.Dispose() }
        }
    }

    # The three below pin the CLASSIFICATION directly, with no dependence on the OS, on
    # timing, or on which other test files happen to run first. The real-lock test above
    # exercises the same contract end to end but proved sensitive to the composition of
    # the Pester run -- a ship-phase test file sorting earlier was enough to make a
    # sharing violation classify as "missing" and this function return $null.
    It 'treats a sharing violation as PRESENT-BUT-BUSY, never as missing' {
        InModuleScope PnPipeline {
            $p = Join-Path $TestDrive 'busy.json'
            Set-Content -LiteralPath $p -Value 'payload'
            # A sharing violation is a PLAIN IOException -- the BASE class of both
            # not-found exceptions, not a subclass of either.
            Mock Open-PnSharedText { throw [System.IO.IOException]::new('used by another process') }
            { Read-PnFileWithRetry -Path $p -Attempts 3 -DelayMs 1 } | Should -Throw
        }
    }

    It 'treats FileNotFoundException as missing' {
        InModuleScope PnPipeline {
            $p = Join-Path $TestDrive 'gone.json'
            Mock Open-PnSharedText { throw [System.IO.FileNotFoundException]::new('no such file') }
            Read-PnFileWithRetry -Path $p -Attempts 5 -DelayMs 1 -MissingProbes 3 | Should -BeNullOrEmpty
        }
    }

    It 'treats DirectoryNotFoundException as missing -- a file mid-replace reports it' {
        InModuleScope PnPipeline {
            $p = Join-Path $TestDrive 'gone2.json'
            Mock Open-PnSharedText { throw [System.IO.DirectoryNotFoundException]::new('no such directory') }
            Read-PnFileWithRetry -Path $p -Attempts 5 -DelayMs 1 -MissingProbes 3 | Should -BeNullOrEmpty
        }
    }

    It 'does not block a writer that wants to replace the file' {
        InModuleScope PnPipeline -Parameters @{ p = $script:path } {
            param($p)
            Mock Start-Sleep {}          # the read is going to be attempted mid-hold
            $share = [System.IO.FileShare]::ReadWrite -bor [System.IO.FileShare]::Delete
            $fs = [System.IO.File]::Open($p, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, $share)
            try { { Write-PnFileAtomic -Path $p -Content 'replaced' } | Should -Not -Throw }
            finally { $fs.Dispose() }
        }
    }
}

Describe 'Manifest read/write across two processes' {

    It 'a reader polling the manifest never fails while the watcher saves it' {
        # The production failure, reproduced: one process saving, one reading. Before the
        # atomic write and the sharing read this failed within a second or two.
        $cfg = @{ BatchesDir = (Join-Path $TestDrive ('b' + [guid]::NewGuid().ToString('n'))) }
        New-Item -ItemType Directory -Path $cfg.BatchesDir -Force | Out-Null

        $manifest = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            $m = [PSCustomObject]@{
                BatchId    = 'B1'
                Phase      = 'pulled'
                CreatedUtc = (Get-Date).ToUniversalTime().ToString('o')
                Albums     = @(1..40 | ForEach-Object {
                    [PSCustomObject]@{ RelPath = "Artist $_\Album $_"; Tracks = 12; Status = 'pending' } })
            }
            Save-PnManifest -Config $c -Manifest $m
            $m
        }

        $modulePath = "$PSScriptRoot\..\PnPipeline.psd1"
        $reader = Start-Job -ScriptBlock {
            param($mod, $batchesDir, $seconds)
            Import-Module $mod -Force
            $c = @{ BatchesDir = $batchesDir }
            $ok = 0; $fail = 0; $err = ''
            $deadline = (Get-Date).AddSeconds($seconds)
            while ((Get-Date) -lt $deadline) {
                try {
                    $m = & (Get-Module PnPipeline) { param($cc) Get-PnManifest -Config $cc -BatchId 'B1' } $c
                    if ($null -eq $m -or @($m.Albums).Count -ne 40) { $fail++; if (-not $err) { $err = 'incomplete manifest' } }
                    else { $ok++ }
                }
                catch { $fail++; if (-not $err) { $err = $_.Exception.Message } }
            }
            [PSCustomObject]@{ Ok = $ok; Fail = $fail; Error = $err }
        } -ArgumentList $modulePath, $cfg.BatchesDir, 4

        # Give the job time to import the module and start reading before we hammer.
        Start-Sleep -Seconds 2

        $writeFail = 0; $writeErr = ''
        $deadline = (Get-Date).AddSeconds(3)
        while ((Get-Date) -lt $deadline) {
            try {
                InModuleScope PnPipeline -Parameters @{ c = $cfg; m = $manifest } {
                    param($c, $m); Save-PnManifest -Config $c -Manifest $m
                }
            }
            catch { $writeFail++; if (-not $writeErr) { $writeErr = $_.Exception.Message } }
        }

        $r = Receive-Job -Job $reader -Wait
        Remove-Job -Job $reader -Force

        $r.Ok      | Should -BeGreaterThan 0 -Because 'the reader has to have actually run'
        $r.Fail    | Should -Be 0 -Because "reads must not fail: $($r.Error)"
        $writeFail | Should -Be 0 -Because "writes must not fail: $writeErr"
    }
}
