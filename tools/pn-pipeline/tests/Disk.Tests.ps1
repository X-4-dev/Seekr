BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Test-PnDiskHeadroom' {
    It 'allows the batch when free space covers double its size plus margin' {
        $r = InModuleScope PnPipeline {
            Mock Get-PnFreeBytes { return [long](40GB) }
            Test-PnDiskHeadroom -Config @{ Root = 'D:\p'; DiskMarginGB = 2 } -Bytes ([long](18GB))
        }
        $r | Should -BeTrue    # needs 18*2 + 2 = 38GB, has 40GB
    }

    It 'refuses the batch when free space is short' {
        $r = InModuleScope PnPipeline {
            Mock Get-PnFreeBytes { return [long](37GB) }
            Test-PnDiskHeadroom -Config @{ Root = 'D:\p'; DiskMarginGB = 2 } -Bytes ([long](18GB))
        }
        $r | Should -BeFalse   # needs 38GB, has 37GB
    }

    It 'allows a zero-byte batch regardless of margin' {
        $r = InModuleScope PnPipeline {
            Mock Get-PnFreeBytes { return [long](3GB) }
            Test-PnDiskHeadroom -Config @{ Root = 'D:\p'; DiskMarginGB = 2 } -Bytes ([long]0)
        }
        $r | Should -BeTrue
    }
}

Describe 'Get-PnFreeBytes' {
    It 'reports a positive figure for the drive this test runs on' {
        $r = InModuleScope PnPipeline -Parameters @{ p = $TestDrive.ToString() } {
            param($p); Get-PnFreeBytes -Path $p
        }
        $r | Should -BeGreaterThan 0
    }

    It 'returns zero for a drive that is not mounted rather than throwing' {
        $r = InModuleScope PnPipeline {
            Get-PnFreeBytes -Path 'Q:\definitely\not\mounted'
        }
        $r | Should -Be 0
    }
}
