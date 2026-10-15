$ErrorActionPreference = 'Stop'

foreach ($folder in @('Private', 'Public')) {
    $dir = Join-Path $PSScriptRoot $folder
    if (Test-Path $dir) {
        Get-ChildItem -Path $dir -Filter '*.ps1' | ForEach-Object { . $_.FullName }
    }
}

# THE CODE FOLDER, for Get-PnConfig's Root guard (2.53.0): Root inside it is refused,
# because replacing the code folder to upgrade deleted every manifest on 2026-10-14.
$script:PnModuleRoot = $PSScriptRoot

# How often Assemble reports progress while enumerating. Module-scoped so the tests can
# drop it to 0 and observe the lines without waiting.
$script:PnAssembleProgressSeconds = 30

# The enumeration route Assemble last reported ('inventory' or 'walk'), so it can log the
# change rather than the state. Empty until the first tick, which is what makes that first
# tick say which route it took.
$script:PnLastAssembleRoute = ''

# The set of unstageable album names Assemble last reported. That condition persists until
# somebody renames them at the source, so it is logged on change rather than every poll.
$script:PnLastUnstageable = ''

# The set of FAULTED sources Assemble last alerted about. The ERROR line is
# written every tick, deliberately, like the skipped-sources warning -- but the
# ALERT goes to ntfy, and a defect that persists would push one on every poll
# until somebody muted the channel, which is how a real alert stops being read.
# Alerted on CHANGE, the same rule the unstageable set follows.
$script:PnLastFaulted = ''

# The set of SUSPECT sources Assemble last alerted about -- ones that answered with a
# listing that cannot be believed (zero albums from a directory holding files, or a
# reply whose rows would not parse). Same split as the faulted set above: the ERROR
# line every tick, the ntfy alert only on change.
$script:PnLastSuspect = ''

# Whether this process has already said that OutputSizeRatio could not be read.
# Test-PnDiskHeadroom runs inside Assemble's trim loop -- once per unit dropped off the
# tail -- so a line per call would be hundreds a batch over one mistyped config key.
$script:PnOutputRatioWarned = $false

# THE RESERVED SOURCE NAME. failed/ re-enters the pipeline as an ordinary download source
# so that Process, Collect, Ship and Housekeep need no special case for a retried album:
# `Source` is already stamped on every album, Get-PnStageRelPath already scopes its
# staging directory, Pull already picks a transfer per source group. A parallel requeue
# path would need every one of them to tolerate an album with no source.
#
# Module-scoped rather than a literal, because three files have to agree on it:
# Get-PnSourceNameProblem refuses it as a configured name, New-PnTransferSet registers it,
# and Move-PnAlbumToFailed tests for it.
$script:PnRetrySource = 'retry'

# The largest batch whose every album may fail and still be judged album by album -- the
# operator's "one or two" (2026-10-07). Above it, a batch failing WHOLE is a pipeline
# failure and stops, whatever MaxBatchQuarantines says. Read by Test-PnMassQuarantine.
$script:PnWholeBatchFloor = 2

# Filled by Get-PnBoundedBatchUnit as it descends, read by Get-PnBatchSelection.
$script:PnWalkUnstageable = New-Object System.Collections.ArrayList
# How many albums that walk SAW, before the unstageable and attempt filters. It is the
# walk's answer to "was this directory empty", which the unit count cannot give.
$script:PnWalkListed = 0

# D14's retired set (name -> 'drained' | 'unconfirmed') and its per-name counter of
# CONSECUTIVE failed listings. Both are DECISIONS, so both live here in memory and
# neither is ever written to fleet-cache.json -- only facts are cached. A persisted
# retirement would outlive the thing it describes and strand a returning stack in
# silence, which is control.json's failure in a new place.
$script:PnRetired      = @{}
$script:PnListFailures = @{}

# Claims (docs/superpowers/specs/2026-09-13-pn-parallel-pipeline-claims-design.md).
#   PnClaimUnsafe       source -> $true once a claim came back COPIED: claiming stops there
#                       until the watcher restarts, because mv was not atomic.
#   PnReapAlerted       '<pipeline>|<batch>' -> $true, so a dead box alerts once, not per tick.
#   PnLastClaimRefused  the refused-source set last alerted about (alert on change only).
$script:PnClaimUnsafe      = @{}
$script:PnReapAlerted      = @{}
$script:PnLastClaimRefused = ''

# When Assemble last swept this pipeline's .pn-ship+ temporaries off the destination.
$script:PnLastShipSweep = [datetime]::MinValue

Export-ModuleMember -Function 'Start-PnPipeline', 'Invoke-PnCommand'
