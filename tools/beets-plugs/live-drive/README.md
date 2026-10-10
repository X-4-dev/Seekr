# beets live drive

A real `beet import` of a 50-album corpus, run on the dev box with the music
server's config (`../music-server-beets-config.yml`, local paths) against the
real sources: the MusicBrainz forwarder, Deezer, Discogs (directly and through the
rotator), and fetchart's sources. Used on 2026-10-09 to check `fastsources`,
`discogsfallback` and the Discogs lanes before deploying them; results are in
`docs/handoff-2026-10-05-beets-performance-deep-dive.md` §8. Used on 2026-10-10
for `fastart`; results in
`docs/superpowers/handoffs/2026-10-10-fetchart-concurrency-itunes-lanes-scoping.md`.

Run everything with the repo `.venv` and `PYTHONUTF8=1`. `<drive>` is any empty
directory outside the repo (the scratchpad); everything it writes lives under
`<drive>/data/`.

1. `python build_corpus.py <drive>/data/master` builds the corpus from the mirror:
   real releases as silent MP3s (~1 KB a second) with their exact track lengths
   and real tags. 50 albums, 621 tracks: 24 clean, 6 with MBIDs in the files,
   6 degraded (misspelt album, 2 shuffled titles, 2 lengths off by 14s),
   2 Various Artists, 2 double albums, 6 spelt differently on iTunes
   (`artnames`), 4 with a flat-colour front cover embedded (`embedded`). A few
   seeds can drop out when the mirror has no usable release for them.
2. `python run_drive.py <drive> <run> A|B|Bdead|C|Cdead` imports a fresh copy
   of the corpus. A = the plugins deployed before 2026-10-09; B = with
   `fastsources`, `discogsfallback` and the Discogs lanes (fetchart as before
   `fastart`); C = B with `fastart` and its fetchart sources; Bdead/Cdead = the
   rotator unreachable. Every variant sets `fetchart.store_source`.
   `KILL_AFTER_LOOKUPS=N` (with `KILL_PATTERN`, default `"name": "lookup"`)
   hard-kills the import after N matching beettiming records and runs it again;
   add `KILL_REPAIR=1` to run `beet importcheck --repair` in between, as
   `autotag.sh` does after a crash.
3. `python compare.py <drive> RUN [RUN...]`: per album the outcome, recommendation,
   best source, lookup time, whether it is the corpus's release, and file tags
   against the library; per run the requests by host, non-200s, errors, sleeps;
   then the albums whose outcome differs.
4. `python deepdiff.py <drive> RUN_A RUN_B`: every item and album field, the file
   tags and the art, compared between two runs.

The Discogs User-Agent is `seekr-test/2.0`, never production's identity.
Delete `<drive>/data` afterwards: it holds audio, and the logs of a run with a
Discogs connection error carry the token (beets logs the request URL).
