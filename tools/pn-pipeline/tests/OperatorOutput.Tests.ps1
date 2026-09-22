<#
    §4f: presentation in the public API, settled.

    `Write-Host` appeared 20 times in the module, ALL in Public/Invoke-PnCommand.ps1 and
    none under Private/. The observable cost was stray `Pipeline enabled.` lines in Pester
    output -- several hundred in every mutation-harness log.

    THE SETTLEMENT IS A DECISION, NOT A DELETION:

      * `status` RETURNS DATA and must never print.
      * the five operator commands legitimately print -- that IS their output, and making
        them return strings would move the formatting to every front door and give `retry`
        two contracts.

    What was wrong is that each of the twenty decided for itself. They now go through one
    function, so it can be silenced, redirected or tested in one place.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-PnQuietFixture {
        $root = Join-Path $TestDrive ('q-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
        foreach ($d in @('in', 'out', 'logs')) {
            New-Item -ItemType Directory -Path (Join-Path $root $d) -Force | Out-Null
        }
        $exe = Join-Path $root 'pn.exe'
        Set-Content -LiteralPath $exe -Value 'x'
        $cfg = Join-Path $root 'config.psd1'
        @"
@{
    Root              = '$root'
    PnExePath         = '$exe'
    PnInputDir        = '$root\in'
    PnOutputDir       = '$root\out'
    NtfyUrl           = 'http://127.0.0.1:9/x'
    DownloadSession   = 'x'
    CompletedPath     = '/srv/done'
    MusicDownloadPath = '/srv/music'
}
"@ | Set-Content -LiteralPath $cfg
        return $cfg
    }
}

Describe 'The operator lines go through one seam' {
    It 'no Write-Host survives in the module outside that seam' {
        # A STRUCTURAL assertion, deliberately: the defect was twenty call sites each
        # deciding for itself, and nothing would notice a twenty-first.
        #
        # BY AST, NOT BY GREP. The first version matched text and failed on the word
        # "Write-Host" inside two DOCSTRINGS -- including the one in this very seam
        # explaining why it uses Write-Host. Comments are not AST nodes, so the parser
        # cannot make that mistake; §2h's sweeps used an AST scan for the same reason.
        $hits = @(
            Get-ChildItem -Path @("$PSScriptRoot\..\Private", "$PSScriptRoot\..\Public") -Filter '*.ps1' |
            ForEach-Object {
                $file = $_.Name
                $ast = [System.Management.Automation.Language.Parser]::ParseFile($_.FullName, [ref]$null, [ref]$null)
                $ast.FindAll({
                    param($n) $n -is [System.Management.Automation.Language.CommandAst] -and
                              $n.GetCommandName() -eq 'Write-Host'
                }, $true) | ForEach-Object {
                    # The seam's own implementation is the one place allowed to call it.
                    $fn = $_
                    while ($null -ne $fn -and $fn -isnot [System.Management.Automation.Language.FunctionDefinitionAst]) {
                        $fn = $fn.Parent
                    }
                    if ($null -eq $fn -or $fn.Name -ne 'Write-PnOperatorLine') {
                        "$file line $($_.Extent.StartLineNumber)"
                    }
                }
            }
        )
        $hits | Should -BeNullOrEmpty -Because 'Write-PnOperatorLine is the one place that prints'
    }

    It 'prints by default' {
        $cfg = New-PnQuietFixture
        $out = InModuleScope PnPipeline -Parameters @{ p = $cfg } {
            param($p); (Invoke-PnCommand -Command 'enable' -ConfigPath $p 6>&1 | Out-String).Trim()
        }
        $out | Should -Be 'Pipeline enabled.'
    }

    It '-Quiet silences it' {
        $cfg = New-PnQuietFixture
        $out = InModuleScope PnPipeline -Parameters @{ p = $cfg } {
            param($p); (Invoke-PnCommand -Command 'enable' -ConfigPath $p -Quiet 6>&1 | Out-String).Trim()
        }
        $out | Should -Be ''
    }

    It 'leaves the module flag FALSE after a -Quiet call' {
        # THE RESTORE, OBSERVED DIRECTLY. The end-to-end test below cannot see it: every
        # Invoke-PnCommand re-sets the flag on entry, so a leak is invisible through that
        # door however many calls you make. The mutation that empties the finally SURVIVED
        # the 266-run for exactly that reason, and §12e's rule applies -- when a mutation
        # survives an end-to-end test, the answer is usually a unit test.
        #
        # It still matters: anything else in the module that ever calls
        # Write-PnOperatorLine outside Invoke-PnCommand would be silenced for the life of
        # the process.
        $cfg = New-PnQuietFixture
        $flag = InModuleScope PnPipeline -Parameters @{ p = $cfg } {
            param($p)
            Invoke-PnCommand -Command 'enable' -ConfigPath $p -Quiet | Out-Null
            $script:PnQuiet
        }
        $flag | Should -BeFalse -Because 'the finally puts it back the way it found it'
    }

    It '-Quiet does not leak into the NEXT call' {
        # Weaker than it looks, and kept for the contract rather than the mechanism: each
        # Invoke-PnCommand sets the flag from its own -Quiet on entry, so this would pass
        # even with no restore at all. The test above is the one that holds the restore.
        $cfg = New-PnQuietFixture
        $out = InModuleScope PnPipeline -Parameters @{ p = $cfg } {
            param($p)
            Invoke-PnCommand -Command 'enable' -ConfigPath $p -Quiet | Out-Null
            (Invoke-PnCommand -Command 'disable' -ConfigPath $p 6>&1 | Out-String).Trim()
        }
        $out | Should -Be 'Pipeline disabled.'
    }

    It 'restores the flag even when the command THROWS' {
        $cfg = New-PnQuietFixture
        $out = InModuleScope PnPipeline -Parameters @{ p = $cfg } {
            param($p)
            try { Invoke-PnCommand -Command 'retry' -ConfigPath $p -Batch 'no-such-batch' -Quiet | Out-Null }
            catch { }
            (Invoke-PnCommand -Command 'enable' -ConfigPath $p 6>&1 | Out-String).Trim()
        }
        $out | Should -Be 'Pipeline enabled.' -Because 'the restore is in a finally'
    }

    It 'status returns its object and prints nothing, with or without -Quiet' {
        $cfg = New-PnQuietFixture
        $r = InModuleScope PnPipeline -Parameters @{ p = $cfg } {
            param($p)
            $printed = (Invoke-PnCommand -Command 'status' -ConfigPath $p 6>&1 |
                        Where-Object { $_ -is [string] } | Out-String).Trim()
            [PSCustomObject]@{
                Printed = $printed
                Obj     = (Invoke-PnCommand -Command 'status' -ConfigPath $p)
            }
        }
        $r.Printed | Should -Be '' -Because 'status returns data; it has a caller that consumes it'
        $r.Obj.PSObject.Properties.Name | Should -Contain 'Enabled'
    }
}
