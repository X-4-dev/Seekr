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
