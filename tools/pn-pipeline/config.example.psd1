@{
    # Where the pipeline keeps its batch directories, state and logs.
    Root                 = 'D:\pn-pipeline'

    # The Download Server. One WinSCP saved session serves both directions:
    # albums are pulled from CompletedPath and shipped back to MusicDownloadPath.
    DownloadSession      = 'downloadserver'
    CompletedPath        = '/completed'
    MusicDownloadPath    = '/music_download'

    # Optional. The usual install locations are probed automatically; set this only if
    # WinSCPnet.dll lives somewhere else on this machine.
    # WinScpDllPath      = 'C:\Program Files (x86)\WinSCP\WinSCPnet.dll'

    # Platinum Notes' own configured folders. PN mirrors PnInputDir into PnOutputDir,
    # so these must match what is set in the application's Personalize tab.
    PnExePath            = 'C:\Users\you\AppData\Local\Programs\Mixed In Key\Platinum Notes 10\Platinum Notes.exe'
    PnInputDir           = 'D:\2process'
    PnOutputDir          = 'D:\processed'

    # Alerts and the daily summary.
    NtfyUrl              = 'https://ntfy.sh/CHANGE-ME'

    # Optional; these are the defaults.
    PollIntervalSeconds  = 300
    BatchTargetTracks    = 500
    BatchMaxGB           = 60
    QuietPeriodMinutes   = 20
    MaxTransientAttempts = 5
    DiskMarginGB         = 2
    StallTimeoutSeconds  = 180
    PnBatchCeilingHours  = 12
    LogRetentionDays     = 30
    SummaryTime          = '08:00'
}
