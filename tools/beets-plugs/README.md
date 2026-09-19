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
