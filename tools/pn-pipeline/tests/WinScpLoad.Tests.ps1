BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
    $script:modulePath = (Resolve-Path "$PSScriptRoot\..\PnPipeline.psd1").Path
}

# Discovery-time: the real reproduction needs WinSCP present. The structural test below
# does not, so the suite keeps its "no network, no extra software" property either way.
$winScpDll = @(
    'C:\Program Files (x86)\WinSCP\WinSCPnet.dll',
    'C:\Program Files\WinSCP\WinSCPnet.dll',
    (Join-Path $env:LOCALAPPDATA 'Programs\WinSCP\WinSCPnet.dll')
) | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1

Describe 'WinSCP assembly loading' {

    It 'opens a session from a process that has never loaded the assembly' -Skip:(-not $winScpDll) {
        # The bug this pins: OpenSession instantiated WinSCP.Session BEFORE anything had
        # run Add-Type, so it only worked in a session that had already called
        # scan-hostkey. A scheduled-task 'run' starts in a fresh process and would fail
        # on its very first tick with "Cannot find type [WinSCP.Session]".
        #
        # A child process is the only honest way to assert this: once any test in this
        # run loads the assembly, it stays loaded for the whole process.
        $child = Join-Path $TestDrive 'openssession.ps1'
        $body = @'
Import-Module '__MODULE__' -Force
& (Get-Module PnPipeline) {
    $cfg = @{
        SshHost = '127.0.0.1'; SshPort = 1; SshUser = 'x'; SshPassword = 'y'
        SshProtocol = 'Sftp'; SshTimeoutSeconds = 5
        AcceptAnySshHostKey = $true
        CompletedPath = '/completed'; MusicDownloadPath = '/music_download'
    }
    $t = New-PnWinScpTransfer -Config $cfg
    try { $s = $t.OpenSession(); $s.Dispose(); 'OPENED' }
    catch { $_.Exception.Message }
}
'@.Replace('__MODULE__', $script:modulePath)
        Set-Content -LiteralPath $child -Value $body -Encoding UTF8

        $out = (& powershell.exe -NoProfile -File $child 2>&1) -join ' '

        $out          | Should -Not -BeNullOrEmpty
        $out          | Should -Not -Match 'Cannot find type'
    }

    It 'requests the assembly before OpenSession touches a WinSCP type' {
        # Runs everywhere, including machines with no WinSCP: proves the ordering rather
        # than the outcome. The reproduction above proves the outcome.
        $r = InModuleScope PnPipeline {
            Mock Import-PnWinScpAssembly { $script:pnLoadAsked = $true }
            $script:pnLoadAsked = $false
            $t = New-PnWinScpTransfer -Config @{
                SshHost = 'h'; SshUser = 'u'; SshPassword = 'p'
                AcceptAnySshHostKey = $true
                CompletedPath = '/c'; MusicDownloadPath = '/m'
            }
            try { $t.OpenSession() } catch { }
            return $script:pnLoadAsked
        }
        $r | Should -BeTrue
    }
}
