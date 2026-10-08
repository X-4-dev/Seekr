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

Describe 'Assert-PnWindowMaximized: zoomed is not the same as filling the screen' {
    # 2026-10-07: PN reported IsZoomed with a settled rect smaller than the screen, and the
    # operator had to maximise it twice by hand. Every ADD FOLDER click missed for three days.

    It 'restores and maximises again when a zoomed window settles short of the work area' {
        $r = InModuleScope PnPipeline {
            $script:maxCalls = 0; $script:restores = 0
            Assert-PnWindowMaximized `
                -IsZoomed { $script:maxCalls -gt 0 } `
                -Maximize { $script:maxCalls++ } `
                -Restore  { $script:restores++ } `
                -GetRect  { if ($script:maxCalls -ge 2) { '-8,-8,1032,744' } else { '-8,-8,700,500' } } `
                -GetArea  { '0,0,1024,738' } `
                -Sleep    { }
        }
        $r.Maximized | Should -BeTrue
        $r.Cycles | Should -Be 2
        InModuleScope PnPipeline { $script:restores } | Should -Be 1
    }

    It 'does not trust an ALREADY-zoomed window that is short: restores it first' {
        # The old early return accepted IsZoomed and never looked at the size.
        $r = InModuleScope PnPipeline {
            $script:maxCalls = 0; $script:order = New-Object System.Collections.ArrayList
            Assert-PnWindowMaximized `
                -IsZoomed { $true } `
                -Maximize { $script:maxCalls++; [void]$script:order.Add('max') } `
                -Restore  { [void]$script:order.Add('restore') } `
                -GetRect  { if ($script:maxCalls -ge 1) { '-8,-8,1032,744' } else { '0,0,640,480' } } `
                -GetArea  { '0,0,1024,738' } `
                -Sleep    { }
        }
        $r.Maximized | Should -BeTrue
        $r.Changed | Should -BeTrue
        InModuleScope PnPipeline { @($script:order)[0..1] } | Should -Be @('restore', 'max')
    }

    It 'gives up after MaxCycles and reports NOT maximised, with the rect and area' {
        $r = InModuleScope PnPipeline {
            $script:maxCalls = 0
            Assert-PnWindowMaximized -IsZoomed { $script:maxCalls -gt 0 } -Maximize { $script:maxCalls++ } `
                -GetRect { '0,0,700,500' } -GetArea { '0,0,1024,738' } -Sleep { } -MaxCycles 3
        }
        $r.Maximized | Should -BeFalse
        $r.Cycles | Should -Be 3
        $r.Rect | Should -Be '0,0,700,500'
        $r.Area | Should -Be '0,0,1024,738'
        InModuleScope PnPipeline { $script:maxCalls } | Should -Be 3
    }

    It 'leaves a zoomed window that fills the screen alone' {
        $r = InModuleScope PnPipeline {
            $script:calls = 0
            Assert-PnWindowMaximized -IsZoomed { $true } -Maximize { $script:calls++ } -Restore { $script:calls++ } `
                -GetRect { '-8,-8,1032,744' } -GetArea { '0,0,1024,738' } -Sleep { }
        }
        $r.Maximized | Should -BeTrue
        $r.Changed | Should -BeFalse
        InModuleScope PnPipeline { $script:calls } | Should -Be 0
    }
}

Describe 'Test-PnRectFillsArea' {
    It 'accepts a frame overhang on every side'      { InModuleScope PnPipeline { Test-PnRectFillsArea -Rect '-8,-8,1032,744' -Area '0,0,1024,738' } | Should -BeTrue }
    It 'accepts a window exactly on the work area'   { InModuleScope PnPipeline { Test-PnRectFillsArea -Rect '0,0,1024,738' -Area '0,0,1024,738' } | Should -BeTrue }
    It 'rejects a window short on the right'         { InModuleScope PnPipeline { Test-PnRectFillsArea -Rect '-8,-8,900,744' -Area '0,0,1024,738' } | Should -BeFalse }
    It 'rejects a window short at the bottom'        { InModuleScope PnPipeline { Test-PnRectFillsArea -Rect '-8,-8,1032,600' -Area '0,0,1024,738' } | Should -BeFalse }
    It 'rejects a window inset from the top left'    { InModuleScope PnPipeline { Test-PnRectFillsArea -Rect '100,80,1032,744' -Area '0,0,1024,738' } | Should -BeFalse }
    It 'works on a second monitor to the right'      { InModuleScope PnPipeline { Test-PnRectFillsArea -Rect '1912,-8,3848,1048' -Area '1920,0,3840,1040' } | Should -BeTrue }
    It 'passes when the work area is unknown'        { InModuleScope PnPipeline { Test-PnRectFillsArea -Rect '0,0,10,10' -Area '' } | Should -BeTrue }
    It 'fails an unreadable rect against a known area' { InModuleScope PnPipeline { Test-PnRectFillsArea -Rect '' -Area '0,0,1024,738' } | Should -BeFalse }
}

Describe 'The maximise log line says where the window actually was' {
    It 'WARN names the window rect, the work area and the cycles' {
        $msg = InModuleScope PnPipeline {
            Mock Set-PnMaximized { [PSCustomObject]@{ Maximized = $false; Changed = $true; WaitedMs = 1200; Cycles = 3; Rect = '0,0,700,500'; Area = '0,0,1024,738' } }
            Mock Write-PnLog { $script:logged = $Message }
            $script:logged = ''
            Invoke-PnEnsureMaximized -Handle ([IntPtr]42) -Config @{ LogDir = $TestDrive } -Button 'ADD FOLDER'
            $script:logged
        }
        $msg | Should -Match 'fill the screen'
        $msg | Should -Match 'window 0,0,700,500, screen work area 0,0,1024,738'
        $msg | Should -Match '3 maximise cycles'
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
