<#
    Phase C: the module's model of the watcher PROCESS.

    Until 2026-09-22 the module modelled pipeline state and pn-control.ps1 modelled the
    process, in local functions of its own. Every operator verdict needs both, so the
    verdicts could only live in the CLI -- which is why ~9 of ~12 status outcomes are
    untested and the 3 that are tested cost ~2.2s each in a child powershell.exe instead
    of ~0.12s in-process (§4d).

    These tests exist BECAUSE of the injectable seams. A process model that can only be
    exercised by starting a real watcher has no tests, which is where the CLI copies
    already were: the command-line SHAPE rule below was learned from a measured defect and
    was, until now, asserted by nothing.
#>

BeforeAll {
    Import-Module "$PSScriptRoot\..\PnPipeline.psd1" -Force

    # A process table. Only ProcessId and CommandLine matter to the matcher.
    function New-PnFakeProcList {
        param([object[]]$Procs = @())
        $items = @($Procs)
        return { $items }.GetNewClosure()
    }
    function New-PnProc {
        param([int]$Id, [string]$Cmd)
        [PSCustomObject]@{ ProcessId = $Id; CommandLine = $Cmd }
    }

    $script:realCmd = 'C:\WINDOWS\system32\powershell.exe -NoProfile -File "C:\pn\pn-pipeline.ps1" run'
}

Describe 'Get-PnWatcherProcess matches the command-line SHAPE' {
    It 'finds a watcher started the documented way' {
        $r = InModuleScope PnPipeline -Parameters @{ l = (New-PnFakeProcList -Procs @((New-PnProc -Id 4242 -Cmd $script:realCmd))) } {
            param($l)
            @(Get-PnWatcherProcess -SelfPid 999 -ListProcesses $l)
        }
        $r.Count | Should -Be 1
        $r[0].ProcessId | Should -Be 4242
    }

    It 'EXCLUDES the calling process, which is how the CLI found itself' {
        # MEASURED defect: .\pn-control.ps1 runs inside the operator's shell, whose own
        # command line mentions the script, so a watcher was reported that did not exist.
        $r = InModuleScope PnPipeline -Parameters @{ l = (New-PnFakeProcList -Procs @((New-PnProc -Id 4242 -Cmd $script:realCmd))) } {
            param($l)
            @(Get-PnWatcherProcess -SelfPid 4242 -ListProcesses $l)
        }
        $r.Count | Should -Be 0
    }

    It 'does NOT match a shell that merely mentions the script in a -Command block' {
        # The other half of the same defect: a loose '*pn-pipeline.ps1*' matched this.
        $cmd = 'powershell.exe -NoProfile -Command "& { Write-Host ''pn-pipeline.ps1 run'' }"'
        $r = InModuleScope PnPipeline -Parameters @{ l = (New-PnFakeProcList -Procs @((New-PnProc -Id 7 -Cmd $cmd))) } {
            param($l)
            @(Get-PnWatcherProcess -SelfPid 999 -ListProcesses $l)
        }
        $r.Count | Should -Be 0 -Because 'the -File <path> run adjacency is what identifies a watcher'
    }

    It 'does not match pn-pipeline.ps1 invoked with another verb' {
        $cmd = 'powershell.exe -NoProfile -File "C:\pn\pn-pipeline.ps1" status'
        $r = InModuleScope PnPipeline -Parameters @{ l = (New-PnFakeProcList -Procs @((New-PnProc -Id 8 -Cmd $cmd))) } {
            param($l)
            @(Get-PnWatcherProcess -SelfPid 999 -ListProcesses $l)
        }
        $r.Count | Should -Be 0
    }

    It 'finds TWO watchers when two are running, which is itself a fault worth seeing' {
        # Any loop-over-items function needs a test with two or more (§8).
        $procs = @(
            (New-PnProc -Id 11 -Cmd $script:realCmd),
            (New-PnProc -Id 22 -Cmd ($script:realCmd -replace 'C:\\pn', 'D:\pn'))
        )
        $r = InModuleScope PnPipeline -Parameters @{ l = (New-PnFakeProcList -Procs $procs) } {
            param($l)
            @(Get-PnWatcherProcess -SelfPid 999 -ListProcesses $l)
        }
        $r.Count | Should -Be 2
    }

    It 'returns something whose .Count is 1 for ONE watcher -- the array-unroll trap' {
        # MEASURED: `return $found` unrolls a one-element array to a bare CimInstance, and
        # .Count on a CimInstance is $null (the property adapter answers for unknown
        # names), not 1. So `(Get-PnWatcherProcess).Count -gt 0` was FALSE with exactly one
        # watcher running and `start` could never see it. Asserted WITHOUT @() around the
        # call, because @() would paper over precisely the bug.
        $c = InModuleScope PnPipeline -Parameters @{ l = (New-PnFakeProcList -Procs @((New-PnProc -Id 4242 -Cmd $script:realCmd))) } {
            param($l)
            (Get-PnWatcherProcess -SelfPid 999 -ListProcesses $l).Count
        }
        $c | Should -Be 1
    }

    It 'returns an empty array, not $null, when nothing is running' {
        $c = InModuleScope PnPipeline -Parameters @{ l = (New-PnFakeProcList -Procs @()) } {
            param($l)
            (Get-PnWatcherProcess -SelfPid 999 -ListProcesses $l).Count
        }
        $c | Should -Be 0
    }
}

Describe 'Get-PnWatcherTaskInfo' {
    It 'returns what the task store gave it' {
        $r = InModuleScope PnPipeline {
            Get-PnWatcherTaskInfo -TaskName 'PnPipeline' -GetTask {
                param($n) [PSCustomObject]@{ LastTaskResult = 267009; LastRunTime = [datetime]'2026-09-22T06:00:00Z' }
            }
        }
        $r.LastTaskResult | Should -Be 267009
    }

    It 'returns $null when the task is not registered' {
        $r = InModuleScope PnPipeline { Get-PnWatcherTaskInfo -TaskName 'Nope' -GetTask { param($n) $null } }
        $r | Should -BeNullOrEmpty
    }

    It 'passes the task NAME through to the seam' {
        $r = InModuleScope PnPipeline { Get-PnWatcherTaskInfo -TaskName 'OtherBox' -GetTask { param($n) $n } }
        $r | Should -Be 'OtherBox'
    }
}

Describe 'Get-PnProcessView composes both halves' {
    It 'reports a live watcher and a running task' {
        $v = InModuleScope PnPipeline -Parameters @{ l = (New-PnFakeProcList -Procs @((New-PnProc -Id 4242 -Cmd $script:realCmd))) } {
            param($l)
            Get-PnProcessView -TaskName 'PnPipeline' -SelfPid 999 -ListProcesses $l -GetTask {
                param($n) [PSCustomObject]@{ LastTaskResult = 267009; LastRunTime = [datetime]'2026-09-22T06:00:00Z' }
            }
        }
        $v.WatcherAlive   | Should -BeTrue
        $v.WatcherPid     | Should -Be 4242
        $v.WatcherCount   | Should -Be 1
        $v.TaskRegistered | Should -BeTrue
        # 267009 is SCHED_S_TASK_RUNNING and is NOT a failure.
        $v.TaskLastResult | Should -Be 267009
    }

    It 'reports the combination that used to be invisible: task registered, watcher DEAD' {
        # Enabled = True with a dead watcher looks exactly like a healthy idle pipeline.
        # This is the pair of facts no single view could state before Phase C.
        $v = InModuleScope PnPipeline -Parameters @{ l = (New-PnFakeProcList -Procs @()) } {
            param($l)
            Get-PnProcessView -SelfPid 999 -ListProcesses $l -GetTask {
                param($n) [PSCustomObject]@{ LastTaskResult = 0; LastRunTime = [datetime]'2026-09-22T06:00:00Z' }
            }
        }
        $v.WatcherAlive   | Should -BeFalse
        $v.WatcherPid     | Should -BeNullOrEmpty
        $v.TaskRegistered | Should -BeTrue
        # 0 is a CLEAN EXIT -- the watcher stopped on its own (mutex, preflight, or a spent
        # batch budget), which is not the same as "all is well".
        $v.TaskLastResult | Should -Be 0
    }

    It 'reports an unregistered task without inventing a result' {
        $v = InModuleScope PnPipeline -Parameters @{ l = (New-PnFakeProcList -Procs @()) } {
            param($l)
            Get-PnProcessView -SelfPid 999 -ListProcesses $l -GetTask { param($n) $null }
        }
        $v.TaskRegistered | Should -BeFalse
        $v.TaskLastResult | Should -BeNullOrEmpty -Because 'no task means no result, not result 0'
    }
}

Describe 'status reports the process only when asked' {
    BeforeEach {
        $script:root = Join-Path $TestDrive ('pc-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
        $script:cfgPath = Join-Path $script:root 'config.psd1'
        New-Item -ItemType Directory -Path $script:root -Force | Out-Null
        # PnExePath must EXIST: Get-PnConfig checks the path keys, and a missing exe is a
        # config error rather than a status one.
        $exe = Join-Path $script:root 'pn.exe'
        Set-Content -LiteralPath $exe -Value 'x'
        $r = $script:root
        @"
@{
    Root              = '$r'
    PnExePath         = '$exe'
    PnInputDir        = '$r\in'
    PnOutputDir       = '$r\out'
    NtfyUrl           = 'http://127.0.0.1:9/x'
    DownloadSession   = 'x'
    CompletedPath     = '/completed'
    MusicDownloadPath = '/music_download'
}
"@ | Set-Content -LiteralPath $script:cfgPath
    }

    It 'leaves every Watcher field $null by default -- "nobody looked", not "it is dead"' {
        # Collapsing these to $false would reinvent the blind spot Phase C closes, and
        # would also make ~95 test files depend on whether this box has a PnPipeline task
        # registered.
        $s = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath } {
            param($p); Invoke-PnCommand -Command 'status' -ConfigPath $p
        }
        $s.WatcherAlive   | Should -BeNullOrEmpty
        $s.TaskRegistered | Should -BeNullOrEmpty
        $s.WatcherAlive   | Should -Not -Be $false -Because '$null and $false are different answers here'
    }

    It 'fills them in through the seams when -IncludeProcess is given' {
        $s = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath; c = $script:realCmd } {
            param($p, $c)
            Invoke-PnCommand -Command 'status' -ConfigPath $p -IncludeProcess `
                -ListProcesses { @([PSCustomObject]@{ ProcessId = 4242; CommandLine = $c }) }.GetNewClosure() `
                -GetTask { param($n) [PSCustomObject]@{ LastTaskResult = 267009; LastRunTime = [datetime]'2026-09-22T06:00:00Z' } }
        }
        $s.WatcherAlive   | Should -BeTrue
        $s.WatcherPid     | Should -Be 4242
        $s.TaskLastResult | Should -Be 267009
    }

    It 'still returns the pipeline-state fields alongside them' {
        # The point of Phase C is that ONE object now carries both halves, so a verdict
        # function has somewhere to live (Phase D).
        $s = InModuleScope PnPipeline -Parameters @{ p = $script:cfgPath; c = $script:realCmd } {
            param($p, $c)
            Invoke-PnCommand -Command 'status' -ConfigPath $p -IncludeProcess `
                -ListProcesses { @() } -GetTask { param($n) $null }
        }
        $s.PSObject.Properties.Name | Should -Contain 'Enabled'
        $s.PSObject.Properties.Name | Should -Contain 'WatcherAlive'
        $s.WatcherAlive | Should -BeFalse -Because 'it was asked this time'
    }
}
