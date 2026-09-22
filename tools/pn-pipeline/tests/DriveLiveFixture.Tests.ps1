<#
    drive-pn-live.ps1 -Setup, black box, through a real `powershell.exe -File`.

    WHY THIS EXISTS. The live-drive handoff recorded the fixture as "built and populated:
    Fleetwood Mac\Future Games (8 tracks, 102.3 MB) and Amy Winehouse\Back to Black
    (10 tracks, 210.7 MB), copies". It never was. -Setup copied with

        Copy-Item -LiteralPath (Join-Path $a.Dir '*') -Destination $dst -Force

    and -LiteralPath means "this is a filename, not a pattern". Under Windows PowerShell
    5.1 -- the only shell this project supports -- the FileSystem provider swallows the
    not-found: nothing is copied, no error is raised, and $ErrorActionPreference = 'Stop'
    does not terminate. pwsh 7 throws ItemNotFoundException on the identical call, so the
    defect is invisible in every shell except the one it runs in. The script then printed
    "ok copied ... (8 tracks, 102.3 MB)" from numbers it had read off the SOURCE while
    enumerating it, so the report was true whether or not a byte arrived.

    MEASURED 2026-09-23: -Drive refused with "The fixture's completed tree is empty",
    which is the first and only time anything noticed -- and only because the drive was
    finally run.

    These tests are deliberately black-box and deliberately about the DESTINATION. The
    only assertion that could ever have caught this is one that looks at what landed.
#>

BeforeAll {
    $script:src    = Split-Path -Parent $PSScriptRoot
    $script:script = Join-Path $script:src 'drive-pn-live.ps1'
    $script:psExe  = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'

    # Bracketed names on purpose: `-Path "<dir>\*"` would also expand the wildcard, but
    # -Path reads [Deluxe] as a character class and would miss this album entirely. Real
    # album directories carry brackets constantly.
    $script:album1 = 'Fixture Artist [Deluxe]\First Album'
    $script:album2 = 'Fixture Artist [Deluxe]\Second Album (Remastered)'

    function script:New-FixtureSource {
        param([string]$Root)
        # album1 is the smaller of the two -- -Setup takes smallest first, and with
        # -Albums 2 both are taken, so the order only decides which is reported first.
        $a1 = Join-Path $Root $script:album1
        $a2 = Join-Path $Root $script:album2
        New-Item -ItemType Directory -Path $a1 -Force | Out-Null
        New-Item -ItemType Directory -Path $a2 -Force | Out-Null
        # Sized so the reported MB is distinctive and NON-zero: that number is the only
        # part of the report line computed from the DESTINATION, so it is the only part
        # a test can use as evidence the copy happened. 2 x 600 KB + 128 B -> 1.2 MB.
        [IO.File]::WriteAllBytes((Join-Path $a1 '01 One.flac'),   (New-Object byte[] 614400))
        [IO.File]::WriteAllBytes((Join-Path $a1 '02 Two.flac'),   (New-Object byte[] 614400))
        # A non-audio sidecar: the old `*` copy took everything in the directory, and the
        # replacement has to keep doing that -- cue sheets and covers travel with albums.
        [IO.File]::WriteAllBytes((Join-Path $a1 'cover.jpg'),     (New-Object byte[] 128))
        # 2 x 400 KB -> 0.8 MB.
        [IO.File]::WriteAllBytes((Join-Path $a2 '01 Alpha.mp3'),  (New-Object byte[] 409600))
        [IO.File]::WriteAllBytes((Join-Path $a2 '02 Beta.mp3'),   (New-Object byte[] 409600))
    }

    function script:Invoke-Setup {
        param([string]$SourceRoot, [string]$FixtureRoot, [string]$Sandbox)
        $out = Join-Path $TestDrive ('o-' + [guid]::NewGuid().ToString('n') + '.txt')
        $err = Join-Path $TestDrive ('e-' + [guid]::NewGuid().ToString('n') + '.txt')
        $a = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $script:script,
               '-FixtureRoot', $FixtureRoot,
               '-SourceRoot',  $SourceRoot,
               '-Albums',      '2',
               # NEVER let a test bind the C:\pn\in and C:\pn\out defaults: -Setup
               # creates them, and -TearDown deletes them wholesale.
               '-PnInputDir',  (Join-Path $Sandbox 'in'),
               '-PnOutputDir', (Join-Path $Sandbox 'out'))
        $p = Start-Process -FilePath $script:psExe -ArgumentList $a -PassThru -Wait -NoNewWindow `
             -RedirectStandardOutput $out -RedirectStandardError $err
        $text = ''
        foreach ($f in @($out, $err)) {
            if (Test-Path -LiteralPath $f) { $text += (Get-Content -LiteralPath $f -Raw -ErrorAction SilentlyContinue) }
        }
        [PSCustomObject]@{ ExitCode = $p.ExitCode; Text = [string]$text }
    }
}

Describe 'drive-pn-live.ps1 -Setup populates the fixture it reports building' {

    BeforeAll {
        $script:srcRoot = Join-Path $TestDrive 'source'
        $script:fxRoot  = Join-Path $TestDrive 'fixture'
        $script:sandbox = Join-Path $TestDrive 'pn'
        script:New-FixtureSource -Root $script:srcRoot
        $script:run = script:Invoke-Setup -SourceRoot $script:srcRoot -FixtureRoot $script:fxRoot -Sandbox $script:sandbox
    }

    It 'lands every source file, contents and all, in the fixture' {
        foreach ($rel in @($script:album1, $script:album2)) {
            $from = @(Get-ChildItem -LiteralPath (Join-Path $script:srcRoot $rel) -File)
            $from.Count | Should -BeGreaterThan 0
            foreach ($f in $from) {
                $landed = Join-Path (Join-Path $script:fxRoot "completed\$rel") $f.Name
                Test-Path -LiteralPath $landed | Should -BeTrue -Because "$rel\$($f.Name) has to be IN the fixture, not merely reported as copied"
                (Get-Item -LiteralPath $landed).Length | Should -Be $f.Length
            }
        }
    }

    It 'copies non-audio sidecars too, as the wildcard copy did' {
        Test-Path -LiteralPath (Join-Path $script:fxRoot "completed\$($script:album1)\cover.jpg") | Should -BeTrue
    }

    It 'leaves the source untouched' {
        @(Get-ChildItem -LiteralPath $script:srcRoot -File -Recurse).Count | Should -Be 5
    }

    It 'reports the size it measured in the FIXTURE, not the one it read off the source' {
        # The MB in this line is summed from the destination files. The broken version
        # printed the source's own bytes and was word for word identical on a run that
        # copied nothing -- so this, and only this, is the assertion that discriminates.
        $script:run.Text | Should -Match '3 file\(s\), 1\.2 MB -- verified in the fixture'
        $script:run.Text | Should -Match '2 file\(s\), 0\.8 MB -- verified in the fixture'
    }

    It 'is idempotent: a second -Setup leaves the same files in place' {
        $before = @(Get-ChildItem -LiteralPath (Join-Path $script:fxRoot 'completed') -File -Recurse).Count
        $again  = script:Invoke-Setup -SourceRoot $script:srcRoot -FixtureRoot $script:fxRoot -Sandbox $script:sandbox
        $again.Text | Should -Match 'verified in the fixture'
        @(Get-ChildItem -LiteralPath (Join-Path $script:fxRoot 'completed') -File -Recurse).Count | Should -Be $before
    }
}

Describe 'the Copy-Item trap this closes' {

    It 'copies NOTHING through a -LiteralPath wildcard, and 5.1 does not even complain' {
        $s = Join-Path $TestDrive 'trap-src'
        $d = Join-Path $TestDrive 'trap-dst'
        New-Item -ItemType Directory -Path $s -Force | Out-Null
        New-Item -ItemType Directory -Path $d -Force | Out-Null
        [IO.File]::WriteAllBytes((Join-Path $s 'a.flac'), (New-Object byte[] 16))
        [IO.File]::WriteAllBytes((Join-Path $s 'b.flac'), (New-Object byte[] 16))

        # Under 5.1 this returns silently; under pwsh 7 it throws ItemNotFoundException.
        # The assertion below is true either way, which is the whole point: the call can
        # never be relied on to copy, and only 7 tells you so.
        try { Copy-Item -LiteralPath (Join-Path $s '*') -Destination $d -Force -ErrorAction Stop }
        catch { }

        @(Get-ChildItem -LiteralPath $d -File).Count | Should -Be 0 -Because 'a literal `*` is a filename, not a pattern'
    }
}
