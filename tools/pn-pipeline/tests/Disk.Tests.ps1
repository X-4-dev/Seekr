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

    It 'reserves the disk brake floor when it is larger than DiskMarginGB' {
        # A batch that ends Process under DiskBrakeGB is paused by its own brake and waits for
        # space its own staged files hold: it never finishes without an operator.
        $r = InModuleScope PnPipeline {
            Mock Get-PnFreeBytes { return [long](40GB) }
            Test-PnDiskHeadroom -Config @{ Root = 'D:\p'; DiskMarginGB = 2; DiskBrakeGB = 5 } -Bytes ([long](18GB))
        }
        $r | Should -BeFalse   # needs 18*2 + max(2, 5) = 41GB, has 40GB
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

Describe 'Test-PnDiskHeadroom charges output OutputSizeRatio x input' {
    <#
        Test-PnDiskHeadroom summed $Bytes once per staging directory per volume, so with
        PnInputDir and PnOutputDir on one drive a batch had to fit 2 x bytes + margin.
        The real workload is ~80% FLAC -> MP3 320 and ~20% MP3 -> MP3, so output runs near
        half of input: the guard reserved space that would never be used, and the silent
        tail-trim in Assemble then halved every batch. Measured 2026-09-11: ~151GB free,
        margin 10GB, ceiling (151-10)/2 = ~70GB against BatchMaxGB = 100.
    #>

    It 'asks for (1 + ratio) x bytes when input and output share a volume' {
        $r = InModuleScope PnPipeline {
            Mock Get-PnFreeBytes { return [long](32GB) }
            Test-PnDiskHeadroom -Bytes ([long]20GB) -Config @{
                Root = 'D:\p'; PnInputDir = 'C:\pn\in'; PnOutputDir = 'C:\pn\out'
                DiskMarginGB = 2; OutputSizeRatio = 0.5; LogDir = 'D:\p\logs' }
        }
        $r | Should -BeTrue     # C: needs 20 + 10 + 2 = 32GB, has 32GB
    }

    It 'refuses when the shared volume is one byte short of (1 + ratio) x bytes' {
        $r = InModuleScope PnPipeline {
            Mock Get-PnFreeBytes { return [long](32GB) - 1 }
            Test-PnDiskHeadroom -Bytes ([long]20GB) -Config @{
                Root = 'D:\p'; PnInputDir = 'C:\pn\in'; PnOutputDir = 'C:\pn\out'
                DiskMarginGB = 2; OutputSizeRatio = 0.5; LogDir = 'D:\p\logs' }
        }
        $r | Should -BeFalse
    }

    It 'charges the output volume only the ratio when the two are split' {
        # The point of splitting: the output volume no longer has to hold a full copy.
        $r = InModuleScope PnPipeline {
            Mock Get-PnFreeBytes { param($Path) if ($Path -like 'E:*') { [long]12GB } else { [long]22GB } }
            Test-PnDiskHeadroom -Bytes ([long]20GB) -Config @{
                Root = 'D:\p'; PnInputDir = 'C:\pn\in'; PnOutputDir = 'E:\pn\out'
                DiskMarginGB = 2; OutputSizeRatio = 0.5; LogDir = 'D:\p\logs' }
        }
        $r | Should -BeTrue     # C: needs 22, has 22.  E: needs 10 + 2 = 12, has 12
    }

    It 'allows a ratio above 1.0 for a deployment that converts up' {
        <#
            THE FREE-SPACE FIGURE IS CHOSEN TO DISCRIMINATE, and the first version of this
            test was not. It used 40GB, where a ratio of 1.5 needs 52GB and refuses -- but
            so does the default 1.0, which needs 42GB. The test therefore passed whether
            the ratio was read at all, and mutation testing could not kill it.

            45GB splits them: 1.0 needs 42 and would ALLOW, 1.5 needs 52 and must refuse.
            So a refusal here can only mean the ratio above 1.0 was honoured.
        #>
        $r = InModuleScope PnPipeline {
            Mock Get-PnFreeBytes { return [long](45GB) }
            Test-PnDiskHeadroom -Bytes ([long]20GB) -Config @{
                Root = 'D:\p'; PnInputDir = 'C:\pn\in'; PnOutputDir = 'C:\pn\out'
                DiskMarginGB = 2; OutputSizeRatio = 1.5; LogDir = 'D:\p\logs' }
        }
        $r | Should -BeFalse    # needs 20 + 30 + 2 = 52GB, has 45GB. No upper clamp.
    }

    It 'would have allowed that same batch at the default ratio' {
        # The control for the test above: same bytes, same free space, ratio 1.0.
        $r = InModuleScope PnPipeline {
            Mock Get-PnFreeBytes { return [long](45GB) }
            Test-PnDiskHeadroom -Bytes ([long]20GB) -Config @{
                Root = 'D:\p'; PnInputDir = 'C:\pn\in'; PnOutputDir = 'C:\pn\out'
                DiskMarginGB = 2; OutputSizeRatio = 1.0; LogDir = 'D:\p\logs' }
        }
        $r | Should -BeTrue     # needs 20 + 20 + 2 = 42GB, has 45GB
    }

    It 'uses the ratio in the no-staging-dirs fallback too' {
        $r = InModuleScope PnPipeline {
            Mock Get-PnFreeBytes { return [long](32GB) }
            Test-PnDiskHeadroom -Bytes ([long]20GB) -Config @{
                Root = 'D:\p'; DiskMarginGB = 2; OutputSizeRatio = 0.5; LogDir = 'D:\p\logs' }
        }
        $r | Should -BeTrue     # 20 * (1 + 0.5) + 2 = 32GB
    }
}

Describe 'Get-PnOutputSizeRatio refuses to believe a ratio that would overfill the disk' {
    <#
        Under-estimating the ratio fills the volume mid-batch, so every reading that is
        not a usable positive number falls back to 1.0 -- what this guard assumed before
        the key existed -- rather than to something smaller.
    #>
    BeforeEach {
        $script:logDir = Join-Path $TestDrive ('ratio' + [guid]::NewGuid().ToString('n').Substring(0, 6))
        New-Item -ItemType Directory -Path $script:logDir -Force | Out-Null
    }

    It 'reads a missing key as 1.0 and says nothing' {
        $r = InModuleScope PnPipeline -Parameters @{ l = $script:logDir } {
            param($l)
            $script:PnOutputRatioWarned = $false
            $v = Get-PnOutputSizeRatio -Config @{ LogDir = $l }
            [PSCustomObject]@{ Value = $v; Logged = @(Get-ChildItem -LiteralPath $l -File).Count }
        }
        $r.Value  | Should -Be 1.0
        $r.Logged | Should -Be 0   # a default is not a mistake and must not be reported as one
    }

    It 'reads zero, negative and non-numeric as 1.0' {
        $r = InModuleScope PnPipeline -Parameters @{ l = $script:logDir } {
            param($l)
            @(0, -0.5, 'half', '', $null) | ForEach-Object {
                Get-PnOutputSizeRatio -Config @{ LogDir = $l; OutputSizeRatio = $_ }
            }
        }
        @($r) | ForEach-Object { $_ | Should -Be 1.0 }
    }

    It 'warns once, not once per call' {
        # Test-PnDiskHeadroom runs inside Assemble's trim loop -- once per unit dropped --
        # so a line per call is hundreds per batch.
        $r = InModuleScope PnPipeline -Parameters @{ l = $script:logDir } {
            param($l)
            $script:PnOutputRatioWarned = $false
            1..5 | ForEach-Object { Get-PnOutputSizeRatio -Config @{ LogDir = $l; OutputSizeRatio = 0 } | Out-Null }
            @(Get-ChildItem -LiteralPath $l -Filter '*.log' -File |
              ForEach-Object { Get-Content -LiteralPath $_.FullName } |
              Where-Object { $_ -match 'OutputSizeRatio' }).Count
        }
        $r | Should -Be 1
    }

    It 'reads a decimal string the same way whatever the machine culture is' {
        # config.psd1 values arrive as doubles, but a hand-edited one can arrive as a
        # string. PowerShell's string -> double conversion is invariant; [double]::TryParse
        # is not, and would read '0.55' as 55 on a comma-decimal machine.
        $r = InModuleScope PnPipeline -Parameters @{ l = $script:logDir } {
            param($l); Get-PnOutputSizeRatio -Config @{ LogDir = $l; OutputSizeRatio = '0.55' }
        }
        $r | Should -Be 0.55
    }
}
