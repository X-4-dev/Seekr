<#
    `status` RENDERS THE LOG TAIL, end to end, through a real powershell.exe -File.

    WRITTEN BECAUSE A BUG GOT PAST EVERYTHING ELSE. Phase E routed the CLI's three
    hand-indexed log parses through ConvertFrom-PnLogLine, and the first version passed the
    whole tail to the module as `(,$tail)`. That DOUBLE-WRAPS: the parameter arrives as an
    array containing the array, ForEach-Object yields one element that is itself an array,
    and binding it to [string]$Line throws. It would have failed on EVERY `status` call
    against a non-empty log.

    The full suite did not catch it. BatchBudget and DrainMode drive `pn-control.ps1
    status` in a child process, but their fixtures leave the log empty, so `$tail.Count`
    is 0 and this whole branch is skipped. The tail renderer was untested; §11c's lesson
    again, in the one part of the codebase that had just been reviewed twice.

    It is a child-process test on purpose (§9): the defect was in how the CLI passes an
    argument INTO the module, which nothing in-process can see.
#>

BeforeAll {
    $script:ctl = Join-Path (Split-Path -Parent $PSScriptRoot) 'pn-control.ps1'

    function New-PnTailFixture {
        param([string[]]$Lines)
        $root = Join-Path $TestDrive ('tail-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
        foreach ($d in @('logs', 'in', 'out')) {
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
    CompletedPath     = '/completed'
    MusicDownloadPath = '/music_download'
}
"@ | Set-Content -LiteralPath $cfg
        if ($Lines.Count -gt 0) {
            $f = Join-Path $root ("logs\pipeline-{0}.log" -f (Get-Date -Format 'yyyy-MM-dd'))
            Set-Content -LiteralPath $f -Value $Lines
        }
        return $cfg
    }

    function Invoke-Status {
        param([string]$ConfigPath)
        (& powershell.exe -NoProfile -ExecutionPolicy Bypass -File $script:ctl `
            status -ConfigPath $ConfigPath 2>&1 | Out-String)
    }
}

Describe 'status renders the log tail' {
    BeforeEach {
        $script:stamp = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
    }

    It 'renders well-formed lines by field, and never throws on the parameter binding' {
        $cfg = New-PnTailFixture -Lines @(
            "$script:stamp`tINFO`tloop`t`t`twatcher tick"
            "$script:stamp`tINFO`tship`tB1`tArtist\One`tshipped 0.03GB"
        )
        $out = Invoke-Status -ConfigPath $cfg

        # The binding failure the (,$tail) form produced, asserted by its message so a
        # regression names itself rather than merely losing a line.
        $out | Should -Not -Match 'Cannot process argument transformation'
        $out | Should -Not -Match 'Cannot convert value'

        $out | Should -Match 'ship\s+Artist\\One shipped 0\.03GB'
        $out | Should -Match 'loop\s+watcher tick'
    }

    It 'falls back to the RAW line when the shape is wrong' {
        $cfg = New-PnTailFixture -Lines @(
            "$script:stamp`tINFO`tloop`t`t`twatcher tick"
            'THIS LINE IS MALFORMED'
        )
        (Invoke-Status -ConfigPath $cfg) | Should -Match 'THIS LINE IS MALFORMED'
    }

    It 'falls back rather than THROWING when only the timestamp is unreadable' {
        # The old renderer did `([datetime]$p2[0])` with no guard on a six-field line, so
        # one bad stamp took the whole status render with it.
        $cfg = New-PnTailFixture -Lines @(
            "$script:stamp`tINFO`tloop`t`t`twatcher tick"
            "not-a-date`tWARN`tpull`tB1`tArtist\Two`tstack1 slow"
        )
        $out = Invoke-Status -ConfigPath $cfg
        $out | Should -Match 'not-a-date'
        $out | Should -Match 'verdict:' -Because 'the render must continue past a bad line'
    }

    It 'still reaches the verdict with an EMPTY log, which is what the other suites exercise' {
        $cfg = New-PnTailFixture -Lines @()
        (Invoke-Status -ConfigPath $cfg) | Should -Match 'verdict:'
    }

    It 'reads the NEWEST line for the "last event" clock' {
        # The tail's last line is what supplies $lastLevel/$lastEvent/$lastMessage to the
        # verdict. What THIS level can prove is that the CLI parses that line and dates it;
        # whether it then produces FAILING depends on a live watcher, which needs
        # DrainMode's decoy-process fixture.
        #
        # AND IT SHOULD NOT BE RE-PROVED HERE. The FAILING rule and its $logNewer
        # precedence are covered in-process by StatusVerdict.Tests.ps1 at ~0.12s; that
        # split is the whole point of Phase D (§4d). One end-to-end test per rule, for the
        # wiring, not the rule.
        $cfg = New-PnTailFixture -Lines @(
            "$script:stamp`tINFO`tloop`t`t`twatcher tick"
            "$script:stamp`tERROR`tassemble`t`t`tsource stack1 refused the listing"
        )
        $out = Invoke-Status -ConfigPath $cfg
        $out | Should -Match 'last event\s+\d{2}:\d{2}:\d{2}' -Because 'the newest line parsed and dated'
        $out | Should -Match 'ERROR\s+assemble\s+source stack1 refused the listing'
    }
}
