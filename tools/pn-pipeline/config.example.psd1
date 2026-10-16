@{
    # A RUNNING WATCHER RELOADS THIS FILE at every tick and every phase boundary of a batch, and
    # logs what changed. Settings built at startup do NOT reload -- Root, PnExePath, PnInputDir,
    # PnOutputDir, PipelineName, SeekrUrl, CompletedPath, MusicDownloadPath, Sources, Destination
    # and every Ssh*/connection key -- and a change to one is logged as a WARN, with an alert,
    # until the watcher restarts.
    # An edit that does not load is reported once and the watcher keeps its previous settings.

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

    # --- A fleet: the stacks come from Seekr ---------------------------------
    # The single-host form above IS one source, called 'default', that shares its
    # host with the destination -- and it keeps working exactly as it always has.
    #
    # Setting SeekrUrl replaces it with a FLEET, and there is no per-stack block to
    # write: each download stack registers itself with Seekr on startup, and PN reads
    # GET /downloader/workers before every Assemble. Standing a stack up or taking it
    # down is `docker compose up -d` / `docker compose down` and nothing here changes.
    #
    #   SshHost               <- derived from the row's base_url
    #   SshHostKeyFingerprint <- the host key the stack declared in ITS config.ini,
    #                            under [Seekr] ssh_host_key_fingerprint
    #   CompletedPath         <- the top-level one below, inherited by every stack
    #   everything else       <- the shared SSH settings above, written once
    #
    # Get a new stack's fingerprint BEFORE it can register, with:
    #     .\pn-pipeline.ps1 scan-hostkey -SshHost 100.64.10.12
    #
    # A stack that is DISABLED in Seekr, paused, or held by its disk gate is still
    # gathered from -- deliberately. None of those stop it downloading; they only
    # stop Seekr sending it work, so it still holds completed albums that only PN can
    # move. Where the disk gate closed admission, skipping it would DEADLOCK the
    # stack, because the space the gate waits for is the space PN's gather frees.
    #
    # A stack that shuts down cleanly is DRAINED first and only then retired -- an
    # unreachable source is never read as an empty one. An unreachable source is
    # SKIPPED: Assemble logs "skipped N unreachable source(s)" and builds the batch
    # from the rest. A stack that quietly stops answering is the one fleet failure
    # with no other symptom, so that line is worth watching for.
    #
    # OVERFLOW STORAGE BOXES. A stack with an [Offload] section declares its box to
    # Seekr, and PN builds one source per DISTINCT box (keyed on the host-key digest
    # + path, so two stacks sharing a box give one source), named ovf-<8 hex>. PN
    # connects with the SshKeyPath above and the user the stack declared. Those
    # sources are TIER 1: a batch takes from them only what the stacks cannot fill.
    # Before relying on a box, run verify-claims.ps1 against it -- claims need GNU
    # find/stat/mv and one filesystem under the path.
    #
    # PN gathers ONLY from a box listed in OverflowBoxes. The box is the stack's
    # choice, and PN claims, pulls and deletes there with its own key, so a
    # compromised stack could otherwise aim PN at any host that key opens. Host (any
    # case), User and Path must match exactly (Path normalised, never a prefix); add
    # Port = <n> to pin the port. A host reached by IP and by name needs an entry for
    # each. Empty (the default) allows no box, and every refused declaration is
    # logged as a WARN naming the entry to add. Restart the watcher after a change.
    #
    # OverflowBoxes = @(
    #     @{ Host = 'box.example.net'; User = 'u123'; Path = '/home/u123/overflow' }
    # )
    #
    # SeekrUrl            = 'http://100.64.10.10:8001'
    # SeekrApiKey         = 'CHANGE-ME'         # the same key the stacks use
    # SeekrTimeoutSeconds = 10
    # Destination = @{
    #     SshHost = 'store.tailnet.example'
    #     SshHostKeyFingerprint = 'ssh-ed25519 255 CHANGE-ME'
    #     MusicDownloadPath = '/music_download'
    #     # Any SSH setting above can be given here for the destination alone --
    #     # SshUser, SshKeyPath, SshPort, SshPassword... Whatever is left out is
    #     # inherited from the top level, which the stacks also inherit from.
    #     # SshUser = 'CHANGE-ME'
    # }
    #
    # OPTIONAL, and normally absent. `Sources` is a per-stack OVERRIDE list, never a
    # switch and never a filter: an entry here for a stack Seekr does not report
    # produces no source at all, because the registry decides membership and this
    # only decides details. It exists because deriving SshHost from base_url couples
    # PN's SSH target to Soularr's API address, which is true on this deployment and
    # breaks the day a stack's Soularr sits behind a reverse proxy.
    #
    # Sources = @(
    #     @{ Name = 'stack1'; SshHost = 'behind-a-proxy.tailnet.example' }
    # )
    #
    # Name is LOAD-BEARING and now arrives from the registry as the stack's
    # worker_name. It is recorded on every album in the batch manifest, it picks the
    # connection a pull uses, and it scopes the local staging directory -- two stacks
    # that both hold `Artist/Album` stage separately and would otherwise merge into
    # one album of mixed tracks. A worker_name that cannot be a directory name is
    # skipped, by name, with the reason.
    #
    # A hand-written `Sources` inventory WITHOUT SeekrUrl still works exactly as it
    # did before: each entry names its own SshHost and fingerprint, and CompletedPath
    # is inherited from the top level unless the entry states its own. An entry may
    # also state Tier: 0 (the default) is a download stack, 1 is an overflow box, which
    # a batch draws from only when the tier-0 sources cannot fill it. In the fleet form
    # Seekr's registry sets Tier itself.

    # `Artist/Album` is not a unique key -- two different releases can arrive under one
    # name. MusicDownloadPath is a beets inbox and beets reads one directory as one album,
    # so Ship files the second beside the first as 'Album (2)' rather than into it, and
    # says so loudly. This caps that search; it is a backstop, not a working range.
    # MaxAlbumDisambiguation = 20

    # Authentication. A key is strongly preferred over a password, which would sit in
    # this file in clear text. WinSCP reads PuTTY .ppk natively; OpenSSH private keys
    # work from WinSCP 5.19 onward. Convert with PuTTYgen if yours is older.
    SshKeyPath           = 'C:\Users\you\.ssh\downloadserver.ppk'
    # SshKeyPassphrase   = ''
    # SshPassword        = ''              # only if you are not using a key

    # The server's host key, so its identity is verified on every connect. Get it with:
    #     .\pn-pipeline.ps1 scan-hostkey
    # then check it against the server before pasting it in here.
    SshHostKeyFingerprint = 'ssh-ed25519 255 CHANGE-ME'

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

    # Platinum Notes' own configured folders. PN mirrors PnInputDir into PnOutputDir, so
    # PnOutputDir must match what is set in the application's Personalize tab -- the
    # startup preflight refuses to run if they disagree. PN has no input-folder setting;
    # PnInputDir is the pipeline's own.
    #
    # KEEP THESE SHORT. Platinum Notes silently skips any track whose mastered path
    # reaches MAX_PATH (260), and the root is the only part of that budget you control:
    # 'C:\Users\Administrator\Desktop\2process\' spent 40 characters before a single
    # artist name, and measured against PN's own error log that cost 130 albums. 'C:\pn\in'
    # spends 9. See the MAX_PATH section of README.md.
    #
    # These two also decide which VOLUMES the disk-headroom check measures -- a full batch
    # stages ~100GB and both trees hold a copy until Housekeep, so put them somewhere that
    # can take it. Root is not sized by that check.
    PnExePath            = 'C:\Users\you\AppData\Local\Programs\Mixed In Key\Platinum Notes 10\Platinum Notes.exe'
    PnInputDir           = 'C:\pn\in'
    PnOutputDir          = 'C:\pn\out'

    # Stage quarantines an album up front when any track's MASTERED path (PnOutputDir,
    # the _src_<source> scope and '<name>_pn.<ext>') would reach this many characters,
    # instead of letting Platinum Notes skip those tracks without a word. That quarantine
    # is PERMANENT -- never retried, and deleted when the batch retires -- because the
    # path length cannot change between runs. 0 disables the check, which is what to set
    # only if long-path support is ever enabled for PN itself.
    # MaxOutputPathLength  = 260

    # --- Mock run only (-TransferKind Local) ----------------------------------
    # Local directories standing in for CompletedPath and MusicDownloadPath, for the
    # first-run rehearsal in README.md. The WinSCP transfer never reads them.
    # LocalCompletedRoot     = 'D:\pn-mock\completed'
    # LocalMusicDownloadRoot = 'D:\pn-mock\music_download'

    # Alerts and the daily summary.
    NtfyUrl              = 'https://ntfy.sh/CHANGE-ME'

    # Optional; these are the defaults.
    PollIntervalSeconds  = 300
    BatchTargetTracks    = 500
    BatchMaxGB           = 60
    MaxTransientAttempts = 5
    # How many times an album may be QUARANTINED before it is condemned: deleted from
    # failed\ at the next Housekeep, with a WARN line naming it and its last failure.
    #
    # Deliberately not MaxTransientAttempts. Each quarantine retry costs a full Platinum
    # Notes pass and a full staging copy, so five attempts on an album that cannot succeed
    # is five batches of wasted disk and hours of PN time. 2 gives one genuine second
    # chance; 1 means "never retry, condemn on the first quarantine".
    MaxQuarantineAttempts = 2
    # Parallel SFTP sessions for Pull and Ship. This is the TOTAL session count for a
    # phase, not a session per album: each worker opens one and keeps it for the whole
    # batch. Raising it costs the Download Server that many concurrent connections and
    # nothing more. Measure-PnTransfer.ps1 says whether the link has room for more.
    TransferWorkers      = 8
    NtfyTimeoutSeconds   = 10
    DiskMarginGB         = 2
    # Output bytes as a fraction of input, for the disk headroom guard ONLY. It is not a
    # target and it sizes nothing else; Platinum Notes writes what it writes.
    #
    # Input and output coexist until Housekeep, so a batch must fit on BOTH staging
    # volumes at once. 1.0 -- the default -- charges the output volume a full copy of the
    # input, which is what this guard assumed before the key existed. The measured
    # workload is ~80% FLAC -> MP3 320 (~0.4) and ~20% MP3 -> MP3 (1.0), blending to ~0.5.
    #
    # Set it AT OR ABOVE your real blend, never below: reading it too low fills the volume
    # mid-batch. 0.55 against a measured ~0.5 is the recommended starting point, and
    # DiskMarginGB should stay at 10 on a box that sets one -- PN's temporary .wav
    # intermediates are not modelled here and the margin is what absorbs them.
    # Values above 1.0 are allowed, for a deployment converting UP to FLAC.
    # OutputSizeRatio      = 0.55
    # The disk brake: below this many GB free on any volume holding PnInputDir, PnOutputDir,
    # Root or PN's temp folder, nothing is copied, moved or charged, and Platinum Notes is
    # paused mid-batch with a START click. It releases by itself at DiskBrakeGB + 5. 0 disables.
    # Reloads live.
    DiskBrakeGB          = 5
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

    # --- Running more than one pipeline ---------------------------------------
    # Every box gathering from the same stacks needs a DIFFERENT PipelineName (it
    # defaults to the computer name). Two boxes with one name refuse to claim anything
    # and alert, rather than sharing claims. Albums are claimed by renaming them into
    # <CompletedPath>/.pn-claim/<PipelineName>/ on the stack.
    # PipelineName             = 'pn1'
    # A pipeline whose claims sit untouched this long has them returned by any other.
    # ClaimReleaseMinutes      = 30
    # Pull commits and deletes from the stack every this-many GB, not at the end.
    # PullChunkGB              = 10
    # Albums no pipeline could pull wait in <CompletedPath>/.pn-failed this long.
    # StackFailedRetentionDays = 7
    # .pn-failed entries are deleted after StackFailedRetentionDays. Set it to 0 to keep
    # them for ever, e.g. to examine what failed; `pn-pipeline.ps1 claims` lists them.
    #
    # A source that has not answered for SourceDownCedeMinutes is ceded out of the batch
    # in flight -- its albums go back for any pipeline, uncounted -- so a dead box cannot
    # hold a batch. 0 = never cede (the batch waits for it). Reloads live.
    # SourceDownCedeMinutes    = 30
    #
    # After a batch gives up on an album (MaxTransientAttempts failed pulls), it cools off
    # for the next number of hours in this list before any batch on this box selects it
    # again. One give-up past the end of the list moves it to .pn-failed. Reloads live.
    # PullCoolOffHours         = @(1, 6, 24)

    StallTimeoutSeconds  = 180
    PnBatchCeilingHours  = 12

    # RESTART PLATINUM NOTES BEFORE EACH HANDOVER. Leave this on.
    #
    # MEASURED 2026-09-23 over four consecutive real batches: Platinum Notes remembers
    # every path it has been given for the life of the process and will not enqueue one
    # twice, even one whose row reads 'Finished'. ADD FOLDER on a tree it has already seen
    # adds nothing, silently. Albums stage to deterministic paths, so a recurring path --
    # a revived batch, an album re-offered from a source it was never moved off, a
    # re-downloaded release with the same names -- produced either healthy albums
    # quarantined as "expected N output(s), found 0", or "processing never started"
    # fifteen times over 1 h 46 min.
    #
    # Restarting costs one launch (a few seconds) per batch, against batches that run for
    # minutes to hours. It is vetoed by fresh output on disk, so it can never interrupt
    # Platinum Notes while it is working, and a failed kill is logged and ignored.
    # PnRestartEachBatch   = $true

    # RE-DRIVING PLATINUM NOTES after a failed handover -- 'ADD FOLDER did not open the Browse
    # For Folder dialog', or START never pressed. Nothing is enqueued when that happens, so a
    # retry costs only the clicks; each attempt clicks twice on its own.
    #
    # An attempt a minute for fifteen minutes. It used to be retried on the watcher's own
    # cadence instead -- once per PollIntervalSeconds, three times -- which held a 1006-track
    # batch for 15 minutes when the cause (an unrendered desktop) had already cleared.
    #
    # When the fifteen minutes are up: if Platinum Notes has produced ANY output for the batch
    # it advances to Collect, which ships what is complete and quarantines the rest. If it has
    # produced nothing, the watcher stops loudly and resumes the batch when it restarts.
    #
    # A PLATINUM NOTES OUTAGE NEVER QUARANTINES (2.52.0). When PN could not be driven at all
    # ('pn control failed': ADD FOLDER, START, the pipe, PN not running) or kept vanishing,
    # the batch stays staged and the watcher stops, however long it lasts; nothing is copied
    # to failed\ and no album spends a retry. Only when PN took the batch and mastered nothing
    # ('processing never started') are a FEW albums judged: at MaxHandoverLadders ladders, or
    # on the first for a batch made only of retried albums (2026-09-29).
    # Either retry setting at 0 means one attempt, no waiting.
    # HandoverRetrySeconds = 60
    # HandoverRetryMinutes = 15
    # MaxHandoverLadders   = 3

    # The most albums one phase may quarantine from one batch at once (2.52.0). More than this
    # is a pipeline failure -- PN, the output tree or the destination -- not that many bad
    # albums: the phase stops and moves, copies and deletes nothing, and the albums stay in
    # PnInputDir / PnOutputDir. Fix the cause, then retry -Batch <id>. Healthy batches
    # quarantine 4-6 (silence tracks, short rips), so keep it above that. A whole batch of
    # more than two albums failing at once also stops, whatever this says. Since 2.52.2,
    # albums Collect finds short that came through the retry source (they already failed
    # once) are not counted against this; since 2.53.1, not against the whole-batch rule
    # either, so a batch made only of retries quarantines as usual. Reloads live.
    # MaxBatchQuarantines  = 10

    # How long a failed\ entry may wait for its retry before Housekeep deletes it anyway
    # (2.52.0). Applied only after a batch that took no retry albums, so a backlog the
    # retry source is still draining is never aged out. 0 turns the limit off. Reloads live.
    # FailedMaxAgeHours    = 72

    # Last resort for Pull and Ship: how long the transfer pool may run before it gives up
    # on workers that have not returned, records their albums as failed and lets the phase
    # retry them. Nothing is expected to reach it -- every call in a worker is WinSCP and
    # WinSCP bounds its own waits -- but a HANG is the one failure the watchdog cannot
    # recover, because it only restarts a watcher that DIED.
    #
    # A wall clock, not a stall detector: one large album on a degraded link can run for
    # hours with no result landing. Measured real phases are 28.2 min (pull, 74.85GB) and
    # 11.2 min (ship, 26.99GB), so 12 hours is ~25x the worst observed. Raise it if you
    # ever move a genuinely enormous batch; do not lower it to "tighten" anything.
    TransferCeilingMinutes = 720

    # How long without a heartbeat before a watcher is judged HUNG rather than busy, at
    # which point the next watchdog tick kills it and takes over. A hang is the one failure
    # nothing else recovers: the watchdog only restarts a watcher that DIED, and
    # MultipleInstances=IgnoreNew discards its tick while a hung one is still alive.
    #
    # Every long loop beats -- the tick top, the transfer pool, and Wait-PnOutput while PN
    # masters a batch -- so the only gaps are whole-phase operations with no loop of their
    # own: Assemble's enumeration and Housekeep deleting tens of GB. 30 minutes clears
    # those by a wide margin. Set to 0 to disable the judgement entirely; nothing will then
    # ever be killed, and a hung watcher stays hung until somebody looks.
    HeartbeatStaleMinutes = 30
    LogRetentionDays     = 30

    # ---- Platinum Notes' own files -------------------------------------------------
    #
    # Where PN writes its trace log. Leave it unset and the pipeline looks beside
    # PnExePath, then under %LOCALAPPDATA% and %APPDATA%. Set it if PN is configured to
    # log somewhere else.
    #
    # WHAT IT BUYS. Collect's only diagnosis for a short album used to be a count against
    # a count -- "expected 12 output(s), found 11" -- which reads the same for a transient
    # PN crash and for a track PN can never decode. PN names the file and the reason in
    # this log at the same moment. With it, an undecodable or corrupt track is quarantined
    # PERMANENTLY with the real reason instead of costing a second full mastering pass
    # (measured: 179 such events over 35 albums in five months, every one retried once
    # before the album was condemned). Without it, everything behaves exactly as before.
    # PnErrorLogPath = 'C:\Users\you\AppData\Local\Programs\Mixed In Key\Platinum Notes 10\PlatinumNotesErrorLog.xml'
    #
    # PN decodes each track to an uncompressed intermediate in its own temp directory and
    # does not always manage to delete it -- measured, 338 files and 15-25GB left behind
    # over five months, on the SAME VOLUME as the staging trees. Test-PnDiskHeadroom sizes
    # every batch against that volume's FREE space, so the leak silently shrinks every
    # future batch and reads as "batches stop short of BatchTargetTracks". Housekeep now
    # sweeps files older than the batch that just finished, and only while PN is not
    # running. Set to $false to turn that off.
    # PnTempSweep = $true
    #
    # Where to look for it. Unset means %LOCALAPPDATA%\Temp, including the numbered
    # per-session subdirectories Terminal Services creates.
    # PnTempRoot = 'C:\Users\you\AppData\Local\Temp'

    # How long Ship waits before looking a second time at a mastered output directory that
    # did not answer, before giving up and quarantining the album. The fault this exists
    # for was momentary -- a directory unreadable for an instant, present again afterwards
    # -- and this branch only runs for an album that has already failed once, so the pause
    # costs nothing on a healthy batch. Set it to 0 for the default.
    OutputRecheckMs      = 750
    SummaryTime          = '08:00'
}
