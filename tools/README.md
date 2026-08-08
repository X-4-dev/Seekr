# tools/ — one-shot operational tools

These are **host-side one-shot scripts, not diagnostics**: most change state
(directly in the DB, or by driving a running server's HTTP API). The read-only
troubleshooting scripts live in [`diagnostics/`](../diagnostics) behind the
`seekr-diag` command.

`measure_mb_ambiguity.py` is the exception that proves the rule: read-only, but
here rather than in `diagnostics/` because it answers a one-off question about
a change (how much an import's behaviour moves), not a recurring one about a
deployment's health — and it needs no DB and no running server.

| Script | What it does | Needs |
|--------|--------------|-------|
| `dedupe_albums.py` | One-time merge of cross-source duplicate albums (same release, differently-spelled titles, identical tracklists). Dry-run by default; `--apply` merges (irreversible — back up first); `--artist <id>` scopes to one artist. | The seekr DB file. Also shipped in the server image: `docker exec seekr seekr-diag dedupe`. |
| `backfill_similar.py` | Fill the related-artists similarity graph for the whole library by looping `POST /import/similar-backfill` in resumable batches. `--batch N`, `--once`, `--ttl-days D` (0 = re-fetch all). | A running seekr server (`SEEKR_URL` / `SEEKR_API_KEY`). |
| `import_listenbrainz.py` | One-off: load ListenBrainz's sitewide top-albums chart into seekr as *wanted*, resolving everything by MBID. Dry-run by default; `--apply` writes; resumable via `--checkpoint`. | A running seekr server (`SEEKR_URL` / `SEEKR_API_KEY`). |
| `export_residue.py` | **B1 / R8.** Saves the operator state a Phase-B rebuild would destroy — artists with no owned albums, wanted albums, non-default monitor modes, the Wanted-queue rank — and re-applies it afterwards. Keyed on cross-source ids, **never on `artists.id`**, because a rebuild changes every id. `--out FILE` exports; `--apply FILE` is a dry run until `--write`. Never creates an artist: a row that owns nothing cannot be re-derived from files, so those are reported for re-adding via `POST /artists`. | The seekr DB file. |
| `measure_mb_ambiguity.py` | **Read-only.** How many artists a real import would now route to `ambiguous` instead of adding: walks an importer's artist list and repeats only its first step, `search_artist_candidates(name)`, counting `len(exact) >= 2`. One MusicBrainz request per name at 1 req/sec. `--source lastfm --tag X` / `listenbrainz` / `file`. | Nothing for `listenbrainz`; `LASTFM_API_KEY` for `lastfm`. Uses the real client, so `PROXY_URL` / `RATE_LIMIT_PROFILE` apply. |
| `probe_b2prime_report.py` | **B2′.** Re-proves the cross-reference ids that arrived as guesses (origin `name` or absent) against a reference set built from each artist's own beets tags, and reports agree/overturn per column. Runs the SHIPPED `sync.reprove_existing_artist` in `report_only` mode, which touches no database at all — the tool passes a stub that raises on any access. Read-only on both DBs; appends JSONL and resumes; `--limit 300` is the pilot. | The seekr + beets snapshots under `beets-diagnostics/`. Uses the real clients, so `--proxy-url` / `--workers` apply. |
| `adjudicate_b2prime.py` | **B2′, second half. Read-only and offline.** Scores every one of B2′'s overturns with `adjudicate_refusals`' calibrated owned-link signal — does the row's OWNED catalogue carry the HELD id's albums? — and scores the AGREEMENTS the same way, which is what turns a precision into an enrichment. Deezer/Discogs only: MusicBrainz is the signal's own control, so an `mb_id` overturn cannot be judged with it. `--merged` writes the work list with each row's call beside it, which is the artifact to review from. | `probe_b2prime_report.py`'s JSONL, the seekr snapshot, and `test-environment/e2e-harness/mb_urlrels.json` (the calibration anchor). No network. |

Run from the repo root:

```sh
python -m tools.dedupe_albums              # dry run; add --apply to merge
python -m tools.backfill_similar
python -m tools.import_listenbrainz --limit 5
python -m tools.measure_mb_ambiguity --source lastfm --tag shoegaze --limit 300
```

The two API drivers are deliberately **not** shipped in any image — they run
fine from any host that can reach the server. `dedupe_albums` ships in the
server image because it needs the DB file, which lives in the container's
`/data` volume.
