<#
    Get-PnAppErrorLogPath, against the SHAPE A REAL INSTALL USES.

    §13 item 1 of the 2026-09-21 handoff -- "does Collect actually find PN's error log?" --
    was open from the day the feature was written, and §14g narrowed it to exactly this:
    the path search had never been run against a real Platinum Notes install anywhere.

    ANSWERED 2026-09-23, by the first live drive. The file is at

        %LOCALAPPDATA%\Mixed In Key\PlatinumNotes\10.0\PlatinumNotesErrorLog.xml

    (217,639 bytes, Platinum Notes 10.5.395.0). Every one of the five candidates the
    function probed missed it, for two reasons at once:

      1. `PlatinumNotes` has NO SPACE. The candidates all spelled it `Platinum Notes`.
      2. There is a VERSION DIRECTORY under it, which no candidate had. The version is
         not the file version -- `10.0` for a 10.5.395.0 build -- so it cannot be
         composed from anything the pipeline knows. It has to be enumerated.

    The FILENAME was right all along, which disproves the standing lead that
    `PlatinumNotesErrorLog.xml` might be an artifact of the hand-copy into the repo.

    These tests build that directory shape and assert the search finds it. They set
    $env:LOCALAPPDATA and $env:APPDATA, which is the only way to reach a function that
    reads them directly, and restore both however they exit.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Get-PnAppErrorLogPath finds a real install''s log' {

    BeforeEach {
        $script:local = Join-Path $TestDrive ('la-' + [guid]::NewGuid().ToString('n').Substring(0, 6))
        $script:roam  = Join-Path $TestDrive ('rm-' + [guid]::NewGuid().ToString('n').Substring(0, 6))
        New-Item -ItemType Directory -Path $script:local -Force | Out-Null
        New-Item -ItemType Directory -Path $script:roam  -Force | Out-Null
    }

    # No angle brackets in an It name: Pester reads them as data placeholders and prints
    # the name with '$null' substituted in.
    It 'finds it under Mixed In Key\PlatinumNotes\10.0\ -- the measured shape' {
        $dir = Join-Path $script:local 'Mixed In Key\PlatinumNotes\10.0'
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
        $file = Join-Path $dir 'PlatinumNotesErrorLog.xml'
        Set-Content -LiteralPath $file -Value '<E2ETraceEvent />' -Encoding UTF8

        InModuleScope PnPipeline -Parameters @{ L = $script:local; R = $script:roam; Want = $file } {
            param($L, $R, $Want)
            $oldL = $env:LOCALAPPDATA; $oldR = $env:APPDATA
            try {
                $env:LOCALAPPDATA = $L; $env:APPDATA = $R
                (Get-PnAppErrorLogPath -Config @{}) | Should -Be $Want
            }
            finally { $env:LOCALAPPDATA = $oldL; $env:APPDATA = $oldR }
        }
    }

    It 'prefers the most recently written version directory when a box carries several' {
        foreach ($v in @('9.0', '10.0', '11.0')) {
            $d = Join-Path $script:local "Mixed In Key\PlatinumNotes\$v"
            New-Item -ItemType Directory -Path $d -Force | Out-Null
            Set-Content -LiteralPath (Join-Path $d 'PlatinumNotesErrorLog.xml') -Value '<E2ETraceEvent />' -Encoding UTF8
        }
        # The one PN is actually writing to. Not the highest version, deliberately: an
        # upgrade leaves the old directory behind and version order is not install order.
        $live = Join-Path $script:local 'Mixed In Key\PlatinumNotes\9.0\PlatinumNotesErrorLog.xml'
        (Get-Item -LiteralPath $live).LastWriteTimeUtc = (Get-Date).ToUniversalTime().AddHours(1)

        InModuleScope PnPipeline -Parameters @{ L = $script:local; R = $script:roam; Want = $live } {
            param($L, $R, $Want)
            $oldL = $env:LOCALAPPDATA; $oldR = $env:APPDATA
            try {
                $env:LOCALAPPDATA = $L; $env:APPDATA = $R
                (Get-PnAppErrorLogPath -Config @{}) | Should -Be $Want
            }
            finally { $env:LOCALAPPDATA = $oldL; $env:APPDATA = $oldR }
        }
    }

    It 'still honours PnErrorLogPath over everything it can find' {
        $dir = Join-Path $script:local 'Mixed In Key\PlatinumNotes\10.0'
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $dir 'PlatinumNotesErrorLog.xml') -Value '<E2ETraceEvent />' -Encoding UTF8
        $explicit = Join-Path $TestDrive 'explicit.xml'
        Set-Content -LiteralPath $explicit -Value '<E2ETraceEvent />' -Encoding UTF8

        InModuleScope PnPipeline -Parameters @{ L = $script:local; R = $script:roam; X = $explicit } {
            param($L, $R, $X)
            $oldL = $env:LOCALAPPDATA; $oldR = $env:APPDATA
            try {
                $env:LOCALAPPDATA = $L; $env:APPDATA = $R
                (Get-PnAppErrorLogPath -Config @{ PnErrorLogPath = $X }) | Should -Be $X
            }
            finally { $env:LOCALAPPDATA = $oldL; $env:APPDATA = $oldR }
        }
    }

    It 'returns empty, and does not throw, when nothing is installed' {
        InModuleScope PnPipeline -Parameters @{ L = $script:local; R = $script:roam } {
            param($L, $R)
            $oldL = $env:LOCALAPPDATA; $oldR = $env:APPDATA
            try {
                $env:LOCALAPPDATA = $L; $env:APPDATA = $R
                (Get-PnAppErrorLogPath -Config @{}) | Should -Be ''
            }
            finally { $env:LOCALAPPDATA = $oldL; $env:APPDATA = $oldR }
        }
    }

    It 'keeps the spaced spelling working too, in case another build uses it' {
        $dir = Join-Path $script:local 'Mixed In Key\Platinum Notes'
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
        $file = Join-Path $dir 'PlatinumNotesErrorLog.xml'
        Set-Content -LiteralPath $file -Value '<E2ETraceEvent />' -Encoding UTF8

        InModuleScope PnPipeline -Parameters @{ L = $script:local; R = $script:roam; Want = $file } {
            param($L, $R, $Want)
            $oldL = $env:LOCALAPPDATA; $oldR = $env:APPDATA
            try {
                $env:LOCALAPPDATA = $L; $env:APPDATA = $R
                (Get-PnAppErrorLogPath -Config @{}) | Should -Be $Want
            }
            finally { $env:LOCALAPPDATA = $oldL; $env:APPDATA = $oldR }
        }
    }
}
