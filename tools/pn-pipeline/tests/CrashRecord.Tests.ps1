<#
    Where a terminating error goes when nobody is looking.

    The scheduled task runs `powershell.exe -WindowStyle Hidden -File pn-pipeline.ps1 run`
    with no redirection, so PowerShell's own report of an unhandled error is written to a
    stderr that nothing reads. On 2026-08-26 that left a non-zero LastTaskResult as the
    only trace on the whole machine: the exception type, the message and the line were all
    discarded, and the fault had to be reconstructed from an arithmetic gap between
    manifest.json and the log.

    Black-box, through a real `-File` invocation, against a COPY of the module -- the whole
    point is the process boundary, and a test that wrote crash.log into the working tree
    would be testing the wrong directory anyway.
#>

BeforeAll {
    $script:src   = Split-Path -Parent $PSScriptRoot
    $script:psExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
}

Describe 'An unhandled error leaves a record behind' {
    BeforeEach {
        # A whole copy, because PnPipeline.psm1 dot-sources every .ps1 under Private and
        # Public and the entry script resolves the manifest next to itself.
        $script:copy = Join-Path $TestDrive 'pn-pipeline'
        if (Test-Path $script:copy) { Remove-Item $script:copy -Recurse -Force }
        New-Item -ItemType Directory -Path $script:copy -Force | Out-Null
        foreach ($item in @('PnPipeline.psd1', 'PnPipeline.psm1', 'pn-pipeline.ps1')) {
            Copy-Item -LiteralPath (Join-Path $script:src $item) -Destination $script:copy
        }
        foreach ($dir in @('Private', 'Public')) {
            Copy-Item -LiteralPath (Join-Path $script:src $dir) -Destination $script:copy -Recurse
        }
        $script:entry = Join-Path $script:copy 'pn-pipeline.ps1'
    }

    It 'writes crash.log beside the script when the config is the thing that failed' {
        # Valid PowerShell data, but Get-PnConfig rejects it: no Root. Nothing can derive
        # a LogDir from this, so the script's own folder is the only candidate left --
        # which is exactly the case a crash writer must not fall over on.
        Set-Content -LiteralPath (Join-Path $script:copy 'config.psd1') -Value '@{ NtfyUrl = ''x'' }' -Encoding UTF8

        $out  = Join-Path $TestDrive 'o.txt'
        $err  = Join-Path $TestDrive 'e.txt'
        $argv = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $script:entry, 'status')
        $p = Start-Process -FilePath $script:psExe -ArgumentList $argv -PassThru -Wait -NoNewWindow `
                -RedirectStandardOutput $out -RedirectStandardError $err

        # The exit code still carries the failure: Task Scheduler's restart policy reads
        # it, and swallowing the error to write the log would turn a crash into a success.
        $p.ExitCode | Should -Not -Be 0

        $crash = Join-Path $script:copy 'crash.log'
        Test-Path -LiteralPath $crash | Should -BeTrue

        $text = Get-Content -LiteralPath $crash -Raw
        $text | Should -Match 'pn-pipeline\.ps1 status'
        $text | Should -Match 'stack'
        # The type name is the single most useful field and the one stderr took with it.
        $text | Should -Match 'Exception'
    }

    It 'appends rather than overwriting, so a repeating crash shows its history' {
        Set-Content -LiteralPath (Join-Path $script:copy 'config.psd1') -Value '@{ NtfyUrl = ''x'' }' -Encoding UTF8
        $argv = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $script:entry, 'status')
        foreach ($i in 1..2) {
            Start-Process -FilePath $script:psExe -ArgumentList $argv -Wait -NoNewWindow `
                -RedirectStandardOutput (Join-Path $TestDrive "o$i.txt") `
                -RedirectStandardError  (Join-Path $TestDrive "e$i.txt") | Out-Null
        }
        $text = Get-Content -LiteralPath (Join-Path $script:copy 'crash.log') -Raw
        @([regex]::Matches($text, 'pn-pipeline\.ps1 status')).Count | Should -Be 2
    }

    It 'still succeeds normally, and writes no crash.log, when nothing goes wrong' {
        $root = (Join-Path $TestDrive 'state-root') -replace '\\', '\'
        @"
@{
    Root              = '$root'
    DownloadSession   = 'x'
    CompletedPath     = '/completed'
    MusicDownloadPath = '/music_download'
    PnExePath         = 'C:\nope.exe'
    PnInputDir        = '$root\2process'
    PnOutputDir       = '$root\processed'
    NtfyUrl           = 'http://127.0.0.1:9/x'
}
"@ | Set-Content -LiteralPath (Join-Path $script:copy 'config.psd1') -Encoding UTF8

        $argv = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $script:entry, 'status')
        $p = Start-Process -FilePath $script:psExe -ArgumentList $argv -PassThru -Wait -NoNewWindow `
                -RedirectStandardOutput (Join-Path $TestDrive 'ok-o.txt') `
                -RedirectStandardError  (Join-Path $TestDrive 'ok-e.txt')

        $p.ExitCode | Should -Be 0
        Test-Path -LiteralPath (Join-Path $script:copy 'crash.log') | Should -BeFalse
    }
}
