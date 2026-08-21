BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    # Must live in BeforeAll: Pester 5 runs It blocks in their own scope, so a function
    # declared at file scope is not visible inside them.
    function New-SettingsXml {
        param([string]$Path, [hashtable]$Settings)
        $sb = New-Object System.Text.StringBuilder
        [void]$sb.AppendLine('<?xml version="1.0" encoding="utf-8"?>')
        [void]$sb.AppendLine('<configuration><userSettings><Platinum_Notes.Properties.Settings>')
        foreach ($k in $Settings.Keys) {
            [void]$sb.AppendLine("<setting name=""$k"" serializeAs=""String""><value>$($Settings[$k])</value></setting>")
        }
        [void]$sb.AppendLine('</Platinum_Notes.Properties.Settings></userSettings></configuration>')
        Set-Content -LiteralPath $Path -Value $sb.ToString() -Encoding UTF8
    }
}

Describe 'Read-PnSettingsFile' {
    It 'reads the value element rather than the value attribute' {
        $p = Join-Path $TestDrive 'a.config'
        New-SettingsXml -Path $p -Settings @{ OutputFolder = 'D:\processed'; OutputFormat = 'MP3' }
        $r = InModuleScope PnPipeline -Parameters @{ f = $p } { param($f); Read-PnSettingsFile -Path $f }
        $r['OutputFolder'] | Should -Be 'D:\processed'
        $r['OutputFormat'] | Should -Be 'MP3'
    }

    It 'returns an empty table for a missing file rather than throwing' {
        $r = InModuleScope PnPipeline -Parameters @{ f = (Join-Path $TestDrive 'nope.config') } {
            param($f); Read-PnSettingsFile -Path $f
        }
        $r.Count | Should -Be 0
    }

    It 'returns an empty table for unparseable XML' {
        $p = Join-Path $TestDrive 'bad.config'
        'not xml at all <<<' | Set-Content -LiteralPath $p
        $r = InModuleScope PnPipeline -Parameters @{ f = $p } { param($f); Read-PnSettingsFile -Path $f }
        $r.Count | Should -Be 0
    }
}

Describe 'Get-PnApplicationSetting' {
    It 'overlays the user config on top of the exe defaults' {
        $exe  = Join-Path $TestDrive 'exe.config'
        $user = Join-Path $TestDrive 'user.config'
        New-SettingsXml -Path $exe  -Settings @{ OutputFolder = ''; MirrorInputFolderStructure = 'True'; OutputFormat = 'MP3' }
        New-SettingsXml -Path $user -Settings @{ OutputFolder = 'D:\processed' }

        $r = InModuleScope PnPipeline -Parameters @{ e = $exe; u = $user } {
            param($e, $u)
            Get-PnApplicationSetting -Config @{ PnExePath = 'x' } -ExeConfigPath $e -UserConfigPath $u
        }
        $r['OutputFolder']               | Should -Be 'D:\processed'   # from user.config
        $r['MirrorInputFolderStructure'] | Should -Be 'True'           # from exe defaults
    }

    It 'keeps the exe default when the user config holds an empty value' {
        # An empty user.config entry means "unset", not "set to empty" -- treating it
        # as an override would wrongly report the output folder as missing.
        $exe  = Join-Path $TestDrive 'exe2.config'
        $user = Join-Path $TestDrive 'user2.config'
        New-SettingsXml -Path $exe  -Settings @{ MirrorInputFolderStructure = 'True' }
        New-SettingsXml -Path $user -Settings @{ MirrorInputFolderStructure = '' }

        $r = InModuleScope PnPipeline -Parameters @{ e = $exe; u = $user } {
            param($e, $u)
            Get-PnApplicationSetting -Config @{ PnExePath = 'x' } -ExeConfigPath $e -UserConfigPath $u
        }
        $r['MirrorInputFolderStructure'] | Should -Be 'True'
    }
}

Describe 'Test-PnApplicationConfig' {
    It 'passes when Platinum Notes agrees with the pipeline config' {
        $r = InModuleScope PnPipeline {
            Test-PnApplicationConfig -Config @{ PnOutputDir = 'D:\processed' } -Settings @{
                OutputFolder               = 'D:\processed'
                MirrorInputFolderStructure = 'True'
                SameFolder                 = 'False'
            }
        }
        $r.Ok      | Should -BeTrue
        $r.Checked | Should -BeTrue
    }

    It 'tolerates a trailing backslash difference' {
        $r = InModuleScope PnPipeline {
            Test-PnApplicationConfig -Config @{ PnOutputDir = 'D:\processed' } -Settings @{
                OutputFolder               = 'D:\processed\'
                MirrorInputFolderStructure = 'True'
            }
        }
        $r.Ok | Should -BeTrue
    }

    It 'fails when the output folder does not match, naming both paths' {
        $r = InModuleScope PnPipeline {
            Test-PnApplicationConfig -Config @{ PnOutputDir = 'D:\processed' } -Settings @{
                OutputFolder               = 'C:\somewhere-else'
                MirrorInputFolderStructure = 'True'
            }
        }
        $r.Ok | Should -BeFalse
        ($r.Issues -join ' ') | Should -Match 'somewhere-else'
        ($r.Issues -join ' ') | Should -Match 'D:\\processed'
    }

    It 'fails when mirroring is off' {
        # This is the setting that silently flattens the output tree.
        $r = InModuleScope PnPipeline {
            Test-PnApplicationConfig -Config @{ PnOutputDir = 'D:\processed' } -Settings @{
                OutputFolder               = 'D:\processed'
                MirrorInputFolderStructure = 'False'
            }
        }
        $r.Ok | Should -BeFalse
        ($r.Issues -join ' ') | Should -Match 'MirrorInputFolderStructure'
    }

    It 'fails when SameFolder would divert the output' {
        $r = InModuleScope PnPipeline {
            Test-PnApplicationConfig -Config @{ PnOutputDir = 'D:\processed' } -Settings @{
                OutputFolder               = 'D:\processed'
                MirrorInputFolderStructure = 'True'
                SameFolder                 = 'True'
            }
        }
        $r.Ok | Should -BeFalse
        ($r.Issues -join ' ') | Should -Match 'SameFolder'
    }

    It 'degrades to unchecked rather than failing when the settings cannot be read' {
        $r = InModuleScope PnPipeline {
            Test-PnApplicationConfig -Config @{ PnOutputDir = 'D:\processed' } -Settings @{}
        }
        $r.Ok      | Should -BeTrue
        $r.Checked | Should -BeFalse
    }
}

Describe 'Resolve-PnWinScpDll' {
    It 'uses the configured path when it exists' {
        $dll = Join-Path $TestDrive 'WinSCPnet.dll'
        'x' | Set-Content -LiteralPath $dll
        $r = InModuleScope PnPipeline -Parameters @{ d = $dll } {
            param($d); Resolve-PnWinScpDll -Config @{ WinScpDllPath = $d }
        }
        $r | Should -Be $dll
    }

    It 'throws naming the configured path when it is wrong' {
        InModuleScope PnPipeline -Parameters @{ d = (Join-Path $TestDrive 'gone.dll') } {
            param($d)
            { Resolve-PnWinScpDll -Config @{ WinScpDllPath = $d } } | Should -Throw '*gone.dll*'
        }
    }
}
