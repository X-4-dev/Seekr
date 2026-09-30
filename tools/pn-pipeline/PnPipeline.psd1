@{
    RootModule        = 'PnPipeline.psm1'
    ModuleVersion     = '2.50.3'
    GUID              = 'f4a1c2e8-9b3d-4f6a-8c1e-2d7b5a9e0c34'
    Author            = 'X-4-dev'
    Description       = 'Batch pipeline: Download Server -> Platinum Notes -> Download Server'
    PowerShellVersion = '5.1'
    FunctionsToExport = @('Start-PnPipeline', 'Invoke-PnCommand')
}


