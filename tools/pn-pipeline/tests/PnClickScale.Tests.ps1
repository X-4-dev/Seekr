<#
    The click offsets are scaled by the MONITOR's DPI, not Platinum Notes' window DPI
    (2026-10-08, 2.52.1).

    At the 1024x768 console at 100%, GetDpiForWindow said 144 for Platinum Notes -- its
    session had signed in over RDP from a client at 150% -- while the buttons sat exactly
    at the offsets times 1.0. Scaling by the window's 1.5 missed both buttons, every time.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force
}

Describe 'Resolve-PnClickScale' {
    It 'takes the monitor over a window that disagrees with it (the 10-08 console)' {
        InModuleScope PnPipeline { Resolve-PnClickScale -MonitorDpi 96 -WindowDpi 144 } | Should -Be 1.0
    }
    It 'takes the monitor the other way round too' {
        InModuleScope PnPipeline { Resolve-PnClickScale -MonitorDpi 144 -WindowDpi 96 } | Should -Be 1.5
    }
    It 'gives the old answer when monitor and window agree' {
        InModuleScope PnPipeline { Resolve-PnClickScale -MonitorDpi 144 -WindowDpi 144 } | Should -Be 1.5
    }
    It 'falls back to the window when the monitor cannot be read' {
        InModuleScope PnPipeline { Resolve-PnClickScale -MonitorDpi 0 -WindowDpi 120 } | Should -Be 1.25
    }
    It 'is 1.0 when neither can be read' {
        InModuleScope PnPipeline { Resolve-PnClickScale -MonitorDpi 0 -WindowDpi 0 } | Should -Be 1.0
    }
}

Describe 'Get-PnWindowGeometry against a real window' {
    # Interop only: the signature of GetDpiForMonitor, and that Scale is the monitor's.
    # Needs a window; a host without one (a service, CI with no console) skips.
    BeforeAll {
        $script:hwnd = (Get-Process -Id $PID).MainWindowHandle
        if ($script:hwnd -eq [IntPtr]::Zero) {
            $p = Get-Process | Where-Object { $_.MainWindowHandle -ne [IntPtr]::Zero } | Select-Object -First 1
            if ($p) { $script:hwnd = $p.MainWindowHandle }
        }
    }

    It 'reads a monitor DPI and scales by it' {
        if ($script:hwnd -eq [IntPtr]::Zero) { Set-ItResult -Skipped -Because 'no window on this host'; return }
        $g = InModuleScope PnPipeline -Parameters @{ H = $script:hwnd } {
            param($H)
            [void](Assert-PnDpiAware)
            Get-PnWindowGeometry -Handle $H
        }
        $g.MonitorDpi | Should -BeGreaterThan 0
        $g.WindowDpi  | Should -BeGreaterThan 0
        $g.Scale      | Should -Be ($g.MonitorDpi / 96.0)
    }
}
