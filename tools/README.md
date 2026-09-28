# tools/ — one-shot operational tools and measurement probes

These are **host-side one-shot scripts, not diagnostics**. The read-only
troubleshooting scripts that answer recurring questions about a deployment's
health live in [`diagnostics/`](../diagnostics) behind the `seekr-diag` command
and ship inside the images. Nothing here ships in an image except
`dedupe_albums.py` and `export_residue.py`, which need the DB file.

The directory holds two kinds of thing:

1. **Operational tools** — they change state, or produce an artifact an
   operator acts on.
2. **Measurement probes** — read-only instruments built for the
   collection-provenance project. Each one exists because a specific figure
   was about to be asserted without being measured. They are kept, not
   deleted, because the figures they produced are quoted in the spec and have
   to stay reproducible.

---

## 1. Operational tools

| Script | What it does | Needs |
|--------|--------------|-------|
| `dedupe_albums.py` | One-time merge of cross-source duplicate albums (same release, differently-spelled titles, identical tracklists). Dry-run by default; `--apply` merges (irreversible — back up first); `--artist <id>` scopes to one artist. | The seekr DB file. Also shipped in the server image: `docker exec seekr seekr-diag dedupe`. |
| `backfill_similar.py` | Fill the related-artists similarity graph for the whole library by looping `POST /import/similar-backfill` in resumable batches. `--batch N`, `--once`, `--ttl-days D` (0 = re-fetch all). | A running seekr server (`SEEKR_URL` / `SEEKR_API_KEY`). |
| `import_listenbrainz.py` | One-off: load ListenBrainz's sitewide top-albums chart into seekr as *wanted*, resolving everything by MBID. Dry-run by default; `--apply` writes; resumable via `--checkpoint`. | A running seekr server (`SEEKR_URL` / `SEEKR_API_KEY`). |
| `export_residue.py` | **B1 / R8.** Saves the operator state a Phase-B rebuild would destroy — artists with no owned albums, wanted albums, non-default monitor modes, the Wanted-queue rank — and re-applies it afterwards. Keyed on cross-source ids, **never on `artists.id`**, because a rebuild changes every id. `--out FILE` exports; `--apply FILE` is a dry run until `--write`. Never creates an artist: a row that owns nothing cannot be re-derived from files, so those are reported for re-adding via `POST /artists`. | The seekr DB file. |
| `apply_b2prime.py` | **B2′'s apply half — the only tool here that mutates identity.** Acts on the adjudicated overturn work list: per artist+column it retracts the catalogue that arrived under the refuted id (`db.retract_provenance`, deleting an album only when the refuted id is its *sole* surviving non-quarantined provenance **and** it is not owned) and then swaps the id. Refuses to do either half on its own. Dry-run until told otherwise; back up first. | `probe_b2prime_report.py`'s JSONL, its adjudication, and the seekr DB. |
| `port_config.py` | After an update, copies an existing config's settings onto the newest example config: your values overwrite the example's, settings new in the example are left at its value and listed, settings the example no longer has are kept under a marker comment and listed. Handles `.env`, Soularr's `config.ini`, the PN `.psd1` and the beets/rotator YAML; the example's comments and layout are kept. Dry run unless `-o FILE` or `--in-place` (which keeps a `.bak-<timestamp>`); `--diff` shows the change. Presets name the repo's examples: `seekr-env`, `soularr`, `beets`, `music-server-beets`, `pn`, `rotator`. | Python 3.8+, stdlib only — run it on whichever host holds the config: `python3 tools/port_config.py /path/to/.env seekr-env --diff`. |
| `report_residue.py` | Recomputes the **identity residue** — the rows whose identity no file evidence can reach — from two databases rather than quoting a number from prose. `--check` is the only thing that maintains that figure; never quote a residue figure from a document. **Not `export_residue.py`**, which is about operator state; confusing the two is the mistake most likely to be made here. | The seekr + beets snapshots. |

Run from the repo root:

```sh
python -m tools.dedupe_albums              # dry run; add --apply to merge
python -m tools.backfill_similar
python -m tools.import_listenbrainz --limit 5
python -m tools.report_residue --check
```

The API drivers are deliberately **not** shipped in any image — they run fine
from any host that can reach the server. `dedupe_albums` and `export_residue`
ship in the server image because they need the DB file, which lives in the
container's `/data` volume.

---

## 2. Measurement probes (read-only)

All of these are **read-only** and most need no network. They belong to the
[collection-provenance design](../docs/superpowers/specs/2026-08-02-collection-provenance-design.md);
§14 of that spec is the index of what each figure means and where it is quoted.
They are listed here so nobody has to guess what a file is before opening it.

`measure_mb_ambiguity.py` is the one probe that is about ordinary behaviour
rather than the provenance project: how many artists a real import would route
to `ambiguous` instead of adding, by repeating only an importer's first step.
`--source lastfm --tag X` / `listenbrainz` / `file`; one MusicBrainz request per
name at 1 req/sec.

### The identity ladder

| Script | Question it was built to answer |
|---|---|
| `probe_verdict_distribution.py` | What does the identity gate actually decide, over a real population? |
| `probe_musicbrainz_arm.py` | What does the ladder decide for **MusicBrainz**? The census only ever measured Deezer and Discogs. |
| `read_verdict_census.py` | Reads the v1/v2 verdict censuses as a **paired** comparison — a file rather than a snippet, because the census took two hours to produce. |
| `verify_stage1c.py` | What does stage 1c actually promote, against what C106 projected? |
| `probe_discogs_second_key.py` | Is there a *second* global key for Discogs? Stage 1b is worth exactly one fact and corroboration needs two. |
| `probe_stage2b_yield.py` | What does stage 2b decide over **every** tie the gate refused (670), not the 16 that sized the build? |
| `probe_dead_rival_yield.py` | Does removing a rival that provably is not an artist actually *decide* the tie? |
| `probe_truncated_paging.py` | Is it worth paging a losing **truncated** candidate deeper, when its count is only a lower bound? |
| `probe_no_overlap_deepening.py` | When *nobody* wins, is the zero a measurement or a floor? |
| `verify_deep_probe.py` | Does the **shipped** deep-paging build reproduce the bound the probe measured offline? |
| `probe_p03_thresholds.py` | Derives stage 3's three constants instead of guessing them. |
| `probe_p03_bridge_tolerance.py` | Sweeps the track bridge's duration tolerance; this is where the ±5 s in `trackbridge.py` comes from. |

### B2′ — re-proving the ids that arrived as guesses

| Script | Question it was built to answer |
|---|---|
| `probe_b2prime_report.py` | Re-proves cross-reference ids that arrived as guesses (origin `name` or absent) against a reference set built from each artist's own beets tags, and reports agree/overturn per column. Runs the **shipped** `sync.reprove_existing_artist` in `report_only` mode against a stub that raises on any DB access, so it is read-only by construction. Appends JSONL and resumes; `--limit 300` is the pilot. |
| `adjudicate_b2prime.py` | Scores every overturn — and every agreement, which is what turns a precision into an enrichment — with the calibrated owned-link signal. Deezer/Discogs only: MusicBrainz is the signal's own control. `--merged` writes the work list to review from. |
| `adjudicate_refusals.py` | What did the gate's refusals *cost*, and what did they *save*? The trade had only ever been quantified on one side. |
| `probe_anchor_circularity.py` | Tests the corroboration for circularity — the check that cut a claimed yield from 3,700 to 53. |
| `probe_nonlead_census.py` | Why rows are dropped before examination when every release their files offer carries two or more credited artist ids. |

Nothing in section 2 writes to a database. Several append their own JSONL
output and resume from it; those files are gitignored.
