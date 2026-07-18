# tools/ — one-shot operational tools

These are **host-side operational scripts, not diagnostics**: each one changes
state (directly in the DB, or by driving a running server's HTTP API). The
read-only troubleshooting scripts live in [`diagnostics/`](../diagnostics)
behind the `seekr-diag` command.

| Script | What it does | Needs |
|--------|--------------|-------|
| `dedupe_albums.py` | One-time merge of cross-source duplicate albums (same release, differently-spelled titles, identical tracklists). Dry-run by default; `--apply` merges (irreversible — back up first); `--artist <id>` scopes to one artist. | The seekr DB file. Also shipped in the server image: `docker exec seekr seekr-diag dedupe`. |
| `backfill_similar.py` | Fill the related-artists similarity graph for the whole library by looping `POST /import/similar-backfill` in resumable batches. `--batch N`, `--once`, `--ttl-days D` (0 = re-fetch all). | A running seekr server (`SEEKR_URL` / `SEEKR_API_KEY`). |
| `import_listenbrainz.py` | One-off: load ListenBrainz's sitewide top-albums chart into seekr as *wanted*, resolving everything by MBID. Dry-run by default; `--apply` writes; resumable via `--checkpoint`. | A running seekr server (`SEEKR_URL` / `SEEKR_API_KEY`). |

Run from the repo root:

```sh
python -m tools.dedupe_albums              # dry run; add --apply to merge
python -m tools.backfill_similar
python -m tools.import_listenbrainz --limit 5
```

The two API drivers are deliberately **not** shipped in any image — they run
fine from any host that can reach the server. `dedupe_albums` ships in the
server image because it needs the DB file, which lives in the container's
`/data` volume.
