<#
    RULE 4: COUNTS MUST ADD UP (2.53.0, spec 3.4). Batch 2026-10-14T125645 handed PN 1371
    tracks. Wait-PnOutput counted every *_pn.* under PnOutputDir, reached 1371 while PN was
    still mastering a lost batch's 4249 stray tracks, and logged reason=complete; Collect then
    found 62 albums short. It now waits for each output by NAME, and any output nobody handed
    over stops the batch at once.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
    $script:out = 'C:\pnx\out'

    function New-Out {
        param([string]$Rel, [long]$Length = 10)
        [PSCustomObject]@{ Name = (Split-Path -Leaf $Rel); Length = $Length; FullName = (Join-Path $script:out $Rel) }
    }
}

Describe 'Output keys' {
    It 'keys an output by its folder and its name up to the last _pn, whatever follows' {
        $r = InModuleScope PnPipeline -Parameters @{ o = $script:out } {
            param($o)
            @((Get-PnOutputKey -Root $o -Path "$o\A\B\01 Song_pn.mp3"),
              (Get-PnOutputKey -Root $o -Path "$o\A\B\01 Song_pn.mp3.tmp"),
              (Get-PnOutputKey -Root $o -Path "$o\A\B\01 Song_pn.flac"),
              (Get-PnOutputKey -Root $o -Path "$o\A\B\a_pnb_pn.mp3"))
        }
        $r[0] | Should -Be 'a\b\01 song_pn'
        $r[1] | Should -Be 'a\b\01 song_pn' -Because 'PN''s temporary is the same output, not an unexpected one'
        $r[2] | Should -Be 'a\b\01 song_pn'
        $r[3] | Should -Be 'a\b\a_pnb_pn'
    }

    It 'predicts the key from the input, the way PN names its output' {
        $r = InModuleScope PnPipeline {
            Get-PnExpectedOutputKey -InputRoot 'C:\pnx\in' -Path 'C:\pnx\in\_src_s1\A\B\01 Song.v2.flac'
        }
        $r | Should -Be '_src_s1\a\b\01 song.v2_pn'
    }
}

Describe 'Wait-PnOutput with expected keys' {
    It 're-creates 10-14: 1371 expected outputs present plus strays does NOT complete -- it stops' {
        $keys  = @(1..1371 | ForEach-Object { "a\b{0}\{1:d4}_pn" -f [math]::Floor($_ / 10), $_ })
        $files = @($keys | ForEach-Object { New-Out -Rel "$_.mp3" }) +
                 @(1..3 | ForEach-Object { New-Out -Rel "_src_downloader3\Lost\Album\0$($_)_pn.mp3" })
        $r = InModuleScope PnPipeline -Parameters @{ k = $keys; f = $files; o = $script:out } {
            param($k, $f, $o)
            $script:t = [datetime]'2026-10-14T12:00:00'
            Wait-PnOutput -ExpectedKeys $k -OutputRoot $o -StallTimeoutSeconds 180 -CeilingMinutes 60 -SettleSeconds 0 `
                -GetNow { $script:t } -ListFiles { $script:t = $script:t.AddSeconds(5); $f }
        }
        $r.Completed       | Should -BeFalse
        $r.Reason          | Should -Be 'unexpected'
        $r.UnexpectedCount | Should -Be 3
        @($r.Unexpected)[0] | Should -Be '_src_downloader3\Lost\Album\01_pn.mp3'
    }

    It 'completes when every expected name exists in another extension, and a PN temporary is no stray' {
        $r = InModuleScope PnPipeline -Parameters @{ o = $script:out } {
            param($o)
            $script:t = [datetime]'2026-10-14T12:00:00'
            $script:n = 0
            Wait-PnOutput -ExpectedKeys @('a\b\01_pn', 'a\b\02_pn') -OutputRoot $o -StallTimeoutSeconds 180 -CeilingMinutes 60 -SettleSeconds 10 `
                -GetNow { $script:t } -ListFiles {
                    $script:t = $script:t.AddSeconds(5); $script:n++
                    $l = @([PSCustomObject]@{ Name = '01_pn.mp3'; Length = 5; FullName = "$o\a\b\01_pn.mp3" })
                    if ($script:n -lt 3) { $l += [PSCustomObject]@{ Name = '02_pn.mp3.tmp'; Length = $script:n; FullName = "$o\a\b\02_pn.mp3.tmp" } }
                    else { $l += [PSCustomObject]@{ Name = '02_pn.mp3'; Length = 5; FullName = "$o\a\b\02_pn.mp3" } }
                    $l
                }
        }
        $r.Completed | Should -BeTrue
    }

    It 'does not complete on the count alone: a missing name stalls' {
        $r = InModuleScope PnPipeline -Parameters @{ o = $script:out } {
            param($o)
            $script:t = [datetime]'2026-10-14T12:00:00'
            Wait-PnOutput -ExpectedKeys @('a\b\01_pn', 'a\b\02_pn') -OutputRoot $o -StallTimeoutSeconds 30 -CeilingMinutes 60 -SettleSeconds 0 `
                -GetNow { $script:t } -ListFiles {
                    $script:t = $script:t.AddSeconds(5)
                    @([PSCustomObject]@{ Name = '01_pn.mp3'; Length = 5; FullName = "$o\a\b\01_pn.mp3" },
                      [PSCustomObject]@{ Name = '01_pn.flac'; Length = 5; FullName = "$o\a\b\01_pn.flac" })
                }
        }
        $r.Reason | Should -Be 'stalled'
    }
}

Describe 'Outputs of inbox files the batch owns but did not hand over' {
    <#
        ADD FOLDER masters the WHOLE inbox. An album Stage quarantined for MAX_PATH keeps its
        input there until Housekeep, so PN masters the tracks of it that fit under the limit.
        Those outputs are the batch's own, not strays: they must neither stop the batch nor
        count toward completing it.
    #>
    It 'neither stops on an allowed output nor completes on it' {
        $r = InModuleScope PnPipeline -Parameters @{ o = $script:out } {
            param($o)
            $script:t = [datetime]'2026-10-14T12:00:00'
            Wait-PnOutput -ExpectedKeys @('a\b\01_pn', 'a\b\02_pn') -AllowedKeys @('a\long\01_pn') -OutputRoot $o `
                -StallTimeoutSeconds 30 -CeilingMinutes 60 -SettleSeconds 0 `
                -GetNow { $script:t } -ListFiles {
                    $script:t = $script:t.AddSeconds(5)
                    @([PSCustomObject]@{ Name = '01_pn.mp3'; Length = 5; FullName = "$o\a\b\01_pn.mp3" },
                      [PSCustomObject]@{ Name = '01_pn.mp3'; Length = 5; FullName = "$o\a\long\01_pn.mp3" })
                }
        }
        $r.Reason | Should -Be 'stalled' -Because 'a\b\02_pn is still missing; the allowed output does not stand in for it'
    }

    It 'the real worker allows every audio file in the inbox at handover, and requires only the handed-over ones' {
        $root = Join-Path $TestDrive 'allowed'
        $c = @{
            Root = $root; BatchesDir = (Join-Path $root 'batches'); FailedDir = (Join-Path $root 'failed')
            StateDir = (Join-Path $root 'state'); LogDir = (Join-Path $root 'logs')
            PnInputDir = (Join-Path $root 'in'); PnOutputDir = (Join-Path $root 'out')
            NtfyUrl = 'http://127.0.0.1:9/x'; LogRetentionDays = 30; StallTimeoutSeconds = 60; PnBatchCeilingHours = 1
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) { New-Item -ItemType Directory -Path $c[$k] -Force | Out-Null }
        foreach ($f in @('A\B\01.flac', 'A\Long\01.flac', 'A\Long\cover.jpg')) {
            New-Item -ItemType Directory -Path (Split-Path -Parent (Join-Path $c.PnInputDir $f)) -Force | Out-Null
            Set-Content -LiteralPath (Join-Path $c.PnInputDir $f) -Value 'x'
        }
        $r = InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            $script:seen = $null
            Mock Reset-PnApplicationQueue { $false }
            Mock Start-PnApplication { }
            Mock Invoke-PnAddFolder { }
            Mock Invoke-PnStartButton { }
            Mock Start-Sleep { }
            Mock Wait-PnProcessingStarted { [PSCustomObject]@{ Started = $true; Attempts = 1 } }
            Mock Wait-PnOutput { $script:seen = [PSCustomObject]@{ Expected = @($ExpectedKeys); Allowed = @($AllowedKeys) }
                                 [PSCustomObject]@{ Completed = $true; Reason = 'complete' } }
            $w = New-PnWorker -Config $c -Kind 'Real'
            $null = $w.ProcessBatch($c.PnInputDir, $c.PnOutputDir, [string[]]@((Join-Path $c.PnInputDir 'A\B\01.flac')), 'B1')
            $script:seen
        }
        @($r.Expected) | Should -Be @('a\b\01_pn')
        @($r.Allowed | Sort-Object) | Should -Be @('a\b\01_pn', 'a\long\01_pn') -Because 'cover art is not audio and gets no allowance'
    }
}

Describe 'Invoke-PnProcessPhase and outputs nobody handed over' {
    It 'closes Platinum Notes, holds the batch at staged, and names the first file' {
        $root = Join-Path $TestDrive 'rule4'
        $c = @{
            Root = $root; BatchesDir = (Join-Path $root 'batches'); FailedDir = (Join-Path $root 'failed')
            StateDir = (Join-Path $root 'state'); LogDir = (Join-Path $root 'logs')
            PnInputDir = (Join-Path $root 'in'); PnOutputDir = (Join-Path $root 'out')
            NtfyUrl = 'http://127.0.0.1:9/x'; LogRetentionDays = 30; MaxTransientAttempts = 5
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) { New-Item -ItemType Directory -Path $c[$k] -Force | Out-Null }
        New-Item -ItemType Directory -Path (Join-Path $c.PnInputDir 'A\B') -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $c.PnInputDir 'A\B\01.flac') -Value 'x'
        $m = [PSCustomObject]@{ BatchId = 'B1'; Phase = 'staged'; CreatedUtc = [datetime]::UtcNow.ToString('o'); SourceDown = @()
            Albums = @([PSCustomObject]@{ RelPath = 'A\B'; Source = 'default'; Status = 'pending'; TrackCount = 1; Bytes = 1; Committed = $true }) }
        $r = InModuleScope PnPipeline -Parameters @{ c = $c; m = $m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            Mock Stop-PnApplicationNow { $true }
            $w = [PSCustomObject]@{}
            $w | Add-Member -MemberType ScriptMethod -Name ProcessBatch -Value {
                param($InputRoot, $OutputRoot, $AudioPaths, $BatchId)
                [PSCustomObject]@{ Success = $false; Started = $true; Reason = 'unexpected outputs'
                                   Unexpected = @('A\B\Bonus.ogg_pn.mp3'); UnexpectedCount = 1 }
            }
            $res = Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $m
            Should -Invoke Stop-PnApplicationNow -Times 1 -Exactly
            $res
        }
        $r.Outcome | Should -Be 'safety'
        $r.Key     | Should -Be 'count:B1'
        $r.Message | Should -Match ([regex]::Escape("first 'A\B\Bonus.ogg_pn.mp3'"))
        $r.Message | Should -Match 'does not count as audio'
        $m.Phase   | Should -Be 'staged'
    }
}
