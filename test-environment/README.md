# Seekr + Soularr + slskd — profiling test environment

A single, self-contained stack running all three services fully integrated so
the whole download triangle produces **real Soulseek transfer load** for
performance profiling.

```
  Seekr  --serves wanted list-->  Soularr  --searches/downloads-->  slskd
    ^                                  |                              |
    +----------- reads /api/stats -----+          logs into ---> Soulseek net
```

- **Seekr** (built from repo root) — serves the wanted list, reads Soularr's
  `/api/status` + `/api/stats`. UI at http://127.0.0.1:8000 (admin / `seekr-dev-admin`).
- **Soularr** (built from `../soularr`) — daemon mode, API on :8265. Pulls the
  wanted list from Seekr, drives slskd. Config: `soularr/config.ini`.
- **slskd** (`slskd/slskd:latest`) — real test Soulseek account in
  `slskd/slskd.yml`. Internal-only (no host port); reach via `docker exec slskd`.

## First run

The Seekr DB lives on the named volume `seekr-profile-db` (Windows lock
workaround), seeded once from the real `../data/seekr.db`. Two steps: seed the
DB, then bring the stack up.

```bash
cd test-environment
./seed-db.sh                      # seeds seekr-profile-db (also marks ~300 wanted)
docker compose up -d --build      # build seekr+soularr, pull slskd, start all
./mark-wanted.sh                  # (recommended) curated popular wanted set
docker compose restart soularr    # apply the curated list immediately
```

`seed-db.sh` marks a generic first-300-rows wanted set as a baseline; those are
mostly obscure albums that fail Soulseek searches (search load, little transfer
load). For **transfer-path load**, run `mark-wanted.sh` (below) to replace it
with a curated popular set. Re-running `seed-db.sh` re-seeds the volume from
scratch.

## Curating the wanted set (`mark-wanted.sh`)

Soularr only downloads what Seekr marks wanted, so the wanted list determines
what load you profile. `mark-wanted.sh` replaces the wanted list with up to
`PER_ARTIST` (default 15) distinct-title studio albums for each artist in
`wanted-artists.txt`:

```bash
# Edit wanted-artists.txt (one artist per line) to taste, then:
./mark-wanted.sh                  # ~300 albums for the default 20 artists
PER_ARTIST=25 ./mark-wanted.sh    # deeper per artist
docker compose restart soularr    # apply now (else picked up at next 900s refresh)
```

Runs against the live `seekr` container (no downtime). The default 20 household-
name artists reliably produce real Soulseek downloads. Caveat: this library is
Discogs-sourced and most rows lack MusicBrainz IDs / artwork, so "studio album"
can't be told apart from bootleg variants by metadata — prolific artists (Dylan,
Miles Davis) pull in some bootlegs. Trim `wanted-artists.txt` or prune afterward
for a cleaner set.

## Everyday use

```bash
docker compose up -d --build      # (re)build and start
docker compose ps                 # status
docker compose logs -f soularr    # watch Soularr drive downloads
docker compose down               # stop (keeps the named volume + host dirs)
```

## Profiling

Soularr stats are on (`enable_stats=True`, `stats.db` under `soularr/`). The
container CPU-attribution ladder (docker stats → docker top → `/proc/<pid>/task`
per-thread deltas → in-container `process_time` micro-benchmarks) works
unchanged against these containers.

## Production-fidelity delta list

This env aims to mirror prod; diff the following against the real prod server
(a different host). Items 1–3 are forced by this Windows test box.

1. **DB on named volume** (`SEEKR_DB_PATH=/db/seekr.db`) instead of the `./data`
   bind mount — concurrent SQLite opens wedge Docker Desktop's Windows
   file-share locking. Prod (Linux) keeps the DB wherever it normally lives.
2. **slskd not host-published** — WinNAT reserved ranges + an existing slskd on
   this host. Prod publishes slskd's ports normally.
3. **Images built from local source** for seekr/soularr vs prod's pre-built
   `registry.example/seekr:latest` / `registry.example/soularr:latest`. Same source;
   verify the tag and any prod build args.
4. **No proxy** — `.env` has `PROXY_URL=` empty (per operator, "no proxy for
   now"). Prod runs a 6-IP proxy rotator (`RATE_LIMIT_PROFILE`, `PROXY_IP_COUNT`).
   Enabling the proxy materially changes Seekr's outbound source throughput.
5. **Secrets** — test env uses the known dev `SEEKR_API_KEY` / `SEEKR_UI_PASSWORD`
   and the test Soulseek account; prod uses real secrets.
6. **Soularr API is keyless** — `config.ini` has no `[WebUI] api_key`, so
   Soularr's status/stats are open (what Seekr reads) and the mutating
   run/pause/resume controls are disabled (403). Add a `[WebUI] api_key` +
   matching `SOULARR_API_KEY` in the seekr service if you need to exercise
   control from the Seekr UI. Confirm against prod.
7. **Resource limits** — only Seekr's prod limits are visible in the repo
   (`docker-compose.yaml`: mem 2g / pids 512 / cpus 2.0), replicated here.
   slskd/soularr limits, `TZ`, and `SCRIPT_INTERVAL` are replicated from
   repo prod-intent files — confirm against the real prod soularr/slskd compose.
8. **Transfer dirs on a SINGLE parent mount** — soularr mounts `./media` once and
   `config.ini` points `download_dir`/`processed_dir`/`needs_review_dir` at the
   `media/{slskd_downloads,completed,to_review}` subdirs. This is deliberate: with
   three *separate* bind mounts (as prod currently has), a completed-album move
   between them is cross-mount, so `os.rename` fails `EXDEV` and `shutil.move`
   falls back to a full recursive byte copy+delete — profiled as ~50% of soularr's
   on-CPU time under download load (import threads), plus the same cost again in
   the beets `move: yes` step. A single parent mount makes those moves intra-mount
   renames (verified: 0 byte-copies). **Recommend prod adopt the same layout:**
   replace the three soularr binds with one
   `/mnt/data/soularr_downloads:/mnt/data/soularr_downloads` and point the config
   paths (and beets `directory`) at the subdirs.
