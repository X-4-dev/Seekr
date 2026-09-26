<#
    Overflow storage boxes become gather sources (overflow offload spec section 5).

    One source per DISTINCT box, keyed on the host-key digest plus the normalised
    path -- never the host name, because one box can be an IP to one stack and a
    name to another. Built from EVERY row that declares one, departed rows
    included: a box still holds albums after its stack has gone.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    $script:Cfg = @{
        SshUser = 'pn'; SshKeyPath = 'C:\pn\key.ppk'; SshPort = 22
        CompletedPath = '/completed'; LogDir = $env:TEMP; StateDir = $env:TEMP
    }

    function New-Row {
        param([string]$Name, [string]$OvHost = '', [string]$OvPath = '/home/overflow',
              [string]$OvKey = 'ssh-ed25519 255 SHA256:BOXKEY', [int]$OvPort = 23,
              [string]$Departed = '')
        return @{ name = $Name; enabled = 1; base_url = "http://$Name.tail:8265"
                  host_key = 'ssh-ed25519 255 SHA256:STACKKEY'; departed_at = $Departed
                  overflow_host = $OvHost; overflow_port = $OvPort; overflow_user = 'u123'
                  overflow_path = $OvPath; overflow_host_key = $OvKey }
    }

    function Invoke-FleetResult {
        param([array]$Workers)
        return (InModuleScope PnPipeline -Parameters @{ c = $script:Cfg; w = $Workers } {
            param($c, $w) New-PnFleetResult -Config $c -Workers $w -Ok $true -FromCache $false -FailureReason ''
        })
    }
}

Describe 'Get-PnOverflowKey / Get-PnOverflowSourceName' {
    It 'matches the Soularr parity vector' {
        InModuleScope PnPipeline {
            $k = Get-PnOverflowKey -HostKey 'ssh-ed25519 255 SHA256:AAAA' -Path '/srv//overflow/'
            $k | Should -Be 'AAAA|/srv/overflow'
            Get-PnOverflowSourceName -Key $k | Should -Be 'ovf-74f2f1bb'
        }
    }
    It 'reads a digest given without the SHA256: prefix the same way' {
        InModuleScope PnPipeline {
            Get-PnOverflowKey -HostKey 'ssh-ed25519 255 AAAA' -Path '/srv/overflow' |
                Should -Be 'AAAA|/srv/overflow'
        }
    }
    It 'keeps the root path as /' {
        InModuleScope PnPipeline {
            Get-PnOverflowKey -HostKey 'k 1 SHA256:D' -Path '/' | Should -Be 'D|/'
        }
    }
}

Describe 'New-PnFleetResult builds overflow sources' {
    It 'adds one tier-1 source for a declared box' {
        $r = Invoke-FleetResult -Workers @((New-Row -Name 'stack1' -OvHost 'box.example.net'))
        $ov = @($r.Sources | Where-Object { $_.Tier -eq 1 })
        $ov.Count | Should -Be 1
        $ov[0].SshHost | Should -Be 'box.example.net'
        $ov[0].SshPort | Should -Be 23
        $ov[0].SshUser | Should -Be 'u123'
        $ov[0].CompletedPath | Should -Be '/home/overflow'
        $ov[0].SshHostKeyFingerprint | Should -Be 'ssh-ed25519 255 SHA256:BOXKEY'
        $ov[0].SshKeyPath | Should -Be 'C:\pn\key.ppk'   # PN's own key (O9)
        $ov[0].Name | Should -Match '^ovf-[0-9a-f]{8}$'
    }
    It 'gives stack sources tier 0' {
        $r = Invoke-FleetResult -Workers @((New-Row -Name 'stack1' -OvHost 'box.example.net'))
        @($r.Sources | Where-Object { $_.Name -eq 'stack1' })[0].Tier | Should -Be 0
    }
    It 'deduplicates two stacks declaring the same box' {
        $r = Invoke-FleetResult -Workers @(
            (New-Row -Name 'stack1' -OvHost 'box.example.net'),
            (New-Row -Name 'stack2' -OvHost 'box.example.net'))
        @($r.Sources | Where-Object { $_.Tier -eq 1 }).Count | Should -Be 1
    }
    It 'deduplicates the same box reached by IP from one stack and by name from another' {
        $r = Invoke-FleetResult -Workers @(
            (New-Row -Name 'stack1' -OvHost 'box.example.net'),
            (New-Row -Name 'stack2' -OvHost '100.64.0.40' -OvPath '/home/overflow/'))
        @($r.Sources | Where-Object { $_.Tier -eq 1 }).Count | Should -Be 1
    }
    It 'keeps two boxes apart when their paths differ' {
        $r = Invoke-FleetResult -Workers @(
            (New-Row -Name 'stack1' -OvHost 'box.example.net' -OvPath '/a'),
            (New-Row -Name 'stack2' -OvHost 'box.example.net' -OvPath '/b'))
        @($r.Sources | Where-Object { $_.Tier -eq 1 }).Count | Should -Be 2
    }
    It 'builds the source from a DEPARTED row too' {
        $r = Invoke-FleetResult -Workers @((New-Row -Name 'gone' -OvHost 'box.example.net' -Departed '2026-09-26T00:00:00+00:00'))
        @($r.Sources | Where-Object { $_.Tier -eq 1 }).Count | Should -Be 1
    }
    It 'names no overflow source in Present or Departed, so retirement never touches it' {
        $r = Invoke-FleetResult -Workers @((New-Row -Name 'gone' -OvHost 'box.example.net' -Departed '2026-09-26T00:00:00+00:00'))
        $ovName = @($r.Sources | Where-Object { $_.Tier -eq 1 })[0].Name
        @($r.Present) | Should -Not -Contain $ovName
        @($r.Departed) | Should -Not -Contain $ovName
    }
    It 'skips a row that declares no overflow' {
        $r = Invoke-FleetResult -Workers @((New-Row -Name 'stack1'))
        @($r.Sources | Where-Object { $_.Tier -eq 1 }).Count | Should -Be 0
    }
    It 'skips, with no source, an overflow whose host key is blank' {
        $r = Invoke-FleetResult -Workers @((New-Row -Name 'stack1' -OvHost 'box.example.net' -OvKey ''))
        @($r.Sources | Where-Object { $_.Tier -eq 1 }).Count | Should -Be 0
    }
}
