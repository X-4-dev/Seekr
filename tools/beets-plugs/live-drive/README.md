# beets live drive

A real `beet import` of a 40-album corpus, run on the dev box with the music
server's config (`../music-server-beets-config.yml`, local paths) against the
real sources: the MusicBrainz forwarder, Deezer, Discogs (directly and through the
rotator), and fetchart's sources. Used on 2026-10-09 to check `fastsources`,
`discogsfallback` and the Discogs lanes before deploying them; results are in
`docs/handoff-2026-10-05-beets-performance-deep-dive.md` §8.

Run everything with the repo `.venv` and `PYTHONUTF8=1`. `<drive>` is any empty
directory outside the repo (the scratchpad); everything it writes lives under
`<drive>/data/`.

1. `python build_corpus.py <drive>/data/master` builds the corpus from the mirror:
   real releases as silent MP3s (~1 KB a second) with their exact track lengths
   and real tags. 40 albums, 522 tracks, 130 MB: 24 clean, 6 with MBIDs in the
   files, 6 degraded (misspelt album, 2 shuffled titles, 2 lengths off by 14s),
   2 Various Artists, 2 double albums.
2. `python run_drive.py <drive> <run> A|B|Bdead` imports a fresh copy of the
   corpus. A = the plugins deployed before 2026-10-09; B = with `fastsources`,
   `discogsfallback` and the Discogs lanes; Bdead = B with the rotator
   unreachable. `KILL_AFTER_LOOKUPS=N` (with `KILL_PATTERN`, default
   `"name": "lookup"`) hard-kills the import after N matching beettiming records
   and runs it again, as `autotag.sh` would after a crash.
3. `python compare.py <drive> RUN [RUN...]`: per album the outcome, recommendation,
   best source, lookup time, whether it is the corpus's release, and file tags
   against the library; per run the requests by host, non-200s, errors, sleeps;
   then the albums whose outcome differs.
4. `python deepdiff.py <drive> RUN_A RUN_B`: every item and album field, the file
   tags and the art, compared between two runs.

The Discogs User-Agent is `seekr-test/2.0`, never production's identity.
Delete `<drive>/data` afterwards: it holds audio, and the logs of a run with a
Discogs connection error carry the token (beets logs the request URL).
