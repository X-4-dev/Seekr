# lrclib-server

A private copy of [LRCLIB](https://lrclib.net) (lyrics API) on the music server, built
from LRCLIB's public database dump. beets' lyrics fork asks it instead of lrclib.net,
which lets a bulk `beet lyrics` run fill ~880k tracks in hours, with no rate limits and no
load on the public service.

| | |
|---|---|
| Host | music server, `/srv/lrclib` (one filesystem: RAID0 over 4 × 8 TB HDDs) |
| Listens on | `127.0.0.1:3300` only. Soularr's stacks cannot reach it |
| Container | `lrclib`, image `lrclib-rs:4da138e`: upstream `ffdfed4` (main, fetched 2026-11-23) plus `patches/0001` and `0002`, small caches set in `run-container.sh`. Previous: `9891610` (0001 only), `0e99268` (upstream `05ad8590` + 0001, branch `pre-20261123` in `src`) |
| Runs | **On demand.** Stopped by default; autotag's lyrics step starts and stops it. Start it by hand for a bulk run |
| Database | dump `lrclib-db-dump-20261119T035719Z` (2026-11-23), 341 GB, max track id 40,288,525, migration 08; index 1.6 GB. Previous dump `20260923T042405Z` (243 GB) |
| Deployed | 2026-10-06. Background: `docs/handoff-2026-10-01-lrclib-local-mirror.md` |

## Files here

| File | Copy on the server | What it is |
|---|---|---|
| `download-dump.sh` | `/srv/lrclib/download-dump.sh` | Fetch a dump (newest by default), resuming until complete |
| `run-container.sh` | `/srv/lrclib/run-container.sh` | (Re)create the `lrclib` container with the deployed settings |
| `lrclib.slice` | `/etc/systemd/system/lrclib.slice` | The container's cgroup: no swap (`MemorySwapMax=0`) |
| `patches/*.patch` | committed in `/srv/lrclib/src` | Our changes to upstream, applied with `git am` ([Our patches](#our-patches)) |
| `bulk/overlay.yaml` | `/srv/lrclib/bulk/overlay.yaml` | beets config overlay for the bulk run (mirror as the only source) |
| `bulk/run-bulk.sh` | `/srv/lrclib/bulk/run-bulk.sh` | The bulk `beet lyrics` run itself |
| `bulk/start-bulk.sh` | `/srv/lrclib/bulk/start-bulk.sh` | Start or resume it as the systemd unit `lyrics-bulk` |

The repo is the source of truth: edit here, then copy to the server. `*.sh` and `*.yaml`
are checked out with LF (`.gitattributes`), so `scp` from the working tree is safe.

```sh
# from the repo root
scp -F tools/mb-server/config -i tools/mb-server/musicbrainz \
    tools/lrclib-server/download-dump.sh tools/lrclib-server/run-container.sh music:/srv/lrclib/
scp -F tools/mb-server/config -i tools/mb-server/musicbrainz \
    tools/lrclib-server/bulk/* music:/srv/lrclib/bulk/
ssh ... music 'chmod +x /srv/lrclib/*.sh /srv/lrclib/bulk/*.sh && chown -R debian: /srv/lrclib/bulk'
```

**Access:** `ssh -F tools/mb-server/config -i tools/mb-server/musicbrainz music` (the
config's `IdentityFile` path does not exist on the dev box, so pass the repo key with
`-i`). On 2026-10-06 SSH over the tailnet address timed out from the dev box and the
public IP worked (`-o HostName=203.0.113.18`); root is limited by `AllowUsers`, and
fail2ban bans an address after a few rejected logins (`fail2ban-client set sshd unbanip
<ip>`).

## Layout on the server

```
/srv/lrclib/
  db.sqlite3            the LRCLIB database (260,393,013,248 bytes for the 2026-09-23 dump)
  db.sqlite3-wal/-shm   SQLite WAL files; the server opens the DB read-write (migrations)
  db.sqlite3.tantivy/   search index, 1.5 GB; disposable, rebuilt if missing
  src/                  clone of github.com/tranxuanthang/lrclib (the image is built from it)
  build.log             output of the last image build
  bulk/                 the bulk lyrics run: scripts, overlay, bulk.log
  sample/               the 2026-10-06 throughput samples (logs, profiles); safe to delete
  tools/                py-spy (pip --target), for profiling beets; safe to delete
```

## Deploy from scratch

Measured times are from the 2026-10-06 deployment.

1. **Disk:** ~290 GB free while the `.gz` and the database both exist, ~245 GB after.
   Docker must be installed (`docker version`).
2. **Download** (~44 GiB, ~25 min at ~38 MB/s):
   ```sh
   mkdir -p /srv/lrclib && cd /srv/lrclib
   DRY_RUN=1 ./download-dump.sh       # shows the newest dump and its size
   ./download-dump.sh                 # or: ./download-dump.sh <key>
   ```
   The dump list is JSON at `https://lrclib-db-dumps.bu3nnyut4y9jfkdg.workers.dev`
   (`lrclib.net/db-dumps` renders it with JavaScript); files are served from
   `https://db-dumps.lrclib.net/<key>`.
3. **Unpack** (18 min with pigz at ~215 MB/s, CPU-bound). pigz verifies the gzip CRC,
   so a resumed download that joined up wrong fails here:
   ```sh
   pigz -dc lrclib-db-dump-<stamp>.sqlite3.gz > db.sqlite3 && echo OK
   sqlite3 -readonly db.sqlite3 'PRAGMA page_size; PRAGMA page_count;'  # product = file size
   rm lrclib-db-dump-<stamp>.sqlite3.gz
   ```
4. **Build the image** (~5 min, 42 MB; there is no official prebuilt image, and the one
   on Docker Hub is a third party's):
   ```sh
   git clone https://github.com/tranxuanthang/lrclib /srv/lrclib/src && cd /srv/lrclib/src
   docker build -t lrclib-rs:$(git rev-parse --short=7 HEAD) . > ../build.log 2>&1
   ```
5. **Keep it out of swap** (the disks are HDDs; on 2026-10-07 the idle mirror had 3 GB
   swapped out, and paging it back in held the bulk run to ~2 items/s):
   ```sh
   cp lrclib.slice /etc/systemd/system/ && systemctl daemon-reload
   grep -q '^vm.swappiness' /etc/sysctl.conf  # set to 1 there on 2026-10-07 (was 10)
   ```
   `run-container.sh` starts the container in that slice (`--cgroup-parent`).
6. **Apply our patches** in `src` (`git am /path/to/patches/*.patch`, [Our patches](#our-patches)),
   build again, then **run it:** `/srv/lrclib/run-container.sh`
7. **Wait for the search index** (10 min for 38.9M tracks, 6-7 cores busy). `/api/get`
   works at once; `/api/search` answers **500** until the log says
   `search index caught up with the database`:
   ```sh
   docker logs -f lrclib 2>&1 | grep -E 'caught up|catch-up commit'
   ```
8. **Smoke test** (see Health below), then point beets at it (How beets uses it).

## Managing it

**Health:**
```sh
docker ps --filter name=lrclib
curl -s -w '\n%{http_code} %{time_total}s\n' \
  'http://127.0.0.1:3300/api/get?artist_name=Radiohead&track_name=Creep&album_name=Pablo%20Honey&duration=238' | tail -c 120
curl -s -o /dev/null -w '%{http_code}\n' \
  'http://127.0.0.1:3300/api/search?artist_name=Radiohead&track_name=Creep'
```
Both should answer 200. A cold query can take 2-5 s right after a start, while the
pages come off the disks.

**Per-minute metrics:** the server logs one line a minute per endpoint with requests,
cache hits and misses, failures, **overloads** and latency percentiles:
```sh
docker logs --since 10m lrclib 2>&1 | sed 's/\x1b\[[0-9;]*m//g' | grep -E 'metrics for the last minute'
```

**Limits to know:**
- At most 32 uncached lookups at once (`LRCLIB_MAX_CONCURRENT_LOADS`); the rest wait
  250 ms, then get `503` + `Retry-After: 1`, which the lyrics fork honours. 16 threads
  caused 0 overloads.
- Both GET endpoints cache hits and misses in memory for 24 h.
- `/api/get` rejects a `duration` outside 1-3600 s with **400** (`"duration: must be
  between 1 and 3600"`); the fork skips `/get` for such tracks since `b9a29d58`.
- Memory: 51 MB idle after a start on the patched image (2026-10-08). The 8.4 GB seen
  before was the unpatched counter's endless scan (see [Our patches](#our-patches)).

**Start, stop:** the mirror runs only while something needs it.
- autotag's lyrics step runs `docker start lrclib`, waits until search answers 200, and
  stops it afterwards. It leaves a container it did not start running
  (`tools/music-server-scripts/autotag/README.md`, "The lrclib mirror is started for
  the step").
- By hand: `docker start lrclib` before a bulk run or manual `beet lyrics`, then
  `docker stop -t 30 lrclib`. `--restart unless-stopped` keeps a stopped container stopped
  across reboots.
- While it is stopped, any lyrics lookup through the mirror fails (`failed`, retried
  later), so start it first.

**Restart:** `docker restart lrclib`. Stop the bulk run first, or its requests fail while the server is down (they are logged
`failed`, kept out of the skip file and retried by the next run). After a restart the index
is reused, so search works within seconds.

**Settings** live in `run-container.sh` (environment variables documented in the upstream
README): `LRCLIB_MMAP_SIZE` 8 GB, `LRCLIB_LOG=info,tantivy=warn`. To change one, edit
the script, copy it to the server, and rerun it. The script **starts** the container:
`docker stop -t 30 lrclib` afterwards unless something needs it now.

## Updating

### A newer database dump

A dump is a full replacement; nothing is merged. Plan for ~650 GB free at the peak (old
DB + new DB + `.gz`; the 2026-11-19 dump was 64 GB packed, 341 GB unpacked), about
1.5 hours of work, and ~10 minutes with search down.

**Trap (2026-11-23): a new dump can need newer server code.** The dump carries upstream's
migration number; a server older than it refuses to start (`rusqlite_migrate ...
DatabaseTooFarAhead`, a crash loop under `--restart unless-stopped`; the DB is not
touched). Before swapping, compare `sqlite3 -readonly db.sqlite3.new 'PRAGMA user_version'`
with the highest `core/migrations/NN-*` in `src` (`server/migrations` before upstream's
workspace split); if the dump is ahead, do "The server code" below first, then swap.
Run the download, unpack and `docker build` as `systemd-run` units so a dropped SSH
session does not kill them (download ~35 min at ~30 MB/s, unpack ~20 min, build ~6 min).

```sh
cd /srv/lrclib
DRY_RUN=1 ./download-dump.sh                              # is there a newer one?
./download-dump.sh                                         # ~25 min
pigz -dc lrclib-db-dump-<new>.sqlite3.gz > db.sqlite3.new  # ~18 min; check page_size*page_count
systemctl kill -s INT lyrics-bulk 2>/dev/null              # if the bulk run is going
docker stop lrclib
mkdir old && mv db.sqlite3 db.sqlite3-wal db.sqlite3-shm old/ 2>/dev/null; mv db.sqlite3.new db.sqlite3
rm -rf db.sqlite3.tantivy    # the index resumes from its last track id, so it would miss edited rows
docker start lrclib          # then wait for "caught up" (~10 min) and smoke-test
rm -rf old lrclib-db-dump-<new>.sqlite3.gz
```
While the index rebuilds, imports' lyrics lookups fail on search and are logged `failed`
(not skipped), so a later `beet lyrics` retries them. Do it when no import is running if
you can.

### The server code

```sh
cd /srv/lrclib/src && git fetch && git log --oneline HEAD..origin/main   # what changed
git rebase origin/main     # replays our patches on top; check each still applies and is still needed
docker build -t lrclib-rs:$(git rev-parse --short=7 HEAD) . > ../build.log 2>&1
/srv/lrclib/run-container.sh               # uses the new tag; stop the bulk run first
docker logs -f lrclib                      # migrations, then the index catch-up
```
Read upstream's `ARCHITECTURE.md` changes first: the server runs **database migrations on
start**, so a new version can change the DB in place. Rollback:
`/srv/lrclib/run-container.sh lrclib-rs:<previous tag>` (if a migration changed the DB, that
may need the previous dump as well; `lrclib-rs:0e99268` only serves dumps up to migration
07). Never roll back to `05ad859`: it lacks patch 0001. Remove old images with `docker image rm`.

The 2026-11-23 update (`05ad859` → `ffdfed4`) split upstream into a `core/` + `server/`
workspace; patch 0001 moved with `lyrics_repository.rs` to `core/` and rebased cleanly. New
upstream `lrclib backfill-*` subcommands (word sync, lyricsfiles, track normalization)
write to the DB; `serve` never starts them, so the mirror stays read-only. The API adds
`hasWordSync` and `lyricsfile` (word timings) next to an unchanged `syncedLyrics`; the
beets fork reads fields by name, so it is unaffected (checked with a real `beet lyrics`).
Measured after it: idle mirror read 0 MiB in 60 s.

### Our patches

`patches/` holds every change we make to upstream, as `git format-patch` output. They
are committed in `/srv/lrclib/src` on the server, so the image tag (the short hash of
`src` HEAD) changes with them.

- **0001: keep the recent-lyrics counter off the source index** (`0e99268`,
  2026-10-08; rebased as `9891610` 2026-11-23). The 2026-11-19 dump's `sqlite_stat1`
  happens to pick `idx_lyrics_created_at` anyway, but `PRAGMA optimize` (at start and
  daily, `analysis_limit` 400) can write the misleading estimate back, so keep it. A background task counts the lyrics created in the last 10 minutes,
  every minute. `sqlite_stat1` puts `idx_lyrics_source` at about 2,000 rows per
  value, but nearly all 38.9M rows are `lrclib`. So SQLite searched by source and
  looked up every row of the 243 GB file. The count never finished inside the minute
  and ran back to back. With 0 requests, the idle mirror read ~350 random 4-8 KB
  pages a second (2.76 TB in 47 h) and grew to 8.4 GB of memory. That pushed
  Navidrome's database out of the page cache (0.3 GB of 7.8 GB cached), so Navidrome
  requests took 30-60 s. `+source` makes it search the `created_at` range instead:
  39 ms. Measured after the fix: 4 MB read in 150 s idle, 51 MB of memory, and a
  clean `docker stop` (it needed SIGKILL before).
- **0002: make the response-cache capacities configurable** (`4da138e`, 2026-11-23).
  Upstream `ffdfed4` caches every `/api/search` answer (1M entries, ~20 results with
  their lyrics each) and every `/api/get` answer (3M) for up to a day. A library-wide
  `beet lyrics` asks each track once (72 hits in 1,089 searches), so the caches only
  grow: 5.9 GB of anon memory after 2.5 h of the 2026-11-23 re-tag, which took the
  page cache from the database and slowed the run from 27 to 9 tracks/s (search SQL
  p95 6 s, lrclib 86% stalled on I/O). A restart alone took it back to 14/s.
  `LRCLIB_SEARCH_CACHE_CAPACITY`, `LRCLIB_SEARCH_V2_CACHE_CAPACITY` and
  `LRCLIB_GET_METADATA_CACHE_CAPACITY` override the entry limits (unset = upstream);
  `run-container.sh` sets 2000 / 1000 / 5000, plus `LRCLIB_CACHE_SIZE=-16384`
  (SQLite's per-connection cache: upstream default 256 MB x a 16-connection pool,
  for pages the mmap serves anyway).

## How beets uses it

In `/home/debian/.config/beets/config.yaml` (repo copy:
`tools/beets-plugs/music-server-beets-config.yml`):
```yaml
lyrics:
    sources: [lrclib, lrcmux]
    lrclib:
        url: http://127.0.0.1:3300/api   # the fork's option (0c74777b); default https://lrclib.net/api
```
- Loopback addresses bypass `lyrics.proxy` in the fork (`_bypasses_proxy`), so the
  rotator is not involved.
- `lyrics_url` is stored as `http://127.0.0.1:3300/api/get/<id>`.
- To go back to the public service: set `url: https://lrclib.net/api` or delete the key.
- beets reads its config at start, so a running `beet import` keeps the old setting.

## Bulk lyrics run

`bulk/` runs `beet lyrics --threads 16` over every item without lyrics, against the mirror
only (`overlay.yaml`), with its **own skip file**
`/home/debian/beets/skips-lyrics-mirror.txt`. The mirror's misses therefore stay eligible
for a later pass with lrcmux and Genius, which uses the normal
`lyrics.skip_file` (`skips-lyrics.txt`).

```sh
docker start lrclib                                     # first: the mirror is stopped by default
/srv/lrclib/bulk/start-bulk.sh                          # start or resume (as root)
grep -a Progress /srv/lrclib/bulk/bulk.log | tail -1    # N/M processed, found, rate, time left
systemctl kill -s INT lyrics-bulk                       # stop cleanly (NOT systemctl stop)
docker stop -t 30 lrclib                                # once the run has stopped
```
Resuming is just starting again: items with lyrics are no longer selected, misses are in
the skip file, and items whose tag write had not finished carry `lyrics_write_failed`, so
the next run writes their stored lyrics first.

Throughput on 2026-10-06: **~26 tracks/s** (~9 h for 870k items), up from 6.5/s; the tag
writers are the limit now. Details and profiles:
`docs/handoff-2026-10-05-beets-performance-deep-dive.md` §5.

## Traps

- **`curl --retry -C -` restarts from byte 0** on a retry. `download-dump.sh` loops a
  plain `curl -C -` with a stall timeout instead.
- **A peek at the dump's first bytes with `curl -r 0-262143`** streamed 3.8 GB once,
  although a HEAD with the range answered 206. Pipe through `head -c`.
- **Search answers 500 while the index builds**, and the fork counts errors: three in a
  row pause a source for 5 minutes, and the tracks asked meanwhile end `failed`.
- **`pgrep -f 'beet lyrics'` matches your own SSH shell** when the pattern is in the
  command line; use `pgrep -u debian -f 'bin/beet lyrics'`.
- **beets 2.14 stores in-library paths relative to `directory`.** A script that opens
  `library.db` must pass it: `Library(path, config["directory"].as_filename())`.

## Removing it

```sh
systemctl kill -s INT lyrics-bulk 2>/dev/null; docker rm -f lrclib
docker image rm lrclib-rs:05ad859 lrclib-rs:0e99268
rm -rf /srv/lrclib
```
Then set `lyrics.lrclib.url` back to `https://lrclib.net/api` (or delete it) in the beets
config.

## Open questions

- The dump's licence / terms of use were not checked.
- Keep it for imports long-term, or remove it after the bulk run? (Kept for now.)
- Refresh cadence for the dump; only one dump was ever listed when checked.
