<#
    Phase E: ConvertFrom-PnLogLine, the other half of the log's contract.

    §4g found the six-field layout restated at SIX call sites in two files, each with its
    own hand-written indices -- `$f[2]` for the event, `$f[4]` for the album, `$f[5]` for
    the message -- and its own idea of what to do with a line that did not fit. Doing the
    work found THREE MORE in the diagnostic scripts (diagnose-assemble-ceiling.ps1 and
    diagnose-selection.ps1, which split the same lines twice), so the real count was nine
    across four files. A seventh field would have meant finding all nine; a reordering
    would have been silent at every one.

    THE ROUND TRIP IS THE POINT. Write-PnLog and ConvertTo-PnLogField own the way in;
    this owns the way out, and they now live in the same file so a change to one is in
    front of whoever changes the other. The first test below is the one that would catch a
    field being added, reordered or renamed.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'ConvertFrom-PnLogLine round-trips what Write-PnLog writes' {
    BeforeEach {
        $script:root = Join-Path $TestDrive ('log-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
        $script:cfg = @{ LogDir = (Join-Path $script:root 'logs') }
        New-Item -ItemType Directory -Path $script:cfg.LogDir -Force | Out-Null
    }

    It 'reads back every field the writer wrote' {
        # THE CONTRACT TEST. If a field is added, reordered or renamed, this is what fails
        # -- rather than nine call sites quietly reading the wrong column.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Write-PnLog -Config $c -Level 'WARN' -Event 'quarantine' -Batch 'B-42' `
                        -Album 'Artist\Album' -Message 'expected 12 output(s), found 11'
            $line = @(Get-Content -LiteralPath (Get-ChildItem -LiteralPath $c.LogDir -File)[0].FullName)[-1]
            ConvertFrom-PnLogLine -Line $line
        }
        $r.Level   | Should -Be 'WARN'
        $r.Event   | Should -Be 'quarantine'
        $r.Batch   | Should -Be 'B-42'
        $r.Album   | Should -Be 'Artist\Album'
        $r.Message | Should -Be 'expected 12 output(s), found 11'
        $r.Stamp   | Should -Not -BeNullOrEmpty
    }

    It 'survives a message that CONTAINED tabs and newlines' {
        # ConvertTo-PnLogField flattens these on the way in precisely so the six-field
        # shape holds. A .NET or WinSCP error carrying a newline is the realistic case.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Write-PnLog -Config $c -Level 'ERROR' -Event 'pull' `
                        -Message "line one`r`nline two`tindented"
            $line = @(Get-Content -LiteralPath (Get-ChildItem -LiteralPath $c.LogDir -File)[0].FullName)[-1]
            ConvertFrom-PnLogLine -Line $line
        }
        $r | Should -Not -BeNullOrEmpty -Because 'the flattening is what keeps it one line of six fields'
        $r.Event   | Should -Be 'pull'
        $r.Message | Should -Be 'line one line two indented'
    }

    It 'reads an empty album and an empty batch as empty, not as a missing field' {
        # Ship writes a rollup line with an EMPTY album field, and Notify counts on telling
        # that from a per-album line -- getting this wrong over-reported albums by one per
        # batch until it was fixed.
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            Write-PnLog -Config $c -Level 'INFO' -Event 'ship' -Message '3 album(s), 0.4MB in 0.1s'
            $line = @(Get-Content -LiteralPath (Get-ChildItem -LiteralPath $c.LogDir -File)[0].FullName)[-1]
            ConvertFrom-PnLogLine -Line $line
        }
        $r        | Should -Not -BeNullOrEmpty
        $r.Album  | Should -Be ''
        $r.Batch  | Should -Be ''
    }
}

Describe 'ConvertFrom-PnLogLine on input it cannot trust' {
    It 'returns $null for a line with too few fields' {
        InModuleScope PnPipeline {
            ConvertFrom-PnLogLine -Line "2026-09-22 08:00:00`tINFO`tassemble"
        } | Should -BeNullOrEmpty
    }

    It 'returns $null for an empty line and for $null' {
        InModuleScope PnPipeline { ConvertFrom-PnLogLine -Line '' }    | Should -BeNullOrEmpty
        InModuleScope PnPipeline { ConvertFrom-PnLogLine -Line $null } | Should -BeNullOrEmpty
    }

    It 'still returns the record when only the TIMESTAMP is unreadable' {
        # A line whose clock will not parse still has a level, an event and a message worth
        # having. Every caller that wants the time already guards for its absence.
        $r = InModuleScope PnPipeline {
            ConvertFrom-PnLogLine -Line "not-a-date`tERROR`tpull`tB1`tA\B`tstack1 unreachable"
        }
        $r        | Should -Not -BeNullOrEmpty
        $r.Stamp  | Should -BeNullOrEmpty
        $r.Level  | Should -Be 'ERROR'
        $r.Message | Should -Be 'stack1 unreachable'
    }

    It 'keeps a SEVENTH field out of the message rather than silently merging it' {
        # -split has no bound here, so a line with extra tabs yields extra elements. The
        # message is field six and stays field six; anything after it is not silently
        # appended to it.
        $r = InModuleScope PnPipeline {
            ConvertFrom-PnLogLine -Line "2026-09-22 08:00:00`tINFO`tship`tB1`tA\B`tthe message`textra"
        }
        $r.Message | Should -Be 'the message'
    }
}

Describe 'The timestamp is read invariant, not through the machine culture' {
    It 'parses the writer''s exact format' {
        $r = InModuleScope PnPipeline {
            ConvertFrom-PnLogLine -Line "2026-09-22 14:30:05`tINFO`tloop`t`t`ttick"
        }
        $r.Stamp.Year   | Should -Be 2026
        $r.Stamp.Month  | Should -Be 9
        $r.Stamp.Day    | Should -Be 22
        $r.Stamp.Hour   | Should -Be 14
        $r.Stamp.Minute | Should -Be 30
    }

    It 'gives the SAME answer under ar-SA, where this format genuinely does bite' {
        # MEASURED 2026-09-22: under ar-SA (default calendar UmAlQura) a culture-sensitive
        # parse of 'yyyy-MM-dd HH:mm:ss' FAILS -- 2026 is outside UmAlQura's range. It does
        # NOT return a wrong date, which is what an earlier version of this comment claimed.
        #
        # Failure is the point, because of HOW the old readers parsed: `[datetime]$f[0]` is
        # a CAST, not a TryParse, so it THROWS -- and pn-control.ps1 did it unguarded inside
        # the status renderer, where one unreadable stamp took the whole render down.
        #
        # Unlike the CreatedUtc field (ReviewFixes A4b), this exposure is real: an ISO-8601
        # string with a Z parses culture-independently, a plain stamp does not.
        $r = InModuleScope PnPipeline {
            $prev = [Threading.Thread]::CurrentThread.CurrentCulture
            try {
                [Threading.Thread]::CurrentThread.CurrentCulture = [Globalization.CultureInfo]::new('ar-SA')
                ConvertFrom-PnLogLine -Line "2026-09-22 14:30:05`tINFO`tloop`t`t`ttick"
            }
            finally { [Threading.Thread]::CurrentThread.CurrentCulture = $prev }
        }
        $r.Stamp.Year  | Should -Be 2026
        $r.Stamp.Month | Should -Be 9
        $r.Stamp.Day   | Should -Be 22
    }
}

Describe 'The daily summary counts through the parser' {
    It 'tells a ship ROLLUP line from a per-album ship line' {
        # The defect this guards: counting every `ship` line over-reported albums by
        # exactly one per batch, because Ship writes a rollup with an empty album field
        # and then one line per album.
        $lines = @(
            "2026-09-22 08:00:00`tINFO`tship`tB1`t`t3 album(s), 0.4MB in 0.1s"
            "2026-09-22 08:00:01`tINFO`tship`tB1`tA\One`tshipped 0.03GB"
            "2026-09-22 08:00:02`tINFO`tship`tB1`tA\Two`tshipped 0.04GB"
            "2026-09-22 08:00:03`tINFO`thousekeep`tB1`t`tdone"
        )
        $r = InModuleScope PnPipeline -Parameters @{ l = $lines } {
            param($l)
            $p = @($l | ForEach-Object { ConvertFrom-PnLogLine -Line $_ } | Where-Object { $null -ne $_ })
            [PSCustomObject]@{
                Albums    = @($p | Where-Object { $_.Event -eq 'ship' -and -not [string]::IsNullOrWhiteSpace($_.Album) }).Count
                Batches   = @($p | Where-Object { $_.Event -eq 'housekeep' }).Count
            }
        }
        $r.Albums  | Should -Be 2 -Because 'the rollup line is not an album'
        $r.Batches | Should -Be 1
    }
}
