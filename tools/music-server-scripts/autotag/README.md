# autotag: the music server's import pipeline

`autotag.sh` takes the albums the Platinum Notes (PN) pipeline uploads to the music
server and gets them into the library:

1. moves them from the upload directory into the beets inbox;
2. strips PN's own tag frame from them;
3. genre-tags them (whatlastgenre);
4. imports them into beets;
5. fetches lyrics for the tracks the import added;
6. has Seekr scan the artist folders the import wrote into;
7. has Navidrome rescan - only with `-s` (or `AUTOTAG_NAVIDROME_SCAN=1`); skipped by default.

A systemd timer checks every 15 minutes whether enough is waiting to be worth a run.
Everything here runs on the music server, as root, out of
`/home/debian/import_tracks/scripts/`.

## Contents

| File | What it is |
|---|---|
| `autotag.sh` | The pipeline. One run = steps 1-7 above. |
| `autotag-gate.sh` | Decides, on each timer tick, whether to start a run (the unit's `ExecCondition=`). |
| `autotag-ctl.sh` | `stop` / `start` / `status` for the timer's runs. |
| `lyrics-gate.py` | `autotag.sh`'s helper for the lyrics step: builds the beets query for the owed items, and decides whether a lyrics run passed. |
| `scrub-pn-tag.py` | Strips the `GEOB:PlatinumNotes` frame from every MP3 in the inbox (step 2). |
| `systemd/autotag.service` | Oneshot unit: runs the gate, then `autotag.sh`. |
| `systemd/autotag.timer` | Starts the service every 15 minutes. |
| `systemd/autotag.default` | Settings, installed as `/etc/default/autotag`. All three scripts read it. |
| `test-drive/` | A container harness that drives the real scripts with stub `beet`/`docker`/`rclone`/`curl`; `scope-run.sh` drives the memory cap under real systemd ([Testing](#testing)). |

The unit tests for `lyrics-gate.py` are in `tests/test_autotag_lyrics_gate.py`. The
beets plugins the import uses (`discard_weak`, `beettiming`, `indexedpaths`, the
lyrics fork and others) and the beets config are documented in
`tools/beets-plugs/README.md`. `tag-census.py` and `strip-census-tags.py` in the
parent directory are separate, manual tools, not part of a run. So is
`../genius-backfill/`: the lrcmux + Genius pass over the tracks the import's
LRCLIB mirror missed, run once over the library and then periodically for new
imports. Its `merge` and `write` take this pipeline's lock.

## What a run does

In order. Every step's duration and the track/album/byte counts are printed in a
summary at the end, on every exit path (including errors).

1. **Preflight.** First the script re-execs itself in a systemd scope that caps
   the run's memory, page cache included, at 8G
   ([The memory cap](#the-memory-cap)). Must run as root (for `runuser` and `docker`). Checks the
   executables, the inbox and the tools it needs (`docker`, `flock`, `numfmt`,
   `timeout`, `setpriv`, `rclone`). Takes the lock (`/run/lock/autotag.lock`): one run at a
   time, so a second start dies with "another run is already in progress". Stamps
   `/var/lib/autotag/last-run`: its mtime is when this run started. Then
   `beet importcheck --repair`: an album a killed import left half-done is put
   right before beets resumes over it; what it cannot repair stops the run and
   blocks imports ([Stopping a run, and half-imported albums](#stopping-a-run-and-half-imported-albums)).
2. **Owed lyrics first.** If an earlier run's lyrics step failed, or a run died
   between its import and its lyrics step, those lyrics are owed. They are fetched
   now, before anything new is imported. If that fails again, the run stops here
   and **nothing new is imported** ([The lyrics step](#the-lyrics-step)).
3. **Move uploads in.** `rclone move` from the upload directory
   (`/mnt/upload/pnpipeline/uploads/`) into the inbox (`/mnt/data/uploaded_music`).
   rclone deletes each source file only after verifying its copy. Left behind for
   the next run:
   - `.pn-ship+...` folders: albums the PN ship is still uploading. It uploads into
     that hidden temp and renames it into place once verified.
   - Any `Artist/Album` folder that holds a WinSCP `.filepart`, or a file whose
     ctime is less than `AUTOTAG_SETTLE_MIN` minutes old (default 10). This guards
     against a ship that could not use its temp and writes straight into the
     final folder. ctime, not mtime: WinSCP keeps the source mtime. A multi-disc
     album waits whole.

   An rclone failure only warns; the run carries on with what is in the inbox.
   The bytes left in the upload directory are written into the last-run stamp, so
   the gate does not count them again.
4. **Nothing to do?** With no audio in the inbox, the run only retries the scans
   an earlier run did not get to (Seekr's queued folders, and Navidrome if it owes
   a scan), then exits 0.
5. **chown** the inbox to the music user (`debian`).
6. **Scrub** with `scrub-pn-tag.py` (4 workers by default, `-w N`, 2h ceiling). A
   failure stops the run with the files left in the inbox
   (`ABORT_ON_SCRUB_FAILURE=1`).
7. **Genre-tag** with whatlastgenre, at most 5 genres per album, 12h ceiling. A
   failure stops the run with the files left in the inbox (`ABORT_ON_TAG_FAILURE=1`).
8. **Import** with `beet import --quiet --log skipped.log` over the inbox, 36h
   ceiling. Just before it, the run records the highest beets item id and the time
   (the *window*, used by steps 10 and 11). A beets failure is reported, but the
   run carries on so that what was imported still gets its lyrics and scans; the
   run then exits 1.
9. **Count.** Imported = what left the inbox, minus what `discard_weak` moved out
   (read from its log and its `dest`, both taken from the beets config). Its
   verdicts are listed per run. Empty folders are pruned from the inbox. If
   anything was imported, Navidrome now owes a scan
   (`/var/lib/autotag/navidrome-pending`), recorded before the lyrics step can
   stop the run.
10. **Queue the Seekr scan.** The top-level artist folders of every item the import
    added are read back from the beets library (by item id, plus `added`), and
    appended to `/var/lib/autotag/seekr-pending-dirs`.
11. **Lyrics** for the items the import added. A failure stops the run here: Seekr
    and Navidrome are not refreshed, and later runs import nothing new until the
    lyrics are fetched ([The lyrics step](#the-lyrics-step)).
12. **Seekr scan** of the queued folders only ([Seekr's scan](#seekrs-scan)).
13. **Navidrome scan**, only with `-s` (or `AUTOTAG_NAVIDROME_SCAN=1`), and only
    when Navidrome owes one: this run or an earlier one imported something, or
    step 2 fetched lyrics, and no scan has succeeded since. Without `-s` the scan is
    skipped and the debt stays. The debt is cleared only by a scan that succeeds; a
    run without `-s`, a run that stops earlier, or a Navidrome that is down, leaves
    it for the next run with `-s`.
14. **Prune logs** older than 30 days (`run-*.log`, `lyrics-*.tsv`).

Every long step runs under `timeout -k 30`: SIGTERM at its ceiling, SIGKILL 30
seconds later. The ceilings are a backstop for a stuck step, not a schedule. stdin
is `/dev/null`, so a hidden prompt fails at once instead of waiting out the ceiling.

### Options

    sudo ./autotag.sh [-n] [-q] [-s] [-w N] [-h]

| Option | Effect |
|---|---|
| `-n` | Dry run: rclone `--dry-run`, scrub and whatlastgenre dry runs, `beet import --pretend`; no state files are written; the lyrics step and the container scans only say what they would do. |
| `-q` | Quiet: warnings, errors and the end summary only. |
| `-s` | Scan Navidrome at the end of the run, if it owes a scan. Without it (the default) the scan is skipped and stays owed. `AUTOTAG_NAVIDROME_SCAN=1` in `/etc/default/autotag` does the same for every run, the timer's included. |
| `-w N` | Scrubber worker count for this run. |

## The lyrics step

### Why lyrics run after the import

The import used to fetch lyrics itself, inside beets' import pipeline. That stage
handles one album at a time and fetches its tracks one after another, which held
imports to about 107 albums an hour (measured 2026-10-01; without lyrics, about
800). `beet lyrics -t 16` fetches 16 tracks at a time and writes tags on 4 threads.
So the import now fetches no lyrics (`lyrics.auto: no` in the beets config), and
`autotag.sh` runs `beet lyrics` afterwards for the tracks the import added.

It runs before the Seekr and Navidrome scans, so they read each file once, with
its lyrics already in the tags.

### Which items it fetches for

Tracked by beets item id, in two files:

- **`/var/lib/autotag/lyrics-window`**: `<highest item id> <unix time>`, written
  just before the import starts.
- **`/var/lib/autotag/lyrics-pending-ids`**: one item id per line.

After the import, every item with a higher id, or added at or after that time,
goes onto the pending list, and the window file is removed. The `added` half
catches a replaced duplicate that reused a freed id: beets' `items` table has no
AUTOINCREMENT.

The lyrics step then runs:

    beet lyrics -f -w -t 16 --skip-file <skip file> --log-file <run log> id:a..b , id:c ...

`-f` (since 2026-11-23): lyrics that came in the uploaded files are not trusted.
The mirror's answer replaces them (synced first, `lyrics.synced` +
`replace_synced`), and a miss blanks them (`lyrics.fallback: ''`) for the
lrcmux/Genius backfill. The skip file still drops the ids it lists.

`lyrics-gate.py query` packs consecutive ids into `id:a..b` ranges, joined by `,`
(beets' OR). beets turns those ORs into one SQL expression, and SQLite refuses one
nested deeper than 1000, so a list of more than 500 ranges is split across several
`beet lyrics` calls (500 ranges each, one log, the 6h ceiling applying to each
call). The pending list is emptied **only when the step passes**.

What this guarantees:
- A run killed during the import leaves the window. The next run turns it into
  ids before doing anything else, and queues the artist folders those items went
  into for Seekr (the killed run never got that far).
- A run whose lyrics step fails leaves the ids on the list.
- If beets cannot be read before the import, the run stops without importing
  ("the new items' lyrics could not be tracked"). If it cannot be read after the
  import, the window stays for the next run.
- A stale id is harmless: a deleted item matches nothing, and a reused id belongs
  to a new item that needs lyrics anyway.

### When the step fails

`beet lyrics` exits 0 even when every track ends `failed`, so its exit code alone
cannot say whether the step worked. The step fails when any of these happen:

| Condition | Default | Setting in `autotag.sh` |
|---|---|---|
| `beet lyrics` exits non-zero, or hits its ceiling | 6h | `LYRICS_TIMEOUT` |
| more than this share of the tracks it logged ended `failed` | 20% | `LYRICS_MAX_FAILED_PCT` |
| ... judged once it logged at least this many | 10 | `LYRICS_MIN_ITEMS` |
| under that many tracks: every one failed, and one source failed on each of them | | |
| one source failed this many tracks in a row (the sign of a source that is down) | 5 | `LYRICS_MAX_SOURCE_STREAK` |
| the run's log cannot be read | | |

`lyrics-gate.py check` judges the per-track log the run wrote (`--log-file`):

- Every logged track counts towards the failed share, `present` ones (lyrics
  already stored) included. On a retry, the tracks an earlier attempt already
  found are `present`; judging the retry on its remaining, hardest tracks alone
  would let a few that can never pass block imports for good.
- A small run is not judged on its share (one broken track in a 3-track import is
  not a source being down), but it fails when every track failed on the same
  source.
- A `failed` row lists each problem as `<source>: <why>`: an error, a timeout,
  the source cooling down after repeated errors, or the source pausing itself.
  That is how a failure is put down to a source.
- A source's run of failures is broken only by that source answering in this run:
  a row it found lyrics for, or a `not_found` row (every source answered, none had
  lyrics). A `present` row names the source of lyrics stored earlier, so it does
  not count.
  Tracks it was never asked about leave the count as it was. (With more than one
  source configured, a source asked only after another found nothing keeps its
  count through the tracks the earlier one found. The music server's config has
  one source, the mirror, since 2026-10-09.)
- `error: ...` (the track itself broke) and `out of time ... before <source>`
  (never asked) are put down to no source.

The gate's report is printed in the run log, for example:

    lyrics: 5 failed, 5 found
    lyrics: lrclib failed on 5 item(s), at most 5 in a row
    lyrics: FAILED: lrclib failed on 5 item(s) in a row (limit 5) - it looks down

In a run that **passes**, the few tracks that ended `failed` drop off the pending
list and stay without lyrics; they are in that run's log. Keeping them would retry
permanently broken tracks on every run, and in time push the failed share over the
limit. A later, wider `beet lyrics` pass is the place to retry them.

### What a failure blocks, and how it clears

When the step fails:
- the run stops before the Seekr and Navidrome scans and exits 1. The Seekr folders
  stay queued in `seekr-pending-dirs`, so nothing is lost;
- the owed ids stay in `lyrics-pending-ids`;
- **every later run fetches the owed lyrics first, and imports nothing new until
  they pass.** New uploads wait in the upload directory and the inbox.

It clears itself. While lyrics are owed, the gate starts a run once no run has
started for `AUTOTAG_LYRICS_RETRY_MIN` minutes (default 60), whatever is waiting,
and starts none in between, however much upload piles up.
A run whose catch-up passes goes on to a normal import of whatever is waiting.
Navidrome owes a scan from the moment the catch-up starts, and gets it at the end
of the first run with `-s` that gets that far.

To see the state:

    $D/autotag-ctl.sh status       # lyrics:    OWED (N item(s)) - imports blocked ...

To act on it:
- **Retry now:** `sudo $D/autotag.sh`.
- **Give up on the owed tracks** (to unblock imports while a source stays broken):
  `sudo rm /var/lib/autotag/lyrics-pending-ids /var/lib/autotag/lyrics-window`.
  The tracks keep empty lyrics; a later `beet lyrics` pass can fetch them.
- **Find out why:** the run log and its `lyrics-<run>-<label>.tsv` (the `detail`
  column).

### The skip file

The import's lyrics step has its own skip file,
`/home/debian/beets/skips-lyrics-import.txt` (`LYRICS_SKIP_FILE`). A track every
source answered "no lyrics" for goes there, so later lyrics steps skip it. It is
kept apart from the configured `lyrics.skip_file` on purpose: a later pass with
other sources (lrcmux, Genius) that uses the configured one still tries those
tracks. `failed` tracks never go into a skip file.

### The lrclib mirror is started for the step

beets asks only the local lrclib mirror (`tools/lrclib-server`); lrcmux and Genius
are left to the separate backfill (`../genius-backfill/`), which also covers new
imports with periodic `partition --since` runs. The mirror stays
stopped between runs, so its 243 GB database is not read while nobody needs it. The
step starts the `lrclib` container, waits until its search answers 200 (a few
seconds; at most `AUTOTAG_LRCLIB_READY_SEC`, 300), runs `beet lyrics`, and stops it
again (`docker stop -t 30`). With lyrics owed, a run starts it twice: once for the
catch-up, once after the import.

- **Already running** (a bulk run, a manual `docker start lrclib`): the step uses it
  and leaves it running.
- **It won't start or answer:** the step fails like any other lyrics failure. The
  ids stay owed and imports are blocked ([What a failure blocks](#what-a-failure-blocks-and-how-it-clears)).
- **The marker** `/var/lib/autotag/lrclib-started` exists while a container that
  autotag started may still be running. A run that is killed during the step leaves
  it behind, and the next run stops the container before it does anything else.
  A container you started by hand while the marker exists gets stopped too.
- `LRCLIB_CONTAINER=""` in `autotag.sh` turns this off (for a beets config without
  the mirror).

### Turning it off

`LYRICS_STEP=0` in `autotag.sh` turns off the step, the tracking and the blocking.
Set `lyrics.auto: yes` in the beets config at the same time, or imported tracks get
no lyrics at all.

## Seekr's scan

After the import, `autotag.sh` reads back from the beets library which top-level
artist folders the new items went into: by item id plus `added`, never by
rebuilding names from `$albumartist`, because beets sanitises those. It then has
Seekr scan **only those folders**:

    docker exec -i collection-agent seekr-agent scan --incremental --workers 8 --dirs-from -

That takes seconds, where a full walk of all ~35k artist folders took about 30
minutes. It is still a real scan: matching, file list, genres, track index,
signatures, and adding artists Seekr does not have yet.

The folders wait in `/var/lib/autotag/seekr-pending-dirs` until a scan succeeds:
- A failed scan keeps all of them for the next run, empty inbox or not. Examples:
  another scan already running (409), Seekr down, the collection-agent container
  stopped.
- A folder the scan could not read stays in the file.
- A folder that is gone from the library is dropped with a warning. If the library
  directory is empty (not mounted), nothing is dropped.
- A queue of more than 10,000 folders (Seekr's limit for one targeted scan) gets
  one full `--incremental` walk instead.

If beets cannot be read after the import, the run falls back to a full
`--incremental` walk. (With the lyrics step on, a beets that cannot be read before
the import stops the run instead.)

**A targeted scan cannot see edits made outside `autotag.sh`.** That covers genre
retags, `beet modify`/`move`/`mbsync`, PN rewrites and deleted albums. After those,
run a full scan by hand:

    sudo docker exec collection-agent seekr-agent scan --incremental --workers 8

## The timer and the gate

`systemd/autotag.timer` starts `autotag.service` every 15 minutes. The service
first runs `autotag-gate.sh` (its `ExecCondition=`), which decides whether the tick
becomes a run. In order:

1. **skip** while stopped by `autotag-ctl.sh stop`;
2. **skip** while a run (timer or by hand) holds the lock;
3. while lyrics are owed: **run** once no run has started for
   `AUTOTAG_LYRICS_RETRY_MIN` minutes, **skip** until then (the rules below
   would only start runs that retry the lyrics on every tick);
4. **skip** when the upload directory is empty;
5. **run** once `AUTOTAG_THRESHOLD_GB` GiB (default 50) is waiting, not counting
   what the last run left there (folders still being uploaded, files rclone could
   not move, such as on a full disk or a permission error), which would otherwise
   start a run on every tick;
6. **run** once a file has waited `AUTOTAG_MAX_WAIT_H` hours (default 24, `0` = off)
   *and* no run has started for as long, so a file rclone can never move does not
   start a run on every tick;
7. **skip** otherwise.

A skip exits 1 and is not a failure. A malformed setting exits 255 and marks the
unit failed. Every decision is logged as one `autotag-gate: ...` line with its
numbers.

Runs never overlap: ticks during a run queue a single extra start, which runs the
gate as soon as that run ends. Only the upload directory is measured, not the
inbox: albums beets skipped stay in the inbox for good (unless `discard_weak` moves
them out) and would otherwise start runs over and over. `.pn-ship+...` folders are
excluded from both the measurement and the move.

## Stopping a run, and half-imported albums

beets adds an album to its library before it moves and tags the album's files, and
with lookups fast, several albums sit between those two points at any moment. A
`beet import` killed there leaves an album whose library rows point at files still
in the inbox; the next run resumes past it, and on a 2026-10-09 drive re-imported
the leftover tracks as a new album that `discard_weak` then discarded, splitting
the album. Two things stop that (`importguard`, `tools/beets-plugs/importguard.py`):

**A stop drains the import.** `systemctl stop autotag` (or reaching
`IMPORT_TIMEOUT`) SIGTERMs beets, which then stops taking new albums, leaves the
ones it has not added to the library in the inbox, finishes every album it did add
(art, moves, tags) and exits 130. `autotag.sh` logs that, writes its summary and
exits 143; the albums left behind are imported by the next run. Details that make
this hold, each found on a `debian:12` drive:
- the import runs as `timeout -k 15m 36h setpriv ... beet`, not under `runuser`:
  on SIGTERM `runuser` SIGKILLs its child 2 seconds later ("Session terminated,
  killing shell... killed");
- systemd and `timeout` each deliver a SIGTERM; importguard treats signals within
  5 seconds of the first as one request. A deliberate second stop, later, aborts
  at once as beets' own Ctrl-C would (exit 143);
- the import runs in the background and the script waits for it, so a stop sent
  to the script alone (Ctrl-C on a manual `sudo autotag.sh`, `kill <pid>`) is
  passed on to the import instead of waiting out its 36h;
- the script's `tee` ignores the stop, so the log and the summary survive it;
- `TimeoutStopSec=20min` in the unit, longer than `IMPORT_STOP_GRACE` (15m).

**What cannot drain is repaired before the next import.** SIGKILL, the OOM killer
or a power cut stop beets mid-album. Every run starts with `beet importcheck
--repair --inbox $INBOX` (and runs it again after an import that did not finish,
unless a stop is pending: the next run starts with it anyway): albums with items
still in the inbox are put in place, their tags written and art fetched and
embedded; with the window a killed import left, the files and art of every item it
added are checked too. Only the inbox counts: an item kept outside the library on
purpose is left alone. The repair records one file at a time with the stop held
off, and recognises a file already moved whose row was not updated, so a repair
that is itself killed is finished by the next one. It runs through `setpriv`, like
the import. An album whose file is gone cannot be repaired: the run stops and
imports stay blocked until it is fixed by hand (see [When something goes
wrong](#when-something-goes-wrong)).

## Settings

### `/etc/default/autotag`

Read by the service on every start, and sourced by all three scripts, so an edit
applies from the next tick without a daemon-reload. Keep it plain `KEY=value`.

| Setting | Default | Used by | Meaning |
|---|---|---|---|
| `AUTOTAG_THRESHOLD_GB` | 50 | gate | GiB waiting (beyond what the last run left) that starts a run |
| `AUTOTAG_MAX_WAIT_H` | 24 | gate | run once a file has waited this long and no run has started for as long; 0 = off |
| `AUTOTAG_LYRICS_RETRY_MIN` | 60 | gate | while lyrics are owed, retry once no run has started for this many minutes |
| `AUTOTAG_UPLOAD_DIR` | `/mnt/upload/pnpipeline/uploads` | gate, autotag.sh | where PN uploads land |
| `AUTOTAG_SETTLE_MIN` | 10 | autotag.sh | leave a folder with a file newer than this (ctime) for the next run |
| `AUTOTAG_SCRUB_WORKERS` | 4 | autotag.sh | scrubber workers (`-w` overrides) |
| `AUTOTAG_MEMORY_HIGH` | 8G | autotag.sh | memory cap for the run, page cache included; `""` = none ([The memory cap](#the-memory-cap)) |
| `AUTOTAG_LOCK_FILE` | `/run/lock/autotag.lock` | all | the one-run-at-a-time lock |
| `AUTOTAG_STAMP_FILE` | `/var/lib/autotag/last-run` | all | mtime = last run's start; content = bytes it left |
| `AUTOTAG_HOLD_FILE` | `/var/lib/autotag/hold` | all | exists while stopped |
| `AUTOTAG_SEEKR_PENDING_FILE` | `/var/lib/autotag/seekr-pending-dirs` | autotag.sh | artist folders Seekr still has to scan |
| `AUTOTAG_LYRICS_WINDOW_FILE` | `/var/lib/autotag/lyrics-window` | all | import window not yet turned into ids |
| `AUTOTAG_LYRICS_PENDING_FILE` | `/var/lib/autotag/lyrics-pending-ids` | all | item ids whose lyrics are owed |
| `AUTOTAG_NAVIDROME_PENDING_FILE` | `/var/lib/autotag/navidrome-pending` | autotag.sh, ctl | exists while Navidrome owes a scan |
| `AUTOTAG_NAVIDROME_SCAN` | 0 | autotag.sh | 1 = scan Navidrome at the end of every run, like `-s`; 0 = skip it |
| `AUTOTAG_LRCLIB_STARTED_FILE` | `/var/lib/autotag/lrclib-started` | autotag.sh | exists while an lrclib that autotag started may be running |
| `AUTOTAG_LRCLIB_READY_SEC` | 300 | autotag.sh | how long the lyrics step waits for lrclib's search to answer 200 |

### The memory cap

A run reads and rewrites every file it imports once. Left alone, those pages fill
the page cache (14 GB of the box's 16 GB after a run) and push out the files
Navidrome keeps reusing, so Navidrome reads everything back from the HDDs for a
long while after the run ends. `free` still shows the memory as "available", and
dropping caches afterwards would only throw away whatever Navidrome had already
reloaded.

So `autotag.sh` re-execs itself, first thing, in a transient systemd scope
(`autotag-run-<pid>.scope`) with `MemoryHigh=$AUTOTAG_MEMORY_HIGH`. On cgroup v2
the page cache counts against the cgroup that read it, so past the cap the kernel
reclaims the run's own pages and leaves everyone else's alone. Everything the
script starts (setpriv, runuser, beets, whatlastgenre, the scrubber) stays in the
scope. Containers it starts or execs into (lrclib, the Seekr and Navidrome scans)
run in their own cgroups and are not capped. No autotag unit is involved; the scope
only needs the box to be booted with systemd. Without systemd, or with a size
systemd refuses, the run warns and goes on without the cap. `exec` keeps the PID,
so Ctrl-C and `kill <pid>` reach the run as before.

The run summary ends with one line on the scope:

    Memory: peak 8.00GiB, cap 8.00GiB, stalled on memory 3s (autotag-run-12345.scope)

A peak at the cap is normal: that is cache being recycled. Dropping clean cache
costs almost nothing. **The stall figure is the one to watch** (PSI, time the
run's processes waited for memory). If it climbs to minutes, beets' own memory
is pressing against the cap. Raise `AUTOTAG_MEMORY_HIGH` then.

### In `autotag.sh`

The `Configuration` block at the top of the script. These change rarely:

| Setting | Default | Meaning |
|---|---|---|
| `MUSIC_USER`, `MUSIC_HOME` | `debian`, `/home/debian` | who beets, whatlastgenre and rclone run as |
| `BEETS_DIR` | `$MUSIC_HOME/beets` | beets venv (`venv/bin/python`, `venv/bin/beet`) and whatlastgenre |
| `INBOX` | `/mnt/data/uploaded_music` | the beets inbox |
| `SCRUB_TIMEOUT`, `ABORT_ON_SCRUB_FAILURE` | 2h, 1 | scrub ceiling; stop the run if it fails |
| `GENRE_LIMIT` | 5 | genres per album |
| `WLG_TIMEOUT`, `ABORT_ON_TAG_FAILURE` | 12h, 1 | whatlastgenre ceiling; stop the run if it fails |
| `IMPORT_TIMEOUT` | 36h | beets import ceiling; reaching it drains the import like a stop |
| `IMPORT_STOP_GRACE` | 15m | after a stop, how long a draining import gets before SIGKILL; `autotag.service`'s `TimeoutStopSec` (20min) must be longer |
| `IMPORTCHECK`, `IMPORTCHECK_TIMEOUT` | 1, 2h | `beet importcheck --repair` before every run and after every import (unless a stop is pending); 0 = off |
| `AUTOTAG_ART_PASS` | 1 | after a finished import too, importcheck's art pass: the import's albums without a cover get every source again; 0 = only after an import that did not finish. If that pass itself fails or hits `IMPORTCHECK_TIMEOUT`, the run warns and carries on to lyrics and the Navidrome scan; a file that is gone (exit 2) still blocks imports |
| `AUTOTAG_ART_BACKFILL`, `AUTOTAG_ART_RETRY_DAYS` | 0, 7 | in that pass, also fetch art for up to N albums anywhere in the library without any (none recorded, newest first; then a recorded cover file that is gone, 5000 albums checked per run); one no source had art for waits `RETRY_DAYS`. 0 = off |
| `LYRICS_STEP` | 1 | 0 = no lyrics step ([Turning it off](#turning-it-off)) |
| `LYRICS_THREADS`, `LYRICS_TIMEOUT` | 16, 6h | `beet lyrics -t`, and its ceiling |
| `LYRICS_SKIP_FILE` | `$BEETS_DIR/skips-lyrics-import.txt` | the import pass's own skip file |
| `LYRICS_MAX_FAILED_PCT`, `LYRICS_MIN_ITEMS`, `LYRICS_MAX_SOURCE_STREAK` | 20, 10, 5 | when the lyrics step fails |
| `SEEKR_CONTAINER`, `NAVIDROME_CONTAINER` | `collection-agent`, `navidrome` | containers to scan |
| `LRCLIB_CONTAINER`, `LRCLIB_URL` | `lrclib`, `http://127.0.0.1:3300` | the lyrics mirror the lyrics step starts and stops; `""` = leave it alone ([The lrclib mirror](#the-lrclib-mirror-is-started-for-the-step)) |
| `KEEP_LOGS_DAYS` | 30 | prune run logs and lyrics logs after this |
| `FIX_OWNERSHIP`, `PRUNE_EMPTY_DIRS` | 1, 1 | chown the inbox; delete its empty folders after the import |

## Files a run leaves

| Where | What |
|---|---|
| `<script dir>/run-<YYYYmmdd-HHMMSS>.log` | the whole run's output |
| `<script dir>/skipped.log` | beets' skip log for the latest import (recreated per import) |
| `<script dir>/lyrics-<run>-import.tsv`, `-catchup.tsv` | one row per track from each lyrics step: status, source, item id, path, detail |
| `/var/lib/autotag/*` | the state files in the settings table |
| `$BEETS_DIR/skips-lyrics-import.txt` | item ids no source had lyrics for at import |

Logs go next to the script whatever directory it is started from.

## Installing

The scripts live in `/home/debian/import_tracks/scripts/` on the music server; the
unit's `WorkingDirectory=`, `ExecCondition=` and `ExecStart=` point there. From a
copy of this directory on the server:

    D=/home/debian/import_tracks/scripts
    sudo install -m 0755 autotag.sh autotag-gate.sh autotag-ctl.sh $D/
    sudo install -m 0644 lyrics-gate.py scrub-pn-tag.py $D/
    sudo install -m 0644 systemd/autotag.service systemd/autotag.timer /etc/systemd/system/
    sudo install -m 0644 systemd/autotag.default /etc/default/autotag   # first install only
    sudo systemctl daemon-reload
    sudo systemctl enable --now autotag.timer

`/etc/default/autotag` holds the operator's settings: on an update, merge new keys
into it rather than overwriting it. The two Python helpers are run through the beets
venv's python, so they need no execute bit.

**The lyrics step needs the beets config to match.** Deploy together:
- `lyrics-gate.py` next to `autotag.sh` (the run refuses to start without it);
- `lyrics.auto: no` in `/home/debian/.config/beets/config.yaml`. Without it the
  import fetches lyrics too, and does the slow work twice.

**Stopping safely needs the beets plugin and the unit together:** `importguard.py`
in `/home/debian/beets/plugins` and listed LAST in `plugins:`
(`tools/beets-plugs/README.md`, "Deploying importguard"), and the updated
`autotag.service` (`TimeoutStopSec=20min`; `daemon-reload`). Without importguard
the run refuses to import (`beet importcheck` fails); without the unit, systemd
SIGKILLs a draining import after 90s.

**Seekr deploy order:** Seekr first, then the collection-agent image, then
`autotag.sh`. An agent CLI older than `--dirs-from` makes every scan fail, and the
folders pile up in the pending file until the agent is updated. A Seekr older than
targeted scans would silently walk the whole collection; `seekr-agent` detects that,
cancels the walk and fails.

Copy files to the server from a git checkout, or make sure they have LF line
endings: the repo's `.gitattributes` forces LF for `*.sh`, the units and
`autotag.default`, but a file copied from a Windows working tree in another way
can still carry CRLF, which fails with `bad interpreter: /usr/bin/env bash^M`.

## Operating it

    D=/home/debian/import_tracks/scripts
    $D/autotag-ctl.sh status                     # stopped? running? lyrics or a Navidrome scan owed? last run, next check, last gate decision
    systemctl list-timers autotag.timer          # next check
    journalctl -u autotag -o cat | grep gate     # every gate decision, with the numbers
    journalctl -u autotag -f                     # follow a run
    sudo systemctl start --no-block autotag      # check now (still gated);
                                                 # without --no-block it waits out the run
    sudo $D/autotag.sh                           # run now, ungated
    sudo $D/autotag.sh -n                        # dry run
    sudo $D/autotag.sh -s                        # run now, and scan Navidrome at the end
    sudo systemctl stop autotag                  # stop the run in progress: an import first
                                                 # finishes the albums it added (up to 15 min)
    sudo systemctl disable --now autotag.timer   # back to manual only

A manual `autotag.sh` takes the same lock, so it and the timer cannot run together,
and it counts as the last run for every gate rule.

### Pausing it for manual review

Some albums beets will not import stay in the inbox for review. To review and clean
up without a timer run starting underneath you:

    sudo $D/autotag-ctl.sh stop <reason-optional>   # safe mid-run: the run finishes,
                                                    # then no new run starts
    sudo $D/autotag-ctl.sh start                    # resume, and check straight away

The reason is free text that `status` and the gate's log line show, e.g.
`stop reviewing skips`. Unlike `systemctl stop autotag`, `stop` never interrupts a
run in progress.

The stop is a file (`/var/lib/autotag/hold`), so it survives a reboot. Every tick
while stopped logs `stopped since ... - skip`, and a run that ends while stopped
says so on its last line. It only pauses the timer: a manual `autotag.sh` still
runs. `start` runs a gate check at once, so a backlog that built up in the meantime
starts importing then rather than at the next quarter hour. It is still gated.

### When something goes wrong

| Symptom | Where to look / what to do |
|---|---|
| Unit shows failed | `journalctl -u autotag`, or the newest `run-*.log`. An aborted run leaves its batch in the inbox; the next run that passes the gate picks it up. |
| `status` says lyrics OWED | [What a failure blocks, and how it clears](#what-a-failure-blocks-and-how-it-clears). |
| "another run is already in progress" | A run (timer or manual) holds the lock. `status` shows it. |
| Albums stay in the inbox | beets skipped them: `skipped.log`. `discard_weak`'s verdicts are in the run log. |
| Seekr does not show new albums | `/var/lib/autotag/seekr-pending-dirs` still lists them: the scan failed or was skipped (container down, a scan already running). The next run retries. |
| Navidrome does not show new albums | `status` shows `navidrome: scan owed`: runs skip the scan unless given `-s` (or `AUTOTAG_NAVIDROME_SCAN=1`), or a run stopped before its scan, or the scan failed. `sudo $D/autotag.sh -s` scans it (with nothing new to import it does only the owed scans); so does `sudo docker exec navidrome navidrome scan` (then remove `/var/lib/autotag/navidrome-pending`). |
| "beet importcheck found albums it could not repair - imports are BLOCKED" | A killed import left an album whose files are gone. `sudo -u debian /home/debian/beets/venv/bin/beet importcheck` lists it (`unmoved: ... with no file`, or `missing file: item ...`). Find the files (the inbox, `discarded/`) or `beet remove` the album, then run again. |
| "beet importcheck failed ... is importguard in the beets config's plugins?" | `importguard` is missing from `plugins:` (it must be last), or beets cannot start. |
| A run never starts | `autotag-ctl.sh status` (stopped?), then the last gate line: under the threshold and the max wait not reached is a normal skip. |

## Testing

Unit tests for `lyrics-gate.py`, from the repo root:

    .venv/Scripts/python.exe -m pytest -q tests/test_autotag_lyrics_gate.py

The container drive runs the real `autotag.sh`, `autotag-gate.sh` and
`autotag-ctl.sh` in a throwaway `python:3.14-slim` container. `beet`, `docker`,
`rclone` and `curl` are stubs, and `beets` is a fake module, so nothing outside the container
is touched. It needs Docker:

    bash tools/music-server-scripts/autotag/test-drive/run.sh

Scenarios: lyrics pass; a source down after the import (blocked, nothing scanned,
status shows what is owed); the next run still down (nothing new imported); a
`beet lyrics` crash; the gate's retry rule (no run inside it, even over the
threshold); recovery (catch-up, then the import); a run killed mid-import (the
window survives and the next run fetches its items and has Seekr scan their
folders); a dry run with lyrics owed; a crashing query helper (the owed ids stay);
a small import whose tracks all fail on one source (blocked); a catch-up that
passes followed by a failed scrub (Navidrome's scan stays owed, and the next run
does it); more than 500 id ranges (split across several `beet lyrics` calls, each
id asked); lrclib stopped (started, ready, lyrics, stopped, in that order); lrclib
already running (left running); lrclib never answering or not starting (blocked,
stopped again); a killed run's lrclib (stopped by the next run); a run refused by
the lock (leaves lrclib alone); `importcheck --repair` first in every run, the
import run as `debian` through `setpriv`; `importcheck` finding what it cannot
repair, or not running at all (blocked, nothing imported); an import that crashes
(`importcheck` right after, from that import's first id); a `systemctl stop`
mid-import (SIGTERM to every process at once: beets drains, the run logs it and
exits 143 with its summary, the window survives and the next run checks from it
and imports the rest); `importcheck` in a dry run (no `--repair`); a stop sent to
the script alone (passed on to the import, which drains); a stopped import that
ends badly (no `importcheck` while stopping: the next run starts with it).
It ends with `ALL PASS` or `SOME FAILED`.

The stub `beet` cannot show what real beets does when stopped. That is
`tools/beets-plugs/importguard-drive/run.sh`: real beets 2.14.1 in a `debian:12`
container, stopped through the real `runuser`/`setpriv`/`timeout` chains
(`tools/beets-plugs/README.md`, "Deploying importguard").

That container has no systemd, so every run there takes the memory cap's
fallback (uncapped, warned). The cap itself has its own drive, in a booted
Debian 12 container with systemd as PID 1 (`--privileged`):

    bash tools/music-server-scripts/autotag/test-drive/scope-run.sh

Scenarios: the run re-execs into `autotag-run-<pid>.scope`, and beets (through
`setpriv`), whatlastgenre (through `runuser`) and the scrubber all run in that one
scope, which is gone afterwards; the summary's `Memory:` line; `AUTOTAG_MEMORY_HIGH`
from `/etc/default/autotag`; a size systemd refuses (warned, run uncapped, exit 0);
`""` (no scope, no warning); the PID kept through the exec; a 512 MiB read under a
64M cap (about 64 MiB left cached) against the same read uncapped (all of it cached).

What it cannot cover: real beets and real lyrics sources, systemd itself (the
timer, `ExecCondition=`), and rclone. Those were last verified in a Debian bookworm
systemd container with real rclone (2026-09-24), and need a check on the server
after a deploy.
