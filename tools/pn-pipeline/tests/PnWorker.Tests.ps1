BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Wait-PnOutput' {
    It 'completes as soon as the expected number of outputs exist' {
        $r = InModuleScope PnPipeline {
            $script:t = [datetime]'2026-01-01T00:00:00'
            $script:calls = 0
            Wait-PnOutput -ExpectedCount 2 -StallTimeoutSeconds 180 -CeilingMinutes 60 `
                -GetNow { $script:t = $script:t.AddSeconds(5); return $script:t } `
                -ListFiles {
                    $script:calls++
                    if ($script:calls -ge 3) {
                        return @(
                            [PSCustomObject]@{ Name = 'a_pn.mp3'; Length = 10 },
                            [PSCustomObject]@{ Name = 'b_pn.mp3'; Length = 10 }
                        )
                    }
                    return @([PSCustomObject]@{ Name = 'a_pn.mp3'; Length = 10 })
                }
        }
        $r.Completed | Should -BeTrue
        $r.Reason    | Should -Be 'complete'
    }

    It 'declares a stall when nothing changes for the stall timeout' {
        $r = InModuleScope PnPipeline {
            $script:t = [datetime]'2026-01-01T00:00:00'
            Wait-PnOutput -ExpectedCount 5 -StallTimeoutSeconds 60 -CeilingMinutes 60 `
                -GetNow { $script:t = $script:t.AddSeconds(20); return $script:t } `
                -ListFiles { return @([PSCustomObject]@{ Name = 'a_pn.mp3'; Length = 10 }) }
        }
        $r.Completed | Should -BeFalse
        $r.Reason    | Should -Be 'stalled'
    }

    It 'does not declare a stall while the newest file keeps growing' {
        $r = InModuleScope PnPipeline {
            $script:t = [datetime]'2026-01-01T00:00:00'
            $script:len = 0
            Wait-PnOutput -ExpectedCount 2 -StallTimeoutSeconds 60 -CeilingMinutes 60 `
                -GetNow { $script:t = $script:t.AddSeconds(20); return $script:t } `
                -ListFiles {
                    # Grows until both files exist, then stops -- as a real file does
                    # once it is closed.
                    if ($script:len -lt 500) { $script:len += 100 }
                    if ($script:len -ge 500) {
                        return @(
                            [PSCustomObject]@{ Name = 'a_pn.mp3'; Length = $script:len },
                            [PSCustomObject]@{ Name = 'b_pn.mp3'; Length = 10 }
                        )
                    }
                    return @([PSCustomObject]@{ Name = 'a_pn.mp3'; Length = $script:len })
                }
        }
        $r.Completed | Should -BeTrue
    }

    It 'waits for a still-growing final file instead of completing on the count' {
        # The live-run regression: every expected output exists, but the last one is
        # still being written. Returning here shipped a file PN still had open.
        $r = InModuleScope PnPipeline {
            $script:t = [datetime]'2026-01-01T00:00:00'
            $script:len = 100
            $script:sawGrowth = 0
            $res = Wait-PnOutput -ExpectedCount 2 -StallTimeoutSeconds 600 -CeilingMinutes 60 -SettleSeconds 30 `
                -GetNow { $script:t = $script:t.AddSeconds(10); return $script:t } `
                -ListFiles {
                    # Both files present from the first call, but b keeps growing for
                    # a while before settling.
                    if ($script:len -lt 900) { $script:len += 100; $script:sawGrowth++ }
                    return @(
                        [PSCustomObject]@{ Name = 'a_pn.mp3'; Length = 500 },
                        [PSCustomObject]@{ Name = 'b_pn.mp3'; Length = $script:len }
                    )
                }
            [PSCustomObject]@{ Res = $res; Growth = $script:sawGrowth; Final = $script:len }
        }
        $r.Res.Completed | Should -BeTrue
        $r.Final         | Should -Be 900   # it waited for the file to stop growing
        $r.Growth        | Should -BeGreaterThan 1
    }

    It 'still completes immediately when settling is disabled' {
        $r = InModuleScope PnPipeline {
            $script:t = [datetime]'2026-01-01T00:00:00'
            Wait-PnOutput -ExpectedCount 1 -StallTimeoutSeconds 60 -CeilingMinutes 60 -SettleSeconds 0 `
                -GetNow { $script:t = $script:t.AddSeconds(5); return $script:t } `
                -ListFiles { return @([PSCustomObject]@{ Name = 'a_pn.mp3'; Length = 10 }) }
        }
        $r.Completed | Should -BeTrue
    }
}

Describe 'Test-PnFileReady' {
    It 'is true for a closed file and false for one held open for writing' {
        $p = Join-Path $TestDrive 'busy.bin'
        'x' | Set-Content -LiteralPath $p
        $closed = InModuleScope PnPipeline -Parameters @{ f = $p } { param($f); Test-PnFileReady -Path $f }

        $fs = [System.IO.File]::Open($p, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Write, [System.IO.FileShare]::Read)
        try {
            $open = InModuleScope PnPipeline -Parameters @{ f = $p } { param($f); Test-PnFileReady -Path $f }
        }
        finally { $fs.Close() }

        $closed | Should -BeTrue
        $open   | Should -BeFalse
    }

    It 'gives up at the absolute ceiling even while progressing' {
        $r = InModuleScope PnPipeline {
            $script:t = [datetime]'2026-01-01T00:00:00'
            $script:len = 0
            Wait-PnOutput -ExpectedCount 999 -StallTimeoutSeconds 600 -CeilingMinutes 1 `
                -GetNow { $script:t = $script:t.AddSeconds(10); return $script:t } `
                -ListFiles {
                    $script:len += 10
                    return @([PSCustomObject]@{ Name = 'a_pn.mp3'; Length = $script:len })
                }
        }
        $r.Completed | Should -BeFalse
        $r.Reason    | Should -Be 'ceiling'
    }
}

Describe 'Split-PnPipeBatch' {
    It 'keeps a small batch in a single message' {
        $r = InModuleScope PnPipeline {
            Split-PnPipeBatch -Paths @('C:\a.flac', 'C:\b.flac') -MaxBytes 4096
        }
        @($r).Count    | Should -Be 1
        @($r[0]).Count | Should -Be 2
    }

    It 'splits a batch that would exceed the message limit' {
        $r = InModuleScope PnPipeline {
            $paths = 1..50 | ForEach-Object { "C:\music\track-$_.flac" }
            Split-PnPipeBatch -Paths $paths -MaxBytes 200
        }
        @($r).Count | Should -BeGreaterThan 1
        # Every path survives the split exactly once.
        (($r | ForEach-Object { $_ }) | Measure-Object).Count | Should -Be 50
    }

    It 'never emits an empty chunk even for one oversized path' {
        $r = InModuleScope PnPipeline {
            Split-PnPipeBatch -Paths @('C:\a-very-long-path.flac') -MaxBytes 5
        }
        @($r).Count    | Should -Be 1
        @($r[0]).Count | Should -Be 1
    }

    It 'keeps every chunk within the byte budget once past the first path' {
        $r = InModuleScope PnPipeline {
            $paths = 1..40 | ForEach-Object { "C:\music\some-artist\track-$_.flac" }
            Split-PnPipeBatch -Paths $paths -MaxBytes 300
        }
        foreach ($chunk in $r) {
            if (@($chunk).Count -gt 1) {
                [System.Text.Encoding]::Default.GetByteCount(($chunk -join '|')) |
                    Should -BeLessOrEqual 300
            }
        }
    }
}

Describe 'Wait-PnProcessingStarted' {
    It 'reports started as soon as the output count rises above the baseline' {
        $r = InModuleScope PnPipeline {
            $script:n = 0
            Wait-PnProcessingStarted -FirstOutputTimeoutSeconds 30 -CountOutputs {
                $script:n++
                if ($script:n -ge 3) { return 5 }
                return 0
            }
        }
        $r.Started  | Should -BeTrue
        $r.Attempts | Should -Be 1
    }

    It 're-clicks once before giving up when nothing ever appears' {
        $r = InModuleScope PnPipeline {
            $script:retries = 0
            $res = Wait-PnProcessingStarted -FirstOutputTimeoutSeconds 6 `
                -CountOutputs { return 0 } `
                -Retry { $script:retries++ }
            [PSCustomObject]@{ Res = $res; Retries = $script:retries }
        }
        $r.Res.Started | Should -BeFalse
        $r.Retries     | Should -Be 1
    }

    It 'ignores output that was already there before the click' {
        # The baseline is taken first, so a non-empty output folder cannot be mistaken
        # for progress -- that would mask a missed click entirely.
        $r = InModuleScope PnPipeline {
            Wait-PnProcessingStarted -FirstOutputTimeoutSeconds 6 -CountOutputs { return 7 }
        }
        $r.Started | Should -BeFalse
    }
}

Describe 'Invoke-PnAddFolder' {
    It 'refuses a staging root that does not exist' {
        InModuleScope PnPipeline -Parameters @{ p = (Join-Path $TestDrive 'nope') } {
            param($p)
            { Invoke-PnAddFolder -Path $p } | Should -Throw '*does not exist*'
        }
    }
}

Describe 'Mock worker' {
    BeforeEach {
        $script:inRoot  = Join-Path $TestDrive '2process'
        $script:outRoot = Join-Path $TestDrive 'processed'
        foreach ($d in @($script:inRoot, $script:outRoot)) {
            if (Test-Path $d) { Remove-Item $d -Recurse -Force }
        }
        $a = Join-Path $script:inRoot 'Artist\One'
        $b = Join-Path $script:inRoot 'Artist\Two'
        New-Item -ItemType Directory -Path $a -Force | Out-Null
        New-Item -ItemType Directory -Path $b -Force | Out-Null
        New-Item -ItemType Directory -Path $script:outRoot -Force | Out-Null
        'x' | Set-Content (Join-Path $a '01.flac')
        'x' | Set-Content (Join-Path $a '02.flac')
        'x' | Set-Content (Join-Path $b '01.flac')
    }

    It 'mirrors the input tree into the output tree' {
        $r = InModuleScope PnPipeline -Parameters @{ i = $script:inRoot; o = $script:outRoot } {
            param($i, $o)
            $paths = @(Get-ChildItem -LiteralPath $i -File -Recurse | ForEach-Object { $_.FullName })
            (New-PnWorker -Config @{} -Kind 'Mock').ProcessBatch($i, $o, $paths)
        }
        $r.Success | Should -BeTrue
        Test-Path (Join-Path $script:outRoot 'Artist\One\01_pn.mp3') | Should -BeTrue
        Test-Path (Join-Path $script:outRoot 'Artist\One\02_pn.mp3') | Should -BeTrue
        Test-Path (Join-Path $script:outRoot 'Artist\Two\01_pn.mp3') | Should -BeTrue
    }

    It 'produces identically named tracks in different albums without collision' {
        $r = InModuleScope PnPipeline -Parameters @{ i = $script:inRoot; o = $script:outRoot } {
            param($i, $o)
            $paths = @(Get-ChildItem -LiteralPath $i -File -Recurse | ForEach-Object { $_.FullName })
            (New-PnWorker -Config @{} -Kind 'Mock').ProcessBatch($i, $o, $paths)
        }
        $r.Success | Should -BeTrue
        # 'Artist\One\01.flac' and 'Artist\Two\01.flac' both produce '01_pn.mp3'.
        (Get-ChildItem $script:outRoot -Recurse -Filter '01_pn.mp3').Count | Should -Be 2
    }

    It 'drops the outputs of an album named in DropRelPaths' {
        InModuleScope PnPipeline -Parameters @{ i = $script:inRoot; o = $script:outRoot } {
            param($i, $o)
            $paths = @(Get-ChildItem -LiteralPath $i -File -Recurse | ForEach-Object { $_.FullName })
            $w = New-PnWorker -Config @{} -Kind 'Mock'
            $w.DropRelPaths = @('Artist\Two')
            $w.ProcessBatch($i, $o, $paths) | Out-Null
        }
        Test-Path (Join-Path $script:outRoot 'Artist\One\01_pn.mp3') | Should -BeTrue
        Test-Path (Join-Path $script:outRoot 'Artist\Two\01_pn.mp3') | Should -BeFalse
    }
}

Describe 'Wait-PnDialogOpen' {
    It 'returns as soon as the dialog appears, without clicking again' {
        $r = InModuleScope PnPipeline {
            $script:clicks = 0
            $script:tick   = 0
            Wait-PnDialogOpen `
                -Click      { $script:clicks++ } `
                -FindDialog { [IntPtr]4242 } `
                -GetNow     { $script:tick++; ([datetime]'2026-01-01').AddSeconds($script:tick) } `
                -TimeoutSeconds 3 -Attempts 2 |
                Select-Object @{n='Handle';e={$_.Handle}}, @{n='Attempts';e={$_.Attempts}},
                              @{n='Clicks';e={$script:clicks}}
        }
        $r.Attempts | Should -Be 1
        $r.Clicks   | Should -Be 1
    }

    It 'clicks a second time when the first attempt produces no dialog' {
        # A missed ADD FOLDER click and a slow-to-open dialog look identical, and the
        # first is what a cold Platinum Notes produces. START has always re-clicked once
        # via Wait-PnProcessingStarted; ADD FOLDER threw on the first miss and, with the
        # batch already pulled, that cost a whole batch.
        $r = InModuleScope PnPipeline {
            $script:clicks = 0
            $script:tick   = 0
            Wait-PnDialogOpen `
                -Click      { $script:clicks++ } `
                -FindDialog { if ($script:clicks -ge 2) { [IntPtr]4242 } else { [IntPtr]::Zero } } `
                -GetNow     { $script:tick++; ([datetime]'2026-01-01').AddSeconds($script:tick) } `
                -TimeoutSeconds 3 -Attempts 2 |
                Select-Object @{n='Handle';e={$_.Handle}}, @{n='Attempts';e={$_.Attempts}},
                              @{n='Clicks';e={$script:clicks}}
        }
        $r.Attempts | Should -Be 2
        $r.Clicks   | Should -Be 2
        $r.Handle   | Should -Not -Be ([IntPtr]::Zero)
    }
}

Describe 'Assert-PnForegroundWindow' {
    It 'reports success once the window really is in the foreground' {
        $r = InModuleScope PnPipeline {
            $script:tries = 0
            Assert-PnForegroundWindow -Handle ([IntPtr]99) `
                -SetForeground { $script:tries++ } `
                -GetForeground { [IntPtr]99 } `
                -Attempts 3
        }
        $r | Should -BeTrue
    }

    It 'reports failure when the foreground lock keeps the window behind' {
        # SetForegroundWindow is REFUSED for a process that does not own the current
        # foreground window -- which is the case whenever the operator is clicking around
        # in the PowerShell terminal. GetWindowRect still returns Platinum Notes' true
        # screen coordinates even while it is obscured, so the computed point is right and
        # the synthetic click lands on whatever is on top instead. Discarding the BOOL made
        # that indistinguishable from a wrong coordinate.
        $r = InModuleScope PnPipeline {
            $script:tries = 0
            Assert-PnForegroundWindow -Handle ([IntPtr]99) `
                -SetForeground { $script:tries++ } `
                -GetForeground { [IntPtr]7 } `
                -Attempts 3
        }
        $r | Should -BeFalse
    }

    It 'retries before giving up' {
        $r = InModuleScope PnPipeline {
            $script:tries = 0
            $ok = Assert-PnForegroundWindow -Handle ([IntPtr]99) `
                -SetForeground { $script:tries++ } `
                -GetForeground { if ($script:tries -ge 2) { [IntPtr]99 } else { [IntPtr]7 } } `
                -Attempts 3
            [PSCustomObject]@{ Ok = $ok; Tries = $script:tries }
        }
        $r.Ok    | Should -BeTrue
        $r.Tries | Should -Be 2
    }
}

Describe 'Assert-PnForegroundWindow escalation' {
    It 'passes the attempt number so the caller can escalate its technique' {
        # No single method reliably wins the foreground from a console process, so
        # Set-PnForeground adds an ALT tap on attempt 2 and a minimise/restore on 3.
        # It can only do that if it is told which attempt it is on.
        $r = InModuleScope PnPipeline {
            $script:seen = @()
            $null = Assert-PnForegroundWindow -Handle ([IntPtr]99) `
                -SetForeground { param($n) $script:seen += $n } `
                -GetForeground { [IntPtr]7 } `
                -Attempts 3
            ,$script:seen
        }
        @($r) | Should -Be @(1, 2, 3)
    }
}
