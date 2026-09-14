<#
    The two facts Part B rests on, measured on the REAL destination host (claims spec 11):
      Q2  `mv -T` onto a NON-EMPTY directory fails, onto an EMPTY one succeeds, onto a missing
          one succeeds -- through WinSCP's ExecuteCommand, as the ship worker runs it.
      Q1  the importer that consumes MusicDownloadPath ignores dot-directories. This script can
          only SHOW the config; a human must read the answer.

    Works in a SCRATCH directory beside the destination, never inside the beets inbox. Put it
    on the SAME filesystem as MusicDownloadPath: rename semantics are a property of the
    filesystem, so a scratch root on another mount answers a different question.

    Run:
      powershell.exe -NoProfile -File .\verify-ship-rename.ps1 -ConfigPath .\config.psd1 -ScratchRoot /mnt/data/music_download-renametest [-BeetsConfig /path/to/beets/config.yaml]
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$ConfigPath,
    [Parameter(Mandatory)][string]$ScratchRoot,
    [string]$BeetsConfig
)

$ErrorActionPreference = 'Stop'
# In the BODY, never a param default: $PSScriptRoot is empty in an advanced script's
# param() under `powershell.exe -File` (FileInvocation.Tests.ps1).
Import-Module (Join-Path $PSScriptRoot 'PnPipeline.psd1') -Force
$m = Get-Module PnPipeline
if ($ScratchRoot -notmatch '^/[A-Za-z0-9._/-]+$' -or $ScratchRoot -match '(^|/)music_download/?$') {
    throw "ScratchRoot '$ScratchRoot' must be a plain absolute path and not the live music_download root."
}

$t = & $m {
    param($p)
    $c = Get-PnConfig -Path $p
    $dest = $c.Destination
    if ($null -eq $dest) { $dest = @{} }
    New-PnWinScpTransfer -Config (Get-PnEndpointConfig -Config $c -Endpoint $dest)
} $ConfigPath

# The REAL MusicDownloadPath: rename semantics belong to a filesystem, and the example
# scratch root `/music_download-renametest` sits on / when the real path is on another mount.
$realMusic = [string](& $m {
    param($p)
    $c = Get-PnConfig -Path $p
    $dest = $c.Destination
    if ($null -eq $dest) { $dest = @{} }
    (Get-PnEndpointConfig -Config $c -Endpoint $dest).MusicDownloadPath
} $ConfigPath).TrimEnd('/')
if ($ScratchRoot.TrimEnd('/') -eq $realMusic -or $ScratchRoot.StartsWith($realMusic + '/')) {
    throw "ScratchRoot '$ScratchRoot' is, or is inside, the live MusicDownloadPath '$realMusic' -- the importer would see it. Use a sibling such as '$realMusic-renametest'."
}

$fails = 0
function Check { param([string]$What, [bool]$Ok) if ($Ok) { Write-Host "  PASS  $What" -ForegroundColor Green } else { Write-Host "  FAIL  $What" -ForegroundColor Red; $script:fails++ } }

$q = "'" + $ScratchRoot + "'"
$s = $t.OpenSession()
try {
    [void]$s.ExecuteCommand("rm -rf -- $q; mkdir -p $q/src1 $q/src2 $q/src3 $q/held $q/empty && head -c 5 /dev/zero > $q/src1/a && head -c 5 /dev/zero > $q/src2/a && head -c 5 /dev/zero > $q/src3/a && head -c 5 /dev/zero > $q/held/b; echo PN_OK")
    $rq = "'" + ($realMusic -replace "'", "'\''") + "'"
    $devs = ([string]$s.ExecuteCommand("echo PN_DEV `$(stat -c %d $q 2>/dev/null) `$(stat -c %d $rq 2>/dev/null)").Output).Trim()
    if ($devs -notmatch '^PN_DEV (\d+) (\d+)$' -or $Matches[1] -ne $Matches[2]) {
        throw ("ScratchRoot '$ScratchRoot' is not on the same filesystem as MusicDownloadPath '$realMusic' " +
               "(stat says: $devs). Use a sibling such as '$realMusic-renametest'.")
    }
    Write-Host "  ok    scratch root shares a filesystem with $realMusic"
    $mv = { param($a, $b) ([string]$s.ExecuteCommand("if mv -T -- $q/$a $q/$b 2>/dev/null; then echo PN_MOVED; elif [ -e $q/$b ]; then echo PN_HELD; else echo PN_FAILED; fi").Output).Trim() }
    Check 'mv -T onto a NON-EMPTY directory is refused (PN_HELD)' ((& $mv 'src1' 'held') -eq 'PN_HELD')
    Check '... and the non-empty target was not merged into' (([string]$s.ExecuteCommand("ls $q/held").Output).Trim() -eq 'b')
    Check 'mv -T onto an EMPTY directory replaces it (PN_MOVED)' ((& $mv 'src2' 'empty') -eq 'PN_MOVED')
    Check 'mv -T onto a missing path renames (PN_MOVED)' ((& $mv 'src3' 'fresh') -eq 'PN_MOVED')
    Check 'the ship capability probe passes' ($t.SupportsClaims())
}
finally {
    try { [void]$s.ExecuteCommand("rm -rf -- $q; echo PN_OK") } catch { }
    $s.Dispose()
}

Write-Host ''
Write-Host 'Q1 -- does the importer ignore dot-directories? Read the answer below yourself.'
if ($BeetsConfig) {
    $s2 = $t.OpenSession()
    # An unreadable path must NOT read as "no ignore: key": that answers Q1 yes for a file
    # nobody looked at (beets in a container, a typo). grep's exit code conflates the two.
    $bc = "'" + ($BeetsConfig -replace "'", "'\''") + "'"
    $q1 = "if [ ! -r $bc ]; then echo 'PN_NO_CONFIG -- cannot read that path on the destination host; Q1 is UNANSWERED, check the file by hand'; " +
          "elif grep -n -A6 '^ignore' $bc; then :; " +
          "else echo 'no top-level ignore: key -- beets defaults (which include .*) apply'; fi"
    try { Write-Host ([string]$s2.ExecuteCommand($q1).Output) }
    finally { $s2.Dispose() }
}
else {
    Write-Host '  Pass -BeetsConfig <path> to print the importer''s ignore list, or check it by hand:'
    Write-Host '  beets ignores .* by default; a config that sets `ignore:` REPLACES that default.'
}

if ($fails -gt 0) { Write-Host "$fails check(s) FAILED" -ForegroundColor Red; exit 1 }
Write-Host 'rename checks passed' -ForegroundColor Green
