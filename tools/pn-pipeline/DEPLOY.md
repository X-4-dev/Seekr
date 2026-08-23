# Deploying the Platinum Notes pipeline to the Windows Server

A step-by-step runbook for the **first deployment**: Windows Server box, real Download
Server, real `/completed` holding several thousand tracks.

`README.md` is the reference for what each command does. This file is the order to do
them in, with what to check after each one. Work top to bottom; every step is either a
command with an expected result, or a decision.

---

## What is already proven, and what this run is testing

The pipeline had a full live run on the dev box on 2026-08-21 — 3 albums, 3 artists, real
audio, real Platinum Notes — and every phase from Assemble to Housekeep behaved. **140
Pester tests pass.** So the phase machine, the manifest resume, the ADD FOLDER enqueue and
the output-settling logic are not what you are testing here.

Three things have **never run**, and all three are on this deployment's path:

| Unproven | Why it matters | Closed by |
| --- | --- | --- |
| **The WinSCP transfer** | `New-PnWinScpTransfer` has never touched a real server. Pull deletes the album from `/completed` the moment it verifies. | Steps 8 and 9 |
| **ADD FOLDER on a non-C: path** | `BFFM_SETSELECTION` is verified for a deep temp path, but only on C:. `D:\2process` is expected to work, not known to. | Step 10 |
| **This machine's window geometry** | The START and ADD FOLDER click points are computed from the window edges and DPI. A missed click looks exactly like Platinum Notes failing. | Steps 10 and 12 |

> **The one irreversible thing.** Pull deletes each album from `/completed` as soon as the
> copy verifies, and that delete is what stops Assemble re-discovering it. There is no
> undo and no server-side copy. You have chosen to run straight at the real `/completed`,
> so **step 12 deliberately makes the first real batch one artist**, which keeps the blast
> radius to a single unit until the WinSCP seam has proven itself once.

---

## Step 1 — Get the code onto the server

The module is self-contained — it needs `PnPipeline.psd1`, `PnPipeline.psm1`, `Private\`,
`Public\`, `tests\`, `pn-pipeline.ps1` and `config.example.psd1`, and nothing else from the
seekr repo. Copy the `tools\pn-pipeline` folder across to:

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

> The `Root` you set at step 5 is the pipeline's **state** directory (`batches\`, `failed\`,
> `state\`, `logs\`) and must be a different path from this one. Pointing `Root` at the code
> folder buries the working directories in among the module files.

## Step 2 — PowerShell and Pester

**Windows PowerShell 5.1 only.** Not `pwsh`. The two hosts have separate module paths and
the module targets 5.1.

```powershell
$PSVersionTable.PSVersion          # expect 5.1.x
Install-Module Pester -Force -SkipPublisherCheck -Scope CurrentUser
```

`-SkipPublisherCheck` is required — Windows ships a Microsoft-signed Pester 3.4.0 and the
install is refused without it.

Then confirm the code is intact on this box:

```powershell
powershell.exe -NoProfile -Command "Invoke-Pester .\tests"
```

**Expect `Tests Passed: 140, Failed: 0`.** These need no Platinum Notes, no desktop and no
network. A failure here means stop and fix; nothing downstream is worth doing.

## Step 3 — Install and open Platinum Notes 10

1. Install it, and **launch it once by hand and license it.** The pipeline never enters a
   licence key or dismisses a first-run dialog; a modal on top of the main window is a
   guaranteed missed click.
2. Leave it running and note the exact path to `Platinum Notes.exe` — it goes in the
   config as `PnExePath`.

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

## Step 5 — Choose the working directories, and understand what owns them

Pick three paths and put them in the config as `Root`, `PnInputDir`, `PnOutputDir`.

> **`PnInputDir` and `PnOutputDir` must be dedicated to this pipeline and nothing else.**
> Housekeep deletes *everything* under both at the end of every batch — it does not delete
> only what the batch put there. Stage additionally quarantines anything it finds in
> `PnOutputDir` at the start of a batch into `failed\orphaned-output-<timestamp>\`. If you
> already use `D:\processed` for hand-run Platinum Notes work, give the pipeline a
> different folder.

**Disk headroom.** Input and output coexist until Housekeep, so Assemble requires
`2 x batch bytes + DiskMarginGB` free — and it measures the free space on **`Root`'s
drive only**, not `PnInputDir`'s or `PnOutputDir`'s. Keep all three on the same volume, or
the check is measuring the wrong disk.

With the default `BatchMaxGB = 60` that is **122 GB free** before a batch will assemble.
For a first run, size `BatchMaxGB` to what the volume actually has.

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

`config.psd1` is gitignored, so your credentials will not follow a `git add .` into the
repo. Do not move it somewhere that is not.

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

**(d) Pin the server's host key.**

```powershell
.\pn-pipeline.ps1 scan-hostkey
```

It prints a fingerprint and the config line to paste. **Verify it against the server
itself** (`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` on the Download Server)
before you trust it — a fingerprint fetched over an unverified connection only proves what
the host that just answered claims to be. Paste it into `config.psd1` as
`SshHostKeyFingerprint`.

Leave `AcceptAnySshHostKey` unset. Setting both it and a fingerprint is a hard error, by
design.

## Step 8 — Prove the WinSCP seam, read direction

This is the first of the two unexercised things. It only lists — nothing is pulled and
nothing is deleted.

```powershell
Import-Module .\PnPipeline.psd1 -Force
& (Get-Module PnPipeline) {
    param($p)
    $t = New-PnTransfer -Config (Get-PnConfig -Path $p) -Kind WinScp
    $a = @($t.ListAlbums())
    "albums: $($a.Count)  tracks: $(($a | Measure-Object TrackCount -Sum).Sum)  GB: $([math]::Round((($a | Measure-Object Bytes -Sum).Sum)/1GB,1))"
    $a | Select-Object -First 15 RelPath, TrackCount, LastWriteTime
} "$PWD\config.psd1"
```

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

### Step 8b — Preview the batch Assemble would build

Same connection, still read-only, and it answers the question step 12 depends on: **which
albums does the first real batch actually take, and will the disk hold them?** This runs
the real `Group-PnPackingUnit` and `Select-PnBatchUnit` over the real listing without
writing a manifest or touching a file.

```powershell
& (Get-Module PnPipeline) {
    param($p)
    $c     = Get-PnConfig -Path $p
    $t     = New-PnTransfer -Config $c -Kind WinScp
    $units = @(Group-PnPackingUnit -Albums @($t.ListAlbums()))
    "units: $($units.Count)"
    $units | Select-Object -First 10 Name, TrackCount,
        @{n='GB';e={[math]::Round($_.Bytes/1GB,2)}}, OldestWrite | Format-Table -AutoSize

    "--- what a BatchTargetTracks = 1 batch takes ---"
    $pick  = @(Select-PnBatchUnit -Units $units -TargetTracks 1 -MaxBytes ([long]$c.BatchMaxGB * 1GB))
    $bytes = [long](($pick | Measure-Object Bytes -Sum).Sum)
    $pick | Select-Object Name, TrackCount,
        @{n='GB';e={[math]::Round($_.Bytes/1GB,2)}} | Format-Table -AutoSize
    "albums in it: $((@($pick.Albums)).Count)"
    "disk headroom ok: $(Test-PnDiskHeadroom -Config $c -Bytes $bytes)"
} "$PWD\config.psd1"
```

**A unit is an artist, and an artist is never split.** So "one artist" can be a lot more
than one album — a discography of six albums in `/completed` is one unit and the whole
thing goes in the first batch. `albums in it:` is the number that tells you the real blast
radius of step 12, and `disk headroom ok:` tells you whether Assemble would accept it
(it needs `2 x bytes + DiskMarginGB` free on **`Root`'s** drive).

If the headroom answer is `False`, fix it now — at step 12 the same condition produces
"Disk headroom refuses even one unit" and an ntfy alert instead of a batch.

The `OldestWrite` column is what the quiet period is measured against. It only matters
once the real target is restored at step 15: when the selection comes in **under**
`BatchTargetTracks`, Assemble waits until the newest unit in the queue — including units
the batch would not even take — has been quiet for `QuietPeriodMinutes`. At
`BatchTargetTracks = 1` the check is skipped entirely, which is why step 12 starts
immediately.

## Step 9 — Prove the WinSCP seam, write direction

Ship a throwaway folder into `/music_download`. This exercises `PushAlbum`, the
intermediate-directory creation that a new artist needs (WinSCP's `CreateDirectory` does
not create parents), and the size-for-size verification — without touching `/completed`.

The bracketed name is deliberate: `[2026]` is a wildcard to PowerShell's globber and is
exactly the shape that breaks a naive copy.

```powershell
& (Get-Module PnPipeline) {
    param($p)
    $t   = New-PnTransfer -Config (Get-PnConfig -Path $p) -Kind WinScp
    $tmp = Join-Path $env:TEMP 'pnprobe'
    New-Item -ItemType Directory -Force -Path $tmp | Out-Null
    Set-Content -LiteralPath (Join-Path $tmp 'probe.txt') -Value 'pn-pipeline deploy probe'
    "push ok: $($t.PushAlbum($tmp, 'ZZ_PnProbe\Probe Album [2026]'))"
} "$PWD\config.psd1"
```

Expect `push ok: True`, and `/music_download/ZZ_PnProbe/Probe Album [2026]/probe.txt` on
the server. **Delete it from the server by hand** before beets sees it — the pipeline has
no remove for `MusicDownloadPath`.

## Step 10 — Prove ADD FOLDER against your real `PnInputDir`

The second unexercised thing, and the one most likely to bite on a new box. Stage two fake
albums with a same-named track in each — that is the case the pipe got wrong and ADD FOLDER
gets right — then drive the dialog with nothing else running.

```powershell
# Two albums, same track name in both.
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
} "$PWD\config.psd1"
```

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

## Step 11 — One end-to-end rehearsal on the mock seams

Everything above tested one seam at a time. This runs the whole phase machine — Assemble
through Housekeep — with no server and no Platinum Notes, which is the cheapest way to
confirm the config as a whole is coherent.

Add two temporary keys to `config.psd1`, used only by the Local transfer and ignored
afterwards:

```powershell
LocalCompletedRoot     = 'C:\pn-rehearsal\completed'
LocalMusicDownloadRoot = 'C:\pn-rehearsal\music_download'
```

Put two or three folders of throwaway audio under `LocalCompletedRoot` in the same shape
step 8 showed you (`Artist\Album\...`), then:

```powershell
.\pn-pipeline.ps1 enable
Start-PnPipeline -ConfigPath "$PWD\config.psd1" -TransferKind Local -WorkerKind Mock -MaxTicks 3
```

Note `-WorkerKind Mock` skips the Platinum Notes preflight — the mock does not read PN's
settings — so this does not re-check step 7(b).

Expect afterwards: `LocalCompletedRoot` empty, the albums under `LocalMusicDownloadRoot`
with their structure intact, `PnInputDir` and `PnOutputDir` empty, `Root\failed` empty, and
`.\pn-pipeline.ps1 status` reporting no active batch. Then delete the rehearsal trees and
the two `Local*` keys.

## Step 12 — The first real batch: one artist only

Now the real path. Make the first batch small by lowering the target — an artist unit is
never split, and `Select-PnBatchUnit` always takes at least one unit, so a target of 1
yields exactly the oldest artist in `/completed`.

In `config.psd1`:

```powershell
BatchTargetTracks = 1        # temporary: one artist unit for the first real batch
```

Then run exactly one tick, in the foreground, watching it:

```powershell
.\pn-pipeline.ps1 enable
Start-PnPipeline -ConfigPath "$PWD\config.psd1" -MaxTicks 1 -Verbose
```

`-MaxTicks 1` runs Assemble plus one full batch cycle and then stops, so a problem cannot
roll straight on into a second batch. Real transfer, real Platinum Notes, real deletes.

Because the queue is short of the target it does **not** wait for the quiet period —
`BatchTargetTracks = 1` is met immediately. Once you restore the real target at step 15,
the 20-minute quiet period applies again whenever the queue is under 500 tracks.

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

The subtle failure to look for is a **truncated file**: `Wait-PnOutput` requires the output
set to stop changing for a settle window and Collect waits for every file to be closed,
precisely because a half-written track copies cleanly and then verifies size-for-size
against its own truncated source. Spot-check that a shipped file's size is plausible for
its duration.

**If an album landed in `failed\`**, it is there with both halves — `input\` and `output\`
— because it is already gone from `/completed` and the saved input is now the only copy.
Inspect, then `.\pn-pipeline.ps1 retry -Album 'Artist\Album'` to restage it.

## Step 14 — Answer the one open question, while the evidence is cheap

Platinum Notes stamps processed files with a `PlatinumNotes` tag. **It is not established
whether the tag lands on the input in place or only on the output.** This only affects
`retry` — the normal path feeds each track exactly once — but if inputs are tagged in
place, a restaged album produces no outputs, Collect quarantines it again, and you get a
quarantine loop that looks like a pipeline bug and is not one.

Take one input file that PN has already processed (from a `failed\...\input\` copy, or
re-pull one by hand), feed it to PN again, and see whether an output appears.

Note the answer down on the server and record it back in the seekr repo either way — in
`docs/superpowers/specs/2026-07-27-platinum-notes-pipeline-design.md`, which is not in the
folder you copied across. If inputs are tagged in place, `retry` must strip the tag before
restaging.

## Step 15 — Open the throttle

Only after step 13 is clean.

1. Restore the real batch size in `config.psd1`:

   ```powershell
   BatchTargetTracks = 500
   BatchMaxGB        = 60      # or whatever the volume from step 5 supports
   ```

2. Run the watcher in the foreground for the first full-size batch, and stay near it. A
   500-track batch is hours of Platinum Notes time; `PnBatchCeilingHours = 12` is the
   backstop, and `StallTimeoutSeconds = 180` is what decides a batch has died.

   ```powershell
   .\pn-pipeline.ps1 run
   ```

   With several thousand tracks queued it will run batch after batch without stopping —
   assemble, pull, process, collect, ship, housekeep, repeat. `.\pn-pipeline.ps1 drain`
   finishes the current batch and then exits cleanly; `disable` stops it taking new work.

3. Once a full-size batch has completed unattended, register it at logon:

   ```powershell
   $action  = New-ScheduledTaskAction -Execute 'powershell.exe' `
       -Argument '-NoProfile -WindowStyle Hidden -File "C:\Users\Administrator\Desktop\pn-pipeline\pn-pipeline.ps1" run'
   $trigger = New-ScheduledTaskTrigger -AtLogOn
   Register-ScheduledTask -TaskName 'PnPipeline' -Action $action -Trigger $trigger -RunLevel Highest
   ```

   `-RunLevel Highest` must match the integrity level Platinum Notes runs at — see step 10.

## Step 16 — Keep the session rendering

**This cannot run as a Windows service.** START PROCESSING is not reachable through UI
Automation, so it is clicked synthetically, and that needs a real rendering desktop.

Redirect your RDP session to the console so it survives disconnect:

```powershell
query session                 # find your session id
tscon <sessionid> /dest:console
```

Disconnecting with the RDP window's X (rather than signing out) also keeps the session
alive. **Signing out kills the pipeline mid-batch.**

---

## Day-to-day

```powershell
.\pn-pipeline.ps1 status                      # enabled? which batch, which phase, how many albums
.\pn-pipeline.ps1 enable
.\pn-pipeline.ps1 disable                     # weeks with no downloads: the loop only sleeps, no SSH at all
.\pn-pipeline.ps1 drain                       # finish the current batch, then exit
.\pn-pipeline.ps1 retry -Album 'Artist\Album'
```

Logs: `Root\logs\pipeline-<date>.log`, one event per line, six tab-separated fields, pruned
after `LogRetentionDays`. A daily summary goes to ntfy at `SummaryTime`.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| "Another PnPipeline watcher is already running" | The global mutex is held — Platinum Notes cannot serve two | Find the other `powershell.exe` running the watcher |
| Systemic stop: "no outputs found under ..." | PN's output folder or mirroring setting changed | Fix PN's settings to match `PnOutputDir`, re-enable |
| Systemic stop: "could not empty ..." | A file in a staging tree is locked | Close Platinum Notes, re-enable |
| Orphaned output quarantined at Stage | A previous batch died before Housekeep | Inspect `failed\orphaned-output-*`; the current batch is unaffected |
| Album in `failed\` with an `input\` folder | Collect found fewer outputs than expected | Inspect, then `retry -Album` |
| Batch stalls, everything quarantines | START was never actually clicked | Re-run step 10 by hand and watch the screen |
| Nothing happens at all | Disabled | `.\pn-pipeline.ps1 enable` |
| "Disk headroom refuses even one unit" | `Root`'s drive lacks `2 x bytes + DiskMarginGB` | Free space, or lower `BatchMaxGB` |
