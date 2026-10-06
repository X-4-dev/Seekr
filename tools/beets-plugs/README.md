# beets plugins

Every beets plugin in the repo lives here, for two deploy targets:

- **Soularr's image.** `soularr/Dockerfile` copies the plugins Soularr enables
  (`discard_weak`, `filenametracks`, `indexedpaths`, `lyrics`, `soularr_verdict`)
  into `/app/beets/pluginpath/` by name. This directory is outside Soularr's build
  context, so builds pass it as the named context `beets-plugs`
  (`build_soularr.sh` and `test-environment/docker-compose.yml` do). A plugin
  added to `soularr/beets/config.yaml`'s `plugins:` must also be added to that
  `COPY` line; `soularr/tests/test_beets_verdict.py` fails if it isn't.
- **The music server's own beets install.** Deploy by copying into the install's
  `pluginpath` directory and listing them in `plugins:`.

- `lyrics.py`: the lyrics fork, used by both (Soularr fetches lyrics as each album
  imports so they arrive in the tags). Fork of beets' lyrics plugin (upstream
  2.14.1): adds threaded
  `beet lyrics -t N`, a skip file (`-s`; only `not_found` items, so `failed`
  ones are retried; `--skip-file ''` ignores a configured one for a run,
  `--reset-skips` clears it), a write-error log (`-e`, or `lyrics.error_log`), a
  per-item
  log (`--log-file`, or `lyrics.log_file`: one TSV row per item with time,
  status, source, item id, path, URL, detail; appended, header written once.
  Imports log there too, each row's detail starting `at import`; the skip file
  and error log stay `beet lyrics`-only.
  Status is `found`, `instrumental`, `not_found` (every source answered
  "none"), `failed` (not found while a source errored, ran out of time, was
  cooling down or could not be asked: Genius pausing itself, no usable key;
  found but the tag write failed; or any other error on that item, which no
  longer stops the run; `detail` says which, credentials masked, capped at 300
  chars), `rewritten`, `present` or `kept_synced` (with a source: unsynced
  lyrics found and not stored over synced ones). When a source answered,
  `detail` starts with what it matched, e.g. `matched Radiohead - Creep (238s)
  via ytmusic` (the provider is lrcmux's), to audit against the item's tags. A
  failed tag write sets `lyrics_write_failed`; the next `beet lyrics -w`
  picks those items up and writes the stored lyrics without refetching
  (`rewritten`)), a per-backend
  circuit breaker, multi-key Genius, the `proxy` option, and keeps instrumentals
  as `[Instrumental]`. The three file options take `~`. `beet lyrics` refuses to
  run with no usable source (a typo in `sources` used to mark every track
  `not_found`), and on the threaded path commits about once a second rather
  than once per track. It shadows the bundled plugin, so it must be in
  `pluginpath`. Tests: `tests/test_beets_lyrics.py` (run with the repo `.venv`).

  How it decides a source's answer is the track (2026-10-01): every source's
  artist and title must be within `dist_thresh`, where the artist may be just
  the main artist of "A & B" / "A feat. B". lrcmux is asked for its `json`
  format, which names the track it resolved the query to, so its answers are
  checked on name and on length (within 5%) like LRCLib's; lrcmux's own
  "instrumental" is not trusted alone (it calls Sigur Rós' "Hoppípolla" one).
  An instrumental version ("Song (Instrumental)", "(Inst.)", "(Instr.)",
  "(Off Vocal)", "(track - no vocal)", "(without vocals)")
  is searched only under that title and takes only an explicit instrumental
  answer, never lyrics: LRCLib's entries for such versions often carry the
  vocal song's lyrics at the same length. A song never takes an answer for
  its instrumental version, and on LRCLib an entry with lyrics beats one
  flagged instrumental. A title written in two scripts ("Through the Night
  (밤편지)") matches on either half. With `proxy` set, local hosts (loopback,
  private and tailnet IPs, names without a dot or ending `.lan`/`.local`/
  `.internal`/`.ts.net`) are still asked directly, so a local LRCLIB mirror
  works alongside the rotator, and so are the hosts in `no_proxy` (a list, or
  comma-separated: names, each covering its subdomains, IPs, CIDR ranges, `*`)
  and in the `NO_PROXY` environment variable. `no_proxy: [lrclib.net]` sends
  lrclib.net direct (it limits no IP; 40 ms vs 120 ms median, measured) while
  lrcmux stays on the rotator. Genius has its own `genius_proxy` instead.

  Every source's text is cleaned before it is stored (2026-10-01 live run):
  Windows line endings, LRC ID tags (`[ti:...]`), credit and file-info lines
  above the lyrics ("Artist: ...", KuGou's "作词 : ..."), a "<title> Lyrics"
  heading, Genius' look-alike watermark characters (Cyrillic letters inside
  Latin words, odd spaces) and, unless `synced: yes`, LRC timestamps. A text
  with nothing left (an instrumental that came back as "Artist: Daft Punk /
  Title: Motherboard") is no answer, and the next source is asked. A Genius
  song page that errors (5xx, or any 4xx but 404) makes the track `failed`
  rather than "no lyrics". A Genius thread that keeps finding only refusing
  exits stops rotating for 10 minutes but still asks once per track; the
  first answer ends that pause.

  lrclib.net (and a mirror, same code) sheds load: `503` with `Retry-After:
  1`, for every client and exit alike, on 1% to 34% of requests depending on
  the hour (measured 2026-10-01). Such an answer is waited out on the same
  connection, also when proxied, and gets 6 retries of its own on top of the
  usual 3. Retrying at once on a new exit instead failed 6 of 690 tracks at
  20% shed; waiting failed 0 of 2,690 at 20-28%. Holding every thread back
  after one 503 shed no less and ran 60% slower, so it is not done.

  Source order matters for instrumentals: lrcmux's KuGou upstream returns
  some song's lyrics for instrumental recordings (Miles Davis "Blue Room",
  "Chance It"), where LRCLib flags them instrumental. Measured: KuGou agreed
  with LRCLib or Genius on 142 of 150 tracks, and 5 of its 8 misses were
  instrumentals LRCLib flagged. Put `lrclib` before `lrcmux`, or exclude it
  with `lrcmux: {sources: ["!kugou"]}`.
- `soularr_verdict.py`: Soularr only. Records one JSON line per album beets
  decides on, for `import-missing --summary`. Tests:
  `soularr/tests/test_beets_verdict.py`.
- `discard_weak.py`: moves (or deletes) albums beets could not usefully match
  instead of leaving them parked. Used by both. See
  [Deploying `discard_weak`](#deploying-discard_weak) below — Soularr configures
  it from `config.ini`, the music server by hand. Tests:
  `soularr/tests/test_discard_weak.py` and
  `soularr/tests/test_discard_weak_real_import.py`.
- `beettiming.py` / `beettiming_report.py`: import profiler, and the request
  timeout guard that stops a stalled TLS handshake hanging an import forever. See
  [Deploying and reading `beettiming`](#deploying-and-reading-beettiming) below.
  Tests: `tests/test_beettiming.py`.
- `indexedpaths.py`: stops beets doing a full scan of the library for every path
  lookup, including one per track it imports, which beettiming measured as the
  import bottleneck (1.8s per track on the music server). Used by both. See
  [Deploying `indexedpaths`](#deploying-indexedpaths) below.
  Tests: `tests/test_beets_indexedpaths.py`.
- `discogspacer.py`: keeps beets' Discogs requests inside Discogs' 60-a-minute
  limit instead of hitting it and sitting in discogs_client's backoff, which
  beettiming measured at 30% of an import's wall time. See
  [Deploying `discogspacer`](#deploying-discogspacer) below.
  Tests: `tests/test_beets_discogspacer.py`.
- `filenametracks.py`: fills in missing track numbers and titles from filenames,
  so beets stops swapping untagged tracks of similar length. Used by both. See
  [Deploying `filenametracks`](#deploying-filenametracks) below.
  Tests: `tests/test_beets_filenametracks.py`.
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
   or lyrics does nothing (`beet lyrics` now refuses to run with no usable
   source, and warns about unknown names). Add `proxy: http://100.64.10.14:3128`
   to send every lyrics request through the rotator. Genius uses it too unless
   `genius_proxy` is set. A local LRCLIB mirror (`lrclib.url`) is reached
   directly even then.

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

### On Soularr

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
| `discard_path_check` | `False` | The path check (below): `path_check` in the plugin block. |
| `discard_path_check_dry_run` | `True` | Log the path check's changes only; every other class keeps acting. On by default; `False` lets the check act. |
| `discard_path_min_similarity` | `0.8` | Album-title score a candidate needs to match the folder. |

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
  `no_candidates`, `path_mismatch`, `incomplete_match`, each with a `would-` twin under the dry run,
  plus `spare` / `would-spare` for an album the path check kept (it parks; it
  is not a disposal).
- The log is the **only** signal that separates a discarded album from an imported
  one — both leave staging empty. So an unwritable `discarded.log` disposes of
  nothing at all and parks every album instead; if you see that warning, fix the
  permissions rather than ignoring it.
- `python -m soularr.review --summary` counts both the live and the `would-` tags.
- Each disposed folder in `discard_dir` holds a `.discarded-at` file with the
  timestamp it landed. Leave it there: `shutil.move` preserves the album's own
  mtimes, and that stamp is the only thing making the retention window measure
  time-since-disposal instead of time-since-download.

### The path check

Off unless `path_check: yes`. It compares every candidate's artist and album
with the album's **folder path below its source root** — never with the tags
beets read from the files — and changes the policy's answer in three ways only:

- **`path_mismatch`**: the policy parks the album and **no** candidate matches
  the folder. Discarded, whatever the distance.
- **`incomplete_match`**: the policy parks the album, and the only candidates
  that match the folder are missing tracks — the right release, a download that
  does not hold all of it (unreadable or absent files). Discarded, but only under
  `track_count: discard`. One complete matching candidate, or one candidate the
  check cannot read, keeps the album instead. Unmatched files are not missing
  tracks.
- **`spare`**: the `distance` class would discard it and a candidate **does**
  match. It parks for review instead. `track_count` discards are never spared.

A candidate matches when one of its artist names (`artist`, `artist_credit`,
`artist_sort`, each of `artists`/`artists_credit`/`artists_sort`) is a
case-insensitive substring of that path — or, failing that, a stretch of the
path scores at least `path_min_similarity` against the name, with a character
or so of give in the stretch's length (`P!nk` matches `Pink`, `Ke$ha` matches
`Kesha`; under five characters the stretch may not be shorter than the name, so
`Blur` does not match `Blue`) — and its album title scores at least
`path_min_similarity` (default 0.8) against it. Both sides are folded first:
accents via unidecode, `&` read as `and`, `Vol.`/`Pt.` spelled out, and every
character but letters and digits removed — so `AC/DC`, `AC-DC` and `ACDC` agree.
The title is scored against the stretch of the path it lines up with, so a year
or `[FLAC]` costs nothing, and its bracketed parts are optional. "Various
Artists" never counts against a candidate. Where it cannot tell — no
candidates, or a name that folds to nothing — it changes nothing.

**Its own dry run.** `path_check_dry_run: yes` logs `would-path_mismatch`,
`would-incomplete_match` and `would-spare` and acts on none, while every other class goes on disposing as
configured. The master `dry_run` still covers everything. It is **on by
default** (unlike `dry_run`), so a config that adds only `path_check: yes`
previews the check; write `path_check_dry_run: no` to let it act.

**What the folder names have to be for it to be right.** Only the part below
the source root is read, because the root's own name is not the album's
(`uploaded_music` would make an artist called "Music" match everything). On
Soularr the folder is built from the wanted record, so it is reliable. On the
music server it is whatever the uploader called it: `Artist/Album/` and
`Artist - Album/` both work, but an album folder that names neither the artist
nor the title (`CD1/`, `Unknown Album/`, a catalogue number) disagrees with
every candidate and **will be discarded**. Known blind spot on both: a folder
title that is only *part* of the MusicBrainz title ("2001" vs "The Chronic
2001") scores low. A short or prefix title ("Kid A" vs "Kid A Mnesia") matches,
which only ever keeps an album.

### What it refuses to do

Three rules, all failing closed, plus a per-album veto. Anything they refuse
stays where it is and parks as usual:

1. **Never a path inside beets' own `directory`.** A re-import, an `mbsync` fixup
   or a library rebuild hands beets paths that are already in the library, and
   those can still park on track count. This rail is what stops `track_count:
   discard` deleting the library itself.
2. **Only paths strictly below one of `sources`, never a source itself.** Soularr
   sets this to the slskd *download* dir alone — never `beets_staging_dir`, which
   is where beets files albums it imported *successfully* and which would make
   finished albums eligible for deletion. An empty `sources` makes nothing
   eligible, so the plugin is inert until deliberately pointed at something.
   The source itself is refused because beets makes a task of *any* folder with
   audio directly in it, including the one it was handed: `beet import <inbox>`
   with loose tracks at the top of the inbox gives a task whose path *is* the
   inbox.
3. **Never a folder with another possible album below it.** For the same reason
   an `Artist/` folder with a loose track in it is its own task, separate from
   `Artist/Album/`. Disposing of `Artist/` would take `Artist/Album/` with it —
   parked, never logged. So at disposal time a folder is refused when any
   subfolder, at any depth, holds a file that is not known to be non-audio
   (images, pdf, txt/nfo/log/cue, playlists, checksums, `Thumbs.db`). The list
   is of what is *safe*, because beets identifies audio by content, not
   extension; an unrecognised file counts as audio. Albums with `Artwork/` or
   `Scans/` subfolders are still discarded, and so is an `Artist/` folder whose
   other albums beets imported, since it leaves only empty folders behind. The
   dry run applies this too, and each refusal is a `WARNING` in beets' output.
   Before this rule (measured 2026-09-24 on the server's inbox layout) a loose
   track at the top of the inbox moved the whole inbox into `dest`.
4. **A `.no-discard` file** in an album folder exempts it. The check walks up to
   the source root, because beets builds its tasks from what it finds *below* the
   path it was handed — a staged album with one audio-bearing subfolder yields a
   task pointing at the subfolder, and checking only that would miss a sentinel
   written at the album root. Soularr uses this to protect partially-imported
   albums. A folder that cannot be inspected counts as exempt.

### On the music server

`autotag.sh` runs `beet import --quiet` over the inbox (`/mnt/data/uploaded_music`)
unattended from a timer, so albums beets skips pile up there with nobody
answering a prompt — the case the plugin was built for. The inbox is outside the
library (`/mnt/data/music`), so rail 1 does not get in the way; `sources` points
the plugin at the inbox and nothing else.

**Before you enable it, know what it will not clean up:**

- **Duplicates.** beets decides an album is a duplicate *after* the event the
  plugin decides on, so duplicates always park (see the top of this section).
  If most of what stays in the inbox is duplicates, this plugin will not help.
  See what the leftovers actually are first:

      awk '{print $1}' /home/debian/import_tracks/scripts/skipped.log | sort | uniq -c

- **Multi-disc albums** (`Album/CD1`, `Album/CD2`): beets imports them as one task
  with two paths, which the plugin leaves alone.
- **Albums whose folder holds another possible album** (rules 2 and 3 above):
  loose tracks at the top of the inbox, or an `Artist/` folder with loose tracks
  next to a parked album.

**And what `track_count: discard` costs here.** A ship that could not use its
`.pn-ship+` temp can still have half an album moved in (the settle guard narrows
that window but does not close it). Today that half parks in the inbox, the next
run's rclone move adds the rest to the same folder, and the whole album imports.
With `track_count: discard` the first half goes to `dest` instead, and the second
half follows a run later as `Album (2)`. So start with `track_count: park` and
decide from the dry run's `would-` lines.

**Install:**

1. Copy the plugin into a new `pluginpath` directory — the server config has
   **no `pluginpath:` key yet**, so this creates one:

       install -d -o debian -g debian /home/debian/beets/plugins
       install -o debian -g debian -m 0644 discard_weak.py /home/debian/beets/plugins/

2. Add to `/home/debian/.config/beets/config.yaml` (there is no overlay outside
   Soularr, so the block goes in by hand):

   ```yaml
   pluginpath: [/home/debian/beets/plugins]
   plugins: duplicates fetchart embedart musicbrainz deezer discogs missing mbsync lyrics discard_weak

   discard_weak:
       enabled: yes
       sources: [/mnt/data/uploaded_music]
       dest: /mnt/data/discarded
       log: /home/debian/import_tracks/scripts/discarded.log
       track_count: park       # see above; revisit after the dry run
       no_candidates: park     # keep: an MB mirror outage would discard a whole run
       max_distance: 0.85      # never measured; the server's strong_rec_thresh is 0.2
       dry_run: yes
       path_check: yes         # see "The path check": depends on folder names
       path_check_dry_run: yes # keep until the would-path_mismatch lines look right
       path_min_similarity: 0.8
       relabel_import_log: yes # beets' `skip` line in skipped.log -> discarded-<class>
   ```

   `relabel_import_log` matters because beets writes `skip <path>` into
   `skipped.log` (autotag.sh's `-l`) *before* the plugin sees the album, so
   without it every album the plugin disposes of is still listed there as a
   skip, and whatever works through `skipped.log` chases a folder that is
   gone. With it on, the plugin rewrites that line to
   `discarded-<class> <path>` at the end of the run, for real disposals only
   (a dry run leaves the album in the inbox, so `skip` stays true). The
   plugin's own `discarded.log` is unchanged. Soularr leaves it off.

   `dest` must be outside the inbox (the next import would pick the albums up
   again) and outside `/mnt/data/music` (Seekr and Navidrome scan it). Keep it on
   `/mnt/data` so a discard is a rename, not a copy. **Always set it:** an empty
   `dest` deletes outright.

3. Check it loaded, as the music user:

       beet version                         # lists discard_weak
       beet config | grep -A8 discard_weak  # your block, as beets reads it

4. Let the timer run a few times. The dry run's only evidence is the `would-*`
   lines in `discarded.log`; beets drops the plugin's info lines without `-v`,
   which `autotag.sh` does not pass. `autotag.sh` prints each run's verdicts and
   a "would have discarded" count, and the albums are still in the inbox for you
   to compare.
5. Set `dry_run: no`. It takes effect from the next import. To keep one album in
   the inbox whatever the verdict: `touch '<album folder>/.no-discard'`.

**Reading it afterwards.** `autotag.sh` reads `log` and `dest` from the beets
config, so there is nothing to set on its side. Each run's summary gets a
`discarded` row: albums counted from the log's new lines, tracks and bytes
measured from what arrived in `dest`. Those come off the `imported` row, which
used to count every album that left the inbox. Under a delete-outright `dest`
only the album count comes off.

In `dest` an album keeps only its own folder name: `Artist/Greatest Hits` lands
as `Greatest Hits`, a second one as `Greatest Hits (2)`. The full original path
is the album's line in `discarded.log`. Nothing sweeps `dest` on the server (no
Soularr reaper); every folder carries a `.discarded-at` stamp, so when you want
a sweep, age by that file, not by the album's own mtimes.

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

To profile a **Soularr** stack instead, add `beettiming.py` to the
`COPY --from=beets-plugs` list in `soularr/Dockerfile`, rebuild, and add
`beettiming` to each stack's **persisted**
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

## Deploying `indexedpaths`

Before adding an album, beets looks up each track's path in the library, to find
a track it is replacing (`ImportTask.record_replaced`). Its SQL,
`(path = ?) || (substr(path, 1, ?) = ?)`, cannot use an index, so every track
costs a full scan of `items`, twice, while holding beets' only database lock.
Every file move stores the item and waits for that lock.

The beettiming recordings of 2026-09-22..25 (9 quiet runs, ~7,700 albums) showed:

- `library_add` at 1.8s per track, ~18s per album, busy 94% of a 13h run;
- 98.8% of slow moves ending within 0.25s of a `library_add` ending (1.4% for
  random moments): the moves were waiting for the lock, not doing I/O;
- the metadata lookup (Deezer and Discogs included) busy only 31% of the time.

On a 720k-item copy of the library the query takes 1.5–2.2s; the rewritten one
takes 0.05ms and returns the same rows.

The plugin rewrites beets' `PathQuery` SQL to the same meaning (the path itself,
or anything under `path/`) in a form SQLite can answer from an index, and creates
`idx_items_path` whenever the library opens. Every path lookup benefits: the
importer's, `beet ls/rm/move path:...`, and other plugins'. On a case-insensitive
filesystem it keeps beets' own query. Tested on beets 2.12.0 (this server) and
2.14.1 (Soularr's pin), including a real import-then-reimport compared row for row
with plain beets.

The Soularr stacks import against copies of this library, so they had the same
per-track scan. Their image ships the plugin and loads it; see Soularr's README.

1. Copy `indexedpaths.py` into `/home/debian/beets/plugins`.
2. Add `indexedpaths` to `plugins:` (order does not matter).
3. Run `beet version` once, with no import running: it lists `indexedpaths` and
   builds the index if the library lacks one. That takes seconds on 720k items and
   holds the database write lock while it runs. An existing index on `path` is
   reused whatever its name. If the build fails (read-only library, lock held too
   long) beets logs a warning and carries on without the index.
4. Import as usual. `library_add` in the beettiming report should drop from
   ~18s to well under 1s per album. The expected bottleneck after that is the
   metadata lookup (~5.7s per album), then fetchart. That is when Deezer's and
   Discogs' `search_limit` start to matter.

## Deploying `filenametracks`

When a download's tags have no track number and no title, beets tells the tracks
apart by length alone. `match.track_length_grace` (10s) makes any closer pair an
exact tie, and beets hands ties out in file order: Maria McKee - High Dive
(2026-09-28) was identified correctly and imported with 8 of 14 tracks swapped in
pairs, every pair within 10s.

beets' `fromfilename` reads `01 - Title.flac`, but not
`Artist - Album - 01 - Title.flac`. It reads that as artist - title - tag, gives
up because the "tag" differs per file, and sets each title to the whole filename
with no track number. The tracks land right, but the album scores 51.5% instead of
82.4% (measured in the tests), low enough to be skipped.

The plugin finds the track number column shared by every filename in the album,
after identical leading text (nothing, or `Artist - Album - `), and also reads
`01. Title`, `01_Title`, `(01) Title` and disc-track `1-03 Title`. It fills only a
track number of 0 and an empty title, or a title that is the whole filename. If any
filename does not fit, or two files in one folder share a number, it changes
nothing. It never raises into an import. Tested on beets 2.12.0 (this server) and
2.14.1 (Soularr's pin), including a real import of the High Dive case.

1. Copy `filenametracks.py` into `/home/debian/beets/plugins`.
2. Add `filenametracks` to `plugins:` **before `fromfilename`**. Both run as each
   album starts, in list order. Listed first, `filenametracks` fills the titles and
   `fromfilename` leaves them alone. Listed after, it still fills the track
   numbers and replaces whole-filename titles, but keeps any other title
   `fromfilename` read (for `Artist - 01 Title` that is `01 Title`).
3. `beet version` should list `filenametracks`. During an import, a verbose run
   (`beet -v import`) logs `filenametracks: track numbers/titles from filenames
   for N of M files` for each album it filled.

## Deploying `discogspacer`

Discogs allows 60 requests per rolling minute per source IP. Over that it answers
429, and discogs_client sleeps a random 0..2^n seconds and retries, doubling n each
time. The beettiming recording of 2026-09-26 (2,450 albums, 3.24h, `indexedpaths`
deployed) showed:

- the metadata lookup busy 99.9% of the run: it is the bottleneck now;
- 2,400 429s from Discogs and 59 minutes of backoff sleep, 30% of wall time;
- Discogs' own `X-Discogs-Ratelimit-Used` matching this process's request count,
  so nothing else was spending that IP's budget.

The plugin counts discogs_client's requests (retries included) in a rolling
minute and holds back only the one that would go over the limit, for only as long
as it must. The limit comes from Discogs' response headers, and a higher count
from Discogs (a run that just ended) is taken into account. The backoff stays for
any 429 that still gets through.

Expected: from ~757 to ~1,060 albums/hour on that run's mix. Past that, 60
requests a minute at ~3.2 Discogs requests per album caps a run at ~1,100
albums/hour from one IP.

1. Copy `discogspacer.py` into `/home/debian/beets/plugins`.
2. Add `discogspacer` to `plugins:` (order does not matter). Optional:
   `discogspacer: {headroom: 2}`, the requests per minute kept spare (default 2).
3. `beet version` lists `discogspacer`.
4. Import as usual. In the beettiming report, `api.discogs.com` should show few or
   no 429s, `discogs_client.backoff` should all but vanish from the deliberate
   sleeps, and the pacer's own waits appear as
   `beetsplug.discogspacer.acquire`.

If Discogs traffic is ever sent through the proxy rotator (each exit has its own
60 a minute), take `discogspacer` out of `plugins:`: it would hold the whole run to
one IP's budget.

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
the inbox — albums beets skipped stay there for good (unless `discard_weak`
moves them out, see [On the music server](#on-the-music-server)) and would
otherwise re-trigger runs. `.pn-ship+...` folders (albums still being uploaded)
are excluded from both the measurement and the rclone move.

A ship that could not use its `.pn-ship+` temp writes straight into the album
folder, so `autotag.sh` also leaves an `Artist/Album` folder in the upload
directory for the next run while it holds a WinSCP `.filepart` or any file that
arrived in the last `AUTOTAG_SETTLE_MIN` minutes (default 10). A multi-disc
album waits whole. The run log lists what it left, under "still being uploaded".

### Telling Seekr what was imported

After the import, `autotag.sh` reads back from the beets library which
top-level artist folders the new items went into. It does this by item id
(plus `added`), never by rebuilding names from `$albumartist`, because beets
sanitises those. It then has Seekr scan **only those folders**:

    seekr-agent scan --incremental --workers 8 --dirs-from -

That takes seconds, where the old full walk of all ~35k artist folders took
about 30 minutes. It is still a real scan: matching, file list, genres, track
index, signatures, and adding artists Seekr does not have yet.

The folders wait in `/var/lib/autotag/seekr-pending-dirs`
(`AUTOTAG_SEEKR_PENDING_FILE`) until a scan succeeds:
- A failed scan keeps all of them for the next run, empty inbox or not. Examples:
  another scan already running (409), Seekr down, or the collection-agent
  container stopped.
- A folder the scan could not read stays in the file.
- A folder that is gone from the library is dropped with a warning. If the
  library directory is empty (not mounted), nothing is dropped.
- A queue of more than 10,000 folders (Seekr's limit for one targeted scan)
  gets one full `--incremental` walk instead.

If beets cannot be read, the run falls back to the old full
`--incremental` walk.

**A targeted scan cannot see edits made outside `autotag.sh`.** That covers
genre retags, `beet modify`/`move`/`mbsync`, PN rewrites and deleted albums.
After those, run a full scan by hand:

    sudo docker exec collection-agent seekr-agent scan --incremental --workers 8

**Deploy order:** Seekr first, then the collection-agent image, then
`autotag.sh`. An agent CLI older than `--dirs-from` makes every scan fail,
and the folders pile up in the pending file until the agent is updated. A
Seekr older than targeted scans would silently walk the whole collection;
`seekr-agent` detects that, cancels the walk and fails.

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
