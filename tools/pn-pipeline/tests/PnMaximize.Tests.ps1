<#
    Platinum Notes is MAXIMISED before every click (2026-09-30).

    The click points are fixed DIP offsets from the window's edges, measured with PN
    maximised at the console's resolution -- and PN scales its whole layout with its WINDOW
    SIZE, so an un-maximised window moves the buttons out from under them. Since the queue
    reset restarts PN before each processing run, PN came back un-maximised every time.

    Maximised at CLICK time, not only at launch: a window an operator restored by hand, or a
    PN that restarted itself, is corrected just the same.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Assert-PnWindowMaximized' {
    It 'does nothing to a window that is already maximised' {
        $r = InModuleScope PnPipeline {
            $script:maxCalls = 0
            Assert-PnWindowMaximized -IsZoomed { $true } -Maximize { $script:maxCalls++ } -GetRect { '0,0,10,10' } -Sleep { }
        }
        $r.Maximized | Should -BeTrue
        $r.Changed | Should -BeFalse
        InModuleScope PnPipeline { $script:maxCalls } | Should -Be 0
    }

    It 'maximises once, then waits until the window is maximised AND its size has settled' {
        # A maximise is animated and PN re-lays itself out: reading the rect the instant
        # IsZoomed flips would compute the click from a window still growing.
        $r = InModuleScope PnPipeline {
            $script:maxCalls = 0; $script:reads = 0
            # $script: state, NOT GetNewClosure: a closure counts in a scope of its own.
            $script:rects = @('0,0,800,600', '0,0,900,700', '0,0,1024,768', '0,0,1024,768')
            Assert-PnWindowMaximized `
                -IsZoomed { $script:maxCalls -gt 0 } `
                -Maximize { $script:maxCalls++ } `
                -GetRect  { $i = [math]::Min($script:reads, 3); $script:reads++; $script:rects[$i] } `
                -Sleep    { }
        }
        $r.Maximized | Should -BeTrue
        $r.Changed | Should -BeTrue
        InModuleScope PnPipeline { $script:maxCalls } | Should -Be 1
        InModuleScope PnPipeline { $script:reads } | Should -BeGreaterOrEqual 4 -Because 'it read until two consecutive rects matched'
    }

    It 'gives up after its timeout and says the window is NOT maximised' {
        $r = InModuleScope PnPipeline {
            Assert-PnWindowMaximized -IsZoomed { $false } -Maximize { } -GetRect { '0,0,10,10' } -Sleep { } -TimeoutMs 1000 -StepMs 200
        }
        $r.Maximized | Should -BeFalse
        $r.Changed | Should -BeTrue
    }

    It 'maximises again once if the first request did not take' {
        # ShowWindowAsync POSTS the request; a PN that is still starting up can drop it.
        $r = InModuleScope PnPipeline {
            $script:maxCalls = 0
            Assert-PnWindowMaximized -IsZoomed { $script:maxCalls -ge 2 } -Maximize { $script:maxCalls++ } `
                -GetRect { '0,0,10,10' } -Sleep { } -TimeoutMs 2000 -StepMs 200
        }
        $r.Maximized | Should -BeTrue
        InModuleScope PnPipeline { $script:maxCalls } | Should -Be 2
    }
}

Describe 'The clicks read the window only after it is maximised' {
    BeforeEach {
        InModuleScope PnPipeline {
            $script:order = New-Object System.Collections.ArrayList
            Mock Assert-PnDpiAware { 2 }
            Mock Get-PnMainWindow { [PSCustomObject]@{ Process = [PSCustomObject]@{ Id = 1 }; Handle = [IntPtr]42 } }
            Mock Set-PnForeground { [void]$script:order.Add('foreground'); $true }
            Mock Set-PnMaximized { [void]$script:order.Add('maximize'); [PSCustomObject]@{ Maximized = $true; Changed = $true; WaitedMs = 0 } }
            # Throws to stop before any real click is sent: the test is about ORDER.
            Mock Get-PnWindowGeometry { [void]$script:order.Add('geometry'); throw 'stop before clicking' }
        }
    }

    It 'START: foreground, then maximise, then geometry' {
        $order = InModuleScope PnPipeline {
            try { Invoke-PnStartButton } catch { }
            @($script:order)
        }
        $order | Should -Be @('foreground', 'maximize', 'geometry')
    }

    It 'ADD FOLDER: foreground, then maximise, then geometry' {
        $order = InModuleScope PnPipeline {
            try { Invoke-PnAddFolder -Path $TestDrive } catch { }
            @($script:order)
        }
        $order | Should -Be @('foreground', 'maximize', 'geometry')
    }

    It 'logs a window that would not maximise, and clicks anyway' {
        # Clicking anyway matches the foreground check: a missed click is still caught by
        # the dialog/output checks after it, and refusing would stop a click that might land.
        $logged = InModuleScope PnPipeline {
            Mock Set-PnMaximized { [PSCustomObject]@{ Maximized = $false; Changed = $true; WaitedMs = 5000 } }
            Mock Write-PnLog { }
            Mock Write-PnLog { $script:warned = $Message } -ParameterFilter { $Level -eq 'WARN' }
            $script:warned = ''
            try { Invoke-PnStartButton -Config @{ LogDir = $TestDrive } } catch { }
            [PSCustomObject]@{ Warned = $script:warned; Order = @($script:order) }
        }
        $logged.Warned | Should -Match 'could not maximise Platinum Notes'
        $logged.Order | Should -Contain 'geometry' -Because 'it still clicks'
    }
}

Describe 'Platinum Notes is launched maximised' {
    It 'asks Windows for a maximised first window' {
        InModuleScope PnPipeline {
            $exe = Join-Path $TestDrive 'Platinum Notes.exe'
            Set-Content -LiteralPath $exe -Value 'x'
            Mock Start-Process { throw 'stop after launch' }
            try { Invoke-PnApplicationLaunch -Config @{ PnExePath = $exe } } catch { }
            Should -Invoke Start-Process -Times 1 -Exactly -ParameterFilter { $WindowStyle -eq 'Maximized' }
        }
    }
}
