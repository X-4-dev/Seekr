<#
    RULE 1: ONE DELETE PATH (2.53.0, spec 3.1). "It's only supposed to delete albums that
    failed the processing step" (operator, 2026-10-14). An album goes when it has SHIPPED or
    is CONDEMNED; a redundant COPY goes when another verified copy exists (DUPLICATE) or when
    it is derived output whose input is still whole (SUSPECTOUTPUT). Every reason is checked
    before anything is deleted, and a check that fails stops the pipeline: it is a bug.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-DelConfig {
        $root = Join-Path $TestDrive ('d' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $cfg = @{
            Root = $root
            BatchesDir = (Join-Path $root 'batches'); FailedDir = (Join-Path $root 'failed')
            StateDir   = (Join-Path $root 'state');   LogDir    = (Join-Path $root 'logs')
            PnInputDir = (Join-Path $root 'in');      PnOutputDir = (Join-Path $root 'out')
            NtfyUrl = 'http://127.0.0.1:9/x'; LogRetentionDays = 30
            MaxTransientAttempts = 5; MaxQuarantineAttempts = 2
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $cfg[$k] -Force | Out-Null
        }
        return $cfg
    }

    function Add-File {
        param([string]$Path, [string]$Text = 'xxxxxxxxxx')
        New-Item -ItemType Directory -Path (Split-Path -Parent $Path) -Force | Out-Null
        Set-Content -LiteralPath $Path -Value $Text -NoNewline
    }

    function New-DelAlbum {
        param([string]$RelPath = 'A\B', [string]$Status = 'shipped', [string]$Source = 'default',
              [int]$TrackCount = 1, [bool]$Committed = $true)
        [PSCustomObject]@{ RelPath = $RelPath; Source = $Source; Status = $Status; TrackCount = $TrackCount
                           Bytes = 10; Committed = $Committed; ClaimSlot = $null; ClaimRelPath = $null }
    }

    # Runs one delete; returns its result, or the safety stop it threw.
    function Invoke-Delete {
        param([hashtable]$Config, [hashtable]$Arguments)
        InModuleScope PnPipeline -Parameters @{ c = $Config; a = $Arguments } {
            param($c, $a)
            $err = $null; $res = $null
            try { $res = Remove-PnAlbumFiles -Config $c @a } catch { $err = $_ }
            [PSCustomObject]@{ Result = $res; Safety = (ConvertFrom-PnSafetyError -ErrorRecord $err); Error = $err }
        }
    }

    function New-Entry {
        param([hashtable]$Config, [string]$BatchId = 'OLD', [string]$StageRel = 'A\B', [string[]]$Files = @('01.flac'), [int]$Attempts = 0)
        $base = Join-Path (Join-Path $Config.FailedDir $BatchId) $StageRel
        New-Item -ItemType Directory -Path (Join-Path $base 'output') -Force | Out-Null
        New-Item -ItemType Directory -Path (Join-Path $base 'input')  -Force | Out-Null
        foreach ($f in $Files) { Add-File (Join-Path $base "input\$f") }
        if ($Attempts -gt 0) {
            InModuleScope PnPipeline -Parameters @{ c = $Config; n = $Attempts; t = $Files.Count } {
                param($c, $n, $t)
                $rel = Get-PnAlbumRelease -TrackCount $t -Bytes ([long](10 * $t))
                1..$n | ForEach-Object { Add-PnAttempt -Config $c -Key (Get-PnQuarantineAttemptKey -RelPath 'A\B') -Phase 'quarantine' -Release $rel | Out-Null }
            }
        }
        return $base
    }
}

Describe 'Remove-PnAlbumFiles -Reason Shipped' {
    It 'deletes a shipped album''s own folder' {
        $c = New-DelConfig
        Add-File (Join-Path $c.PnInputDir 'A\B\01.flac')
        $r = Invoke-Delete -Config $c -Arguments @{ Reason = 'Shipped'; Path = (Join-Path $c.PnInputDir 'A\B'); Album = (New-DelAlbum) }
        $r.Result.Removed | Should -BeTrue
        Test-Path -LiteralPath (Join-Path $c.PnInputDir 'A\B') | Should -BeFalse
    }

    It 'refuses a pending album, deletes nothing, and logs it as an ERROR' {
        $c = New-DelConfig
        Add-File (Join-Path $c.PnInputDir 'A\B\01.flac')
        $r = Invoke-Delete -Config $c -Arguments @{ Reason = 'Shipped'; Path = (Join-Path $c.PnInputDir 'A\B'); Album = (New-DelAlbum -Status 'pending') }
        $r.Safety.Key     | Should -Be 'delete:Shipped'
        $r.Safety.Message | Should -Match "status is 'pending'"
        Test-Path -LiteralPath (Join-Path $c.PnInputDir 'A\B\01.flac') | Should -BeTrue
        (Get-Content -Raw (Get-ChildItem $c.LogDir -Filter 'pipeline-*.log').FullName) | Should -Match 'ERROR\tsafety'
    }

    It 'refuses a folder that is not the album''s own -- its parent, say' {
        $c = New-DelConfig
        Add-File (Join-Path $c.PnInputDir 'A\B\01.flac')
        $r = Invoke-Delete -Config $c -Arguments @{ Reason = 'Shipped'; Path = (Join-Path $c.PnInputDir 'A'); Album = (New-DelAlbum) }
        $r.Safety.Key | Should -Be 'delete:Shipped'
        Test-Path -LiteralPath (Join-Path $c.PnInputDir 'A\B\01.flac') | Should -BeTrue
    }

    It 'refuses anything outside the staging trees and failed\' {
        $c = New-DelConfig
        Add-File (Join-Path $c.Root 'elsewhere\01.flac')
        $r = Invoke-Delete -Config $c -Arguments @{ Reason = 'Shipped'; Path = (Join-Path $c.Root 'elsewhere'); Album = (New-DelAlbum) }
        $r.Safety.Message | Should -Match 'not inside PnInputDir, PnOutputDir or FailedDir'
        Test-Path -LiteralPath (Join-Path $c.Root 'elsewhere\01.flac') | Should -BeTrue
    }

    It 'treats a folder that is already gone as done' {
        $c = New-DelConfig
        $r = Invoke-Delete -Config $c -Arguments @{ Reason = 'Shipped'; Path = (Join-Path $c.PnInputDir 'A\B'); Album = (New-DelAlbum -Status 'pending') }
        $r.Result.Removed | Should -BeTrue
    }
}

Describe 'Remove-PnAlbumFiles -Reason Duplicate' {
    It 'deletes a copy the kept copy holds file for file' {
        $c = New-DelConfig
        Add-File (Join-Path $c.PnOutputDir 'A\B\01_pn.mp3')
        Add-File (Join-Path $c.FailedDir 'B1\A\B\output\01_pn.mp3')
        $r = Invoke-Delete -Config $c -Arguments @{ Reason = 'Duplicate'; Path = (Join-Path $c.PnOutputDir 'A\B'); KeptPath = (Join-Path $c.FailedDir 'B1\A\B\output') }
        $r.Result.Removed | Should -BeTrue
    }

    It 'refuses when the kept copy lacks a file, or holds it at another size, and names it' {
        $c = New-DelConfig
        Add-File (Join-Path $c.PnOutputDir 'A\B\01_pn.mp3')
        Add-File (Join-Path $c.PnOutputDir 'A\B\02_pn.mp3')
        Add-File (Join-Path $c.FailedDir 'B1\A\B\output\01_pn.mp3') -Text 'short'
        $r = Invoke-Delete -Config $c -Arguments @{ Reason = 'Duplicate'; Path = (Join-Path $c.PnOutputDir 'A\B'); KeptPath = (Join-Path $c.FailedDir 'B1\A\B\output') }
        $r.Safety.Key     | Should -Be 'delete:Duplicate'
        $r.Safety.Message | Should -Match 'lacks 2 audio file\(s\)'
        Test-Path -LiteralPath (Join-Path $c.PnOutputDir 'A\B\02_pn.mp3') | Should -BeTrue
    }

    It 'refuses audio in a subfolder: no kept copy can hold it' {
        $c = New-DelConfig
        Add-File (Join-Path $c.PnInputDir 'A\B\01.flac')
        Add-File (Join-Path $c.PnInputDir 'A\B\CD2\01.flac')
        Add-File (Join-Path $c.FailedDir 'B1\A\B\input\01.flac')
        $r = Invoke-Delete -Config $c -Arguments @{ Reason = 'Duplicate'; Path = (Join-Path $c.PnInputDir 'A\B'); KeptPath = (Join-Path $c.FailedDir 'B1\A\B\input') }
        $r.Safety.Message | Should -Match ([regex]::Escape('CD2\01.flac'))
    }

    It 'refuses a kept copy inside what it would delete' {
        $c = New-DelConfig
        Add-File (Join-Path $c.FailedDir 'B1\A\B\input\01.flac')
        $r = Invoke-Delete -Config $c -Arguments @{ Reason = 'Duplicate'; Path = (Join-Path $c.FailedDir 'B1\A\B'); KeptPath = (Join-Path $c.FailedDir 'B1\A\B\input') }
        $r.Safety.Message | Should -Match 'inside what would be deleted'
    }

    It 'refuses a kept copy with fewer than -MinTracks tracks' {
        $c = New-DelConfig
        $entry = New-Entry -Config $c -Files @('01.flac')
        Add-File (Join-Path $c.PnInputDir '_src_retry\A\B\01.flac')
        $r = Invoke-Delete -Config $c -Arguments @{ Reason = 'Duplicate'; Path = $entry; ComparePath = (Join-Path $entry 'input')
                                                    KeptPath = (Join-Path $c.PnInputDir '_src_retry\A\B'); MinTracks = 2 }
        $r.Safety.Message | Should -Match 'holds 1 of 2 track'
    }

    It '-SourceHolds deletes an uncommitted album''s partial copy, and refuses a committed one' {
        $c = New-DelConfig
        Add-File (Join-Path $c.PnInputDir '_src_s1\A\B\01.flac')
        $ok = Invoke-Delete -Config $c -Arguments @{ Reason = 'Duplicate'; SourceHolds = $true
                Path = (Join-Path $c.PnInputDir '_src_s1\A\B'); Album = (New-DelAlbum -Source 's1' -Status 'ceded' -Committed $false) }
        $ok.Result.Removed | Should -BeTrue
        Add-File (Join-Path $c.PnInputDir '_src_s1\A\B\01.flac')
        $no = Invoke-Delete -Config $c -Arguments @{ Reason = 'Duplicate'; SourceHolds = $true
                Path = (Join-Path $c.PnInputDir '_src_s1\A\B'); Album = (New-DelAlbum -Source 's1' -Status 'ceded' -Committed $true) }
        $no.Safety.Message | Should -Match 'committed'
    }

    It '-SourceHolds refuses a retry-source copy once its failed\ entry is gone (review focus 1)' {
        # The retry source is uncommitted by design, so "not Committed" proves nothing for it.
        # Once it has deleted the failed\ entry, the staged copy is the only copy.
        $c = New-DelConfig
        Add-File (Join-Path $c.PnInputDir '_src_retry\A\B\01.flac')
        $a = New-DelAlbum -Source 'retry' -Status 'quarantined' -Committed $false
        $gone = Invoke-Delete -Config $c -Arguments @{ Reason = 'Duplicate'; SourceHolds = $true; Path = (Join-Path $c.PnInputDir '_src_retry\A\B'); Album = $a }
        $gone.Safety.Message | Should -Match 'retry source'
        Test-Path -LiteralPath (Join-Path $c.PnInputDir '_src_retry\A\B\01.flac') | Should -BeTrue

        New-Entry -Config $c -BatchId 'OLD' -StageRel 'A\B' | Out-Null
        $held = Invoke-Delete -Config $c -Arguments @{ Reason = 'Duplicate'; SourceHolds = $true; Path = (Join-Path $c.PnInputDir '_src_retry\A\B'); Album = $a }
        $held.Result.Removed | Should -BeTrue
    }
}

Describe 'Remove-PnAlbumFiles -Reason SuspectOutput' {
    It 'deletes the output of an album whose input is whole in the inbox' {
        $c = New-DelConfig
        Add-File (Join-Path $c.PnInputDir 'A\B\01.flac')
        Add-File (Join-Path $c.PnOutputDir 'A\B\01_pn.mp3')
        $r = Invoke-Delete -Config $c -Arguments @{ Reason = 'SuspectOutput'; Path = (Join-Path $c.PnOutputDir 'A\B'); Album = (New-DelAlbum -Status 'quarantined') }
        $r.Result.Removed | Should -BeTrue
    }

    It 'refuses when the input is short: the output may be the only copy left' {
        $c = New-DelConfig
        Add-File (Join-Path $c.PnInputDir 'A\B\01.flac')
        Add-File (Join-Path $c.PnOutputDir 'A\B\01_pn.mp3')
        $r = Invoke-Delete -Config $c -Arguments @{ Reason = 'SuspectOutput'; Path = (Join-Path $c.PnOutputDir 'A\B'); Album = (New-DelAlbum -Status 'quarantined' -TrackCount 2) }
        $r.Safety.Message | Should -Match 'has 1 of 2 track'
    }

    It 'deletes it when the inbox input is short but a whole input is kept in failed\' {
        # retry -Batch leaves an album quarantined when its staged copy is short; ADD FOLDER
        # masters that copy anyway. Its failed\ entry still holds the whole input, which is
        # the copy that matters, so the derived output is not the only copy of anything.
        $c = New-DelConfig
        Add-File (Join-Path $c.PnInputDir 'A\B\01.flac')
        Add-File (Join-Path $c.PnOutputDir 'A\B\01_pn.mp3')
        Add-File (Join-Path $c.FailedDir 'B1\A\B\input\01.flac'); Add-File (Join-Path $c.FailedDir 'B1\A\B\input\02.flac')
        $r = Invoke-Delete -Config $c -Arguments @{ Reason = 'SuspectOutput'; Path = (Join-Path $c.PnOutputDir 'A\B')
                                                    Album = (New-DelAlbum -Status 'quarantined' -TrackCount 2)
                                                    KeptPath = (Join-Path $c.FailedDir 'B1\A\B\input') }
        $r.Result.Removed | Should -BeTrue
    }

    It 'refuses when the failed\ input is short too' {
        $c = New-DelConfig
        Add-File (Join-Path $c.PnInputDir 'A\B\01.flac')
        Add-File (Join-Path $c.PnOutputDir 'A\B\01_pn.mp3')
        Add-File (Join-Path $c.FailedDir 'B1\A\B\input\01.flac')
        $r = Invoke-Delete -Config $c -Arguments @{ Reason = 'SuspectOutput'; Path = (Join-Path $c.PnOutputDir 'A\B')
                                                    Album = (New-DelAlbum -Status 'quarantined' -TrackCount 2)
                                                    KeptPath = (Join-Path $c.FailedDir 'B1\A\B\input') }
        $r.Safety.Message | Should -Match 'failed\\ copy has 1 of 2 track'
        Test-Path -LiteralPath (Join-Path $c.PnOutputDir 'A\B\01_pn.mp3') | Should -BeTrue
    }

    It 'does not accept a kept input outside failed\' {
        $c = New-DelConfig
        Add-File (Join-Path $c.PnInputDir 'A\B\01.flac')
        Add-File (Join-Path $c.PnOutputDir 'A\B\01_pn.mp3')
        Add-File (Join-Path $c.PnInputDir 'Other\01.flac'); Add-File (Join-Path $c.PnInputDir 'Other\02.flac')
        $r = Invoke-Delete -Config $c -Arguments @{ Reason = 'SuspectOutput'; Path = (Join-Path $c.PnOutputDir 'A\B')
                                                    Album = (New-DelAlbum -Status 'quarantined' -TrackCount 2)
                                                    KeptPath = (Join-Path $c.PnInputDir 'Other') }
        $r.Safety.Key | Should -Be 'delete:SuspectOutput'
        Test-Path -LiteralPath (Join-Path $c.PnOutputDir 'A\B\01_pn.mp3') | Should -BeTrue
    }
}

Describe 'Remove-PnAlbumFiles -Reason Condemned' {
    It 'deletes an entry whose budget is spent, and refuses one with a retry left' {
        $c = New-DelConfig
        $spent = New-Entry -Config $c -BatchId 'OLD' -Attempts 2
        $r = InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            $e = @(Get-PnQuarantineEntry -Config $c)[0]
            (Remove-PnAlbumFiles -Config $c -Reason 'Condemned' -Path $e.Path -Entry $e).Removed
        }
        $r | Should -BeTrue
        Test-Path -LiteralPath $spent | Should -BeFalse

        $c2 = New-DelConfig
        $alive = New-Entry -Config $c2 -BatchId 'OLD' -Attempts 1
        $r2 = InModuleScope PnPipeline -Parameters @{ c = $c2 } {
            param($c)
            $e = @(Get-PnQuarantineEntry -Config $c)[0]
            $err = $null
            try { Remove-PnAlbumFiles -Config $c -Reason 'Condemned' -Path $e.Path -Entry $e | Out-Null } catch { $err = $_ }
            ConvertFrom-PnSafetyError -ErrorRecord $err
        }
        $r2.Key | Should -Be 'delete:Condemned'
        Test-Path -LiteralPath $alive | Should -BeTrue
    }
}

Describe 'The record comes first' {
    It 'writes its log line while the files still exist' {
        $c = New-DelConfig
        Add-File (Join-Path $c.PnInputDir 'A\B\01.flac')
        $existed = InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            $script:target = Join-Path $c.PnInputDir 'A\B'
            $script:existed = $null
            Mock Write-PnLog { $script:existed = (Test-Path -LiteralPath $script:target) } -ParameterFilter { $Event -eq 'cleanup' }
            $null = Remove-PnAlbumFiles -Config $c -Reason 'Shipped' -Path $script:target -Album ([PSCustomObject]@{ RelPath = 'A\B'; Source = 'default'; Status = 'shipped'; TrackCount = 1 })
            $script:existed
        }
        $existed | Should -BeTrue
        Test-Path -LiteralPath (Join-Path $c.PnInputDir 'A\B') | Should -BeFalse
    }

    It 'deletes nothing when the log line cannot be written' {
        $c = New-DelConfig
        Add-File (Join-Path $c.PnInputDir 'A\B\01.flac')
        $r = InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            Mock Write-PnLog { throw 'being used by another process' } -ParameterFilter { $Event -eq 'cleanup' }
            Remove-PnAlbumFiles -Config $c -Reason 'Shipped' -Path (Join-Path $c.PnInputDir 'A\B') -Album ([PSCustomObject]@{ RelPath = 'A\B'; Source = 'default'; Status = 'shipped'; TrackCount = 1 })
        }
        $r.Removed | Should -BeFalse
        $r.Error   | Should -Be 'log'
        Test-Path -LiteralPath (Join-Path $c.PnInputDir 'A\B\01.flac') | Should -BeTrue
    }
}

Describe 'Get-PnCondemnedReason' {
    It 'gives the sweep''s reasons, and nothing for an entry with a retry left' {
        $r = InModuleScope PnPipeline {
            $c = @{ MaxQuarantineAttempts = 2 }
            $now = [datetime]::UtcNow
            [PSCustomObject]@{
                Alive     = Get-PnCondemnedReason -Config $c -Now $now -Entry ([PSCustomObject]@{ Permanent = $false; Attempts = 1; TrackCount = 3; QuarantinedUtc = $now })
                Permanent = Get-PnCondemnedReason -Config $c -Now $now -Entry ([PSCustomObject]@{ Permanent = $true;  Attempts = 1; TrackCount = 3; QuarantinedUtc = $now })
                Spent     = Get-PnCondemnedReason -Config $c -Now $now -Entry ([PSCustomObject]@{ Permanent = $false; Attempts = 2; TrackCount = 3; QuarantinedUtc = $now })
                Empty     = Get-PnCondemnedReason -Config $c -Now $now -Entry ([PSCustomObject]@{ Permanent = $false; Attempts = 1; TrackCount = 0; QuarantinedUtc = $now })
                Old       = Get-PnCondemnedReason -Config $c -Now $now -MaxAgeHours 72 -Entry ([PSCustomObject]@{ Permanent = $false; Attempts = 1; TrackCount = 3; QuarantinedUtc = $now.AddHours(-100) })
            }
        }
        $r.Alive     | Should -Be ''
        $r.Permanent | Should -Match '^the quarantine was permanent'
        $r.Spent     | Should -Be '2 quarantine(s) against a budget of 2'
        $r.Empty     | Should -Match 'no audio in its input half'
        $r.Old       | Should -Match 'past FailedMaxAgeHours \(72\)'
    }
}
