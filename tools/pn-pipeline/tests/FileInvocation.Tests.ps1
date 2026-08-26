<#
    The scheduled task runs the watcher as `powershell.exe -File "...\pn-pipeline.ps1" run`,
    and NOTHING else in this suite exercises that invocation mode -- every other test calls
    the module's functions directly. That gap let a defect ship that broke the at-logon task
    completely, on every run, from the very first registration:

        In an ADVANCED script -- one carrying [CmdletBinding()] or ANY [Parameter()]
        attribute -- $PSScriptRoot is EMPTY while param() defaults are evaluated under
        `powershell.exe -File`. It is populated normally in the body, and in a plain
        param() block with no attributes.

    `[string]$ConfigPath = (Join-Path $PSScriptRoot 'config.psd1')` therefore threw
    "Cannot bind argument to parameter 'Path' because it is an empty string" and exited 1.
    Because the task runs -WindowStyle Hidden the message went nowhere, and interactive
    `.\pn-pipeline.ps1 <cmd>` was unaffected, so it looked like a server problem for weeks.

    These tests run the real entry script through a real `powershell.exe -File` and assert
    it gets past parameter binding. They are deliberately black-box: no module import, no
    InModuleScope, because the whole point is the process boundary.
#>

BeforeAll {
    $script:src   = Split-Path -Parent $PSScriptRoot
    $script:psExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'

    # Against a COPY, not the working tree. These tests drive the entry script to real
    # failures on purpose, and since 2.12.0 a failure writes crash.log next to the script
    # when it cannot resolve a LogDir -- which, run in place, means dropping an untracked
    # file into the repository on every test run. The copy keeps the process boundary,
    # which is the only thing these tests are about, and keeps the litter in $TestDrive.
    $script:root  = Join-Path $TestDrive 'entry'
    New-Item -ItemType Directory -Path $script:root -Force | Out-Null
    foreach ($item in @('PnPipeline.psd1', 'PnPipeline.psm1', 'pn-pipeline.ps1')) {
        Copy-Item -LiteralPath (Join-Path $script:src $item) -Destination $script:root
    }
    foreach ($dir in @('Private', 'Public')) {
        Copy-Item -LiteralPath (Join-Path $script:src $dir) -Destination $script:root -Recurse
    }
    $script:entry = Join-Path $script:root 'pn-pipeline.ps1'

    # Run a script through a real -File invocation and hand back stdout+stderr and the code.
    function script:Invoke-ViaFile {
        param([string]$Path, [string[]]$Arguments = @())
        $out = Join-Path $TestDrive ('o-' + [guid]::NewGuid().ToString('n') + '.txt')
        $err = Join-Path $TestDrive ('e-' + [guid]::NewGuid().ToString('n') + '.txt')
        $args = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $Path) + $Arguments
        $p = Start-Process -FilePath $script:psExe -ArgumentList $args -PassThru -Wait -NoNewWindow `
            -RedirectStandardOutput $out -RedirectStandardError $err
        $text = ''
        foreach ($f in @($out, $err)) {
            if (Test-Path -LiteralPath $f) { $text += (Get-Content -LiteralPath $f -Raw -ErrorAction SilentlyContinue) }
        }
        [PSCustomObject]@{ ExitCode = $p.ExitCode; Text = [string]$text }
    }
}

Describe 'powershell.exe -File invocation (the scheduled task path)' {

    It 'binds parameters without an empty $PSScriptRoot' {
        # `status` needs a config, which does not exist here -- but it must fail at the
        # CONFIG, proving binding succeeded, not at Join-Path during binding.
        $r = script:Invoke-ViaFile -Path $script:entry -Arguments @('status')
        $r.Text | Should -Not -Match 'Cannot bind argument to parameter'
        $r.Text | Should -Not -Match "parameter 'Path' because it is an empty string"
    }

    It 'resolves ConfigPath next to the script when none is passed' {
        $r = script:Invoke-ViaFile -Path $script:entry -Arguments @('status')
        # It got far enough to look for the config, in the right directory.
        $expected = [regex]::Escape((Join-Path $script:root 'config.psd1'))
        $r.Text | Should -Match $expected
    }

    It 'honours an explicit -ConfigPath' {
        $bogus = Join-Path $TestDrive 'nowhere\config.psd1'
        $r = script:Invoke-ViaFile -Path $script:entry -Arguments @('status', '-ConfigPath', $bogus)
        $r.Text | Should -Match ([regex]::Escape($bogus))
    }

    It 'rejects an invalid command at binding, proving the ValidateSet still applies' {
        $r = script:Invoke-ViaFile -Path $script:entry -Arguments @('definitely-not-a-command')
        $r.ExitCode | Should -Not -Be 0
        $r.Text | Should -Match 'ValidateSet|does not belong to the set'
    }
}

Describe 'no script computes a param default from $PSScriptRoot' {

    # A regression guard for the whole folder, not just the entry script: any ADVANCED
    # script doing this is broken under -File, whether or not it is scheduled today.
    It '<Name> keeps $PSScriptRoot out of its param() defaults' -ForEach @(
        Get-ChildItem -Path (Split-Path -Parent $PSScriptRoot) -Filter '*.ps1' |
            ForEach-Object { @{ Name = $_.Name; Path = $_.FullName } }
    ) {
        $text = Get-Content -LiteralPath $Path -Raw

        $m = [regex]::Match($text, '(?m)^param\s*\(')
        if (-not $m.Success) { return }   # no param block: nothing to check

        # Walk to the matching close paren so the block is exact, not regex-guessed.
        $depth = 0; $end = -1
        for ($i = $m.Index + $m.Length - 1; $i -lt $text.Length; $i++) {
            if ($text[$i] -eq '(') { $depth++ }
            elseif ($text[$i] -eq ')') { $depth--; if ($depth -eq 0) { $end = $i; break } }
        }
        $end | Should -BeGreaterThan 0 -Because 'the param block should have a matching close paren'
        $block = $text.Substring($m.Index, $end - $m.Index + 1)

        $isAdvanced = ($text.Substring(0, $m.Index) -match '\[CmdletBinding') -or ($block -match '\[Parameter\(')
        if (-not $isAdvanced) { return }  # a plain param() block populates it correctly

        $block | Should -Not -Match '\$PSScriptRoot' -Because (
            "$Name is an advanced script, so `$PSScriptRoot is EMPTY while its param() " +
            'defaults are evaluated under `powershell.exe -File`. Resolve it in the body instead.')
    }
}
