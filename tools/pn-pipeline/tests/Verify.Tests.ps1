BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Test-PnCopyVerified' {
    BeforeEach {
        $script:src = Join-Path $TestDrive 'src'
        $script:dst = Join-Path $TestDrive 'dst'
        foreach ($d in @($script:src, $script:dst)) {
            if (Test-Path $d) { Remove-Item $d -Recurse -Force }
            New-Item -ItemType Directory -Path $d -Force | Out-Null
        }
        'hello' | Set-Content (Join-Path $script:src 'a.flac') -NoNewline
        'world' | Set-Content (Join-Path $script:src 'b.flac') -NoNewline
    }

    It 'passes for an identical copy' {
        Copy-Item (Join-Path $script:src '*') $script:dst
        $r = InModuleScope PnPipeline -Parameters @{ s = $script:src; d = $script:dst } {
            param($s, $d); Test-PnCopyVerified -SourcePath $s -DestinationPath $d
        }
        $r | Should -BeTrue
    }

    It 'fails when a file is missing' {
        Copy-Item (Join-Path $script:src 'a.flac') $script:dst
        $r = InModuleScope PnPipeline -Parameters @{ s = $script:src; d = $script:dst } {
            param($s, $d); Test-PnCopyVerified -SourcePath $s -DestinationPath $d
        }
        $r | Should -BeFalse
    }

    It 'fails when a file is truncated' {
        Copy-Item (Join-Path $script:src '*') $script:dst
        'h' | Set-Content (Join-Path $script:dst 'a.flac') -NoNewline
        $r = InModuleScope PnPipeline -Parameters @{ s = $script:src; d = $script:dst } {
            param($s, $d); Test-PnCopyVerified -SourcePath $s -DestinationPath $d
        }
        $r | Should -BeFalse
    }

    It 'fails when the destination does not exist' {
        $r = InModuleScope PnPipeline -Parameters @{ s = $script:src; d = (Join-Path $TestDrive 'nope') } {
            param($s, $d); Test-PnCopyVerified -SourcePath $s -DestinationPath $d
        }
        $r | Should -BeFalse
    }
}
