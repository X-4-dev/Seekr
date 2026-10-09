# genius-backfill: Genius lyrics for the tracks other sources missed

The import fetches lyrics from LRCLIB and lrcmux (`autotag.sh` step 5). The tracks
neither of them has are left to Genius. Genius is slow to ask politely, at about
1 request per second per exit IP, so a full pass takes one to two weeks. This tool
runs that pass **without production's beets database during the run**:

1. **snapshot**: copy `library.db` to `genius-backfill/library-snapshot.db`.
2. **start**: a low-priority systemd unit runs `beet lyrics` with Genius as the only
   source, against the snapshot, writing no tags. It can be stopped and resumed.
3. **merge**: copy the lyrics it found into `library.db`. This can run at any
   time and as often as you like, mid-run too.
4. **write**: write the merged lyrics from `library.db` into the files' tags.

Production is touched only by steps 3 and 4. Both take the autotag lock, so they
never overlap an import, and no import starts while they hold it.

## Contents

| File | What it is |
|---|---|
| `genius-backfill.sh` | The commands: `snapshot`, `partition N`, `start [QUERY]`, `stop`, `status`, `export`, `merge [--snapshot FILE] [--apply]`, `write`. Run as root. |
| `backfill.py` | The database side: the snapshot and export (`VACUUM INTO`), the partition, the start preflight, the merge, and the still-owed check. |
| `overlay.yaml` | The run's beets config, layered over the normal one with `beet -c`. |
| `probe-genius-exit.py` | Checks whether Genius serves lyrics through a given exit (proxy) before you use it. |
| `test-drive/` | `run.sh`: a debian:12 container drive of every command, against real beets and silent MP3s. Two run "hosts", each with its own user, venv, paths and partition, run the backfill and send their exports back (51 checks). |

The unit tests are in `tests/test_genius_backfill.py`. They cover the snapshot, the
merge rules, the preflight and the write step's hand-off to the lyrics fork.

## Install (once)

1. **Deploy the lyrics fork first.** `tools/beets-plugs/lyrics.py` goes to
   `/home/debian/beets/plugins/lyrics.py`. Before this branch, a Genius-only run
   failed every track it reached while Genius had paused itself, and a
   Cloudflare streak pauses it for 10 minutes. Thousands of tracks would be
   marked `failed` per pause. The fork now waits the pause out. That changes
   nothing for runs that have another source answering, or for imports.
2. Copy this directory to `/home/debian/import_tracks/scripts/genius-backfill/`.
   The write step uses `../lyrics-gate.py` from autotag, which is already there.
   Set `LYRICS_GATE=` if it lives somewhere else.
3. `sudo genius-backfill.sh snapshot`. This takes about as long as copying
   `library.db` and needs that much free space in `/home/debian/beets`.
4. `sudo genius-backfill.sh start` the first time installs
   `genius-backfill/overlay.yaml` and stops. Choose the exit (below), then
   `start` again.

## Running on another server

The run needs no audio files and no other plugins, only the snapshot and the
lyrics fork. So it can run on any Linux host with systemd, for example one
whose IP Genius serves. `snapshot`, `merge` and `write` stay on the music
server. `start`, `stop`, `status` and `export` run on the other host.

**On the run host (once):**

0. **Requirements.** Linux with systemd, root (sudo), util-linux (`setpriv`,
   `flock`), `python3-venv`. Debian 12 is what was tested.
1. **User and settings.** Create a user, and put its settings in
   `/etc/default/genius-backfill`. Anything not set keeps the music server's value.

       GB_USER=lyrics                 # GB_GROUP defaults to the same name
       GB_HOME=/srv/lyrics            # GB_BEETS_DIR defaults to $GB_HOME/beets
       # GB_VENV=/srv/lyrics/beets/venv
2. **Venv.** Create it with the same versions as the music server. Compare with
   `pip freeze` there; at minimum `beets==2.14.1 lyricsgenius beautifulsoup4
   requests`, plus `langdetect` if the server has it (it sets `lyrics_language`).
3. **Fork.** Copy `tools/beets-plugs/lyrics.py` into the venv user's plugins
   directory, e.g. `$GB_BEETS_DIR/plugins/`.
4. **Beets config.** Copy the music server's config to
   `$GB_HOME/.config/beets/config.yaml` and **change its paths**: `pluginpath`
   (where you put the fork) and `lyrics.genius_api_keys_file` (copy the keys
   file too). `library`, `directory` and the other plugins don't matter: the
   overlay replaces them and the run touches no files.
5. Copy this directory anywhere, e.g. `/srv/lyrics/scripts/genius-backfill/`.

**Start:**

1. On the music server: `sudo genius-backfill.sh snapshot`.
2. Copy `genius-backfill/library-snapshot.db` (+ `.info`) to the run host's
   `$GB_BEETS_DIR/genius-backfill/`, owned by the run user. It is one file:
   the snapshot leaves no `-wal` behind.
3. On the run host: `sudo genius-backfill.sh start`. It installs the overlay
   pointed at that host's snapshot path, then stops so you can set the exit.
   For a single IP that passes the challenge, used directly: `proxy: ''`,
   `threads: 1`, `genius_min_interval: 1.0`. Then run `start` again.

The preflight (`backfill.py preflight`, run by every `start`) refuses to start
when:

- `lyricsgenius`, `beautifulsoup4` or `requests` is missing from the venv, or
  beets is older than 2.13. Without `lyricsgenius` the fork would log every
  track `failed` in minutes.
- `pluginpath` holds no `lyrics.py`, or an older one without the pause wait.
  beets would otherwise load its bundled lyrics plugin.
- the Genius key is missing: no `genius_api_keys_file` / `genius_api_key`, or the
  keys file does not exist.
- a `genius_proxy` would override the overlay's exit (see "Choosing the exit").
- the config points at the production library or a snapshot that does not
  exist, writes tags (`import.write`), turns on `lyrics.auto`, leaves `lyrics` out
  of `plugins`, or asks a source other than Genius.

Every reason is printed, and nothing starts.

**Bringing results back, as often as you like, mid-run too:**

    run host:      sudo genius-backfill.sh export      # prints the file it wrote
    (copy that file to the music server, somewhere user debian can read,
     e.g. /home/debian/beets/genius-backfill/, owned by debian)
    music server:  sudo genius-backfill.sh merge --snapshot /path/to/export-....db
                   sudo genius-backfill.sh merge --snapshot /path/to/export-....db --apply
                   sudo genius-backfill.sh write

An export is a consistent copy taken in one read transaction, so the run keeps
going. It is a single self-contained file. Each export holds everything found so
far, and merging an older one again is harmless (`already`/`owed`).

**Follow-up pass** for tracks imported since: take a new snapshot on the music
server after merging the last export. Then on the run host, `stop`, replace
`library-snapshot.db` with the new one, and `start`. Keep the run host's
`skips-genius.txt`: item ids are the same on both sides. (beets hands the
highest id out again when the newest track is deleted, so a re-imported track
can inherit a skipped id; delete the skip file to ask every track again.)

## Several run hosts

More hosts, each with its own IP that passes, finish the pass sooner. Each
host asks a different part of the library, set by an id range.

**Each host needs its own public IP.** Cloudflare's challenge and its 1015 ban
are per IP. Two hosts behind one NAT or VPN exit share one budget, and at full
pace they risk the 1-hour ban together. Probe each host from itself. The keys
file can be shared: the fork never spends the key quota.

1. On the music server, after `snapshot`:

       sudo genius-backfill.sh partition 3

   This prints one beets query per host, for example `1/3  id:0..412345  98000
   tracks`. The ranges hold about the same number of tracks *without lyrics*;
   ids are not spread evenly, so equal halves of `1..max_id` would not be
   balanced. Tracks already in a skip file in the work directory
   (`skips-genius.txt`, or `skips-genius-<anything>.txt` copied back from run
   hosts) are left out of the count. The first range starts at 0 and the last
   has no upper end, so together they cover every id, including ones beets
   hands out later.
2. Copy the same snapshot to every host and set each one up as in "Running on
   another server".
3. On host n: `sudo genius-backfill.sh start 'id:...'`, with that host's query.
   - **Quote the query.** It is saved in the work directory (`partition`), and
     every later `start`, including the 15-minute crash restart, reuses it. A
     plain `start` then resumes the same part. `start` refuses a different
     query; delete the `partition` file to change it.
   - `start` checks the query with `beet ls` before starting, so a typo stops
     there. That takes about a minute for a few hundred thousand tracks.
   - The run passes `--missing-only` with the query: it asks only the tracks
     in the range without lyrics, as a run with no query does. Without it,
     every track in the range that has lyrics would be logged `present` on
     every start.
4. Export from each host and merge each export on the music server, one after
   another (`merge --snapshot`, then `--apply`). Merges queue on the autotag
   lock. One `write` afterwards covers them all.

Overlapping or wrong ranges cost Genius requests, never data: a track found
twice merges once, and the second merge reports it `already` or `has_lyrics`.

**Changing the split later**, e.g. adding a host: stop the hosts and merge
their exports. Copy each host's `skips-genius.txt` to the music server's work
directory as `skips-genius-<host>.txt`. Take a new snapshot, run `partition`
again, and on each host replace the snapshot, delete `partition`, then `start`
with its new query. Then also give every host the combined skip file
(concatenate them): a host would otherwise ask again the tracks another host
already found nothing for. Skip files only hold item ids, so combining them is
safe.

## Choosing the exit

Set `lyrics.proxy` in the installed `overlay.yaml`, and leave its
`genius_proxy: ''`: the fork asks Genius through `genius_proxy` first, so one
in the server's config would override the overlay (the preflight refuses
that). Genius has three limits
(measured 2026-09-19, `docs/handoff-2026-09-16-genius-cloudflare-challenge.md`):

- a Cloudflare **challenge** on IPs it distrusts. The fork cannot pass one.
- a Cloudflare **1015 ban**: one hour, per IP, at about 20 requests/s.
- the API key quota. The fork never spends it (`get_full_info=False`).

The options:

| Exit | `proxy:` | Notes |
|---|---|---|
| The rotator | `http://100.64.10.14:3128` | About 3 of 13 exits pass the challenge. It also shares the exits with the imports' Discogs lanes. |
| A dedicated IP | `http://<host>:<port>` (e.g. tinyproxy on a VPS) | Steadiest, if the IP passes. One URL = one IP as far as Genius sees. |
| Two dedicated IPs | one proxy URL that spreads connections over both (e.g. HAProxy `balance leastconn` in front of two tinyproxies) | The fork keeps one connection per thread, so `threads: 2` puts one thread on each. |
| Direct | `''` | The run host's own IP. On the music server, a ban would also block Genius in your browser for an hour. |

Check a candidate first, from the host that will run the backfill, with its
beets venv's python:

    /home/debian/beets/venv/bin/python probe-genius-exit.py --proxy http://host:port --count 3

It sends the same two requests the fork sends per track (search, then lyrics
page) with the same User-Agent. It reports `ok`, `challenge` (useless exit) or
`banned`. Each check uses a new connection, at least 5 s apart, at most 10 checks.
It never bursts.

**Pace.** Each thread waits `genius_min_interval` seconds between its own requests.
So the whole run sends at most `threads / genius_min_interval` requests/s, and
one track costs about 2 requests. Keep it at about 1 request/s per exit IP that passes:

- rotator: `threads: 3`, `genius_min_interval: 1.0` (the shipped values)
- one dedicated IP: `threads: 1`, `genius_min_interval: 1.0`, about 40k tracks/day
- two dedicated IPs: `threads: 2`, `genius_min_interval: 1.0`

`start` prints the route and the resulting ceiling before it starts anything.

**How long.** `library-snapshot.db.info` gives `without_lyrics`, the tracks the
run will consider. Subtract the ones the run's skip file already holds, then
divide by about 40k tracks/day per exit IP that passes. That is an estimate:
the pace has not been measured on a real run. `status` shows the real rate
once 1,000 tracks are done.

## Running

    sudo genius-backfill.sh start      # starts the unit genius-backfill (Nice 10, idle I/O)
    genius-backfill.sh status          # progress, outcomes so far, Genius problems lately
    sudo genius-backfill.sh stop       # SIGINT: commits what it found, then exits
    sudo genius-backfill.sh start      # resumes: found tracks have lyrics, misses are in the skip file

The run's files, all in `$GB_BEETS_DIR/genius-backfill/` (on the music server,
`/home/debian/beets/genius-backfill/`):

| File | What it holds |
|---|---|
| `run.log` | Console output. `grep -a Progress run.log` shows the rate and the time left. |
| `genius.tsv` | One row per track: `found` / `not_found` / `failed`, with the Genius URL. |
| `skips-genius.txt` | Tracks Genius has no lyrics for. A restart skips them. |
| `error-lyrics.log` | Tag-write failures (from the write step). |
| `export-<time>.db` | Exports, run host only. Delete them once merged. |
| `partition` | This host's query, when it runs one part of the library (see "Several run hosts"). |
| `merge-<time>.tsv`, `write-owed-ids.txt`, `written-ids-<time>.txt`, `write.tsv` | Merge reports, and the write step's queue, archive and item log. Music server only. |

`failed` tracks were never really asked: the exit was challenged, the ban
was in force, or a timeout hit. They stay out of the skip file, so the next
`start` asks them again. A crash restarts the unit after 15 minutes. A
finished run stays down.

What to watch in `status`: if most of the last 2,000 rows carry a Genius problem,
the exit has gone bad (challenged). Stop the run, probe the exit, and change the
proxy. `run.log` also logs `pausing Genius for ...` and `Every source is cooling
down; waiting ...` each time Genius pauses. The run then waits; it does not
fail tracks. `run:` in `status` reads `auto-restart` while a crashed run waits
out its 15 minutes; `stop` cancels that.

## Merging into production

    sudo genius-backfill.sh merge            # dry run: counts only, writes nothing
    sudo genius-backfill.sh merge --apply    # waits for a running import, then merges

A track's lyrics are copied only when **all** of these hold:

- the snapshot's lyrics came from Genius (`lyrics_backend = genius`). Lyrics the
  snapshot already had are not the run's.
- production still has the **same item id at the same path**. beets reuses ids.
- production's lyrics are still empty. Anything production got since the
  snapshot wins, e.g. lyrics fetched at import.

The text and the `lyrics_*` fields go across together, and the track is flagged
`lyrics_write_failed`. That is the fork's own "stored, not in the file yet"
marker. The merge writes `merge-<time>.tsv`, with one row per track and its
outcome: `merged`, `has_lyrics`, `moved`, `gone`, `already` or `owed`.

Running merge again is safe: copied tracks then show as `already`, or as
`owed` while their tag write is still pending. The merge holds the lock for
minutes, not hours. Each 500-track batch is one short transaction.

## Writing the tags

    sudo genius-backfill.sh write

This runs `beet lyrics -w` with the **production** config on the merged ids, in
batches. It takes the autotag lock per batch, so a waiting import gets in
between batches. Every track it selects has stored lyrics and the flag, so the
fork writes the stored text and asks no source.

It passes `--skip-file ''`. Most of these tracks are in the production skip file
(LRCLIB had nothing for them), and that file would otherwise drop them.

A track whose write fails (see `error-lyrics.log`) keeps its flag and stays in
`write-owed-ids.txt`, and the next `write` retries it. Ids that are done are
archived to `written-ids-<time>.txt`.

## After the run

- Tracks imported after the snapshot are not in it. For a follow-up pass,
  take a new snapshot (`snapshot --replace`, **after** merging the old one),
  then `start` again. Genius's misses are already in `skips-genius.txt`, so
  only new and `failed` tracks are asked.
- Disk: delete `library-snapshot.db*` and the exports once they are merged and
  written.

## Undoing a merge

There is no undo command. Every merged track has `lyrics_backend:genius` in
production, and its id is in the `merge-<time>.tsv` reports (outcome `merged`).
To take them back out, clear the lyrics of those ids with `beet modify lyrics=
id:...`, in batches like the write step (lyrics-gate.py `query` builds them).
That clears the database. `beet modify` also writes the cleared value to the
files' tags, unless you pass `-W`. Not tested: try it on a few ids first.
