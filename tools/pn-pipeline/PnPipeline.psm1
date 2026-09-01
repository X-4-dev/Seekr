$ErrorActionPreference = 'Stop'

foreach ($folder in @('Private', 'Public')) {
    $dir = Join-Path $PSScriptRoot $folder
    if (Test-Path $dir) {
        Get-ChildItem -Path $dir -Filter '*.ps1' | ForEach-Object { . $_.FullName }
    }
}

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

# Filled by Get-PnBoundedBatchUnit as it descends, read by Get-PnBatchSelection.
$script:PnWalkUnstageable = New-Object System.Collections.ArrayList

Export-ModuleMember -Function 'Start-PnPipeline', 'Invoke-PnCommand'
