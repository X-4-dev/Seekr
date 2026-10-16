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
        # Every box the tests below declare, so the allowlist admits them.
        OverflowBoxes = @(
            @{ Host = 'box.example.net'; User = 'u123'; Path = '/home/overflow' },
            @{ Host = '100.64.0.40';     User = 'u123'; Path = '/home/overflow' },
            @{ Host = 'box.example.net'; User = 'u123'; Path = '/a' },
            @{ Host = 'box.example.net'; User = 'u123'; Path = '/b' }
        )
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
        # WinSCP's own form, which is what scan-hostkey prints: no 'SHA256:' prefix.
        # WinSCP's .NET pattern REJECTS the prefixed form (measured, assembly 1.15).
        $ov[0].SshHostKeyFingerprint | Should -Be 'ssh-ed25519 255 BOXKEY'
        $ov[0].SshKeyPath | Should -Be 'C:\pn\key.ppk'   # PN's own key (O9)
        $ov[0].Name | Should -Match '^ovf-[0-9a-f]{8}$'
    }
    It 'keeps a fingerprint given without the prefix as it is' {
        $r = Invoke-FleetResult -Workers @((New-Row -Name 'stack1' -OvHost 'box.example.net' -OvKey 'ssh-ed25519 255 BOXKEY'))
        @($r.Sources | Where-Object { $_.Tier -eq 1 })[0].SshHostKeyFingerprint | Should -Be 'ssh-ed25519 255 BOXKEY'
    }
    It 'never hands an overflow host PN''s password or a saved session' {
        # Final review I4: the host is the STACK's choice. A password would be sent
        # to it, and a WinSCP saved session would silently replace it altogether.
        $cfg = $script:Cfg.Clone()
        $cfg['SshPassword'] = 'pn-secret'
        $cfg['DownloadSession'] = 'saved-session'
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg; w = @((New-Row -Name 'stack1' -OvHost 'box.example.net')) } {
            param($c, $w) New-PnFleetResult -Config $c -Workers $w -Ok $true -FromCache $false -FailureReason ''
        }
        $ov = @($r.Sources | Where-Object { $_.Tier -eq 1 })[0]
        $ov.ContainsKey('SshPassword') | Should -BeFalse
        $ov.ContainsKey('DownloadSession') | Should -BeFalse
        $ov.SshKeyPath | Should -Be 'C:\pn\key.ppk'
    }
    It 'skips an overflow box when PN has no key of its own to offer it' {
        # A DownloadSession-only config: the session cannot be used for a host the
        # stack chose, and a source with no credentials would fail the transfer
        # set's up-front validation and stop the watcher.
        $cfg = $script:Cfg.Clone()
        $cfg.Remove('SshKeyPath')
        $cfg['DownloadSession'] = 'saved-session'
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg; w = @((New-Row -Name 'stack1' -OvHost 'box.example.net')) } {
            param($c, $w) New-PnFleetResult -Config $c -Workers $w -Ok $true -FromCache $false -FailureReason ''
        }
        @($r.Sources | Where-Object { $_.Tier -eq 1 }).Count | Should -Be 0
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
    # Found by the mutation harness, 2026-10-16: the stack loop's twins of these two were
    # watched, the overflow loop's never were.
    It 'pins the box''s host key even when the config accepts any' {
        # A top-level AcceptAnySshHostKey left on must not reach a host the STACK chose:
        # that is the one connection where an unpinned key hands PN's key to a stranger.
        $cfg = $script:Cfg.Clone()
        $cfg['AcceptAnySshHostKey'] = $true
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg; w = @((New-Row -Name 'stack1' -OvHost 'box.example.net')) } {
            param($c, $w) New-PnFleetResult -Config $c -Workers $w -Ok $true -FromCache $false -FailureReason ''
        }
        $ov = @($r.Sources | Where-Object { $_.Tier -eq 1 })[0]
        [bool]$ov['AcceptAnySshHostKey'] | Should -BeFalse
    }
    It 'skips a box whose source name a stack already holds' {
        # Two sources of one name share one staging folder, _src_<name>\.
        $ovName = InModuleScope PnPipeline {
            Get-PnOverflowSourceName -Key (Get-PnOverflowKey -HostKey 'ssh-ed25519 255 SHA256:BOXKEY' -Path '/home/overflow')
        }
        $r = Invoke-FleetResult -Workers @((New-Row -Name $ovName -OvHost 'box.example.net'))
        @($r.Sources | Where-Object { $_.Name -eq $ovName }).Count | Should -Be 1
        @($r.Sources | Where-Object { $_.Tier -eq 1 }).Count | Should -Be 0
    }
}

Describe 'Only allowlisted overflow boxes are gathered from (review I4)' {
    # The box is the STACK's declaration, and PN connects to it with its OWN key and
    # claims, pulls and deletes there. A compromised stack could declare the music
    # server -- where PN's key already works -- so PN gathers only from boxes its
    # operator listed in OverflowBoxes.
    BeforeAll {
        function Invoke-WithBoxes {
            param($Boxes, [array]$Workers, [switch]$NoKey)
            $cfg = $script:Cfg.Clone()
            if ($NoKey) { $cfg.Remove('OverflowBoxes') } else { $cfg['OverflowBoxes'] = $Boxes }
            return (InModuleScope PnPipeline -Parameters @{ c = $cfg; w = $Workers } {
                param($c, $w) New-PnFleetResult -Config $c -Workers $w -Ok $true -FromCache $false -FailureReason ''
            })
        }
        $script:Box = @{ Host = 'box.example.net'; User = 'u123'; Path = '/home/overflow' }
    }

    It 'refuses a host that is not listed' {
        $r = Invoke-WithBoxes -Boxes @($script:Box) -Workers @((New-Row -Name 'stack1' -OvHost 'music.example.net'))
        @($r.Sources | Where-Object { $_.Tier -eq 1 }).Count | Should -Be 0
    }
    It 'refuses a listed host with another user' {
        $row = New-Row -Name 'stack1' -OvHost 'box.example.net'
        $row['overflow_user'] = 'root'
        $r = Invoke-WithBoxes -Boxes @($script:Box) -Workers @($row)
        @($r.Sources | Where-Object { $_.Tier -eq 1 }).Count | Should -Be 0
    }
    It 'refuses a listed host and user with another path' {
        $r = Invoke-WithBoxes -Boxes @($script:Box) -Workers @((New-Row -Name 'stack1' -OvHost 'box.example.net' -OvPath '/home'))
        @($r.Sources | Where-Object { $_.Tier -eq 1 }).Count | Should -Be 0
    }
    It 'refuses a path that only looks listed after ..' {
        $r = Invoke-WithBoxes -Boxes @($script:Box) -Workers @((New-Row -Name 'stack1' -OvHost 'box.example.net' -OvPath '/home/overflow/..'))
        @($r.Sources | Where-Object { $_.Tier -eq 1 }).Count | Should -Be 0
    }
    It 'gathers from nothing when OverflowBoxes is empty or missing (fail closed)' {
        $w = @((New-Row -Name 'stack1' -OvHost 'box.example.net'))
        @((Invoke-WithBoxes -Boxes @() -Workers $w).Sources | Where-Object { $_.Tier -eq 1 }).Count | Should -Be 0
        @((Invoke-WithBoxes -NoKey -Workers $w).Sources | Where-Object { $_.Tier -eq 1 }).Count | Should -Be 0
    }
    It 'still builds the stack source of a stack whose box is refused' {
        $r = Invoke-WithBoxes -Boxes @() -Workers @((New-Row -Name 'stack1' -OvHost 'music.example.net'))
        @($r.Sources | Where-Object { $_.Name -eq 'stack1' }).Count | Should -Be 1
    }
    It 'matches the host case-insensitively and the path after normalising it' {
        $r = Invoke-WithBoxes -Boxes @(@{ Host = 'BOX.example.NET'; User = 'u123'; Path = '/home//overflow/' }) `
                              -Workers @((New-Row -Name 'stack1' -OvHost 'box.example.net' -OvPath '/home/overflow'))
        @($r.Sources | Where-Object { $_.Tier -eq 1 }).Count | Should -Be 1
    }
    It 'refuses another port when the entry pins one' {
        $pinned = @{ Host = 'box.example.net'; User = 'u123'; Path = '/home/overflow'; Port = 23 }
        @((Invoke-WithBoxes -Boxes @($pinned) -Workers @((New-Row -Name 's' -OvHost 'box.example.net' -OvPort 23))).Sources |
            Where-Object { $_.Tier -eq 1 }).Count | Should -Be 1
        @((Invoke-WithBoxes -Boxes @($pinned) -Workers @((New-Row -Name 's' -OvHost 'box.example.net' -OvPort 2222))).Sources |
            Where-Object { $_.Tier -eq 1 }).Count | Should -Be 0
    }
    It 'does not let a refused declaration take the slot of an allowed one for the same box key' {
        # Same host key and path as the real box, but another host: listed FIRST, it
        # must not occupy the dedupe key and push the genuine declaration out.
        $r = Invoke-WithBoxes -Boxes @($script:Box) -Workers @(
            (New-Row -Name 'rogue' -OvHost 'music.example.net'),
            (New-Row -Name 'stack1' -OvHost 'box.example.net'))
        $ov = @($r.Sources | Where-Object { $_.Tier -eq 1 })
        $ov.Count | Should -Be 1
        $ov[0].SshHost | Should -Be 'box.example.net'
    }
    It 'says which declaration it refused and what to add' {
        InModuleScope PnPipeline -Parameters @{ c = ($script:Cfg.Clone()); w = @((New-Row -Name 'stack1' -OvHost 'music.example.net')) } {
            param($c, $w)
            $c['OverflowBoxes'] = @()
            Mock Write-PnLog { }
            New-PnFleetResult -Config $c -Workers $w -Ok $true -FromCache $false -FailureReason '' | Out-Null
            Should -Invoke Write-PnLog -ParameterFilter {
                $Level -eq 'WARN' -and $Message -like "*stack1*music.example.net*u123*/home/overflow*OverflowBoxes*"
            } -Times 1 -Exactly
        }
    }
}

Describe 'Selection drains the stacks before the overflow (O7)' {
    BeforeAll {
        function New-PnFakeSource {
            param([string]$Name, [hashtable]$Units = @{})
            $t = [PSCustomObject]@{ Name = $Name; Units = $Units }
            $t | Add-Member ScriptMethod BeginSourceScan { }
            $t | Add-Member ScriptMethod EndSourceScan { }
            $t | Add-Member ScriptMethod ListUnitNames { return @($this.Units.Keys) }
            $t | Add-Member ScriptMethod ListUnitAlbums { param($n) return @($this.Units[$n]) }
            return $t
        }
        function New-PnFakeSet {
            param([System.Collections.Specialized.OrderedDictionary]$Sources)
            $s = [PSCustomObject]@{ Map = $Sources }
            $s | Add-Member ScriptMethod SourceNames { return @($this.Map.Keys) }
            $s | Add-Member ScriptMethod Source { param($n) return $this.Map[$n] }
            $s | Add-Member ScriptMethod Destination { return $null }
            $s | Add-Member ScriptMethod Dispose { }
            return $s
        }
        function New-PnAlbumRow {
            param([string]$RelPath, [int]$Tracks = 10, [int]$DaysOld = 0)
            return [PSCustomObject]@{ RelPath = $RelPath; TrackCount = $Tracks; Bytes = 10
                                      LastWriteTime = (Get-Date).AddDays(-$DaysOld) }
        }
        $script:SelCfg = @{
            BatchTargetTracks = 10; BatchMaxGB = 60; StateDir = $env:TEMP
            Sources = @(@{ Name = 'stack1'; Tier = 0 }, @{ Name = 'ovf-74f2f1bb'; Tier = 1 })
        }
    }

    It 'takes a NEWER stack unit over an OLDER overflow unit when only one fits' {
        $set = New-PnFakeSet -Sources ([ordered]@{
            'ovf-74f2f1bb' = (New-PnFakeSource -Name 'ovf-74f2f1bb' -Units @{ 'Old' = @((New-PnAlbumRow -RelPath 'Old/A' -DaysOld 30)) })
            stack1         = (New-PnFakeSource -Name 'stack1' -Units @{ 'New' = @((New-PnAlbumRow -RelPath 'New/B' -DaysOld 0)) })
        })
        $sel = InModuleScope PnPipeline -Parameters @{ c = $script:SelCfg; s = $set } {
            param($c, $s) Get-PnBatchSelection -Config $c -TransferSet $s
        }
        @(@($sel.Units).Albums.RelPath) | Should -Be @('New/B')
    }

    It 'fills from the overflow once the stacks are empty' {
        $set = New-PnFakeSet -Sources ([ordered]@{
            stack1         = (New-PnFakeSource -Name 'stack1' -Units @{})
            'ovf-74f2f1bb' = (New-PnFakeSource -Name 'ovf-74f2f1bb' -Units @{ 'Old' = @((New-PnAlbumRow -RelPath 'Old/A' -DaysOld 30)) })
        })
        $sel = InModuleScope PnPipeline -Parameters @{ c = $script:SelCfg; s = $set } {
            param($c, $s) Get-PnBatchSelection -Config $c -TransferSet $s
        }
        @(@($sel.Units).Albums.RelPath) | Should -Be @('Old/A')
    }

    It 'reads an unknown source as tier 0' {
        InModuleScope PnPipeline -Parameters @{ c = $script:SelCfg } {
            param($c) Get-PnSourceTier -Config $c -Name 'nobody' | Should -Be 0
        }
    }
}
