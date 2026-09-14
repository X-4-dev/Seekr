<#
    THE BATCH BUDGET: "run N batches, then stop" (hand-off 2026-09-13-pn-batch-budget-handoff.md).

    Two files, ONE WRITER EACH. A top-up while the watcher is counting is a read-modify-write
    race if both touch one file: the watcher reads 2, the operator adds 3 and writes 5, the
    watcher writes 1, and the top-up is gone.

      StateDir\batch-budget        pn-control.ps1 only   { Granted, SpentAtSet, SetUtc }
      StateDir\batch-budget-spent  the watcher only      { Spent, LastBatchId, UpdatedUtc }

    Absent batch-budget = unlimited. Spent is a LIFETIME counter, bumped for every batch that
    reaches 'done' whether or not a budget exists, so a budget set at any moment is measured
    from that moment. SpentAtSet is what lets "1 of 1" be said at all.

    A malformed or unreadable batch-budget reads as NO BUDGET, never as zero: zero would
    silently stop a production pipeline over a corrupt file.
#>

# Once per process each. Get-PnBatchBudget runs on every idle tick, and a line per tick over
# one bad file would bury the log.
$script:PnBudgetWarned      = $false
$script:PnBudgetSpentWarned = $false

function Get-PnBatchBudgetPath {
    param([Parameter(Mandatory)][hashtable]$Config)
    return ([System.IO.Path]::Combine([string]$Config.StateDir, 'batch-budget'))
}

function Get-PnBatchSpentPath {
    param([Parameter(Mandatory)][hashtable]$Config)
    return ([System.IO.Path]::Combine([string]$Config.StateDir, 'batch-budget-spent'))
}

function ConvertTo-PnBudgetCount {
    # A whole number >= 0, or $null. TryParse refuses '2.5' and 'True'; a missing property
    # arrives as $null.
    param($Value)
    if ($null -eq $Value) { return $null }
    $n = 0
    if (-not [int]::TryParse([string]$Value, [ref]$n)) { return $null }
    if ($n -lt 0) { return $null }
    return $n
}

function Write-PnBudgetWarning {
    param([hashtable]$Config, [string]$Message)
    # A warning path that throws is worse than a silent one.
    try { Write-PnLog -Config $Config -Level 'WARN' -Event 'budget' -Message $Message } catch { }
}

function Get-PnBatchBudget {
    <#
        Returns { Active; Granted; SpentAtSet; Spent; Remaining; Allotted; Used; LastBatchId }.
        Granted, SpentAtSet, Remaining, Allotted and Used are $null when no budget is active.
        Allotted is what the operator granted; Used is how much of it has gone.
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)

    $spent = 0
    $lastId = ''
    $spentPath = Get-PnBatchSpentPath -Config $Config
    $spentText = $null
    try { $spentText = Read-PnFileWithRetry -Path $spentPath } catch { $spentText = '<unreadable>' }
    if ($null -ne $spentText) {
        $spentOk = $false
        try {
            $spentObj = $spentText | ConvertFrom-Json -ErrorAction Stop
            $n = ConvertTo-PnBudgetCount -Value $spentObj.Spent
            if ($null -ne $n) { $spent = $n; $lastId = [string]$spentObj.LastBatchId; $spentOk = $true }
        }
        catch { $spentOk = $false }
        if (-not $spentOk -and -not $script:PnBudgetSpentWarned) {
            $script:PnBudgetSpentWarned = $true
            Write-PnBudgetWarning -Config $Config -Message ("the batch counter '$spentPath' could not be read; " +
                'counting from 0, which lets extra batches run under a budget until it is rewritten')
        }
    }

    $active = $false
    $granted = $null
    $atSet = $null
    $budgetPath = Get-PnBatchBudgetPath -Config $Config
    $budgetText = $null
    try { $budgetText = Read-PnFileWithRetry -Path $budgetPath } catch { $budgetText = '<unreadable>' }
    if ($null -ne $budgetText) {
        try {
            $budgetObj = $budgetText | ConvertFrom-Json -ErrorAction Stop
            $g = ConvertTo-PnBudgetCount -Value $budgetObj.Granted
            if ($null -ne $g) {
                $active = $true
                $granted = $g
                # A hand-written file without SpentAtSet measures the grant from zero.
                $atSet = 0
                $s = ConvertTo-PnBudgetCount -Value $budgetObj.SpentAtSet
                if ($null -ne $s -and $s -le $g) { $atSet = $s }
            }
        }
        catch { $active = $false }
        if (-not $active -and -not $script:PnBudgetWarned) {
            $script:PnBudgetWarned = $true
            Write-PnBudgetWarning -Config $Config -Message ("the batch budget '$budgetPath' could not be read; treating it " +
                "as NO budget (unlimited). Fix it with: pn-control.ps1 budget -Batches N, or budget -Clear")
        }
    }

    # A corrupt counter reads as 0 -- but never below where this budget was measured from.
    # Granted is lifetime + N, so a lifetime of 0 would hand back every batch ever run (500 of
    # them, for `-Batches 1` set after 500). Floored, the worst case is the allotment again.
    if ($active -and $spent -lt $atSet) { $spent = $atSet }

    $remaining = $null
    $allotted = $null
    $used = $null
    if ($active) {
        $remaining = [math]::Max($granted - $spent, 0)
        $allotted  = $granted - $atSet
        $used      = [math]::Max($allotted - $remaining, 0)
    }
    return [PSCustomObject]@{
        Active      = $active
        Granted     = $granted
        SpentAtSet  = $atSet
        Spent       = $spent
        Remaining   = $remaining
        Allotted    = $allotted
        Used        = $used
        LastBatchId = $lastId
    }
}

function Write-PnBatchBudgetFile {
    param([Parameter(Mandatory)][hashtable]$Config, [int]$Granted, [int]$SpentAtSet)
    $json = [PSCustomObject]@{
        Granted = $Granted; SpentAtSet = $SpentAtSet; SetUtc = [DateTime]::UtcNow.ToString('o')
    } | ConvertTo-Json
    Write-PnFileAtomic -Path (Get-PnBatchBudgetPath -Config $Config) -Content $json
}

function Set-PnBatchBudget {
    <#
        N more batches from now: Granted = Spent + N. Reads the watcher's counter, so a set that
        lands in the instant a batch completes can grant one fewer. Accepted, not locked against.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][ValidateRange(0, 1000000)][int]$Batches
    )
    $now = Get-PnBatchBudget -Config $Config
    Write-PnBatchBudgetFile -Config $Config -Granted ($now.Spent + $Batches) -SpentAtSet $now.Spent
    return (Get-PnBatchBudget -Config $Config)
}

function Add-PnBatchBudget {
    <#
        Tops an active budget up by N. It writes back only what came from its own file, so it
        cannot race the watcher. With no budget it is Set.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][ValidateRange(1, 1000000)][int]$Batches
    )
    $now = Get-PnBatchBudget -Config $Config
    if (-not $now.Active) { return (Set-PnBatchBudget -Config $Config -Batches $Batches) }
    Write-PnBatchBudgetFile -Config $Config -Granted ($now.Granted + $Batches) -SpentAtSet $now.SpentAtSet
    return (Get-PnBatchBudget -Config $Config)
}

function Clear-PnBatchBudget {
    # Unlimited again. The lifetime counter is never touched.
    [CmdletBinding()]
    param([Parameter(Mandatory)][hashtable]$Config)
    $path = Get-PnBatchBudgetPath -Config $Config
    if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Force }
    return (Get-PnBatchBudget -Config $Config)
}

function Add-PnBatchSpent {
    <#
        Counts one batch that reached 'done'. Returns { Counted; JustSpent; Budget }.

        ONCE PER BATCH ID: a watcher that crashed after writing the count but before moving on
        restarts into the same batch, and must not spend it twice.

        JustSpent is true on the count that TAKES an active budget to zero -- the one moment the
        watcher alerts. Not one that was already at zero: after `-Batches 0` the operator asked
        for the stop, as `stop` does, and neither alerts. The restart check never alerts, or the
        watchdog's 5-minute restarts would page every time.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][hashtable]$Config,
        [Parameter(Mandatory)][string]$BatchId
    )
    $before = Get-PnBatchBudget -Config $Config
    if ($before.LastBatchId -and $before.LastBatchId -eq $BatchId) {
        return [PSCustomObject]@{ Counted = $false; JustSpent = $false; Budget = $before }
    }
    $json = [PSCustomObject]@{
        Spent = $before.Spent + 1; LastBatchId = $BatchId; UpdatedUtc = [DateTime]::UtcNow.ToString('o')
    } | ConvertTo-Json
    Write-PnFileAtomic -Path (Get-PnBatchSpentPath -Config $Config) -Content $json
    $after = Get-PnBatchBudget -Config $Config
    return [PSCustomObject]@{
        Counted   = $true
        JustSpent = ($after.Active -and $after.Remaining -eq 0 -and $before.Active -and $before.Remaining -gt 0)
        Budget    = $after
    }
}
