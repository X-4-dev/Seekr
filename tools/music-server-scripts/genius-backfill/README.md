# genius-backfill: lrcmux and Genius lyrics for what the LRCLIB mirror missed

The import's lyrics step (`autotag.sh` step 5) asks only the local LRCLIB mirror:
it is fast and has no remote limits. This tool asks the remote sources for the
tracks the mirror had nothing for, **lrcmux first, then Genius** for what lrcmux
has not. Genius is slow to ask politely, at about 1 request per second per exit
IP, so a full pass over the library takes one to two weeks. After it,
**periodic updates** cover the tracks imported since.

The run never uses production's beets database:

1. **snapshot**: copy `library.db` to `genius-backfill/library-snapshot.db`.
2. **start**: a low-priority systemd unit runs `beet lyrics` with lrcmux and
   Genius as the sources, against the snapshot, writing no tags. It can be
   stopped and resumed, split between several hosts (`partition`), and limited
   to recent imports (`partition --since`).
3. **merge**: copy the lyrics it found into `library.db`. This can run at any
   time and as often as you like, mid-run too.
4. **write**: write the merged lyrics from `library.db` into the files' tags.

Production is touched only by steps 3 and 4. Both take the autotag lock, so they
never overlap an import, and no import starts while they hold it.

## Contents

| File | What it is |
|---|---|
| `genius-backfill.sh` | The commands: `snapshot`, `partition N [--since ...]`, `start [QUERY...]`, `stop`, `status`, `export`, `merge [--snapshot FILE] [--apply]`, `write`. Run as root. |
| `backfill.py` | The database side: the snapshot (`VACUUM INTO`), the export (the found tracks only), the partition, the start preflight and query check, the merge, and the still-owed check. |
| `overlay.yaml` | The run's beets config, layered over the normal one with `beet -c`. |
| `probe-genius-exit.py` | Checks whether Genius serves lyrics through a given exit (proxy) before you use it. |
| `test-drive/` | `run.sh`: a debian:12 container drive of every command, against real beets and silent MP3s. Two run "hosts", each with its own user, venv, paths and partition, run the backfill (lrcmux is a local stand-in), send their exports back, and then run a periodic update (64 checks). |

The unit tests are in `tests/test_genius_backfill.py`. They cover the snapshot, the
partition, the merge rules, the preflight and the write step's hand-off to the
lyrics fork.

## Install (once)

1. **Deploy the lyrics fork first.** `tools/beets-plugs/lyrics.py` goes to
   `/home/debian/beets/plugins/lyrics.py` (and to every run host). The run relies
   on three of its options; the preflight refuses an older copy:
   - It waits while Genius pauses itself (a Cloudflare streak: 10 minutes).
     Without that, thousands of tracks would be marked `failed` per pause.
   - `wait_for_every_source`: with lrcmux and Genius, it waits while either one
     is paused. Without it, the run asks lrcmux alone during a Genius pause and
     fails every track lrcmux misses.
   - `--missing-only`, for partitions (see "Several run hosts").

   None of these changes anything for the import.
2. Copy this directory to `/home/debian/import_tracks/scripts/genius-backfill/`.
   The write step uses `../lyrics-gate.py` from autotag, which is already there.
   Set `LYRICS_GATE=` if it lives somewhere else.
3. **The import's sources.** The repo's server config
   (`tools/beets-plugs/music-server-beets-config.yml`) now has
   `lyrics.sources: [lrclib]`. Make the same change on the server when the
   backfill's periodic updates are in place; from then on, lrcmux and Genius
   lyrics for new imports come only from them. With autotag's lyrics step
   asking one local source, the step is limited by the mirror alone.
4. `sudo genius-backfill.sh snapshot`. This takes about as long as copying
   `library.db` and needs that much free space in `/home/debian/beets`.
5. `sudo genius-backfill.sh start` the first time installs
   `genius-backfill/overlay.yaml` and stops. Choose the exit (below), then
   `start` again.

## Running on another server

The run needs no audio files and no other plugins, only the snapshot and the
lyrics fork. So it can run on any Linux host with systemd, for example one
whose IP Genius serves. `snapshot`, `partition`, `merge` and `write` stay on the
music server. `start`, `stop`, `status` and `export` run on the other host.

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
   `$GB_HOME/.config/beets/config.yaml`, **change** `pluginpath` (where you put
   the fork) and **add** `lyrics.genius_api_keys_file` (copy the keys file too;
   the server's config no longer names one). `library`, `directory`, the
   import's `lyrics.sources` and the other plugins don't matter: the overlay
   replaces them and the run touches no files.
5. Copy this directory anywhere, e.g. `/srv/lyrics/scripts/genius-backfill/`.

**Start:**

1. On the music server: `sudo genius-backfill.sh snapshot`.
2. Copy `genius-backfill/library-snapshot.db` **and `.info`** to the run host's
   `$GB_BEETS_DIR/genius-backfill/`, owned by the run user. The snapshot is one
   file (it leaves no `-wal` behind). The `.info` tells `start` which snapshot
   a saved partition belongs to.
3. On the run host: `sudo genius-backfill.sh start`. It installs the overlay
   pointed at that host's snapshot path, then stops so you can set the exit.
   For a single IP that passes the challenge, used directly: `proxy: ''`,
   `threads: 3`, `genius_min_interval: 1.0` (the threads share one Genius
   pace; see "Pace"). Then run `start` again.

The preflight (`backfill.py preflight`, run by every `start`) refuses to start
when:

- `beautifulsoup4` or `requests` is missing from the venv, `lyricsgenius` is
  missing while Genius is a source, or beets is older than 2.13. Without
  `lyricsgenius` the fork would log every track `failed` in minutes.
- `pluginpath` holds no `lyrics.py`, or an older one without the options above.
  beets would otherwise load its bundled lyrics plugin.
- `lyrics.sources` is not `[lrcmux, genius]`, `[lrcmux]` or `[genius]` (in that
  order), or has both without `wait_for_every_source: yes`.
- Genius is a source and its key is missing: no `genius_api_keys_file` /
  `genius_api_key`, or the keys file does not exist.
- a `genius_proxy` would override the overlay's exit (see "Choosing the exit").
- the config points at the production library or a snapshot that does not
  exist, writes tags (`import.write`), turns on `lyrics.auto`, or leaves
  `lyrics` out of `plugins`.

Every reason is printed, and nothing starts.

**Bringing results back, as often as you like, mid-run too:**

    run host:      sudo genius-backfill.sh export      # prints the file it wrote
    (copy that file to the music server, somewhere user debian can read,
     e.g. /home/debian/beets/genius-backfill/, owned by debian)
    music server:  sudo genius-backfill.sh merge --snapshot /path/to/export-....db
                   sudo genius-backfill.sh merge --snapshot /path/to/export-....db --apply
                   sudo genius-backfill.sh write

An export holds only what the merge reads: the tracks with lrcmux or Genius
lyrics, with their fields (0.6 MB for 192 tracks; a copy of the whole snapshot
was 5.9 GB). It is taken in one read transaction, so the run keeps going, and
it is a single self-contained file. Each export holds everything found so
far, and merging an older one again is harmless (`already`/`owed`).

## Several run hosts

More hosts, each with its own IP that passes, finish the pass sooner. Each
host asks a different part of the library, set by an id range.

**Each host needs its own public IP.** Cloudflare's challenge and its 1015 ban
are per IP. Two hosts behind one NAT or VPN exit share one budget, and at full
pace they risk the 1-hour ban together. Probe each host from itself. The keys
file can be shared: the fork never spends the key quota.

1. On the music server, after `snapshot`:

       sudo genius-backfill.sh partition 3

   This prints one query per host, ready to paste after `start`, for example
   `1/3  id:0..412345  98000 tracks`. The ranges hold about the same number of
   tracks *without lyrics*; ids are not spread evenly, so equal halves of
   `1..max_id` would not be balanced. Tracks already in a skip file in the work
   directory (`skips-genius.txt`, or `skips-genius-<anything>.txt` copied back
   from run hosts) are left out of the count. The first range starts at 0 and
   the last has no upper end, so together they cover every id, including ones
   beets hands out later.
2. Copy the same snapshot (and its `.info`) to every host and set each one up
   as in "Running on another server".
3. On host n: `sudo genius-backfill.sh start <query n>`, the query exactly as
   `partition` printed it (it is already shell-quoted).
   - The query is saved in the work directory (`partition`, plus
     `partition.snapshot`: which snapshot it was given for). Every later
     `start` on that snapshot, including the 15-minute crash restart, reuses it,
     so a plain `start` resumes the same part. A different query for the same
     snapshot is refused; delete the `partition` file to change it.
   - On a **new** snapshot, a plain `start` is refused (the old part may not fit
     it): pass the new query, which then replaces the saved one.
   - `start` checks the query before starting (`backfill.py checkquery`), so a
     typo stops there: beets parses it and SQLite counts it, under a second.
     It refuses a query SQL alone cannot answer (a flexible field, an album
     field). The run reads the partition's ids the same way. Both used to load
     every track in the range: 4.2 GB for a 240k-track range, OOM-killed on
     2-4 GB hosts (2026-11-24); the fork without this is refused by preflight.
   - The run passes `--missing-only` with the query: it asks only the tracks
     in the range without lyrics, as a run with no query does. Without it,
     every track in the range that has lyrics would be logged `present` on
     every start.
4. Export from each host and merge each export on the music server, one after
   another (`merge --snapshot`, then `--apply`). Merges queue on the autotag
   lock. One `write` afterwards covers them all.

Overlapping or wrong ranges cost requests, never data: a track found twice
merges once, and the second merge reports it `already` or `has_lyrics`.

**Changing the split later**, e.g. adding a host: stop the hosts and merge
their exports. Copy each host's `skips-genius.txt` to the music server's work
directory as `skips-genius-<host>.txt`. Take a new snapshot, run `partition`
again, and on each host replace the snapshot, then `start` with its new query.
Then also give every host the combined skip file (concatenate them): a host
would otherwise ask again the tracks another host already found nothing for.
Skip files only hold item ids, so combining them is safe.

## A fleet of run hosts (runbook)

The steps above, in order, for N hosts (10 in the examples) that each passed
`probe-genius-exit.py` on their own IP, with no proxy.

**Before the snapshot.** The snapshot must come after anything that changes
which tracks lack lyrics, such as the LRCLIB re-tag
(`docs/superpowers/handoffs/2026-11-23-lyrics-lrclib-retag-plan.md`, step 10).
A snapshot taken during the re-tag does not know which tracks it stripped.

**1. Each host (once; can be done before the snapshot).** As in "Running on
another server", with these values:

    useradd -m -d /srv/lyrics -s /bin/bash lyrics
    printf 'GB_USER=lyrics\nGB_HOME=/srv/lyrics\n' > /etc/default/genius-backfill
    sudo -u lyrics mkdir -p /srv/lyrics/beets/plugins /srv/lyrics/beets/genius-backfill \
        /srv/lyrics/.config/beets /srv/lyrics/scripts
    sudo -u lyrics python3 -m venv /srv/lyrics/beets/venv
    sudo -u lyrics /srv/lyrics/beets/venv/bin/pip install <the music server's versions>

Then copy, owned by `lyrics`:

| What | From | To |
|---|---|---|
| the lyrics fork | repo `tools/beets-plugs/lyrics.py` | `/srv/lyrics/beets/plugins/lyrics.py` |
| this directory | repo | `/srv/lyrics/scripts/genius-backfill/` |
| beets config | the music server's `config.yaml` | `/srv/lyrics/.config/beets/config.yaml` |
| Genius keys file | the music server | e.g. `/srv/lyrics/.config/beets/genius-keys` |

In the copied config, set `pluginpath: /srv/lyrics/beets/plugins` and add
`lyrics.genius_api_keys_file`. The server's config names no keys, and the
preflight refuses to start without them. All hosts can share one keys file.

**2. Music server.** `sudo genius-backfill.sh snapshot`, then
`sudo genius-backfill.sh partition 10`. Keep the 10 printed queries.

**3. Every host.** Copy `library-snapshot.db` **and** `library-snapshot.db.info`
to `/srv/lyrics/beets/genius-backfill/`, owned by `lyrics`. The snapshot is as
large as `library.db` (several GB for ~1.85M items): compress it (`zstd -T0`)
or copy it to one host and fan it out from there.

**4. Every host.** `sudo genius-backfill.sh start` installs the overlay and
stops. In `/srv/lyrics/beets/genius-backfill/overlay.yaml` set the direct exit:

    proxy: ''
    genius_proxy: ''
    threads: 3
    genius_min_interval: 1.0

Direct, the 3 threads share one Genius pace (1 request/s for the IP); they
overlap lrcmux's slow answers ("Pace"). If the probe is not recent, run it again first:
`/srv/lyrics/beets/venv/bin/python probe-genius-exit.py --count 3`. Whether
Cloudflare challenges an IP depends on its reputation, which changes.

**5. Host n.** `sudo genius-backfill.sh start <query n>`, exactly as `partition`
printed it. Give each query to exactly one host.

**6. Watch.** `genius-backfill.sh status` on each host. If most failures name
Genius, that host's IP is being challenged: `stop` it, then replace the IP or
re-split ("Changing the split later").

- `start` runs a transient `systemd-run` unit. A crash restarts after 15
  minutes, but a **reboot** does not: run `start` again and it resumes the
  saved partition.
- **lrcmux load.** The fork paces Genius, not lrcmux: one request per track per
  thread, and a track lrcmux finds skips the Genius wait. N hosts put up to N
  requests at once on `api.lrcmux.dev`. If it errors, its breaker pauses it
  for 5 minutes and every host waits (`wait_for_every_source`). Many
  `A source is cooling down` lines in `run.log` mean lrcmux, not Genius, sets
  the pace.
- **How long.** 0.3 tracks/s per host was measured before the lyrics-page fix
  ("What a track costs"); expect better since. `status` shows the real rate.

**7. Results** (as often as you like): `export` on each host, copy each file to
`/home/debian/beets/genius-backfill/` on the music server (owned by `debian`),
then one export at a time `merge --snapshot <file>` and `merge --snapshot <file>
--apply`. One `write` after the batch. Delete the exports once merged and
written.

**8. Afterwards.** Run periodic updates on one host (`partition 1 --since
previous`). Delete the snapshots and exports on the other hosts.

## Periodic updates

Once the full pass is merged, new imports are covered by short runs over only
the tracks imported since. On the music server:

    sudo genius-backfill.sh snapshot --replace        # after merging the last export
    sudo genius-backfill.sh partition 1 --since previous

`--since previous` counts only tracks imported (beets' `added`) at or after the
time the **replaced** snapshot was taken: `snapshot --replace` keeps its
`.info` as `library-snapshot.db.prev.info`. `--since` also takes a time:
`--since 2026-10-01`, `--since 2026-10-01T12:00`, or with a UTC offset
(`...+02:00`). Without an offset it is the music server's local time.

The query then carries an `added:` bound, for example
`id:0.. added:2026-10-09T15:32:03..`. Copy the new snapshot and its `.info` to
the run host(s) and `start` with the printed query; it replaces the saved
partition, because the snapshot is new. Export, merge and write as usual.

- **Time zone.** beets reads a date in a query in the local time of the host
  that runs it, so `partition` writes the bound in UTC and `start` runs beets
  with `TZ=UTC` (the unit and the query check). Hosts in any time zone agree.
- **Tracks that `failed`** in an earlier run were imported before the bound,
  so an update does not ask them. A full run (no `--since`) on a later
  snapshot does.
- **Several hosts:** `partition N --since previous` splits the new tracks too.
- Updates are commands, not a timer: they span hosts (the snapshot travels).
  A weekly cron on the music server could take the snapshot and print the
  query; carrying the snapshot to the run host stays manual.

## Choosing the exit

Set `lyrics.proxy` in the installed `overlay.yaml`. It is the exit for **both**
sources. Leave the overlay's `genius_proxy: ''`: the fork asks Genius through
`genius_proxy` first, so one in the server's config would override the overlay
(the preflight refuses that). Genius has three limits (measured 2026-09-19,
`docs/handoff-2026-09-16-genius-cloudflare-challenge.md`):

- a Cloudflare **challenge** on IPs it distrusts. The fork cannot pass one.
- a Cloudflare **1015 ban**: one hour, per IP, at about 20 requests/s.
- the API key quota. The fork never spends it (`get_full_info=False`).

The fork does not pace lrcmux (`api.lrcmux.dev`): one request per track per
thread. If it starts answering errors, its circuit breaker pauses it for 5
minutes, and with `wait_for_every_source` the run waits too.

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

**Pace.** Through a proxy, each thread waits `genius_min_interval` seconds
between its own Genius requests (each thread holds its own exit), so the run
sends at most `threads / genius_min_interval` Genius requests/s. **Direct**
(`proxy: ''`), every thread shares one pace, because they all leave from the
host's one IP: at most `1 / genius_min_interval` requests/s, whatever the
thread count. Keep it at about 1 request/s per exit IP that passes:

- rotator: `threads: 3`, `genius_min_interval: 1.0` (the shipped values)
- one dedicated IP: `threads: 1`, `genius_min_interval: 1.0`
- two dedicated IPs: `threads: 2`, `genius_min_interval: 1.0`
- direct, the host's own IP: `threads: 3`, `genius_min_interval: 1.0`. The
  extra threads don't add Genius requests. They ask lrcmux (~1.6 s an
  answer, measured 2026-11-24) while another thread waits its Genius turn.
  On one thread the run waited on lrcmux and Genius in turn: 0.3 tracks/s.

**What a track costs.** Every search candidate (the title, then variants
without a bracketed part, a "feat." or a subtitle, for each artist variant) is
asked of lrcmux and then Genius, in turn, until one finds lyrics. The
backfill's tracks have 1.77 candidates on average (3,000 sampled, 2026-11-24:
43% one, 45% two, 13% three or more). A Genius candidate costs one search, a
second search when the first has no song at all, and the lyrics page only
when the hit passes the artist/title check. Before that check moved ahead of
the page (2026-11-24), a rejected hit cost its page too: the first host ran
0.3 tracks/s at 1 request/s.

Tracks lrcmux finds cost no Genius request, so the pass is faster than Genius
alone by lrcmux's hit rate.

`start` prints the sources, the routes and the Genius ceiling before it starts
anything.

**lrcmux and instrumentals.** lrcmux's KuGou upstream sometimes returns a
song's lyrics for an instrumental (26 of 2,030 tracks on 2026-10-01). LRCLIB
flags instrumentals, but tracks the mirror does not know reach lrcmux unflagged.
To leave KuGou out, uncomment `lrcmux: sources: ["!kugou"]` in the overlay.

**How long.** `library-snapshot.db.info` gives `without_lyrics`, the tracks the
run will consider. Subtract the ones the run's skip file already holds and what
lrcmux will find, then divide by the rate per exit IP. Measured: 0.3 tracks/s
(~26k/day) before the page fix above; expect better since, not yet measured.
`status` shows the real rate.

## Running

    sudo genius-backfill.sh start      # starts the unit genius-backfill (Nice 10, idle I/O)
    genius-backfill.sh status          # progress, outcomes so far, source problems lately
    sudo genius-backfill.sh stop       # SIGINT: commits what it found, then exits
    sudo genius-backfill.sh start      # resumes: found tracks have lyrics, misses are in the skip file

The run's files, all in `$GB_BEETS_DIR/genius-backfill/` (on the music server,
`/home/debian/beets/genius-backfill/`):

| File | What it holds |
|---|---|
| `run.log` | Console output. `grep -a Progress run.log` shows the rate and the time left. |
| `genius.tsv` | One row per track: `found` / `not_found` / `failed`, the source (`lrcmux`'s rows name its upstream, e.g. `kugou`) and the URL. |
| `skips-genius.txt` | Tracks neither source has lyrics for. A restart skips them. |
| `error-lyrics.log` | Tag-write failures (from the write step). |
| `export-<time>.db` | Exports, run host only. Delete them once merged. |
| `partition`, `partition.snapshot` | This host's query and the snapshot it was given for (see "Several run hosts"). |
| `library-snapshot.db.prev.info` | The replaced snapshot's `.info`, for `partition --since previous`. Music server. |
| `merge-<time>.tsv`, `write-owed-ids.txt`, `written-ids-<time>.txt`, `write.tsv` | Merge reports, and the write step's queue, archive and item log. Music server only. |

`failed` tracks were never fully asked: the Genius exit was challenged, the ban
was in force, lrcmux errored, or a timeout hit. They stay out of the skip file,
so the next `start` asks them again. A crash restarts the unit after 15 minutes.
A finished run stays down.

What to watch in `status`: the last 2,000 rows' `failed` count, and how many of
them had a Genius problem and how many an lrcmux problem. If most carry a Genius
problem, the exit has gone bad (challenged): stop the run, probe the exit, and
change the proxy. `run.log` logs `pausing Genius for ...` and `A source is
cooling down; waiting ...` each time a source pauses. The run then waits; it does
not fail tracks. `run:` in `status` reads `auto-restart` while a crashed run waits
out its 15 minutes; `stop` cancels that.

## Merging into production

    sudo genius-backfill.sh merge            # dry run: counts only, writes nothing
    sudo genius-backfill.sh merge --apply    # waits for a running import, then merges

A track's lyrics are copied only when **all** of these hold:

- the snapshot's lyrics came from one of the run's sources (`lyrics_backend` is
  `lrcmux` or `genius`).
- production still has the **same item id at the same path**. beets reuses ids.
- production's lyrics are still empty. Anything production got since the
  snapshot wins, e.g. lyrics fetched at import.

The text and the `lyrics_*` fields go across together, and the track is flagged
`lyrics_write_failed`. That is the fork's own "stored, not in the file yet"
marker. The merge writes `merge-<time>.tsv`, with one row per track and its
outcome: `merged`, `has_lyrics`, `moved`, `gone` or `owed`. `already` (both
databases have the same text, for example from an import that still asked
lrcmux) is only counted: there are many, and nothing happens to them.

One case to know: a track that had lrcmux or Genius lyrics in the snapshot
from an **earlier** import, whose lyrics were then cleared in production on
purpose, gets them back. The merge cannot tell those from the run's.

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

- New imports: see "Periodic updates". A full run over a new snapshot (no
  `--since`) also retries the earlier runs' `failed` tracks; the skip file keeps
  their misses out.
- Item ids and skip files: beets hands the highest id out again when the newest
  track is deleted, so a re-imported track can inherit a skipped id. Delete the
  skip file to ask every track again.
- Disk: delete `library-snapshot.db*` and the exports once they are merged and
  written.

## Undoing a merge

There is no undo command. Every merged track's id is in the `merge-<time>.tsv`
reports (outcome `merged`). To take them back out, clear the lyrics of those ids
with `beet modify lyrics= id:...`, in batches like the write step (lyrics-gate.py
`query` builds them). That clears the database. `beet modify` also writes the
cleared value to the files' tags, unless you pass `-W`. Not tested: try it on a
few ids first.
