@{
    # Where the pipeline keeps its batch directories, state and logs.
    Root                 = 'D:\pn-pipeline'

    # --- The Download Server -------------------------------------------------
    # One connection serves both directions: albums are pulled from CompletedPath
    # and shipped back to MusicDownloadPath, both on this host.
    SshHost              = 'downloadserver.example.net'
    SshPort              = 22
    SshUser              = 'debian'
    SshProtocol          = 'Sftp'          # Sftp | Scp
    SshTimeoutSeconds    = 30

    # Absolute paths ON THE SERVER.
    CompletedPath        = '/completed'
    MusicDownloadPath    = '/music_download'

    # Authentication. A key is strongly preferred over a password, which would sit in
    # this file in clear text. WinSCP reads PuTTY .ppk natively; OpenSSH private keys
    # work from WinSCP 5.19 onward. Convert with PuTTYgen if yours is older.
    SshKeyPath           = 'C:\Users\you\.ssh\downloadserver.ppk'
    # SshKeyPassphrase   = ''
    # SshPassword        = ''              # only if you are not using a key

    # The server's host key, so its identity is verified on every connect. Get it with:
    #     .\pn-pipeline.ps1 scan-hostkey
    # then check it against the server before pasting it in here.
    SshHostKeyFingerprint = 'ssh-ed25519 255 SHA256:CHANGE-ME'

    # Skips host-key verification entirely and accepts whatever host answers. Only for
    # a throwaway test on a trusted network -- never leave this on.
    # AcceptAnySshHostKey = $true

    # Alternative to all of the above: the name of a WinSCP saved session that already
    # carries its own credentials and trusted host key. Setting this ignores the SSH
    # settings above.
    # DownloadSession    = 'downloadserver'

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
    MaxTransientAttempts = 5
    # Parallel SFTP sessions for Pull and Ship. This is the TOTAL session count for a
    # phase, not a session per album: each worker opens one and keeps it for the whole
    # batch. Raising it costs the Download Server that many concurrent connections and
    # nothing more. Measure-PnTransfer.ps1 says whether the link has room for more.
    TransferWorkers      = 8
    NtfyTimeoutSeconds   = 10
    DiskMarginGB         = 2
    # How long `pn-control.ps1 stop` blocks watching for the watcher to exit.
    # NOT a timeout on the drain itself: nothing is cancelled when this expires. The
    # drain flag stays set and the watcher still exits at the next PHASE boundary --
    # you just stop being told about it. Explicit -TimeoutMinutes overrides this.
    #
    # 60 is sized for one phase, not one batch. Since 2.15.0 a drain lands between phases
    # rather than at the end of the batch, so every phase except `process` returns in
    # minutes; `process` is Platinum Notes mastering the whole batch and can be hours, and
    # `stop -Now` is the answer there rather than a larger number here.
    DrainWaitMinutes     = 60

    # After a pull, remove the directory shells the batch leaves behind in CompletedPath --
    # the artist directory whose albums have all been taken. Empty directories only:
    # anything holding a file is left alone. Set to $false to leave the source untouched.
    CleanEmptySourceDirs = $true

    StallTimeoutSeconds  = 180
    PnBatchCeilingHours  = 12
    LogRetentionDays     = 30

    # How long Ship waits before looking a second time at a mastered output directory that
    # did not answer, before giving up and quarantining the album. The fault this exists
    # for was momentary -- a directory unreadable for an instant, present again afterwards
    # -- and this branch only runs for an album that has already failed once, so the pause
    # costs nothing on a healthy batch. Set it to 0 for the default.
    OutputRecheckMs      = 750
    SummaryTime          = '08:00'
}
