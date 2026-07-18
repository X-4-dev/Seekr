"""
One-shot operational tools for seekr — scripts that *change state* (or drive
the HTTP API to), as opposed to the read-only troubleshooting scripts in
diagnostics/.

  - dedupe_albums.py       — one-time cross-source duplicate-album merge
                             (needs the DB file; also shipped in the server
                             image as `seekr-diag dedupe`)
  - backfill_similar.py    — fill the related-artists graph via the API
  - import_listenbrainz.py — load the ListenBrainz top-albums chart as wanted
                             via the API

Run from a host checkout: ``python -m tools.<name>``. The two API drivers need
a running server (SEEKR_URL / SEEKR_API_KEY) and are not shipped in any image.
"""
