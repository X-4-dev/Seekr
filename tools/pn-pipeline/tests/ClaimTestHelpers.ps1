# Shared by the claim test files. Dot-source inside BeforeAll.

function Get-PnTestBash {
    foreach ($p in @('C:\Program Files\Git\bin\bash.exe', 'C:\Program Files\Git\usr\bin\bash.exe')) {
        if (Test-Path -LiteralPath $p) { return $p }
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
