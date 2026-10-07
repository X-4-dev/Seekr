# lrclib-server

A private copy of [LRCLIB](https://lrclib.net) (lyrics API) on the music server, built
from LRCLIB's public database dump. beets' lyrics fork asks it instead of lrclib.net,
which lets a bulk `beet lyrics` run fill ~880k tracks in hours, with no rate limits and no
load on the public service.

| | |
|---|---|
| Host | music server, `/srv/lrclib` (one filesystem: RAID0 over 4 × 8 TB HDDs) |
| Listens on | `127.0.0.1:3300` only. Soularr's stacks cannot reach it |
| Container | `lrclib`, image `lrclib-rs:05ad859` (built from upstream `05ad8590`, 2026-08-07) |
| Database | dump `lrclib-db-dump-20260923T042405Z`, 243 GB, ~38.9M tracks |
| Deployed | 2026-10-06. Background: `docs/handoff-2026-10-01-lrclib-local-mirror.md` |

## Files here

| File | Copy on the server | What it is |
|---|---|---|
| `download-dump.sh` | `/srv/lrclib/download-dump.sh` | Fetch a dump (newest by default), resuming until complete |
| `run-container.sh` | `/srv/lrclib/run-container.sh` | (Re)create the `lrclib` container with the deployed settings |
| `lrclib.slice` | `/etc/systemd/system/lrclib.slice` | The container's cgroup: no swap (`MemorySwapMax=0`) |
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
6. **Run it:** `/srv/lrclib/run-container.sh`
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
- Memory: `docker stats` shows ~6-7 GB, mostly the page cache behind the 8 GB mmap.

**Start, stop, restart:** `docker restart lrclib` / `docker stop lrclib` /
`docker start lrclib`. It comes back by itself after a reboot (`--restart unless-stopped`).
Stop the bulk run first, or its requests fail while the server is down (they are logged
`failed`, kept out of the skip file and retried by the next run). After a restart the index
is reused, so search works within seconds.

**Settings** live in `run-container.sh` (environment variables documented in the upstream
README): `LRCLIB_MMAP_SIZE` 8 GB, `LRCLIB_LOG=info,tantivy=warn`. To change one, edit
the script, copy it to the server, and rerun it.

## Updating

### A newer database dump

A dump is a full replacement; nothing is merged. Plan for ~530 GB free at the peak (old
DB + new DB + `.gz`), about an hour of work, and ~10 minutes with search down.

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
git pull
docker build -t lrclib-rs:$(git rev-parse --short=7 HEAD) . > ../build.log 2>&1
/srv/lrclib/run-container.sh               # uses the new tag; stop the bulk run first
docker logs -f lrclib                      # migrations, then the index catch-up
```
Read upstream's `ARCHITECTURE.md` changes first: the server runs **database migrations on
start**, so a new version can change the DB in place. Rollback:
`/srv/lrclib/run-container.sh lrclib-rs:05ad859` (if a migration changed the DB, that
may need the previous dump as well). Remove old images with `docker image rm`.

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
/srv/lrclib/bulk/start-bulk.sh                          # start or resume (as root)
grep -a Progress /srv/lrclib/bulk/bulk.log | tail -1    # N/M processed, found, rate, time left
systemctl kill -s INT lyrics-bulk                       # stop cleanly (NOT systemctl stop)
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
docker image rm lrclib-rs:05ad859
rm -rf /srv/lrclib
```
Then set `lyrics.lrclib.url` back to `https://lrclib.net/api` (or delete it) in the beets
config.

## Open questions

- The dump's licence / terms of use were not checked.
- Keep it for imports long-term, or remove it after the bulk run? (Kept for now.)
- Refresh cadence for the dump; only one dump was ever listed when checked.
