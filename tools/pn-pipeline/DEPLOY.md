# Deploying the Platinum Notes pipeline to the Windows Server

A step-by-step runbook for the **first deployment**: Windows Server box, real Download
Server, real `/completed` holding several thousand tracks.

`README.md` is the reference for what each command does. This file is the order to do
them in, with what to check after each one. Work top to bottom; every step is either a
command with an expected result, or a decision.

---

## What is already proven, and what this run is testing

The pipeline had a full live run on the dev box on 2026-08-21 — 3 albums, 3 artists, real
audio, real Platinum Notes — and every phase from Assemble to Housekeep behaved. **160
Pester tests pass.** So the phase machine, the manifest resume, the ADD FOLDER enqueue and
the output-settling logic are not what you are testing here.

Assemble has since been changed to bounded enumeration — it descends one artist at a time
and stops when the batch is full, instead of walking the whole of `/completed` first — and
the quiet period was removed with it.

**Pull and Ship transfer in parallel** since 2.4.0 — `TransferWorkers` SFTP sessions at a
time, default 8. WinSCP's .NET assembly has no parallel-transfer option and a `Session` is
not thread-safe, so concurrency means several Sessions. Measured on the deployment link:
200MB took **40.0s through one session (5.0 MB/s) and 8.5s through eight (23.4 MB/s)** — a
single stream simply does not fill that pipe. `Measure-PnTransfer.ps1` is the probe; on a
link that a single stream already saturates it buys nothing, so measure before tuning.

Only the byte movement is concurrent. Attempt counters, quarantine, the remote delete,
manifest status and the log all stay sequential — they append to shared files and rewrite
`manifest.json`, which concurrent writers would corrupt.

### One session per loop, not per call

A single number is the point of everything in 2.7.0 and 2.8.0. A 180-album batch across
~120 artists used to open roughly **660 SSH sessions**; it now opens about **18**. Every one
of those was a `winscp.com` process here and a fresh `sshd` child, an authentication and a
log line on the Download Server.

| Where | Sessions before | Now | Since |
|---|---|---|---|
| Assemble's enumeration — `ListUnitAlbums` per top-level entry scanned | ~120 | 1 (or **0** on the fast path, which shares Pull's) | 2.7.0 |
| Pull's transfer — one per album inside the worker pool | 180 | `TransferWorkers` (8) | 2.8.0 |
| Pull's delete — `RemoveRemoteAlbum` per album, sequential, on the watcher's thread | 180 | 1 | 2.7.0 |
| Ship — one per album inside the worker pool | 180 | `TransferWorkers` (8) | 2.8.0 |
| The empty-directory sweep | 1 | 1 | 2.6.0 |

**Measured against a real server** (store5, 2026-08-26, an isolated `/tmp` fixture of 82
albums in 41 top-level entries, 404 files). Session open on that link cost **1.93s**, a
directory listing **0.23s**:

| | Old | Now | |
|---|---|---|---|
| Assemble | 42 sessions, **113.5s** | 1 session, **3.8s** | **30x**, via `find` |
| Assemble, walk fallback only | 42 sessions, 113.5s | 1 session, **32.6s** | 3.5x, from the pin alone |
| Pull transfer | 82 sessions, **52.6s** | 8 sessions, **20.2s** | 2.6x |
| Pull delete | 82 sessions, ~235s | 1 session, **2.2s** | **34x**, via one `rm -rf` per 40 |
| Empty-directory sweep | 1 session, **32.0s** | 1 session, **3.7s** | one `find -empty -delete` |

Both enumeration routes were checked album for album: 82 albums, identical track counts and
byte sizes, the bracketed name and the flat album intact, the audio-free directory correctly
excluded. A full batch — assemble, pull, delete, sweep, ship — ran end to end in **56s**,
down from 125s, with every file arriving intact at the far end.

> **The transfers are now the batch.** Of that 56s, ~39s is the bytes moving in Pull and
> Ship and everything else is under 10s put together. What is left to tune is throughput,
> not round trips — `Measure-PnTransfer.ps1` is the probe, and `TransferWorkers` the dial.

### Album names Windows cannot represent

The source is Linux; `PnInputDir` is Windows. `:` and `?` are ordinary in album titles and
`|` turns up in artist names, and Windows can represent none of them — there is simply no
local path for such an album. **Selection drops them** (`Test-PnStageableRelPath`), so they
never enter a manifest, and Assemble logs a WARN naming them plus one alert, on change
rather than every poll. The only real fix is renaming at the source, which is a human
decision. Watch for:

```
WARN  assemble  1 album(s) cannot be staged on Windows and were skipped: AC|DC\Back in Black
```

Three separate places used `[IO.Path]` on these **remote** keys and threw *"Illegal
characters in path"* on them: the remote walk, `ListAlbums`, and the empty-directory sweep.
The sweep's was the nastiest — the phase's best-effort `catch` swallowed it, so the whole
sweep was silently lost and the source refilled with the empty artist directories the sweep
exists to remove. Remote keys join with `Join-PnRelPath`; `[IO.Path]` is for local paths
only, and every one of these was found by running a real batch rather than by reading code.

Three mechanisms, in the order they run:

1. **The scan pin.** Every seam method that gets called in a loop uses the session pinned by
   `BeginSourceScan`/`EndSourceScan` when there is one, and opens its own when there is not.
   Assemble's enumeration, Pull's delete loop and the sweep each bracket themselves.
   **Do not nest the brackets** — the inner `EndSourceScan` closes the session the outer scope
   is still holding.

2. **One command instead of the walk.** Assemble asks the source for a whole-source
   inventory in a single command — `find` tags each file audio or not and `awk` sums per
   directory, so one line comes back **per album, not per file** (`Get-PnSourceInventoryCommand`).
   That replaces a walk that cost ~0.83s per directory, and because it returns the whole
   picture rather than a prefix of it, **batches go back to oldest-first** — the ordering the
   bounded walk had to trade away in 2.6.0.

   The summing is server-side because the transport, not the server, was the cost. Measured
   at 3,000 albums / 30,000 files: the server did the find in **2.5s** and WinSCP then spent
   **77s** posting 2.05 MB back, because `ExecuteCommand` moves output at roughly 27 KB/s.
   Aggregated the same answer is 0.19 MB and 2.0s, and the whole selection went from 94s
   to 11s.

   It answers with **sentinels, never exit codes** — `PN_OK` last (so a truncated reply is
   detectable), `PN_NO_ROOT` if the source directory is not there. Both were forced by
   measurement: a pipeline exits with the status of its *last* command so `awk` masks a
   failed `find`, and WinSCP reported `ExitCode 0` even for an explicit `exit 9`. Without
   that, an unmounted source reads as an *empty* one and Assemble sits idle against it.
   **Never put `exit` in one of these commands** — it closes the shell channel, and the next
   `ExecuteCommand` on that session throws "Session has unexpectedly closed", which on the
   pinned scan session would take Pull's delete loop with it.

   It is not always possible: an SFTP-only chroot has no shell and a non-GNU `find` has no
   `-printf`. So the walk is still there underneath, and Assemble logs which route it took —
   `read the source in one command (find)` or `walked the source directory by directory`.
   **Check that line after any change to the server.** A silent fall back to the walk is
   worth minutes a batch and hundreds of round trips, and nothing else would tell you.

   A `find` that ran and failed is remembered for the life of the watcher so it is not
   re-attempted every poll. Two things it is careful to distinguish, both found by running
   this against a real server rather than by reading it:

   - **A missing `CompletedPath` looks identical to an incapable server** — both exit
     non-zero with no output. Before blaming the server it runs one capability probe
     (`find /dev/null -maxdepth 0 -printf …`); if `find` itself is fine, the verdict is not
     cached and the next tick tries again, so an unmounted volume cannot permanently demote
     a healthy server to the walk.
   - **A connection error is never cached**, because an outage and a missing exec channel
     are indistinguishable from here.

   The separator in that `-printf` is a `|` and **not a tab**. A tab does not survive
   `ExecuteCommand` — it arrives as a space, every line fails to parse, and the result is a
   healthy-looking inventory of zero albums, which reads downstream as "the source is empty"
   and sends Assemble idle for ever. Unit tests cannot see this: they feed the parser text
   directly and never cross the transport.

3. **One command deletes the batch.** Pull removes each album from the source once its
   bytes are safely local. That was one `RemoveFiles` plus one `FileExists` per album —
   0.93s each, 76.6s for 82 albums against 20.2s of actual transfer, and the slowest thing
   Pull did. It is now one `rm -rf` per 40 albums, with a verification loop in the same
   command: **2.2s for the same 82**.

   This one is `rm -rf` on a remote server built from manifest paths, so read
   `Test-PnSafeRelPath` before touching it. Quoting is not the protection — a correctly
   quoted `../../etc` is still `../../etc`. Every key is checked *before* any command is
   composed and **one bad key sends the whole batch down the per-album path**; an empty key
   is rejected outright because it would name the source root itself. Verdicts come back by
   **index**, never by parsing the path out of the reply, because an album name can contain
   the separator or a newline. Anything the reply does not cover is re-checked one album at
   a time: a missing verdict counts as *not deleted*, which costs a redundant cycle, where
   the opposite loses the album silently.

   The delete also now runs **before** the bookkeeping loop rather than inside it. That loop
   returns early when an album failed to pull, and anything not yet deleted when it did was
   stranded for good — the next attempt found it already in `PnInputDir`, reconciled it, and
   so never considered it for deletion again. With the failure on the *first* album the old
   code deleted nothing at all.

4. **One command sweeps the empty directories too.** `find -type d -empty -delete` reclaims
   the shells a pull leaves behind: 32.0s to 3.7s. `-delete` implies `-depth`, so children
   are visited before parents and a nested shell collapses bottom-up in a *single* pass —
   the album directory goes, the artist directory above it then reads as empty and goes too.
   Verified three deep against a real server.

   It is deliberately **wider** than the walk it replaces. The walk descended an unconsumed
   entry only while everything in it was a directory and abandoned at the first file, so an
   empty directory sitting beside a live album survived until that artist was consumed. That
   narrowness existed purely to bound round trips and one command has none to bound, so
   `DeepRoots` is irrelevant on this path. A directory holding only a hidden file is still
   *not* empty and still survives — checked explicitly, because deleting one would take a
   real `.nfo` with it.

5. **Workers hold their session.** The pool used to submit one runspace job per album, each
   opening and closing its own session. It now starts `TransferWorkers` long-lived workers
   over a shared queue, one session each, for the whole batch. Eight workers move eight
   albums or eight hundred on eight sessions — so raising `TransferWorkers` now costs
   sessions in proportion to the *pool*, not to the batch.

   Two consequences worth knowing. A worker holding one session for a whole batch makes a
   *dead* session expensive, so a worker rebuilds its session after any failure and steps
   aside if it cannot, leaving its items for a worker that still has one; anything nobody
   could take comes back as a failed result rather than as no result at all. And items are
   now taken **largest first**, because the tail of a batch was otherwise one big album
   transferring alone at 5.0 MB/s while seven workers sat idle.

**The WinSCP transfer is no longer unproven.** On 2026-08-23 the whole phase machine ran
against a real SFTP server (an isolated fixture on `store5`) with the mock worker: Assemble,
Pull, Stage, Process, Collect, Ship and Housekeep, twice over. It exercised a multi-album
artist, an album named `Album One [2019]`, a flat album with audio directly in the top-level
entry, and a non-audio `cover.jpg` riding along. `/completed` drained; `/music_download`
received every album with its structure intact. `scan-hostkey`, `ListUnitNames`,
`ListUnitAlbums`, `ListAlbums`, `PullAlbum`, `PushAlbum`, `RemoveRemoteAlbum` and
`Get-PnBoundedBatchUnit` all ran against that server.

That run found two real defects, both now fixed — see **2.1.3** in the troubleshooting table.

What remains unproven is only the Platinum Notes half:

| Unproven | Why it matters | Closed by |
| --- | --- | --- |
| **ADD FOLDER on a non-C: path** | `BFFM_SETSELECTION` is verified for a deep temp path, but only on C:. A `D:` staging tree is expected to work, not known to. **Retired if you follow step 5**, which now puts `PnInputDir` on `C:` for the MAX_PATH budget. | Step 10 |
| **This machine's window geometry** | The START and ADD FOLDER click points are computed from the window edges and DPI. A missed click looks exactly like Platinum Notes failing. | Steps 10 and 12 |
| **The real PN worker end to end** | The server run used the mock worker. Platinum Notes itself has only ever run on the dev box. | Steps 10 and 12 |

### What still needs running

Because the WinSCP seam is proven, three checks have been dropped or downgraded. They are
marked in place; this is the summary.

| Step | | Cost |
| --- | --- | --- |
| 1–6 | Code, PowerShell/Pester, Platinum Notes, its settings, directories, WinSCP + config | your machine only |
| 7(a) (b) (c) | `status`, PN-settings preflight, ntfy | seconds each |
| 7(d) `scan-hostkey` | **Skip** with a `DownloadSession` config | — |
| 8 census | Replaced by one `ssh` command; the full walk is now optional | seconds |
| 8b | **Keep** — the only exercise of *your* server with the current code | ~3 min |
| 9 | **Keep** — your SSH user's write and mkdir rights on `/music_download` | ~30 s |
| 16 first | **Do the session work BEFORE step 10.** A disconnected or minimised RDP session has no rendering desktop and every click lands nowhere | — |
| 10 | **Keep — the one to take care over.** Nothing about your desktop is proven | ~10 min |
| 11 rehearsal | **Skip** — superseded by the real-server run | — |
| 14 | **Skip** — settled: PN tags the output only, so `retry` is safe | — |
| 12, 13, 15, 16 | First batch, verification, throttle, session | the point of all this |

The code is proven; **your environment is not**. Connectivity, credentials, permissions and
window geometry are exactly what steps 7 to 10 exist to establish, and none of them transfer
from anyone else's machine.

> **The one irreversible thing.** Pull deletes each album from `/completed` as soon as the
> copy verifies, and that delete is what stops Assemble re-discovering it. There is no
> undo and no server-side copy. You have chosen to run straight at the real `/completed`,
> so **step 12 deliberately makes the first real batch one artist**, which keeps the blast
> radius to a single unit until the WinSCP seam has proven itself once.

---

## Step 1 — Get the code onto the server

The module is self-contained — it needs `PnPipeline.psd1`, `PnPipeline.psm1`, `Private\`,
`Public\`, `tests\`, `pn-pipeline.ps1` and `config.example.psd1`, and nothing else from the
seekr repo. Eight standalone helper scripts sit alongside them and are used by the steps
below — `Register-PnScheduledTask.ps1` (step 15), `Set-PnUnattendedDesktop.ps1`,
`Test-PnUnattendedDesktop.ps1`, `Reconnect-PnConsole.ps1` and
`Register-PnReconnectTask.ps1` (step 16), `pn-control.ps1` (day-to-day start/stop),
`pn-report.ps1` (what has been retired) and `Measure-PnTransfer.ps1`. None of them is dot-sourced by the module; only `Private\` and
`Public\` are. Copy the `tools\pn-pipeline`
folder across to:

```
C:\Users\Administrator\Desktop\pn-pipeline
```

**Every command in this guide assumes that is the working directory:**

```powershell
cd C:\Users\Administrator\Desktop\pn-pipeline
```

You should see `PnPipeline.psd1` and `pn-pipeline.ps1` sitting directly in it. If you would
rather clone the whole repo so updates are a `git pull`, clone it and then `cd` into its
`tools\pn-pipeline` — everything below works unchanged from there.

Copy it however you like — RDP clipboard drag-and-drop, a mapped drive, `scp`, or a clone.
The path above is the Administrator profile's Desktop, so **log on as the account that will
run the pipeline** and put it there as that account. Whichever account this is, it is the
one that must be logged on for step 16.

**Unblock the files and allow scripts to run.** A folder that arrived over RDP, a share or a
browser carries the Mark of the Web on every file, and a fresh Windows Server refuses to run
unsigned scripts at all. Both failures happen at the *first* `.\pn-pipeline.ps1` call and
neither error mentions the real cause:

```powershell
Get-ChildItem -Recurse | Unblock-File
Get-ExecutionPolicy -Scope CurrentUser
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned -Force
```

`RemoteSigned` is enough — the scripts are local and now unblocked. If Group Policy pins the
machine policy and `Set-ExecutionPolicy` is overridden, run everything through
`powershell.exe -ExecutionPolicy Bypass -File .\pn-pipeline.ps1 <command>` instead. The
step 15 scheduled task already carries `-ExecutionPolicy Bypass` unconditionally, so it
needs nothing extra either way.

> The `Root` you set at step 5 is the pipeline's **state** directory (`batches\`, `failed\`,
> `state\`, `logs\`) and must be a different path from this one. Pointing `Root` at the code
> folder buries the working directories in among the module files.

### A convention used throughout

Any block below that starts `& (Get-Module PnPipeline)` reaches inside the module, because
only `Start-PnPipeline` and `Invoke-PnCommand` are exported. **That requires
`Import-Module .\PnPipeline.psd1 -Force` to have run in the current session** — it is shown
where a step first needs it, but if you open a new PowerShell window, run it again. The
`"$PWD\config.psd1"` argument likewise assumes you are still in the base directory.

`.\pn-pipeline.ps1` needs neither — it imports the module itself.

## Step 2 — PowerShell and Pester

**Windows PowerShell 5.1 only.** Not `pwsh`. The two hosts have separate module paths and
the module targets 5.1.

```powershell
$PSVersionTable.PSVersion          # expect 5.1.x
```

Installing Pester needs the PowerShell Gallery, and a stock Windows Server reaches it over
TLS 1.0 by default, which the Gallery refuses. The symptom is an unhelpful
"Unable to resolve package source". Set the protocol for this session, and accept the NuGet
provider prompt when it appears:

```powershell
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
Install-Module Pester -Force -SkipPublisherCheck -Scope CurrentUser
```

`-SkipPublisherCheck` is required — Windows ships a Microsoft-signed Pester 3.4.0 and the
install is refused without it. **This step is the only one that needs internet access from
the server**; if the box has none, skip the tests and rely on the dev-box run, but know that
you are then trusting the copy arrived intact.

Then confirm the code is intact on this box. Import Pester 5 explicitly — the bundled 3.4.0
also answers to `Invoke-Pester` and would fail every test with syntax errors that look like
broken code:

```powershell
powershell.exe -NoProfile -Command "Import-Module Pester -MinimumVersion 5.0; Invoke-Pester .\tests"
```

**Expect `Tests Passed: 160, Failed: 0`.** These need no Platinum Notes, no desktop and no
network. A failure here means stop and fix; nothing downstream is worth doing.

### Replacing an existing copy

Only `config.psd1` is yours — everything else in the folder is replaceable, and all pipeline
state lives under `Root`, on a different path entirely, so it is untouched by a code swap.
Nothing needs migrating: the required config keys are unchanged, and `State.ps1` — the
attempt counters and the `enabled` / `drain` flags — did not change.

```powershell
.\pn-pipeline.ps1 status          # Enabled False, and no active BatchId, before you swap
.\pn-pipeline.ps1 disable
```

Then, from a **fresh PowerShell window** (an old one still holds the previously imported
module):

```powershell
Rename-Item C:\Users\Administrator\Desktop\pn-pipeline pn-pipeline.old
# copy the new folder into place, then:
cd C:\Users\Administrator\Desktop\pn-pipeline
Copy-Item ..\pn-pipeline.old\config.psd1 .
Get-ChildItem -Recurse | Unblock-File
Import-Module .\PnPipeline.psd1 -Force
(Get-Module PnPipeline).Version   # expect 2.23.0
```

Three things that bite:

- **`Unblock-File` again.** Execution policy is per-user and already set, but the Mark of
  the Web is per *file* — every newly copied file carries it.
- **Replace the folder, do not merge into it.** `PnPipeline.psm1` dot-sources *every*
  `.ps1` under `Private\` and `Public\`, so any stale file left behind is still loaded.
- **Do not swap mid-batch.** `status` must show no active `BatchId`. The manifest format is
  unchanged so a resume would work, but there is no reason to find out during a live batch.

**The one exception to that last rule** is a swap whose whole purpose is to unstick a
stalled batch — 2.16.0 over the batch it stopped, on 2026-08-26, is the case it was
written for. It is safe when the watcher is not running (`status` shows `NOT RUNNING`,
which a crashed watcher does) and the manifest format has not changed between the two
versions. Nothing in `Root` is touched by the swap, so the batch resumes at the phase it
recorded. Verify the version above before starting the watcher, not after: a swap that
silently did not take looks exactly like the fix not working.

Keep `pn-pipeline.old` until the first batch on the new code completes, then delete it.

### Survey what the earlier steps left behind

No diagnostic in this guide caches anything **in the module folder** — step 8 keeps its
inventory in `$PnAlbums`, which is a variable in your PowerShell session and dies with the
window. But steps 7 through 11 do leave state in four other places, and a swapped code folder
does not clear any of it:

```powershell
Import-Module .\PnPipeline.psd1 -Force
"module version   : $((Get-Module PnPipeline).Version)"
& (Get-Module PnPipeline) {
    param($p)
    $c = Get-PnConfig -Path $p
    "enabled flag     : $(Test-Path -LiteralPath ([IO.Path]::Combine($c.StateDir,'enabled')))"
    "drain flag       : $(Test-Path -LiteralPath ([IO.Path]::Combine($c.StateDir,'drain')))"

    $att = @(Get-ChildItem -LiteralPath $c.StateDir -Filter 'attempts-*.psd1' -ErrorAction SilentlyContinue)
    "attempt counters : $($att.Count)"
    $att | ForEach-Object { "     $($_.Name)" }

    $m = Get-PnActiveManifest -Config $c
    if ($null -eq $m) { "active batch     : none" }
    else { "active batch     : $($m.BatchId) at phase '$($m.Phase)'   <-- WOULD BE RESUMED" }

    "PnInputDir       : $(@(Get-ChildItem -LiteralPath $c.PnInputDir  -Force -ErrorAction SilentlyContinue).Count) item(s)   <-- must be 0"
    "PnOutputDir      : $(@(Get-ChildItem -LiteralPath $c.PnOutputDir -Force -ErrorAction SilentlyContinue).Count) item(s)   <-- must be 0"
    "failed entries   : $(@(Get-ChildItem -LiteralPath $c.FailedDir -Directory -ErrorAction SilentlyContinue).Count)"
    "BatchTargetTracks: $($c.BatchTargetTracks)"
    foreach ($k in @('LocalCompletedRoot','LocalMusicDownloadRoot')) {
        if (-not [string]::IsNullOrWhiteSpace([string]$c[$k])) { "leftover key     : $k = $($c[$k])" }
    }
} "$PWD\config.psd1"
```

| Line | Wanted | If not |
| --- | --- | --- |
| `module version` | `2.1.0` | Stale folder, or an old session still holding the previous import |
| `active batch` | `none` | **The serious one — see below** |
| `attempt counters` | `0` | A stale counter silently excludes that album from every Assemble. Delete the file, or clear it with `retry -Album`. Since 2.21.0 each counter records the `Release` (track count + bytes) it belongs to, so a *different* release arriving at the same `Artist\Album` is no longer capped by its predecessor — but the same one still is, which is the point |
| `PnInputDir` / `PnOutputDir` | `0` items | Step 10's `ProbeArtist` trees or step 11's rehearsal. Leftovers in `PnInputDir` join the first real batch via ADD FOLDER; leftovers in `PnOutputDir` get quarantined as orphaned output |
| `enabled flag` | `False` until you mean it | Step 11 enabled it and never disabled it |
| `leftover key` | absent | Harmless with the WinSCP transfer, which ignores them, but step 11 said to remove them |

> **An active batch left at a non-`done` phase is resumed, not replaced.** If step 11's
> rehearsal left a manifest behind, the watcher picks it up on the next tick and tries to Pull
> `Rehearsal A\Album One` — **through the WinSCP transfer, from the real server**, where that
> path does not exist. Every pull fails, the attempt counters climb, and the albums are
> quarantined by record. It looks exactly like a broken pipeline and is not one. Delete the
> stale batch directory under `Root\batches\` before going near step 12.

Two more places nothing on this machine will clean up for you:

- `/music_download/ZZ_PnProbe` **on the server**, from step 9. Delete it or beets imports it.
- `C:\pn-rehearsal` and `%TEMP%\pnprobe *`, from steps 11 and 9.

## Step 3 — Install and open Platinum Notes 10

1. Install it **as the same account** that will run the pipeline, and **launch it once by
   hand and license it.** The pipeline never enters a licence key or dismisses a first-run
   dialog; a modal sitting on top of the main window is a guaranteed missed click, and the
   pipeline cannot tell that from Platinum Notes failing.
2. Find the executable — it installs per-user, so the path contains the account name and
   will not match the dev box's:

   ```powershell
   Get-ChildItem "$env:LOCALAPPDATA\Programs" -Recurse -Filter 'Platinum Notes.exe' |
       Select-Object -ExpandProperty FullName
   ```

   Expect something like
   `C:\Users\Administrator\AppData\Local\Programs\Mixed In Key\Platinum Notes 10\Platinum Notes.exe`.
   That exact string goes in the config as `PnExePath`. If it returns nothing, check
   `C:\Program Files` and `C:\Program Files (x86)` too.

## Step 4 — Set the three load-bearing Platinum Notes settings

In Platinum Notes' own **Personalize** tab:

| PN setting | Required value | What breaks otherwise |
| --- | --- | --- |
| Output folder | exactly your `PnOutputDir` | Collect looks in an empty directory and stops the whole pipeline |
| Mirror input folder structure | **on** | outputs land flat; two albums each holding `01 track.flac` produce **one** file |
| Same folder as input | **off** | output is written beside the input and never reaches `PnOutputDir` |

Every one of these fails *silently at runtime*, a batch at a time, which is why step 7
checks them before anything moves.

Platinum Notes has **no input-folder setting**. `PnInputDir` is the pipeline's own staging
directory and can be any path. Only `PnOutputDir` has to agree with the application.

**Close Platinum Notes after changing them.** These live in a .NET `user.config` that is
written when the application exits, and step 7(b) reads that file. Checking before PN has
flushed it reports the *old* values, or `Checked: False` if the file does not exist yet.

## Step 5 — Choose the working directories, and understand what owns them

Pick three paths and put them in the config as `Root`, `PnInputDir`, `PnOutputDir`. Unless
you have a reason to differ, use the values `config.example.psd1` already carries:

| Key | Value | What it is |
| --- | --- | --- |
| `Root` | `D:\pn-pipeline` | State: `batches\`, `failed\`, `state\`, `logs\`. **Not** the code folder from step 1 |
| `PnInputDir` | `C:\pn\in` | The pipeline's staging tree; handed to ADD FOLDER |
| `PnOutputDir` | `C:\pn\out` | Must equal Platinum Notes' own output folder from step 4 |

> **KEEP THE TWO STAGING PATHS SHORT, and this is not cosmetic.** Platinum Notes silently
> skips any track whose mastered path reaches MAX_PATH (260 characters), raising nothing
> against the album — measured across five months of its own error log, 882 of 882
> not-found paths were ≥ 260 and the shortest was exactly 260, over **130 albums**. The
> root is the only part of that budget you control: `C:\Users\Administrator\Desktop\2process\`
> spends 40 characters before a single artist name; `C:\pn\in` spends 9. Stage refuses such
> an album up front and names the track — see the MAX_PATH section of `README.md`.

`Root` does not have to share a volume with the staging pair, and since 2.23.0 the headroom
check no longer assumes it does (see below).

> **`PnInputDir` and `PnOutputDir` must be dedicated to this pipeline and nothing else.**
> Housekeep deletes *everything* under both at the end of every batch — it does not delete
> only what the batch put there. Stage additionally quarantines anything it finds in
> `PnOutputDir` at the start of a batch into `failed\orphaned-output-<timestamp>\`. If you
> already use `D:\processed` for hand-run Platinum Notes work, give the pipeline a
> different folder.

**Disk headroom.** Input and output coexist until Housekeep, so a batch needs room on both
staging volumes at once. Since 2.23.0 Assemble measures the volumes of **`PnInputDir` and
`PnOutputDir`**, summing what will land on each; since 2.29.0 it charges input `1 x` and
output **`OutputSizeRatio` x** rather than a full copy each. Sharing a drive asks for
`(1 + ratio) x batch bytes + DiskMarginGB` on it, splitting them asks for `1x + margin` and
`ratio x + margin` respectively.

It measured **`Root`'s** drive before 2.23.0, which was right only while the example put all
three on one volume. Moving the staging pair to `C:` for the MAX_PATH budget while `Root`
stayed on `D:` left it reporting on a disk that receives none of the batch. `Root` is still
not sized — it holds manifests, state and logs, which are negligible, plus `failed\`, which
is not predictable from the batch about to run. (Since 2.29.0 `failed\` is at least
*bounded*, by the condemned sweep — see the upgrade section below — but it is still not
predicted here.)

`OutputSizeRatio` defaults to **1.0**, which is exactly the pre-2.29.0 arithmetic, so
upgrading changes nothing until you set it.

**The conversion ratio is measured, not estimated.** Driving real albums through real
Platinum Notes on 2026-09-12, output format MP3 320:

| Conversion | Input bytes | Output bytes | Ratio |
|---|---|---|---|
| FLAC → MP3 320 | 59,951,927 | 22,314,913 | **0.372** |
| MP3 320 → MP3 320 | 20,316,546 | 20,298,830 | **0.999** |

At the ~80/20 mix this deployment sees, that blends to **0.50**. **0.55** is the
recommended setting: above the measured blend, and far below the 1.0 default.

Set it *below* your real blend, never above — reading it too low fills the volume
mid-batch, and Platinum Notes' own temporary `.wav` intermediates are not modelled
here at all. `DiskMarginGB` is what absorbs them, so leave it at `10` on a box that sets a
ratio. A library that is already mostly MP3 sits near 1.0, where this key buys little.

At the figures measured on this deployment on 2026-09-11 — ~151 GB free on a shared `C:`,
`DiskMarginGB = 10`:

| `OutputSizeRatio` | ceiling | approx tracks |
|---|---|---|
| 1.0 (the default, and the pre-2.29.0 behaviour) | 70 GB | ~2,900 |
| 0.55 (recommended) | 91 GB | ~3,700 |
| 0.4 (FLAC → MP3 only) | 100 GB | ~4,100 |

With the defaults `BatchMaxGB = 60`, `DiskMarginGB = 2` and `OutputSizeRatio = 1.0`, and
both staging trees on one drive, a full-size batch needs `(60 x 2) + 2` = **122 GB free**
on that drive before it will assemble — and if that drive is `C:`, remember Windows,
Platinum Notes' own temp `.wav` intermediates and everything else are sharing it. Size
`BatchMaxGB` to the volume: whatever free space you have, `BatchMaxGB` must be no more than
`(free - DiskMarginGB) / (1 + OutputSizeRatio)` when the two staging trees share a drive.

Assemble degrades rather than failing — it drops whole units off the tail of the batch until
what remains fits, and only refuses outright when a single unit will not fit. Step 8b reports
this answer for your real data before you rely on it.

### Upgrading to 2.29.0 — the first run against an existing `failed\`

There is no migration. On the first run after deploying:

- Every existing `failed\` entry has no `verdict.json`, so it is read conservatively —
  not permanent, and counted as **one** quarantine, because the entry's own existence is
  the record of one. With the default `MaxQuarantineAttempts = 2` each one is therefore
  offered **exactly one** retry pass. Whatever fails again is condemned and swept on the
  following Housekeep.
- **That first pass will be large if the residue is large**, and the `retry` source is
  offered ahead of the download stacks, so a run with a big residue delays new downloads
  by a batch or two. That is the intended priority — clearing the residue is what frees
  the disk that sizes every batch — but decide it deliberately.
- **To condemn the existing residue without re-processing any of it**, set
  `MaxQuarantineAttempts = 1` for the first run. One quarantine is already on the record
  for every existing entry, so nothing is offered and the first Housekeep sweeps the lot.
  Put it back to `2` afterwards.

Check what you are about to do before you decide:

```powershell
# How much is in failed\, and how much it is holding
Get-ChildItem C:\pn-pipeline\failed -Directory |
    ForEach-Object { [PSCustomObject]@{
        Name = $_.Name
        GB = [math]::Round((Get-ChildItem $_.FullName -Recurse -File |
                            Measure-Object Length -Sum).Sum / 1GB, 2) } } |
    Sort-Object GB -Descending
```

`OutputSizeRatio` stays at `1.0` until you set it, so batch sizing is unchanged until you
opt in. Set that in the same edit if you are sizing the volume — see the disk headroom
section above.

Once the sweep has run, `failed\` is **bounded** for the first time: every entry either
leaves through a successful retry or is condemned and deleted. Since `FailedDir` hangs off
`Root` — `C:` on this deployment, the same volume that constrains every batch — that is
worth a GB check on the second or third day to see where it settles.

> **Know what "condemned" costs before the first sweep runs.** There is no retention window
> anywhere: nothing in `failed\` is kept on a timer, and an album is either processed or
> deleted with the route to deletion running through its retries. Pull removes an album
> from its source the moment the local copy verifies, so a condemned entry is **the only
> copy in existence** and the `WARN` line naming it is the only record that will remain.
> If a run condemns more than you expected, the log has every one by path and reason.
>
> MAX_PATH quarantines are deleted on their *first* quarantine with no retries at all,
> because the path length does not change between runs and retrying would only burn
> `MaxQuarantineAttempts` full Platinum Notes passes to fail identically. If you have
> long-named albums you care about, raise `MaxOutputPathLength` or shorten `PnOutputDir`
> **before** deploying, not after.

## Step 6 — Install WinSCP and write `config.psd1`

Install WinSCP including the **.NET assembly** (`WinSCPnet.dll`). The usual locations are
probed automatically; set `WinScpDllPath` only if yours is elsewhere.

```powershell
Copy-Item .\config.example.psd1 .\config.psd1
notepad .\config.psd1
```

Fill in every key. Notes on the ones that bite:

- **`CompletedPath` / `MusicDownloadPath`** are absolute paths **on the server**, and both
  live on the same host — one connection serves both directions.
- **`SshKeyPath`** — WinSCP reads PuTTY `.ppk` natively, and OpenSSH private keys from
  WinSCP 5.19 onward. Convert with PuTTYgen if yours is older. A key is strongly preferred:
  `SshPassword` sits in this file in clear text.
- **`SshHostKeyFingerprint`** — leave the `CHANGE-ME` placeholder for now; step 7 fills it.
- **`NtfyUrl`** is a *required* key. Config load fails without it.
- Leave `LocalCompletedRoot` / `LocalMusicDownloadRoot` out — they are only for the Local
  transfer seam.
- **If Seekr runs more than one download stack**, the keys above are not the whole config —
  see **A fleet** below, after the parse check.

`config.psd1` is gitignored, so your credentials will not follow a `git add .` into the
repo. Do not move it somewhere that is not.

**Confirm the file still parses before going further.** It is a PowerShell data file, and a
stray quote or a Windows path with an unescaped character gives an error at step 7 that
points at the loader rather than at your typo:

```powershell
Import-PowerShellDataFile .\config.psd1
```

It should echo back every key you set.

### A fleet — when albums come from more than one download stack

**Skip this if you have one download server.** The keys above are then the whole config and
nothing here applies.

`config.psd1` has three shapes, and the loader picks between them by what you wrote
(`Private\Config.ps1`, `Resolve-PnSourceTopology`):

| Shape | You write | PN does |
| --- | --- | --- |
| **Single-host** | the keys above, no `Sources`, no `Destination` | Synthesises one source called `default` that shares its host with the destination. This is what every deployment before the fleet was, and it still works untouched. |
| **Registry-driven** | `SeekrUrl` + `Destination` + a top-level `CompletedPath` | Reads `GET /downloader/workers` before every Assemble and builds the whole source list from it. **This is the one you want for a fleet.** |
| **Explicit multi-source** | a hand-written `Sources` inventory + `Destination`, no `SeekrUrl` | Uses exactly the stacks you listed. Never contacts Seekr. |

**Prefer registry-driven.** Each download stack registers itself with Seekr on startup and
de-registers on shutdown, so standing a stack up or taking it down is `docker compose up -d`
/ `docker compose down` and **nothing in this file changes**. The explicit inventory exists
for a deployment with no Seekr to ask.

Add these to the config you have just written:

```powershell
    # --- The fleet ---------------------------------------------------------
    SeekrUrl            = 'http://100.64.10.10:8001'
    SeekrApiKey         = 'the same key the download stacks use'
    # SeekrTimeoutSeconds = 10        # optional; this is the default

    # Where albums ship TO. Required as soon as there is more than one source,
    # because the destination is no longer implied by "the connection".
    Destination = @{
        SshHost               = 'store.tailnet.example'
        SshHostKeyFingerprint = 'ssh-ed25519 255 SHA256:CHANGE-ME'
        MusicDownloadPath     = '/music_download'
    }
```

Keep `CompletedPath` at the top level — under a fleet it stops being a single-host leftover
and becomes the path **every** stack inherits. Keep `SshUser`, `SshKeyPath`, `SshPort` and
the rest there too: sources and destination both inherit them, which is the "written once"
part of this design.

Per stack, PN derives the rest and stores none of it:

| Fact | Where it comes from |
| --- | --- |
| `Name` | the stack's `worker_name` — and it is load-bearing: it goes on every manifest album, picks the connection a pull uses, and scopes the staging directory |
| `SshHost` | the host component of the row's `base_url` |
| `SshHostKeyFingerprint` | `[Seekr] ssh_host_key_fingerprint` in **that stack's** `config.ini`, sent to Seekr at check-in |
| `CompletedPath` | the top-level one, inherited by every stack |
| everything else | the shared SSH settings above |

**Four things bite here.** Each one loads cleanly and fails later:

1. **`MusicDownloadPath` must be *on* the `Destination` block.** It is not a connection key,
   so unlike `SshUser` or `SshKeyPath` it is **not inherited** from the top level. Writing
   `Destination = @{ SshHost = '...' }` and leaving the path above throws
   `Destination is missing MusicDownloadPath.` at load — which is the good case.
2. **`Destination` *does* inherit `SshHostKeyFingerprint`.** It inherits every connection
   key it does not state, and the top-level fingerprint is the one you scanned in step 7(d)
   for whatever `SshHost` names. If your destination is a **different host** from that, and
   the block does not state its own fingerprint, it silently gets the wrong one and every
   Ship fails host-key verification. Sources are immune — they overwrite theirs from the
   registry row before inheriting — but `Destination` has no such guard. **State it
   explicitly**, as the block above does.
3. **A top-level `CompletedPath` is mandatory once `SeekrUrl` is set**, and it throws with
   that reason. Every registry-derived stack inherits it and there is no per-stack block
   left to carry it, so a fleet without it would gather nothing, on every stack, for ever.
4. **`SeekrApiKey` is not validated, but you need it.** `GET /downloader/workers` is gated
   by `SEEKR_API_KEY`. Without the key the read 403s, PN falls back to
   `state\fleet-cache.json`, and on a first-ever start there is no cache — so it reports no
   fleet rather than inventing one, and gathers nothing.

**`Sources` under a fleet is an override list, not an inventory.** It is normally absent. It
is not a switch and not a filter: an entry for a stack Seekr does not report produces no
source at all, because the registry decides membership and this only decides details. Use it
only where deriving `SshHost` from `base_url` is wrong — a stack whose Soularr sits behind a
reverse proxy, say:

```powershell
    # Sources = @( @{ Name = 'stack1'; SshHost = 'behind-a-proxy.tailnet.example' } )
```

Overrides are deliberately **not** inherited into: an inherited `SshHostKeyFingerprint`
would silently beat the row's own host key, which is the one value the registry exists to
carry.

**Getting a stack's fingerprint.** Each stack declares its own host key to Seekr, and a
stack with none is skipped with a `WARN` naming it. It cannot register without one, and it
is not in this file to be scanned from — so collect it **before** the stack starts:

```powershell
.\pn-pipeline.ps1 scan-hostkey -SshHost 100.64.10.12
```

`-SshHost`, never `-Host`: `$Host` is a read-only automatic variable and a parameter of that
name fails at *call* time, not parse time. Paste the printed line into that stack's
`config.ini` as `[Seekr] ssh_host_key_fingerprint`, byte for byte — see
`soularr/DEPLOY.md`, which is the runbook for the stack side.

**What you will see when it works.** One Assemble names every source:

```
enumerating stack1:/completed, stack2:/completed - target 500 track(s) / 60GB
```

and no `skipped N unreachable source(s)` line. That skip line is the one worth watching for
afterwards: a stack that quietly stops answering is the only fleet failure with no other
symptom — batches still ship, just from half the stacks.

`README.md`'s **Gathering from several download stacks** covers the rest: how a departed
stack is drained then retired, and what PN does when Seekr itself is unreachable.

### What the SSH user must be allowed to do

Read access is not enough, and the pipeline will **not** tell you if it is all you have:

| Path | Needs | If missing |
| --- | --- | --- |
| `CompletedPath` | list, read, **and delete** | see below |
| `MusicDownloadPath` | list, read, write, **and create directories** | Ship fails, retries 5 times, then gives up with an alert — noisy but safe |

**In a fleet, the first row applies on every stack** — `CompletedPath` is a path on each
download host, and each has its own SSH daemon and its own account. The second row is the
`Destination` host only.

> **The delete is the dangerous one.** After a verified pull, Pull calls
> `RemoveRemoteAlbum` and **discards the result** — that delete is what stops Assemble
> re-discovering the album. If the SSH user cannot delete from `/completed`, the album is
> pulled, mastered, shipped, housekept, and then found again by the very next Assemble.
> It processes forever, re-shipping over the top of itself each time, and nothing in the
> log says why. Confirm the account can delete in `/completed` before step 12 — step 13's
> "the artist's folder **gone**" check is what catches it if you do not.

Ship also needs to create intermediate directories, because WinSCP's `CreateDirectory` does
not create parents — that is what step 9 exercises with a brand-new artist folder.

## Step 7 — Preflight: four checks before anything moves

Run these in order. Each one is read-only.

**(a) The config parses and the directories can be created.**

```powershell
.\pn-pipeline.ps1 status
```

Expect an object with `Enabled: False`, `BatchId` and `Phase` empty, and zeros. The
pipeline ships **disabled** — `run` with no `enabled` flag does nothing at all, no SSH and
no polling. That is the safe state and you want to see it.

This call also creates `Root\batches`, `Root\failed`, `Root\state`, `Root\logs`,
`PnInputDir` and `PnOutputDir`. If it throws about a drive not being available, the volume
has not mounted — that is a real state for a logon-triggered task and worth remembering.

**(b) Platinum Notes' own settings match.**

```powershell
Import-Module .\PnPipeline.psd1 -Force
& (Get-Module PnPipeline) {
    param($p)
    Test-PnApplicationConfig -Config (Get-PnConfig -Path $p) | Format-List
} "$PWD\config.psd1"
```

Expect `Ok : True`, `Checked : True`, `Issues : {}`.

- `Ok: False` names the exact mismatch — go back to step 4.
- **`Checked: False`** means PN's settings could not be read at all. That is *not* a
  failure and the pipeline will still run, but on a fresh install it usually means PN has
  never been opened, so `user.config` does not exist yet. Open it, change something in
  Personalize, close it, re-run this.

**(c) The ntfy topic works.** Alerts and the daily summary are how you will see a problem
you are not watching for.

```powershell
& (Get-Module PnPipeline) {
    param($p)
    $c = Get-PnConfig -Path $p
    Send-PnNotification -Config $c -Title 'pn-pipeline' -Message 'deployment test' -Priority 'default'
} "$PWD\config.psd1"
```

A notification should arrive on your phone. A failure only warns — it never takes the
pipeline down — so a silent topic stays silent forever if you skip this.

**(d) Pin the server's host key.** — **SKIP if your config sets `DownloadSession`.** A saved
session carries its own trusted host key, `SshHostKeyFingerprint` is ignored, and this
command has nothing to pin; from 2.1.3 it refuses and says so. Read the callout at the end
of this step anyway — it has two consequences that matter at step 15.

```powershell
.\pn-pipeline.ps1 scan-hostkey
```

It prints a fingerprint and the config line to paste. **Verify it against the server
itself** (`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` on the Download Server)
before you trust it — a fingerprint fetched over an unverified connection only proves what
the host that just answered claims to be. Paste it into `config.psd1` as
`SshHostKeyFingerprint`.

> **Compare the hash, paste the printed line.** `ssh-keygen -lf` is the right way to
> *check* the key — the `SHA256:` part is identical — but its output is not the value to
> paste. It renders an ed25519 key as **256** bits where WinSCP says **255**, and that
> mismatch fails every connection. Use what `scan-hostkey` printed, byte for byte.

Leave `AcceptAnySshHostKey` unset. Setting both it and a fingerprint is a hard error, by
design.

**With a fleet**, the bare command scans every endpoint it knows about — each source and
the destination — and prints the line to paste for each. An endpoint that will not answer
is reported and the rest are still scanned. Under a registry-driven config the sources'
fingerprints are already on their Seekr rows, so what it has to scan is the destination;
use `-SshHost <address>` for a stack that has not registered yet:

```powershell
.\pn-pipeline.ps1 scan-hostkey -SshHost 100.64.10.12
```

> **Skip this step entirely if your config sets `DownloadSession`.** A WinSCP saved session
> carries its own stored credentials and its own trusted host key, so
> `SshHostKeyFingerprint` is ignored and there is nothing for `scan-hostkey` to pin — it
> refuses and says so. Two consequences worth knowing before step 15:
>
> - **A saved session is per-Windows-user state**, held in that account's WinSCP
>   configuration. The scheduled task must run as the **same account** that created it, or
>   the session name will not resolve and every connection fails.
> - It is invisible to this repo. Nothing in `config.psd1` records the host, the key or the
>   fingerprint, so the connection cannot be reviewed or reproduced from the config alone.
>   That is why `config.example.psd1` documents the explicit form instead.

## Step 8 — Census `/completed`

**The full SFTP walk below is now OPTIONAL.** The transfer methods it exercises were proven
against a real server on 2026-08-23, and step 8b reaches the same server far more cheaply.
What is *not* covered elsewhere is the census — how much is queued, and whether anything is
stranded — and that does not need twenty minutes of SFTP.

### The cheap census (do this one)

```powershell
ssh <user>@<downloadserver> "cd /mnt/data/soularr_downloads/completed; find . -maxdepth 1 -type f | wc -l; find . -type f | wc -l; find . -type d | wc -l; find . -type l | wc -l"
```

Four numbers, in order:

| Number | Meaning | Wanted |
| --- | --- | --- |
| 1st | audio **loose at the root** | **`0`** — the traversal excludes the root itself, so files sitting directly in `/completed` are invisible to the pipeline: never assembled, never processed, never complained about |
| 2nd | total files | Sanity-check against what you gathered; divide by ~500 tracks for the batch count |
| 3rd | directories | Times your round-trip time is what a full walk would cost |
| 4th | symlinks | **`0`** — the walk keeps no visited-set, so a symlink pointing up its own tree never finishes |

That answers everything step 8 was for, in seconds. Run the full walk below only if you want
the per-album breakdown, or `$PnAlbums` for ad-hoc inspection.

### The full walk (optional)

It only lists — nothing is pulled and nothing is deleted.

This walk takes **15–20 minutes** on a real `/completed` (see the timings below), so it
reports progress as it descends rather than sitting silent. It is `ListAlbums`' own loop
with a `Write-Host` added, and it keeps the result in `$PnAlbums` so you can inspect the
inventory afterwards without walking again. Step 8b does its own, much shorter, bounded
enumeration and does not depend on it:

```powershell
Import-Module .\PnPipeline.psd1 -Force

$global:PnAlbums = & (Get-Module PnPipeline) {
    param($p)
    $c = Get-PnConfig -Path $p
    $t = New-PnTransfer -Config $c -Kind WinScp
    $s = $t.OpenSession()
    try {
        $exts  = Get-PnAudioExtension
        $root  = $c.CompletedPath
        $out   = New-Object System.Collections.ArrayList
        $stack = New-Object System.Collections.Stack
        $stack.Push($root)
        $dirs  = 0
        $sw    = [System.Diagnostics.Stopwatch]::StartNew()

        while ($stack.Count -gt 0) {
            $dir = $stack.Pop()
            $dirs++
            $listing = $s.ListDirectory($dir)
            $tracks = 0; $bytes = [long]0; $newest = [datetime]::MinValue
            foreach ($f in $listing.Files) {
                if ($f.Name -eq '.' -or $f.Name -eq '..') { continue }
                if ($f.IsDirectory) { $stack.Push("$dir/$($f.Name)"); continue }
                $bytes += [long]$f.Length
                if ($f.LastWriteTime -gt $newest) { $newest = $f.LastWriteTime }
                if ($exts -contains ([System.IO.Path]::GetExtension($f.Name).ToLower())) { $tracks++ }
            }
            if ($tracks -gt 0 -and $dir -ne $root) {
                [void]$out.Add([PSCustomObject]@{
                    RelPath       = ($dir.Substring($root.Length).Trim('/') -replace '/', '\')
                    TrackCount    = $tracks
                    Bytes         = $bytes
                    LastWriteTime = $newest
                })
            }
            Write-Host ("[{0,4}s] dirs={1,-5} albums={2,-5} queued={3,-5} {4}" -f `
                [int]$sw.Elapsed.TotalSeconds, $dirs, $out.Count, $stack.Count, $dir)
        }
        Write-Host ""
        Write-Host "DONE in $([int]$sw.Elapsed.TotalSeconds)s: $dirs directories walked"
        return @($out | Sort-Object LastWriteTime)
    }
    finally { $s.Dispose() }
} "$PWD\config.psd1"

"albums: $($PnAlbums.Count)  tracks: $((($PnAlbums | Measure-Object TrackCount -Sum).Sum))  GB: $([math]::Round((($PnAlbums | Measure-Object Bytes -Sum).Sum)/1GB,1))"
$PnAlbums | Select-Object -First 15 RelPath, TrackCount, LastWriteTime | Format-Table -AutoSize
```

**Watch the `queued=` column** while it runs. Climbing and then falling steadily is a
healthy walk. Pinned on one path for a long stretch is a genuinely slow listing. Climbing
without bound, or the same path recurring, is the symlink case described below.

> This reproduces `ListAlbums`' loop rather than calling it, so that progress can be
> printed — the production method builds its result in one go and returns nothing until it
> finishes. The traversal, the audio-extension test, the `RelPath` derivation and the
> oldest-first sort are identical, and `ListAlbums` itself is exercised for real by the
> first Assemble at step 12.

Three things to read off this, all of which decide what happens next:

1. **It connected.** Host key accepted, key auth worked, `CompletedPath` is right.
2. **The `RelPath` shape.** `Artist\Album` means the packing unit is the artist and the
   mirrored output — and therefore what lands in `/music_download` for beets — is
   `Artist\Album\track_pn.mp3`. A single-component `RelPath` means `/completed` is flat and
   each album is its own unit. Both work; you want to know which you have before, not after.
3. **The totals.** Divide the GB by the album count to sanity-check `BatchMaxGB` against
   the free space from step 5.

If this throws, fix it here. Every failure mode at this point is free.

> **If `albums:` is lower than you expect, check for loose files at the top of
> `/completed`.** The traversal excludes the root itself, so audio sitting *directly* in
> `/completed` rather than inside a folder is invisible to the pipeline — never assembled,
> never processed, and never complained about. Compare the `tracks:` figure against what
> you believe you gathered.

### It lists everything, not just the batch

Expected, and unavoidable. `ListAlbums` is the **inventory**, not the batch:

```
$albums = @($Transfer.ListAlbums())     # the whole of CompletedPath
   |  filter out albums whose pull attempts are exhausted
$units  = Group-PnPackingUnit           # albums -> artist units
$sel    = Select-PnBatchUnit            # take units until the target is hit
```

Every one of those decisions is **client-side, after the listing**. There is no server-side
filter and no way to ask for "the oldest 500 tracks": selection is oldest-first
(`ListAlbums` ends with `Sort-Object LastWriteTime`), and which albums are oldest is not
knowable without seeing them all. So an `albums=` counter climbing past what a batch would
ever take is the walk doing its job. Step 8b is what shows you the batch.

> **Assemble itself no longer does this.** The full walk above is the *diagnostic*. Since
> the bounded-assemble change, `Invoke-PnAssemblePhase` calls `Get-PnBoundedBatchUnit`,
> which lists the top-level entries once and then descends one artist at a time, stopping
> as soon as the next unit will not fit. It enumerates roughly one unit more than it takes,
> not the whole backlog — so **before every batch it costs ~3 minutes, not ~16**, and that
> cost stops growing with your backlog. `ListAlbums` remains for exactly this diagnostic and
> is no longer on the production path.
>
> The invariant that makes early exit safe: a packing unit is a top-level entry and is never
> split, so a unit is enumerated in full before it is accepted. Ordering becomes whatever
> the server returns rather than oldest-first; nothing starves, because Pull deletes what it
> takes and the head of the list is always consumed.

### How long it takes, and when to abort

The progress output above exists because the production method has none: `ListAlbums`
returns nothing until the entire walk has finished, so on a real `/completed` it is silent
for a quarter of an hour and looks exactly like a hang. If you ever run it directly — or
watch Assemble do it at step 12 — that silence is normal.

**Expected runtime**, when the walk is what runs at all: one SFTP round trip per directory,
sequentially — and since 2.7.0 *only* that, because the enumeration holds a single session
open for its whole run rather than building and tearing one down per top-level entry.

> Since 2.8.0 the walk is the **fallback**, not the normal path. Assemble asks for the
> one-command `find` inventory first and only walks if the server cannot answer it, so on
> this deployment none of the timings below should be what you actually see. If they are,
> the `assemble` log line will say `walked the source directory by directory` and that is
> the thing to investigate.

```
directories under CompletedPath  ×  round-trip time
```

For an `Artist\Album` layout that is `1 + artists + albums` listings.

**Measured on this deployment (2026-08-23): ~0.83 s per directory**, over roughly 1,100
directories — so about **15–20 minutes** for a full walk. That time is round-trip latency,
not tree size; on a fast local link the same walk is an order of magnitude quicker. Take the
rate from the progress output itself: divide the change in `dirs=` by the change in the
elapsed seconds, then multiply by `queued=` for a floor on the remaining time.

**It is already past connecting.** `SshTimeoutSeconds` becomes WinSCP's response timeout and
WinSCP's own process timeout is about a minute, so a bad host key, a refused key or an
unreachable host throws within roughly 30–60 seconds. Minutes of quiet means it connected
and is walking.

**Ctrl+C is safe.** This step only calls `ListDirectory` — nothing is pulled, nothing is
deleted, no state is written, and the session is disposed in a `finally`. Aborting costs
only the elapsed time.

**Do not run it while you are still adding files to `/completed`.** The walk lists each
directory once and never revisits it, so concurrent additions cannot make it loop forever —
but they do add work, they contend for server I/O, and a listing taken mid-copy reports
wrong track counts and sizes into step 8b, and wrong `LastWriteTime` into the quiet-period
logic. Finish copying first.

The census at the top of this step gives you the directory and symlink counts. Directories ×
round-trip time is the expected runtime, and **symlinks must be `0`** — the walk keeps no
visited-set and no depth limit, so a symlink pointing back up its own tree is the one thing
that would genuinely never finish.

### Step 8b — Preview the batch Assemble would build

Answers the question step 12 depends on: **which albums does the first real batch actually
take, and will the disk hold them?**

This calls `Get-PnBoundedBatchUnit` — the exact function Assemble uses — against the real
transfer, without writing a manifest or touching a file. So it is a true dry run of step 12's
selection, not an approximation of it. It is also the **only pre-flight exercise of
`ListUnitNames` and `ListUnitAlbums` over real SFTP**, which nothing else in this guide
reaches.

Because it is bounded it enumerates only as far as it needs — expect roughly **3 minutes**,
not the 15–20 of step 8's full inventory.

```powershell
Import-Module .\PnPipeline.psd1 -Force

& (Get-Module PnPipeline) {
    param($p)
    $c = Get-PnConfig -Path $p
    $c.BatchTargetTracks = 1        # preview step 12's deliberately small first batch
    $t = New-PnTransfer -Config $c -Kind WinScp

    $sw   = [System.Diagnostics.Stopwatch]::StartNew()
    $pick = @(Get-PnBoundedBatchUnit -Config $c -Transfer $t)
    "enumerated in $([int]$sw.Elapsed.TotalSeconds)s"

    $pick | Select-Object Name, TrackCount,
        @{n='GB';e={[math]::Round($_.Bytes/1GB,2)}} | Format-Table -AutoSize
    $bytes = [long](($pick | Measure-Object Bytes -Sum).Sum)
    "albums in it: $((@($pick.Albums)).Count)"
    "disk headroom ok: $(Test-PnDiskHeadroom -Config $c -Bytes $bytes)"
    @($pick.Albums) | Select-Object RelPath, TrackCount | Format-Table -AutoSize
} "$PWD\config.psd1"
```

Setting `$c.BatchTargetTracks = 1` here changes the in-memory copy only — `config.psd1` is
untouched, and step 12 still needs its own edit.

**What must be true before you go on:** exactly one unit listed, `albums in it:` matching
the `RelPath` rows printed underneath, and `disk headroom ok: True`. An empty result or a
throw means the bounded methods do not agree with your `/completed` layout — which is
precisely what this step exists to catch, while nothing has moved yet.

**A unit is an artist, and an artist is never split.** So "one artist" can be a lot more
than one album — a discography of six albums in `/completed` is one unit and the whole
thing goes in the first batch. `albums in it:` is the number that tells you the real blast
radius of step 12, and `disk headroom ok:` tells you whether Assemble would accept it
(it needs `bytes + OutputSizeRatio x bytes + DiskMarginGB` free on the **`PnInputDir`** and
**`PnOutputDir`** volumes — `Root` is not sized).

> **A singles-heavy `/completed` makes this sharper.** Measured on this deployment,
> 489 albums held 1,695 tracks — **3.5 tracks per album**, because Soularr delivers a lot of
> one-track singles, each in its own folder. An artist with forty singles is forty albums and
> forty tracks in a single unsplittable unit. Do not assume `BatchTargetTracks = 1` means a
> small first batch; read `albums in it:` and believe it. At that ratio a full 500-track
> batch is roughly 140 albums.

If the headroom answer is `False`, fix it now — at step 12 the same condition produces
"Disk headroom refuses even one unit" and an ntfy alert instead of a batch.

**Which artist you get is server-enumeration order, not oldest-first.** Assemble takes units
in the order `ListUnitNames` returns them, so this preview naming a particular artist is a
real prediction — it runs the same selector against the same server — but do not expect it
to be the oldest thing in `/completed`. Nothing starves: Pull deletes what it takes, so the
head of the enumeration is consumed every batch and everything reaches it.

There is **no quiet period**. It was removed with the bounded-assemble change: it existed to
avoid taking an album that was still arriving, and beets only moves an album into
`/completed` once it is complete, so a recent timestamp carries no such meaning. All it did
was stall the pipeline whenever the queue fell below `BatchTargetTracks`.

## Step 9 — Prove the WinSCP seam, write direction

Ship a throwaway folder into `/music_download`. This exercises `PushAlbum`, the
intermediate-directory creation that a new artist needs (WinSCP's `CreateDirectory` does
not create parents), and the size-for-size verification — without touching `/completed`.

**Both directory names are bracketed on purpose.** Ship calls
`PutFiles((Join-Path $LocalDir '*'), ...)` where `$LocalDir` is
`<PnOutputDir>\Artist\Album [2019]` — so the never-exercised bracketed path is the **local**
one, and a probe with a plain local directory does not reach it. Measured on a bracketed
path:

```
what PutFiles is given: C:\...\Temp\pnprobe [2026]\*
  that string globs to: 0 item(s)          <- PowerShell's globber matches nothing
files via -LiteralPath: 2
```

That is the trap that broke `Copy-Item` and got `Copy-PnDirectoryFile` written. It most
likely does *not* bite here — PowerShell does not glob arguments to .NET methods, so `*`
reaches WinSCP verbatim, and WinSCP treats only the final component as a mask (Windows
wildcards are `*` and `?`, not `[`). Proving it costs nothing, so prove it.

It pushes **two albums under the same artist**, which is the case that matters in steady
state: an artist's albums do not all travel in one batch, so `Artist1/Album2` routinely
ships into a `/music_download/Artist1` that already exists from an earlier batch.

```powershell
& (Get-Module PnPipeline) {
    param($p)
    $t = New-PnTransfer -Config (Get-PnConfig -Path $p) -Kind WinScp

    foreach ($album in @('Album One [2026]', 'Album Two [2026]')) {
        $tmp = Join-Path $env:TEMP "pnprobe $album"
        if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Recurse -Force }
        New-Item -ItemType Directory -Force -Path $tmp | Out-Null

        $bytes = New-Object byte[] 4096
        (New-Object Random).NextBytes($bytes)
        [System.IO.File]::WriteAllBytes((Join-Path $tmp '01 track_pn.mp3'), $bytes)
        Set-Content -LiteralPath (Join-Path $tmp 'cover.jpg') -Value 'ride-along sidecar'

        "push '$album': $($t.PushAlbum($tmp, "ZZ_PnProbe\$album"))"
        Remove-Item -LiteralPath $tmp -Recurse -Force
    }
} "$PWD\config.psd1"
```

Two files per album, one binary and one text, mirroring a real shipped album — mastered
tracks plus the artwork and sidecars Collect makes ride along. The binary file also removes
transfer-mode doubt: a text-only probe can fail size verification purely from line-ending
translation and send you chasing a phantom.

Both must report **`True`**. The **second** push is the one that proves the steady-state
case: `RemoteAncestors` yields `/music_download/ZZ_PnProbe` and then the album directory,
and each level is guarded by `if (-not $s.FileExists($level))` — so the artist directory is
reused rather than re-created or clobbered. Verification then lists the *album* directory
and filters out subdirectories, so a sibling album cannot inflate the count.

```powershell
ssh <user>@<downloadserver> "find '/music_download/ZZ_PnProbe' | sort"
```

Expect one artist directory holding **both** album directories, four files in total, and
each `01 track_pn.mp3` exactly **4096** bytes.

> The only way an album directory is not clean is shipping the *same* `Artist\Album` path
> twice — a re-delivery, or a repeat after a failed remote delete. `PutFiles` overwrites by
> filename; if the stale copy had a different track count, verification fails and Ship gives
> up after 5 attempts with an alert. Splitting an artist across batches cannot cause this.

### If `push ok: False`

`PushAlbum` returns a bare `$false` for four different reasons and reports none of them.
This opens the session directly and surfaces `$r.Failures`, which `PushAlbum` discards:

```powershell
& (Get-Module PnPipeline) {
    param($p)
    $c = Get-PnConfig -Path $p
    $t = New-PnTransfer -Config $c -Kind WinScp
    $s = $t.OpenSession()
    try {
        $rel    = 'ZZ_PnProbe\Probe Album [2026]'
        $remote = $t.ToRemote($c.MusicDownloadPath, $rel)
        $tmp    = Join-Path $env:TEMP 'pnprobe [2026]'
        "remote target: $remote"
        foreach ($level in $t.RemoteAncestors($c.MusicDownloadPath, $rel)) {
            $exists = $s.FileExists($level)
            "ancestor: $level  exists=$exists"
            if (-not $exists) { $s.CreateDirectory($level) | Out-Null; "   created" }
        }
        $r = $s.PutFiles((Join-Path $tmp '*'), "$remote/")
        "IsSuccess: $($r.IsSuccess)"
        foreach ($x in $r.Transfers) { "   uploaded: $($x.FileName)" }
        foreach ($e in $r.Failures)  { "   FAILURE : $($e.Message)" }
        "remote listing:"
        $s.ListDirectory($remote).Files |
            Where-Object { -not $_.IsDirectory } |
            ForEach-Object { "   $($_.Name)  $($_.Length)" }
    }
    finally { $s.Dispose() }
} "$PWD\config.psd1"
```

| What you see | Cause |
| --- | --- |
| Throws on `CreateDirectory` | The SSH user cannot create directories in `MusicDownloadPath` — the write half of step 6's permissions table |
| `IsSuccess: False` with failures listed | Per-file upload errors: permissions, quota, or the server out of disk |
| `IsSuccess: True` but `push ok: False` | Verification failed — remote count or a size did not match. **Zero files uploaded with `IsSuccess: True` is the bracket case**: the mask matched nothing |
| Files present but sizes differ | Transfer-mode translation — compare the 4096-byte binary specifically |

### Clean up, both ends

```powershell
ssh <user>@<downloadserver> "rm -rf '/music_download/ZZ_PnProbe'"
```

The local probe directories are removed by the loop itself.

The remote half is **not optional**: the pipeline has no remove for `MusicDownloadPath`, so
nothing will ever clean it up and beets will eventually try to import a 4KB file of random
bytes named `01 track_pn.mp3`. Do it now, not after step 12 when real albums are also
landing there.

## Step 10 — Prove ADD FOLDER against your real `PnInputDir`

The second unexercised thing, and the one most likely to bite on a new box. Stage two fake
albums with a same-named track in each — that is the case the pipe got wrong and ADD FOLDER
gets right — then drive the dialog.

**Four preconditions, all of which fail as a "missed click" if you skip them:**

1. **`PnInputDir` is empty** apart from the two probe albums. ADD FOLDER is pointed at the
   whole staging root, so anything else sitting there gets processed too.
2. **Platinum Notes' own queue is empty.** If a previous manual run left items in the list,
   START processes those as well and the output you inspect is not the output you staged.
   Clear the queue in the UI first.
3. **The session is rendering, will not lock, and Platinum Notes is the window in front.**
   Synthetic clicks land on a real desktop or nowhere. Turn off the screen saver and the
   lock timeout *before* you start — see step 16, which applies here too, not only to
   unattended running.

   **Do not sit watching the PowerShell terminal while it runs.** Windows refuses
   `SetForegroundWindow` to a process that does not own the current foreground window, so
   a focused terminal keeps Platinum Notes behind it — and because `GetWindowRect` reports
   PN's true coordinates even when obscured, the click is computed correctly and lands on
   the terminal instead. From 2.3.0 that is detected and refused with a named error rather
   than clicked blind, but the run still fails. Start it, then click on Platinum Notes or
   leave the desktop alone.
4. **You have a real audio file to copy in** — 30 seconds or longer. Pull one off the
   Download Server, or use any track already on the box.

```powershell
# Two albums, same track name in both. Point this at a real track of 30s or more.
$in = (& (Get-Module PnPipeline) { param($p) (Get-PnConfig -Path $p).PnInputDir } "$PWD\config.psd1")
foreach ($rel in @('ProbeArtist A\Album One [2026]', 'ProbeArtist B\Album Two [2026]')) {
    $d = [IO.Path]::Combine($in, $rel)
    New-Item -ItemType Directory -Force -Path $d | Out-Null
    Copy-Item -LiteralPath 'C:\path\to\a\real\30-second-or-longer.flac' `
              -Destination ([IO.Path]::Combine($d, '01 track.flac'))
}

& (Get-Module PnPipeline) {
    param($p)
    $c = Get-PnConfig -Path $p
    Start-PnApplication -Config $c
    Invoke-PnAddFolder -Path $c.PnInputDir
    Start-Sleep -Seconds 2
    Invoke-PnStartButton

    # Exactly what the real worker does after clicking START. Without it this snippet is
    # LESS robust than the pipeline: a START that does not take is normal on a cold
    # Platinum Notes, and production re-clicks once rather than giving up.
    $out = $c.PnOutputDir
    $started = Wait-PnProcessingStarted -FirstOutputTimeoutSeconds 120 `
        -CountOutputs {
            @(Get-ChildItem -LiteralPath $out -File -Recurse -Filter '*_pn.*' -ErrorAction SilentlyContinue).Count
        }.GetNewClosure() `
        -Retry { Invoke-PnStartButton }
    "processing started: $($started.Started)  (after $($started.Attempts) attempt(s))"
} "$PWD\config.psd1"
```

`after 2 attempt(s)` is a **pass**, not a warning: the first START click being lost is
ordinary on a cold Platinum Notes, and re-clicking once is what the pipeline does too.
`processing started: False` after two attempts is the real failure.

**Use real audio of 30 seconds or longer.** Very short synthetic tones reliably error in
Platinum Notes and would read as a phantom pipeline bug.

Watch the screen while it runs. What you are checking:

- The **Browse For Folder** dialog opens, and closes with your path selected. If
  `Invoke-PnAddFolder` throws *"Could not set the folder selection"*, `BFFM_SETSELECTION`
  did not take on this path — that is the open item, and it is better to hit it here with
  two fake albums than with 500 real tracks.
- **START is actually pressed**, not a neighbouring control. The click point is computed
  from the window edges scaled by DPI, so it should follow whatever scaling this session
  has, but this is the box where that has never been tested.
- Output appears at `PnOutputDir\ProbeArtist A\Album One [2026]\01 track_pn.mp3` and the
  same under `ProbeArtist B`. **Two files, mirrored.** One file, or two files loose in
  `PnOutputDir`, means mirroring is off — back to step 4.

> **Integrity levels must match.** If the watcher runs at a *lower* integrity level than
> Platinum Notes, Windows silently blocks the synthetic input and the symptom is identical
> to a missed click. Run both elevated or neither — and whichever you choose here is what
> the scheduled task at step 15 has to match.

Clean up both `ProbeArtist` trees from `PnInputDir` **and** `PnOutputDir` before moving on.
Anything left in `PnOutputDir` gets quarantined as orphaned output by the next Stage.

## Step 11 — One end-to-end rehearsal on the mock seams — **SKIP**

**Superseded on 2026-08-23.** This rehearses the phase machine over the *Local* transfer
seam with fake local folders. The same machine has since been run over the **real WinSCP
seam against a real SFTP server**, twice, with a multi-album artist, a bracketed album name,
a flat album and a ride-along `cover.jpg` — which proves strictly more than this does.

Doing it now costs you two config edits, a fake tree, and a batch directory to clean up
afterwards, in exchange for weaker evidence. It also leaves exactly the leftovers the survey
in step 2 warns about: a stale manifest here is resumed against the *real* server and every
pull in it fails.

Run it only if you have changed `config.psd1` in a way you want checked end to end without
touching the real server. Otherwise go straight to step 12.

<details>
<summary>The rehearsal, if you want it anyway</summary>

Everything above tested one seam at a time. This runs the whole phase machine — Assemble
through Housekeep — with no server and no Platinum Notes, which is the cheapest way to
confirm the config as a whole is coherent.

Add two temporary keys to `config.psd1`, used only by the Local transfer and ignored
afterwards:

```powershell
LocalCompletedRoot     = 'C:\pn-rehearsal\completed'
LocalMusicDownloadRoot = 'C:\pn-rehearsal\music_download'
```

Build a fake `/completed` in the same shape step 8 showed you. **The mock worker never opens
these files** — it just writes a `_pn.mp3` stub per input — so empty files with audio
extensions are enough, and there is no need to find real audio:

```powershell
foreach ($rel in @('Rehearsal A\Album One [2020]', 'Rehearsal A\Album Two', 'Rehearsal B\Solo')) {
    $d = [IO.Path]::Combine('C:\pn-rehearsal\completed', $rel)
    New-Item -ItemType Directory -Force -Path $d | Out-Null
    1..3 | ForEach-Object { Set-Content -LiteralPath ([IO.Path]::Combine($d, "0$_ track.flac")) -Value 'x' }
}
New-Item -ItemType Directory -Force -Path 'C:\pn-rehearsal\music_download' | Out-Null
```

Two artists and a multi-album unit are deliberate: that is what exercises the mirrored
paths and the never-split packing unit. Then:

```powershell
Import-Module .\PnPipeline.psd1 -Force
.\pn-pipeline.ps1 enable
Start-PnPipeline -ConfigPath "$PWD\config.psd1" -TransferKind Local -WorkerKind Mock -MaxTicks 3
```

`-MaxTicks 3` is enough for the queue above — one tick assembles and runs a batch to
completion, and the spare ticks let a second batch form. `-WorkerKind Mock` **skips the
Platinum Notes preflight** — the mock does not read PN's settings — so this does not
re-check step 7(b), and a green rehearsal says nothing about PN being configured correctly.

Expect afterwards: `LocalCompletedRoot` empty, the albums under `LocalMusicDownloadRoot`
with their structure intact, `PnInputDir` and `PnOutputDir` empty, `Root\failed` empty, and
`.\pn-pipeline.ps1 status` reporting no active batch.

**Then clean up, all four:** delete `C:\pn-rehearsal`, remove the two `Local*` keys from
`config.psd1`, empty `PnInputDir` and `PnOutputDir` of anything the rehearsal left, and
`.\pn-pipeline.ps1 disable` so nothing runs while you edit the config for step 12. The
retired manifests under `Root\batches` can stay — Assemble ignores anything marked `done`.

</details>

## Step 12 — The first real batch: one artist only

Now the real path. Make the first batch small by lowering the target — an artist unit is
never split, and `Select-PnBatchUnit` always takes at least one unit, so a target of 1
yields exactly the oldest artist in `/completed`.

In `config.psd1`:

```powershell
BatchTargetTracks = 1        # temporary: one artist unit for the first real batch
```

Run step 8b again first, now that the target is 1 — it prints exactly which artist and how
many albums this is about to take, and whether the disk will hold them.

Then run exactly one tick, in the foreground, watching it. Platinum Notes should be
**closed** — the worker launches it itself and waits for its named pipe as a readiness
signal:

```powershell
Import-Module .\PnPipeline.psd1 -Force
.\pn-pipeline.ps1 enable
Start-PnPipeline -ConfigPath "$PWD\config.psd1" -MaxTicks 1 -Verbose
```

`-MaxTicks 1` runs Assemble plus one full batch cycle and then stops, so a problem cannot
roll straight on into a second batch. Real transfer, real Platinum Notes, real deletes.

Assemble stops as soon as one unit is taken and the next will not fit, so with the target
at 1 it enumerates two artists and takes the first — the whole of it, however many albums
that is. **Which** artist is whichever the server lists first, not the oldest; if you want
to know before you commit, run step 8b, which prints the units it enumerated.

There is no quiet period to wait for and nothing to make it hesitate: it starts immediately.

> **If it goes quiet after an ntfy warning, read the log before assuming it hung.** Three
> outcomes look the same from the console, and the log tells them apart:
>
> - a `preflight` line at **ERROR** — Platinum Notes' settings are wrong, so
>   `Start-PnPipeline` raised an alert and **returned deliberately**. Nothing is wrong with
>   the pipeline; go back to step 4, and remember to close PN so `user.config` flushes.
> - an `assemble` line — it got past preflight and is working. Pull follows, several seconds
>   per album, and Process then hands over to Platinum Notes.
> - **neither** — it is still inside the ntfy call. Before 2.1.4 that is unbounded.
>
> An unreachable ntfy host is never a reason for the pipeline to stop, and from 2.1.4 it
> cannot be: the call is bounded by `NtfyTimeoutSeconds` (default 10) and a failure only
> warns. You do not need the ACL open to run the pipeline — only to hear from it.

**If it stops partway,** the manifest at `Root\batches\<id>\manifest.json` records the last
completed phase, and re-running resumes from there rather than starting over. That is the
designed behaviour, not a stuck batch — check the phase before assuming anything is wrong.

## Step 13 — Verify the first batch, before anything else runs

```powershell
.\pn-pipeline.ps1 status

# The log, without having to remember where Root points.
& (Get-Module PnPipeline) {
    param($p)
    $c = Get-PnConfig -Path $p
    Get-Content -LiteralPath ([IO.Path]::Combine($c.LogDir, "pipeline-$(Get-Date -f yyyy-MM-dd).log")) -Tail 40
} "$PWD\config.psd1"
```

Check all of these:

| Check | Expected |
| --- | --- |
| `status` | `Phase` empty (batch retired), `Quarantined 0`, `Failed 0` |
| The log | `assemble` → `pull` → `process` → `collect` → `ship` → `housekeep: batch retired` |
| `/completed` on the server | the artist's folder **gone** |
| `/music_download` on the server | `Artist\Album\*_pn.mp3`, structure intact, plus artwork and sidecars riding along |
| Track counts | outputs match inputs, album for album |
| `PnInputDir`, `PnOutputDir` | **empty** |
| `Root\failed` | empty |
| One output file | plays, and its ID3 tags survived |

The two server-side rows, concretely — substitute the artist the batch actually took:

```powershell
ssh <user>@<downloadserver> "ls -la '/completed' && find '/music_download/<Artist>' -type f | head -50"
```

The artist must be **absent** from the first listing and **present** in the second. An
artist still sitting in `/completed` after a clean `housekeep: batch retired` is the delete
permission problem from step 6, and it will reprocess on the next tick.

The subtle failure to look for is a **truncated file**: `Wait-PnOutput` requires the output
set to stop changing for a settle window and Collect waits for every file to be closed,
precisely because a half-written track copies cleanly and then verifies size-for-size
against its own truncated source. Spot-check that a shipped file's size is plausible for
its duration.

**If an album landed in `failed\`**, it is there with both halves — `input\` and `output\`
— because it is already gone from `/completed` and the saved input is now the only copy.
Inspect, then `.\pn-pipeline.ps1 retry -Album 'Artist\Album'` to restage it.

## Step 14 — Already answered: `retry` is safe — **SKIP**

**Settled on the deployment server, 2026-08-23: Platinum Notes writes the `PlatinumNotes`
tag to the OUTPUT file only. Inputs are left untouched.**

The worry was that PN skips files it has already seen — the standalone driver reports a
missing output as "errored, skipped as already-processed, or timed out" — which would have
meant a restaged album producing no outputs, Collect quarantining it again, and a quarantine
loop that reads like a pipeline defect and is not one.

It cannot happen. Because inputs are never stamped, a restaged album looks brand new to
Platinum Notes:

- `retry -Album` can restage the saved `failed\...\input\` copy and expect a full set of
  outputs.
- An album that quarantines twice has a **real** cause. Do not write it off as tagging.
- No tag-stripping is needed anywhere, and the contingency once planned for `retry` is
  withdrawn.

Nothing to run here.

## Step 15 — Open the throttle

Only after step 13 is clean.

> **Do not run the first full-size batch in a foreground terminal.** Earlier revisions of
> this step said to, and it is the wrong advice on this machine. Windows refuses
> `SetForegroundWindow` to a process that does not own the current foreground window, and a
> visible `pn-pipeline.ps1 run` terminal is exactly such a window — measured on this server
> on 2026-08-23, where `AttachThreadInput` alone did not win the foreground back from one.
> The scheduled task runs `-WindowStyle Hidden`, which sidesteps the whole problem, and it
> is also what production will actually use. Watch the log instead of a console; the
> tail-follow command is at the end of this step.

1. **Stop it taking work, then restore the real batch size** — edit `config.psd1` while
   nothing is running, so no batch is assembled against half-applied settings:

   ```powershell
   .\pn-pipeline.ps1 disable
   ```

   ```powershell
   BatchTargetTracks = 500
   BatchMaxGB        = 60      # or whatever the volume from step 5 supports
   ```

   **MEASURED IN PRODUCTION: a 500-track batch runs end to end in about 45 minutes**
   (~5.4s/track, ~11 tracks/min). `PnBatchCeilingHours = 12` is the backstop and
   `StallTimeoutSeconds = 180` is what decides a batch has died.

   > **Do not extrapolate throughput from a small batch.** The one-album proving run did
   > 2 tracks in 0.9 min, which reads as 27s/track and projects to ~3.75h for 500 — five
   > times the truth. That 0.9 min was almost entirely FIXED cost: launching Platinum
   > Notes, ADD FOLDER, START and the settle window, all of which amortise to nothing
   > across a full batch. A tiny batch measures startup, not throughput.

   At that rate a backlog of several thousand tracks is roughly: 5,000 tracks ~7.5h,
   10,000 ~15h, running back to back with no pause between batches.

2. Register the watcher at logon. `Register-PnScheduledTask.ps1` does it with the settings
   an unattended watcher actually needs — run it **elevated, as the pipeline account**:

   ```powershell
   .\Register-PnScheduledTask.ps1 -WhatIf     # what it would register
   .\Register-PnScheduledTask.ps1
   ```

   It prints the registered definition back field by field and cross-checks the trigger
   against auto-logon, so a mismatch surfaces here rather than as a silent no-op after the
   reboot.

   The obvious `Register-ScheduledTask` one-liner registers a task that looks correct and
   fails hours later. Three defaults are wrong for this workload; the script overrides all
   three:

   | Setting | Stock default | Why it is wrong here |
   | --- | --- | --- |
   | `ExecutionTimeLimit` | **3 days** | Task Scheduler kills the watcher mid-batch at 72 hours. It reads as a pipeline hang, and nothing in the pipeline log explains it. Must be `PT0S`. |
   | `LogonType` | — | Must be `Interactive`. `S4U` or `Password` — the "Run whether user is logged on or not" checkbox — runs the task in **session 0, which has no desktop**. That is precisely the failure step 16 exists to prevent. |
   | `MultipleInstancesPolicy` | start a parallel instance | `IgnoreNew`. `Start-PnPipeline` already holds a `Global\PnPipelineWatcher` mutex so a second copy warns and exits, but this stops it starting at all. |

   It also sets `Priority 5`, because Task Scheduler's default is 7 — *below normal* — and
   Platinum Notes inherits it as a child of the watcher. On a dedicated box nothing is
   competing and it makes no measurable difference; normal priority just costs nothing.

   `-RunLevel Highest` must match the integrity level Platinum Notes runs at — see step 10.
   `-ExecutionPolicy Bypass` is in the argument string unconditionally: harmless if step 1's
   `RemoteSigned` took, and the whole difference if machine policy overrode it.

   > **`RestartCount` restarts almost nothing. Do not rely on it.** This used to say it
   > "fires only when the process exits with an error", which is measured to be *false* —
   > see *The watchdog trigger, and why `RestartOnFailure` is not it* below. A task
   > registered exactly this way, with `RestartOnFailure` verified present and an action
   > that exits 1, was never restarted. It fires when Task Scheduler cannot **start** the
   > task, not when the program runs and returns failure.
   >
   > The repeating **watchdog trigger** is what brings a stopped watcher back. It does not
   > paper over a misconfigured Platinum Notes either: `Start-PnPipeline` returns *cleanly*
   > when `Test-PnApplicationConfig` fails — it ntfys you and stops — so the watchdog will
   > restart it every `RepeatMinutes` and it will keep stopping until you fix the config.
   > That is intended, and the ntfy alert is the signal to act on.

   **An At-logon trigger fires at the *next* logon, not now.** It does not start the watcher
   for you today — see *Starting the watcher without waiting for a logon* below.


### Verifying the registration

`(Get-ScheduledTask -TaskName PnPipeline).Principal` prints **nothing** in the console — it
is a CIM object whose default format view is empty. That is a display quirk, not a missing
principal. Dump the real definition instead:

```powershell
Export-ScheduledTask -TaskName PnPipeline
```

| Element | Expected |
| --- | --- |
| `<LogonType>` | `InteractiveToken` |
| `<RunLevel>` | `HighestAvailable` |
| `<UserId>` (in `<Principal>`) | an `S-1-5-21-…` SID — see below |
| `<UserId>` (in `<LogonTrigger>`) | `SERVERNAME\account`, by **name** |
| `<LogonTrigger><Delay>` | `PT1M` |
| `<ExecutionTimeLimit>` | `PT0S` |
| `<MultipleInstancesPolicy>` | `IgnoreNew` |
| `<DisallowStartIfOnBatteries>` / `<StopIfGoingOnBatteries>` | `false` / `false` |
| `<Arguments>` | the **full path** to `pn-pipeline.ps1`, quoted |
| `<TimeTrigger><Repetition><Interval>` | `PT5M` — the watchdog. See below. |

#### The watchdog trigger, and why `RestartOnFailure` is not it

**A task registered from 2.14.0 has TWO triggers**: the logon trigger that starts the
watcher, and a repeating `TimeTrigger` that restarts it if it ever stops.

`<RestartOnFailure>` — the "If the task fails, restart every 5 minutes, up to 3 times"
box in the GUI — **does not restart a crashed watcher**, and this is measured, not assumed.
A task registered exactly the way `Register-PnScheduledTask.ps1` registers one, with
`RestartOnFailure Count=3 Interval=PT1M` verified present in the registered XML, whose
action exited 1:

```
t+0m : 1 run(s)  LastTaskResult=1  State=Ready  NextRun=''
t+4m : 1 run(s)  LastTaskResult=1  State=Ready  NextRun=''
```

It never restarted. That setting fires when Task Scheduler cannot **start** the task, not
when the program runs and returns failure — so it has never once covered the only way the
watcher stops on its own. On 2026-08-26 the watcher died mid-batch and stayed dead, and
this is why.

The same probe with the repeating trigger ran **5 times in 5 minutes** against the same
crashing action. `MultipleInstances=IgnoreNew` makes it free while a watcher is alive: the
tick is discarded, and `Start-PnPipeline`'s `Global\PnPipelineWatcher` mutex is a second
guard. `-RepeatMinutes 0` disables it.

Two traps, both paid for:

- **The repetition must hang off its own trigger.** Attached to the *logon* trigger it
  registers perfectly and never fires — a trigger's repetition begins when that trigger's
  event happens, and a logon trigger's event is a logon, not a crash.
- **`RestartCount` is not a direct child of `<Settings>`.** It lives at
  `Settings/RestartOnFailure/Count`, and `$x.Task.Settings.RestartCount` reads back an
  empty string for a task that has it set perfectly well. That produced one confident,
  wrong diagnosis before the raw XML settled it.

**Existing installs must re-register** — a code swap does not touch the task:

```powershell
.\Register-PnScheduledTask.ps1        # elevated, as the pipeline account
```
| `<WorkingDirectory>` | the pipeline folder |

Two entries look wrong and are not:

- **The principal is a SID, not a name.** Task Scheduler resolves the account at
  registration; on a stock box `…-500` is the built-in Administrator. This is the more
  robust form — it survives a machine rename.
- **`<IdleSettings><StopOnIdleEnd>true`.** Inert. Idle settings apply only when
  `<RunOnlyIfIdle>` is true, and that element is absent (so false). The watcher will not be
  stopped when the machine ceases to be idle. `Register-PnScheduledTask.ps1` passes
  `-DontStopOnIdleEnd` anyway so the question does not come up.

The one to check by eye is **`<Arguments>`**. If `$dir` was empty when a hand-rolled
registration ran — you opened a fresh window between setting the variables and calling
`Register-ScheduledTask` — the argument string is built with a blank path and registers
without complaint. It fails at the first logon, hours later.

> **The trigger matches on a *name*, so renaming the machine silently breaks it.** The
> principal SID survives a rename; `<LogonTrigger><UserId>` does not. Re-run
> `Register-PnScheduledTask.ps1` if you ever rename the box.

To smoke-test the definition without waiting for a logon:

```powershell
Start-ScheduledTask -TaskName PnPipeline
Start-Sleep 20
Get-ScheduledTaskInfo -TaskName PnPipeline | Select-Object LastRunTime, LastTaskResult
Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" |
    Where-Object CommandLine -like '*pn-pipeline.ps1*' | Select-Object ProcessId, CommandLine
```

`LastTaskResult 267009` means **still running** — that is the pass, not an error. Stop it
again with `Stop-ScheduledTask -TaskName PnPipeline`, or `drain` from another window.

### Starting the watcher without waiting for a logon

`Start-ScheduledTask` runs the task **on demand, immediately** — it does not wait for the
`AtLogOn` trigger. The watcher starts hidden, in whatever session is currently active, and
stays in that session: disconnect afterwards and `PnReconnectConsole` moves the session (and
the running watcher with it) back to the console.

With `disable` still set from step 15.1, it will come up and simply sleep, which is what you
want before a full-size batch:

```powershell
# Nothing must already hold the Global\PnPipelineWatcher mutex
Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" |
    Where-Object CommandLine -like '*pn-pipeline.ps1*'        # expect nothing

Start-ScheduledTask -TaskName PnPipeline
Start-Sleep 10

Get-ScheduledTaskInfo -TaskName PnPipeline | Select-Object LastRunTime, LastTaskResult
Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" |
    Where-Object CommandLine -like '*pn-pipeline.ps1*' | Select-Object ProcessId, CommandLine
```

| Result | Meaning |
| --- | --- |
| `LastTaskResult 267009` + one matching process | Running. This is the pass |
| `LastTaskResult 0` + no process | It started and exited. Almost always the mutex — something else is already watching |
| `LastTaskResult 267011` | Never ran |

**There is no window to look for.** The task runs `-WindowStyle Hidden` deliberately, so the
process list is the only evidence.

### The first full-size batch

Only when you are ready to walk away:

```powershell
.\pn-pipeline.ps1 enable
```

Then close the RDP window with the **X** — not Sign out — and leave it alone. With several
thousand tracks queued it runs batch after batch: assemble, pull, process, collect, ship,
housekeep, repeat. **There is no pause between batches** — the loop only sleeps on failure
or when disabled, so on success it goes straight back to Assemble.

Watch it through the log rather than a console. This follows the file live and can be run
from a reconnected session without disturbing the watcher:

```powershell
& (Get-Module PnPipeline) {
    param($p)
    $c = Get-PnConfig -Path $p
    Get-Content -LiteralPath ([IO.Path]::Combine($c.LogDir, "pipeline-$(Get-Date -f yyyy-MM-dd).log")) -Tail 20 -Wait
} "$PWD\config.psd1"
```

Ctrl+C stops the tail, not the pipeline.

**To stop it:**

```powershell
.\pn-pipeline.ps1 drain      # finish the current batch, then exit cleanly
.\pn-pipeline.ps1 disable    # stop taking new work
```

Both write a flag file the loop reads at the top of its next tick, so neither takes effect
instantly — a batch in Process finishes first.

> **`drain` is checked only when there is no active batch, and before Assemble.** Setting it
> while nothing is running makes the very next tick exit having done nothing at all. It is a
> "finish what you started" switch, not a "run one batch" switch. For exactly one batch, use
> `-MaxTicks 1` — see step 12.

`Stop-ScheduledTask -TaskName PnPipeline` kills the process outright. Nothing permanent is
lost, because the manifest resumes at the last completed phase, but it can leave Platinum
Notes mid-batch with files in the staging trees, which Stage then quarantines as orphaned
output. Prefer `drain`.


## Step 16 — Keep the session rendering — **do this BEFORE step 10**

**This cannot run as a Windows service.** START PROCESSING is not reachable through UI
Automation, so it is clicked synthetically, and that needs a real rendering desktop.

> **A disconnected RDP session has no rendering desktop.** Windows stops rendering a
> session the moment its client disconnects — or merely minimises — and every synthetic
> click then lands nowhere. The symptom is the warning
> `Foreground is: no foreground window at all`, followed by
> `ADD FOLDER did not open the Browse For Folder dialog`. Nothing in the code can work
> around it; there is no desktop to click on. Settle this before step 10, not after step 15.

### The durable answer: auto-logon to the console session

If nobody is going to keep a client open, do not run the pipeline in an RDP session at all.
Have the machine log itself on to the **console** session at boot, which renders whether
anyone is connected or not, and let the step 15 logon task start the watcher there.

Everything below runs **elevated, as the pipeline account**.

#### 16a. Clear any logon banner first

A legal notice halts auto-logon at a dialog nobody is there to click. This is the single
most common reason auto-logon "does not work", and it produces no error anywhere:

```powershell
Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' |
    Select-Object LegalNoticeCaption, LegalNoticeText
```

Both must be empty or absent. If they are set and not pinned by Group Policy:

```powershell
Set-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' -Name LegalNoticeCaption -Value ''
Set-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' -Name LegalNoticeText   -Value ''
```

#### 16b. Get Sysinternals Autologon

Use **Autologon**, which stores the password as an LSA secret, rather than the
`DefaultPassword` registry value, which stores it in clear text.

A stock Windows Server negotiates TLS 1.0 and the download fails with a vague error — the
same trap as the Gallery in step 2:

```powershell
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$zip = "$env:TEMP\AutoLogon.zip"
Invoke-WebRequest -Uri 'https://download.sysinternals.com/files/AutoLogon.zip' -OutFile $zip
Expand-Archive -LiteralPath $zip -DestinationPath "$env:TEMP\AutoLogon" -Force
Get-ChildItem "$env:TEMP\AutoLogon" | Unblock-File
```

#### 16c. Set auto-logon

**Use the GUI form.** It prompts for the password in a dialog instead of putting it on the
command line:

```powershell
& "$env:TEMP\AutoLogon\Autologon64.exe"
```

Username = the pipeline account, Domain = `$env:COMPUTERNAME` (or the AD domain), Password,
then **Enable**.

The CLI form works but the password lands in your PowerShell history file on disk
(`(Get-PSReadLineOption).HistorySavePath`) — clear that file afterwards if you use it:

```powershell
& "$env:TEMP\AutoLogon\Autologon64.exe" -accepteula <user> <domain-or-COMPUTERNAME> <password>
```

Then confirm it took, and that nothing left a clear-text password behind:

```powershell
Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon' |
    Select-Object AutoAdminLogon, DefaultUserName, DefaultDomainName, DefaultPassword
```

Want `AutoAdminLogon = 1`, `DefaultUserName` = the pipeline account, and **`DefaultPassword`
absent**. If it has a value, something other than Autologon set it:

```powershell
Remove-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon' -Name DefaultPassword
```

`DefaultDomainName\DefaultUserName` must match the step 15 trigger's
`<LogonTrigger><UserId>` **exactly**, or the console logs on with no watcher on it.
`Register-PnScheduledTask.ps1` checks this for you and warns.

#### 16d. Stop the desktop locking or blanking

`Set-PnUnattendedDesktop.ps1` does all of it — run it **as the pipeline account, elevated**
(the screensaver settings are per-user, so running it as somebody else leaves that account's
screensaver on):

```powershell
.\Set-PnUnattendedDesktop.ps1 -WhatIf    # see what it would change
.\Set-PnUnattendedDesktop.ps1
```

It sets `InactivityTimeoutSecs` (the machine inactivity limit — usually the actual culprit
on a server), `NoLockScreen`, the screensaver values, `DisableLockWorkstation`, and the
`powercfg` AC timeouts, printing the before and after of each.

If a value reads back unchanged after a real (non-`-WhatIf`) run, Group Policy is pinning
it. Find out which policy with `gpresult /h $env:TEMP\gp.html` and fix it there, not in the
registry — a GPO refresh will simply put it back.

#### 16e. Decide enable-or-disable, then reboot

The watcher starts a minute after logon. Decide now whether you want it *working*:

```powershell
.\pn-pipeline.ps1 disable      # starts, finds no flag, sleeps at PollIntervalSeconds. No SSH at all.
.\pn-pipeline.ps1 enable       # starts assembling a batch a minute after logon
```

Then:

```powershell
Restart-Computer
```

#### 16f. Confirm, ideally without connecting

Connecting over RDP takes the session **off** the console, which is the thing you are trying
to avoid. Check from another machine if you can:

```powershell
query session
```

The pipeline account must show on **`console`**, State **`Active`**. `Disc`, or no session
at all, means auto-logon did not complete — back to 16a/16c.

Then confirm the watcher came up:

```powershell
.\pn-pipeline.ps1 status
Get-ScheduledTaskInfo -TaskName PnPipeline | Select-Object LastRunTime, LastTaskResult
```

`LastTaskResult 267009` — still running — is the pass.

> **Name the trade-off before you take it:** this leaves an interactive session
> permanently logged on, and anyone with physical or hypervisor console access lands in it.
> Give the pipeline its own account rather than a domain admin — but remember that account
> must then be the one that owns the WinSCP saved session and installed Platinum Notes, so
> switching accounts after the fact is a re-do of steps 3 through 6.

#### 16g. Prove the desktop is really rendering — the test that actually matters

**`query session` showing `console` / `Active` does not prove step 16 works.** A session can
be on the console and still be locked, blanked or behind a screensaver, and every synthetic
click lands nowhere just the same. The thing to prove is that the desktop *renders* with
nobody connected.

`Test-PnUnattendedDesktop.ps1` reports the five signals that decide it: which session it is
in, whether `OpenInputDesktop` succeeds (the workstation-locked test), whether
`GetForegroundWindow` returns a real window or the `no foreground window at all` zero, a
screen capture (a non-rendering session captures black), and a readback of everything
`Set-PnUnattendedDesktop.ps1` set — in case a Group Policy refresh has since put it back.

Running it interactively tells you about the session **you are sitting in**, which is not
the question. Run it with nobody connected, from a scheduled task:

```powershell
$dir  = 'C:\Users\Administrator\Desktop\pn-pipeline'
$exe  = 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe'
$user = "$env:COMPUTERNAME\Administrator"

# Build the path first. Do NOT concatenate with + and then apply -f: the format
# operator binds tighter than +, so it formats only the right-hand string and leaves
# a literal {0} in the path. MEASURED -- it registers without complaint and fails later.
$probe = [IO.Path]::Combine($dir, 'Test-PnUnattendedDesktop.ps1')
$arg   = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $probe +
         '" -ReportPath C:\pn-desktop-probe.txt -SaveScreenshot -Append'

$a = New-ScheduledTaskAction -Execute $exe -WorkingDirectory $dir -Argument $arg
$t = New-ScheduledTaskTrigger -Once -At ((Get-Date).AddMinutes(3))
$p = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Highest
Register-ScheduledTask -TaskName 'PnDesktopProbe' -Action $a -Trigger $t -Principal $p -Force
```

`LogonType Interactive` is not optional here. **A task running as SYSTEM cannot see the
user's desktop and reports a locked one no matter what** — it would tell you step 16 had
failed when it had not.

Now **disconnect** (the X, or `tscon` back to console — not sign out) and wait for it to
fire. Then read the report, from another machine or after reconnecting:

```powershell
Get-Content C:\pn-desktop-probe.txt
```

Every section must say `[PASS]`, and the last line must read *"This session has a real
rendering desktop."* The two that carry the weight:

| Line | Meaning if it fails |
| --- | --- |
| `OpenInputDesktop succeeded` | The session is locked, or Winlogon's secure desktop is in front. `Set-PnUnattendedDesktop.ps1` did not take, or a GPO undid it |
| `GetForegroundWindow returned 0` | **The exact failure step 16 exists to prevent.** Auto-logon did not land on the console, or the session is not rendering. Do not run a batch |

`-SaveScreenshot` drops a PNG next to the report. Open it: it should show the actual
desktop. An all-black or all-grey image with the checks passing means something is covering
the screen — look for a screensaver that a GPO re-enabled.

Clean up when you are satisfied:

```powershell
Unregister-ScheduledTask -TaskName PnDesktopProbe -Confirm:$false
```

#### 16h. The end-to-end proof: one album, nobody connected

The probe proves the desktop renders. Only a real batch proves a click *lands*. With the
console logged on and **nobody connected**, set `BatchTargetTracks = 1`, `enable`, and let
the watcher take one album. Then read the log from another machine:

```powershell
& (Get-Module PnPipeline) {
    param($p)
    $c = Get-PnConfig -Path $p
    Get-Content -LiteralPath ([IO.Path]::Combine($c.LogDir, "pipeline-$(Get-Date -f yyyy-MM-dd).log")) -Tail 40
} "$PWD\config.psd1"
```

A clean `assemble` → `pull` → `process` → `collect` → `ship` → `housekeep: batch retired`
with nobody connected for the whole run is the only complete proof of step 16. Anything
containing `no foreground window at all` or `ADD FOLDER did not open the Browse For Folder
dialog` means the desktop stopped rendering partway — which is what an unnoticed
screensaver or a GPO-driven lock does.

### If you do connect over RDP

Connecting takes the session **off** the console and onto your client, so it stops
rendering again when you leave. Put it back before you disconnect — from an **elevated**
prompt inside that session:

```powershell
query session                      # find your session id
tscon <sessionid> /dest:console
```

`tscon` drops your RDP connection immediately. That is expected, not an error: the session
has moved to the console and keeps rendering there. Reconnecting later moves it back, so
this has to be repeated every time you leave.

**Closing the RDP window with the X, or signing out, are not the same thing.** Signing out
ends the session and kills the pipeline mid-batch. The X disconnects, which without one of
the arrangements here stops the desktop rendering.

#### Connecting and disconnecting while a batch is running

Once `PnReconnectConsole` is registered you can come and go, but three of the four ways to
leave behave differently and only one of them is safe:

| Action | Fires event 24? | Result |
| --- | --- | --- |
| Close with the **X** | yes | `tscon` puts the session back on the console in ~1s. **Safe** |
| `tscon <id> /dest:console` by hand | n/a | Safe, and immediate |
| **Minimise** the RDP window | **no** | **Rendering stops and nothing rescues it.** Worse than closing |
| **Sign out** | no (event 23) | Ends the session and kills the batch mid-flight |

**Minimising is the trap.** It stops the session rendering exactly like a disconnect, but
Windows does not raise a disconnect event, so the reconnect task never fires and the desktop
stays dark until you come back. If you are going to step away from the window, close it.

Connecting is safe too, though not obviously: RDP-ing in to a console session raises an
event 24 of its own, because Windows detaches the session from the console before attaching
it to your client. `PnReconnectConsole` therefore fires on *connects* as well, finds the
session already `Active`, and no-ops. Measured on the deployment server: event 24 at
15:59:47, task ran 15:59:59, result 0, nothing touched.

> That ~12s trigger latency is load-bearing. It is why the task does not catch the session
> in its transient `Disc` state mid-connect and yank it back to the console under you. **Do
> not add a retry or poll loop to `Reconnect-PnConsole.ps1`** — widening that window would
> introduce exactly the spurious-disconnect bug it looks like it would prevent.

**What is genuinely risky is what you leave focused.** Windows refuses `SetForegroundWindow`
to a process that does not own the foreground, so a focused terminal or Explorer window can
keep Platinum Notes behind it. From 2.4.1 that is a warning rather than a refusal and the
click goes ahead, with `Wait-PnDialogOpen` catching a genuinely missed one — but it is still
the most likely way to break a running batch by hand.

The exposure is narrower than it sounds. Clicks only happen in **Process**, at the start of
each batch — ADD FOLDER, then START. Once Platinum Notes is grinding, nothing is clicked
until the next batch reaches Process. So browsing mid-batch is low risk; being connected with
a focused window at a batch boundary is not. With no pause between batches, those boundaries
recur, so do not leave a focused terminal sitting there for hours.

In practice: connect, read the log, disconnect with the X. If you need to leave a window
open, leave Platinum Notes itself in front.

#### Automating it

`Reconnect-PnConsole.ps1` finds the disconnected session and `tscon`s it back. Register it
against **event 24** (session disconnected) in
`Microsoft-Windows-TerminalServices-LocalSessionManager/Operational`, running as **SYSTEM** —
an ordinary administrator cannot reassign a session and `tscon` fails with "Access is
denied". The `ScheduledTasks` cmdlets have no event-trigger parameter, so the trigger is
built from its CIM class:

```powershell
$dir  = 'C:\Users\Administrator\Desktop\pn-pipeline'
$exe  = 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe'
$user = 'Administrator'                    # the pipeline account, bare name

$cls = Get-CimClass MSFT_TaskEventTrigger -Namespace Root/Microsoft/Windows/TaskScheduler
$t   = New-CimInstance -CimClass $cls -ClientOnly
$t.Enabled      = $true
$t.Subscription = @'
<QueryList><Query Id="0" Path="Microsoft-Windows-TerminalServices-LocalSessionManager/Operational">
<Select Path="Microsoft-Windows-TerminalServices-LocalSessionManager/Operational">*[System[EventID=24]]</Select>
</Query></QueryList>
'@

$a = New-ScheduledTaskAction -Execute $exe -WorkingDirectory $dir `
    -Argument ('-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}\Reconnect-PnConsole.ps1" -User {1}' -f $dir, $user)
$p = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
# The battery flags matter on a VM with a virtual battery or a box with a UPS exposed as
# an HID battery: without them a power blip flips the machine to "on batteries" and Task
# Scheduler then refuses to start this task -- losing console reconnection exactly when
# nobody is watching. Inert on a physical server with no battery.
$s = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 5) `
    -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -DontStopOnIdleEnd

Register-ScheduledTask -TaskName 'PnReconnectConsole' -Action $a -Trigger $t `
    -Principal $p -Settings $s -Force
```

Verify the registration with `Export-ScheduledTask -TaskName PnReconnectConsole`. Want
`<UserId>S-1-5-18</UserId>` (SYSTEM), `<RunLevel>HighestAvailable</RunLevel>`, an
`<EventTrigger>` whose `<Subscription>` contains `EventID=24`, and the **full path** in
`<Arguments>`. Two absences are correct and not faults: **`<LogonType>` is omitted**, because
for the well-known SYSTEM SID it is implied, and `<Enabled>` is omitted from the trigger
because true is the default.

> **The XML proves the task is registered, not that the script exists.** Confirm
> `Test-Path .\Reconnect-PnConsole.ps1` first. If it is missing, the task runs, PowerShell
> cannot find the file, and nothing says so anywhere you would think to look — every
> disconnect just silently stops rendering. This file is newer than the rest of the folder,
> so a copy made before 2026-08-24 will not have it.

Test it by connecting over RDP and closing the window with the X; a few seconds later
`query session` from elsewhere should show the account back on `console`, Active. Doing
nothing is a normal outcome — the event fires for disconnects with no session left to move.

### During steps 10 and 12 as well

All of this applies while you are hand-driving the probes, not only to unattended running.
A locked session has no rendering desktop, so every click lands nowhere and each batch dies
at the stall timeout with all of its albums quarantined. At minimum:

```powershell
powercfg /change monitor-timeout-ac 0
powercfg /change standby-timeout-ac 0
```

— but `Set-PnUnattendedDesktop.ps1` covers this and the four things `powercfg` does not.

---

## Upgrading an existing install to 2.23.0

A code swap, and **no task re-registration** — no trigger changed, so the scheduled task
from step 15 stays as it is. Stop the watcher (`pn-control.ps1 stop`), replace the files,
start it again. Everything below is a behaviour change you should know about rather than a
step to perform.

**Two things to do first if you are also moving the staging directories:**

1. **Set Platinum Notes' own output folder to the new `PnOutputDir`.** The startup
   preflight compares them and **refuses to start** if they disagree, so this is caught
   loudly — but the watcher will not run until you do it. PN has no input-folder setting;
   `PnInputDir` is the pipeline's own.
2. **Drain the old trees before switching.** Stage's orphan quarantine watches the *new*
   `PnOutputDir`, so anything left in the old one is simply ignored, and a batch that was
   mid-flight expects its files at the old paths — Collect will find nothing and quarantine
   its albums. Check `pn-control.ps1 status` for an active batch first.

**Behaviour that changes on the first tick after the upgrade:**

| Change | What you will see |
| --- | --- |
| Ship **quarantines** an album it cannot place instead of stranding the batch | The rest of the batch ships; the album lands in `failed\<batch>\<album>\` with both halves. Recover with `retry -Album`, not `retry -Batch` |
| Two releases under one `Artist\Album` no longer collide | The second ships to `Album (2)`, with a `WARN` and an alert naming both paths. It is evidence of an upstream Soularr fault, not a pipeline one |
| A **partial** album is refused at Ship, not only at Collect | `expected N output(s), found M` can now appear at ship time as well |
| Tracks whose mastered path reaches **MAX_PATH** are refused at Stage | A new quarantine reason naming the track and its length. Previously Platinum Notes skipped them silently and the album just came back short |
| The **disk headroom** check measures `PnInputDir`/`PnOutputDir`, not `Root` | If those are on a different volume from `Root`, the figure it reports will change — it is now measuring the disk that actually receives the batch |
| Retry counters carry a **release fingerprint** | Existing counter files have none, so they reset **once**. That clears stale counters that were silently excluding albums from every batch; the cost is one extra attempt for anything legitimately capped |

---

## Upgrading a single-host install to a fleet

When Seekr gains a second download stack. **No code change is implied** — the fleet support
is already in the module; this is a `config.psd1` edit and a watcher restart.

The edit is **additive**. A single-host config has no `Sources` block to remove — that shape
never had one, and PN synthesises the single source called `default` from your top-level
keys. If you *do* have a hand-written `Sources` inventory, leave it only if you mean it as a
per-stack override; as an inventory it stops being one the moment `SeekrUrl` is set.

1. **Stop the watcher** — `pn-control.ps1 stop`. Check `pn-control.ps1 status` for an active
   batch first; an in-flight batch expects its sources to still be there.
2. **Collect each new stack's host key** with `scan-hostkey -SshHost <ip>` and put it in
   that stack's `config.ini` under `[Seekr] ssh_host_key_fingerprint`. A stack cannot
   register without one. `soularr/DEPLOY.md` is the runbook for the stack side.
3. **Edit `config.psd1`** — the additions are in step 6's **A fleet** section:

   | Key | Action |
   | --- | --- |
   | `SeekrUrl`, `SeekrApiKey` | **Add.** Not optional in practice — the registry read is gated by `SEEKR_API_KEY`. |
   | `Destination` | **Add**, with `MusicDownloadPath` **and its own `SshHostKeyFingerprint`** on the block. Config load throws without the block once `SeekrUrl` is set. |
   | `CompletedPath` | **Keep at the top level.** It changes meaning: no longer one host's path, now the path every registry-derived stack inherits — and it is a hard requirement under a fleet. |
   | `MusicDownloadPath` | **Move onto `Destination`.** It is not a connection key, so it is not inherited from the top level. |
   | `SshHost` | Now **vestigial for sources** — they derive theirs from each stack's `base_url`. Keep it only if it is genuinely the destination host; otherwise the `Destination` block is where the destination's host belongs. |
   | `SshUser`, `SshKeyPath`, `SshPort`, `SshProtocol`, … | **Leave at the top level.** Sources and destination both inherit them. |

4. **Check it parses**: `Import-PowerShellDataFile .\config.psd1`.
5. **Start the watcher** and read the first Assemble.

**Behaviour that changes on the first tick after the edit:**

| Change | What you will see |
| --- | --- |
| The source list comes from Seekr | `enumerating stack1:/completed, stack2:/completed - target …`. A stack missing from that line is missing from the **registry** — check the stack's own log, not this config |
| Albums stage under a per-source directory | `<PnInputDir>\_src_<name>\Artist\Album` for a named stack. The source named `default` — what a single-host config produced — keeps the plain `<PnInputDir>\Artist\Album`, so albums already in flight are not re-pulled. Note `_src_<name>\` adds to the path length PN has to open; see `MaxOutputPathLength` |
| An unreachable stack is skipped, not fatal | `skipped N unreachable source(s): <name> (<why>)` and the batch builds from the rest. If *no* source answers, Assemble fails the tick outright rather than reporting an idle pipeline |
| A stack that shuts down is **drained, then retired** | PN keeps gathering until a successful, **empty** listing proves nothing is left. Unreachable is never read as empty. Two consecutive failed listings retire it `unconfirmed`, with a warning that it may still hold albums |
| Seekr being down no longer stops the pipeline | It works from `state\fleet-cache.json` and says so once per tick. Nothing is treated as departed or retired on a tick whose registry read failed. A first-ever start with Seekr down has no cache, so it reports no fleet rather than inventing one |
| Both stacks' copies of one album ship to the same place | The destination is deliberately **source-blind**: the second takes `Album (2)`, exactly as two local releases would. Filing by source would put the library in a different place depending on which stack won a download |

**The one thing that is still unproven**: PN's gather over SSH against *several* hosts. The
fleet logic was driven live against a real two-stack registry, but the test environment has
no sshd, so the transfers ran through the Local seam. The config shape is unit-tested; the
per-source WinSCP session handling is not exercised anywhere yet. Watch the first Assemble
and the first Pull from the new stack closely.

---

## Day-to-day

**Use `pn-control.ps1` for starting and stopping.** It manages the watcher **process** and
the flags together, which `enable`/`disable` do not:

```powershell
.\pn-control.ps1 start          # ensure a watcher is running, then enable
.\pn-control.ps1 stop           # drain, and WAIT until the watcher actually exits
.\pn-control.ps1 stop -NoWait   # ...or return at once and check back later
.\pn-control.ps1 stop -Now      # disable + kill, immediately
.\pn-control.ps1 status         # the flags AND whether a watcher is actually alive
.\pn-control.ps1 watch          # live view: phase, progress bar, rate, ETA
```

### When the watcher is gone and the log says nothing

**First, is it stopped or is it stuck?** `status` answers this since 2.16.0:

```
watcher:
  running, pid 8324, up 2h14m
  heartbeat    beating, last 3s ago, in 'transfer'      <- working
  heartbeat    HUNG - last beat 47.2 min ago, in 'process'   <- alive, doing nothing
```

A live pid is not the same as a watcher that is doing anything — both hangs found on
2026-08-26 looked exactly like a healthy `running, pid NNNN` line. Every long loop beats
(the tick, the transfer pool, and `Wait-PnOutput` while PN masters a batch), so a beat that
has stopped means the watcher has. A hung one is killed and replaced by the next watchdog
tick; `HeartbeatStaleMinutes = 0` disables that if you would rather it never killed
anything.

If it is genuinely gone, three places, in this order — and the first did not exist before
2.12.0:

```powershell
Get-Content D:\pn-pipeline\logs\crash.log -Tail 40   # an error that escaped the script
.\pn-control.ps1 status                              # prints the log tail, incl. ERROR lines
Get-ScheduledTaskInfo -TaskName PnPipeline | Format-List LastRunTime, LastTaskResult
```

`crash.log` is the backstop. The task runs `-WindowStyle Hidden` with no redirection, so
PowerShell's own report of a terminating error goes to a stderr nothing reads — on
2026-08-26 a non-zero `LastTaskResult` was the only trace on the entire machine, and the
fault had to be reconstructed from an arithmetic gap between `manifest.json` and the log.
The entry script now writes the exception type, message, line and stack there before it
exits, appending so a repeating crash shows its history. It lands in `LogDir`, or beside
`pn-pipeline.ps1` if the config is the thing that failed.

**One gap it cannot close:** an error during *parameter binding* happens before the script
body runs, so nothing inside the script can catch it. That is the `$PSScriptRoot` trap from
2026-08-24, and `tests\FileInvocation.Tests.ps1` guards the whole folder against it
instead. If `crash.log` and the pipeline log are both silent and `LastTaskResult` is
non-zero, suspect binding and run the command by hand in a visible window.

### Watching a batch as it runs

The watcher runs `-WindowStyle Hidden` and has no terminal, so it writes progress down and
`watch` reads it back in yours. It refreshes every 2s (`-RefreshSeconds`), touches nothing,
and **Ctrl+C stops the watching, not the pipeline**.

```
batch 2026-08-24T2130   activity: pull   (180 album(s), 1495 track(s))

  pull     [#############-------]  112/180 albums   7.5/11.5 GB
           22.1 MB/s   ~3m05s remaining

  next: process - Platinum Notes will be driven (keep it in front)
```

The `next:` line is the warning that Platinum Notes is about to be clicked; during Process
it becomes **Platinum Notes is being driven NOW - keep it in the foreground**, with a bar
counting mastered tracks.

Two things worth knowing about what it shows:

- **`activity` is what is happening now, not the stored phase.** A manifest's `Phase`
  names what *completed*, so `staged` means Platinum Notes is running. `watch` maps it;
  `status` and `pn-report.ps1` still show the raw stored value.
- **Process progress needs no cooperation from the watcher** — it counts `*_pn.*` files
  appearing under `PnOutputDir` — so it works even against an older watcher. Pull and Ship
  progress comes from `state\progress.json`, which only a 2.5.0+ watcher writes; without
  it `watch` says so rather than showing a frozen bar.

> **`disable` + `drain` together means the watcher NEVER exits.** The loop tests the enabled
> flag at the top of a tick and `continue`s, so a disabled watcher never reaches the drain
> check below it and sleeps forever instead of stopping. **A drain only completes while the
> pipeline is ENABLED.** `stop` therefore does not disable, and refuses to request a drain on
> an already-disabled pipeline rather than leaving you waiting for an exit that cannot come.

> **`stop` WAITS by default.** It holds the terminal until the watcher exits, reporting the
> phase as it goes, because the common mistake is assuming a drain finished when it had not
> — a batch in Process can run for the rest of the hour. `-NoWait` returns as soon as the
> drain is requested. `-Wait` is still accepted and does nothing, so older notes keep working.
>
> **`DrainWaitMinutes` is not a timeout on the drain.** It bounds only how long
> `stop -Wait` WATCHES. When it expires nothing is cancelled: the drain flag stays set and
> the watcher still exits when the current batch ends -- you just stop being told about it.
> Default 60; raise it in `config.psd1` for large batches, or pass `-TimeoutMinutes` for a
> one-off, which wins over the config.

The three things that make the raw commands misleading, and why the wrapper exists:

| | What it actually does |
| --- | --- |
| `enable` | Sets a flag. **Does not start the watcher.** If no process is running, nothing happens — and the watcher exits on its own after a systemic failure, a preflight failure, a completed drain, or a stopped task |
| `disable` | Sets a flag. **Does not stop the process** (it keeps running and sleeping, by design) and **does not abort the current batch** — the flag is only read at the top of a tick, so a 500-track batch finishes first, which is hours |
| `status` | Reports `Enabled`/`Draining`/`BatchId`/`Phase`/counts — and **nothing about whether a watcher is alive**. `Enabled True` with a dead watcher looks exactly like a healthy idle pipeline |

`enable` does clear the drain flag, so a stop cannot make a freshly started watcher exit
again on its first tick.

The underlying commands, still available and used by the wrapper:

```powershell
.\pn-pipeline.ps1 status                      # enabled? which batch, which phase, how many albums
.\pn-pipeline.ps1 enable
.\pn-pipeline.ps1 disable                     # weeks with no downloads: the loop only sleeps, no SSH at all
.\pn-pipeline.ps1 drain                       # finish the current batch, then exit
.\pn-pipeline.ps1 retry -Album 'Artist\Album'
```

One edge case worth recognising: if a batch hit a **transient** failure and is waiting to
retry, `disable` parks it mid-batch, because the enabled check runs before the manifest is
read. It resumes on `enable`. That is what a batch frozen at a phase usually is.

### What has been retired, and whether it worked

`status` describes only the CURRENT batch — once Housekeep retires one there is nothing
left to ask it. But Housekeep does **not** delete the batch directory, so
`Rootatches\<id>\manifest.json` is a permanent per-album record (`RelPath`,
`TrackCount`, `Bytes`, and a `Status` of `shipped` or `quarantined`). That is the
authoritative history: it survives reboots and outlives the logs, which are pruned.

```powershell
.\pn-report.ps1               # every batch, with shipped/quarantined counts
.\pn-report.ps1 -Last 10
.\pn-report.ps1 -AsObject | Export-Csv batches.csv -NoTypeInformation
```

**`Phase` is the retirement test.** `done` means the batch completed and both staging trees
were emptied. Anything else — `pulled`, `staged`, `collected` — is a batch that never
finished: either in flight right now, or stopped part-way.

The report names any album that did not ship. Its files are under
`Rootailed\<BatchId>\<Artist\Album>\{input,output}`, and the `input` half is the ONLY
remaining copy of the source — Pull deletes from `/completed` as soon as a copy verifies.
Restage one with `.\pn-pipeline.ps1 retry -Album 'Artist\Album'`.

Logs: `Root\logs\pipeline-<date>.log`, one event per line, six tab-separated fields
(stamp, level, event, batch, album, message), pruned after `LogRetentionDays`. A daily
summary goes to ntfy at `SummaryTime`.

> Ship writes **two** kinds of log line per batch: one rollup with an empty album field
> (`3 album(s), 0.4MB in 0.1s`) and then one per album (`shipped 0.03GB`). Anything
> counting `ship` lines must require a non-empty album field or it over-reports by one per
> batch — which the daily summary did until 2026-08-24.


## Recovering a batch parked at `processed`

Only needed for a batch created **before 2.2.0**. If the handover to Platinum Notes failed
back then, Process advanced the phase anyway, so the batch is stuck: every resume enters
Collect, finds nothing, and stops systemically — while the albums are already deleted from
the source and sitting in `PnInputDir`.

Nothing is lost. The staged tracks are still there because Housekeep never ran; the batch
just needs winding back to before Process:

```powershell
Import-Module .\PnPipeline.psd1 -Force
& (Get-Module PnPipeline) {
    param($p)
    $c = Get-PnConfig -Path $p
    $m = Get-PnActiveManifest -Config $c
    if ($null -eq $m) { "no active batch"; return }
    "batch $($m.BatchId) is at '$($m.Phase)'"
    "staged tracks present: $(@(Get-ChildItem -LiteralPath $c.PnInputDir -Recurse -File -ErrorAction SilentlyContinue).Count)"
    if ($m.Phase -eq 'processed') {
        Set-PnManifestPhase -Config $c -Manifest $m -Phase 'pulled'
        "rewound to 'pulled' - Stage then Process will run again on the next tick"
    }
} "$PWD\config.psd1"
```

`pulled` rather than `staged`, so Stage runs too and sweeps anything stray out of
`PnOutputDir` first. Fix the ADD FOLDER problem before re-running, or it will simply hold
the batch again — which from 2.2.0 is what it is supposed to do.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| "Another PnPipeline watcher is already running" | The global mutex is held — Platinum Notes cannot serve two | Find the other `powershell.exe` running the watcher |
| Systemic stop: "no outputs found under ..." | PN's output folder or mirroring setting changed | Fix PN's settings to match `PnOutputDir`, re-enable |
| Systemic stop: "could not empty ..." | A file in a staging tree is locked | Close Platinum Notes, re-enable |
| Orphaned output quarantined at Stage | A previous batch died before Housekeep | The current batch is unaffected. **Inspect it now if you want it**: since 2.29.0 the condemned sweep deletes `failed\orphaned-output-*` when this batch retires, with no age window — it carries no album identity, so no batch could ever reprocess it |
| Album in `failed\` with an `input\` folder | Collect found fewer outputs than expected | Inspect, then `retry -Album` |
| Batch stalls, everything quarantines | START was never actually clicked | Re-run step 10 by hand and watch the screen |
| Nothing happens at all | Disabled | `.\pn-pipeline.ps1 enable` |
| "Disk headroom refuses even one unit" | The staging volume(s) lack `bytes + OutputSizeRatio x bytes + DiskMarginGB` | Free space, lower `BatchMaxGB`, or set `OutputSizeRatio` to what mastering really produces — the default of 1.0 reserves a full second copy that FLAC → MP3 never uses |
| **Every batch stops well short of `BatchTargetTracks` and `BatchMaxGB`, as if a limit were hard-coded** | It is the disk trim, and before 2.28.0 nothing said so. Assemble drops whole units off the tail until the batch fits `bytes x copies + DiskMarginGB`, then logged a completion line whose **track count was measured before the trim** — so the line disagreed with its own manifest and the real ceiling appeared nowhere. Measured 2026-09-11: `264 album(s), 4046 track(s), 70.57GB` logged over a 2,926-track manifest, with `BatchTargetTracks = 5000` / `BatchMaxGB = 100` and ~150GB free on a shared `C:` | Run `.\diagnose-assemble-ceiling.ps1` (read-only) — it prints what the disk permits, what was assembled, and the sizes of recent batches. 2.28.0 logs a `disk headroom trimmed this batch` WARN naming both limits. To lift it: free space, split `PnInputDir`/`PnOutputDir` onto different volumes (1x each instead of 2x on one), or accept the ceiling. `BatchMaxGB` must be no more than `(free - DiskMarginGB) / copies` |
| **The same artist is processed batch after batch, and is still in `/completed` after a clean run** | The SSH user cannot delete from `CompletedPath`. Pull discards the delete's result, so nothing logs it | Fix the permission on the server — step 6 |
| **`/completed` fills with empty artist directories, so it no longer shows what is actually queued** | Before 2.6.0, Pull deleted the album it took but never the directory above it, so every consumed unit left a shell behind. They also cost: Assemble lists every top-level entry each tick, ~0.83s of round trip apiece, forever | Update to 2.6.0 — Pull now sweeps empty directories after each batch and logs a `cleanup` line. The backlog of existing shells, `Artist\Album\` skeletons included, goes on the next batch. `CleanEmptySourceDirs = $false` disables it |
| A `cleanup` line saying some directories `could not be removed` | The SSH user can delete files in `CompletedPath` but not the directories themselves — the same permission problem as the row above, one level up. Harmless to the pipeline: the sweep is best-effort and never fails a pull | Fix the permission on the server — step 6 |
| "running scripts is disabled on this system", or a script "is not digitally signed" | Execution policy, or Mark of the Web on the copied files | `Unblock-File` + `Set-ExecutionPolicy` — step 1 |
| Every Pester test fails with syntax errors | Pester 3.4.0 loaded instead of 5.x | `Import-Module Pester -MinimumVersion 5.0` first — step 2 |
| "Unable to resolve package source" installing Pester | PSGallery needs TLS 1.2 | Set `SecurityProtocol` — step 2 |
| Batches die at the stall timeout with everything quarantined, having worked before | The session locked or the display blanked, so clicks landed nowhere | Disable lock/screensaver/monitor timeout — step 16 |
| **The watcher dies after about three days, mid-batch, with nothing in the pipeline log** | The scheduled task's `ExecutionTimeLimit`. `New-ScheduledTaskSettingsSet` defaults it to **3 days** and Task Scheduler then terminates the process. It reads exactly like a hang | `Export-ScheduledTask -TaskName PnPipeline` — `<ExecutionTimeLimit>` must be `PT0S`. Re-register with `Register-PnScheduledTask.ps1` — step 15 |
| **The task runs but every batch quarantines, and the log says `no foreground window at all`** | The task is registered with logon type `Password` or `S4U` — the "Run whether user is logged on or not" checkbox — so it runs in session 0, which has no desktop | `<LogonType>` must be `InteractiveToken`. Re-register with `Register-PnScheduledTask.ps1` — step 15 |
| **The console logs on by itself, but the watcher never starts** | The logon trigger matches on a **name**. Auto-logon's `DefaultDomainName\DefaultUserName` does not match `<LogonTrigger><UserId>` — a blank or `.` domain in the Autologon dialog does it, and so does renaming the machine after registering | Compare the two; `Register-PnScheduledTask.ps1` prints both and warns — step 16c |
| **Nothing logs on at boot at all, despite `AutoAdminLogon = 1`** | A logon banner (`LegalNoticeCaption`/`LegalNoticeText`) halts auto-logon at a dialog nobody is there to click. No error is written anywhere | Clear both values — step 16a |
| **`Get-Content : The process cannot access the file '...\manifest.json' because it is being used by another process`, from `status`, `watch` or `pn-report`** | Module older than 2.5.0. The watcher rewrote `manifest.json` in place, and a `Set-Content` holds the destination open with `FileShare.Read` — so a reader opening in that window is refused outright. Measured at 863 failures in 8782 reads, and some of the reads that *succeeded* returned a half-written album list that parsed cleanly | Update to 2.5.0. Every state file is now replaced atomically and every read shares Delete and retries — see `Private/Atomic.ps1` |
| **`WARNING: No log activity for 88.2 min ago - past StallTimeoutSeconds (180s)`, next to a progress bar that is visibly advancing** | Module older than 2.5.0, and **not** a stall. The process phase logs one line when Platinum Notes is handed the batch and the next when it finishes; the hours in between are silent by design, and `status` judged that silence against `StallTimeoutSeconds` | Update to 2.5.0. `status` now judges the process phase by the age of the newest mastered file — the same signal `Wait-PnOutput` uses — and says `quiet by design` when PN is working |
| A stale `pull: no recent progress (2h11m old)` line above a live process bar | Module older than 2.5.0. The progress record from the finished pull phase was still being reported | Update to 2.5.0; a record is only shown for the phase that is running now |
| `Checked: False` at step 7(b), PN is installed | `user.config` not written yet | Change a Personalize setting and **close** PN — step 4 |
| `Could not confirm Platinum Notes is in the foreground; clicking anyway.` | A **warning**, not a failure. Windows refuses `SetForegroundWindow` to a process that does not own the foreground, and `GetWindowRect` still returns PN's true coordinates while obscured — so a click would land on whatever is on top. But the check has a false-negative mode, reported with PN demonstrably in front, so from 2.4.1 it warns, names what *is* in front, and clicks anyway. A genuinely missed click is still caught: the dialog will not open and `Wait-PnDialogOpen` retries then throws | Read the foreground it names. If that is your terminal, click Platinum Notes. `no foreground window at all` means the session is locked or disconnected — step 16 |
| `pn control failed: The term 'Set-PnForeground' is not recognized` | Module 2.2.1–2.4.0. `GetNewClosure()` binds a scriptblock to a fresh dynamic module where the module's own **private** functions are invisible, and ADD FOLDER's click closure called one | Update to 2.4.1. Verified against real Platinum Notes on the dev box |
| `ADD FOLDER did not open the Browse For Folder dialog.` | Before 2.3.0, usually the foreground problem above. Otherwise a **cold Platinum Notes**: the window and the named pipe come up before the UI will take input, and the first click is lost. Otherwise the computed point missed, or UIPI blocked the synthetic input | 2.2.1 waits for `WaitForInputIdle` on a cold launch and re-clicks ADD FOLDER once. If it still fails, run step 10's geometry probe and watch where the cursor parks. The batch is **held**, not advanced |
| Tracks are queued in Platinum Notes but never start | The START click was lost — ordinary on a cold start | Nothing to fix: the worker re-clicks once via `Wait-PnProcessingStarted`. Only two failed attempts is a real failure. If you saw this in step 10, that snippet was missing the retry before 2.2.1 |
| Systemic stop `no outputs found`, immediately after a `pn control failed` or `processing never started` line | Module older than 2.2.0. Process advanced to `processed` even though nothing was ever enqueued, so Collect looked for outputs that could not exist — and a resume re-entered Collect and did it again | Update to 2.2.0, then rewind the parked batch — see **Recovering a batch parked at `processed`** below |
| **Everything stops right after an ntfy warning** | Two different things look identical here. **(1)** Module older than 2.1.4: `Invoke-RestMethod` had no timeout, so an ntfy host that drops packets costs ~22s per call and one that accepts but never answers blocks forever. **(2)** The PN preflight failed, so `Start-PnPipeline` alerted and **returned by design** | Update to 2.1.4 (bounded by `NtfyTimeoutSeconds`, default 10). Then check the log for `preflight` lines — see below |
| **The same album is pulled, shipped, then found again next tick — forever** | Module older than 2.1.3 and the album name contains `[` or `]`. `RemoveFiles` takes a file **mask**, so `Album One [2019]` is a character set that matches nothing and the source is never deleted. The result was discarded, so nothing said so | Update the module. 2.1.3 escapes the mask and logs `ERROR` plus an alert when a delete fails |
| `scan-hostkey` fails with `The property 'SavedSession' cannot be found` | Module older than 2.1.2 **and** the config sets `DownloadSession`. A saved session has nothing to pin | Skip step 7(d) — see the callout there. Update the module for a message that says so |
| `Cannot find type [WinSCP.Session]` | Module older than 2.1.1. `OpenSession` named the type before anything loaded the assembly, so it only worked in a session that had already run `scan-hostkey` | Update the module. As a one-off unblock, run `.\pn-pipeline.ps1 scan-hostkey` first in that window |
| A listing runs for 15+ minutes and looks hung | Normal — one SFTP round trip per directory, ~0.83 s each on this deployment. `ListAlbums` itself prints nothing until it finishes | Step 8's walk shows progress; Ctrl+C is safe there (read-only) |
| **A long quiet gap between the `pull: N album(s), …MB/s` line and the next phase** | Module older than 2.7.0. Pull deletes each album from `/completed` one at a time on the watcher's thread once the transfer is done, and `RemoveRemoteAlbum` opened a fresh SSH session per album — minutes of handshakes for a large batch, with no progress bar, because the bar belongs to the transfer that already finished | Update to 2.7.0; the delete loop now runs on one pinned session. Same fix applies to Assemble, which was opening one per artist scanned |
| **The Download Server's auth log fills with hundreds of connections per batch** | Module older than 2.8.0. Every album opened its own SSH session to be pulled and another to be shipped, on top of one per artist scanned during Assemble — ~660 for a 180-album batch | Update to 2.8.0. Workers now hold one session each for the whole batch and Assemble reads the source in a single command: ~18 sessions for the same batch |
| **`assemble` logs `walked the source directory by directory - no remote shell for the one-command listing`** | The `find` fast path is unavailable: no exec channel on the SFTP connection (an `internal-sftp` chroot), no `find` on `PATH`, or a non-GNU `find` with no `-printf`. Not a fault — the walk is correct, just hundreds of round trips slower, and batches lose oldest-first ordering | Confirm by hand: `ssh <user>@<host> "find '/completed' -mindepth 1 -type f -printf '%s\|%T@\|%p\n' \| head"`. If that works but the pipeline still walks, the SFTP subsystem is refusing exec. The verdict is cached for the life of the watcher, so restart it after fixing the server |
| **Assemble goes idle for ever against a source that plainly has albums in it** | The inventory came back empty and an empty inventory reads as an empty source. Two known causes, both now guarded: the field separator (a tab does not survive `ExecuteCommand` — it arrives as a space and every line fails to parse), and a missing `CompletedPath` (an unmounted volume, which `awk` used to mask into a clean exit) | Since 2.10.0 a missing root answers `PN_NO_ROOT` and a completed listing ends with `PN_OK`, so neither can masquerade as "empty". If it recurs, run `Get-PnSourceInventoryCommand` by hand and check both sentinels arrive. `ConvertFrom-PnFindAggregate` skips any line it cannot parse, so a wholly unparseable listing is silently empty rather than an error |
| **`assemble` logs `N album(s) cannot be staged on Windows and were skipped`** | Those album names contain a character Windows cannot put in a path — `:`, `?`, `\|`, `*`, `<`, `>`, `"` — or end in a dot or space, or are a reserved device name. There is no local directory to stage them in, so they can never process | Rename them at the source. They are skipped, not lost, and the alert repeats only when the set changes. Before 2.10.0 one such album crashed the whole Pull phase on `Path.Combine` |
