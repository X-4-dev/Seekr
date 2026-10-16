# Deploying the Platinum Notes pipeline to a new server

The runbook for standing the pipeline up on a fresh Windows machine. It pulls completed
albums from one or more download stacks, masters them through Platinum Notes 10 and ships
them to the beets inbox.

`README.md` describes what each command and setting does. This file puts the steps in
order and says what to check after each one. Work from top to bottom. Every step is
either a command with an expected result or a decision you have to make.

The code is proven. What is not yet proven is **this machine**: its connectivity,
credentials, permissions, desktop session and window geometry. Nothing about those carries
over from another deployment, and the steps below establish them one at a time, before
anything irreversible happens.

---

## Read this first: what cannot be undone

- **Pull deletes each album from its source as soon as the local copy verifies.** That
  delete is what stops the next Assemble finding the album again. There is no server-side
  copy and no undo. From then on the only copy lives on this machine: in `PnInputDir`, or
  in `failed\` if the album is quarantined.
- **`failed\` is a queue, not an archive.** A quarantined album is retried automatically,
  up to `MaxQuarantineAttempts` times. After that it is *condemned* and deleted at the next
  Housekeep. The `WARN` line naming it is the only record left. Tracks that hit MAX_PATH
  are deleted on their first quarantine, because retrying cannot change the path length.
  See **Daily use** in `README.md`.
- **Housekeep empties `PnInputDir` and `PnOutputDir` completely** at the end of every
  batch, not only the files that batch staged. Both must be dedicated to the pipeline.
- **Never "clean up and start fresh" without looking.** A batch directory left at a phase
  other than `done` is *resumed*, not replaced. Its staged files may be the only copy of
  the albums in it.

The first real batch (step 13) is deliberately a single artist, to keep the blast radius
small until this machine has proved itself once.

---

## What you need before you start

| Item | Notes |
| --- | --- |
| A Windows machine with a desktop | Windows Server or Windows 10/11. **It cannot run as a service**: Platinum Notes' START button is clicked synthetically and needs a rendering desktop (step 10) |
| A Platinum Notes 10 licence | Installed and licensed per user (step 4) |
| SSH access to every download host | Key-based. The account needs **list, read and delete** on `CompletedPath` (step 6) |
| SSH access to the destination host | **List, read, write and create directories** on `MusicDownloadPath` |
| An ntfy topic | `NtfyUrl` is a required config key. Alerts and the daily summary go there |
| Disk on this machine | Room for a whole batch twice over, once as input and once as output (step 5) |
| *Fleet only:* Seekr's URL and API key | Only if albums come from more than one download stack (step 6) |
| Internet access, once | For Pester (step 3), Git (below) and Sysinternals Autologon (step 10) |
| **Git for Windows** | **Needed to run the test suite honestly.** 60 tests across 6 files execute the real claim and ship shell commands through Git Bash, and they are the only behavioural coverage of the production claim seam. Without it they **skip** — the run still reports 0 failures, so it reads as a pass while proving considerably less. The suite warns when Git is missing; install it before treating step 3 or an upgrade as an acceptance gate |

---

## Step 1 — Choose the pipeline account

Almost everything in this deployment is **per Windows user**:

- the Platinum Notes install, its licence and its settings file
- a WinSCP saved session, if you use one
- the auto-logon identity
- the scheduled task that runs the watcher

All four must belong to the **same account**. Choose it now and do every later step
logged on as that account. Switching accounts afterwards means redoing steps 4 to 12.

Use a dedicated local account rather than a domain admin. Step 10 leaves this account
permanently logged on to the console, and anyone with physical or hypervisor console access
lands in that session. The account must be a local administrator: the watcher task runs
elevated, and so must Platinum Notes (see *Integrity levels* at step 11).

## Step 2 — Put the code on the server

Export the folder from a git checkout rather than copying a working tree. `.gitignore`
keeps operational data out of the repo, including Platinum Notes error logs and copies of
production logs. A plain folder copy would bring any of that along.

On a machine with the repo, from the repo root:

```powershell
git archive --format=zip -o pn-pipeline.zip HEAD:tools/pn-pipeline
```

Copy `pn-pipeline.zip` to the server, then logged on as the pipeline account:

```powershell
Expand-Archive .\pn-pipeline.zip -DestinationPath C:\pn\pipeline
cd C:\pn\pipeline
```

`C:\pn\pipeline` is an example path. Any short path works, but the code folder **must not**
be the `Root` you choose at step 5. `Root` holds `batches\`, `failed\`, `state\` and
`logs\`, and belongs somewhere of its own.

**Every command in this guide runs from the code folder.** You should see
`PnPipeline.psd1` and `pn-pipeline.ps1` directly in it.

**Unblock the files and allow scripts to run.** Files that arrive by RDP, a share or a
browser carry the Mark of the Web, and a fresh Windows Server refuses unsigned scripts.
Both failures surface at the first `.\pn-pipeline.ps1` call, and neither error names the
real cause:

```powershell
Get-ChildItem -Recurse | Unblock-File
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned -Force
```

If Group Policy overrides the policy, run commands as
`powershell.exe -ExecutionPolicy Bypass -File .\pn-pipeline.ps1 <command>`. The scheduled
task passes `-ExecutionPolicy Bypass` regardless.

**What is in the folder.** The module is `PnPipeline.psd1`, `PnPipeline.psm1`, `Private\`
and `Public\`. The operator scripts next to it:

| Script | Used for |
| --- | --- |
| `pn-pipeline.ps1` | `status`, `enable`, `disable`, `drain`, `retry`, `scan-hostkey`, and `run` (the watcher) |
| `pn-control.ps1` | Day-to-day `start` / `stop` / `status` / `watch` |
| `pn-report.ps1` | History of retired batches, read from their manifests |
| `Register-PnScheduledTask.ps1` | The watcher task (step 12) |
| `Set-PnUnattendedDesktop.ps1`, `Test-PnUnattendedDesktop.ps1` | Keeping the console desktop rendering (step 10) |
| `Register-PnReconnectTask.ps1`, `Reconnect-PnConsole.ps1` | Moving a disconnected RDP session back to the console (step 10) |
| `diagnose-clicks.ps1`, `Test-PnHandover.ps1` | Where the clicks land, and a real ADD FOLDER and START against probe albums (step 11) |
| `diagnose-gather.ps1` | Read-only: what each source resolves to and what it reports |
| `diagnose-assemble-ceiling.ps1` | Read-only: why batches stop short of the configured size |
| `Measure-PnTransfer.ps1` | SFTP throughput, one session against several |

`tests\` is used in step 3. The remaining scripts (`verify-*.ps1`, `Measure-PnCollisionRate.ps1`,
`Measure-PnMutationCoverage.ps1`) are development tools. They assume the repo's
`test-environment\` or a git checkout and have no use on a server. **`verify-fleet-gather.ps1`
is destructive**, so delete it rather than leave it lying around.

### A convention used below

Only `Start-PnPipeline` and `Invoke-PnCommand` are exported. Blocks that begin
`& (Get-Module PnPipeline) { ... } "$PWD\config.psd1"` reach inside the module, which only
works after `Import-Module .\PnPipeline.psd1 -Force` in the **same** PowerShell window. Run
it again in any new window. `.\pn-pipeline.ps1` and the other scripts import the module
themselves.

## Step 3 — Windows PowerShell 5.1, Pester, and the test suite

**Windows PowerShell 5.1 only**, never `pwsh`. The two have separate module paths, and the
module targets 5.1.

```powershell
$PSVersionTable.PSVersion          # expect 5.1.x
```

**Turn on Windows long paths.** The watcher refuses to start without them. A quarantined
album is copied to `Root\failed\<batch>\_src_<source>\Artist\Album\input\`, and that path
runs well past 260 characters for long track names. With long paths off, the copy fails and
the watcher stops mid-batch (measured on production, 2026-09-14). From an elevated window:

```powershell
Set-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem' -Name LongPathsEnabled -Value 1
(Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem').LongPathsEnabled   # expect 1
```

New processes see the change. Reboot if the watcher still refuses. This does not help
Platinum Notes, which cannot open long paths either way, so keep `PnInputDir` and
`PnOutputDir` short (step 5).

A stock Windows Server reaches the PowerShell Gallery over TLS 1.0, which the Gallery
refuses, and the error is "Unable to resolve package source". Force TLS 1.2 for the
session, then accept the NuGet provider prompt:

```powershell
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
Install-Module Pester -Force -SkipPublisherCheck -Scope CurrentUser
```

`-SkipPublisherCheck` is required because Windows ships a Microsoft-signed Pester 3.4.0.
That old version also answers to `Invoke-Pester` and fails every test with syntax errors
that look like broken code, so import 5.x explicitly:

```powershell
powershell.exe -NoProfile -Command "Import-Module Pester -MinimumVersion 5.0; Invoke-Pester .\tests"
```

**Expect `Failed: 0` — and `Skipped: 0`.** The tests need no Platinum Notes, no desktop
and no network. They are the proof that the copy arrived intact on this box. Any failure
means stop.

> **Read the skipped count, not just the failures.** 60 tests run the real claim and ship
> shell commands through Git Bash, and skip without it — leaving `Failed: 0` on a run that
> never touched the production claim seam. A `WARNING: Git Bash not found` line means
> install Git for Windows and run this again. Current expected total is **1,678 passed** (2.53.1, 2026-10-16).

## Step 4 — Install and configure Platinum Notes 10

1. **Install it as the pipeline account, launch it once by hand, and license it.** The
   pipeline never enters a licence key or dismisses a first-run dialog. A modal on top of
   the main window guarantees a missed click, and a missed click looks exactly like
   Platinum Notes failing.
2. **Find the executable.** It installs per user, so the path includes the account name:

   ```powershell
   Get-ChildItem "$env:LOCALAPPDATA\Programs" -Recurse -Filter 'Platinum Notes.exe' |
       Select-Object -ExpandProperty FullName
   ```

   That string becomes `PnExePath`. If nothing is found, look under `C:\Program Files` too.
3. **Set the three load-bearing settings** in Platinum Notes' **Personalize** tab:

   | PN setting | Required value | If wrong |
   | --- | --- | --- |
   | Output folder | exactly the `PnOutputDir` you choose at step 5 | Collect looks in an empty directory and stops the pipeline |
   | Mirror input folder structure | **on** | Outputs land flat, and two albums that both hold `01 track.flac` produce **one** file |
   | Same folder as input | **off** | Output is written next to the input and never reaches `PnOutputDir` |

   Platinum Notes has no input-folder setting. `PnInputDir` belongs to the pipeline.
4. **Close Platinum Notes.** These settings sit in a .NET `user.config` that is written on
   exit, and the step 8 preflight reads that file.

Choose the output format you want (for example MP3 320) now as well. It sets the
output-to-input size ratio that step 5 depends on.

## Step 5 — Choose the working directories and size the disk

| Key | Example | What it is |
| --- | --- | --- |
| `Root` | `C:\pn\state` | `batches\`, `failed\`, `state\`, `logs\`. Not the code folder |
| `PnInputDir` | `C:\pn\in` | The staging tree handed to ADD FOLDER |
| `PnOutputDir` | `C:\pn\out` | Must equal Platinum Notes' output folder from step 4 |

**Keep `PnInputDir` and `PnOutputDir` short.** This is not cosmetic. Platinum Notes
silently skips any track whose mastered path reaches MAX_PATH (260 characters) and raises
nothing against the album. Stage refuses such an album up front and names the track; see
the MAX_PATH section of `README.md`. The root is the only part of the path you control:
`C:\pn\in` costs 9 characters, and a Desktop subfolder costs 40 before the artist name
even starts. In a fleet, each named source also adds `_src_<name>\`.

**Both staging directories must be used by the pipeline and nothing else.** Housekeep
empties both completely, and Stage quarantines anything it finds in `PnOutputDir` at the
start of a batch.

### Disk headroom

Input and output coexist until Housekeep. Assemble therefore checks free space on the
**volumes holding `PnInputDir` and `PnOutputDir`**, charging input at 1× the batch size and
output at `OutputSizeRatio`×. A batch that does not fit has whole artists dropped from its
tail until it does.

| Layout | Free space a batch needs |
| --- | --- |
| Both staging dirs on one volume | `(1 + OutputSizeRatio) × batch + DiskMarginGB` |
| On separate volumes | `1 × batch + DiskMarginGB` on the input volume, `OutputSizeRatio × batch + DiskMarginGB` on the output volume |

So when they share a volume, `BatchMaxGB` should be no more than
`(free − DiskMarginGB) / (1 + OutputSizeRatio)`.

`DiskMarginGB` there means the larger of `DiskMarginGB` and `DiskBrakeGB` (2.53.0): a batch
sized to end below the brake floor would be paused by its own brake and never finish.

**`OutputSizeRatio` defaults to 1.0**, which reserves a full second copy. Measured from
real Platinum Notes output, MP3 320:

| Conversion | Ratio |
| --- | --- |
| FLAC → MP3 320 | **0.372** |
| MP3 320 → MP3 320 | **0.999** |

Blend these by your library's mix. For a mix of 80% FLAC and 20% MP3 the blend is about
0.50, and **0.55** is a sensible setting. Set it **at or above** your real blend, never
below: a low ratio lets Assemble build a batch that fills the output volume mid-batch.
Platinum Notes also writes temporary `.wav` intermediates that the check does not model,
and `DiskMarginGB` is what absorbs them. Keep it at **10** whenever you set a ratio.

`Root` is not sized by that check. It holds manifests, state and logs, which are small,
plus `failed\`. That is bounded by the retry budget but not predictable, so leave some
room on its volume as well.

Batch size is usually bound by gigabytes, not tracks. At an average of roughly 24 MB per
track, 5,000 tracks is about 120 GB, so a volume normally hits `BatchMaxGB` or the disk
trim well before it reaches `BatchTargetTracks`.

## Step 6 — Install WinSCP and write `config.psd1`

Install WinSCP **including the .NET assembly** (`WinSCPnet.dll`). The standard install
locations are probed automatically. Set `WinScpDllPath` only if yours is elsewhere.

```powershell
Copy-Item .\config.example.psd1 .\config.psd1
notepad .\config.psd1
```

`config.psd1` is gitignored and holds your credentials. Keep it in the code folder and do
not commit it.

**Required in every config:** `Root`, `PnExePath`, `PnInputDir`, `PnOutputDir`, `NtfyUrl`.
The comments in `config.example.psd1` document every optional key and its default.

**Paste paths without double quotes.** Explorer's "Copy as path" wraps a path in `"`, and
inside the config's single quotes that becomes part of the value. The loader refuses a path
key containing one and names the key.

### Pick the config shape

The loader decides the shape from the keys present (`Resolve-PnSourceTopology` in
`Private\Config.ps1`):

| Shape | You write | Use when |
| --- | --- | --- |
| **Single-host** | `SshHost`, `CompletedPath`, `MusicDownloadPath` and the SSH keys. No `SeekrUrl`, no `Destination` | One download server that is also the beets host |
| **Registry-driven fleet** | `SeekrUrl`, `SeekrApiKey`, `Destination`, and a top-level `CompletedPath` | Several download stacks registered with Seekr. **Preferred for any fleet** |
| **Explicit sources** | A hand-written `Sources` list plus `Destination`, no `SeekrUrl` | Several stacks and no Seekr to ask |

#### Single-host

```powershell
SshHost               = 'downloadserver.example.net'
SshUser               = 'music'
SshKeyPath            = 'C:\pn\keys\downloadserver.ppk'
SshHostKeyFingerprint = 'ssh-ed25519 255 CHANGE-ME'   # filled at step 7
CompletedPath         = '/completed'                          # absolute path ON THE SERVER
MusicDownloadPath     = '/music_download'                     # absolute path ON THE SERVER
```

Internally this is one source named `default`, and it shares a host with the destination.

#### Registry-driven fleet

Each download stack registers itself with Seekr at startup and de-registers on shutdown.
Before every Assemble, PN reads `GET /downloader/workers`. Adding or removing a stack is
then `docker compose up -d` / `down` on that stack, with **no change to this file**.

```powershell
SeekrUrl    = 'http://seekr.tailnet.example:8001'
SeekrApiKey = 'the same key the download stacks use'

CompletedPath = '/completed'        # TOP LEVEL: every stack inherits it
SshUser       = 'music'             # shared SSH settings, inherited by every endpoint
SshKeyPath    = 'C:\pn\keys\fleet.ppk'

Destination = @{
    SshHost               = 'store.tailnet.example'
    SshHostKeyFingerprint = 'ssh-ed25519 255 CHANGE-ME'
    MusicDownloadPath     = '/music_download'
}
```

For each stack, PN derives `Name` from its `worker_name`, `SshHost` from the host part of
its `base_url`, and `SshHostKeyFingerprint` from the `[Seekr] ssh_host_key_fingerprint`
the stack declares in *its own* `config.ini`. Standing the stack side up is covered in
`soularr/DEPLOY.md`.

Four mistakes all load without error and only fail later:

1. **`MusicDownloadPath` must be inside `Destination`.** It is not a connection key, so it
   is not inherited from the top level. Load throws `Destination is missing
   MusicDownloadPath.`
2. **Give `Destination` its own `SshHostKeyFingerprint`.** `Destination` inherits every
   connection key it does not state. A top-level fingerprint scanned from a different host
   would be silently inherited, and every Ship would then fail host-key verification.
3. **A top-level `CompletedPath` is mandatory once `SeekrUrl` is set.** No per-stack block
   exists to carry it.
4. **`SeekrApiKey` is not validated at load, but the registry read requires it.** Without
   it the read gets a 403 and PN falls back to `state\fleet-cache.json`. On a first start
   there is no cache, so the fleet is empty and nothing is gathered.

`Sources`, under a registry config, is an optional list of **per-stack overrides**, for
example a stack whose SSH host differs from its API host. It is not a filter: an entry for
a stack that Seekr does not report produces nothing.

### Check the file parses

```powershell
Import-PowerShellDataFile .\config.psd1
```

It is a PowerShell data file. A stray quote otherwise surfaces later as an error that
points at the loader rather than at the typo.

### What the SSH account must be allowed to do

| Path | Needs | If missing |
| --- | --- | --- |
| `CompletedPath`, on **every** download host | list, read, **delete** files and directories | **Silent reprocessing loop** (below) |
| `MusicDownloadPath`, on the destination | list, read, write, **create directories** | Ship fails, retries, then quarantines the album with an alert |

> **The delete permission is the dangerous one.** If the account cannot delete from
> `CompletedPath`, each album is pulled, mastered and shipped, then found again by the
> next Assemble. It is processed for ever, re-shipped over itself each time. Step 14's
> check that the artist is **gone** from the source is what catches this.

Server-side, the pipeline also needs a shell with GNU `find` for its fast one-command
inventory. An SFTP-only chroot still works, but falls back to a walk that is much slower
(step 8).

## Step 7 — Pin the host keys

Leave `AcceptAnySshHostKey` unset, since it trusts whatever answers.

```powershell
.\pn-pipeline.ps1 scan-hostkey
```

This prints a fingerprint, and the config line to paste, for every endpoint the config
knows about. Under a registry-driven fleet that means the destination, because the
sources' fingerprints come from Seekr. For a host that is not in the config yet, such as a
stack that has not registered:

```powershell
.\pn-pipeline.ps1 scan-hostkey -SshHost 100.64.10.12
```

Use `-SshHost`, never `-Host`, which is a read-only automatic variable.

**Verify each fingerprint on the server itself** before trusting it. A fingerprint fetched
over an unverified connection only tells you what the answering host claims to be:

```sh
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
```

> **Compare the hash, but paste the printed line.** The `SHA256:` part matches, but
> `ssh-keygen` reports an ed25519 key as **256** bits and WinSCP as **255**. A `256` pasted
> in fails every connection. The string must be byte for byte what `scan-hostkey` printed.
> That applies equally to a stack's `config.ini`.

**Alternative: a WinSCP saved session.** Setting `DownloadSession` makes the pipeline use a
saved session's stored credentials and host key, ignore the SSH keys above, and skip
`scan-hostkey`. The session is per-Windows-user state, so the watcher task must run as the
account that created it, and nothing in `config.psd1` records the connection. The explicit
form above is recommended.

## Step 8 — Preflight: nothing moves yet

Every check here is read-only.

**(a) The config loads and the directories can be created.**

```powershell
.\pn-pipeline.ps1 status
```

Expect `Enabled : False`, an empty `BatchId` and `Phase`, and zeros. The pipeline starts
**disabled**: without the enabled flag the watcher only sleeps, with no SSH and no polling.
This call also creates `Root\batches`, `failed`, `state`, `logs`, `PnInputDir` and
`PnOutputDir`. A "drive is not available" error means the volume is not mounted.

**(b) Platinum Notes' settings match the config.**

```powershell
Import-Module .\PnPipeline.psd1 -Force
& (Get-Module PnPipeline) {
    param($p)
    Test-PnApplicationConfig -Config (Get-PnConfig -Path $p) | Format-List
} "$PWD\config.psd1"
```

Expect `Ok : True`, `Checked : True`, `Issues : {}`. If `Ok` is `False`, it names the
mismatch; go back to step 4. `Checked : False` means `user.config` does not exist yet:
open PN, change any Personalize setting, close it, and re-run. The watcher runs this same
check at startup and refuses to start on a mismatch.

**(c) ntfy delivers.**

```powershell
& (Get-Module PnPipeline) {
    param($p)
    Send-PnNotification -Config (Get-PnConfig -Path $p) -Title 'pn-pipeline' -Message 'deployment test'
} "$PWD\config.psd1"
```

The notification should arrive. A failed send only produces a warning, so a broken topic
stays silent for ever unless you test it here.

**(d) Every source resolves and answers.**

```powershell
.\diagnose-gather.ps1
```

For each source this prints the host PN resolves it to, the raw reply to the inventory
command, and what the pipeline parses from that reply. Check that:

- every stack you expect is listed, on the right host, with the right `CompletedPath`
- the raw output holds album lines, and the parsed count matches them
- in a fleet, the registry section shows `Ok : True`

Raw output with albums but a parsed count of 0 is a pipeline defect. Empty raw output is
the server's own answer, and the `hostname` in the same session tells you which server
gave it.

**(e) A quick census of each source.** Two things on the server are invisible to the
pipeline and worth ruling out:

```powershell
$src = 'music@downloadserver.example.net'      # the SSH account @ one download host
ssh $src "cd '/completed' && echo loose-files: `$(find . -maxdepth 1 -type f | wc -l) && echo symlinks: `$(find . -type l | wc -l) && echo files: `$(find . -type f | wc -l) && find /dev/null -maxdepth 0 -printf 'gnu-find: ok\n'"
```

| Line | Wanted | Why |
| --- | --- | --- |
| `loose-files` | `0` | Audio sitting directly in `CompletedPath` rather than inside a folder is never assembled, and nothing reports it |
| `symlinks` | `0` | The directory walk has no visited-set, so a symlink pointing back up the tree never finishes |
| `files` | anything | Divide by the batch size to estimate the number of batches |
| `gnu-find: ok` | present | Without it Assemble falls back to walking directory by directory: correct, but hundreds of round trips slower |

## Step 9 — Prove the write direction

This ships two throwaway albums to the destination without touching any source. It
exercises creating nested directories, reusing an artist directory that already exists, a
bracketed album name, and size verification.

```powershell
& (Get-Module PnPipeline) {
    param($p)
    $set = New-PnTransferSet -Config (Get-PnConfig -Path $p) -Kind WinScp
    try {
        $dest = $set.Destination()
        foreach ($album in @('Album One [2026]', 'Album Two [2026]')) {
            $tmp = Join-Path $env:TEMP "pnprobe $album"
            if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Recurse -Force }
            New-Item -ItemType Directory -Force -Path $tmp | Out-Null

            $bytes = New-Object byte[] 4096
            (New-Object Random).NextBytes($bytes)
            [System.IO.File]::WriteAllBytes((Join-Path $tmp '01 track_pn.mp3'), $bytes)
            Set-Content -LiteralPath (Join-Path $tmp 'cover.jpg') -Value 'ride-along sidecar'

            "push '$album': $($dest.PushAlbum($tmp, "ZZ_PnProbe\$album"))"
            Remove-Item -LiteralPath $tmp -Recurse -Force
        }
    }
    finally { $set.Dispose() }
} "$PWD\config.psd1"
```

Both lines must end `True`. The second push is the steady-state case: an artist directory
that already exists must be reused, not recreated. Then check on the destination:

```powershell
$dest = 'music@store.example.net'              # the SSH account @ the destination host
ssh $dest "find '/music_download/ZZ_PnProbe' -type f -printf '%s %p\n' | sort -k2"
```

Expect four files, and each `01 track_pn.mp3` exactly `4096` bytes. A `False` usually
means a permission problem, a full disk or quota, or a wrong `MusicDownloadPath`. The
pipeline log records nothing for these probes, so retry by hand with the same account over
`ssh` to see the server's error.

**Now delete the probe.** Nothing in the pipeline ever removes anything from
`MusicDownloadPath`, and beets would otherwise try to import 4 KB of random bytes:

```powershell
ssh $dest "rm -rf '/music_download/ZZ_PnProbe'"     # $dest as set above
```

## Step 10 — Keep the console session rendering, unattended

**Do this before step 11.** Synthetic clicks need a desktop that is actually **rendering**,
not merely logged on. Windows stops rendering an RDP session the moment the client
disconnects **or is minimised**. Every click then lands nowhere, and the log shows
`Foreground is: no foreground window at all` followed by
`ADD FOLDER did not open the Browse For Folder dialog`.

The durable answer is to have the machine **auto-log-on to the console session**, which
renders whether or not anyone is connected. Run everything below **elevated, as the
pipeline account**.

### 10a. Remove any logon banner

A legal notice halts auto-logon at a dialog nobody is there to click, and writes no error
anywhere:

```powershell
Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' |
    Select-Object LegalNoticeCaption, LegalNoticeText
```

Both should be empty. If they are set and no policy requires them:

```powershell
Set-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' -Name LegalNoticeCaption -Value ''
Set-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' -Name LegalNoticeText   -Value ''
```

If Group Policy sets them, fix the policy. A GPO refresh will put the registry values back.

### 10b. Set auto-logon with Sysinternals Autologon

Autologon stores the password as an LSA secret. The `DefaultPassword` registry value
stores it in clear text.

```powershell
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
Invoke-WebRequest 'https://download.sysinternals.com/files/AutoLogon.zip' -OutFile "$env:TEMP\AutoLogon.zip"
Expand-Archive "$env:TEMP\AutoLogon.zip" -DestinationPath "$env:TEMP\AutoLogon" -Force
Get-ChildItem "$env:TEMP\AutoLogon" | Unblock-File
& "$env:TEMP\AutoLogon\Autologon64.exe"
```

In the dialog, enter the pipeline account, **Domain = the computer name** (or the AD domain;
never blank or `.`), and the password, then click **Enable**. Use the GUI rather than the
command-line form, which leaves the password in your PSReadLine history file.

Confirm:

```powershell
Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon' |
    Select-Object AutoAdminLogon, DefaultDomainName, DefaultUserName, DefaultPassword
```

You want `AutoAdminLogon = 1`, the pipeline account's name, and **no** `DefaultPassword`. If
it has a value, remove it with `Remove-ItemProperty ... -Name DefaultPassword`.

### 10c. Stop the desktop locking or blanking

```powershell
.\Set-PnUnattendedDesktop.ps1 -WhatIf
.\Set-PnUnattendedDesktop.ps1
```

This sets the machine inactivity limit (usually the real culprit on a server), removes the
lock screen, and turns off the screensaver and the monitor/standby timeouts, printing each
value before and after. The screensaver settings are per user, so run it as the pipeline
account. A value that reads back unchanged is being pinned by Group Policy
(`gpresult /h $env:TEMP\gp.html`).

### 10d. Register the reconnect task

Connecting over RDP moves the session off the console. `Reconnect-PnConsole.ps1` moves it
back when you disconnect. It runs as SYSTEM, triggered by session-disconnect event 24.

It waits 20 seconds and moves the session only if it is still disconnected then, and not
while an RDP connection is still being set up. Connecting over RDP briefly disconnects the
console session too, and before 2.42.0 the task moved it straight back and ended the
connection you had just made ("another user connected to the remote computer"). Every
decision is appended to `reconnect-console.log` in the pipeline's own log directory
(`<Root>\logs`, beside `pipeline-<date>.log`), so one directory holds both halves of a click
failure. If `config.psd1` cannot be read it falls back to the code folder.

**Upgrading from before 2.42.0: run `.\Register-PnReconnectTask.ps1` again.** The new script
alone stops the race, but the task must also QUEUE a disconnect that arrives while an earlier
run is still waiting, rather than discard it; the registration now checks for that.

**Edit the two settings at the top of `Register-PnReconnectTask.ps1` first.** `$dir` must be
this code folder, and `$user` the pipeline account's bare name. Then:

```powershell
.\Register-PnReconnectTask.ps1
```

It verifies the registered definition and prints `N passed, 0 failed`.

### 10e. Reboot

```powershell
Restart-Computer
```

The machine should come back logged on to the console. From another machine, without
connecting over RDP, `query session /server:<name>` should show the pipeline account on
`console`, State `Active`. If it shows `Disc` or no session at all, auto-logon did not
finish: revisit 10a and 10b.

### 10f. Prove the desktop renders with nobody connected

`console` / `Active` is not proof. A console session can still be locked or blanked. Run the
probe from a one-off task, as the pipeline account with an **Interactive** logon, then
disconnect before it fires. A task running as SYSTEM cannot see the user's desktop and
always reports it as locked.

RDP in, then in an elevated window. **Set `$dir` to the code folder.** Task Scheduler
registers an action pointing at a file that does not exist without complaint, then the task
fails silently when it fires. The `throw` below catches a wrong path before registration:

```powershell
$dir   = 'C:\pn\pipeline'                      # the code folder from step 2
$exe   = [IO.Path]::Combine($env:SystemRoot, 'System32\WindowsPowerShell\v1.0\powershell.exe')
$user  = "$env:COMPUTERNAME\$env:USERNAME"
$probe = [IO.Path]::Combine($dir, 'Test-PnUnattendedDesktop.ps1')
if (-not (Test-Path -LiteralPath $probe)) { throw "Test-PnUnattendedDesktop.ps1 is not in '$dir'. Copy it there (and Unblock-File it), or fix `$dir." }
# Concatenate. '...{0}...' + '...' -f $x formats only the right-hand string.
$arg   = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $probe +
         '" -ReportPath C:\pn-desktop-probe.txt -SaveScreenshot -Append'

$a = New-ScheduledTaskAction -Execute $exe -WorkingDirectory $dir -Argument $arg
$t = New-ScheduledTaskTrigger -Once -At ((Get-Date).AddMinutes(3))
$p = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Highest
Register-ScheduledTask -TaskName PnDesktopProbe -Action $a -Trigger $t -Principal $p -Force
```

**Close the RDP window with the X** (not Sign out, not minimise). The reconnect task puts the
session back on the console. Wait five minutes, reconnect, and read the report:

```powershell
Get-Content C:\pn-desktop-probe.txt
```

**No report file?** Ask the task what happened:

```powershell
Get-ScheduledTaskInfo -TaskName PnDesktopProbe | Select-Object LastRunTime, LastTaskResult
(Get-ScheduledTask -TaskName PnDesktopProbe).Actions.Arguments
```

| Result | Meaning |
| --- | --- |
| `LastRunTime` empty or before registration, `LastTaskResult 267011` | It has not fired yet. The trigger is three minutes after registration |
| `LastTaskResult 4294770688` (0xFFFD0000) | PowerShell could not find the `-File` path. Check the path in `Arguments`, then re-register with the right `$dir` |
| `LastTaskResult 0`, but still no report | The probe ran but could not write to `C:\`. Pass a `-ReportPath` the account can write to |

Every section should read `[PASS]`, and the last line *"This session has a real rendering
desktop."* Open the saved PNG as well: it should show the real desktop. An all-black image
means something is covering the screen. Then remove the probe task:

```powershell
Unregister-ScheduledTask -TaskName PnDesktopProbe -Confirm:$false
```

### Connecting over RDP from now on

| How you leave | Result |
| --- | --- |
| Close the window with the **X** | The reconnect task returns the session to the console within seconds. **Safe** |
| **Minimise** the RDP window | Rendering stops and **no event fires**, so nothing rescues it. **Never do this** |
| **Sign out** | Ends the session and kills the watcher mid-batch |

Clicks happen only when a batch enters Process: first ADD FOLDER, then START. A focused
terminal or Explorer window at that moment can keep Platinum Notes behind it. Connect, read
what you need, and close with the X. If a window must stay open, put Platinum Notes in
front.

## Step 11 — Prove ADD FOLDER and START in the console session

This is the one check nothing else can do for you: it clicks Platinum Notes' real buttons on
this machine's real desktop.

**It must run in the console session, with nobody connected.** The click points are computed
from the window's edges, and Platinum Notes scales its whole layout with the window size. So
the clicks are right only at the screen size the watcher sees, which is the console's. From
an RDP session at another resolution they miss. With Platinum Notes maximised on a 1920×1080
RDP session, ADD FOLDER landed on empty space; the same code at a 1024×768 console hit both
buttons. Both checks below therefore run from one-off scheduled tasks, like the desktop
probe in 10f. `Test-PnHandover.ps1` refuses to run anywhere else.

> **Changing the console's resolution means running this step again.** That includes a
> hypervisor display setting, or a monitor attached to a physical server. The clicks are
> proven at the resolution you test here and no other.

**Before you start:**

1. **Nothing else may stage or click.** The watcher task does not exist until step 12; if you
   are re-running this later, `.\pn-control.ps1 stop` first. The test refuses to run beside
   a watcher.
2. `PnInputDir` and `PnOutputDir` are **empty**. ADD FOLDER takes the whole staging root, so
   the test refuses otherwise.
3. Platinum Notes' own queue is empty.
4. A real audio file of **30 seconds or longer** is on this machine (`.flac .mp3 .wav .m4a
   .aiff .aif`). Very short synthetic tones make Platinum Notes error.

**Register both tasks.** RDP in, open an elevated window, and set `$dir` and `$track`. The
block throws before registering anything if either is wrong:

```powershell
$dir   = 'C:\pn\pipeline'                               # the code folder from step 2
$track = 'D:\music\Some Artist\01 Some Track.flac'      # a real track, 30 seconds or longer

foreach ($f in @('diagnose-clicks.ps1', 'Test-PnHandover.ps1')) {
    if (-not (Test-Path -LiteralPath ([IO.Path]::Combine($dir, $f)))) {
        throw "$f is not in '$dir'. Copy it there (and Unblock-File it), or fix `$dir."
    }
}
if (-not (Test-Path -LiteralPath $track -PathType Leaf)) { throw "No file at '$track'. Set `$track to a real audio file." }

$exe  = [IO.Path]::Combine($env:SystemRoot, 'System32\WindowsPowerShell\v1.0\powershell.exe')
$user = "$env:COMPUTERNAME\$env:USERNAME"
$p    = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Highest

# Concatenate. '...{0}...' + '...' -f $x formats only the right-hand string.
$clicks   = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' +
            [IO.Path]::Combine($dir, 'diagnose-clicks.ps1') + '" -Launch -ReportPath C:\pn-click-probe.txt'
$handover = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' +
            [IO.Path]::Combine($dir, 'Test-PnHandover.ps1') + '" -TrackPath "' + $track +
            '" -ReportPath C:\pn-handover-test.txt'

Register-ScheduledTask -TaskName PnClickProbe -Principal $p -Force `
    -Action  (New-ScheduledTaskAction -Execute $exe -WorkingDirectory $dir -Argument $clicks) `
    -Trigger (New-ScheduledTaskTrigger -Once -At ((Get-Date).AddMinutes(3)))
Register-ScheduledTask -TaskName PnHandoverTest -Principal $p -Force `
    -Action  (New-ScheduledTaskAction -Execute $exe -WorkingDirectory $dir -Argument $handover) `
    -Trigger (New-ScheduledTaskTrigger -Once -At ((Get-Date).AddMinutes(5)))
```

**Close the RDP window with the X** and wait about ten minutes; the handover test waits for
Platinum Notes to master both tracks. Then reconnect and read both reports:

```powershell
Get-Content C:\pn-click-probe.txt
Get-Content C:\pn-handover-test.txt
```

**The click probe** (`diagnose-clicks.ps1`, read-only) reports the console's resolution,
Platinum Notes' window and both click points, and saves `C:\pn-clicks-*.png` with a red
crosshair on each point. **Open the screenshot.** Each crosshair must sit on its button:
ADD FOLDER on the left, START PROCESSING on the right.

**The handover test** (`Test-PnHandover.ps1`) does what a batch does. It stages two probe
albums that both hold a track with the same name, clicks ADD FOLDER and START exactly as the
worker does, waits for both outputs, and checks they came back mirrored. Pass or fail, it
then removes the probe albums from both staging directories. Every check must read
`[PASS]`:

| Check | If it fails |
| --- | --- |
| `running in the console session` | It fired while you were connected. Re-register, and close the RDP window with the X before it fires. Started by hand from RDP instead, it waits up to `-ConsoleWaitSeconds` (90) for the session to reach the console: close the window with the X straight away, and `Reconnect-PnConsole.ps1` (step 10) must be registered to move it there |
| `no pipeline watcher is running` / `... is empty` | Stop the watcher, or look at what is in the staging directory before removing it: it may be the only copy of an album |
| `Platinum Notes' settings match the config` | Step 4 |
| `ADD FOLDER opened ...` (or `threw: ADD FOLDER did not open ...`) | The click missed. Compare the click probe's screenshot |
| `START was pressed ...` | START missed, or Platinum Notes could not process the track. Try a different file before suspecting the click |
| `both outputs came back mirrored` / `no output landed loose` | Mirroring is off (step 4) |

**No report file?** Use the result-code table in 10f, with `-TaskName PnClickProbe` or
`-TaskName PnHandoverTest`.

Finally, clear the two probe tracks from Platinum Notes' queue and remove both tasks. You can
leave Platinum Notes open; the watcher uses a running one and launches one otherwise.

```powershell
Unregister-ScheduledTask -TaskName PnClickProbe   -Confirm:$false
Unregister-ScheduledTask -TaskName PnHandoverTest -Confirm:$false
```

> **Integrity levels.** Both tasks run elevated (`-RunLevel Highest`), as the watcher does.
> A watcher at a lower integrity level than Platinum Notes has its synthetic input silently
> blocked by Windows, which looks exactly like a missed click. Start Platinum Notes only
> through the pipeline, or from an elevated window.

## Step 12 — Register the watcher task

Run this **elevated, as the pipeline account**:

```powershell
.\Register-PnScheduledTask.ps1 -WhatIf
.\Register-PnScheduledTask.ps1
```

**Do not hand-roll this task.** The script sets what a stock `Register-ScheduledTask` gets
wrong, then reads the registered XML back and checks every field:

| Setting | Value | What goes wrong otherwise |
| --- | --- | --- |
| `ExecutionTimeLimit` | `PT0S` | The default of 3 days kills the watcher mid-batch at 72 hours, with no trace in the pipeline log |
| Logon type | `Interactive` | "Run whether user is logged on or not" runs the task in session 0, which has no desktop |
| `MultipleInstances` | `IgnoreNew` | A second instance would start. The watcher's global mutex would then make it exit |
| Triggers | At logon, plus a **repeating 5-minute watchdog** | "Restart on failure" does **not** restart a watcher that crashed: it fires only when Task Scheduler cannot *start* the task. The watchdog tick is the only thing that brings one back, and `IgnoreNew` makes it free while the watcher is alive |
| Run level / priority | Highest / 5 | Matches Platinum Notes' integrity level. Normal priority is inherited by PN |

Every field should report `ok`. The script also cross-checks the logon trigger against
auto-logon, and warns about a mismatch, a clear-text `DefaultPassword` or a logon banner.
**Do not reboot until it reports no warnings.**

Two things to know:

- **The trigger matches the account by name.** Renaming the machine breaks it silently, so
  re-run this script after any rename.
- **An at-logon trigger fires at the next logon, not now.** `pn-control.ps1 start` in step 13
  starts the task on demand.

## Step 13 — The first real batch: one artist

Everything from here is real: real pulls, real deletes from the source, real Platinum Notes.

**1. Make the batch small.** In `config.psd1`:

```powershell
BatchTargetTracks = 1        # temporary: one packing unit
```

A packing unit is a top-level entry in `CompletedPath`, normally one artist, and a unit is
never split. So "one unit" can still be a whole discography. Assemble always takes at least
one unit into an empty batch -- one for the whole batch, not one per stack. Units are taken
oldest first across every stack.

A running watcher picks this up by itself: it checks `config.psd1` at the top of every tick
and at every phase boundary of a batch, and logs `config reloaded: BatchTargetTracks 500 -> 1`. Settings built at startup --
connections, stacks, `Root`, `PnInputDir`/`PnOutputDir`, `PnExePath`, `PipelineName`,
`SeekrUrl` -- are not reloaded: a change to one is logged as a WARN naming it, with an alert,
and needs `.\pn-control.ps1 stop`, then `start`. Each Assemble's `enumerating ... - target N
track(s) / NGB` line shows the values actually in use.

**2. Start the watcher and leave.**

```powershell
.\pn-control.ps1 start
```

This sets the enabled flag, starts the scheduled task, and waits until the watcher process
appears, for up to 90 seconds on a cold start. Then **close the RDP window with the X**.
The watcher runs hidden, on the console, with nobody connected. That is the configuration
production uses, so this run proves the task, the desktop and the pipeline together.

**3. Come back after 15–30 minutes.** Reconnect, and first stop it taking more work:

```powershell
.\pn-control.ps1 stop -Phase -NoWait
```

`-Phase` takes effect at the next **phase boundary**, which is what you want here: a batch
in progress stops cleanly between phases and resumes from there on the next `start`. A plain
`stop` would instead run this batch all the way out, Process and its clicks included, which
is exactly what you are trying to keep away from your windows. Nothing interrupts Platinum
Notes mid-batch either way.

> **Log lines that stop it early:** a `preflight` ERROR (Platinum Notes' settings do not
> match; the watcher alerts and exits by design; see step 4), or a `drain` line. Anything
> else, such as `assemble`, `pull` or `process`, means it is working.

## Step 14 — Verify the first batch

```powershell
.\pn-control.ps1 status
.\pn-report.ps1 -Last 3
$root = (Import-PowerShellDataFile .\config.psd1).Root
Get-Content "$root\logs\pipeline-$(Get-Date -f yyyy-MM-dd).log" -Tail 60
```

| Check | Expected |
| --- | --- |
| `pn-report.ps1` | The batch at Phase `done`, every album `shipped`, 0 quarantined |
| The log | `assemble` → `pull` → `process` → `collect` → `ship` → `housekeep: batch retired`, and **no** `no foreground window at all` |
| The `assemble` line | `read the source in one command (find)`. The alternative, `walked the source directory by directory`, is correct but slow; see Troubleshooting |
| Source, `CompletedPath` | The artist's folder is **gone** |
| Destination, `MusicDownloadPath` | `Artist\Album\*_pn.*` with the structure intact, and nothing else: artwork and sidecars are not shipped |
| Track counts | Outputs match inputs, album for album |
| `PnInputDir`, `PnOutputDir` | Empty |
| `Root\failed` | Empty |
| One shipped file | Plays, has a plausible size for its duration, and its tags survived |

On the servers, substituting the artist that the batch took:

```powershell
$src  = 'music@downloadserver.example.net'     # the download host the artist came from
$dest = 'music@store.example.net'              # the destination host
ssh $src  "ls -la '/completed' | head -50"
ssh $dest "find '/music_download/<Artist>' -type f | head -50"
```

If the artist is **still in `CompletedPath`** after a clean `batch retired`, the SSH account
cannot delete there (step 6). Fix that before anything else, or the artist will be processed
again and again.

If an album landed in `failed\`, both halves are saved there with a `verdict.json` giving
the reason, and the next batch retries it automatically. Read the reason first. A failure
caused by this machine, such as a missed click or a locked desktop, needs fixing before the
retry budget runs out.

## Step 15 — Open the throttle

Only once step 14 is clean.

**1. Make sure nothing is running** (`pn-control.ps1 status` should show no watcher and no
active batch), then set the real batch size in `config.psd1`:

```powershell
BatchTargetTracks = 500
BatchMaxGB        = 60       # within what step 5's disk arithmetic allows
OutputSizeRatio   = 0.55     # at or above your measured blend (step 5)
DiskMarginGB      = 10
```

**2. Start and leave:**

```powershell
.\pn-control.ps1 start
```

Close the RDP window with the X. The watcher now runs batch after batch, with no pause
between them. It sleeps only when idle, disabled, or recovering from a failure.

As a rough reference, a 500-track batch took about 45 minutes end to end on the original
deployment. **Do not extrapolate from the one-artist batch**: a tiny batch is almost entirely
fixed cost (launching Platinum Notes, ADD FOLDER, START, the output settle window), so it
measures startup, not throughput.

**3. Check the first full batch** the same way as step 14. If batches keep stopping well
short of `BatchTargetTracks` and `BatchMaxGB`, look for the WARN
`disk headroom trimmed this batch` and run `.\diagnose-assemble-ceiling.ps1`. The disk is
the limit, not a hard-coded cap.

If transfers look slow, `.\Measure-PnTransfer.ps1` compares one SFTP session with several.
`TransferWorkers` (default 8) helps only when a single stream fails to saturate the link.

---

## Day-to-day

Use **`pn-control.ps1`**. It manages the watcher process and the flags together:

```powershell
.\pn-control.ps1 start          # enable, then make sure a watcher is running
.\pn-control.ps1 stop           # finish the BATCH in flight, then stop -- and WAIT for the exit
.\pn-control.ps1 stop -Phase    # stop when the current PHASE returns, holding the batch there
.\pn-control.ps1 stop -NoWait   # request the stop and return
.\pn-control.ps1 stop -Now      # disable and kill immediately
.\pn-control.ps1 status         # flags, active batch, whether a watcher is alive, heartbeat, log tail
.\pn-control.ps1 watch          # live view: phase, progress, rate, ETA (Ctrl+C stops watching only)
.\pn-report.ps1 -Last 10        # retired batches, shipped/quarantined per batch
```

The raw `pn-pipeline.ps1 enable` / `disable` only write a flag file. They neither start nor
stop the process, and `pn-pipeline.ps1 status` does not say whether a watcher is alive.
Specifically:

- **There are three stops, and they differ only in how much work they let finish.** `stop`
  finishes the batch in flight — mastering included, so hours — and stops before assembling
  another. `stop -Phase` (alias `-Stage`) stops when the current phase returns and holds the
  batch there; that is what a plain `stop` did before 2.44.0. `stop -Now` kills the watcher.
  `status` names whichever is pending: `Draining  True (batch stop pending)`.
- **`disable` together with a pending stop never exits.** A disabled watcher never reaches
  the drain check. `pn-control.ps1 stop` refuses to request one on a disabled pipeline for
  this reason, and if a pipeline is disabled while a stop is already pending, `status` says
  `STUCK` rather than promising an exit that cannot come. Re-enabling is not the way out of
  that: `enable` **clears** the pending stop, so it takes `start` and then `stop` again — or
  `stop -Now`.
- **`stop -Now`** loses nothing permanently, because the manifest resumes at its last
  phase. But it can leave Platinum Notes mid-batch, and the next Stage then quarantines
  those outputs as orphaned. Prefer `stop` or `stop -Phase`.
- **Weeks with no downloads:** `.\pn-pipeline.ps1 disable`. The loop sleeps and makes no SSH
  connections.

Where things are:

| What | Where |
| --- | --- |
| Pipeline log | `Root\logs\pipeline-<yyyy-MM-dd>.log`: one event per line, tab-separated, pruned after `LogRetentionDays` |
| Crash record | `Root\logs\crash.log`: errors that escaped the script, which the hidden window would otherwise swallow |
| Batch history | `Root\batches\<id>\manifest.json`: kept permanently; `pn-report.ps1` reads these |
| Quarantine | `Root\failed\<batch>\<album>\{input,output}` plus `verdict.json` |
| Daily summary | ntfy, at `SummaryTime` |

**Is it stopped or stuck?** `pn-control.ps1 status` reports the heartbeat. Every long loop
beats, so `HUNG - last beat NN min ago` means a live process that is doing nothing. The next
watchdog tick kills and replaces it after `HeartbeatStaleMinutes`. If the watcher is simply
gone, check `crash.log`, then `pn-control.ps1 status`, then
`Get-ScheduledTaskInfo -TaskName PnPipeline`. A `LastTaskResult` of `267009` means *running*.

---

## Upgrading the code on an existing install

`config.psd1` is the only file in the code folder that belongs to you. All state lives under
`Root`, so replacing the code does not touch it.

**Before you replace the code folder,** check what is staged. `pn-control.ps1 status` must
show no batch, or one held at a phase boundary, and the staging trees (`PnInputDir`,
`PnOutputDir`) must belong to it. `.\diagnose-strays.ps1` prints both and is read-only.
**`Root` must never be inside the code folder:** replacing the folder deletes it, and every
manifest with it. From 2.53.0 the pipeline refuses to start when it is.

```powershell
.\pn-control.ps1 stop              # waits until the watcher exits
.\pn-control.ps1 status            # no watcher running
```

In a **new** PowerShell window (an old one still has the previous module imported):

```powershell
cd C:\pn
Rename-Item pipeline pipeline.old
Expand-Archive .\pn-pipeline.zip -DestinationPath C:\pn\pipeline      # the new git archive export
cd C:\pn\pipeline
Copy-Item ..\pipeline.old\config.psd1 .
Get-ChildItem -Recurse | Unblock-File
(Import-PowerShellDataFile .\PnPipeline.psd1).ModuleVersion          # the version you expect
powershell.exe -NoProfile -Command "Import-Module Pester -MinimumVersion 5.0; Invoke-Pester .\tests"
.\Register-PnScheduledTask.ps1     # idempotent; picks up any change to the task definition
.\pn-control.ps1 start
```

- **Replace the folder; never merge into it.** `PnPipeline.psm1` dot-sources every `.ps1`
  under `Private\` and `Public\`, so a stale file left behind still loads.
- **Every newly copied file needs `Unblock-File` again.** The Mark of the Web is set per file.
- **Stopping mid-batch is fine.** `stop -Phase` stops at a phase boundary and the batch
  resumes on the new code, provided the manifest format has not changed between versions.
  (A drain flag left in `StateDir` by a pre-2.44.0 version reads as a `-Phase` stop, which
  is what it was asked for.) Read the
  release notes (`README.md` and the git log for `tools/pn-pipeline`) for behaviour changes
  and new config keys before you start.
- Keep `pipeline.old` until the first batch on the new code has retired, then delete it.

**Upgrading to 2.53.1.** Nothing to do, and no new keys. One fix:

- **A batch made only of retried albums no longer stops as "a whole batch".** Overnight
  on 2026-10-16 both pipelines drained their sources. On each, the next batch
  (`2026-10-16T043627`, `2026-10-16T051756`) was only the 6 and 7 albums that the
  batch before had quarantined, brought back through the retry source. Platinum Notes
  refused the same tracks again, so every album came back short. The whole-batch rule
  still counted retried albums (2.52.2 left it that way on purpose), so Collect called
  it an outage. Every watchdog restart then judged the same albums again and stopped
  again, until morning. Platinum Notes was mastering fine: the "no outputs found" stop,
  which runs before this rule, did not fire. The whole-batch rule now looks only at
  albums *not* from the retry source: it stops when every one of those is short and
  there are more than two of them. A batch made only of retries is quarantined as
  usual, and each album's second strike deletes it. A Platinum Notes that masters
  nothing at all is still stopped by the "no outputs found" check.
- The stop message names the rule that fired. Until now every Collect and Ship stop
  quoted "More than MaxBatchQuarantines (10)", even for a whole batch of 6. A
  whole-batch stop now reads "A whole batch of more than 2 album(s) failing ...".

  **A batch held by this before the upgrade** needs nothing extra. On the next restart
  Collect judges it again under the new rule and quarantines its albums.

**Upgrading to 2.53.0 (the safety gate).** One step to do first, once:

1. `.\pn-control.ps1 stop`, and wait for it.
2. If `Root` is inside the code folder (the old default put it at `<code>\logs`), move it out:
   `New-Item -ItemType Directory C:\pn\state`, move everything under the old `Root` there
   (`batches\`, `failed\`, `state\`, `logs\`), set `Root = 'C:\pn\state'` in `config.psd1`.
   2.53.0 refuses to start with `Root` inside the code folder.
3. Replace the code folder as below, then `.\pn-control.ps1 start`.

What changes:

- **Deletes happen for two reasons only.** An album's files go when it has shipped, or when it
  failed processing and spent its retries. A redundant copy goes when another verified copy
  exists. Every delete is checked first; a check that fails stops the pipeline with
  `delete:<reason>`, and that is a bug to report.
- **Files no batch owns stop the pipeline.** Audio in `PnInputDir`, or `*_pn.*` in
  `PnOutputDir`, that the active batch does not own stops the watcher before Assemble and
  before every phase, naming the folders. Move them out, then `pn-control start`. Nothing is
  adopted automatically. Stage no longer moves stray output to `failed\orphaned-output-*`,
  and the condemned sweep no longer deletes existing ones: it names them; move or delete them
  by hand.
- **A lost manifest can be restored.** The manifest is also written to
  `PnInputDir\.pn-batch.json` once Pull starts. If `Root` is lost, `pn-pipeline.ps1 adopt`
  puts it back and the batch resumes where it was.
- **The disk brake (`DiskBrakeGB`, default 5).** Below it on any staging volume, nothing is
  copied, moved or charged; mid-batch, Platinum Notes is paused with a START click (its queue
  is kept) and resumed at `DiskBrakeGB` + 5 GB. Short albums in a batch the brake fired in are
  not quarantined: the batch is mastered again, once.
- **Process waits for each output by name.** An output PN writes that the batch did not hand
  it stops the batch at once, and PN is closed.
- **Stops alert once,** with an hourly reminder and a "Cleared, resuming" when they clear.
  `pn-control status` shows the stop as `HELD`.
- The suite needs at least 10 GB free on the TestDrive volume (the watcher tests run the
  real brake).

**Upgrading to 2.52.2.** Nothing to do, and no new keys. One fix:

- **Retried albums no longer count toward `MaxBatchQuarantines` in Collect.** On
  2026-10-13, batch `2026-10-13T170659` (551 albums) came back with 11 albums short. Six
  were new. Five had been quarantined by the batch before and came back through the retry
  source, and Platinum Notes refused them again. 11 is more than 10, so Collect treated
  the batch as an outage and stopped. Every watchdog restart after that judged the same
  11 albums again and stopped again, from 20:52 until the limit was raised by hand. The
  albums that came through the retry source have already failed once on their own, so
  failing again says something about the album, not about Platinum Notes or the box. They are still
  quarantined, and on their second strike deleted, as before. They just don't count
  toward the limit. The rest of the batch's protection is unchanged:
  - More than `MaxBatchQuarantines` *other* albums short still stops the batch.
  - A whole batch of more than two albums short still stops it, retried albums included.
    A Platinum Notes that masters nothing is an outage, whoever's albums it had.
  - Ship counts every album as before. A refused or vanished output is never the album's fault.

  The stop message now says how many of the short albums were retried. **If you raised
  `MaxBatchQuarantines` to get past this, set it back to 10** (or remove the line) after
  upgrading.

**Upgrading to 2.52.1.** Nothing to do, and no new keys. One fix:

- **The clicks are scaled by the monitor's DPI, not Platinum Notes' window DPI.** On
  2026-10-08 on WIN-21GIN19L4E0, at the 1024x768 console at 100%, PN's window reported
  144 DPI (150%). The probable cause is that the session had signed in over RDP from a client at 150%.
  The buttons were at the offsets times 1.0. Scaling them by 1.5 put ADD FOLDER on the
  empty queue below the button and START beside OPEN OUTPUT FOLDER, so every handover in
  that session missed. Where the two agree (a session that signed in at the console), the
  clicks are unchanged. `diagnose-clicks.ps1` now prints both (`DPI monitor/window`) and
  says when they differ. After upgrading, run `diagnose-clicks.ps1` and
  `Test-PnHandover.ps1` at the console (step 11) with nobody connected.

**Upgrading to 2.52.0.** Nothing to do. Two optional keys, both reload live:
`MaxBatchQuarantines` (default 10) and `FailedMaxAgeHours` (default 72, 0 = off). Changes
(operator, 2026-10-07):

- **A Platinum Notes outage stops the pipeline and touches nothing.** When PN cannot be
  driven ("pn control failed") or keeps vanishing, the batch stays staged and the watcher
  stops. Nothing is copied to `failed\` and no album spends a retry, however many handover
  ladders pass. Before this, MaxHandoverLadders quarantined the whole batch: 466 albums on
  10-05 and 620 on 10-07 (74 GB copied to `failed\` until C: filled).
- **More than a few albums is a pipeline failure.** If Process, Collect or Ship would
  quarantine more than `MaxBatchQuarantines` albums from one batch, it stops instead, and
  the albums stay in `PnInputDir` / `PnOutputDir`. So does a WHOLE batch failing at once
  when it holds more than two albums, whatever `MaxBatchQuarantines` says. A destination
  that refuses the whole batch leaves it in the outbox, and the first pass that ships
  anything carries on. One or two albums are still quarantined, retried and deleted as
  before.
- **`failed\` entries are deleted after `FailedMaxAgeHours`** even with a retry left, but
  only when the batch just retired took no retry albums, which means nothing is picking
  them up. While the retry source is still working through a backlog, age deletes nothing.
- **`retry -Batch` on a batch not yet collected** returns albums the Process phase
  quarantined to pending when their staged input is still whole. It also removes their
  `failed\` copy and takes back the outage's strike. A batch Collect stopped is rewound to
  Process. First, the outputs of the albums Collect found short or still open are deleted,
  so a half-written file cannot survive the re-run. If PN still holds one, the command
  refuses and says to close PN. PN then masters those albums again from the inbox. **For batch `2026-10-07T123953`:**
  stop the watcher, deploy, check PN with `Test-PnHandover.ps1`, then
  `pn-pipeline.ps1 retry -Batch '2026-10-07T123953'` and start. Its 619 albums come back
  from `C:\pn\in`. The MAX_PATH album stays quarantined. The copy of `failed\` moved off
  the box can be deleted once the batch ships.

**Upgrading to 2.51.1.** Nothing to do, and no new keys. One fix:

- **"Maximised" now means it fills the screen.** Before a click, Platinum Notes counted as
  maximised once Windows said it was zoomed and its size had stopped changing, but PN can
  report zoomed at less than full size. From 2026-10-05 to 10-07 on WIN-21GIN19L4E0 every
  ADD FOLDER click missed after "maximised it (400 ms)". The only handovers that worked
  were the ones where the operator maximised PN by hand, often twice. The window must now
  cover its monitor's work area. A zoomed window that falls short is restored and maximised
  again, up to 3 times, which is what the operator did by hand. The `maximised it` and
  `could not maximise` lines now give the window rect and the work area, so a short window
  shows up in the log. After upgrading, run `Test-PnHandover.ps1` at the console (step 11)
  with nobody connected.

**Upgrading to 2.51.0.** Nothing to do. Two optional keys, `SourceDownCedeMinutes`
(default 30) and `PullCoolOffHours` (default `@(1, 6, 24)`), both reload live. Changes:

- **An outage is no longer charged to albums.** A failure counts against an album only when
  the stack answered about that album, or when the stack still answers its claim touch. On
  2026-09-30 a broken claim route quarantined 63 albums that were never attempted.
- **A source that stays down cannot hold a batch.** After `SourceDownCedeMinutes` its
  remaining albums are ceded out of the batch, uncounted, and the batch carries on. `0`
  keeps the old behaviour (the batch waits).
- **A given-up album goes straight back to its stack and cools off** for 1h, then 6h, then
  24h before this box selects it again; one more give-up moves it to `.pn-failed`. It used
  to sit in the claim slot until the end of Pull and then be skipped for 14 days.
- **Counters from 2.50.x** no longer exclude their albums: an album skipped for a spent
  retry budget is selectable again at the first Assemble, and its next give-up starts the
  ladder. `pn-pipeline.ps1 retry -Source <name>` clears one source's counters outright.
- **Every Assemble poll stays fast** however many albums are cooling: one read of the
  counters instead of a check per album.
- `status` shows albums cooling off and sources the batch has found down.
- **Every decision says what happened, why, and what happens next** — one line shaped
  `what; cause: ...; next: ...` under its own event (`attempt`, `not-charged`, `outage`,
  `cede`, `giveup`, `pn-failed`, `release`, `cooloff`, `operator`), and each Pull pass ends
  with a `pass summary:` line. `pn-pipeline.ps1 trace -Album <path>` or `-Source <name>`
  prints one album's or source's history across days. Lines that read `(attempt N)` under
  the `pull` event are now `attempt` lines; anything grepping for the old text needs updating.
- **A stack found down is not asked again before that Pull pass ends.** Its claims stay held,
  with a `release` line saying how many, until the next Pull pass or the next Assemble finds
  it answering; another pipeline's reaper takes an idle one after `ClaimReleaseMinutes`.
  Before, the end of Pull spent another connect timeout on it.
- **Expect slow Pull passes while a stack is down, not a stuck watcher.** Measured on box1
  with `SshTimeoutSeconds` 30: the pass in which a box dies mid-transfer took 5-8 min
  (stalled transfers wait out WinSCP's timeouts); each claim call costs ~24 s to a box that
  drops connections and ~3 min to one that accepts them and never answers (an overloaded
  sshd). The batch is still ceded on time, and every pass still ends with its
  `pass summary:` line -- a pass with none means something threw; check the log.
- **Two probes check the outage path against the real WinSCP code,** run by hand under 5.1:
  `verify-dead-stack.ps1` needs no server (it points at addresses that never answer);
  `verify-midtransfer-death.ps1 -SshHost ... -RemoteHome /home/<user>` drives a real stack
  through a local relay that goes silent mid-transfer, inside a `pn-deadtest-*` scratch
  folder it removes. From Git Bash, set `MSYS_NO_PATHCONV=1` first, or `-RemoteHome` is
  rewritten into a Windows path (the script refuses it).

**Upgrading to 2.50.6.** Nothing to do. One fix:

- **Platinum Notes is maximised before every click.** The click points are fixed offsets
  from the window's edges, measured with PN maximised at the console's resolution, and PN
  scales its whole layout with its window size. Since the queue reset restarts PN before
  each processing run, it came back un-maximised every time. PN is now launched maximised,
  and ADD FOLDER and START both maximise it (if needed) after bringing it forward and
  before reading its position. They wait until the maximise has finished and the window's
  size has stopped changing. A window that had to be maximised logs an INFO line. One that
  would not maximise logs a WARN and is clicked anyway, as with the foreground check.
  `diagnose-clicks.ps1`'s "maximised" line should now read True during a batch.

**Upgrading to 2.50.5.** Nothing to do. Two changes:

- **Every shell command PN sends has the keep-alive, not only the listing.** Claims,
  slot-state reads, commits, releases, the claim touch, reconcile, the claim listing, reaps,
  cleanup, the empty-folder sweep, the batch delete, the ship-temp sweep, the capability
  probes, and Ship's rename all print their answer at the end, so on a slow host any of
  them could be abandoned while working. They now all go through one path
  (`Invoke-PnShellCommand`). The tick is a third of the endpoint's `SshTimeoutSeconds`,
  between 1s and 10s. Verified on the overflow storagebox: a 130s claim-shaped command
  completed with 12 ticks and its verdicts intact.
- **The diagnostics report what failed and how long it took.** `diagnose-gather.ps1` sends
  its commands the way production does, times every step, prints the host's load, and runs
  each step on its own, so one dropped session no longer hides the rest.
  `verify-claims.ps1` reports a racer that died with its real error, instead of PowerShell's
  "cannot remove the job … child job", and stops waiting at the gate for a racer that
  already failed.

**Upgrading to 2.50.4.** Nothing to do. One fix:

- **A slow listing is no longer given up on.** On 2026-09-30 an overflow storagebox under
  load (load average ~190) took 115-120s to run the listing's `find`. The listing prints
  nothing until `find` finishes, so WinSCP heard nothing for `SshTimeoutSeconds`, reported
  "Host is not communicating for 30 seconds" and gave up at about 95s, falling back to the
  walk every time. The listing now prints a `PN_TICK` line every 10 seconds while it runs.
  The album rows are held back until the ticks stop, so a tick never lands inside one.
  `diagnose-gather.ps1` sends the same command, so it benefits too.

**Upgrading to 2.50.3.** Nothing to do. Three fixes, all from 2026-09-30, when both
pipelines claimed every album on the two overflow storageboxes and then could not pull one:

- **A session the host drops no longer shuts a source out until restart.** The storagebox
  sometimes closes a live SSH session mid-command. When that cut a listing short, the
  follow-up `find` check threw, and the throw was taken to mean the server has no usable
  `find`. That verdict lasted the watcher's lifetime. Now only a check that actually answers
  can set it. A dropped session costs one listing, which falls back to the walk for that tick.
- **Claiming no longer depends on the listing's verdict.** It gated the claim probe too, so
  every Pull logged `holds this album's claim but cannot be reached through its claim route`,
  failing in under a second, on a box it had claimed from minutes earlier. After 3 attempts
  those albums were marked quarantined, still sitting in the pipeline's claim slots. The claim
  probe is now the only judge of claiming.
- **A refill round reports progress.** Its re-listing ran without a progress line or a
  heartbeat: 19 silent minutes when it walked both storageboxes. It now reports every 30s,
  like the first listing.

**Upgrading to 2.50.2.** Nothing to do. One fix:

- **An unanswered claim probe now says what it hit.** On 2026-09-30 the overflow boxes logged
  only `cannot claim: the claim capability probe got no answer`. The session's own error was
  swallowed, so a refused key, a host-key mismatch and a refused shell channel all read the
  same. The line now ends with that error in brackets, or with the reply that lacked
  `PN_CAP_DONE`. The alert still fires once per refused set, not per changing message.

**Upgrading to 2.50.1.** Nothing to do. One fix:

- **Housekeep no longer deadlocks on a Platinum Notes stuck on a track.** On 2026-09-29 PN
  hung on one track of a 539-album batch with its window up. The process phase ended
  `reason=stalled` with PN healthy and left it running, Collect quarantined the album, and
  Housekeep could not delete the input PN still held, so it went systemic `could not empty
  C:\pn\in` every five minutes: the only kill was the restart before the next handover, which
  needs Housekeep to finish. Housekeep now stops a running PN when the staging trees will not
  empty, then retries, and the systemic message names the file that is left.

**Upgrading to 2.50.0.** Nothing to do. One optional key, `MaxHandoverLadders` (default 3),
which reloads live. One fix:

- **A batch Platinum Notes never starts on is no longer re-driven for ever.** On 2026-09-29 a
  single retried album, hard-clipped at the source, made PN master nothing. Each spent handover
  ladder stopped the watcher 'systemic', the watchdog restarted it into the same batch, and it
  cycled every 1 h 50 min with no bound. Now a batch made only of retried albums is quarantined
  on its first spent ladder, which usually condemns them, and any other batch after
  `MaxHandoverLadders` ladders. The pipeline then moves on. A batch already stuck like this at
  the upgrade is judged on its next ladder.
- **The same holds when Platinum Notes dies on every relaunch without mastering anything.**
  That path stopped 'systemic' after `MaxTransientAttempts` relaunches and then, past its
  limit, ran PN once and stopped again on every watchdog restart, for ever. Each such stop now
  counts as one ladder against `MaxHandoverLadders`, and a retry-only batch is judged at the
  first.

**Upgrading to 2.49.1.** Nothing to do, and no new config keys. `failed\orphaned-output-*`
follows the same rule as condemned albums: the "deleted" line is written before the delete,
and a directory whose line cannot be written waits for the next sweep. Both the Stage line
("orphaned output moved to ...") and the "deleted" line now name the album directories it
held, so a deleted orphan stays traceable.

**Upgrading to 2.49.0.** Nothing to do, and no new config keys. Three behaviour changes:

- **Only audio ships.** Top-level artwork, cue sheets and other non-audio files no longer
  ride along to `MusicDownloadPath`. Subfolder files never did. Both are dropped with the
  staging tree.
- **A condemned album is recorded before it is deleted.** If the log cannot be written,
  the album waits for the next sweep instead of being deleted with no record. Each
  album's quarantine counter is cleared as it goes, not in a block a throw could skip.
- **A locked log no longer loses lines or stops the watcher.** `Write-PnLog` retries for
  about 1.5 s, then writes to `pipeline-<date>.fallback.log`. Check for that file when
  reading a day's log.

A short album's reason now names the tracks with no output:
`expected 3 output(s), found 2; no output for 'xedh 03.mp3'`.

**Upgrading to 2.48.0.** Nothing to do, and no new required keys. One addition:

- **A track budget: `pn-control.ps1 start -Tracks N`** processes about N tracks and stops,
  however many batches that takes, for boxes that may only burst on the CPU for so long a
  day. Each batch is still at most `BatchTargetTracks`; the last is cut to what is left and
  can overshoot by one artist. See README, "Running a fixed number of tracks". Existing
  `batch-budget` files carry on as batch budgets. The watcher's counter starts counting
  tracks from the upgrade, so `budget`'s lifetime track total begins at 0. Only tracks
  Platinum Notes saw are spent: ceded albums and Pull/Stage quarantines are not. A quarantine
  now records the phase it happened after (`QuarantinedAfterPhase` in the manifest); one in a
  batch that was in flight at the upgrade has none, and is counted.

One fix: **batch ids now carry seconds**, `2026-09-26T140512` rather than `2026-09-26T1405`.
A batch that finished inside the minute it started (one album, or every album ceded at Pull)
handed its id to the next batch. That batch then wrote into the old batch directory, shared
its claim directory on every stack, and was never counted against a budget. An id that is
already taken now steps forward a second. Older batch directories keep their names and sort
in time order alongside the new ones. Pass the full new id to `retry -Batch`.

**Upgrading to 2.47.1.** Nothing to do, and no new required keys. One fix:

- **An album whose path holds a typographic apostrophe (’) is now counted.** PowerShell
  reads U+2018..U+201B as single quotes, so the attempt counter for such an album was saved
  as a file that did not parse, and every read came back 0. Its quarantines never added up
  to `MaxQuarantineAttempts`, and the retry source offered it again every batch, for ever.
  MEASURED 2026-09-25 on both boxes: ~13 passes each, one every 4.5 minutes. Pull counters
  for such paths never added up either. The broken counter files are overwritten on the next
  write, so an album looping at upgrade time gets at most one more pass.

**Upgrading to 2.47.0.** Nothing to do, and no new required keys. Three behaviours change,
all of them from the first live Platinum Notes drive (2026-09-23):

- **Platinum Notes is restarted before each handover.** It will not enqueue a path it has
  already been given for the life of the process, so a recurring staged path — a revived
  batch, a re-offered album, a re-downloaded release — used to produce either healthy
  albums quarantined as *"expected N output(s), found 0"* or *"processing never started"*
  until the ladder gave up. Costs one launch per batch, is vetoed by fresh output so it can
  never interrupt mastering, and `PnRestartEachBatch = $false` opts out.
- **The temp sweep actually runs.** It used to refuse whenever Platinum Notes was running,
  which is every time Housekeep calls it, so it had never swept anything on any box. Its
  real guards — the batch-start window and the sharing violation on a held file — are
  unchanged. **A sweep that declines now logs `temp sweep skipped: <reason>`**, so silence
  means it ran.
- **`Get-PnAppErrorLogPath` finds the log on a real install**:
  `%LOCALAPPDATA%\Mixed In Key\PlatinumNotes\<version>\PlatinumNotesErrorLog.xml`.
  `PnErrorLogPath` is still the override if your box differs.

**Upgrading to 2.45.0.** Nothing to do, and no new required keys — but three behaviours
change, all of them fixing something measured:

- **The first `status` after the upgrade does one full pass over `batches\`** to index
  which of them are abandoned, then never again (the sentinel lives in `StateDir`). On a
  year of batches that pass takes ~35s; every `status` after it is a directory listing.
  Wiping `StateDir` costs one more pass, and nothing else.
- **Housekeep now sweeps Platinum Notes' abandoned temp files** — only files older than the
  batch that just finished. Look for `swept N abandoned Platinum Notes temp file(s)`.
  `PnTempSweep = $false` turns it off. (This said *"only while PN is not running"*, which
  was true and was the reason it never swept anything before 2.47.0 — see above.)
- **An album that fails twice for the byte-identical reason is now marked permanent**, so
  it is not offered a third pass it cannot pass. Optionally set `PnErrorLogPath` so Collect
  can read PN's own log and say *why* a short album was short; without it, behaviour is as
  before except for the repeat rule. Both are described in `config.example.psd1`.

**Upgrading from before 2.29.0 with a non-empty `failed\`.** Existing entries have no
`verdict.json`, so each counts as one quarantine and, with the default
`MaxQuarantineAttempts = 2`, gets exactly one automatic retry. The retry source is offered
ahead of the download stacks, so a large backlog delays new downloads by a batch or two. To
condemn the old backlog instead of reprocessing it, set `MaxQuarantineAttempts = 1` for the
first run, then put it back to `2`.

---

## Adding download stacks: single-host to fleet

No code change is needed. It is a `config.psd1` edit and a watcher restart.

1. `.\pn-control.ps1 stop`.
2. For each new stack, run `.\pn-pipeline.ps1 scan-hostkey -SshHost <ip>`, verify the result
   (step 7), and put it in **that stack's** `config.ini` as `[Seekr] ssh_host_key_fingerprint`.
   A stack cannot register without it. See `soularr/DEPLOY.md`.
3. Edit `config.psd1` into the registry-driven shape from step 6:

   | Key | Action |
   | --- | --- |
   | `SeekrUrl`, `SeekrApiKey` | **Add** |
   | `Destination` | **Add**, with `SshHost`, its own `SshHostKeyFingerprint`, and `MusicDownloadPath` |
   | `MusicDownloadPath` | **Move** into `Destination` |
   | `CompletedPath` | **Keep** at the top level; every stack inherits it |
   | `SshHost` | No longer used for sources, which derive theirs from the registry. The destination's host goes inside `Destination` |
   | `SshUser`, `SshKeyPath`, `SshPort`, … | **Keep** at the top level; all endpoints inherit them |

4. Confirm the SSH account can list, read and delete in `CompletedPath` on every new host.
5. `Import-PowerShellDataFile .\config.psd1`, then `.\diagnose-gather.ps1`. Every stack
   should be listed on its own host.
6. `.\pn-control.ps1 start`, then read the first `assemble` line. It should name every
   source: `enumerating stack1:/completed, stack2:/completed - target ...`.

What changes:

- A named source stages under `PnInputDir\_src_<name>\`. The single-host `default` source
  keeps the plain path, so albums already in flight are not pulled again.
- An unreachable stack is **skipped**, not treated as empty:
  `skipped N unreachable source(s): ...`. Watch for that line, because a stack that quietly
  stops answering has no other symptom.
- A stack that shuts down is drained until a successful, empty listing proves nothing is
  left, and only then retired.
- If Seekr is down, PN keeps working from `state\fleet-cache.json`.

`README.md`, **Gathering from several download stacks**, has the rest.

---

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| "running scripts is disabled", or "is not digitally signed" | Execution policy, or Mark of the Web on copied files | `Unblock-File` and `Set-ExecutionPolicy` (step 2) |
| Every Pester test fails with syntax errors | Windows' bundled Pester 3.4.0 was loaded | `Import-Module Pester -MinimumVersion 5.0` first (step 3) |
| "Unable to resolve package source" | The PowerShell Gallery requires TLS 1.2 | Set `SecurityProtocol` (step 3) |
| `Config is missing required key: ...` | A required key is absent or blank | Step 6. With `SeekrUrl` set, `CompletedPath` must be at the top level |
| Every connection fails host-key verification | `SshHostKeyFingerprint` pasted from `ssh-keygen` (256 vs 255 bits), or `Destination` inherited another host's fingerprint | Paste exactly what `scan-hostkey` printed; state the fingerprint inside `Destination` (step 7) |
| `Checked: False` from the PN settings check | `user.config` has not been written yet | Change any Personalize setting and **close** Platinum Notes (step 4) |
| The watcher starts and exits at once; the log has a `preflight` ERROR naming `LongPathsEnabled` | Windows long paths are off | Set it to 1 (step 3), then `pn-control.ps1 start` |
| The watcher starts and exits at once; the log has any other `preflight` ERROR | Platinum Notes' settings do not match `PnOutputDir`, or mirroring is off | Fix them in PN (step 4), close PN, `pn-control.ps1 start` |
| Systemic stop: `unhandled fault in collect ... DirectoryNotFoundException ... failed\...` | A quarantine copy ran past 260 characters on a version without the long-path preflight | Set `LongPathsEnabled` to 1 (step 3), `pn-pipeline.ps1 retry -Batch <id>`, then `pn-control.ps1 start` |
| "Another PnPipeline watcher is already running" | The global mutex is held | Another `powershell.exe` is running the watcher; `pn-control.ps1 status` shows it |
| `Foreground is: no foreground window at all`, then `ADD FOLDER did not open the Browse For Folder dialog` | No rendering desktop: the RDP window was minimised or disconnected with the reconnect task missing, the session is locked, or the task is running in session 0 | Step 10. Re-run the desktop probe (10f). `Export-ScheduledTask -TaskName PnPipeline` must show `<LogonType>InteractiveToken` |
| `Could not confirm Platinum Notes is in the foreground; clicking anyway.` | A warning. The window it names is in front | If that window is your terminal, click Platinum Notes or disconnect with the X |
| `handover to Platinum Notes failed (attempt N), batch held` | ADD FOLDER or START did not take | Usually clears itself on the next tick. If it repeats, run step 11 again and open the click probe's screenshot |
| ADD FOLDER or START misses when driven from an RDP session, but works from the console | Platinum Notes scales its layout with the window size, and the click points are right only at the console's screen size | Expected. Test from the console with nobody connected (step 11) |
| Clicks that used to land now miss, in the console too | The console's resolution changed (a hypervisor display setting, or a monitor attached) | Run step 11 again at the new resolution, and compare the click probe's screenshot |
| The click probe's crosshairs sit on the buttons, but nothing happens | Integrity mismatch: Platinum Notes is elevated and the clicking process is not, or the reverse | The watcher task runs elevated; start Platinum Notes only through the pipeline or from an elevated window |
| **`processing never started` repeating, or `reason=stalled` with healthy albums quarantined `expected N output(s), found 0` — and the click probe is CLEAN** | **Platinum Notes will not enqueue a path it has already been given for the life of the process**, even one whose row reads `Finished`. Albums stage to deterministic paths, so a revived batch, a re-offered album or a re-downloaded release hands PN a path it already has, and ADD FOLDER adds nothing, silently. MEASURED 2026-09-23 across four real batches | **Check PN's own "Processed Songs" counter against the batch's track count first.** If it did not move, PN was never given anything and the clicks are not the problem. From 2.47.0 `Reset-PnApplicationQueue` restarts PN before each handover and this cannot happen; if it does, confirm `PnRestartEachBatch` is not set to `$false`. Otherwise close Platinum Notes and let the pipeline relaunch it |
| `Config key ... contains a double quote` | A path was pasted with Explorer's "Copy as path", which adds `"` around it | Remove the double quotes, keeping the config's own single quotes (step 6) |
| The console logs on by itself, but no watcher starts | The logon trigger's account name does not match auto-logon's `Domain\User` (a blank or `.` domain, or a renamed machine) | Re-run `Register-PnScheduledTask.ps1`; it prints both names and warns (steps 10b and 12) |
| Nothing logs on at boot, despite `AutoAdminLogon = 1` | A logon banner stops auto-logon | Clear `LegalNoticeCaption` and `LegalNoticeText` (step 10a) |
| The watcher dies after about three days, with nothing in the log | The task's `ExecutionTimeLimit` is the 3-day default | `<ExecutionTimeLimit>` must be `PT0S`; re-run `Register-PnScheduledTask.ps1` |
| The watcher is gone and the pipeline log is silent | A terminating error | `Root\logs\crash.log`. If that is empty too and `LastTaskResult` is non-zero, run `.\pn-pipeline.ps1 run` in a visible window to see the error |
| `pn-control.ps1 stop` never returns | The pipeline is disabled and draining, which never exits; or Process is mastering a large batch | `pn-control.ps1 status`. Use `stop -Now` if you cannot wait |
| The same artist is processed batch after batch and stays in `CompletedPath` | The SSH account cannot delete there | Fix the permission on the server (step 6) |
| A `cleanup` line saying directories `could not be removed` | The account can delete files but not directories in `CompletedPath` | Same permission fix. Harmless in the meantime |
| `assemble` logs `walked the source directory by directory` | No exec channel (an SFTP-only chroot), no `find` on `PATH`, or a non-GNU `find` | Allow a shell, or install GNU findutils. The verdict is cached for the life of the watcher, so restart it afterwards |
| Assemble reports idle against a source that clearly has albums | The inventory reply came back empty or could not be parsed, or `CompletedPath` is wrong or unmounted | `.\diagnose-gather.ps1` shows the raw reply next to the parsed result |
| `skipped N unreachable source(s): <name>` | That stack's host is down, unreachable, or failing authentication | Check the host and its SSH access; the batch builds from the remaining sources |
| `N album(s) cannot be staged on Windows and were skipped` | The names contain `: ? \| * < > "`, end in a dot or space, or are reserved device names | Rename them at the source. They are skipped, not lost |
| `ERROR quarantine ... reaches N characters` | A mastered path hits MAX_PATH | Shorten `PnInputDir`/`PnOutputDir` (step 5). The album is deleted when the batch retires, so download it again under a shorter name |
| `Disk headroom refuses even one unit` | The staging volumes cannot hold the smallest unit plus its output plus `DiskMarginGB` | Free space, or lower `DiskMarginGB` if it is oversized, or set `OutputSizeRatio` to your real blend (step 5) |
| `nothing to assemble that another pipeline has not claimed: '<name>' holds N album(s) on '<stack>'` | Another box has claimed everything left on the stacks. Not a fault: it is working through them | Nothing, unless that box claimed far more than one batch -- then see the next row. The line is logged on every check and counts down as that box's Pull commits albums. It counts albums still to be PULLED: when that box's Pull ends it reaches zero and this box says plain `nothing to assemble`, even though that box is still processing and shipping its batch. `pn-control.ps1 status` and `watch` show the same figures and when they were checked |
| A batch far past a `BatchTargetTracks`/`BatchMaxGB` you just changed, or one box claims every album and another finds nothing | The batch was assembled before the edit reached the watcher: edits apply at the next tick or phase boundary, and a batch already assembled keeps its albums. A watcher older than 2.39.0 reads the config only at start | Its `enumerating ... - target N track(s) / NGB` line shows what it is using, and `config reloaded:` when an edit landed. `.\diagnose-selection.ps1` shows the batch by stack and unit, and each pipeline's claims |
| RDP connections keep ending with "another user connected to the remote computer", and nobody else has access | The reconnect task moved the session back to the console while your RDP connection was taking it over (before 2.42.0) | Deploy 2.42.2 or later and re-run `.\Register-PnReconnectTask.ps1` (step 10d). `<Root>\logs\reconnect-console.log` then shows `reconnected during the wait; left alone` for each connection it used to end, and `moved session N to the console` about 20s after each real disconnect |
| `config.psd1 was edited but does not load: ...` | The file has a syntax error or a missing key | Fix the file. The watcher keeps running on its previous settings and checks again at every tick and phase boundary |
| `config.psd1 changed settings that only take effect when the watcher restarts: ...` | A connection, stack, path, `Root`, `PipelineName` or `SeekrUrl` changed | `.\pn-control.ps1 stop`, then `start`. Until then the watcher uses the values it started with |
| Batches consistently stop well short of `BatchTargetTracks` and `BatchMaxGB` | The disk trim; look for the `disk headroom trimmed this batch` WARN. **Check Platinum Notes' own temp directory first** — it leaks uncompressed intermediates onto the same volume the headroom guard measures (338 files, 15–25GB measured over five months), which shrinks every future batch and is not proportional to anything `OutputSizeRatio` can model | Housekeep sweeps them from 2.45.0; look for `swept N abandoned Platinum Notes temp file(s)`. Otherwise `.\diagnose-assemble-ceiling.ps1`, free space, split the staging directories across volumes, or set `OutputSizeRatio` |
| `ERROR quarantine ... Platinum Notes reported: ... cannot decode this file` | PN's own error log names a track it cannot decode. A property of the file, identical every run | Nothing to do: it is quarantined **permanently** and deleted when the batch retires, instead of costing a second full mastering pass. Re-download the album, or convert the offending track first |
| `WARN quarantine ... failed for the same reason twice, so retrying cannot help` | Two quarantines with a byte-identical reason | Deliberate, and the general form of the MAX_PATH rule. The album keeps the one retry it has already had and is not offered a second. If the cause really is transient, the reason text would have differed |
| Systemic stop: `Platinum Notes logged a licensing failure and mastered nothing` | PN refused to process. Either its activation data could not be decrypted — it is DPAPI-protected and **per-user, so a password change on the pipeline account invalidates it** — or Mixed In Key's licence endpoint was unreachable | Open PN as the pipeline account and re-activate it if needed, then `pn-control.ps1 start`. The batch is **held, not abandoned**, and resumes where it stopped. Without this check the whole batch would have quarantined album by album, spending a retry on each |
| Systemic stop: `no outputs found under ...` | PN's output folder or mirroring setting changed | Fix PN's settings (step 4), then `pn-control.ps1 start` |
| Systemic stop: `could not empty ...: N file(s) left, first '...'` | A file in a staging tree is locked. Since 2.50.1 Housekeep first stops a running Platinum Notes (the usual holder: PN stuck on a track after `reason=stalled`) and retries, so seeing this means something **else** holds the named file | Find what holds that file (antivirus, an Explorer window, a second PN), release it, then `pn-control.ps1 start` |
| Orphaned output quarantined at Stage | An earlier batch died before Housekeep | The current batch is unaffected. `failed\orphaned-output-*` is deleted when this batch retires, so inspect it now if you want it |

For quarantine verdicts, condemned-album lines, destination collisions and Platinum Notes
recovery messages, see the Troubleshooting table in `README.md`.

## Appendix: a second (or Nth) pipeline box

Scripts and the README cite this runbook's step numbers, so this is an appendix, not new steps.

1. Deploy the new box with steps 1–12 exactly as for the first, with ONE difference in step 6
   (config): set `PipelineName` to a value no other box uses. Two boxes sharing a name refuse
   to claim anything and alert "pipeline name collision" — that is the guard working. Give the box
   a unique computer name too: its claim identity is derived from the hostname, which is also why
   deleting `StateDir` or redeploying never locks a box out of its own claims.
2. Before the new box's first batch, from either box, run
   `powershell.exe -NoProfile -File .\verify-claims.ps1 -ConfigPath .\config.psd1 -Source <stack> -ScratchRoot <that stack's CompletedPath>-claimtest`
   for each stack (e.g. `-ScratchRoot /mnt/data/soularr_downloads/completed-claimtest`). Every check
   must pass. The scratch root must be a SIBLING of the live completed path: on the same filesystem,
   never inside it. The script refuses either mistake before measuring anything.
3. Confirm the destination guard (Part B, 2.31.0) is deployed on both boxes and VERIFIED on the
   destination before both ship at once. From either box, once:
   `powershell.exe -NoProfile -File .\verify-ship-rename.ps1 -ConfigPath .\config.psd1 -ScratchRoot <MusicDownloadPath>-renametest -BeetsConfig <path to the importer's config.yaml>`
   - Every rename check must pass (Q2: `mv -T` refuses a non-empty directory). The scratch root
     must be a sibling of `MusicDownloadPath` (e.g. `/mnt/data/music_download-renametest`): same
     filesystem, never inside the live inbox. The script refuses either mistake.
   - Read its Q1 output yourself: the importer must ignore dot-directories, or it could import a
     half-uploaded `.pn-ship+…` folder. beets' default `ignore` includes `.*`, but a config that
     sets `ignore:` REPLACES the default, so `.*` must be in that list. If the script says it cannot
     read the config (for example beets runs in a container and the path is inside it), check the
     file by hand. Do not run two boxes until Q1 is answered.
4. Start the new box with step 13. Watch the first Assemble on each box: a
   `claimed W of N album(s)` line per stack, and no `NOT gathered from` ERROR.
5. In the first week, grep both logs for `were released while this pipeline was idle` and
   `another pipeline claimed`. Either appearing often is a tuning signal
   (`ClaimReleaseMinutes`, poll offsets), not a correctness problem.
6. Retiring a box: stop it with `stop`, let its active batch finish, then remove it. Its claim
   directory and owner marker expire on their own once idle for `7 × ClaimReleaseMinutes`.
   `release-claims -Pipeline <name> -Force` returns any albums it still holds at once, but does
   NOT remove the directory: its `.committed` tombstones are what stop a box that is still alive
   discarding its only copy, so they expire on the same clock as everything else.
