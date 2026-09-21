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
    #>
    $candidates = @('C:\Program Files\Git\bin\bash.exe', 'C:\Program Files\Git\usr\bin\bash.exe')
    $onPath = (Get-Command bash.exe -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($onPath) { $candidates += [string]$onPath.Source }

    foreach ($p in $candidates) {
        if (-not [string]::IsNullOrWhiteSpace($p) -and (Test-Path -LiteralPath $p)) { return $p }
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
