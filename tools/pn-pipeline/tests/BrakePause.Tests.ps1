<#
    THE BRAKE DURING PROCESS (2.53.0, spec 3.3). Below DiskBrakeGB mid-batch, the watcher
    clicks START once more, which pauses Platinum Notes with its queue intact, and clicks it
    again when space recovers. START is a toggle, so a second click is made only on
    evidence the first did not take -- a NEW output name -- and a PN that will not pause is
    closed: the disk outranks the queue.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    # A fake Platinum Notes and disk. Every piece of state lives in one hashtable the fakes
    # close over, so it reads the same from the test, from the module and from the fakes.
    function New-FakePn {
        $s = @{
            T = [datetime]'2026-10-14T10:00:00'; N = 0; Disk = 'ok'
            Clicks = 0; Killed = $false; Records = (New-Object System.Collections.ArrayList)
            Holds = 0; Released = 0; Files = (New-Object System.Collections.ArrayList)
            OnTick = $null; OnClick = $null
        }
        [void]$s.Files.Add([PSCustomObject]@{ Name = '01_pn.mp3'; Length = 5; FullName = 'C:\pnx\out\a\01_pn.mp3' })
        $s.GetNow = { $s.T }.GetNewClosure()
        $s.List   = { $s.N++; $s.T = $s.T.AddSeconds(5); if ($s.OnTick) { & $s.OnTick $s }; @($s.Files) }.GetNewClosure()
        $s.Brake  = @{
            Check   = { [PSCustomObject]@{ Below = ($s.Disk -eq 'low'); Released = ($s.Disk -eq 'ok'); Volume = 'C:'
                                           FreeBytes = [long](1GB); FloorBytes = [long](5GB); ReleaseBytes = [long](10GB) } }.GetNewClosure()
            Click   = { $s.Clicks++; if ($s.OnClick) { & $s.OnClick $s } }.GetNewClosure()
            Kill    = { $s.Killed = $true; $true }.GetNewClosure()
            Record  = { param($Paused, $State) [void]$s.Records.Add([bool]$Paused) }.GetNewClosure()
            Hold    = { param($State) $s.Holds++ }.GetNewClosure()
            Release = { $s.Released++ }.GetNewClosure()
            Log     = { param($Level, $Message) }
        }
        return $s
    }

    function New-BrakeWorkerConfig {
        $root = Join-Path $TestDrive ('w' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $cfg = @{
            Root = $root; BatchesDir = (Join-Path $root 'batches'); FailedDir = (Join-Path $root 'failed')
            StateDir = (Join-Path $root 'state'); LogDir = (Join-Path $root 'logs')
            PnInputDir = (Join-Path $root 'in'); PnOutputDir = (Join-Path $root 'out'); PnTempRoot = (Join-Path $root 'temp')
            NtfyUrl = 'http://127.0.0.1:9/x'; LogRetentionDays = 30; MaxTransientAttempts = 5
            StallTimeoutSeconds = 60; PnBatchCeilingHours = 1; DiskBrakeGB = 5
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir','PnTempRoot')) {
            New-Item -ItemType Directory -Path $cfg[$k] -Force | Out-Null
        }
        New-Item -ItemType Directory -Path (Join-Path $cfg.PnInputDir 'A\B') -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $cfg.PnInputDir 'A\B\01.flac') -Value 'x'
        return $cfg
    }
}

Describe 'Wait-PnOutput with the brake' {
    It 'pauses with one click, stops its clocks while paused, resumes at floor + 5, and completes' {
        $s = New-FakePn
        $s.OnTick = {
            param($s)
            if ($s.N -eq 2) { $s.Disk = 'low' }
            if ($s.N -ge 6 -and $s.N -le 30) { $s.T = $s.T.AddMinutes(5) }     # two hours paused
            if ($s.N -eq 31) { $s.Disk = 'mid' }                                # above the floor, below floor + 5
            if ($s.N -eq 33) { $s.Disk = 'ok' }
            if ($s.N -eq 35) { [void]$s.Files.Add([PSCustomObject]@{ Name = '02_pn.mp3'; Length = 5; FullName = 'C:\pnx\out\a\02_pn.mp3' }) }
        }
        $r = InModuleScope PnPipeline -Parameters @{ s = $s } {
            param($s)
            Wait-PnOutput -ExpectedKeys @('a\01_pn', 'a\02_pn') -OutputRoot 'C:\pnx\out' -StallTimeoutSeconds 60 -CeilingMinutes 10 `
                -SettleSeconds 10 -BrakeVerifySeconds 10 -Brake $s.Brake -GetNow $s.GetNow -ListFiles $s.List
        }
        $r.Completed      | Should -BeTrue -Because 'a pause is neither a stall nor time against the ceiling'
        $s.Clicks         | Should -Be 2
        @($s.Records)     | Should -Be @($true, $false)
        $s.Killed         | Should -BeFalse
        $s.Released       | Should -Be 1
        $s.Holds          | Should -BeGreaterThan 1
    }

    It 'clicks once more when PN starts a new output after the pause click, then closes it' {
        $s = New-FakePn
        $s.OnTick = {
            param($s)
            if ($s.N -eq 2) { $s.Disk = 'low' }
            if ($s.N -ge 3) { [void]$s.Files.Add([PSCustomObject]@{ Name = "x$($s.N)_pn.mp3"; Length = 5; FullName = "C:\pnx\out\a\x$($s.N)_pn.mp3" }) }
        }
        $r = InModuleScope PnPipeline -Parameters @{ s = $s } {
            param($s)
            Wait-PnOutput -ExpectedCount 100 -StallTimeoutSeconds 60 -CeilingMinutes 60 -SettleSeconds 10 -BrakeVerifySeconds 120 `
                -Brake $s.Brake -GetNow $s.GetNow -ListFiles $s.List
        }
        $r.Reason  | Should -Be 'brake-killed'
        $r.Volume  | Should -Be 'C:'
        $s.Clicks  | Should -Be 2
        $s.Killed  | Should -BeTrue
    }

    It 'retries a pause click that throws once, then closes PN' {
        $s = New-FakePn
        $s.OnTick  = { param($s) if ($s.N -eq 2) { $s.Disk = 'low' } }
        $s.OnClick = { param($s) throw 'Platinum Notes has no main window' }
        $r = InModuleScope PnPipeline -Parameters @{ s = $s } {
            param($s)
            Wait-PnOutput -ExpectedCount 100 -StallTimeoutSeconds 60 -CeilingMinutes 60 -BrakeVerifySeconds 10 `
                -Brake $s.Brake -GetNow $s.GetNow -ListFiles $s.List
        }
        $r.Reason | Should -Be 'brake-killed'
        $s.Clicks | Should -Be 2
        $s.Killed | Should -BeTrue
    }

    It 'gives up after three failed resume clicks, PN still paused' {
        $s = New-FakePn
        $s.OnTick  = { param($s) if ($s.N -eq 2) { $s.Disk = 'low' }; if ($s.N -eq 8) { $s.Disk = 'ok' } }
        $s.OnClick = { param($s) if ($s.Clicks -gt 1) { throw 'Platinum Notes has no main window' } }
        $r = InModuleScope PnPipeline -Parameters @{ s = $s } {
            param($s)
            Wait-PnOutput -ExpectedCount 100 -StallTimeoutSeconds 60 -CeilingMinutes 60 -BrakeVerifySeconds 10 `
                -Brake $s.Brake -GetNow $s.GetNow -ListFiles $s.List
        }
        $r.Reason | Should -Be 'brake-resume-failed'
        $s.Clicks | Should -Be 4
        $s.Killed | Should -BeFalse
    }

    It 'completes while paused when every output is already there (review focus 5)' {
        $s = New-FakePn
        [void]$s.Files.Add([PSCustomObject]@{ Name = '02_pn.mp3'; Length = 5; FullName = 'C:\pnx\out\a\02_pn.mp3' })
        $s.OnTick = { param($s) if ($s.N -eq 1) { $s.Disk = 'low' } }
        $r = InModuleScope PnPipeline -Parameters @{ s = $s } {
            param($s)
            Wait-PnOutput -ExpectedKeys @('a\01_pn', 'a\02_pn') -OutputRoot 'C:\pnx\out' -StallTimeoutSeconds 60 -CeilingMinutes 60 `
                -SettleSeconds 10 -BrakeVerifySeconds 10 -Brake $s.Brake -GetNow $s.GetNow -ListFiles $s.List
        }
        $r.Completed | Should -BeTrue
        $s.Clicks    | Should -Be 1
        $s.Released  | Should -Be 0
    }

    It 'reads the in-flight temporary finishing as the same track, not a new one, and pauses with one click' {
        # START is a toggle: a second click here would RESUME the PN the first one paused.
        $s = New-FakePn
        [void]$s.Files.Add([PSCustomObject]@{ Name = '02_pn.mp3.tmp'; Length = 3; FullName = 'C:\pnx\out\a\02_pn.mp3.tmp' })
        $s.OnTick = {
            param($s)
            if ($s.N -eq 2) { $s.Disk = 'low' }
            if ($s.N -eq 4) {
                $tmp = @($s.Files | Where-Object Name -eq '02_pn.mp3.tmp')[0]
                $s.Files.Remove($tmp)
                [void]$s.Files.Add([PSCustomObject]@{ Name = '02_pn.mp3'; Length = 5; FullName = 'C:\pnx\out\a\02_pn.mp3' })
            }
        }
        $r = InModuleScope PnPipeline -Parameters @{ s = $s } {
            param($s)
            Wait-PnOutput -ExpectedKeys @('a\01_pn', 'a\02_pn') -OutputRoot 'C:\pnx\out' -StallTimeoutSeconds 60 -CeilingMinutes 60 `
                -SettleSeconds 10 -BrakeVerifySeconds 30 -Brake $s.Brake -GetNow $s.GetNow -ListFiles $s.List
        }
        $r.Completed | Should -BeTrue -Because 'every output is there, so the batch completes while paused'
        $s.Clicks    | Should -Be 1
        $s.Killed    | Should -BeFalse
    }

    It 'sees the same file name in another album as a new output: PN did not pause' {
        $s = New-FakePn
        $s.OnTick = {
            param($s)
            if ($s.N -eq 2) { $s.Disk = 'low' }
            if ($s.N -ge 3) { [void]$s.Files.Add([PSCustomObject]@{ Name = '01_pn.mp3'; Length = 5; FullName = "C:\pnx\out\x$($s.N)\01_pn.mp3" }) }
            if ($s.N -eq 60) { $s.Disk = 'ok' }   # bounds the run if the pause is (wrongly) believed
        }
        $r = InModuleScope PnPipeline -Parameters @{ s = $s } {
            param($s)
            Wait-PnOutput -ExpectedCount 1000 -StallTimeoutSeconds 60 -CeilingMinutes 5 -SettleSeconds 10 -BrakeVerifySeconds 30 `
                -Brake $s.Brake -GetNow $s.GetNow -ListFiles $s.List
        }
        $r.Reason | Should -Be 'brake-killed'
        $s.Clicks | Should -Be 2
        $s.Killed | Should -BeTrue
    }

    It '-StartPaused waits for space without clicking first' {
        $s = New-FakePn
        $s.Disk = 'low'
        $s.OnTick = {
            param($s)
            if ($s.N -eq 3) { $s.Disk = 'ok' }
            if ($s.N -eq 5) { [void]$s.Files.Add([PSCustomObject]@{ Name = '02_pn.mp3'; Length = 5; FullName = 'C:\pnx\out\a\02_pn.mp3' }) }
        }
        $r = InModuleScope PnPipeline -Parameters @{ s = $s } {
            param($s)
            Wait-PnOutput -ExpectedKeys @('a\01_pn', 'a\02_pn') -OutputRoot 'C:\pnx\out' -StallTimeoutSeconds 60 -CeilingMinutes 60 `
                -SettleSeconds 10 -Brake $s.Brake -StartPaused -GetNow $s.GetNow -ListFiles $s.List
        }
        $r.Completed  | Should -BeTrue
        $s.Clicks     | Should -Be 1 -Because 'the only click is the one that resumes'
        @($s.Records) | Should -Be @($false)
    }
}

Describe 'ProcessBatch restarted while the brake held PN paused' {
    It 'neither restarts PN nor hands over again while it is running; it waits paused' {
        $c = New-BrakeWorkerConfig
        $r = InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            Set-PnBrakeRecord -Config $c -BatchId 'B1' -Paused $true -Volume 'C:' -FreeBytes ([long](1GB))
            $script:sp = $null
            Mock Get-PnApplicationState { [PSCustomObject]@{ State = 'healthy'; Process = $null } }
            Mock Reset-PnApplicationQueue { throw 'must not restart PN while the brake holds it paused' }
            Mock Start-PnApplication { throw 'must not relaunch' }
            Mock Invoke-PnAddFolder { throw 'must not hand over again' }
            Mock Wait-PnProcessingStarted { throw 'must not wait for a start' }
            Mock Invoke-PnStartButton { }
            Mock Wait-PnOutput { $script:sp = [bool]$StartPaused; [PSCustomObject]@{ Completed = $true; Reason = 'complete' } }
            $w = New-PnWorker -Config $c -Kind 'Real'
            $res = $w.ProcessBatch($c.PnInputDir, $c.PnOutputDir, [string[]]@((Join-Path $c.PnInputDir 'A\B\01.flac')), 'B1')
            [PSCustomObject]@{ Res = $res; StartPaused = $script:sp }
        }
        $r.Res.Success | Should -BeTrue
        $r.StartPaused | Should -BeTrue
    }

    It 'hands over normally, and records PN as no longer paused, when PN is gone' {
        $c = New-BrakeWorkerConfig
        $r = InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            Set-PnBrakeRecord -Config $c -BatchId 'B1' -Paused $true -Volume 'C:' -FreeBytes ([long](1GB))
            $script:sp = $null; $script:resets = 0
            Mock Get-PnApplicationState { [PSCustomObject]@{ State = 'absent'; Process = $null } }
            Mock Reset-PnApplicationQueue { $script:resets++; $false }
            Mock Start-PnApplication { }
            Mock Invoke-PnAddFolder { }
            Mock Invoke-PnStartButton { }
            Mock Start-Sleep { }
            Mock Wait-PnProcessingStarted { [PSCustomObject]@{ Started = $true; Attempts = 1 } }
            Mock Wait-PnOutput { $script:sp = [bool]$StartPaused; [PSCustomObject]@{ Completed = $true; Reason = 'complete' } }
            $w = New-PnWorker -Config $c -Kind 'Real'
            $null = $w.ProcessBatch($c.PnInputDir, $c.PnOutputDir, [string[]]@((Join-Path $c.PnInputDir 'A\B\01.flac')), 'B1')
            [PSCustomObject]@{ Resets = $script:resets; StartPaused = $script:sp; Record = (Get-PnBrakeRecord -Config $c) }
        }
        $r.Resets         | Should -Be 1
        $r.StartPaused    | Should -BeFalse
        $r.Record.Paused  | Should -BeFalse
        $r.Record.BatchId | Should -Be 'B1' -Because 'the record outlives the pause: Collect still needs it'
    }
}

Describe 'Invoke-PnProcessPhase and the brake' {
    BeforeEach {
        $script:c = New-BrakeWorkerConfig
        $script:m = [PSCustomObject]@{ BatchId = 'B1'; Phase = 'staged'; CreatedUtc = [datetime]::UtcNow.ToString('o'); SourceDown = @()
            Albums = @([PSCustomObject]@{ RelPath = 'A\B'; Source = 'default'; Status = 'pending'; TrackCount = 1; Bytes = 1; Committed = $true }) }
    }

    It 'marks the batch BrakeFired and holds it at staged when PN had to be closed' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:c; m = $script:m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            Set-PnBrakeRecord -Config $c -BatchId 'B1' -Paused $true -Volume 'C:' -FreeBytes ([long](1GB))
            $w = [PSCustomObject]@{}
            $w | Add-Member -MemberType ScriptMethod -Name ProcessBatch -Value {
                param($InputRoot, $OutputRoot, $AudioPaths, $BatchId)
                [PSCustomObject]@{ Success = $false; Started = $true; Reason = 'brake-killed'; Volume = 'C:' }
            }
            $res = Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $m
            [PSCustomObject]@{ Res = $res; Saved = (Get-PnManifest -Config $c -BatchId 'B1') }
        }
        $r.Res.Outcome    | Should -Be 'safety'
        $r.Res.Key        | Should -Be 'brake:C:'
        $r.Saved.BrakeFired | Should -BeTrue
        $script:m.Phase   | Should -Be 'staged'
    }

    It 'holds with brake-resume when the resume clicks failed' {
        $r = InModuleScope PnPipeline -Parameters @{ c = $script:c; m = $script:m } {
            param($c, $m)
            Mock Invoke-RestMethod { }
            $w = [PSCustomObject]@{}
            $w | Add-Member -MemberType ScriptMethod -Name ProcessBatch -Value {
                param($InputRoot, $OutputRoot, $AudioPaths, $BatchId)
                [PSCustomObject]@{ Success = $false; Started = $true; Reason = 'brake-resume-failed'; Volume = 'C:' }
            }
            Invoke-PnProcessPhase -Config $c -Worker $w -Manifest $m
        }
        $r.Outcome | Should -Be 'safety'
        $r.Key     | Should -Be 'brake-resume:B1'
    }
}
