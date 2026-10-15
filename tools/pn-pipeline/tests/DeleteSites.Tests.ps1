<#
    NO DELETE BY ACCIDENT (2.53.0, spec 3.1). Every Remove-Item, Move-Item and static
    [IO.File]::Delete / [IO.Directory]::Delete in the module and its two entry scripts is
    either inside Remove-PnAlbumFiles -- which checks a reason before it deletes album files
    -- or carries `# safety-allow: <reason>` on its own line. A new delete therefore cannot
    be added without being routed through the gate or allowed on purpose, in review.
#>

BeforeAll {
    $script:mod = (Resolve-Path "$PSScriptRoot\..").Path

    function Get-PnDeleteSite {
        param([Parameter(Mandatory)][string]$File)
        $tokens = $null; $errs = $null
        $ast = [System.Management.Automation.Language.Parser]::ParseFile($File, [ref]$tokens, [ref]$errs)
        $lines = [System.IO.File]::ReadAllLines($File)
        $names = @('Remove-Item', 'ri', 'rm', 'rmdir', 'rd', 'del', 'erase', 'Move-Item', 'mi', 'move')
        $sites = $ast.FindAll({
            param($n)
            if ($n -is [System.Management.Automation.Language.CommandAst]) {
                return ($names -contains [string]$n.GetCommandName())
            }
            if ($n -is [System.Management.Automation.Language.InvokeMemberExpressionAst] -and $n.Static -and
                $n.Expression -is [System.Management.Automation.Language.TypeExpressionAst]) {
                return ([string]$n.Member.Extent.Text -eq 'Delete' -and
                        [string]$n.Expression.TypeName.FullName -match '^(System\.)?IO\.(File|Directory)$')
            }
            return $false
        }, $true)
        foreach ($s in $sites) {
            $fn = $s.Parent
            while ($null -ne $fn -and $fn -isnot [System.Management.Automation.Language.FunctionDefinitionAst]) { $fn = $fn.Parent }
            $line = $lines[$s.Extent.StartLineNumber - 1]
            [PSCustomObject]@{
                File     = [System.IO.Path]::GetFileName($File)
                Line     = $s.Extent.StartLineNumber
                Text     = $line.Trim()
                Function = $(if ($fn) { $fn.Name } else { '' })
                Allowed  = ($line -match '#\s*safety-allow:\s*\S')
            }
        }
    }

    $script:files = @(Get-ChildItem -LiteralPath (Join-Path $script:mod 'Private') -Filter '*.ps1') +
                    @(Get-ChildItem -LiteralPath (Join-Path $script:mod 'Public')  -Filter '*.ps1') +
                    @(Get-Item -LiteralPath (Join-Path $script:mod 'pn-pipeline.ps1'), (Join-Path $script:mod 'pn-control.ps1'))
}

Describe 'Delete sites' {
    It 'finds no delete or move outside Remove-PnAlbumFiles without a safety-allow reason' {
        $bad = @(foreach ($f in $script:files) {
            Get-PnDeleteSite -File $f.FullName | Where-Object { -not $_.Allowed -and $_.Function -ne 'Remove-PnAlbumFiles' }
        })
        (@($bad | ForEach-Object { "$($_.File):$($_.Line) [$($_.Function)] $($_.Text)" }) -join "`n") | Should -BeNullOrEmpty
    }

    It 'sees every kind of call it guards against' {
        $p = Join-Path $TestDrive 'probe.ps1'
        @'
function Probe {
    Remove-Item -LiteralPath 'a' -Recurse
    Get-ChildItem x | Remove-Item -Force
    Move-Item -LiteralPath 'a' -Destination 'b'
    [System.IO.Directory]::Delete('a', $true)
    [IO.File]::Delete('a')
    Remove-Item -LiteralPath 'b'   # safety-allow: probe
}
'@ | Set-Content -LiteralPath $p
        $s = @(Get-PnDeleteSite -File $p)
        $s.Count | Should -Be 6
        @($s | Where-Object Allowed).Count | Should -Be 1
    }

    It 'keeps Remove-PnAlbumFiles in AlbumDelete.ps1 and nowhere else' {
        $defs = @(foreach ($f in $script:files) {
            if (Select-String -LiteralPath $f.FullName -Pattern '^\s*function\s+Remove-PnAlbumFiles\b' -Quiet) { $f.Name }
        })
        $defs | Should -Be @('AlbumDelete.ps1')
    }
}

Describe 'Remove-PnOrphanedOutput' {
    It 'reports orphaned-output folders and deletes none' {
        $root = Join-Path $TestDrive 'orph'
        $cfg = @{ Root = $root; FailedDir = (Join-Path $root 'failed'); LogDir = (Join-Path $root 'logs'); StateDir = (Join-Path $root 'state') }
        $d = Join-Path $cfg.FailedDir 'orphaned-output-20261014-120000\Artist\Album'
        New-Item -ItemType Directory -Path $d -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $d '01_pn.mp3') -Value 'x'
        Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } { param($c) Remove-PnOrphanedOutput -Config $c -BatchId 'B1' }
        $r.Removed | Should -Be 0
        $r.Found   | Should -Be 1
        Test-Path -LiteralPath (Join-Path $d '01_pn.mp3') | Should -BeTrue
        (Get-Content -Raw (Get-ChildItem $cfg.LogDir -Filter 'pipeline-*.log').FullName) | Should -Match "orphaned-output-20261014-120000.*'Artist\\Album'"
    }
}
