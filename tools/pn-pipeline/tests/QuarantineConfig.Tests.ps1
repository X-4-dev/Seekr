<#
    The two keys the quarantine redesign adds (spec section 4), and the retention rule it
    leaves alone (spec E: StackFailedRetentionDays = 0 keeps .pn-failed for ever).
#>
BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-QcConfigFile {
        param([string]$Dir, [string]$Extra = '')
        New-Item -ItemType Directory -Path $Dir -Force | Out-Null
        $p = Join-Path $Dir 'config.psd1'
        @(
            '@{'
            "    Root = '$Dir\root'"
            "    DownloadSession = 'x'"
            "    CompletedPath = '/completed'"
            "    MusicDownloadPath = '/music_download'"
            "    PnExePath = 'C:\Windows\System32\notepad.exe'"
            "    PnInputDir = '$Dir\in'"
            "    PnOutputDir = '$Dir\out'"
            "    NtfyUrl = 'http://127.0.0.1:9/x'"
            $Extra
            '}'
        ) -join "`r`n" | Set-Content -LiteralPath $p -Encoding UTF8
        return $p
    }
}

Describe 'SourceDownCedeMinutes and PullCoolOffHours' {
    It 'default to 30 and 1, 6, 24' {
        $c = InModuleScope PnPipeline -Parameters @{ p = (New-QcConfigFile -Dir (Join-Path $TestDrive 'd1')) } { param($p) Get-PnConfig -Path $p }
        $c.SourceDownCedeMinutes | Should -Be 30
        @($c.PullCoolOffHours) | Should -Be @(1, 6, 24)
    }

    It 'accept 0 minutes (never cede) and a single number of hours' {
        $p = New-QcConfigFile -Dir (Join-Path $TestDrive 'd2') -Extra "    SourceDownCedeMinutes = 0`r`n    PullCoolOffHours = 12"
        $c = InModuleScope PnPipeline -Parameters @{ p = $p } { param($p) Get-PnConfig -Path $p }
        $c.SourceDownCedeMinutes | Should -Be 0
        @($c.PullCoolOffHours) | Should -Be @(12)
    }

    It 'refuses <Why>' -ForEach @(
        @{ Why = 'negative minutes';    Extra = '    SourceDownCedeMinutes = -1';    Match = '*SourceDownCedeMinutes*' }
        @{ Why = 'an empty ladder';     Extra = '    PullCoolOffHours = @()';        Match = '*PullCoolOffHours*' }
        @{ Why = 'a zero step';         Extra = '    PullCoolOffHours = @(1, 0, 24)'; Match = '*PullCoolOffHours*' }
        @{ Why = 'a step that is text'; Extra = "    PullCoolOffHours = @(1, 'soon')"; Match = '*PullCoolOffHours*' }
    ) {
        $p = New-QcConfigFile -Dir (Join-Path $TestDrive ('r' + [guid]::NewGuid().ToString('n').Substring(0, 6))) -Extra $Extra
        { InModuleScope PnPipeline -Parameters @{ p = $p } { param($p) Get-PnConfig -Path $p } } | Should -Throw $Match
    }

    It 'are live keys, so an edit reaches a running watcher' {
        InModuleScope PnPipeline { $script:PnLiveConfigKeys } | Should -Contain 'SourceDownCedeMinutes'
        InModuleScope PnPipeline { $script:PnLiveConfigKeys } | Should -Contain 'PullCoolOffHours'
    }
}

Describe 'StackFailedRetentionDays = 0 keeps .pn-failed for examination' {
    # The 7-day row is the CONTROL: without it a fake that stops maintenance before the
    # expiry step would pass the 0-day row for the wrong reason.
    It 'asks a stack to expire its .pn-failed entries <Want> time(s) at <Days> day(s)' -ForEach @(
        @{ Days = 0; Want = 0 }, @{ Days = 7; Want = 1 }
    ) {
        $calls = InModuleScope PnPipeline -Parameters @{ r = (Join-Path $TestDrive "ret$Days"); days = $Days } {
            param($r, $days)
            $c = @{ StateDir = (Join-Path $r 'state'); LogDir = (Join-Path $r 'logs'); PipelineName = 'pnA'
                    ClaimReleaseMinutes = 30; StackFailedRetentionDays = $days; MaxAlbumDisambiguation = 20 }
            New-Item -ItemType Directory -Path $c.StateDir, $c.LogDir -Force | Out-Null
            $t = [PSCustomObject]@{ Expired = 0 }
            $t | Add-Member ScriptMethod SupportsClaims { $true }
            $t | Add-Member ScriptMethod ReconcileOwn { param($n, $k, $cap) [PSCustomObject]@{ Status = 'ok'; Released = @(); Batches = @(); Left = @() } }
            $t | Add-Member ScriptMethod ListClaims { [PSCustomObject]@{ Status = 'ok'; Batches = @(); Owners = @(); Now = 0 } }
            $t | Add-Member ScriptMethod ExpireFailed { param($d) $this.Expired++; [PSCustomObject]@{ Expired = @() } }
            $set = ConvertTo-PnTransferSet -InputObject $t
            $null = Invoke-PnClaimMaintenance -Config $c -TransferSet $set -Now (Get-Date)
            $t.Expired
        }
        $calls | Should -Be $Want
    }
}
