# Platinum Notes pipeline

Pulls finished albums from the Download Server's `/completed`, masters them through
Platinum Notes 10 in batches of roughly 500 tracks, and ships them back to the same
server's `/music_download`, where beets imports them separately.

See `docs/superpowers/specs/2026-07-27-platinum-notes-pipeline-design.md` for the design.

## Requirements

- Windows PowerShell 5.1
- Pester 5.x or later (tests only): `Install-Module Pester -Force -SkipPublisherCheck -Scope CurrentUser`.
  `-SkipPublisherCheck` is required because Windows ships a Microsoft-signed Pester 3.4.0.
  Check with `powershell.exe`, not `pwsh` — the two hosts have separate module paths.
- WinSCP with the .NET assembly at `C:\Program Files (x86)\WinSCP\WinSCPnet.dll`, and a
  saved session for the Download Server whose host key is already trusted
- Platinum Notes 10, opened at least once, with its input folder set to `PnInputDir` and its
  output folder set to `PnOutputDir`

## Why this needs a logged-on session

Platinum Notes' START PROCESSING button is not reachable through UI Automation, so the
pipeline clicks it synthetically. That needs a real rendering desktop, which means **this
cannot run as a Windows service**. Keep an interactive session alive across RDP
disconnects by redirecting it to the console:

```powershell
# Find your session id
query session

# Redirect it to the console so it keeps rendering after you disconnect
tscon <sessionid> /dest:console
```

Disconnecting with the RDP window's X button (rather than signing out) also keeps the
session alive.

## Setup

1. Copy `config.example.psd1` to `config.psd1` and edit it. `PnInputDir` and `PnOutputDir`
   **must match what Platinum Notes itself is configured to use**, because the pipeline
   relies on PN mirroring its input tree into its output tree.
2. Create the working directories: `.\pn-pipeline.ps1 status`
3. Register the watcher to start at logon:

```powershell
$action  = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument '-NoProfile -WindowStyle Hidden -File "D:\seekr\tools\pn-pipeline\pn-pipeline.ps1" run'
$trigger = New-ScheduledTaskTrigger -AtLogOn
Register-ScheduledTask -TaskName 'PnPipeline' -Action $action -Trigger $trigger -RunLevel Highest
```

## Daily use

```powershell
.\pn-pipeline.ps1 status            # enabled? which batch, which phase, how many albums
.\pn-pipeline.ps1 enable            # start processing
.\pn-pipeline.ps1 disable           # stop; the loop then does nothing at all, no network
.\pn-pipeline.ps1 drain             # finish the current batch, then exit cleanly
.\pn-pipeline.ps1 retry -Album 'Artist\Album'
```

`disable` is the switch to use for weeks with no downloads: the loop only sleeps, so there
is no SSH and no polling.

## First run

Run it against mocks before pointing it at the real servers:

```powershell
Import-Module .\PnPipeline.psd1 -Force
Start-PnPipeline -ConfigPath .\config.psd1 -TransferKind Local -WorkerKind Mock -MaxTicks 3
```

The `Local` transfer needs two extra config keys that the WinSCP path does not use —
`LocalCompletedRoot` and `LocalMusicDownloadRoot` — standing in for the two remote paths.
Add them to `config.psd1` for the mock run and they are simply ignored afterwards.

Then do one small real batch — **at least two artists**, so the mirrored output paths are
actually exercised — with realistic audio of 30 seconds or longer. Very short synthetic
tones reliably error in Platinum Notes and would look like a phantom pipeline bug.

## Known behaviour to verify on the first real run

1. **Mirrored output paths.** Confirm PN writes `<PnOutputDir>\Artist\Album\track_pn.mp3`
   for a nested batch. The whole Collect phase is a deterministic lookup at that path; if PN
   writes anywhere else, Collect reports a systemic failure and stops the loop rather than
   quarantining every album.
2. **Chunked enqueue at scale.** The driver was only ever proven with a handful of paths.
   `Send-PnPipePaths` splits a batch across several 16KB pipe messages. Check that the queue
   depth PN shows matches the batch's track count before the click.
3. **The click target.** Verify START is actually pressed rather than some neighbouring
   control, especially if the display scaling differs from 150%.
4. **Whether an already-processed file is skipped.** Platinum Notes stamps processed files
   with a `PlatinumNotes` tag, and the standalone driver reports a missing output as
   "errored, skipped as already-processed, or timed out". It is not established whether the
   tag lands on the input in place or only on the output. Process one track, then feed the
   **input** file to PN again and see whether an output appears.

   This only affects `retry`, since the normal path feeds each track exactly once. But if
   inputs are tagged in place, a restaged album produces no outputs, Collect quarantines it
   again, and you get a quarantine loop that looks like a pipeline bug and is not one. If
   that turns out to be the behaviour, `retry` must strip the tag from the restored files
   before restaging, and the `failed\...\input\` copy is the authoritative original.
   Record the answer in the spec either way.

## Tests

```powershell
powershell.exe -NoProfile -Command "Invoke-Pester tools\pn-pipeline\tests"
```

104 tests, no Platinum Notes, no desktop and no network required: both seams have mocks.

Two habits the suite depends on, worth keeping when adding tests:

- `TestDrive` lives for the whole `Describe`, not per `It`. A fixture that only *creates*
  its directory inherits whatever the previous test left there, which silently changes
  what is being asserted. Clear it.
- Album names are full of `[` and `]`. Anything that takes a path must use `-LiteralPath`,
  and a wildcard copy (`Copy-Item -Path <dir>\*`) matches nothing for those names — use
  `Copy-PnDirectoryFile`.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| "Another PnPipeline watcher is already running" | The mutex is held | Check for a second `powershell.exe` running the watcher |
| Systemic stop: "no outputs found" | PN's output folder or mirroring setting changed | Fix PN's settings so they match `PnOutputDir`, then re-enable |
| Systemic stop: "could not empty ..." | A file in the staging trees is locked | Close Platinum Notes, then re-enable |
| Orphaned output quarantined at Stage | A previous batch died before Housekeep | Inspect `failed\orphaned-output-*`; the current batch is unaffected |
| Album in `failed\` with an `input\` folder | Collect found fewer outputs than expected | Inspect, then `retry -Album` to restage it |
| Nothing happens at all | Pipeline is disabled | `.\pn-pipeline.ps1 enable` |
