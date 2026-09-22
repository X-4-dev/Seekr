<#
    What the last Assemble concluded, for `status` and `watch`.

    Both used to read the NEWEST LOG LINE. Idle is logged once per reason, and every tick
    after it logs `enumerating` first, so within one poll interval the idle line was buried:
    X-4 showed "assembling, or waiting for work at the source" with `last: ... scanning: 0
    entr(ies) checked` while another box held every album on its stacks (2026-09-17). It also
    could not survive midnight, when the log file rolls over.

    The watcher now writes every Assemble outcome to StateDir\assemble.json, on every tick,
    logged or not, and both views read that.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-StateConfig {
        $root = Join-Path $TestDrive ('s' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $state = Join-Path $root 'state'
        New-Item -ItemType Directory -Path $state -Force | Out-Null
        return @{ Root = $root; StateDir = $state }
    }
}

Describe 'The assemble state file' {

    It 'round-trips the outcome, key, message and when it was checked' {
        $c = New-StateConfig
        $r = InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            $res = New-PnPhaseResult -Success $false -Outcome 'idle' -Key 'claimed:WIN-21GIN19L4E0' `
                       -Message "nothing to assemble that another pipeline has not claimed: 'WIN-21GIN19L4E0' holds 170 album(s) on 'downloader2'"
            Write-PnAssembleState -Config $c -Result $res -Now ([datetime]'2026-09-17T05:46:06Z').ToUniversalTime()
            Read-PnAssembleState -Config $c
        }
        $r.Outcome | Should -Be 'idle'
        $r.Key     | Should -Be 'claimed:WIN-21GIN19L4E0'
        $r.Message | Should -Match "holds 170 album"
        ([datetime]$r.CheckedUtc).ToUniversalTime() | Should -Be ([datetime]'2026-09-17T05:46:06Z').ToUniversalTime()
    }

    It 'reads as nothing when there is no file' {
        $c = New-StateConfig
        InModuleScope PnPipeline -Parameters @{ c = $c } { param($c) Read-PnAssembleState -Config $c } | Should -BeNullOrEmpty
    }

    It 'never throws when it cannot write' {
        # Called from the watcher's tick: a diagnostic that cannot be written must not stop work.
        $c = @{ StateDir = 'Q:\no\such\drive\state' }
        { InModuleScope PnPipeline -Parameters @{ c = $c } {
            param($c)
            Write-PnAssembleState -Config $c -Now (Get-Date) `
                -Result (New-PnPhaseResult -Success $false -Outcome 'idle' -Key 'empty' -Message 'nothing to assemble')
        } } | Should -Not -Throw
    }

    It 'is exposed by the status command' {
        $cfgPath = Join-Path $TestDrive ('cfg' + [guid]::NewGuid().ToString('n').Substring(0, 8) + '.psd1')
        $root = Join-Path $TestDrive ('r' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        @"
@{
    Root = '$root'; DownloadSession = 'x'; CompletedPath = '/completed'; MusicDownloadPath = '/music_download'
    PnExePath = 'C:\nope.exe'; PnInputDir = '$(Join-Path $root 'in')'; PnOutputDir = '$(Join-Path $root 'out')'
    NtfyUrl = 'http://127.0.0.1:9/x'
}
"@ | Set-Content -Path $cfgPath -Encoding UTF8
        $st = InModuleScope PnPipeline -Parameters @{ p = $cfgPath } {
            param($p)
            $c = Get-PnConfig -Path $p
            Initialize-PnDirectories -Config $c
            Write-PnAssembleState -Config $c -Now (Get-Date) `
                -Result (New-PnPhaseResult -Success $false -Outcome 'idle' -Key 'empty' -Message 'nothing to assemble')
            Invoke-PnCommand -ConfigPath $p -Command 'status'
        }
        $st.AssembleOutcome | Should -Be 'idle'
        $st.AssembleKey     | Should -Be 'empty'
        $st.AssembleMessage | Should -Be 'nothing to assemble'
        $st.AssembleCheckedUtc | Should -Not -BeNullOrEmpty
    }
}

Describe 'Get-PnIdleView' {

    BeforeAll {
        function Get-View {
            param([hashtable]$Fields, [datetime]$Now)
            $s = [PSCustomObject]@{ Enabled = $true; BatchId = $null; Phase = $null }
            foreach ($k in $Fields.Keys) { $s | Add-Member -NotePropertyName $k -NotePropertyValue $Fields[$k] }
            InModuleScope PnPipeline -Parameters @{ s = $s; n = $Now } { param($s, $n) Get-PnIdleView -Status $s -Now $n }
        }
        $script:Now = (Get-Date).ToUniversalTime()
    }

    It 'names the pipeline holding the claims, and how long ago that was checked' {
        $v = Get-View -Now $script:Now -Fields @{
            AssembleOutcome = 'idle'; AssembleKey = 'claimed:WIN-21GIN19L4E0'
            AssembleMessage = "nothing to assemble that another pipeline has not claimed: 'WIN-21GIN19L4E0' holds 170 album(s) on 'downloader2', 219 on 'downloader3'"
            AssembleCheckedUtc = $script:Now.AddSeconds(-185).ToString('o') }
        $v.Kind    | Should -Be 'claimed'
        $v.Holders | Should -Be "'WIN-21GIN19L4E0' holds 170 album(s) on 'downloader2', 219 on 'downloader3'"
        $v.Age     | Should -Be '3m05s'
    }

    It 'reads a lost claim race as claimed by another pipeline, not as empty stacks' {
        # Selected, then every claim went to a faster box: the stacks had work.
        $v = Get-View -Now $script:Now -Fields @{
            AssembleOutcome = 'idle'; AssembleKey = 'lost'; AssembleMessage = 'every selected album was claimed by another pipeline'
            AssembleCheckedUtc = $script:Now.AddSeconds(-5).ToString('o') }
        $v.Kind    | Should -Be 'claimed'
        $v.Holders | Should -Be 'every selected album was claimed by another pipeline'
    }

    It 'says plainly when the stacks are empty' {
        $v = Get-View -Now $script:Now -Fields @{
            AssembleOutcome = 'idle'; AssembleKey = 'empty'; AssembleMessage = 'nothing to assemble'
            AssembleCheckedUtc = $script:Now.AddSeconds(-20).ToString('o') }
        $v.Kind    | Should -Be 'empty'
        $v.Holders | Should -Be ''
        $v.Age     | Should -Be '20s'
    }

    It 'reports a failing Assemble with its message' {
        $v = Get-View -Now $script:Now -Fields @{
            AssembleOutcome = 'transient'; AssembleKey = ''; AssembleMessage = 'no source could be listed: downloader2'
            AssembleCheckedUtc = $script:Now.ToString('o') }
        $v.Kind    | Should -Be 'failing'
        $v.Message | Should -Be 'no source could be listed: downloader2'
    }

    It 'is nothing when no Assemble has been recorded, or a batch is active' {
        (Get-View -Now $script:Now -Fields @{}) | Should -BeNullOrEmpty
        # An idle record left from before this batch: the batch wins.
        $active = [PSCustomObject]@{ Enabled = $true; BatchId = 'B1'; Phase = 'assembled'
            AssembleOutcome = 'idle'; AssembleKey = 'empty'; AssembleMessage = 'nothing to assemble'; AssembleCheckedUtc = $script:Now.ToString('o') }
        (InModuleScope PnPipeline -Parameters @{ s = $active; n = $script:Now } { param($s, $n) Get-PnIdleView -Status $s -Now $n }) |
            Should -BeNullOrEmpty
    }
}
