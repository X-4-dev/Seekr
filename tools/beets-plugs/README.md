# beets plugins for the music server

Plugins for the music server's own beets install (not Soularr's). Deploy them by
copying into the install's `pluginpath` directory and listing them in `plugins:`.

- The lyrics fork now lives in **`soularr/beets/pluginpath/lyrics.py`** (one copy,
  shipped in Soularr's image, which fetches lyrics as each album imports so they
  arrive in the tags). For the music server, copy that same file into its
  `pluginpath`. Fork of beets' lyrics plugin (upstream 2.14.1): adds threaded
  `beet lyrics -t N`, a skip file (`-s`), a write-error log (`-e`), a per-backend
  circuit breaker, multi-key Genius, the `proxy` option, and keeps instrumentals
  as `[Instrumental]`. It shadows the bundled plugin, so it must be in
  `pluginpath`. Tests: `tests/test_beets_lyrics.py` (run with the repo `.venv`).
- `discard_weak.py` lives in **`soularr/beets/pluginpath/discard_weak.py`** and is
  shipped in Soularr's image. It deletes albums beets could not usefully match
  instead of parking them for review. **It is not a music-server plugin** — see
  [Deploying `discard_weak`](#deploying-discard_weak) below for why, and for how
  it is configured on Soularr (not by editing `config.yaml`). Tests:
  `soularr/tests/test_discard_weak.py` and
  `soularr/tests/test_discard_weak_real_import.py`.
- `beettiming.py` / `beettiming_report.py`: import profiler, and the request
  timeout guard that stops a stalled TLS handshake hanging an import forever. See
  [Deploying and reading `beettiming`](#deploying-and-reading-beettiming) below.
  Tests: `tests/test_beettiming.py`.
- `music-server-beets-config.yml`: copy of the server's config (tokens redacted).

## Upgrading the server to beets 2.14.1

The fork needs beets core >= 2.13. Do these steps in order.

1. **Keep the `[Instrumental]` markers.** The first 2.14.1 command to open the
   library runs a one-off migration that changes every `[Instrumental]` lyric to
   an empty string plus a `lyrics_instrumental` flag. After that the tracks look
   lyric-less and `beet lyrics` fetches them again on every run. To stop that,
   record the migration as done BEFORE upgrading, with beets not running:

   ```sh
   python3 -c "import sqlite3; c = sqlite3.connect('/home/debian/beets/library.db'); \
   c.execute(\"INSERT OR IGNORE INTO migrations(name, table_name) VALUES \
   ('instrumental_lyrics_in_flex_field', 'items')\"); c.commit()"
   ```

   If the migration already ran, this puts the markers back on exactly the
   tracks it emptied:

   ```sh
   python3 -c "import sqlite3; c = sqlite3.connect('/home/debian/beets/library.db'); \
   print(c.execute(\"UPDATE items SET lyrics = '[Instrumental]' WHERE \
   (lyrics IS NULL OR lyrics = '') AND id IN (SELECT entity_id FROM \
   item_attributes WHERE key = 'lyrics_instrumental' AND value = '1')\").rowcount); \
   c.commit()"
   ```

   Both only change the database; the files' tags were never touched.

2. **Check free disk space.** Before each migration the first command writes a
   full copy of the database next to it (`library.db-before-*.bak`, one per
   migration still to run). Delete them once the library looks right.

3. **Upgrade and run one short command first**, e.g. `beet stats`, so the
   migrations happen then and not at the start of a long import.

4. **Config** (`lyrics:` section): `sources` must say `lrclib`, not `irclib`,
   or lyrics does nothing. Add `proxy: http://100.64.10.14:3128` to send every
   lyrics request through the rotator. Genius uses it too unless
   `genius_proxy` is set.

## Deploying `discard_weak`

`discard_weak` deletes downloaded audio. Read this whole section before enabling
it anywhere.

It decides on `import_task_choice` and acts on `cli_exit`. Deciding on
`import_task_choice` excludes duplicates structurally — beets resolves those
*after* that event, so a to-be-duplicate still carries `APPLY` at that moment and
the plugin only ever considers tasks already flagged `SKIP`. Acting on `cli_exit`
keeps disposal out of the import pipeline and gives the safe failure mode: kill
the `beet` process and `cli_exit` never runs, so every album parks as it would
have.

### On Soularr (the supported deployment)

The file is already in the image at `/app/beets/pluginpath/discard_weak.py`, and
`beets/config.yaml` already carries the `pluginpath:` and `plugins:` entries. **Do
not write a `discard_weak:` block into `/data/beets/config.yaml`.** That file is
seeded once and never reconciled, so a policy written there is absent on every
existing deploy and, worse, keeps applying stale values after you change your
mind. Soularr generates the block into the run-time overlay on every import from
`config.ini`:

| `config.ini` key (`[Import]`) | Default | What it does |
|---|---|---|
| `discard_weak_matches` | `False` | Master switch. Off means no `discard_weak:` block is emitted at all. |
| `discard_dir` | `/discarded` | Where discards are filed. **Required** unless `delete_discards` is on — with neither set, startup refuses to discard rather than silently deleting. Needs its own volume mount, on the same mount as the others. |
| `delete_discards` | `False` | Delete outright instead of filing. |
| `discard_max_distance` | `0.85` | Discard when the best candidate is *worse* than this beets distance (0.0 is perfect). |
| `discard_track_count` | `True` | Discard albums beets rejected on track count. |
| `discard_no_candidates` | `False` | Discard albums beets found **no** candidate for. Leave it off. |
| `discard_dry_run` | `False` | Decide and log; dispose of nothing. |
| `discard_retention_days` | `14` | How long a discard survives in `discard_dir`. Counted from disposal, not download — each discard carries a `.discarded-at` stamp the reaper ages it by. `0` disables the sweep. |

Roll it out in this order, not all at once:

1. Land it off. Nothing changes.
2. `discard_weak_matches = True` **and `discard_dry_run = True`**. Every decision
   is written to `<beets_config_dir>/discarded.log` with a `would-` prefix and
   nothing is disposed of. Run `python -m soularr.review --summary` and read those
   lines against your real review queue. **This is the step that validates
   `discard_max_distance`** — 0.85 was chosen conservatively, never measured.
3. Turn the dry run off. `discard_dir` plus `discard_retention_days` is the safety
   net: a bad threshold is recoverable for that window rather than permanent.

**Do not set `discard_max_distance` near `match.strong_rec_thresh`** (0.18 in
`beets/config.yaml`). `import.quiet` applies a match only on a strong
recommendation, so *every* album that parks already scores about 0.18 or worse; a
threshold anywhere near it discards the entire review queue.

**Leave `discard_no_candidates` off.** A MusicBrainz outage, or a mirror shedding
load, produces that verdict for *every* album in a cycle — turning it on lets an
upstream outage delete a whole cycle's downloads. The loader warns when you enable
it.

### Reading what it did

- `<beets config dir>/discarded.log` — one `<tag> <path>` line per disposal,
  deliberately the shape of beets' own `-l` import log, so Soularr's offset-scoped
  reader applies to it unchanged. Tags: `track_count`, `distance`,
  `no_candidates`, each with a `would-` twin under the dry run.
- The log is the **only** signal that separates a discarded album from an imported
  one — both leave staging empty. So an unwritable `discarded.log` disposes of
  nothing at all and parks every album instead; if you see that warning, fix the
  permissions rather than ignoring it.
- `python -m soularr.review --summary` counts both the live and the `would-` tags.
- Each disposed folder in `discard_dir` holds a `.discarded-at` file with the
  timestamp it landed. Leave it there: `shutil.move` preserves the album's own
  mtimes, and that stamp is the only thing making the retention window measure
  time-since-disposal instead of time-since-download.

### What it refuses to do

Two rails, both failing closed, plus a per-album veto:

1. **Never a path inside beets' own `directory`.** A re-import, an `mbsync` fixup
   or a library rebuild hands beets paths that are already in the library, and
   those can still park on track count. This rail is what stops `track_count:
   discard` deleting the library itself.
2. **Only paths inside `sources`.** Soularr sets this to the slskd *download* dir
   alone — never `beets_staging_dir`, which is where beets files albums it
   imported *successfully* and which would make finished albums eligible for
   deletion. An empty `sources` makes nothing eligible, so the plugin is inert
   until deliberately pointed at something.
3. **A `.no-discard` file** in an album folder exempts it. The check walks up to
   the source root, because beets builds its tasks from what it finds *below* the
   path it was handed — a staged album with one audio-bearing subfolder yields a
   task pointing at the subfolder, and checking only that would miss a sentinel
   written at the album root. Soularr uses this to protect partially-imported
   albums. A folder that cannot be inspected counts as exempt.

### On the music server

**Don't.** The server's beets imports *into* `/mnt/data/music`, which is its
`directory`, so rail 1 makes the plugin inert there by design — and the way to
make it not inert is to point `sources` at a directory outside the library, which
on this box means aiming a deletion tool at whatever you were about to import by
hand. The plugin exists for Soularr's unattended `beet import -q`, where nobody is
watching the parked queue grow; the server's imports are interactive, and the
answer to a bad match there is to answer the prompt.

If you ever do need it there, it is the same file and the same two steps as the
lyrics fork: copy `soularr/beets/pluginpath/discard_weak.py` into a `pluginpath`
directory and add `discard_weak` to `plugins:`. Note the server config currently
has **no `pluginpath:` key at all** — you would be adding one. Then write the
`discard_weak:` block into `config.yaml` by hand (there is no overlay outside
Soularr), keep `dry_run: yes` until `discarded.log` reads the way you expect, and
set `dest:` to a real directory — an empty `dest` means delete outright, and the
server has no reaper to sweep it.

## Deploying and reading `beettiming`

Answers "where did that import actually spend its time?" for a `beet import` that
takes hours. Two files: `beettiming.py` is the plugin that records, and
`beettiming_report.py` is a standard-library-only script that reads the recording
back — it runs anywhere you can copy the file to, including here rather than on
the server.

**It is diagnostics, plus exactly one behaviour change.** Every `requests` call
made with no timeout — or a `None` part, which is what python3-discogs-client
passes — gets `http_timeout`, default `(10, 30)` seconds. Without it a stalled TLS
handshake blocks the metadata lookup and therefore the whole import, forever
(`docs/handoff-beets-hang.md`). A timed-out source just returns no candidates for
that album and the import goes on. Nothing else about matching, tagging or file
handling changes, and a typo in `http_timeout` falls back to `[10, 30]` with a
warning rather than switching the protection off.

### Deploying

1. Copy `beettiming.py` into the install's `pluginpath` directory. On the music
   server that is `/home/debian/beets/plugins` — the same directory the patched
   `lyrics.py` moved into, so a beets reinstall cannot wipe either. A `pluginpath`
   copy takes precedence over the venv copy.
2. Add it to the config:

   ```yaml
   pluginpath: [/home/debian/beets/plugins]
   plugins: duplicates fetchart embedart musicbrainz deezer discogs missing mbsync lyrics beettiming
   beettiming:
     path: /home/debian/beets/beettiming.jsonl
   ```

3. Check it loaded: `beet version` lists `beettiming`. Then run `beet ls` — it must
   **not** create the `.jsonl`. The writer opens lazily precisely so a read-only
   command leaves no file behind; one appearing there means something is recording
   that you did not intend to profile.
4. Run the import normally. Copy the `.jsonl` (and `.jsonl.1` if it rotated) back
   here and run the report.

Listing order in `plugins:` does not matter — it installs on `pluginload`, after
every other plugin exists to be wrapped, and each hook is installed inside its own
`try`, so one that a future beets renames costs that span kind and nothing else.
It is written for beets 2.12.0 and verified on 2.14.1.

To profile a **Soularr** stack instead, put `beettiming.py` in
`soularr/beets/pluginpath/` (the Dockerfile copies `beets/` whole, so no COPY-list
change is needed) and add `beettiming` to each stack's **persisted**
`/data/beets/config.yaml` — not the image copy, which is seeded once and never
reconciled. It then writes `/data/beets/beettiming.jsonl`. Not done on any stack
yet.

| `beettiming:` key | Default | What it does |
|---|---|---|
| `path` | `<beets config dir>/beettiming.jsonl` | Where spans are written, one JSON object per line. |
| `max_bytes` | `200MB` | Rotation ceiling, checked at **start-up only**, keeping one older generation as `<path>.1`. Start-up only so a single run always lands in a single file. Budget about 25KB per album. |
| `http_timeout` | `[10, 30]` | `(connect, read)` seconds for requests calls that set none. `null` disables the guard. Raise the *read* half, not connect, if slow-but-working servers start timing out. |

### Reading the report

```sh
python beettiming_report.py beettiming.jsonl [more.jsonl ...] [--run ID] [--top N]
```

**Every** beet command writes to the file, not just `import`, and each process gets
its own `run` id — so a stray `beet fetchart` appears as its own section. The
report prints one section per run; use `--run` to pin one.

Read the sections in order, because each one tells you where to look next:

1. **Pipeline stages.** With `threaded: yes` the importer is a pipeline — each
   stage has its own thread and album N+1's lookup overlaps album N's file work.
   **Stage times do not add up to wall time, so never sum them.** The stage whose
   busy time is nearest 100% of wall is the bottleneck; speeding up any other one
   buys nothing.
2. **Metadata sources**, if `lookup` is the bottleneck. beets runs the sources
   *concurrently*, so an album's lookup costs its slowest source, not their sum —
   which is why the report prints "slowest source per album" and what dropping
   that one source alone would save. It also prints which source actually supplied
   the winning candidate, which is the other half of that decision.
3. **HTTP by host.** `ms` includes client-side rate-limit sleeps; `wire` is time
   inside the transport. A large gap between them is throttling, not a slow
   server — and the rate-limit headers the sources returned (Discogs' remaining
   budget, MusicBrainz's `x-ratelimit-*`, `Retry-After`) are summarised below it.
   Streamed response bodies (fetchart's cover downloads) are counted separately
   because they are read *after* the call returns.
4. **Listeners, per-file work and image work** — if `files` is the bottleneck, this
   is where move vs. tag write vs. embedart/scrub separate out. ImageMagick runs a
   subprocess per call, so `image` rows on that backend are worth a look.
5. **The slowest albums end to end**, then any spans that raised.

Two traps worth knowing before you draw a conclusion:

- **`choose` in an interactive run includes the time you spent at the prompt.**
  The report says so when the run was not `-q`, but it is still the easiest number
  in the output to misread as beets being slow.
- **Anything outside every span is invisible** — start-up, `read_tasks` file
  reading, pure-Python CPU inside a plugin. Its only signature is every pipeline
  stage sitting well below 100% of wall time. That is the point to reach for
  py-spy instead.

Each record carries `self_ms` (its own time minus its children's on the same
thread) and `parent`, so nested spans are never double-counted; the full record
schema, the known gaps in coverage, and the throughput questions this was built to
answer are in `docs/handoff-2026-09-18-beets-side-throughput.md`.

## Running `autotag.sh` automatically

`autotag.sh` moves PN uploads into the inbox, genre-tags them and imports them.
`systemd/autotag.timer` checks every 15 minutes, and `autotag-gate.sh` (the
service's `ExecCondition=`) decides whether the check becomes a run:

- **run** once `AUTOTAG_THRESHOLD_GB` GiB (default 50) is waiting in the upload
  directory, not counting what the last run left there — folders still being
  uploaded, files rclone could not move (a full disk, a permission), which
  would otherwise start a run on every tick; they move with the next batch — or once a file has waited `AUTOTAG_MAX_WAIT_H` hours (default 24,
  `0` = off) *and* no run has started for as long — so a file rclone can never
  move does not start a run on every tick;
- **skip** otherwise, or while a run (timer or by hand) holds the lock. A skip
  is not a failure; a malformed setting exits 255 and marks the unit failed.

Runs never overlap: ticks during a run queue a single extra check, which runs
the gate as soon as that run ends. Only the upload directory is measured, not
the inbox — albums beets skipped stay there for good and would otherwise
re-trigger runs. `.pn-ship+...` folders (albums still being uploaded) are
excluded from both the measurement and the rclone move.

A ship that could not use its `.pn-ship+` temp writes straight into the album
folder, so `autotag.sh` also leaves an `Artist/Album` folder in the upload
directory for the next run while it holds a WinSCP `.filepart` or any file that
arrived in the last `AUTOTAG_SETTLE_MIN` minutes (default 10). A multi-disc
album waits whole. The run log lists what it left, under "still being uploaded".

### Installing

The scripts live in `/home/debian/import_tracks/scripts/` on the music server
(`autotag.sh`, `autotag-gate.sh`, `autotag-ctl.sh`, `scrub-pn-tag.py`); the units'
`WorkingDirectory=`, `ExecCondition=` and `ExecStart=` point there, and run logs
land there too.

    D=/home/debian/import_tracks/scripts
    sudo install -m 0755 autotag.sh autotag-gate.sh autotag-ctl.sh $D/
    sudo install -m 0644 systemd/autotag.service systemd/autotag.timer /etc/systemd/system/
    sudo install -m 0644 systemd/autotag.default /etc/default/autotag
    sudo systemctl daemon-reload
    sudo systemctl enable --now autotag.timer

Thresholds live in `/etc/default/autotag` and are re-read on every start — no
reload needed.

### Pausing it for manual review

Some albums beets will not import stay in the inbox for review. To review and
clean up without a timer run starting underneath you:

    sudo $D/autotag-ctl.sh stop <reason-optional>   # safe mid-run: the run finishes,
                                                    # then no new run starts
    $D/autotag-ctl.sh status                        # stopped? running? next check?
    sudo $D/autotag-ctl.sh start                    # resume, and check straight away

The reason is free text that `status` and the gate's log line show, e.g.
`stop reviewing skips`; leave it out and they show "no reason given". Unlike
`systemctl stop autotag`, `stop` never interrupts a run in progress.

The stop is a file (`/var/lib/autotag/hold`), so it survives a reboot. Every
tick while stopped logs `stopped since ... - skip`, and a run that ends while
stopped says so on its last line. It only pauses the timer: a manual
`autotag.sh` still runs. `start` runs a gate check at once, so a backlog that
built up in the meantime starts importing then rather than at the next quarter
hour. It is still gated: under the threshold, nothing runs until one of the
rules says so.

### Operating it

    systemctl list-timers autotag.timer          # next check
    journalctl -u autotag -o cat | grep gate     # every decision, with the numbers
    journalctl -u autotag -f                     # follow a run
    sudo systemctl start --no-block autotag      # check now (still gated);
                                                 # without --no-block it waits out the run
    sudo $D/autotag.sh                           # run now, ungated
    sudo systemctl stop autotag                  # SIGTERM the run in progress
    sudo systemctl disable --now autotag.timer   # back to manual only

A manual `autotag.sh` takes the same lock, so it and the timer cannot run
together, and it counts as the last run for both rules. It logs next to itself
(`run-*.log`, `skipped.log`) whatever directory you start it from.
