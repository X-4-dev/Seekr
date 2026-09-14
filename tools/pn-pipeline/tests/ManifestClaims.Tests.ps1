BeforeAll { Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force }

Describe 'Manifest claim fields' {
    BeforeEach {
        $script:root = Join-Path $TestDrive ('m' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $script:cfg = @{ BatchesDir = (Join-Path $script:root 'batches'); StateDir = (Join-Path $script:root 'state') }
        New-Item -ItemType Directory -Path $script:cfg.BatchesDir -Force | Out-Null
    }

    It 'records ClaimSlot and ClaimRelPath from the album, Committed false, and survives a round trip' {
        $m = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $claimed = [PSCustomObject]@{ RelPath = 'A\One'; TrackCount = 2; Bytes = [long]10; Source = 'stack1'
                                          ClaimSlot = 'a0001'; ClaimRelPath = '.pn-claim/pnA/B1/a0001' }
            $plain   = [PSCustomObject]@{ RelPath = 'A\Two'; TrackCount = 1; Bytes = [long]5; Source = 'retry' }
            $u = [PSCustomObject]@{ Name = 'A'; Albums = @($claimed, $plain); TrackCount = 3; Bytes = [long]15; OldestWrite = (Get-Date) }
            $new = New-PnManifest -BatchId 'B1' -Units @($u) -Now (Get-Date)
            Save-PnManifest -Config $c -Manifest $new
            Get-PnManifest -Config $c -BatchId 'B1'
        }
        $a = @($m.Albums)
        $a[0].ClaimSlot    | Should -Be 'a0001'
        $a[0].ClaimRelPath | Should -Be '.pn-claim/pnA/B1/a0001'
        $a[0].Committed    | Should -BeFalse
        $a[1].ClaimSlot    | Should -BeNullOrEmpty
    }

    It 'accepts ceded as a status' {
        $m = InModuleScope PnPipeline -Parameters @{ c = $script:cfg } {
            param($c)
            $u = [PSCustomObject]@{ Name = 'A'; TrackCount = 1; Bytes = [long]1; OldestWrite = (Get-Date)
                                    Albums = @([PSCustomObject]@{ RelPath = 'A\One'; TrackCount = 1; Bytes = [long]1; Source = 's' }) }
            $new = New-PnManifest -BatchId 'B2' -Units @($u) -Now (Get-Date)
            Set-PnAlbumStatus -Config $c -Manifest $new -RelPath 'A\One' -Source 's' -Status 'ceded'
            Get-PnManifest -Config $c -BatchId 'B2'
        }
        $m.Albums[0].Status | Should -Be 'ceded'
    }
}
