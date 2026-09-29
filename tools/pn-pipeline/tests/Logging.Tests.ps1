BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Write-PnLog' {
    BeforeEach {
        # TestDrive lives for the whole Describe, not per It, so the directory must be
        # cleared rather than merely created -- otherwise the append test counts the
        # lines written by the tests before it.
        $script:cfg = @{ LogDir = (Join-Path $TestDrive 'logs'); LogRetentionDays = 30 }
        if (Test-Path $script:cfg.LogDir) { Remove-Item $script:cfg.LogDir -Recurse -Force }
        New-Item -ItemType Directory -Path $script:cfg.LogDir -Force | Out-Null
    }

    It 'writes one parseable line per call carrying batch and album' {
        InModuleScope PnPipeline -Parameters @{ cfg = $script:cfg } {
            param($cfg)
            Write-PnLog -Config $cfg -Level 'INFO' -Event 'pull' -Message 'ok' -Album 'A\B' -Batch 'B123'
        }
        $file = Get-ChildItem (Join-Path $TestDrive 'logs') -Filter '*.log' | Select-Object -First 1
        $line = @(Get-Content $file.FullName)
        $line.Count | Should -Be 1
        $line[0]    | Should -Match 'INFO'
        $line[0]    | Should -Match 'pull'
        $line[0]    | Should -Match 'A\\B'
        $line[0]    | Should -Match 'B123'
    }

    It 'splits into exactly six tab-separated fields' {
        InModuleScope PnPipeline -Parameters @{ cfg = $script:cfg } {
            param($cfg)
            Write-PnLog -Config $cfg -Level 'INFO' -Event 'ship' -Message 'done'
        }
        $file = Get-ChildItem (Join-Path $TestDrive 'logs') -Filter '*.log' | Select-Object -First 1
        $fields = (Get-Content $file.FullName | Select-Object -First 1) -split "`t"
        $fields.Count | Should -Be 6
    }

    It 'appends rather than overwriting' {
        InModuleScope PnPipeline -Parameters @{ cfg = $script:cfg } {
            param($cfg)
            Write-PnLog -Config $cfg -Level 'INFO' -Event 'a' -Message 'one'
            Write-PnLog -Config $cfg -Level 'WARN' -Event 'b' -Message 'two'
        }
        $file = Get-ChildItem (Join-Path $TestDrive 'logs') -Filter '*.log' | Select-Object -First 1
        (Get-Content $file.FullName).Count | Should -Be 2
    }

    <#
        A LOCKED LOG MUST NOT LOSE THE LINE. MEASURED on the 2026-09-28 live drive: a
        reader holding the log without write-sharing made the bare Add-Content throw right
        after the condemned sweep had deleted an album, so the only record of it was never
        written. The lock here is FileShare.Read, the shape `tail -F` and AV scanners take.
    #>
    It 'retries a briefly locked log and lands the line in it' {
        $r = InModuleScope PnPipeline -Parameters @{ cfg = $script:cfg } {
            param($cfg)
            $file = [IO.Path]::Combine($cfg.LogDir, ("pipeline-{0}.log" -f (Get-Date).ToString('yyyy-MM-dd')))
            Set-Content -LiteralPath $file -Value 'first' -Encoding UTF8
            $script:lock = [IO.File]::Open($file, 'Open', 'Read', 'Read')
            # The first back-off is where the other reader lets go.
            Mock Start-Sleep { if ($null -ne $script:lock) { $script:lock.Dispose(); $script:lock = $null } }
            try { Write-PnLog -Config $cfg -Level 'WARN' -Event 'cleanup' -Message 'the record' }
            finally { if ($null -ne $script:lock) { $script:lock.Dispose() } }
            [PSCustomObject]@{
                Main     = @(Get-Content -LiteralPath $file)
                Fallback = @(Get-ChildItem -LiteralPath $cfg.LogDir -Filter '*.fallback.log').Count
            }
        }
        $r.Main.Count | Should -Be 2
        $r.Main[1]    | Should -Match 'the record'
        $r.Fallback   | Should -Be 0
    }

    It 'writes to a fallback log when the lock outlasts every retry' {
        $r = InModuleScope PnPipeline -Parameters @{ cfg = $script:cfg } {
            param($cfg)
            $file = [IO.Path]::Combine($cfg.LogDir, ("pipeline-{0}.log" -f (Get-Date).ToString('yyyy-MM-dd')))
            Set-Content -LiteralPath $file -Value 'first' -Encoding UTF8
            Mock Start-Sleep { }
            $lock = [IO.File]::Open($file, 'Open', 'Read', 'Read')
            try { Write-PnLog -Config $cfg -Level 'WARN' -Event 'cleanup' -Message 'the record' }
            finally { $lock.Dispose() }
            $fb = @(Get-ChildItem -LiteralPath $cfg.LogDir -Filter 'pipeline-*.fallback.log')
            [PSCustomObject]@{
                Main     = @(Get-Content -LiteralPath $file).Count
                Fallback = @($fb | ForEach-Object { Get-Content -LiteralPath $_.FullName })
            }
        }
        $r.Main        | Should -Be 1
        # `pipeline-*.log`, so every reader and the retention prune already see it.
        @($r.Fallback).Count | Should -Be 1
        $r.Fallback[0] | Should -Match 'the record'
    }

    It 'throws only when the fallback is locked too' {
        {
            InModuleScope PnPipeline -Parameters @{ cfg = $script:cfg } {
                param($cfg)
                $day  = (Get-Date).ToString('yyyy-MM-dd')
                $file = [IO.Path]::Combine($cfg.LogDir, "pipeline-$day.log")
                $fb   = [IO.Path]::Combine($cfg.LogDir, "pipeline-$day.fallback.log")
                foreach ($f in $file, $fb) { Set-Content -LiteralPath $f -Value 'x' -Encoding UTF8 }
                Mock Start-Sleep { }
                $l1 = [IO.File]::Open($file, 'Open', 'Read', 'Read')
                $l2 = [IO.File]::Open($fb,   'Open', 'Read', 'Read')
                try { Write-PnLog -Config $cfg -Level 'WARN' -Event 'cleanup' -Message 'the record' }
                finally { $l1.Dispose(); $l2.Dispose() }
            }
        } | Should -Throw
    }
}

Describe 'Invoke-PnLogPrune' {
    It 'deletes logs older than retention and keeps newer ones' {
        $logDir = Join-Path $TestDrive 'logs2'
        New-Item -ItemType Directory -Path $logDir -Force | Out-Null
        $old = Join-Path $logDir 'pipeline-2020-01-01.log'
        $new = Join-Path $logDir 'pipeline-2999-01-01.log'
        'x' | Set-Content $old
        'x' | Set-Content $new
        (Get-Item $old).LastWriteTime = (Get-Date).AddDays(-90)

        InModuleScope PnPipeline -Parameters @{ dir = $logDir } {
            param($dir)
            Invoke-PnLogPrune -Config @{ LogDir = $dir; LogRetentionDays = 30 }
        }

        Test-Path $old | Should -BeFalse
        Test-Path $new | Should -BeTrue
    }
}
