<#
    A source that FAULTED is not a source that is DOWN.

    Every per-source exception used to land in SkippedSources, so a defect in the
    pipeline presented as an unreachable stack -- a diagnosis that never
    resolves, because the operator's response is to go and look at a host with
    nothing wrong with it.

    The fleet carries on either way: one bad source must never stop the others
    gathering (design 10.3). What differs is which list it lands in, the log
    level, and whether an alert is pushed.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    function New-FaultCfg {
        param([string]$Root)
        $cfg = @{
            Root = $Root; BatchesDir = (Join-Path $Root 'b'); FailedDir = (Join-Path $Root 'f')
            StateDir = (Join-Path $Root 's'); LogDir = (Join-Path $Root 'l')
            PnInputDir = (Join-Path $Root 'i'); PnOutputDir = (Join-Path $Root 'o')
            BatchTargetTracks = 500; BatchMaxGB = 60; MaxTransientAttempts = 3
            DiskMarginGB = 0; NtfyUrl = 'http://127.0.0.1:9/x'
        }
        foreach ($k in @('BatchesDir','FailedDir','StateDir','LogDir','PnInputDir','PnOutputDir')) {
            New-Item -ItemType Directory -Path $cfg[$k] -Force | Out-Null
        }
        return $cfg
    }
}

Describe 'Test-PnFaultException' {

    It 'calls a NullReferenceException from a ScriptMethod a fault' {
        # MEASURED in Windows PowerShell 5.1: an exception thrown inside a
        # ScriptMethod arrives wrapped TWICE --
        #   MethodInvocationException -> RuntimeException -> NullReferenceException
        # -- so an unwrap that stops at the first non-MethodInvocationException
        # link sees RuntimeException and calls it unreachable. That is exactly
        # what the first version of the classifier did.
        $verdict = InModuleScope PnPipeline {
            $o = [PSCustomObject]@{}
            $o | Add-Member ScriptMethod Boom {
                throw (New-Object System.NullReferenceException 'boom') }
            try { $o.Boom() } catch { return (Test-PnFaultException -Exception $_.Exception) }
        }
        $verdict | Should -BeTrue
    }

    It 'calls a plain string throw NOT a fault' {
        # `throw 'connection refused'` bottoms out at RuntimeException, and this
        # module reports a bad source root exactly that way. Misclassifying it
        # would send an operator hunting a bug that is not there, which is the
        # more expensive of the two mistakes.
        $verdict = InModuleScope PnPipeline {
            $o = [PSCustomObject]@{}
            $o | Add-Member ScriptMethod Boom { throw 'connection refused' }
            try { $o.Boom() } catch { return (Test-PnFaultException -Exception $_.Exception) }
        }
        $verdict | Should -BeFalse
    }

    It 'calls our own missing-source-root throw NOT a fault' {
        # The Local seam's real message. A mistyped or unmounted root is a
        # SOURCE problem, and the whole point of that throw is that Assemble
        # reports it as a skipped source rather than an empty one.
        $verdict = InModuleScope PnPipeline {
            $o = [PSCustomObject]@{}
            $o | Add-Member ScriptMethod Boom { throw "Source root 'C:\nope' does not exist." }
            try { $o.Boom() } catch { return (Test-PnFaultException -Exception $_.Exception) }
        }
        $verdict | Should -BeFalse
    }

    It 'tolerates a null exception' {
        (InModuleScope PnPipeline { Test-PnFaultException -Exception $null }) | Should -BeFalse
    }
}

Describe 'Assemble reports a fault differently from a dead host' {

    It 'logs the fault at ERROR, and alerts ONCE rather than on every poll' {
        # The line every tick -- a fault that is not said is the failure this
        # exists to prevent -- but the ALERT reaches ntfy, and a defect persists
        # until someone fixes it. One push per poll trains the operator to mute
        # the channel, which costs every future alert too.
        $root = Join-Path $TestDrive ('fa' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $cfg = New-FaultCfg -Root $root

        InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $script:PnLastFaulted = ''
            $t = [PSCustomObject]@{}
            $t | Add-Member ScriptMethod BeginSourceScan { }
            $t | Add-Member ScriptMethod EndSourceScan   { }
            $t | Add-Member ScriptMethod ListUnitNames {
                throw (New-Object System.NullReferenceException 'boom') }
            $t | Add-Member ScriptMethod ListUnitAlbums { param($n) @() }
            1..3 | ForEach-Object {
                [void](Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date))
            }
        }

        $log = @(Get-Content -LiteralPath (Join-Path $cfg.LogDir "pipeline-$(Get-Date -f yyyy-MM-dd).log"))
        # Said every tick...
        @($log | Where-Object { $_ -match 'FAULTED rather than being unreachable' }).Count |
            Should -Be 3
        # ...alerted once. Alerts go to the QUEUE FILE, not the log --
        # Add-PnPendingAlert appends there and Send-PnCoalescedAlerts drains it.
        $queue = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c) Get-PnAlertQueuePath -Config $c
        }
        $alerts = @()
        if (Test-Path -LiteralPath $queue) {
            $alerts = @(Get-Content -LiteralPath $queue |
                        Where-Object { $_ -match 'This is a pipeline defect' })
        }
        $alerts.Count | Should -Be 1
    }

    It 'an all-faulted fleet is transient, not idle' {
        # Both causes of an empty batch look the same from Assemble. Leaving
        # faults out of that decision would let a defect hitting every source
        # read as an idle pipeline -- the same silence the skipped case fixed.
        $root = Join-Path $TestDrive ('fb' + [guid]::NewGuid().ToString('n').Substring(0, 8))
        $cfg = New-FaultCfg -Root $root

        $r = InModuleScope PnPipeline -Parameters @{ c = $cfg } {
            param($c)
            Mock Invoke-RestMethod { }
            $script:PnLastFaulted = ''
            $t = [PSCustomObject]@{}
            $t | Add-Member ScriptMethod BeginSourceScan { }
            $t | Add-Member ScriptMethod EndSourceScan   { }
            $t | Add-Member ScriptMethod ListUnitNames {
                throw (New-Object System.NullReferenceException 'boom') }
            $t | Add-Member ScriptMethod ListUnitAlbums { param($n) @() }
            Invoke-PnAssemblePhase -Config $c -Transfer $t -Now (Get-Date)
        }
        $r.Outcome | Should -Be 'transient'
    }
}
