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

Export-ModuleMember -Function 'Start-PnPipeline', 'Invoke-PnCommand'
