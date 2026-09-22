<#
    THE MODULE'S MODEL OF THE WATCHER PROCESS -- Phase C of the 2026-09-21 review.

    Before this, the module modelled PIPELINE STATE and pn-control.ps1 modelled THE
    PROCESS, in local functions of its own. Every operator verdict needs both, so the
    verdicts could only live in the CLI -- which is why `Get-PnStatusVerdict` had nowhere
    to go, why ~9 of its ~12 outcomes are untested, and why the 3 that are tested cost
    ~2.2s each in a child `powershell.exe` instead of ~0.12s in-process.

    The blind spot this closes, in the review's own words:

        Enabled = True with a dead watcher looks exactly like a healthy idle pipeline.

    EVERY OUTSIDE CALL IS AN INJECTABLE SEAM, the way Wait-PnOutput takes $ListFiles and
    $GetNow. A process model that can only be exercised by starting a real watcher is a
    process model with no tests, which is the position the CLI was already in.

    NOT THE SAME THING AS Test-PnPidIsPipeline (Private/Heartbeat.ps1), and do not merge
    them. That one asks "is THIS KNOWN PID still a pipeline process?", given a pid out of a
    heartbeat file, and matches deliberately LOOSER -- `pn-pipeline\.ps1|Start-PnPipeline`,
    including the manual Start-PnPipeline mode this file deliberately excludes. Loose is
    safe when the pid is already known and the question is identity; it is exactly what
    made DISCOVERY report watchers that did not exist. Two questions, two matchers.
#>

# The watcher is `powershell.exe ... -File "...\pn-pipeline.ps1" run`, so match that
# SHAPE, not the bare string.
#
# MEASURED (pn-control.ps1, where this rule was learned): a loose `-like
# '*pn-pipeline.ps1*'` also matches any shell whose own command line merely MENTIONS the
# script -- including the one running the CLI itself, which reported a watcher that did
# not exist. Hence both guards: the calling process is excluded by pid, and `-File <path>
# run` must be adjacent so a -Command block quoting the name does not match.
#
# A watcher started by calling Start-PnPipeline directly will NOT match. That is a
# deliberate manual mode, not something this model claims to see.
$script:PnWatcherCommandShape = '-File\s+"?[^"]*pn-pipeline\.ps1"?\s+run(\s|$)'

function Get-PnWatcherCommandShape {
    <# The regex, exposed so a test asserts the SHAPE rule rather than restating it. #>
    [CmdletBinding()]
    param()
    return $script:PnWatcherCommandShape
}

function Get-PnWatcherProcess {
    <#
        Every running watcher, as process objects. Empty array when there is none.

        -ListProcesses is the seam: it must return objects carrying ProcessId and
        CommandLine. The default asks CIM for powershell.exe only, which is a server-side
        filter and MEASURED at ~32ms; the unfiltered form walks every process on the box.

        -SelfPid defaults to the caller's own pid and is excluded, because the CLI runs
        inside the operator's shell and would otherwise find itself.
    #>
    [CmdletBinding()]
    param(
        [int]$SelfPid = $PID,
        [Parameter()][AllowNull()][scriptblock]$ListProcesses = $null
    )

    $all = $(
        if ($ListProcesses) { @(& $ListProcesses) }
        else { @(Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue) }
    )

    $shape = $script:PnWatcherCommandShape
    $found = @($all | Where-Object {
        $_.ProcessId -ne $SelfPid -and [string]$_.CommandLine -match $shape
    })

    # `return ,$found`, NOT `return $found`. MEASURED: returning a one-element array
    # unrolls it to a bare CimInstance, and `.Count` on a CimInstance is $null -- the CIM
    # property adapter answers for unknown names -- not 1. So `(Get-PnWatcherProcess).Count
    # -gt 0` was FALSE with exactly one watcher running, and `start` could never see it.
    # Same trap the pipeline itself hit with Get-PnAlbumChunk.
    return ,$found
}

function Get-PnWatcherTaskInfo {
    <#
        The scheduled task's own record of its last run, or $null when it is not
        registered.

        MEASURED ~106ms, and the ABSENT case is the slow one: Get-ScheduledTaskInfo throws
        and the throw is what costs. That is why Get-PnProcessView is opt-in rather than
        folded into every status call.

        -GetTask is the seam. It takes the task name and returns the info object or $null.
    #>
    [CmdletBinding()]
    param(
        [string]$TaskName = 'PnPipeline',
        [Parameter()][AllowNull()][scriptblock]$GetTask = $null
    )
    if ($GetTask) { return (& $GetTask $TaskName) }
    try { return Get-ScheduledTaskInfo -TaskName $TaskName -ErrorAction Stop } catch { return $null }
}

function Get-PnProcessView {
    <#
        Everything the module knows about the watcher PROCESS, as one object, so a verdict
        function can compose it with the pipeline-state fields `status` already returns.

        WatcherAlive IS TRI-STATE AND THAT IS THE POINT. $true and $false mean "looked, and
        this is the answer"; $null means NOBODY LOOKED. A renderer that collapses $null to
        $false reinvents the exact blind spot this exists to close -- reporting a dead
        watcher on a box where the question was never asked. Get-PnProcessView itself never
        returns $null for it; `status` does, when it was not asked to look.

        TaskLastResult: 267009 is SCHED_S_TASK_RUNNING and is NOT a failure. 0 is a clean
        exit, which for the watcher means it stopped on its own -- mutex, preflight or a
        spent batch budget -- rather than that all is well. Both rules live in the CLI's
        start-failure diagnosis today; this function reports the number, and Phase D is
        where the reading of it moves.
    #>
    [CmdletBinding()]
    param(
        [string]$TaskName = 'PnPipeline',
        [int]$SelfPid = $PID,
        [Parameter()][AllowNull()][scriptblock]$ListProcesses = $null,
        [Parameter()][AllowNull()][scriptblock]$GetTask = $null
    )

    # NO @() AROUND THIS CALL, and the habit of adding one is exactly the trap.
    # Get-PnWatcherProcess returns `,$found` so that a ONE-element result keeps its .Count.
    # Wrapping that in @() breaks the EMPTY case instead, because @() around a
    # comma-returned empty array yields an array CONTAINING it. MEASURED 2026-09-22:
    #
    #     function f { $a = @(); return ,$a }
    #     (f).Count    -> 0      $p = f; $p.Count -> 0      @(f).Count -> 1
    #
    # So the defensive wrapper this codebase uses everywhere else turns "no watcher" into
    # "one watcher" -- the precise inverse of the defect the comma exists to prevent, and
    # it is how the first version of Get-PnProcessView reported a live watcher on a box
    # with none. Assign it or call it directly; never wrap it.
    $procs = Get-PnWatcherProcess -SelfPid $SelfPid -ListProcesses $ListProcesses
    $ti    = Get-PnWatcherTaskInfo -TaskName $TaskName -GetTask $GetTask

    return [PSCustomObject]@{
        WatcherAlive   = ($procs.Count -gt 0)
        WatcherCount   = $procs.Count
        WatcherPid     = $(if ($procs.Count -gt 0) { [int]$procs[0].ProcessId } else { $null })
        TaskName       = $TaskName
        TaskRegistered = ($null -ne $ti)
        TaskLastResult = $(if ($null -ne $ti) { $ti.LastTaskResult } else { $null })
        TaskLastRunUtc = $(if ($null -ne $ti -and $ti.LastRunTime) { ([datetime]$ti.LastRunTime).ToUniversalTime() } else { $null })
    }
}
