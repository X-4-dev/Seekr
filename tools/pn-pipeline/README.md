# Platinum Notes pipeline

Pulls finished albums from the Download Server's `/completed`, masters them through
Platinum Notes 10 in batches of roughly 500 tracks, and ships them back to the same
server's `/music_download`, where beets imports them separately.

See `docs/superpowers/specs/2026-07-27-platinum-notes-pipeline-design.md` for the design,
and `DEPLOY.md` for the step-by-step first deployment onto a new machine.

## Requirements

- Windows PowerShell 5.1
- Pester 5.x or later (tests only): `Install-Module Pester -Force -SkipPublisherCheck -Scope CurrentUser`.
  `-SkipPublisherCheck` is required because Windows ships a Microsoft-signed Pester 3.4.0.
  Check with `powershell.exe`, not `pwsh` — the two hosts have separate module paths.
- WinSCP with the .NET assembly. The usual install locations are probed automatically;
  set `WinScpDllPath` in `config.psd1` if yours is elsewhere. No saved session is
  needed — the connection is described in `config.psd1`, see below.
- Platinum Notes 10, licensed and opened at least once, configured as below

### The Download Server connection

Everything needed to reach the server lives in `config.psd1`; nothing depends on state
configured by hand inside WinSCP.

```powershell
SshHost               = 'downloadserver.example.net'
SshPort               = 22
SshUser               = 'debian'
SshKeyPath            = 'C:\Users\you\.ssh\downloadserver.ppk'
SshHostKeyFingerprint = 'ssh-ed25519 255 <digest>'
CompletedPath         = '/completed'          # pulled from
MusicDownloadPath     = '/music_download'     # shipped to
CleanEmptySourceDirs  = $true                 # tidy emptied shells out of /completed
```

**Two releases under one `Artist/Album`.** That name is not a unique key — Soularr can
file two different releases under it (measured 2026-08-27: 2 of 765 albums in a day). The
destination is a beets **inbox**, and beets treats one directory as one album candidate, so
letting them share a directory would hand beets a single album with mixed tracks. Ship
instead gives the second one `Artist/Album (2)`, logs a `WARN` naming both paths and raises
an alert, because needing to do that is evidence of an upstream fault. The choice is
idempotent — a retry re-selects the same directory rather than inventing `(3)` — and an
album with no collision is untouched. `MaxAlbumDisambiguation` (default 20) caps the search.

Ship also verifies **only the files it sent**, not that the destination matches it exactly:
that directory belongs to beets, which adds and removes files on its own schedule.

**MAX_PATH, and why the staging root should be short.** Platinum Notes 10.5.395.0 is a .NET
Framework app with no long-path support: it **silently skips** any track whose path reaches
260 characters, raising nothing against the album. Measured across five months of its own
error log — 882 of 882 not-found paths were ≥ 260, the shortest exactly 260, over **130
albums**. All the pipeline ever saw was Collect counting short: *"expected 8 output(s),
found 4"*, which names none of the cause and which `retry -Album` reproduces exactly.

Stage now checks the **output** path (PN writes `<name>_pn.<ext>`, three characters longer
than it reads) and quarantines the album up front, naming the track and its length.
`MaxOutputPathLength` (260) tunes it; 0 disables it, which is what to set if long-path
support is ever enabled for PN.

The check reports the problem — it cannot shorten anything. **The staging root is the one
part you control:** `C:\Users\Administrator\Desktop\2process\` spends 40 of the 260 budget
before a single artist name; `C:\pn\in` spends 9. Moving `PnInputDir`/`PnOutputDir` there
recovers about 31 characters, which measured against that same log would have rescued
**508 of the 882**. The remaining 289 are irreducible — `Artist\Album\Track` alone exceeds
257 characters — and need shorter names or long-path support in Platinum Notes itself.

**The pipeline's own paths are longer still, so Windows long paths must be on.** A
quarantine is saved to `Root\failed\<batch>\_src_<source>\Artist\Album\input\`. That path
is at least 21 characters longer than the output path the Stage check measures, plus however
much longer `Root` is than `PnOutputDir`. So every album the check rejects has a quarantine
path past 260. On 2026-09-14 one copy hit 308 characters, threw `DirectoryNotFoundException`,
and stopped the watcher. The watcher's preflight now refuses to start unless
`LongPathsEnabled` is 1 (DEPLOY.md step 3).

Those two settings also decide **which volumes the disk-headroom check measures**, so a
full batch needs room on whichever drive you put them on. Input is charged one copy and
output **`OutputSizeRatio`** of one — that key defaults to `1.0`, which reserves a full
second copy that FLAC → MP3 never uses, so a shared drive silently caps every batch at
half the free space. Measured on real output: FLAC → MP3 320 is **0.372**, MP3 → MP3 is
**0.999**, blending to **0.50** at this deployment's mix; **0.55** is the recommended
setting. See step 5 of `DEPLOY.md`.

**Emptied source directories.** Pull deletes the album it took but not the artist
directory above it, so a consumed unit would otherwise stay in `/completed` forever as an
empty shell — and every later Assemble pays a round trip to list it. After each pull the
pipeline removes directories that hold nothing at all, at any depth, including skeletons
left by earlier batches. Anything containing a file is left alone, and the sweep never
deletes a file. It is best-effort: a failure is logged as a `cleanup` line and never fails
the pull. Set `CleanEmptySourceDirs = $false` to leave the source completely untouched.

That sweep is one `find -type d -empty -delete` where the server can run it — 32.0s to 3.7s
measured, and a nested shell collapses bottom-up in a single pass. It reclaims empty
directories *anywhere* under the source, which is wider than the per-directory walk that
still runs underneath it on a server with no shell. A directory holding only a hidden file
is not empty and survives either way.

**One SSH session per loop, not per call.** Opening a session is expensive at both ends — a
`winscp.com` process here, a fresh `sshd` child and an auth line on the server — so nothing
opens one in a loop. A 180-album batch went from ~660 sessions to ~18. Three mechanisms:

- **The scan pin.** Every seam method called in a loop uses the session pinned by
  `BeginSourceScan`/`EndSourceScan` when there is one and opens its own when there is not, so
  a one-off call is unchanged. Assemble's enumeration, Pull's per-album delete and the sweep
  above each bracket themselves. **Do not nest the brackets** — the inner `EndSourceScan`
  would close the session the outer scope is still using.
- **One command instead of the walk.** Assemble asks the source for its whole inventory in a
  single command — `find` tags the audio and `awk` sums per directory, so one line comes back
  per *album*, not per file. It falls back to the walk when the server has no shell, and logs
  which route it took; a silent fall back is worth minutes a batch. Because the inventory is
  the whole picture rather than a prefix of it, batches are selected **oldest first** again —
  across every stack at once, not stack by stack. Every stack is listed each Assemble, their
  artist folders are merged by age, and the batch is filled from that one list: a folder
  bigger than the target only as the first thing in the batch, and it stops at the first
  folder that does not fit. Retries from `failed\` still go ahead of everything.
- **Album names Windows cannot represent are skipped, not fatal.** `:`, `?` and `|` are
  ordinary on Linux and impossible in a Windows path, so there is nowhere to stage such an
  album; selection drops them and Assemble names them once. Remote keys join with
  `Join-PnRelPath` — `[IO.Path]` applies Windows rules and throws on them.
- **One command deletes the batch.** Pull removes the albums it took with one `rm -rf` per
  40 rather than two round trips each — 76.6s to 2.2s for 82 albums, measured. Because that
  is `rm -rf` built from manifest paths, every key goes through `Test-PnSafeRelPath` first
  and one bad key sends the whole batch down the per-album path; an empty key is rejected
  outright, since it would name the source root. Verdicts come back by index, and anything
  unreported counts as *not deleted*.
- **Workers hold their session.** Pull and Ship run `TransferWorkers` long-lived workers over
  a shared queue, one session each for the whole batch, taking the largest albums first so
  the tail is not one big album transferring alone. A worker rebuilds its session after a
  failure and steps aside if it cannot, leaving its items for a worker that still has one.

It stays cheap by not walking the tree. The units the batch just consumed get a full
descent (they are empty), and every other top-level entry is followed only while it
contains no files — a live artist stops it on the second listing. The one thing it misses:
an empty directory sitting next to a populated one, in an entry this batch did not touch.
That is reclaimed as soon as the entry empties.

**Key format.** WinSCP reads PuTTY `.ppk` natively, and OpenSSH private keys from
version 5.19 onward. If yours is older, convert the key with PuTTYgen.

**Host key.** `SshHostKeyFingerprint` is required, because without it SFTP accepts
whatever host answers. Read it from the server with:

```powershell
.\pn-pipeline.ps1 scan-hostkey
```

Verify that against the server itself before pasting it into the config — a fingerprint
fetched over an unverified connection only proves what the host you just reached claims
to be. `AcceptAnySshHostKey = $true` skips the check entirely; it exists for a throwaway
test on a trusted network and should never be left on.

A password may be used instead of a key (`SshPassword`), but it sits in this file in
clear text. If you would rather keep using a WinSCP saved session with its own stored
credentials, set `DownloadSession` and the SSH settings above are ignored.

### Gathering from several download stacks

Set `SeekrUrl` and the pipeline gets its stacks **from Seekr**, not from this file. Each
download stack registers itself on startup and de-registers on shutdown, and PN reads
`GET /downloader/workers` before every Assemble. Standing a stack up or taking it down is
`docker compose up -d` / `docker compose down`, and nothing here changes:

```powershell
SeekrUrl            = 'http://100.64.10.10:8001'
SeekrApiKey         = 'the same key the stacks use'
SeekrTimeoutSeconds = 10
CompletedPath       = '/completed'          # inherited by every stack
Destination = @{
    SshHost = 'store.tailnet.example'
    SshHostKeyFingerprint = 'ssh-ed25519 255 <digest>'
    MusicDownloadPath = '/music_download'
}
```

Per stack, PN derives what it needs and holds none of it:

| Fact | Where it comes from |
|---|---|
| `Name` | the stack's `worker_name` |
| `SshHost` | the host component of the row's `base_url` |
| `SshHostKeyFingerprint` | `[Seekr] ssh_host_key_fingerprint` in **that stack's** `config.ini`, sent at check-in |
| `CompletedPath` | the top-level one above |
| everything else | the shared SSH settings, written once |

Get a new stack's fingerprint **before** it can register — it cannot check in without one,
and it is not in PN's config to be scanned from:

```powershell
.\pn-pipeline.ps1 scan-hostkey -SshHost 100.64.10.12
```

`Sources` still exists as an **optional per-stack override list**, and is normally absent.
It is not a switch and not a filter: an entry for a stack Seekr does not report produces no
source at all, because the registry decides membership and this only decides details. It
exists because deriving `SshHost` from `base_url` couples PN's SSH target to Soularr's API
address — true on this deployment, and wrong the day a stack's Soularr sits behind a
reverse proxy.

```powershell
Sources = @( @{ Name = 'stack1'; SshHost = 'behind-a-proxy.tailnet.example' } )
```

**A hand-written `Sources` inventory with no `SeekrUrl` also still works**, exactly as it
did — each entry naming its own `SshHost` and fingerprint — except that `CompletedPath` is
now inherited from the top level unless the entry states its own. **And the single-host
form keeps working unchanged**: it is read as one source called `default` that shares its
host with the destination, which is what it always meant. A config with no `SeekrUrl` never
contacts Seekr at all.

**A stack that is disabled in Seekr, paused, or held by its disk gate is still gathered
from.** None of those stop it downloading — they only stop Seekr sending it work — so it
still holds completed albums that only PN can move. Where the disk gate is what closed
admission, skipping it would *deadlock* the stack, because the space the gate is waiting
for is the space PN's gather frees. Assemble names such a stack and says in the same line
that it is still gathering from it.

**A stack that shuts down is drained, then retired.** Departure is a state, not a delete:
the container stopped but `/completed` is a host directory and sshd is the host's, so PN
keeps gathering until a **successful, empty** enumeration proves there is nothing left —
at which point it says so and stops contacting it. An unreachable source is never read as
an empty one. If a departed stack cannot be listed **twice running**, it is retired
`unconfirmed` with a warning that it may still hold albums; starting the stack again is all
it takes to put it back on the drain list. Retirement is never written to disk, so a
watcher restart forgets it and costs one listing.

**If Seekr cannot be reached, PN keeps working** from `state\fleet-cache.json` — the last
fleet it saw — and says so once per tick. Nothing is treated as departed or retired on a
tick whose registry read failed. Only *facts* are cached: the retired set and the
failure counter live in memory and never reach that file. A first-ever start with Seekr
down has no cache and therefore no fleet, and says so rather than inventing one.

**The `Name` is not cosmetic.** It is written onto every album in the batch manifest, it
selects the connection a pull uses, and it scopes the local staging directory. Two stacks
can both hold `Artist/Album`; without that scoping they pull into one directory and merge
into a single album of mixed tracks.

Because it becomes a directory name, a source `Name` must not contain `\ / : * ? " < > |`
or lead or trail with whitespace, and two names may not differ only in case — the config
is refused if they do. Albums from a named source stage under
`<PnInputDir>\_src_<name>\Artist\Album` and are mastered to the matching path under
`PnOutputDir`; the source named `default` (what a single-host config produces) keeps the
plain `<PnInputDir>\Artist\Album` it has always had, so an upgrade does not re-pull
everything already in flight. Note that `_src_<name>\` adds to the path length Platinum
Notes has to open — see `MaxOutputPathLength` below, which measures the scoped path.

`.\pn-pipeline.ps1 scan-hostkey` prints a fingerprint for **every** endpoint it knows
about, with the line to paste in. An endpoint that will not answer is reported and the rest
are still scanned. Under a registry-driven config the sources' fingerprints are already on
their Seekr rows, so what it scans is the destination — use `-SshHost <address>` for a
stack that has not registered yet.

The string is used **byte for byte**: it is pasted into the stack's `config.ini`, travels
to Seekr unchanged and is handed to WinSCP unchanged. Nothing reformats it, deliberately —
an ed25519 key is 255 bits to WinSCP and 256 to `ssh-keygen -lf`, and a conversion is where
that mismatch would get in.

**An unreachable source is skipped, not treated as empty.** Assemble logs
`skipped N unreachable source(s): <name> (<why>) - their albums are NOT in this batch` and
builds the batch from the rest. That line is worth watching for: a stack that quietly stops
answering is the one fleet failure with no other symptom — batches still ship, just from
half the stacks, and nothing else in the pipeline notices. If *no* source answers, Assemble
fails the tick outright rather than reporting an idle pipeline.

The destination rule is deliberately **source-blind**: both stacks' copies of one album
ship into the same `/music_download` and take `Album` / `Album (2)`, exactly as two local
releases would. Putting the source name into the destination path would file the library
differently depending on which stack won a download.

#### Overflow storage boxes

A stack with an `[Offload]` section moves completed albums to an SFTP storage box while its
disk is full (see `soularr/README.md`). PN gathers from those boxes with **one key of config
here**:

- **Only listed boxes.** A box is the *stack's* declaration, and PN connects to it with its
  own key and claims, pulls and deletes there. A compromised stack could otherwise point
  PN at any host its key opens (the music server, say). So PN gathers only from a box
  listed in `OverflowBoxes`:
  ```powershell
  OverflowBoxes = @(
      @{ Host = 'box2.example.net'; User = 'u456'; Path = '/home/u456/overflow' }
  )
  ```
  - **Exact match.** Host (in any case), user and path must match exactly. The path is
    normalised (no doubled or trailing `/`) but never matched as a prefix. Add `Port = <n>`
    to pin the port too.
  - **Each spelling of a host.** A box one stack reaches by IP and another by name needs
    one entry for each.
  - **Fail closed.** An empty or missing list allows no box. Each declaration left out is
    logged as a `WARN` that names it and gives the entry to add. A malformed entry stops
    the config from loading.
  - **Restart to apply.** The watcher reads the list at startup.
- **Derived from the registry.** The stack declares its box at check-in; PN reads the
  `overflow_*` fields off `GET /downloader/workers`, including departed rows, because a
  box still holds albums after its stack has gone.
- **Deduplicated.** One source per distinct box, keyed on the host-key digest plus the
  normalised path — never the host name, which may be an IP on one stack and a name on
  another. The source is named `ovf-<8 hex>`, stable across runs.
- **Tier 1.** A batch takes overflow albums only when the stacks cannot fill it
  (`Get-PnSourceTier`; the selection sorts by tier before age).
- **PN's own key.** The source uses `SshKeyPath` from this config and the user the stack
  declared, so the box's `authorized_keys` must hold PN's public key.
- **Verify the box first.** Claims need GNU `find`/`stat`/`mv` and one filesystem under
  the overflow path: run `verify-claims.ps1` against it before anything depends on it.

### Platinum Notes settings the pipeline depends on

Set these in Platinum Notes' own **Personalize** tab. Each one fails silently at runtime
if it is wrong, so `Start-PnPipeline` checks all three at startup and refuses to run on a
mismatch rather than losing a batch to it.

| PN setting                    | Required value        | What goes wrong otherwise                                                         |
| ----------------------------- | --------------------- | --------------------------------------------------------------------------------- |
| Output folder                 | exactly `PnOutputDir` | Collect looks in an empty directory and reports a systemic stop                   |
| Mirror input folder structure | **on**                | outputs land flat and identically named tracks across albums overwrite each other |
| Same folder as input          | **off**               | output is written beside the input and never reaches `PnOutputDir`                |

Note that Platinum Notes has **no input-folder setting**. `PnInputDir` is the pipeline's
own staging directory and can be any path you like — it is what gets handed to ADD FOLDER.
Only `PnOutputDir` has to agree with Platinum Notes.

## Why this needs a logged-on session

Platinum Notes' START PROCESSING button is not reachable through UI Automation, so the
pipeline clicks it synthetically. That needs a real rendering desktop, which means **this
cannot run as a Windows service**.

A session that is merely *alive* is not enough — it has to be **rendering**. Windows stops
rendering a session the moment its RDP client disconnects or minimises, and every click
then lands nowhere: the log shows `Foreground is: no foreground window at all` followed by
`ADD FOLDER did not open the Browse For Folder dialog`. Nothing in the code can work around
that; there is no desktop to click on.

**The durable answer is auto-logon to the console session**, which renders whether anyone
is connected or not. `Set-PnUnattendedDesktop.ps1` stops the desktop locking or blanking
(the machine inactivity limit is usually the real culprit on a server), and `DEPLOY.md`
step 10 is the full procedure, including setting auto-logon with Sysinternals Autologon so
the password is an LSA secret rather than clear text in the registry.

If you do connect over RDP, that takes the session off the console, so put it back from an
**elevated** prompt before you leave:

```powershell
# Find your session id
query session

# Redirect it to the console so it keeps rendering after you disconnect
tscon <sessionid> /dest:console
```

`tscon` drops your connection immediately — that is the success case. `Reconnect-PnConsole.ps1`
does this automatically when registered as a SYSTEM task against session-disconnect event 24;
`Register-PnReconnectTask.ps1` registers it; see `DEPLOY.md` step 10. It waits 20 seconds and
acts only on a session still disconnected then: connecting over RDP briefly disconnects the
console session as well, and acting at once ended the new connection.

Disconnecting with the RDP window's X button keeps the session alive; **signing out ends it
and kills the pipeline mid-batch**. The two are not the same thing.

## Setup

1. Copy `config.example.psd1` to `config.psd1` and edit it. `PnOutputDir` **must equal
   Platinum Notes' own output folder** — see the settings table above. `PnInputDir` is the
   pipeline's own staging directory and can be anywhere.
2. Fill in the Download Server connection, then pin the host key:
   `.\pn-pipeline.ps1 scan-hostkey`
3. Create the working directories: `.\pn-pipeline.ps1 status`
4. Register the watcher to start at logon, **elevated, as the pipeline account**:

```powershell
.\Register-PnScheduledTask.ps1 -WhatIf    # what it would register
.\Register-PnScheduledTask.ps1
```

   Do not hand-roll this with a bare `Register-ScheduledTask`. Three of the cmdlet's
   defaults are wrong for a long-running watcher and each one fails hours later:
   `ExecutionTimeLimit` defaults to **3 days**, so Task Scheduler kills the watcher
   mid-batch at 72 hours; the logon type must be `Interactive`, because "run whether the
   user is logged on or not" puts the task in session 0 where there is no desktop to
   click on; and `MultipleInstancesPolicy` should be `IgnoreNew`. The script sets all
   three, then prints the registered definition back and cross-checks it against
   auto-logon. `DEPLOY.md` step 12 has the full reasoning.

   An **At logon** trigger fires at the *next* logon — it does not start the watcher now.

## Daily use

**Use `pn-control.ps1`, not the raw commands below.** It manages the watcher **process**
and the flags **together**; `pn-pipeline.ps1 enable`/`disable` only write a flag file and
neither starts nor stops anything, so `Enabled True` with a dead watcher looks exactly
like a healthy idle pipeline. `DEPLOY.md` §Day-to-day is the operational reference and is
kept current; this section covers only the raw commands it wraps.

```powershell
.\pn-control.ps1 start              # enable, and make sure a watcher is actually running
.\pn-control.ps1 stop               # finish the BATCH in flight, then stop -- and wait for it
.\pn-control.ps1 stop -Phase        # stop when the current PHASE returns, holding the batch
.\pn-control.ps1 stop -Now          # disable and kill immediately
.\pn-control.ps1 status             # flags, batch, whether a watcher is alive, heartbeat, verdict
.\pn-control.ps1 watch              # live view (Ctrl+C stops watching, never the pipeline)
```

The raw commands, which the above wrap:

```powershell
.\pn-pipeline.ps1 status            # enabled? which batch, which phase, how many albums
.\pn-pipeline.ps1 enable            # set the flag ONLY -- starts no process
.\pn-pipeline.ps1 disable           # clear the flag ONLY -- stops no process
.\pn-pipeline.ps1 drain             # finish the batch in flight, then exit cleanly
.\pn-pipeline.ps1 drain -Phase      # exit when the current phase returns, holding the batch
.\pn-pipeline.ps1 retry -Album 'Artist\Album'
.\pn-pipeline.ps1 retry -Batch '2026-08-27T072814'   # revive a batch the watcher abandoned
.\pn-pipeline.ps1 scan-hostkey      # read the server's host key for SshHostKeyFingerprint
```

> **`disable` together with a pending stop never exits.** A disabled watcher never reaches
> the drain check, so it sleeps for ever. `pn-control.ps1 stop` refuses to request one on a
> disabled pipeline, and `status` reports `STUCK` rather than promising an exit that cannot
> come. `enable` **clears** a pending stop, so re-enabling is not the way out of it: it
> takes `start` then `stop` again, or `stop -Now`.

**Quarantined albums now retry themselves.** When Collect or Ship gives up on an album it
*quarantines that album* — both halves saved under `failed\<batch>\<album>\`, beside a
`verdict.json` recording why — and lets the rest of the batch finish normally. From 2.29.0
the next batch picks it up on its own: `failed\` is registered as a reserved download
source called **`retry`**, offered *ahead* of the download stacks, so a quarantined album
re-enters as an ordinary manifest entry and goes through Process, Collect and Ship exactly
like any other. A retry that works deletes its own `failed\` entry, the same way Pull
deletes an album from the stack it came from.

**`failed\` is a queue, not an archive, and the policy is deliberately harsh.** An album is
either processed or it is deleted, and the route to deletion runs through its retries.
Nothing is kept on a timer — there is no retention window anywhere in the sweep. This is a
pipeline, and anything sitting in it that cannot move is a blockage: `FailedDir` hangs off
`Root`, which on this deployment is the same volume that sizes every batch.

`MaxQuarantineAttempts` (default **2**) is how many quarantines an album may accrue before
it is **condemned** — deleted from `failed\` at the next Housekeep, with a `WARN` line
naming the album, its last failure and the batch it came from. That line is written
**before** the delete; if the log cannot be written, the album is left for the next sweep
rather than deleted without a record. One ntfy alert covers the whole sweep, never one per
album.

A log another process holds open without write-sharing (an AV scanner, a backup agent, an
operator's `tail -F`) no longer loses lines: `Write-PnLog` retries for about 1.5 s, then
writes to `pipeline-<date>.fallback.log` beside it. Read both when reconstructing a day.
Use `Get-Content -Wait` to follow the log; MSYS `tail -F` locks it outright.

Only audio ships. Artwork, cue sheets, NFOs and every other non-audio file are dropped with
the staging tree, whether at the album's top level or in a subfolder.

> **Condemning destroys the only copy.** Pull deletes an album from its source the moment
> the local copy verifies, so by the time anything is condemned, the `failed\` entry is the
> only copy in existence. The `WARN` line is the only record that will remain. If you want
> the album back, download it again.

**Downloading it again gives it a full budget.** The counter is deleted with the album it
counted, so a fresh copy is a fresh album. That is not housekeeping: the counter is keyed
on `Artist\Album` plus track count and bytes, so an identical re-download resolves to the
same key — had the counter survived, the new copy would have been condemned at its *first*
quarantine with no retry at all. The one exception is a counter shared with a second
origin's copy that is still waiting its turn; that one is kept, because its budget is
genuinely spent.

Three classes are deleted without ever being retried, because no retry could reach them:

- A **MAX_PATH** quarantine. The mastered path length is the same every run, so retrying
  could only fail identically — it is deleted on its *first* quarantine rather than burning
  `MaxQuarantineAttempts` full Platinum Notes passes to prove it. To get such an album:
  download it again under a shorter name, or first shorten `PnOutputDir` / raise
  `MaxOutputPathLength` so the next one fits.
- An entry whose saved `input\` half holds no audio — no batch could ever stage it.
- `failed\orphaned-output-*`, which carries no album identity at all. It holds only
  mastered outputs; the inputs they belonged to were either shipped or saved as their own
  entry. Its "deleted" line is written before the delete and names the album directories
  it held, as does the Stage line that created it.

**`retry -Album` is still there** for a deliberate second look: it clears *both* counters
(the pull one and the quarantine one) and restores the saved input to the staging tree, so
an album that had spent its budget is offered again on the next batch.

`retry -Batch` exists for a batch marked **abandoned**, which today nothing produces: Ship
was the only phase that returned a terminal verdict and it now quarantines instead. The
machinery stays as a guard — if any phase ever returns one again, the 5-minute watchdog
must not resurrect that batch for ever, which is exactly what it did ten times over 699MB
on 2026-08-27.

Know its limit before relying on it: an abandoned batch keeps its mastered outputs in
`PnOutputDir`, and the **next** batch's Stage correctly refuses to merge them into its own
and quarantines them to `failed\orphaned-output-*`. So `retry -Batch` only restores
something useful if it is used before the next batch runs. That is why Ship no longer takes
this route — measured 2026-08-27, the outputs were gone one Stage later.

**Since 2.29.0 that window is shorter still.** Those `orphaned-output-*` directories carry
no album identity, so no batch can ever reprocess them, and the condemned sweep deletes
them at the *next* Housekeep with no age window at all. `retry -Batch` is now a
same-batch escape hatch or nothing.

The two are not interchangeable in any case, because the attempt counters live in separate
namespaces: **Pull counts against the album**, **Ship counts against the batch**.

`disable` is the switch to use for weeks with no downloads: the loop only sleeps, so there
is no SSH and no polling.

### Running a fixed number of batches

`pn-control.ps1` can give the watcher a **batch budget**: a number of batches to run, after
which it stops on its own.

```powershell
.\pn-control.ps1 start -Batches 1     # run one batch (assemble through housekeep), then stop
.\pn-control.ps1 budget               # how many are left, or "unlimited"
.\pn-control.ps1 budget -Add 2        # top up, even while a batch is running
.\pn-control.ps1 budget -Batches 0    # finish the current batch, start no other
.\pn-control.ps1 budget -Clear        # unlimited again
```

- **Only a batch that reaches `done` spends budget.** Idle polls, transient retries and an
  abandoned batch spend nothing. A batch whose every album was ceded to another pipeline still
  reaches `done`, so it counts.
- **Checked only between batches.** A batch in flight always finishes, including one that was
  already running when the budget was set; it counts.
- **When the last batch completes** the log says `batch budget spent after batch <id>`, one
  ntfy alert goes out, and the watcher exits. After `-Batches 0` there is no alert: that stop
  was your own, exactly as `stop` sends none. The scheduled task's 5-minute watchdog restarts
  it, and each restart logs `batch budget spent (N of N), stopping` and exits again with no
  further alert, the same log noise a drained watcher makes. `status` says
  `STOPPED - batch budget spent`.
- **`start` after a spent budget runs without a limit**: it clears the spent budget and
  starts, in one command. `start -Batches N` sets a new budget and starts instead. A budget
  that still has batches left is kept by a plain `start`. `enable` never touches it.
- **Two accepted edges.** `-Batches N` is measured from the watcher's count, so a set landing at
  the very moment a batch completes can grant one batch fewer (`-Add` has no such race). A
  watcher that dies in the instant between a batch reaching `done` and counting it lets one
  extra batch run.
- State lives in `StateDir\batch-budget` (written only by `pn-control.ps1`) and
  `StateDir\batch-budget-spent` (written only by the watcher, a lifetime count). A corrupt
  `batch-budget` reads as **no budget**, with one `WARN`, never as zero.

### Running a fixed number of tracks

On a box with a daily CPU allowance (a shared server under a fair-use policy), a number of
batches is the wrong measure: it runs too long or too short depending on the batch. A **track
budget** says how many tracks (files) to process, however many batches that takes:

```powershell
.\pn-control.ps1 start -Tracks 2000   # about 2000 tracks, then stop
.\pn-control.ps1 budget               # "N of M track(s) remaining"
.\pn-control.ps1 budget -Add 500      # top up; -Add is in the unit of the active budget
.\pn-control.ps1 budget -Tracks 0     # finish the current batch, start no other
```

- **Batches are still `BatchTargetTracks` at most, and the last one is cut to fit.** With a
  target of 500 and `-Tracks 1200`, the batches are 500, 500 and 200. A budget never makes a
  batch bigger than the config says, so the box's storage sizing still holds. `BatchMaxGB`
  and the disk checks apply as always.
- **It can overshoot by one artist, never more.** An artist is never split across batches, so
  when the next artist in line holds more tracks than are left, the last batch takes it
  whole: 30 tracks left and a 45-track artist is a 45-track batch. `budget` and the log then
  say e.g. `SPENT (1215 of 1200 track(s))`. `budget -Add 500` then gives 500 more, not 485:
  the overshoot already ran and is not taken out of the top-up. (An artist larger than
  `BatchTargetTracks` still gets a batch of its own, budget or not, as it always did.)
- **Only tracks Platinum Notes saw count**, because the budget stands in for CPU time: shipped
  albums, and albums quarantined after mastering (at Collect or Ship). Albums ceded to another
  pipeline and albums quarantined at Pull or Stage never reached Platinum Notes, so they spend
  nothing. Counted when the batch reaches `done`, like the batch budget, and checked only
  between batches, so a batch in flight always finishes.
- **One budget at a time.** `-Tracks` replaces a batch budget and `-Batches` replaces a track
  budget. Everything else is the batch budget's behaviour above: `start` after a spent budget
  runs without a limit, the alert, the watchdog's log noise, `enable` never touches it. The
  log and `status` say `track budget` where a batch budget says `batch budget`.
- The capped target is visible in Assemble's `enumerating ... - target N track(s)` line.
  Daily repetition is a scheduled `start -Tracks N`, not something the watcher does itself.

### Safety stops (2.53.0)

The watcher exits, holding the batch exactly where it is, when the gate cannot vouch for the
staging trees, the disk or a delete. It alerts once (hourly while it lasts) and resumes by
itself when the cause clears. `pn-control status` shows it as `HELD`.

| Key | Means | Do |
|---|---|---|
| `strays:<folder>` | files in `PnInputDir`/`PnOutputDir` the active batch does not own | move them out, `pn-control start` |
| `manifest-missing:<batch>` | the batch marker names a batch with no manifest (Root lost) | `pn-pipeline.ps1 adopt` |
| `brake:<volume>` | under `DiskBrakeGB` free | free space; it resumes at `DiskBrakeGB` + 5 GB |
| `room:<volume>` | a Pull chunk or a copy into `failed\` would leave the volume under `DiskBrakeGB` | free space; it clears when the phase completes |
| `count:<batch>` | PN wrote outputs the batch did not hand it, or Housekeep met a pending album | read the message; move the named files out |
| `delete:<reason>` | a delete failed its own check | a bug: keep the log, report it |
| `brake-short:<batch>` | the brake fired again after the automatic redo | free space, `retry -Batch` |
| `brake-resume:<batch>` | the resume click failed three times | check the console session, `pn-control start` |

`.\diagnose-strays.ps1` (read-only) lists what in the staging trees the active batch owns
and what it does not. `.\pn-pipeline.ps1 adopt` restores a lost manifest from
`PnInputDir\.pn-batch.json`; it refuses when there is no marker, when the batch already has a
manifest, or while another batch is active.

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

Items 1 and 2 below were **settled on 2026-08-21** by a live run on the dev box (3 albums
across 3 artists, real audio, real Platinum Notes). They are recorded because both were
surprises and both are easy to undo by accident.

1. **Mirrored output paths — confirmed, but only via ADD FOLDER.** PN writes
   `<PnOutputDir>\Artist\Album\track_pn.mp3` and namespaces outputs per album, exactly as
   Collect assumes. This holds **only** when the batch is handed over with ADD FOLDER.
   Feeding individual file paths over the `mik-pnpipe` named pipe gives PN no folder to
   mirror: every output lands flat in `PnOutputDir` and identically named tracks across
   albums silently overwrite one another (two albums each holding `01 track.flac`
   produced *one* file). `Invoke-PnAddFolder` is therefore the only enqueue path here.

   The module's pipe-feeding helpers were deleted in 2.15.0: they had been kept "for the
   standalone `tools/Invoke-PlatinumNotes.ps1` driver", which turned out not to use them —
   that script is self-contained and carries its own `Send-PnPaths`. Nothing called them.
   The pipe itself is still used, for one thing only: `Start-PnApplication` waits for
   `\\.\pipe\mik-pnpipe` to appear as the signal that PN's main window has activated.
2. **A file appearing is not a file finished.** PN creates an output at the *start* of
   writing it, so "the expected number of files exist" does not mean the batch is done.
   `Wait-PnOutput` requires the output set to stop changing for `SettleSeconds` and
   Collect waits for every file to be closed. Without that, Ship copies a track PN still
   holds open — and a truncated file would copy cleanly, verify size-for-size against its
   own truncated source, ship, and then be deleted by Housekeep.
3. **The click target.** The click points are fixed offsets from Platinum Notes' window
   edges, but Platinum Notes scales its whole layout with the window size — so they are
   right only at the screen size they were proven at. MEASURED 2026-09-13: at a 1024×768
   console both points land on their buttons; on a 1920×1080 RDP session with PN maximised
   ADD FOLDER lands on empty space. Test from the console with nobody connected, and again
   after any change to its resolution — `DEPLOY.md` step 11 runs `diagnose-clicks.ps1` and
   `Test-PnHandover.ps1` that way. If the watcher runs at a *lower* integrity level than
   Platinum Notes, Windows blocks the synthetic input entirely and the symptom is identical
   to a missed click — run both elevated or neither.
4. **Whether an already-processed file is skipped — SETTLED 2026-08-23.** Platinum Notes
   writes the `PlatinumNotes` tag to the **output only**; inputs are left untouched. So a
   restaged album looks brand new to PN and `retry` produces a full set of outputs. There is
   no quarantine loop of this shape, and no tag-stripping is needed on the retry path — the
   contingency once planned for it is withdrawn. An album that quarantines twice has a real
   cause.

## Running more than one pipeline

Two or more Windows boxes, each with its own Platinum Notes, can gather from the same
download stacks. Give each a different `PipelineName` in its config (the default is the
computer name), and a unique computer name: a box's claim identity is derived from its hostname,
so deleting `StateDir` or redeploying keeps it, and two machines sharing both a hostname and a
`PipelineName` would be treated as one box. Nothing else is shared or coordinated: exclusion lives
on the stacks.

- **Claim.** Assemble renames each album it takes into
  `<CompletedPath>/.pn-claim/<PipelineName>/<BatchId>/aNNNN`. Only one box's rename can
  succeed; the other drops that album and refills its batch once.
- **Commit.** Pull moves the batch in chunks of `PullChunkGB` and, after each chunk, renames
  the verified albums into `.committed/` and empties them — the stack frees space as the
  batch moves. Only a committed album is that box's; a copy whose claim was released
  meanwhile is discarded (`ceded` in the manifest and in `pn-report`). An album that fails
  does not stop the later chunks; they are pulled in the same pass and the failure is retried
  on the next tick. Only a stack that stops answering (nothing pulled and its claim touch
  unanswered, or its transfer threw) sits out the rest of the pass, and its albums spend no
  attempts doing so. A claimed album's staged copy is never trusted on resume: it is pulled
  again, verified against its slot, and only then committed. Pull attempt counters are kept
  per stack, and `retry -Album` clears every stack's.
- **Release.** Any box returns another box's claims once they have been untouched for
  `ClaimReleaseMinutes`. That is safe at any moment, because ownership is decided at commit;
  the setting trades wasted transfer against held space.
- **Failures (2.51.0).** A failed pull is charged to an album only when the stack answered
  about that album, or when the stack still answers its claim touch. A stack that is down
  (its claim touch unanswered, its claim route unreachable, or its transfer threw) sits out
  the rest of the pass and costs its albums nothing; if it is still down
  `SourceDownCedeMinutes` (default 30, `0` = never) after this batch first found it down, its
  remaining albums are **ceded** out of the batch, uncounted, and the batch carries on. When a
  batch gives up on an album (`MaxTransientAttempts` charged failures), its claim is released
  at once and it **cools off** for 1h, then 6h, then 24h (`PullCoolOffHours`) before this box
  selects it again; one more give-up moves it to `<CompletedPath>/.pn-failed/<date>/`.
  `.pn-failed` is deleted after `StackFailedRetentionDays`; `0` keeps it for examination.
  `pn-pipeline.ps1 retry -Source <name>` clears one stack's cool-offs after a known outage.
- **A stack that refuses claims** is left out of the batch, so the other stacks fill it. It is
  refused when the stack lacks the shell tools claims need, when another box's token owns this
  box's `PipelineName` there, or when a claim on it copied instead of renaming. The first two are
  re-checked after 1, 2, 5, 10, 15 and 30 minutes (at the first Assemble after each), and if still
  refused after that, not again until the watcher restarts. A copied claim is never re-checked
  during a run, because checking it means making a real claim that could copy again. A probe
  that gets no answer at all is an outage, not a refusal: it is asked again at the next Assemble
  and never counts toward giving up; since 2.50.2 its line quotes what the probe hit (the
  session's error, or the reply that lacked its end marker). The log says `source '<name>' was NOT gathered from` at
  each check; ntfy alerts when the refused set changes, when re-checks give up, and when a stack
  works again. All of it is in the watcher's memory: **stop and start the watcher to try every
  stack again at once.**

`.\pn-pipeline.ps1 claims` shows every box's claims and `.pn-failed` entries;
`.\pn-pipeline.ps1 release-claims -Pipeline <name> [-Force]` releases sooner than the
automatic path. Design: `docs/superpowers/specs/2026-09-13-pn-parallel-pipeline-claims-design.md`.
Before trusting a new stack with claims, run `verify-claims.ps1` against a scratch root on it.

The exclusion rests on POSIX `rename(2)` on the stacks. A Windows directory rename is NOT
exclusive — two processes renaming one directory can both succeed — so the Local transfer
(tests and the `verify-*.ps1` harnesses only) serializes its claim operations under a
machine-wide mutex instead. See the header of `Private/ClaimsLocal.ps1`.

**The destination is exclusive too (2.31.0).** Ship uploads each album into a hidden
`.pn-ship+<PipelineName>+<token>+<BatchId>+<slot>` beside its destination and renames it into place;
the rename fails when another release already holds the name, so the second goes to
`Album (2)`. Two boxes shipping the SAME release -- the same file names and sizes, as when two
stacks downloaded one release -- end with ONE copy: a box that finds its own files already in
`Album` treats that as landed and deletes its redundant upload, whether it notices before
uploading or only when its rename is refused. Before relying on it, run `verify-ship-rename.ps1` against the destination and
confirm the importer ignores dot-directories (beets does by default; an `ignore:` key in its
config replaces that default).

**Moving albums out of the destination by hand.** The temporary lives INSIDE the artist
directory, so moving a whole `Artist` folder while a box is shipping to that artist takes the
in-flight upload with it: that album's rename fails and Ship retries it, and the
`.pn-ship+…` folder is left wherever the artist went. The hourly sweep only looks under
`MusicDownloadPath`, so nothing ever removes it there (the importer ignores it). Move album
folders rather than artist folders, or move while `pn-control.ps1 status` shows no batch at
`collected`, or delete `.pn-ship+*` folders you find at the new location.

## Tests

```powershell
powershell.exe -NoProfile -Command "Import-Module Pester -MinimumVersion 5.0; Invoke-Pester tools\pn-pipeline\tests"
```

No Platinum Notes, no desktop and no network required: both seams have mocks. Expect
**1,678 passed, 0 failed — and 0 skipped** (2.53.1, 2026-10-16; about 13 minutes).

> **`Skipped` is the number to read, not just `Failed`.** 60 tests across six files run the
> real claim and ship shell commands through **Git Bash**, and they are the only
> behavioural coverage of the production (WinSCP) claim seam — whose 13 methods are
> otherwise kept in step with the Local seam by hand. Without Git for Windows they skip,
> the run still says `Failed: 0`, and it reads as a pass. The suite prints
> `WARNING: Git Bash not found` when that happens; install Git and run it again.
>
> Run it under **Windows PowerShell 5.1**, not pwsh 7 — four child-process tests fail
> under 7 for launcher reasons that have nothing to do with the code.

**End-to-end scripts**, which need a real server and are run by hand:

| Script | Proves |
| --- | --- |
| `verify-claims.ps1` | two pipelines racing for the same albums claim disjoint sets |
| `verify-multisource.ps1` | a batch assembled and pulled across several download stacks |
| `verify-fleet-gather.ps1` | the Seekr registry drives which stacks are gathered from |
| `verify-ship-rename.ps1` | Ship's temp-then-rename lands albums atomically at the destination |
| `verify-dead-stack.ps1` | the REAL WinSCP seam on a stack that never answers (192.0.2.1) or refuses (127.0.0.1:1): Pull records the outage, charges nothing and cedes past `SourceDownCedeMinutes`. Needs no server. Measured 2026-09-30, `SshTimeoutSeconds` 30: each claim call costs ~24 s on a silent box and ~2.6 s on a refusing one, so a Pull pass on a silent box takes ~48 s (~96 s for the pass that cedes) |
| `verify-midtransfer-death.ps1` | a REAL stack dying with Pull transfers in flight: PN reaches it through a local relay that goes silent after a set number of bytes, and back. Checks: nothing charged, outage recorded; revived inside the budget, every album commits whole; dead past it, the batch cedes and the releases land on revival. Works only in a `<home>/pn-deadtest-*` scratch root it removes. Run on box1 2026-09-30, all checks passed: the pass the box dies in takes ~5.7 min (the stalled transfer waits out WinSCP's timeouts), and a claim call to a box that accepts TCP but never answers ~3 min, so the ceding pass took ~6.2 min, half of it the end-of-Pull cleanup call to the dead box. Since that call is skipped for a source down in the pass, the ceding pass ends at the cede (281 s on the re-run, all of it the claim-state read and touch before it; those vary run to run on that loaded host) |

### Mutation coverage

```powershell
powershell.exe -NoProfile -Command "Import-Module Pester -MinimumVersion 5.0; .\Measure-PnMutationCoverage.ps1"
```

A full run takes about **three hours** (387 mutations took 3h05m on 2026-10-16; the rate
falls as it goes). The harness prints one line per mutation as it starts — count, time,
elapsed, ETA, the mutation's name and file — so a run is never silent: if the newest line
is far older than the spacing between earlier ones, the mutation it names is stuck.

**Prefer `Watch-PnMutationRun.ps1`**, which runs exactly that and adds progress from a
second shell (`-Report`) and four preflight guards:

```powershell
powershell.exe -NoProfile -File .\Watch-PnMutationRun.ps1
powershell.exe -NoProfile -File .\Watch-PnMutationRun.ps1 -Report
```

It refuses to start if `$ErrorActionPreference` is not `Continue` (a process-level `Stop`
makes every mutation that deletes an `-ErrorAction Stop` unkillable, so they report as
survivors — and it can fake a *kill* just as easily, which voids the whole run), if Git
Bash is missing, if it is running under pwsh 7, or if any anchor does not match exactly
once. It also checks the tree on the way out, because a run that is **killed** skips the
restore `finally` and leaves mutated source on disk.

**A green test that has never been red is an assertion about nothing.** Several of the
2.29.0 tests were written alongside their implementation and passed on the first run, so
they had never been observed to fail. This breaks one specific behaviour at a time, runs
the suites, and reports two things that should both be empty: mutations that killed
*nothing* (a behaviour under no observation) and tests that no mutation could kill (an
assertion under no pressure). **95 of 95 as of 2026-09-12**, across `Disk.ps1`,
`Quarantine.ps1`, `Transfer.ps1`, `Config.ps1`, `Phases.ps1` and `Invoke-PnCommand.ps1`.

Five real gaps, and two of them were in tests that long predate this work:

- `reads the timestamp back as UTC…` never executed the `[datetime]` branch at all.
  Measured 2026-09-12: **PowerShell 5.1's `ConvertFrom-Json` returns a `String` for an
  ISO-8601 field, while PowerShell 7 returns a Local-kind `[datetime]`** — so feeding it a
  live `ConvertFrom-Json` result tested only the safe path on 5.1, and deleting the
  `.ToUniversalTime()` from the other one left the test green.
- `reads a fleet entry back to its ORIGINAL RelPath` could not tell the verdict from the
  path, because one is derived from the other and they agree for every entry written.
- Nothing covered the `input`+`output` **pair** requirement, which is what stops an album
  legitimately named `input` being read as an entry whose parent is the artist directory.
- `disposes every built transfer, and tolerates being disposed twice` asserted only the
  second half — and two `Dispose()` calls not throwing is equally true of a `Dispose` that
  does nothing at all.
- `allows a ratio above 1.0` used a free-space figure where the *default* ratio refuses
  too, so it passed whether the ratio was read or not.

It edits source files in place and restores them from their original bytes in a `finally`;
it refuses to start if those files are dirty in git, so a crash mid-run is always
recoverable with `git checkout -- tools/pn-pipeline`.

**A mutation that does not apply is reported separately, never counted as a pass.** The
source it was written against can move, and a silently unapplied mutation looks exactly
like a behaviour nobody broke. For the same reason the failing test's name is read from
Pester's `ExpandedName` rather than by splitting `ExpandedPath` on `.` — several test names
here contain a dot, and truncating them made four tests that *were* killed report as
unkillable.

Two habits the suite depends on, worth keeping when adding tests:

- `TestDrive` lives for the whole `Describe`, not per `It`. A fixture that only *creates*
  its directory inherits whatever the previous test left there, which silently changes
  what is being asserted. Clear it.
- Album names are full of `[` and `]`. Anything that takes a path must use `-LiteralPath`,
  and a wildcard copy (`Copy-Item -Path <dir>\*`) matches nothing for those names — use
  `Copy-PnDirectoryFile`.

The watcher-level tests load configs through `Get-PnConfig`, whose `DiskBrakeGB` default is 5, so the suite needs at least 10 GB free on the TestDrive volume.

## Troubleshooting

### Tracing what happened

Since 2.51.0 every decision the Pull failure handling makes is ONE log line shaped

    <what happened>; cause: <the evidence>; next: <consequence, and when it is looked at again>

under its own event, so filtering the log by event shows everything one mechanism did:

| Event | When | Album column |
| --- | --- | --- |
| `attempt` | A failure is charged to an album (attempt n of `MaxTransientAttempts`) | yes |
| `not-charged` | A failure is NOT charged because its stack is down | yes |
| `outage` | A stack is found DOWN; is still down at the end of a pass; is UP again | no |
| `cede` | A stack down past `SourceDownCedeMinutes` is ceded out of the batch (a summary line, then one per album) | summary no, per album yes |
| `giveup` | A batch gives up on an album: which give-up of the ladder, the release outcome, the not-before time | yes |
| `pn-failed` | A give-up past the ladder moves the album to `.pn-failed` (or could not) | yes |
| `release` | A claim release that could not land earlier landed, or is still pending (once per album) | yes |
| `cooloff` | Selection skipped cooling albums on a stack; logged only when the count changes | no |
| `operator` | `retry -Source`, `-Album` or `-Batch` changed state | as applicable |

One album's or one stack's whole history, oldest first, across the daily logs:

    .\pn-pipeline.ps1 trace -Album 'Artist\Album'
    .\pn-pipeline.ps1 trace -Source <name> -Days 2

Rule of thumb: the last `pull` line of a pass, `pass summary: ...`, says what the pass did and
why the batch is or is not still in Pull.

| Symptom                                         | Cause                                           | Fix                                                                 |
| ----------------------------------------------- | ----------------------------------------------- | ------------------------------------------------------------------- |
| `WARN cede ceded N album(s) from '<src>' out of this batch` | That stack was down longer than `SourceDownCedeMinutes` | Nothing to do: its albums are back on the stack, uncounted, for any pipeline. If it stays down, fix the stack |
| `status` shows `Cooling  N album(s) cooling off after failed pulls` | A batch gave up on those albums; each waits out its cool-off (1h, 6h, 24h) before this box selects it again | Nothing to do. After a known outage, `.\pn-pipeline.ps1 retry -Source <name>` clears that stack's cool-offs at once |
| "Another PnPipeline watcher is already running" | The mutex is held                               | Check for a second `powershell.exe` running the watcher             |
| Systemic stop: "no outputs found"               | PN's output folder or mirroring setting changed | Fix PN's settings so they match `PnOutputDir`, then re-enable       |
| "NOT gathered from: cannot claim: the claim capability probe got no answer (...)" | The session to that source failed before the probe could run, or its reply was cut short | Read the text in brackets: `Authentication failed` = PN's key is not authorised there; a host-key error = the declared fingerprint is wrong; `the reply carried no PN_CAP_DONE` = the server's shell mangled the command. Asked again at every Assemble, never given up on |
| Systemic stop: "could not empty ..."            | A file in the staging trees is locked           | Since 2.50.1 Housekeep stops a Platinum Notes still holding a staged file and retries, and the message names the file. If it still stops, something else holds that file: release it, then re-enable |
| Orphaned output quarantined at Stage            | A previous batch died before Housekeep          | The current batch is unaffected. **Inspect it now if you want it**: since 2.29.0 the condemned sweep deletes `failed\orphaned-output-*` when this batch retires — it carries no album identity, so no batch could ever reprocess it |
| Album in `failed\` with an `input\` folder      | Collect found fewer outputs than expected       | Nothing to do since 2.29.0 — the `retry` source offers it to the next batch on its own. `retry -Album` still forces it and clears both counters |
| `WARN cleanup ... condemned and DELETED from failed\` | The album spent its `MaxQuarantineAttempts` budget, or was a permanent class | This is the design working, and that line is the **only** remaining record of the album. It names the last failure reason; if many share one, fix that cause. Raise `MaxQuarantineAttempts` only if PN genuinely succeeds on a third pass |
| `WARN cleanup ... condemned, but it could not be deleted` | A file in the entry is locked — usually Platinum Notes still holding an output | Nothing to do; the next Housekeep tries again. The sweep is best-effort per entry and never fails the phase |
| `failed\` never shrinks                         | The pipeline is not reaching Housekeep — the sweep runs there | Check the log for a batch stuck before `batch retired` |
| `ERROR quarantine ... ship failed N time(s) and gave up` | Ship could not place that album after its full retry budget | Read the reason it logged and fix it at the destination. The rest of the batch shipped normally, and since 2.29.0 the next batch retries this album on its own — but only `MaxQuarantineAttempts` times, so fix the cause before the budget runs out or it is deleted |
| `ERROR quarantine ... expected N output(s), found M; no output for '<track>'` | Platinum Notes did not produce every track. The named tracks are the ones with no `_pn` output (the first five, sorted) | Nothing to do since 2.29.0 — the next batch puts it through PN again by itself, up to `MaxQuarantineAttempts` times. Checked at Collect **and** again at Ship, because only the second is the moment the bytes leave |
| `ERROR quarantine ... Platinum Notes cannot open ... reaches N characters` | A track's mastered path hits MAX_PATH | PN skips those **silently**, so the album would come back short with no reason given. **Not retried, and deleted when the batch retires** — the path length is the same every run, and Pull already removed it from the source, so that is the only copy. Download it again under a shorter name, or first shorten `PnOutputDir` / raise `MaxOutputPathLength` — see below |
| `ERROR quarantine ... Platinum Notes still had '...' open` | The readiness wait timed out with PN still writing that album | Usually PN being slow. `retry -Album` re-runs it. Shipping it would have sent a truncated file that verifies perfectly against itself |
| `status` shows an **abandoned** batch           | Some phase returned a terminal verdict — nothing does today | Read the reason it prints, fix the cause, then `retry -Batch <id>` **before the next batch runs**. Recovering by hand from `failed\orphaned-output-*` is no longer a fallback: since 2.29.0 the sweep deletes those at the next Housekeep |
| `ERROR handover to Platinum Notes failed (attempt N), batch held` | ADD FOLDER or START did not take | Normally self-clearing — it retries on the next tick. Bounded by `MaxTransientAttempts`; see the two rows below for what happens when it runs out |
| `WARN handover failed N time(s), but M output(s) ... already mastered` | Platinum Notes crashed mid-batch and could not be re-driven | Nothing to do. PN demonstrably ran, so the batch advances to Collect, which ships the complete albums and quarantines the short ones for `retry -Album` |
| `ERROR process pipeline failure, not N bad album(s): Platinum Notes could not be driven ...` or `... handover to Platinum Notes failed ... and mastered nothing` | PN is down, misconfigured, the desktop is not rendering, or PN came up un-maximised (2026-10-07) -- or PN kept vanishing mid-batch | Fix PN (check `Test-PnUnattendedDesktop.ps1`, then `Test-PnHandover.ps1` at the console), then `retry -Batch <id>` and re-enable. **Since 2.52.0 an outage never quarantines**: the albums stay staged in `PnInputDir`, nothing is copied to `failed\`, and no album spends a retry, however long it lasts. The watcher re-drives it once per restart |
| `ERROR <phase> pipeline failure, not N bad album(s): ... More than MaxBatchQuarantines (M) ...` | Process, Collect or Ship would have quarantined more than `MaxBatchQuarantines` (default 10) albums at once: PN took the batch and mastered nothing, PN stalled part-way, outputs vanished, or the destination refused the batch. Since 2.52.2 Collect does not count albums from the retry source toward the limit (the message says how many there were), so a few repeat failures no longer tip a batch over it | Nothing was moved. Fix the cause, then `retry -Batch <id>`: before Collect has finished, that also returns albums an outage quarantined to pending and rewinds Collect to Process, where PN masters only the missing tracks. A few albums (at most `MaxBatchQuarantines`) are still quarantined, retried and deleted as before. If the same albums fail again on every restart, they are not an outage: `retry -Batch` will not help, and raising `MaxBatchQuarantines` for one batch lets it through |
| `ERROR <phase> pipeline failure, not N bad album(s): ... A whole batch of more than 2 album(s) failing ...` | Every album in a batch of more than two failed together, even though there were fewer than `MaxBatchQuarantines` of them: PN stalled on every album, every output vanished, or the destination refused them all. Since 2.53.1 Collect leaves albums from the retry source out of this rule as well, so a batch made only of retries (as happens when the sources run dry) is quarantined as usual instead of stopping | As the row above: fix the cause, then `retry -Batch <id>` |
| `ERROR Platinum Notes was lost mid-batch (attempt N), batch held` | PN vanished while the batch was being mastered | Nothing to do. The next tick relaunches PN and resumes the batch where it stopped, instead of quarantining every album PN had not reached |
| `WARN Platinum Notes (pid N) no main window and no output for Ns; restarting it` | PN crashed but left its process alive — a WER dialog, or a hung UI | Nothing to do; the pipeline kills and relaunches it. This is the case the old existence-only guard could never recover from |
| `WARN Platinum Notes (pid N) no main window, but output was written ...; leaving it alone` | PN has no window but is demonstrably still mastering | Deliberate — killing it would destroy in-flight work. The handover fails and retries; once output really stops, the next attempt restarts it |
| `WARN ... destination collision: ... shipped to 'Artist/Album (2)'` | Two different releases delivered under one `Artist\Album` | Nothing to do here — both shipped, and beets files each from its tags. Fix it upstream in Soularr |
| Nothing happens at all                          | Pipeline is disabled                            | `.\pn-pipeline.ps1 enable`                                          |
