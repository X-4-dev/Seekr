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
  timeout guard for Discogs. Tests: `tests/test_beettiming.py`.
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
