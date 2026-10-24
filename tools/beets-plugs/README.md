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
  than once per track. While every source is cooling down, or has paused itself
  (Genius after a Cloudflare streak or ban), `beet lyrics` waits instead of
  failing items; imports never wait. `--missing-only` (or `lyrics.missing_only`)
  keeps a query to the matched items without lyrics (with `-w`, also those owing
  a tag write), as a run with no query selects; without it, every matched item
  with lyrics is logged `present`. `wait_for_every_source: yes` makes `beet lyrics`
  wait while ANY source is cooling down or paused, not only while all are (the
  backfill's lrcmux + Genius: during a Genius pause lrcmux alone would otherwise
  fail every track it misses). It shadows the bundled plugin, so it must be in
  `pluginpath`. Tests: `tests/test_beets_lyrics.py` (run with the repo `.venv`).
  The Genius-only backfill that relies on that wait is
  `tools/music-server-scripts/genius-backfill/`.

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
- `fastsources.py`: lets the metadata sources use the request rate they are
  allowed: no hidden 4-a-second MusicBrainz cap, candidates fetched in
  parallel, Deezer on one kept-alive paced session that rides out its quota
  error, and no MBID read as a Deezer or Discogs id. See
  [Deploying `fastsources`](#deploying-fastsources) below.
  Tests: `tests/test_beets_fastsources.py`.
- `discogsfallback.py`: asks Discogs about an album only when MusicBrainz and
  Deezer found no strong match (96% of albums did on the 2026-10-01 imports).
  See [Deploying `discogsfallback`](#deploying-discogsfallback) below.
  Tests: `tests/test_beets_discogsfallback.py`.
- `fastart.py`: album art fetched alongside the import instead of in front of
  it (fetchart was 98% busy, the bottleneck), art already embedded in the files
  used first, iTunes and Last.fm answers taken only when they name this album
  (fetchart took iTunes' first result whatever it was), and iTunes searches over
  the rotator's exits. Music server. See [Deploying `fastart`](#deploying-fastart)
  below. Tests: `tests/test_beets_fastart.py`.
- `importguard.py`: a stop (SIGTERM/SIGINT) drains `beet import` instead of
  leaving half-imported albums, and `beet importcheck [--repair]` repairs what a
  kill left. Music server. See [Deploying `importguard`](#deploying-importguard)
  below. Tests: `tests/test_beets_importguard.py`, and
  `importguard-drive/run.sh` (real beets in `debian:12`).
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
   subprocess per call, so `image` rows on that backend are worth a look. Below
   it, **database transactions by caller**: beets has ONE database lock, so a
   `move` row with a large `wait` is a file move waiting for another thread's
   transaction (a `library_add`); `sql` and `commit` say what the holder spent
   its time on.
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

**Page cache** (`indexedpaths.cache_mb`, default 64; 0 = SQLite's own 2 MB). Run
`939a8918` (2026-10-10, ~1.9M items) still spent 45-50 ms per track in
`library_add`, holding that one lock, and the first file move of the next album
waited for it: ~10 minutes of a 56-minute import, with the files stage the
bottleneck. A 2 MB cache holds a sliver of the items table's indexes, so
inserts read index pages back from disk, and a transaction that outgrows the
cache spills to the file early (an extra journal sync each time). Every
connection beets opens (one per thread that touches the library) gets the
bigger cache. It fills only with pages actually read, so the cost is memory as
used, at most `cache_mb` per thread. Nothing is stored in the library file.
Rollback: `indexedpaths: {cache_mb: 0}`. The beettiming report's database block
shows whether it worked: `library_add`'s `sql` time, and `move`'s `wait`.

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

### Discogs over the proxy rotator (lanes)

Set `discogspacer.proxy` and the requests go out over lanes instead of one IP:
`lanes` of them through the rotator (one per exit; a lane holds one kept-alive
connection, and the rotator keeps a connection on one exit), plus this host's own
IP with `direct_lane`. Each lane is paced to one IP's 60 a minute from that IP's
`X-Discogs-Ratelimit-Used`, so Seekr's Discogs sync on the same exit is counted
too. A request takes the free lane whose budget allows it soonest. A 429 with
Retry-After and no ratelimit headers is Discogs' second limiter (IP + User-Agent),
seen across every exit at once: it parks every lane until it expires (at most 15
minutes). A lane that can't connect (rotator down, dead exit) is benched for a
minute and the request goes out on another lane, so an outage costs speed, not
candidates (driven live 2026-10-09 with the proxy unreachable: same results).
Lanes also keep their connections alive; discogs_client alone opens a new TLS
connection per request.

```yaml
discogspacer:
    proxy: http://100.64.10.14:3128
    lanes: 13          # one per rotator exit
    direct_lane: yes   # plus the server's own IP
    user_agent: ""     # empty = beets' own; never an account email
```

The music server must reach the rotator (it is on the tailnet). Without `proxy`
the plugin paces one IP exactly as before. With `discogsfallback` most albums
never reach Discogs, so the lanes mainly cut the wait for the ones that do.

## Deploying `fastsources`

On the 2026-10-01 imports, lookups used under 10% of what MusicBrainz and Deezer
allow, because beets sends one request at a time. Four changes, each on by
default and each switchable:

1. **MusicBrainz's hidden cap.** beets 2.14.1 paces MusicBrainz twice, in series:
   `musicbrainz.ratelimit`, and under it a `RateLimitAdapter` that
   `TimeoutAndRetrySession` mounts with a hardcoded 0.25s gap
   (`beetsplug/_utils/requests.py`). Whatever `ratelimit` says, beets sends at most
   4 a second (~3,300 albums an hour at ~4.3 per album). The gap is set to 0 on the
   MusicBrainz session only.
2. **Parallel candidates** (`parallel_fetches: 4`). A search returns a few ids and
   beets fetches them one after another; MusicBrainz, Deezer and Discogs now fetch
   them at once, results in the same order. Deezer also fetches an album's track
   list at the same time as the album. A lookup takes "search + slowest fetch"
   instead of "search + every fetch".
3. **Deezer on one session** (`deezer_session: yes`, `deezer_per_5s: 40`). The
   plugin's bare `requests.get` opened a new TLS connection per call with no retry,
   and dropped Deezer's over-quota answer (HTTP 200, error code 4) as a missing
   candidate. Now: one kept-alive session that retries connection errors, timeouts
   and 5xx, paced to 40 requests per 5 seconds (Deezer allows 50), and a quota
   error is waited out and asked again. Deezer stays direct: its edge refuses the
   rotator's exits.
4. **MBID guard** (`mbid_guard: yes`). With an album MBID in the files, beets asks
   every source for it; Deezer read `3f1e…` as album 3 (and Discogs an all-digit
   first block) and scored the unrelated album as a candidate. A whole MBID is no
   longer a Deezer or Discogs id. The only part that changes results: it removes
   those junk candidates.

Not measured on the server yet. Against a local stand-in for Deezer with 0.2s per
request, one Deezer lookup went from 6 rounds to 3 (`tests/test_beets_fastsources.py`).

1. Copy `fastsources.py` into `/home/debian/beets/plugins`.
2. Add `fastsources` to `plugins:` (order does not matter) and set the rate the
   forwarder should take, leaving room for WhatLastGenre and Seekr:
   `musicbrainz: {ratelimit: 40, ratelimit_interval: 1}`. Optional:
   `fastsources: {parallel_fetches: 4, deezer_session: yes, deezer_per_5s: 40,
   mbid_guard: yes}` (the defaults).
3. `beet version` lists `fastsources`. A beets without the internals a part
   patches logs a warning naming that part (for example `MusicBrainz left at
   beets' own pacing`) and imports with beets' own behaviour there.
4. In the beettiming report, Deezer's and MusicBrainz's `album_for_id` rows show
   as nested inside `albums_for_ids`, and the per-album source times drop.

## Deploying `discogsfallback`

Discogs allows 60 requests a minute per IP and beets spends ~3.5 per album on it,
which caps an import at ~1,000 albums an hour from one IP. On the 2026-10-01
imports, 1,818 of 1,886 lookups (96%) ended in a strong match whose best
candidate came from MusicBrainz or Deezer.

With the plugin, each album is first looked up with Discogs' text search held
back. Only if that pass is below `skip_at` (default `strong`) does Discogs search,
and its candidates are scored and ranked with the others as beets would. Lookup
by an id in the files, and single-track imports, ask Discogs as before.

**Behaviour change:** an album that MusicBrainz or Deezer match strongly no
longer gets a Discogs candidate, so Discogs can't win it with a closer one (at
most 50 of the 1,886 albums above). Weak, medium and unmatched albums are asked
exactly as before.

1. Copy `discogsfallback.py` into `/home/debian/beets/plugins`.
2. Add `discogsfallback` to `plugins:`, after `beettiming` so beettiming doesn't
   record the held-back searches as near-zero Discogs spans (either order works).
   Optional: `discogsfallback: {skip_at: medium}` to skip Discogs for medium
   matches too.
3. `beet version` lists it. `beet -v import` ends with `Discogs searched for N of
   M albums`; in the beettiming report, Discogs' candidates count drops to N.

## Deploying `fastart`

Run `862e3c48` (2026-10-09, 3,535 albums, 1,692 an hour): fetchart's import stage
was busy 98% of the wall time, one album at a time, almost all of it waiting on
HTTP; the file work was at 60%, the lookup at 38%. Some covers were for another
album: fetchart takes an iTunes result only when artist and album are
byte-for-byte equal, and otherwise takes iTunes' first result, whatever it is.
`fastart` changes fetchart's behaviour, not its code (details in the plugin's
docstring):

1. **Overlapped fetch** (`workers: 8`). The stage hands the album to a pool and
   returns; the album waits for its art only after its files have moved. Order is
   kept. A fetch that raises costs that album its art, logged; the import goes on.
2. **Embedded art first** (`embedded: yes`). A cover already in the first track
   (Soularr's downloads often carry one) is used without asking anyone, so the
   cover file matches the embedded art. One under `prefer_width` is held like
   any small cover (6.): the sources are asked for a bigger one, and the
   embedded one is kept only if none has it. A bigger one found this way is
   embedded over the small one as well, although embedart has `ifempty: yes`
   (embedart's `remove_art_file` must stay off). The summary line counts these
   as "swapped a small embedded cover for a bigger one".
3. **Only covers that fit** (`validate: yes`, `max_distance: 0.15`). iTunes and
   Last.fm answers count only when artist and album match after normalising (case,
   punctuation, "&", edition and EP/single suffixes) and, for iTunes, the track
   count is close. No blind fallback. The album records how its art was found in
   `art_match`: embedded, release, matched-source, release-group,
   itunes-validated, lastfm-validated, spotify-id.
4. **iTunes over lanes** (`itunes_proxy`). Apple answers 429 at ~35-40 searches a
   minute per IP. Searches go over the rotator's exits plus this IP, 20 a minute
   each (discogspacer's lanes; a 429 benches only that lane).

5. **Every source that still answers** (`fastart.sources`): Cover Art Archive
   by release, the matched source's own cover, the **barcode** on Deezer and
   iTunes, the linked **Discogs** release, iTunes (checked, **store by store**:
   release country, the names' script, then `itunes_countries`), a checked
   **Deezer** search, Amazon (by ASIN, on the host that still serves), Last.fm
   (by MBID, then name; checked), Spotify, Cover Art Archive by release group,
   a **MusicBrainz search** for albums without a release group, fanart.tv and
   Wikipedia (whole-name match). Not used: filesystem (Platinum Notes cuts folder
   art before the music server), albumart.org (down), Google (needs a key).
6. **Bigger covers** (`prefer_width: 1000`): a fitting cover under 1000px is
   held while the other sources are asked for a bigger one. A later source that
   errors does not cost the album the cover already held.
7. **Batches** (`beet fetchart`, `importcheck --repair`) fetch 8 albums at a
   time too.
8. **The cover goes in with the tags** (`embed_at_write: yes`). embedart embeds
   on `art_set`, after the files stage has written the tags: a second write of
   every file, a whole-file rewrite once the cover outgrows the tag padding. Run
   `939a8918` (2026-10-10): 16.9 of the files stage's 55.6 minutes, with the
   files stage the bottleneck. The fetch (1.) has usually finished by the time
   the files stage writes an album, so the cover is added to that write
   instead: exactly what embedart would embed (its `maxwidth`; its `ifempty`,
   except for a small embedded cover being replaced, 2.). embedart's own pass
   then skips the album. A fetch still going at that point, a track whose
   write failed, and embedart's `compare_threshold` or `clearart_on_import`
   leave it to embedart, as before. The `fastart:` summary line counts
   "covers written with the tags".
9. **Discogs images of any shape** (`discogs_min_edge: 150`, and `discogssearch`
   last in `sources`). Of the 368 albums the 2026-10-24 backfill found no art
   for, 68 had a Discogs image by release ID that `enforce_ratio` turned away
   (photos and scans of sleeves, 5-52% off square) and 15 one under 300px; a
   Discogs search found a fitting release for 42 more. A Discogs image is now
   made square before fetchart's checks: padded on its own border colour,
   upscaled first when even its long side is under `minwidth`; a short side
   under `discogs_min_edge` is refused. A padded image is a last resort: a real
   cover from any later source (iTunes, Deezer ...) wins over it.
   Albums get `art_padded` / `art_upscaled` (`beet ls -a art_padded:1`) and
   `art_match:discogs-search` for the search. Other sources keep the 5% rule.

fetchart itself: `minwidth: 300` (the old `midwidth: 400` was a typo, so no
minimum applied, and Amazon's 1x1 placeholder for an unknown ASIN would pass),
`enforce_ratio: 5%` (booklet scans are 1-3.5% off square, gatefolds 10%+).

Drive 2026-10-10 (58-album corpus incl. international albums): every album got
checked art; 50 of 54 at 1000px or more (32 before `prefer_width`, 41 with
today's setup, some of those wrong).

Also, for every fetchart request:
- connections are kept alive;
- a connection error or 5xx is retried twice, with at most a 1 s backoff: a
  `Retry-After` is not obeyed, so a server asking for minutes cannot stall a
  worker (and the album waiting on it);
- a host that fails 3 requests in a row is skipped for 5 minutes
  (`host_failures`, `host_cooldown`; Cover Art Archive has bad spells);
- Cover Art Archive is asked for `/release/<mbid>/front-1200` directly
  (`caa_direct`), not for its image listing first. Both live on archive.org, so
  this halves the slow requests;
- a cover resized to `maxwidth` no longer leaves its original download in
  beets' temp dir.

With beettiming, the report gets an "album art (fastart)" block: `art wait` near
zero means art no longer holds up the import.

1. Copy `fastart.py` into `/home/debian/beets/plugins`, beside `discogspacer.py`
   (the lanes come from there; it needn't be in `plugins:` for this).
2. Add `fastart` to `plugins:` (anywhere before `importguard`, which stays last), and the `fetchart:` and
   `fastart:` blocks from `music-server-beets-config.yml`: `minwidth: 300`,
   `enforce_ratio: 5%`, `maxwidth: 1200`, `store_source: yes`, and
   `fastart.sources` in the order of item 5 (exact by ID first: Cover Art
   Archive for a MusicBrainz match, the matched source's own cover; release-group
   covers last), `prefer_width: 1000`, `fastart.itunes_proxy`.
3. `beet version` lists `fastart`. A fetchart that differs from beets 2.14.1's logs
   `fastart: not installed, this fetchart differs ...` and fetchart runs as before.
4. After the next import, `beettiming_report.py` shows the art block, and the
   import log ends with a `fastart:` line (albums, embedded, iTunes searches,
   rejections, 429s, covers written with the tags). With 8., the report's
   `write (from embedart:art_set)` and `write (from fastart:art_set)` rows
   should be near zero.
5. Wrong art since: `beet ls -a art_match:release-group` etc.;
   `beet ls -a art_source:itunes -f '$albumartist - $album'` to eyeball.
6. Art after every import: `autotag.sh` runs `importcheck --repair --since-item`
   after each import, so the import's albums without a cover get every source
   again. `AUTOTAG_ART_BACKFILL=N` in `/etc/default/autotag` also works through N
   albums of the existing library without art per run (newest first; then
   albums whose recorded cover file is gone, checked 5000 per run; ones no
   source had wait `AUTOTAG_ART_RETRY_DAYS`, default 7). By hand:
   `beet importcheck --repair --art-backfill 2000`.

Rollback: drop `fastart` from `plugins:`; put the old `sources:` back. For 8.
alone: `fastart: {embed_at_write: no}`.

## Deploying `importguard`

beets adds an album to the library (`user_query`) before it fetches its art and
moves and tags its files (`manipulate_files`), and several albums sit in between at
any moment. Killed there, an album keeps library rows pointing at files still in
the inbox. Live drive, 2026-10-09: the resumed import re-imported the 3 unmoved
tracks of a 5-track album as a new album, which `discard_weak` discarded: the album
ended split between the library and `discarded/`. beets' own Ctrl-C does the same
(it aborts every stage thread, dropping queued albums, added ones included).

- **Stop by draining.** During `beet import`, the first SIGINT/SIGTERM (SIGBREAK
  on Windows) stops reading new albums, drops the ones not yet added (they stay in
  the inbox; nothing was written for them) and lets every added album finish; then
  exit 130. Signals within 5 seconds of the first are the same request (`systemctl
  stop` plus `timeout` deliver two at once, and the second can arrive inside the
  first's handler). A later one aborts as Ctrl-C does, but exits 143 (beets alone
  exits 0 there, which reads as a finished import). Only during a quiet (`-q`)
  import: other commands, and interactive imports (where a drain would wait on a
  prompt), keep their Ctrl-C.
- **`beet importcheck [--repair] [--since-item ID] [--inbox PATH]`.** Albums with
  items whose path is still inside the inbox (`--inbox`, or `importguard: {inbox:
  [...]}`): with `--repair`, when every file still exists, or already sits at its
  library path (moved, row not updated), put in place and recorded one item at a
  time with SIGTERM/SIGINT held, tags written, art fetched and embedded. Safe to
  re-run after a kill. Items kept outside the library on purpose (in-place
  imports, legacy paths) are not the inbox and are left alone. Items whose file
  is gone (for those albums, and every item above `--since-item`): never repaired.
  Albums above `--since-item` with no art (none recorded, or the file is gone):
  fetched and embedded, reported only.
  Exit 0 = nothing needs a human, 2 = something does.
- **`--art-backfill N [--art-retry-days D]`** (with `--repair`): up to N more
  albums anywhere in the library without art, fetched and embedded. First those
  with no cover recorded, newest first; then those whose recorded cover file is
  gone, looked for in a window of 5000 albums per run that moves down the library
  (its place is kept in `<beets config dir>/importguard-artscan`; a warning says
  if it cannot be saved). An album no source had art for is stamped `art_tried`
  and skipped for D days (default 7), so each run reaches new ones. Albums
  without art never fail the check. The scan reads raw ids and
  paths, so it is cheap on a million items.

How `autotag.sh` uses it, and why the import must not run under `runuser`, is in
`tools/music-server-scripts/autotag/README.md`, "Stopping a run, and
half-imported albums".

1. Copy `importguard.py` into `/home/debian/beets/plugins`.
2. Add `importguard` to `plugins:` **last**: it wraps the importer's stages after
   every other plugin loaded, and raises its exit code after `discard_weak` has
   disposed of its albums on `cli_exit`. Name the inbox:
   `importguard: {inbox: [/mnt/data/uploaded_music]}` (`autotag.sh` also passes
   `--inbox`).
3. `beet importcheck` prints `importcheck: ok` on a healthy library.

**Verified:** `tests/test_beets_importguard.py` (real imports: drain, real signal,
re-entrant and debounced signals, the repairs; mutation-checked), and
`importguard-drive/run.sh`: real beets 2.14.1 in `debian:12`, stopped through the
real chains. Results (6 albums, a stop while the first is in the slow stage):

| Scenario | Exit | Albums |
|---|---|---|
| `runuser` chain, no importguard, `systemctl stop` | 143 | 1 half-imported, 5 in the inbox |
| `runuser` chain + importguard | 143 | clean, but runuser SIGKILLs its child 2s in |
| `timeout` -> `setpriv` -> beet + importguard | **130** | 1 imported, 5 in the inbox; rerun imports them |
| the ceiling (`timeout` alone) | 124 | all 6 had been added: all 6 finished |
| a deliberate second SIGTERM 5.5s later | **143** | 5 half-imported -> `importcheck --repair` -> all clean |

## Running `autotag.sh` automatically

`autotag.sh`, its timer and gate, the post-import lyrics step and how to install
and operate them are documented in
[`tools/music-server-scripts/autotag/README.md`](../music-server-scripts/autotag/README.md).
