$ErrorActionPreference = 'Stop'

foreach ($folder in @('Private', 'Public')) {
    $dir = Join-Path $PSScriptRoot $folder
    if (Test-Path $dir) {
        Get-ChildItem -Path $dir -Filter '*.ps1' | ForEach-Object { . $_.FullName }
    }
}

Export-ModuleMember -Function 'Start-PnPipeline', 'Invoke-PnCommand'
