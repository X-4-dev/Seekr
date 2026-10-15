<#
    A PLATINUM NOTES STUCK ON ONE TRACK HELD HOUSEKEEP FOR EVER. Production, 2026-09-29,
    batch 2026-09-29T150721 (539 albums, 5390 tracks):

      * PN hung on 'Allison Moorer\Down to Believing\13 Gonna Get It Wrong.flac' with its
        window up. Wait-PnOutput reported reason=stalled after 231.6 min; PN read as
        'healthy', so -- by design -- it was left running.
      * Collect quarantined the album (12 of 13 outputs). The COPY to failed\ worked,
        because PN opens its input with read sharing.
      * Housekeep's Remove-Item could not delete the same file, because PN does not share
        delete. The error is swallowed, the leftover is found, and Housekeep returns
        systemic "could not empty C:\pn\in" -- every five minutes, for ever: the only
        thing that ever kills PN is the restart before the NEXT handover, and there is no
        next handover until Housekeep succeeds.

    By Housekeep the batch is over: everything worth keeping has shipped or been copied to
    failed\. Nothing Platinum Notes can still be doing in the staging trees is wanted, so
    a PN holding them open is stopped, and the delete is tried again.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-HkConfig {
        $root = Join-Path $TestDrive ('h' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $cfg = @{
            Root = $root
            BatchesDir = (Join-Path $root 'batches'); FailedDir = (Join-Path $root 'failed')
            StateDir   = (Join-Path $root 'state');   LogDir    = (Join-Path $root 'logs')
            PnInputDir = (Join-Path $root '2process'); PnOutputDir = (Join-Path $root 'processed')
            NtfyUrl = ''; LogRetentionDays = 30; StallTimeoutSeconds = 180
            MaxTransientAttempts = 5; MaxQuarantineAttempts = 2
            PnTempRoot = (Join-Path $root 'temp')
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir','PnTempRoot')) {
            New-Item -ItemType Directory -Path $cfg[$k] -Force | Out-Null
        }
        return $cfg
    }

    # What Platinum Notes does to the track it is working on: read sharing, no delete.
    function Open-HeldTrack {
        param([hashtable]$Config)
        $dir = Join-Path $Config.PnInputDir 'Allison Moorer\Down to Believing'
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
        $path = Join-Path $dir '13 Gonna Get It Wrong.flac'
        Set-Content -LiteralPath $path -Value ('x' * 10) -NoNewline
        return [System.IO.File]::Open($path, 'Open', 'Read', 'Read')
    }

    # Both files belong to SHIPPED albums: Housekeep deletes only what the batch owns.
    function New-HkManifest {
        [PSCustomObject]@{ BatchId = 'B1'; Phase = 'shipped'; CreatedUtc = ([datetime]::UtcNow.ToString('o')); SourceDown = @()
            Albums = @(
                [PSCustomObject]@{ RelPath = 'Allison Moorer\Down to Believing'; Source = 'default'; Status = 'shipped'; TrackCount = 13; Bytes = 10; Committed = $true },
                [PSCustomObject]@{ RelPath = 'A\B'; Source = 'default'; Status = 'shipped'; TrackCount = 1; Bytes = 10; Committed = $true }) }
    }
}

Describe 'Invoke-PnHousekeepPhase with a staged file Platinum Notes still holds' {

    It 'stops Platinum Notes, empties the trees and retires the batch' {
        $c = New-HkConfig
        $held = Open-HeldTrack -Config $c
        try {
            $out = InModuleScope PnPipeline -Parameters @{ c = $c; m = (New-HkManifest); h = $held } {
                param($c, $m, $h)
                $script:hkKilled = @(); $script:hkHeld = $h
                Mock Set-PnManifestPhase { }
                Mock Get-Process { @([PSCustomObject]@{ Id = 4242; MainWindowHandle = [IntPtr]1234 }) } `
                    -ParameterFilter { $Name -eq 'Platinum Notes' }
                Mock Get-Process { $null } -ParameterFilter { $Id -eq 4242 }
                # Killing the process is what releases its handles.
                Mock Stop-Process { $script:hkKilled += $Id; $script:hkHeld.Dispose() }
                $res = Invoke-PnHousekeepPhase -Config $c -Manifest $m
                [PSCustomObject]@{ Result = $res; Killed = $script:hkKilled }
            }
        }
        finally { $held.Dispose() }
        $r = $out.Result

        $out.Killed             | Should -Be @(4242)
        $r.Success              | Should -BeTrue
        @(Get-ChildItem -LiteralPath $c.PnInputDir -Recurse -Force).Count | Should -Be 0
        $log = Get-Content -Raw (Get-ChildItem $c.LogDir -Filter 'pipeline-*.log').FullName
        $log | Should -Match '13 Gonna Get It Wrong\.flac'
        $log | Should -Match 'stopping Platinum Notes \(pid 4242\)'
    }

    It 'does not stop Platinum Notes when the trees empty on the first pass' {
        $c = New-HkConfig
        New-Item -ItemType Directory -Path (Join-Path $c.PnInputDir 'A\B') -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $c.PnInputDir 'A\B\01.flac') -Value 'x'
        $r = InModuleScope PnPipeline -Parameters @{ c = $c; m = (New-HkManifest) } {
            param($c, $m)
            Mock Set-PnManifestPhase { }
            Mock Get-Process { @([PSCustomObject]@{ Id = 4242; MainWindowHandle = [IntPtr]1234 }) }
            Mock Stop-Process { }
            $res = Invoke-PnHousekeepPhase -Config $c -Manifest $m
            Should -Invoke Stop-Process -Times 0 -Exactly
            $res
        }
        $r.Success     | Should -BeTrue
    }

    It 'names the file it could not delete when nothing it can stop is holding it' {
        $c = New-HkConfig
        $held = Open-HeldTrack -Config $c
        try {
            $r = InModuleScope PnPipeline -Parameters @{ c = $c; m = (New-HkManifest) } {
                param($c, $m)
                Mock Set-PnManifestPhase { }
                Mock Get-Process { @() }
                Mock Stop-Process { throw 'must not be called' }
                Invoke-PnHousekeepPhase -Config $c -Manifest $m
            }
        }
        finally { $held.Dispose() }

        $r.Success | Should -BeFalse
        $r.Outcome | Should -Be 'systemic'
        $r.Message | Should -Match ([regex]::Escape($c.PnInputDir))
        $r.Message | Should -Match '13 Gonna Get It Wrong\.flac'
    }

    It 'stays systemic, and does not throw, when Platinum Notes will not die' {
        $c = New-HkConfig
        $held = Open-HeldTrack -Config $c
        try {
            $r = InModuleScope PnPipeline -Parameters @{ c = $c; m = (New-HkManifest) } {
                param($c, $m)
                Mock Set-PnManifestPhase { }
                Mock Get-Process { @([PSCustomObject]@{ Id = 4242; MainWindowHandle = [IntPtr]1234 }) }
                Mock Stop-Process { throw 'access denied' }
                Invoke-PnHousekeepPhase -Config $c -Manifest $m
            }
        }
        finally { $held.Dispose() }

        $r.Success | Should -BeFalse
        $r.Outcome | Should -Be 'systemic'
        $r.Message | Should -Match '13 Gonna Get It Wrong\.flac'
    }
}
