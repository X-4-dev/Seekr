<#
    What an operator sees and can do about cooling albums and down sources (spec G), and
    the trace command (spec H).
#>
BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
    . "$PSScriptRoot\ClaimTestHelpers.ps1"

    function New-QoConfig {
        param([string]$Dir, [string]$Root = '')
        if (-not $Root) { $Root = "$Dir\root" }
        New-Item -ItemType Directory -Path $Dir -Force | Out-Null
        $p = Join-Path $Dir 'config.psd1'
        @(
            '@{'
            "    Root = '$Root'"
            "    DownloadSession = 'x'"
            "    CompletedPath = '/completed'"
            "    MusicDownloadPath = '/music_download'"
            "    LocalCompletedRoot = '$Dir\stack'"
            "    LocalMusicDownloadRoot = '$Dir\dest'"
            "    PnExePath = 'C:\Windows\System32\notepad.exe'"
            "    PnInputDir = '$Dir\in'"
            "    PnOutputDir = '$Dir\out'"
            "    NtfyUrl = 'http://127.0.0.1:9/x'"
            "    PipelineName = 'pnA'"
            '}'
        ) -join "`r`n" | Set-Content -LiteralPath $p -Encoding UTF8
        return $p
    }
}

Describe 'status reports cooling albums and down sources' {
    It 'counts cooling albums, gives the earliest time one is eligible, and lists down sources' {
        $dir = Join-Path $TestDrive 'st'
        $p = New-QoConfig -Dir $dir
        $st = InModuleScope PnPipeline -Parameters @{ p = $p } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            $null = Set-PnPullGiveUp -Config $c -Key (Get-PnPullAttemptKey -Source 'ovf-1' -RelPath 'A\One') -Release 't1b1'
            $null = Set-PnPullGiveUp -Config $c -Key (Get-PnPullAttemptKey -Source 'ovf-1' -RelPath 'A\Two') -Release 't1b1' -Now (Get-Date).AddHours(-0.5)
            $m = New-PnManifest -BatchId '2026-09-30T120000' -Units @() -Now (Get-Date)
            $null = Set-PnSourceDown -Manifest $m -Source 'ovf-2' -Why 'touch unanswered'
            Save-PnManifest -Config $c -Manifest $m
            Invoke-PnCommand -ConfigPath $p -Command status -TransferKind Local
        }
        $st.Cooling | Should -Be 2
        ([datetime]::Parse($st.CoolingNextUtc)).ToUniversalTime() | Should -BeLessThan (Get-Date).ToUniversalTime().AddMinutes(31)
        @($st.SourcesDown).Count | Should -Be 1
        @($st.SourcesDown)[0].Source | Should -Be 'ovf-2'
    }

    It 'reports nothing cooling and nothing down on a quiet box' {
        $p = New-QoConfig -Dir (Join-Path $TestDrive 'quiet')
        $st = Invoke-PnCommand -ConfigPath $p -Command status -TransferKind Local
        $st.Cooling | Should -Be 0
        $st.CoolingNextUtc | Should -Be ''
        @($st.SourcesDown).Count | Should -Be 0
    }
}

Describe 'retry -Source' {
    It 'clears that source''s pull counters so its albums are selectable again' {
        $dir = Join-Path $TestDrive 'rs'
        $p = New-QoConfig -Dir $dir
        $left = InModuleScope PnPipeline -Parameters @{ p = $p } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            foreach ($r in 'A\One', 'A\Two') { $null = Set-PnPullGiveUp -Config $c -Key (Get-PnPullAttemptKey -Source 'ovf-1' -RelPath $r) -Release 't1b1' }
            $null = Set-PnPullGiveUp -Config $c -Key (Get-PnPullAttemptKey -Source 'stack2' -RelPath 'A\One') -Release 't1b1'
            Invoke-PnCommand -ConfigPath $p -Command retry -Source 'ovf-1' -TransferKind Local -Quiet
            (Get-PnPullCoolOffIndex -Config $c).Count
        }
        $left | Should -Be 1
    }

    It 'refuses -Album together with -Source instead of clearing every counter of the source' {
        $dir = Join-Path $TestDrive 'ras'
        $p = New-QoConfig -Dir $dir
        $r = InModuleScope PnPipeline -Parameters @{ p = $p } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            foreach ($rel in 'A\One', 'A\Two') { $null = Set-PnPullGiveUp -Config $c -Key (Get-PnPullAttemptKey -Source 'ovf-1' -RelPath $rel) -Release 't1b1' }
            $threw = $null
            try { Invoke-PnCommand -ConfigPath $p -Command retry -Album 'A\One' -Source 'ovf-1' -TransferKind Local -Quiet }
            catch { $threw = $_.Exception.Message }
            [PSCustomObject]@{ Threw = $threw; Cooling = (Get-PnPullCoolOffIndex -Config $c).Count }
        }
        $r.Threw   | Should -Match 'ONE of -Album, -Batch or -Source'
        $r.Cooling | Should -Be 2 -Because 'a refused command changes nothing'
    }

    It 'refuses a single-source config''s default name, which has no per-source counters' {
        $p = New-QoConfig -Dir (Join-Path $TestDrive 'rd')
        { Invoke-PnCommand -ConfigPath $p -Command retry -Source 'default' -TransferKind Local -Quiet } | Should -Throw '*-Album*'
    }

    It 'writes an operator line to the pipeline log, so the trail shows who changed what' {
        $dir = Join-Path $TestDrive 'rsl'
        $p = New-QoConfig -Dir $dir
        $rec = InModuleScope PnPipeline -Parameters @{ p = $p } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            $null = Set-PnPullGiveUp -Config $c -Key (Get-PnPullAttemptKey -Source 'ovf-1' -RelPath 'A\One') -Release 't1b1'
            Invoke-PnCommand -ConfigPath $p -Command retry -Source 'ovf-1' -TransferKind Local -Quiet
            @(Get-PnDecisionLine -Config $c -Event 'operator')[0]
        }
        $rec.Message | Should -Match "^cleared 1 pull counter\(s\) for 'ovf-1'; cause: pn-pipeline\.ps1 retry -Source ovf-1 \(operator\); next: "
    }
}

Describe 'trace' {
    It 'prints one album''s history across days, oldest first, and nothing about other albums' {
        $dir = Join-Path $TestDrive 'tr'
        $p = New-QoConfig -Dir $dir
        $lines = InModuleScope PnPipeline -Parameters @{ p = $p } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            $yesterday = [System.IO.Path]::Combine($c.LogDir, ('pipeline-{0}.log' -f (Get-Date).AddDays(-1).ToString('yyyy-MM-dd')))
            "$((Get-Date).AddDays(-1).ToString('yyyy-MM-dd')) 10:00:00`tWARN`tattempt`tB0`tA\One`tpull attempt 1 of 3 failed; cause: x; next: y" |
                Set-Content -LiteralPath $yesterday -Encoding UTF8
            Write-PnDecision -Config $c -Level 'WARN' -Event 'giveup' -Batch 'B1' -Album 'A\One' -What 'gave up' -Cause 'c' -Next 'n'
            Write-PnDecision -Config $c -Level 'WARN' -Event 'giveup' -Batch 'B1' -Album 'A\Two' -What 'gave up' -Cause 'c' -Next 'n'
            @(Invoke-PnCommand -ConfigPath $p -Command trace -Album 'a\one' -TransferKind Local | ForEach-Object { $_.Line })
        }
        $lines.Count | Should -Be 2
        $lines[0] | Should -Match 'attempt'
        $lines[1] | Should -Match 'giveup.*gave up; cause: c; next: n'
    }

    It 'keeps lines written in the same second in the order they were written' {
        # The stamp has one-second resolution and 5.1's Sort-Object is not stable.
        $dir = Join-Path $TestDrive 'tro'
        $p = New-QoConfig -Dir $dir
        $whats = InModuleScope PnPipeline -Parameters @{ p = $p } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            $f = [System.IO.Path]::Combine($c.LogDir, ('pipeline-{0}.log' -f (Get-Date).ToString('yyyy-MM-dd')))
            $stamp = (Get-Date).ToString('yyyy-MM-dd') + ' 10:00:00'
            @(foreach ($i in 1..40) { "$stamp`tINFO`tattempt`tB1`tA\One`tline $i; cause: c; next: n" }) |
                Set-Content -LiteralPath $f -Encoding UTF8
            @(Invoke-PnCommand -ConfigPath $p -Command trace -Album 'A\One' -TransferKind Local | ForEach-Object { ($_.Message -split ';')[0] })
        }
        $whats | Should -Be @(foreach ($i in 1..40) { "line $i" })
    }

    It 'follows a source through the lines that name it' {
        $dir = Join-Path $TestDrive 'trs'
        $p = New-QoConfig -Dir $dir
        $n = InModuleScope PnPipeline -Parameters @{ p = $p } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            Write-PnDecision -Config $c -Level 'WARN' -Event 'outage' -Batch 'B1' -What "'ovf-1' is DOWN" -Cause 'c' -Next 'n'
            Write-PnDecision -Config $c -Level 'WARN' -Event 'outage' -Batch 'B1' -What "'ovf-10' is DOWN" -Cause 'c' -Next 'n'
            @(Invoke-PnCommand -ConfigPath $p -Command trace -Source 'ovf-1' -TransferKind Local).Count
        }
        $n | Should -Be 1 -Because "'ovf-10' is not 'ovf-1'"
    }

    It 'asks for an album or a source' {
        $p = New-QoConfig -Dir (Join-Path $TestDrive 'trn')
        { Invoke-PnCommand -ConfigPath $p -Command trace -TransferKind Local } | Should -Throw '*-Album*-Source*'
    }
}

Describe 'pn-control.ps1 status shows cooling albums and down sources' {
    <#
        Show-PnState is only reachable through the script, so it is run the way an operator
        runs it: a child powershell.exe on a copy of the pipeline folder.
    #>
    BeforeAll {
        $script:psExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
        $src = Split-Path -Parent $PSScriptRoot
        $script:ctl = Join-Path $TestDrive 'ctl'
        New-Item -ItemType Directory -Path $script:ctl -Force | Out-Null
        foreach ($item in @('PnPipeline.psd1', 'PnPipeline.psm1', 'pn-control.ps1')) {
            Copy-Item -LiteralPath (Join-Path $src $item) -Destination $script:ctl
        }
        foreach ($dir in @('Private', 'Public')) { Copy-Item -LiteralPath (Join-Path $src $dir) -Destination $script:ctl -Recurse }
        # Root BESIDE the copied code folder, never in it: 2.53.0 refuses that (Assert-PnRootOutsideCode).
        $script:cfgPath = New-QoConfig -Dir $script:ctl -Root (Join-Path $TestDrive 'ctl-root')
    }

    It 'prints the cooling count with its next time, a Down line per source, and survives an unreadable time' {
        InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            $null = Set-PnPullGiveUp -Config $c -Key (Get-PnPullAttemptKey -Source 'ovf-1' -RelPath 'A\One') -Release 't1b1'
            $m = New-PnManifest -BatchId '2026-09-30T120000' -Units @() -Now (Get-Date)
            $null = Set-PnSourceDown -Manifest $m -Source 'ovf-2' -Why 'touch unanswered'
            $m.SourceDown = @($m.SourceDown) + @([PSCustomObject]@{ Source = 'ovf-3'; SinceUtc = 'torn'; Why = 'hand-edited' })
            Save-PnManifest -Config $c -Manifest $m
        }
        $out = Join-Path $TestDrive 'o.txt'; $err = Join-Path $TestDrive 'e.txt'
        $p = Start-Process -FilePath $script:psExe -Wait -PassThru -NoNewWindow -RedirectStandardOutput $out -RedirectStandardError $err -ArgumentList @(
            '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', (Join-Path $script:ctl 'pn-control.ps1'), 'status',
            '-ScriptRoot', $script:ctl, '-TaskName', 'PnQuarantineOperatorNoSuchTask')
        $text = [string](Get-Content -LiteralPath $out -Raw) + [string](Get-Content -LiteralPath $err -Raw)
        $p.ExitCode | Should -Be 0 -Because $text
        $text | Should -Match 'Cooling\s+1 album\(s\) cooling off after failed pulls \(next eligible \d{4}-\d\d-\d\d \d\d:\d\d\)'
        $text | Should -Match "Down\s+'ovf-2' not answering since \d\d:\d\d: touch unanswered"
        $text | Should -Match "Down\s+'ovf-3' not answering since \(unknown\): hand-edited"
        $text | Should -Match 'Batch\s+0 album\(s\), 0 track\(s\), 0 quarantined, 0 ceded'
    }
}
