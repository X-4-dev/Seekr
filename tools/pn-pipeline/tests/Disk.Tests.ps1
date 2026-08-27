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

Describe 'Test-PnDiskHeadroom measures the volumes that actually receive the bytes' {
    <#
        It measured `Root`, which was right only because the example layout put Root and
        both staging trees on one drive. The operator moved PnInputDir/PnOutputDir to
        C:\pn\in and C:\pn\out on 2026-08-27 to buy back MAX_PATH budget, leaving Root on
        another volume -- and the guard then reported on a disk that receives none of the
        ~100GB a full batch stages. It would have waved the batch through and filled the
        system drive.
    #>
    It 'requires double on one volume when input and output share it' {
        $r = InModuleScope PnPipeline {
            Mock Get-PnFreeBytes { return [long](40GB) }
            Test-PnDiskHeadroom -Bytes ([long]18GB) -Config @{
                Root = 'D:\p'; PnInputDir = 'C:\pn\in'; PnOutputDir = 'C:\pn\out'; DiskMarginGB = 2 }
        }
        $r | Should -BeTrue     # C: needs 18+18+2 = 38GB, has 40GB
    }

    It 'refuses when the shared staging volume is short, whatever Root has' {
        $r = InModuleScope PnPipeline {
            # Root's volume is enormous; the staging volume is not. Only the latter counts.
            Mock Get-PnFreeBytes { param($Path) if ($Path -like 'D:*') { [long]500GB } else { [long]37GB } }
            Test-PnDiskHeadroom -Bytes ([long]18GB) -Config @{
                Root = 'D:\p'; PnInputDir = 'C:\pn\in'; PnOutputDir = 'C:\pn\out'; DiskMarginGB = 2 }
        }
        $r | Should -BeFalse    # C: needs 38GB, has 37GB -- and D: having 500GB is irrelevant
    }

    It 'requires only a single copy on each volume when input and output are split' {
        $r = InModuleScope PnPipeline {
            Mock Get-PnFreeBytes { return [long](21GB) }
            Test-PnDiskHeadroom -Bytes ([long]18GB) -Config @{
                Root = 'D:\p'; PnInputDir = 'C:\pn\in'; PnOutputDir = 'E:\pn\out'; DiskMarginGB = 2 }
        }
        $r | Should -BeTrue     # each volume needs 18+2 = 20GB, each has 21GB
    }

    It 'still refuses when one of two split volumes is short' {
        $r = InModuleScope PnPipeline {
            Mock Get-PnFreeBytes { param($Path) if ($Path -like 'E:*') { [long]19GB } else { [long]500GB } }
            Test-PnDiskHeadroom -Bytes ([long]18GB) -Config @{
                Root = 'D:\p'; PnInputDir = 'C:\pn\in'; PnOutputDir = 'E:\pn\out'; DiskMarginGB = 2 }
        }
        $r | Should -BeFalse
    }

    It 'falls back to Root when the staging dirs are not configured' {
        # Every existing caller and config predates this; none may start failing.
        $r = InModuleScope PnPipeline {
            Mock Get-PnFreeBytes { return [long](40GB) }
            Test-PnDiskHeadroom -Config @{ Root = 'D:\p'; DiskMarginGB = 2 } -Bytes ([long]18GB)
        }
        $r | Should -BeTrue
    }
}
