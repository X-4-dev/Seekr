<#
    The inventory asks the server for the whole source in one command. It used to ask for
    one line per FILE and do the per-album summing on this side -- which meant carrying
    every filename across the wire to compute a few thousand totals.

    MEASURED on a real server, 3,000 albums / 30,000 files:

        find on the server, output discarded    2.5s
        the same find, output carried back     79.7s   (2.05 MB)
        aggregated server-side with awk         1.4s   (0.19 MB, 3,000 lines)

    WinSCP's ExecuteCommand moves output at roughly 27 KB/s, so the transport WAS the cost:
    the server did the work in 2.5s and spent 77s posting it. Summing per directory on the
    far side sends one line per album instead of one per file.

    Two things the format has to survive, and both are why the directory is the LAST field:
      * an album or artist name containing the separator -- 'AC|DC' is a real name;
      * find, not awk, deciding what counts as audio, using the same extension list this
        module uses, so the two cannot drift.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Get-PnSourceInventoryCommand' {

    It 'asks find to tag audio files, using this module''s own extension list' {
        $cmd = InModuleScope PnPipeline { Get-PnSourceInventoryCommand -Root '/completed' }
        foreach ($e in (InModuleScope PnPipeline { Get-PnAudioExtension })) {
            $cmd | Should -Match ([regex]::Escape("-iname '*$e'"))
        }
    }

    It 'puts the directory last, so a name containing the separator cannot shift the fields' {
        $cmd = InModuleScope PnPipeline { Get-PnSourceInventoryCommand -Root '/completed' }
        $cmd | Should -Match ([regex]::Escape('%h\n'))
        $cmd | Should -Not -Match ([regex]::Escape('%h|'))
    }

    It 'quotes the root and escapes an apostrophe in it' {
        $cmd = InModuleScope PnPipeline { Get-PnSourceInventoryCommand -Root "/srv/it's here" }
        $cmd | Should -Match ([regex]::Escape("'/srv/it'\''s here'"))
    }

    It 'pipes into awk so the summing happens on the server' {
        $cmd = InModuleScope PnPipeline { Get-PnSourceInventoryCommand -Root '/completed' }
        $cmd | Should -Match '\|\s*awk'
    }

    It 'reports a missing root with a sentinel rather than an exit code' {
        # Two things make exit codes useless here, both measured against a real server:
        # a pipeline exits with the status of its LAST command, so awk masks a find that
        # failed because the source was not mounted -- and WinSCP reported 0 even for an
        # explicit `exit 9`. An empty inventory then reads downstream as "the source is
        # empty" and Assemble sits IDLE against an unreachable source.
        $cmd = InModuleScope PnPipeline { Get-PnSourceInventoryCommand -Root '/completed' }
        $cmd | Should -Match 'PN_NO_ROOT'
        $cmd | Should -Match "\[ -d '/completed' \]"
    }

    It 'never uses `exit`, which closes the session WinSCP is holding open' {
        # `exit` inside ExecuteCommand terminates the shell channel: the NEXT call on that
        # session throws "Session has unexpectedly closed". The pinned scan session would
        # take the delete loop down with it.
        $cmd = InModuleScope PnPipeline { Get-PnSourceInventoryCommand -Root '/completed' }
        $cmd | Should -Not -Match '\bexit\b'
    }

    It 'keeps the channel talking every 10 seconds while find runs' {
        # WinSCP gives up on a channel silent for SshTimeoutSeconds (30 by default), and
        # awk says nothing until find has finished.
        $cmd = InModuleScope PnPipeline { Get-PnSourceInventoryCommand -Root '/completed' }
        $cmd | Should -Match 'while sleep 10 '
        $cmd | Should -Match 'echo PN_TICK'
    }

    It 'marks the end of its own output, so a truncated reply is detectable' {
        # ExecuteCommand buffers the whole reply; a listing that arrives cut short would
        # otherwise look like a smaller but perfectly healthy source.
        $cmd = InModuleScope PnPipeline { Get-PnSourceInventoryCommand -Root '/completed' }
        $cmd | Should -Match 'PN_OK'
    }
}

Describe 'ConvertFrom-PnFindAggregate' {

    It 'builds an album from one aggregate line' {
        $r = InModuleScope PnPipeline {
            ConvertFrom-PnFindAggregate -Output '9|123456|1755000000|/completed/Artist/Album' -Root '/completed'
        }
        @($r).Count      | Should -Be 1
        $r[0].RelPath    | Should -Be 'Artist\Album'
        $r[0].TrackCount | Should -Be 9
        $r[0].Bytes      | Should -Be 123456
        $r[0].LastWriteTime | Should -Be ([DateTimeOffset]::FromUnixTimeSeconds(1755000000).LocalDateTime)
    }

    It 'keeps a directory containing the separator, because it is the last field' {
        # 'AC|DC' is a real artist name and would otherwise shift every column.
        $r = InModuleScope PnPipeline {
            ConvertFrom-PnFindAggregate -Output '2|100|1755000000|/completed/AC|DC/Back in Black' -Root '/completed'
        }
        @($r).Count   | Should -Be 1
        $r[0].RelPath | Should -Be 'AC|DC\Back in Black'
    }

    It 'keeps a bracketed album name intact' {
        $r = InModuleScope PnPipeline {
            ConvertFrom-PnFindAggregate -Output '2|100|1755000000|/completed/A/Album One [2019]' -Root '/completed'
        }
        $r[0].RelPath | Should -Be 'A\Album One [2019]'
    }

    It 'treats a top-level entry holding audio directly as its own album' {
        $r = InModuleScope PnPipeline {
            ConvertFrom-PnFindAggregate -Output '1|10|1755000000|/completed/Flat Single' -Root '/completed'
        }
        $r[0].RelPath | Should -Be 'Flat Single'
    }

    It 'ignores the source root itself' {
        $r = InModuleScope PnPipeline {
            ConvertFrom-PnFindAggregate -Output '1|10|1755000000|/completed' -Root '/completed'
        }
        @($r).Count | Should -Be 0
    }

    It 'ignores a directory the server reported with no tracks' {
        $r = InModuleScope PnPipeline {
            $o = @('0|500|1755000000|/completed/A/Scans', '2|100|1755000000|/completed/A/Album') -join "`n"
            ConvertFrom-PnFindAggregate -Output $o -Root '/completed'
        }
        @($r).Count   | Should -Be 1
        $r[0].RelPath | Should -Be 'A\Album'
    }

    It 'skips a malformed line rather than losing the batch' {
        $r = InModuleScope PnPipeline {
            $o = @('not a line at all', 'x|y|z|/completed/A/Bad', '2|100|1755000000|/completed/A/Good') -join "`n"
            ConvertFrom-PnFindAggregate -Output $o -Root '/completed'
        }
        @($r).Count   | Should -Be 1
        $r[0].RelPath | Should -Be 'A\Good'
    }

    It 'parses nothing from space-separated output, which is why the separator is a pipe' {
        # A tab does not survive WinSCP's ExecuteCommand -- it arrives as a space, and the
        # result is a healthy-looking inventory of zero albums that reads downstream as "the
        # source is empty". Found against a real server; pinned here so a change back fails.
        $r = InModuleScope PnPipeline {
            ConvertFrom-PnFindAggregate -Output '2 100 1755000000 /completed/A/Album' -Root '/completed'
        }
        @($r).Count | Should -Be 0
    }

    It 'returns nothing for empty output' {
        $r = InModuleScope PnPipeline { ConvertFrom-PnFindAggregate -Output '' -Root '/completed' }
        @($r).Count | Should -Be 0
    }

    It 'tolerates a root written with a trailing slash' {
        $r = InModuleScope PnPipeline {
            ConvertFrom-PnFindAggregate -Output '2|100|1755000000|/completed/A/Album' -Root '/completed/'
        }
        $r[0].RelPath | Should -Be 'A\Album'
    }

    It 'returns albums oldest first' {
        $r = InModuleScope PnPipeline {
            $o = @('1|10|1755000000|/completed/New/Album',
                   '1|10|1700000000|/completed/Old/Album') -join "`n"
            ConvertFrom-PnFindAggregate -Output $o -Root '/completed'
        }
        @($r.RelPath) | Should -Be @('Old\Album', 'New\Album')
    }

    It 'handles a large listing without falling over' {
        $n = InModuleScope PnPipeline {
            $sb = New-Object System.Text.StringBuilder
            for ($i = 1; $i -le 5000; $i++) {
                [void]$sb.AppendLine("10|1000|1755000000|/completed/Artist $i/Album")
            }
            @(ConvertFrom-PnFindAggregate -Output $sb.ToString() -Root '/completed').Count
        }
        $n | Should -Be 5000
    }
}

Describe 'An album whose byte total exceeds what awk prints as an integer' {
    <#
        THE 2026-09-07 INCIDENT, and the reason every line here is real.

        `b[d] += $2` makes b[d] a NUMBER, so `print` renders it through CONVFMT
        ('%.6g'). mawk -- Debian's awk, and so the awk on every download stack --
        only short-circuits to integer form when the value fits a 32-bit int. Above
        2^31 (2.147GB) the sum arrives as '2.63586e+09', [long]::TryParse refuses it,
        and the album is dropped.

        m[d] is NOT affected, and that asymmetry is the tell: `m[d] = $3` assigns a
        FIELD, which keeps its original string, so the mtime arrives in full precision
        beside a byte count in scientific notation.

        MEASURED CONSEQUENCE: albums over 2.147GB were invisible to the inventory
        route from the day it shipped. Small ones drained normally, box sets piled up,
        and once a host held nothing BUT oversized albums its listing read as empty --
        which Update-PnFleetDisposition turned into 'drained', the one irreversible
        verdict in the design.
    #>

    BeforeAll {
        # Captured verbatim from downloader2, 2026-09-07.
        $script:sci = '90|2.63586e+09|1788795479.5791880750|/completed/The Smashing Pumpkins/The Aeroplane Flies High'
    }

    It 'does not silently drop the album' {
        $n = InModuleScope PnPipeline -Parameters @{ line = $script:sci } {
            param($line)
            $u = 0
            @(ConvertFrom-PnFindAggregate -Output $line -Root '/completed' -Unparsed ([ref]$u)).Count + $u
        }
        # Either it parses, or it is COUNTED. What it must never be is nothing at all.
        $n | Should -BeGreaterThan 0
    }

    It 'reports the line it could not read, so zero albums is not read as an empty source' {
        $u = InModuleScope PnPipeline -Parameters @{ line = $script:sci } {
            param($line)
            $c = 0
            [void]@(ConvertFrom-PnFindAggregate -Output $line -Root '/completed' -Unparsed ([ref]$c))
            $c
        }
        $u | Should -Be 1
    }

    It 'counts a malformed line but not a legitimately excluded one' {
        # The root itself is EXCLUDED BY DESIGN, not unread; counting it would make
        # every healthy source look suspect.
        $u = InModuleScope PnPipeline {
            $c = 0
            $o = @('1|10|1755000000|/completed',
                   'this is not an aggregate line') -join "`n"
            [void]@(ConvertFrom-PnFindAggregate -Output $o -Root '/completed' -Unparsed ([ref]$c))
            $c
        }
        $u | Should -Be 1
    }

    It 'ignores the command sentinels rather than counting them as damage' {
        $u = InModuleScope PnPipeline {
            $c = 0
            $o = @('1|10|1755000000|/completed/A/Album', 'PN_FILES 12', 'PN_OK') -join "`n"
            [void]@(ConvertFrom-PnFindAggregate -Output $o -Root '/completed' -Unparsed ([ref]$c))
            $c
        }
        $u | Should -Be 0
    }
}

Describe 'Get-PnSourceInventoryCommand -- the number format is ours, not awk''s' {

    It 'formats the byte sum itself instead of letting CONVFMT choose' {
        # printf '%.0f' renders a double in full decimal at any magnitude. Plain
        # `print` hands the choice to the awk on the far side, which is how a 2.6GB
        # album arrived as '2.63586e+09'.
        $cmd = InModuleScope PnPipeline { Get-PnSourceInventoryCommand -Root '/completed' }
        $cmd | Should -Match ([regex]::Escape('printf'))
        $cmd | Should -Match ([regex]::Escape('%.0f'))
        $cmd | Should -Not -Match ([regex]::Escape('print t[d] "|"'))
    }

    It 'reports how many files it saw, so "no albums" can be checked against something' {
        # The corroboration the drained verdict never had: 0 albums beside a non-zero
        # file count is a listing that failed, not a host that is empty.
        $cmd = InModuleScope PnPipeline { Get-PnSourceInventoryCommand -Root '/completed' }
        $cmd | Should -Match 'PN_FILES'
    }
}
