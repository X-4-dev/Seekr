# Shared by the claim test files. Dot-source inside BeforeAll.

function Get-PnTestBash {
    <#
        Git Bash, or $null. SIX test files gate their whole Describe on this, and between
        them they are the ONLY tests that execute the real claim and ship shell commands --
        60 of them, and the only behavioural coverage of the production (WinSCP) claim seam,
        whose 13 methods are otherwise kept in step with the Local seam by hand.

        A SILENT SKIP ON AN ACCEPTANCE GATE IS A GREEN RUN THAT PROVED LESS THAN IT LOOKS.
        DEPLOY.md tells the operator to run this suite at step 3 and after every upgrade,
        and its prerequisites did not ask for Git -- so a box commissioned by following the
        document scored 990/0/60-skipped and read as a pass. Same failure mode as the
        inventory parser's "tolerant is not silent", which this codebase has already paid
        for once. The warning below is the whole fix; PATH is searched too, so a
        non-default Git install stops counting as absent.

        ONLY GIT BASH COUNTS (2026-10-16). Any bash.exe on PATH used to be accepted, and on
        a box with WSL the first one is C:\Windows\System32\bash.exe -- WSL's launcher, a
        Linux shell that cannot read the /c/... paths these tests hand it. With Git
        missing, the tests would have run against it rather than skip, and
        Watch-PnMutationRun.ps1's guard (which asks this same function) would have passed.
        A candidate is accepted only inside a Git for Windows tree (Test-PnGitBashPath).
        Git's own location on PATH is searched as well, for an install outside Program Files.
    #>
    $candidates = @('C:\Program Files\Git\bin\bash.exe', 'C:\Program Files\Git\usr\bin\bash.exe')
    $onPath = (Get-Command bash.exe -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($onPath) { $candidates += [string]$onPath.Source }
    $git = (Get-Command git.exe -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($git) {
        # <root>\cmd\git.exe, <root>\bin\git.exe or <root>\mingw64\bin\git.exe: bash is
        # <root>\bin\bash.exe, one or two levels up.
        $d = Split-Path -Parent ([string]$git.Source)
        foreach ($up in 1..2) {
            $d = Split-Path -Parent $d
            if ($d) { $candidates += (Join-Path $d 'bin\bash.exe') }
        }
    }

    foreach ($p in $candidates) {
        if (Test-PnGitBashPath -Path $p) { return $p }
    }

    # Once per process, however many files ask.
    if (-not $script:PnBashWarned) {
        $script:PnBashWarned = $true
        Write-Warning ('Git Bash not found: 60 shell-backed tests across 6 files will SKIP. ' +
                       'They are the only tests that run the real claim and ship commands, and the only ' +
                       'behavioural coverage of the WinSCP claim seam. Install Git for Windows before ' +
                       'treating this run as an acceptance gate. Checked: ' + ($candidates -join '; '))
    }
    return $null
}

function Test-PnGitBashPath {
    <#
        True when $Path is a bash.exe inside a Git for Windows tree: <root>\bin\bash.exe or
        <root>\usr\bin\bash.exe, where <root> holds cmd\git.exe. Decided from the layout,
        never by running it -- running System32\bash.exe starts WSL.
    #>
    param([string]$Path)
    if ([string]::IsNullOrWhiteSpace($Path)) { return $false }
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $false }
    if ((Split-Path -Leaf $Path) -ne 'bash.exe') { return $false }
    $bin = Split-Path -Parent $Path
    if ((Split-Path -Leaf $bin) -ne 'bin') { return $false }
    $root = Split-Path -Parent $bin
    if ((Split-Path -Leaf $root) -eq 'usr') { $root = Split-Path -Parent $root }
    if ([string]::IsNullOrWhiteSpace($root)) { return $false }
    return (Test-Path -LiteralPath (Join-Path $root 'cmd\git.exe') -PathType Leaf)
}

function ConvertTo-PnMsysPath {
    # C:\Users\x -> /c/Users/x, the form Git Bash's coreutils understand.
    param([Parameter(Mandatory)][string]$Path)
    return ('/' + $Path.Substring(0, 1).ToLowerInvariant() + $Path.Substring(2).Replace('\', '/'))
}

function New-PnBashSession {
    <#
        A stand-in for a WinSCP Session whose ExecuteCommand really runs the command, in
        Git Bash. The command goes through a FILE, not an argument: Windows PowerShell 5.1
        does not escape embedded double quotes when it passes a native argument, and every
        claim command is full of them.
    #>
    param([Parameter(Mandatory)][string]$Bash)
    $s = [PSCustomObject]@{ Bash = $Bash; Commands = (New-Object System.Collections.ArrayList) }
    $s | Add-Member ScriptMethod ExecuteCommand {
        param([string]$Command)
        [void]$this.Commands.Add($Command)
        $f = [System.IO.Path]::Combine([System.IO.Path]::GetTempPath(),
                                       ('pncmd-' + [guid]::NewGuid().ToString('N') + '.sh'))
        [System.IO.File]::WriteAllText($f, "exec 2>/dev/null`n" + $Command + "`n",
                                       (New-Object System.Text.UTF8Encoding($false)))
        try { $lines = & $this.Bash --noprofile --norc $f }
        finally { Remove-Item -LiteralPath $f -Force -ErrorAction SilentlyContinue }
        return [PSCustomObject]@{
            ExitCode = 0; ErrorOutput = ''
            Output   = ((@($lines) | ForEach-Object { [string]$_ }) -join "`n") }
    }
    $s | Add-Member ScriptMethod Dispose { }
    return $s
}

function New-PnTestAlbum {
    param([Parameter(Mandatory)][string]$Path, [string[]]$Tracks = @('01.mp3', '02.mp3'), [int]$Size = 100)
    New-Item -ItemType Directory -Path $Path -Force | Out-Null
    foreach ($t in $Tracks) {
        [System.IO.File]::WriteAllBytes((Join-Path $Path $t), (New-Object byte[] $Size))
    }
}

function Set-PnTestDirAge {
    param([Parameter(Mandatory)][string]$Path, [Parameter(Mandatory)][int]$Minutes)
    [System.IO.Directory]::SetLastWriteTimeUtc($Path, [DateTime]::UtcNow.AddMinutes(-$Minutes))
}
