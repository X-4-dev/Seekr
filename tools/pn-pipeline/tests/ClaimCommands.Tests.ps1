BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Claim command primitives' {
    It 'quotes an apostrophe so it cannot end the shell word' {
        InModuleScope PnPipeline { ConvertTo-PnShellQuote -Value "Guns N' Roses" } |
            Should -Be "'Guns N'\'' Roses'"
    }

    It 'formats and reads slots' {
        InModuleScope PnPipeline { Format-PnClaimSlot -Index 7 } | Should -Be 'a0007'
        InModuleScope PnPipeline { Get-PnClaimSlotIndex -Slot 'a0042' } | Should -Be 42
        InModuleScope PnPipeline { Get-PnClaimSlotIndex -Slot 'x' } | Should -Be 0
    }

    It 'refuses a relative root and a glob root' {
        { InModuleScope PnPipeline { Assert-PnClaimRoot -Root 'completed' } } | Should -Throw
        { InModuleScope PnPipeline { Assert-PnClaimRoot -Root '/c[1]' } } | Should -Throw '*glob*'
    }

    It 'refuses an unsafe word' {
        { InModuleScope PnPipeline { Assert-PnShellWord -Value 'a;b' -What 'x' } } | Should -Throw
        { InModuleScope PnPipeline { Assert-PnShellWord -Value 'a0001' -What 'x' } } | Should -Not -Throw
    }

    It 'joins a template into one line and refuses an unfilled placeholder' {
        InModuleScope PnPipeline {
            ConvertTo-PnOneLineScript -Template "a=@@A@@;`n  echo `$a;" -Values @{ A = '1' }
        } | Should -Be 'a=1; echo $a;'
        { InModuleScope PnPipeline { ConvertTo-PnOneLineScript -Template 'x=@@B@@' -Values @{} } } |
            Should -Throw '*@@B@@*'
    }
}

Describe 'Verdict parsers' {
    It 'reads indexed verdicts, ignoring noise, unknown words and out-of-range indexes' {
        $v = InModuleScope PnPipeline {
            ConvertFrom-PnIndexedVerdict -Output "junk`nWON|1`nBOGUS|2`nLOST|3`nWON|9`nRELEASED|2| (2)" `
                -Allowed @('WON', 'LOST', 'RELEASED') -Count 3
        }
        $v[1].Verdict | Should -Be 'WON'
        $v[3].Verdict | Should -Be 'LOST'
        $v[2].Verdict | Should -Be 'RELEASED'
        $v[2].Extra   | Should -Be ' (2)'
        $v.ContainsKey(9) | Should -BeFalse
    }

    It 'reads keyed verdicts' {
        $v = @(InModuleScope PnPipeline {
            ConvertFrom-PnKeyedVerdict -Output "RELEASED|a0001|`nSTUCK|2026-09-13T1628/a0002" -Allowed @('RELEASED', 'STUCK')
        })
        $v.Count | Should -Be 2
        $v[1].Key | Should -Be '2026-09-13T1628/a0002'
    }

    It 'finds the sentinel and the owner detail' {
        (InModuleScope PnPipeline { Get-PnClaimSentinel -Output "PN_OWNER|.owner-abc`n" }).Detail | Should -Be '.owner-abc'
        (InModuleScope PnPipeline { Get-PnClaimSentinel -Output "WON|1`nPN_OK" }).Name | Should -Be 'PN_OK'
        (InModuleScope PnPipeline { Get-PnClaimSentinel -Output 'WON|1' }).Name | Should -Be ''
    }
}

Describe 'Get-PnClaimCommand' {
    BeforeAll {
        $script:items = @(
            [PSCustomObject]@{ Slot = 'a0001'; RelPath = 'AC|DC\Back in Black' },
            [PSCustomObject]@{ Slot = 'a0002'; RelPath = "Guns N' Roses\Appetite" })
        $script:cmd = InModuleScope PnPipeline -Parameters @{ i = $script:items } {
            param($i) Get-PnClaimCommand -Root '/completed' -Name 'pnA' -Token ('a' * 32) -BatchId '2026-09-13T1628' -Items $i
        }
    }

    It 'is one line with no exit' {
        $script:cmd | Should -Not -Match "`n"
        $script:cmd | Should -Not -Match '\bexit\b'
    }

    It 'takes the slot off the FRONT of each word, so a | in the path cannot shift it' {
        $script:cmd | Should -Match ([regex]::Escape("'a0001|AC|DC/Back in Black'"))
        $script:cmd | Should -Match ([regex]::Escape('slot=${x%%|*}; rel=${x#*|}'))
    }

    It 'escapes an apostrophe in a path' {
        $script:cmd | Should -Match ([regex]::Escape("'a0002|Guns N'\'' Roses/Appetite'"))
    }

    It 'checks the device before mv and the inode after' {
        # EXACT statements, not keywords: a mutation that turns the device test into
        # `elif false` still contains 'XDEV', and IndexOf of a removed string is -1, which
        # is "less than" anything.
        $guard = 'elif [ "$(stat -c %d "$s")" != "$rd" ]; then echo "XDEV|$i";'
        $inode = 'if [ "$(stat -c %d:%i "$d" 2>/dev/null)" = "$rd:$ino" ]; then echo "WON|$i"; else echo "COPIED|$i"; fi;'
        $script:cmd.IndexOf($guard) | Should -BeGreaterThan -1
        $script:cmd.IndexOf($inode) | Should -BeGreaterThan -1
        $script:cmd.IndexOf($guard) | Should -BeLessThan $script:cmd.IndexOf('mv -T -- "$s" "$d"')
    }

    It 'refuses an unsafe path before composing anything' {
        {
            InModuleScope PnPipeline {
                Get-PnClaimCommand -Root '/completed' -Name 'pnA' -Token ('a' * 32) -BatchId 'b1' `
                    -Items @([PSCustomObject]@{ Slot = 'a0001'; RelPath = '..\..\etc' })
            }
        } | Should -Throw '*unsafe*'
    }

    It 'refuses an empty item list' {
        { InModuleScope PnPipeline { Get-PnClaimCommand -Root '/c' -Name 'p' -Token ('a' * 32) -BatchId 'b' -Items @() } } |
            Should -Throw
    }
}
