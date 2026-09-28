# Seekr + Soularr + slskd — profiling & build-test environment

This directory (`test-environment/` at the repo root) is a **single, self-contained
Docker stack** that runs all three services of the download pipeline fully wired
together, so the whole chain produces **real Soulseek transfer load**. Use it to:

- **profile performance** — reproduce real CPU/memory/transfer behaviour under load, and
- **test builds** — rebuild Seekr and/or Soularr from your local source and confirm a
  change works end-to-end before it ships.

It is the *only* dev/test stack in the repo. It deliberately mirrors production so you
can trust what you measure; every unavoidable deviation from prod is listed in
[Production-fidelity deltas](#production-fidelity-deltas) so the operator can diff it
against the real prod server (a different host).

> This stack downloads real, copyrighted music over the Soulseek network using a real
> account. It is for local testing only. Nothing under `media/`, `slskd/` (except the
> config), or `soularr/` runtime files is committed — see [What's tracked](#3-whats-tracked-vs-generated).

---

## 0. Start here

```bash
./start-test-env.sh                 # clean start for an end-to-end drive (see --help)
./sweep-output.sh --loop 300 &      # keep the disk from filling while it runs
docker compose stop -t 90 soularr soularr2 && docker compose stop slskd slskd2   # end the drive
```

`start-test-env.sh` does the whole routine every time: checks the slskd image reports a real
version, stops both download stacks, clears their download/incomplete/staging/output trees,
Soularr's journals and slskd's database volumes, gives each slskd a **new disposable Soulseek
account** (Soulseek is P2P: an account that downloads without sharing gets blocked by peers),
starts Seekr (seeding its volume if missing), wants 4 albums each by household-name artists and
removes those albums from both beets libraries so they are processed end to end, then starts
both slskd, waits for their logins, and starts both Soularr.

**This box is small** (2 vCPU, 6 GB RAM with 3 GB given to Docker, an 80 GB disk that is
usually 75-90% full), and three rules follow from it:

1. **Downloads fill the disk in about an hour.** Run `sweep-output.sh`, stop the stacks when
   you are done, and restart with `start-test-env.sh` (which clears the download trees)
   rather than letting them accumulate. The stacks download **MP3 only, at any bitrate**
   (`allowed_filetypes` in `soularr*/config.ini`, which documents production's FLAC list;
   test downloads are throwaway, so only their size matters):
   switch to FLAC only for work that needs it.
2. **SQLite databases go on named volumes, never on the Windows bind mounts.** Seekr's
   (`seekr-profile-db`) and slskd's (`slskd1-data`, `slskd2-data`) do. On a bind mount, slskd
   under Soularr load reported *database is locked* hundreds of times per 10 minutes
   (failed enqueues, API 500s); on a volume, never. Never open a container's database from
   Windows either.
3. **Leave no crud.** Delete what you create outside the repo's own trees when you are done:
   scratchpads and files under `%TEMP%`, database copies, backups, git worktrees, images
   and build cache you built for one experiment (`docker builder prune`).

Docker's pruning frees space inside its disk file (`docker_data.vhdx`), which never shrinks by
itself, so C: does not get it back. When C: is under ~15 GB free, prune, stop the download
stacks, and run `tools\Compact-DockerDisk.ps1` from an elevated PowerShell (`-DryRun` first).
It stops Docker for a minute or more and restarts it.

The download stacks run the **perf slskd fork** (`C:\Users\Administrator\Projects\slskd`,
`registry.example/slskd:perf3`), as production does: about a third of stock slskd's CPU.
`SLSKD_IMAGE` in `.env` overrides the image. Downloads and incomplete files live in each
stack's one media mount (`media/`, `media2/`), as on production.

**Both slskd share a fake tree, as production does.** Many hosts run an anti-leecher Nicotine+
plugin (ProveIt and work-alikes) that refuses uploads to users sharing too few files or
folders; an account sharing nothing is refused by every one of them, which skews a drive
against production. The one-shot `fake-share` service in `docker-compose.yml`
(`fake-share-build.sh`) builds the same tree as `fake-soulseek-share.sh` on the operator's
desktop (a folder chain 100 levels deep, then 2000 folders holding one empty `.txt` each) in
the named volume `slskd-fake-share`, mounted read-only at `/shares` in both slskd
(`SLSKD_SHARED_DIR`). Both slskd depend on it, so **every launch builds or checks it first**:
any `docker compose up` of an slskd, and `start-test-env.sh` (which starts slskd with
`--no-deps` and so runs `make-fake-share.sh` itself). It is kept between runs;
`./make-fake-share.sh --force` rebuilds it. It is a volume rather than a folder here because the
deepest path is ~800 characters, which most Windows tools cannot delete. The other half of
the workaround, answering those plugins' chat codewords, is Soularr's `[Chat]
enable_chat_captcha`, on in both test configs.

To check what peers see, read the counts the Soulseek server holds for the account (slskd
re-reads them after its share scan). Expect `directoryCount: 2100, fileCount: 2000`:

```bash
KEY=$(awk '/api_keys:/{f=1} f && /^[[:space:]]+key:/{print $2; exit}' slskd/slskd.yml)
docker exec slskd sh -c "wget -q -O - --header='X-API-Key: $KEY' \
  http://localhost:5030/api/v0/application" | grep -o '"statistics":{[^}]*}'
```

One stack cannot browse the other to check this: both sit behind the same NAT with no inbound
port, so neither can open a peer connection to the other (a 500, "Failed to establish a direct
or indirect message connection"). Peers with an open port are unaffected.

---

## 1. What the three services are

If you've never seen this pipeline, here is the whole thing in one picture:

```
  Seekr  --serves "wanted" list-->  Soularr  --searches/downloads-->  slskd
    ^                                    |                              |
    +------------ reads /api/stats ------+           logs in to --> Soulseek network
```

| Service | What it is | Role in this stack |
|---------|-----------|--------------------|
| **Seekr** | This repo. A self-hosted music-library manager with a Lidarr-compatible API. Holds a catalogue of ~1.27M albums, each flagged `owned` / `monitored` / `wanted`. | The **source of truth for what to download**. Serves the "wanted but missing" album list to Soularr, and reads Soularr's live stats back into its downloader panel. |
| **Soularr** | A bridge daemon (built from `../soularr`). | The **orchestrator**. Pulls the wanted list from Seekr, turns each album into Soulseek searches, picks the best peer/file matches, drives the downloads through slskd, then tags/imports finished albums. |
| **slskd** | The [Soulseek daemon](https://github.com/slskd/slskd), as the perf fork (`registry.example/slskd:perf3`, see [§0](#0-start-here)). | The **transport**. Logs into the Soulseek P2P network with a disposable test account and does the actual searching and file transfers. |

**The integration contract** (all pre-wired in the config here):

- **Soularr → Seekr**: `GET`s the wanted list from `http://seekr:8000` with header
  `X-API-Key: example-seekr-api-key` (must equal Seekr's `SEEKR_API_KEY`).
- **Soularr → slskd**: drives searches/downloads at `http://slskd:5030` using slskd's API key.
- **slskd → Soulseek**: logs in with the `soulseek.username/password` in `slskd/slskd.yml`.
- **Seekr → Soularr**: reads `GET /api/status` and `/api/stats` from `http://soularr:8265`
  (via `SOULARR_URL`) to render its downloader panel. Seekr degrades gracefully if
  Soularr is down.

"Wanted" is not a queue or a table — it's a boolean flag on album rows in Seekr's DB
(`wanted=1 AND monitored=1 AND owned=0`). **Whatever is flagged wanted is exactly the
load you profile.** Changing the load = changing which rows are flagged (see
[§6 Controlling the load](#6-controlling-the-load)).

### 1.1 The fleet: more than one download stack

This stack runs **two** download stacks against one Seekr, because that is what the
[multi-stack fleet design](../docs/superpowers/specs/2026-08-31-multi-stack-download-fleet-design.md)
delivers: Soulseek accounts and IPs are the scarce resource, so those are multiplied and
nothing else is.

**A stack is** one slskd + one Soularr + one verification beets + one media tree, with
its own Soulseek account and its own `worker_name`. Here:

| Stack | slskd | Soularr | media tree | worker_name | Soularr API |
|---|---|---|---|---|---|
| 1 | `slskd` | `soularr` | `media/` | `soularr` | http://127.0.0.1:8265 |
| 2 | `slskd2` | `soularr2` | `media2/` | `soularr2` | http://127.0.0.1:8266 |

**Shared:** Seekr, the wanted list, `SEEKR_API_KEY`. **Never shared, and the four ways a
fleet breaks silently:**

- **The Soulseek account.** Soulseek permits one live session per username, so two stacks
  on one account do not run slowly — each login disconnects the other and both flap.
- **The media tree.** Two stacks under one `/media` import each other's half-finished
  albums.
- **The Soularr `/data`** (and so the verification beets library). Each stack's beets
  pass is verification-only and ephemeral by design; sharing one re-introduces the
  cross-host beets lock the whole design exists to avoid.
- **The `worker_name`.** Two stacks under one name renew and release each other's claims,
  so each keeps losing albums it is still downloading.

`e2e-harness/check_fleet_config.py` refuses all four, statically, before you start
anything.

> **THE REGISTRATION TRAP.** `fleet.resolve_workers` returns the `download_workers` rows
> only when at least one carries a `base_url`, and otherwise falls back to `SOULARR_URL`
> as a worker named `default`. **Register every stack, or the unregistered ones vanish
> from the fan-out** — they keep claiming and downloading while Seekr stops polling them
> and the panel stops showing them. A stack that claims before being registered gets a
> row with an *empty* `base_url` from `touch_worker`, and such a row is deliberately not
> a worker.

**A stack that stops taking work can be alerted on, not just displayed.** A worker
that has not claimed, renewed or released for 30 minutes produces one ntfy
notification, and one more when it comes back. **Off by default:** set
`SEEKR_NTFY_URL` to a topic *and* `SEEKR_ALERT_ON_WORKER_DOWN=1`, so setting a
notification URL for anything else does not start paging you about download stacks.
`SEEKR_NTFY_TOKEN` sends a bearer token for a private topic; blank posts to an
unprotected one. This catches the failure a reachability check
cannot: a stack whose API still answers while its daemon has stopped claiming.
Only stacks with a registered `base_url` alert; a row `touch_worker` created for
some name that once called a claim endpoint stays on the panel but never wakes
anybody.

```bash
# Register both (the test stacks' Soularr API is keyless; production's is not).
for w in soularr soularr2; do
  curl -s -X PUT -H "X-API-Key: example-seekr-api-key" -H "Content-Type: application/json" \
       -d "{\"base_url\":\"http://$w:8265\",\"enabled\":true}" \
       "http://127.0.0.1:8000/downloader/workers/$w"; echo
done
```

#### The probes

| Command | Answers |
|---|---|
| `python e2e-harness/check_fleet_config.py` | Static, no containers: does any stack share an account, a media tree, an slskd, an API key or a name? Run it before bringing a new stack up. |
| `python e2e-harness/probe_fleet.py workers` | Are both stacks registered, reachable and in the fan-out? |
| `python e2e-harness/probe_fleet.py disjoint` | Is any album claimed twice, is every stack actually taking work, and does `GET /wanted` still list claimed albums? |
| `python e2e-harness/probe_fleet.py guard` | Two duplicate *artist* rows with one album title: is the twin withheld from a second worker while one worker may still hold both? Also pins that claimed albums carry `media`. |
| `python e2e-harness/probe_fleet.py expiry` | Does a silent stack's lease expire, leaving the album **still wanted** and claimable by another stack? |
| `python e2e-harness/probe_fleet.py stale` | Does a stack that stops taking work alert **once**, stay quiet on the next sweep, and alert once more on recovery? |

**Run `stale` last, or on its own.** It restarts `soularr2` to exercise recovery, so
a `disjoint` run immediately afterwards sees a stack that has not re-claimed yet and
fails its "every stack is holding work" check — a true statement about that instant,
and nothing to do with what either probe is testing.

All run on the **host** with the repo venv (`./.venv/Scripts/python.exe`), against the
loopback ports. `probe_fleet.py guard` copies `e2e-harness/fleet_fixture.py` into the
seekr container to build its fixture through `db`'s own helpers.

#### Adding stack 3

Nothing here hardcodes 2. In order:

1. One entry in `STACKS` in `e2e-harness/check_fleet_config.py`.
2. One entry in `STACKS` in `prepare-env.sh`.
3. One `slskd3/slskd.yml` (no `soulseek:` block — the account goes in `.env`) and one
   `soularr3/config.ini` (copy stack 2's; change `worker_name`, `[Slskd] host_url` and
   `[Slskd] api_key`).
4. `media3/{slskd_downloads,completed,to_review,duplicates}/.gitkeep`.
5. One `.gitignore` block, copied from stack 2's.
6. One `slskd3` + `soularr3` service pair in `docker-compose.yml` (host port 8267).
7. `SLSKD3_SLSK_USERNAME` / `SLSKD3_SLSK_PASSWORD` in `.env` — a **new** unused Soulseek
   username; slskd claims it on first login.
8. `./prepare-env.sh` **before** the first `up`, then
   `PUT /downloader/workers/soularr3`, then one more `Sources` entry in PN's config.

#### Two deltas worth stating

- **No stack's `/completed` is the collection.** This stack wires Seekr's
  `SEEKR_MUSIC_ROOT` at `media/completed`, which is stack 1's `processed_dir` — the
  pre-fleet shortcut. Under a fleet, `/completed` is what PN *gathers from*; the
  collection is what the importing beets writes after PN ships into
  `media/music_download`. **That importing beets is not modelled here**, so
  `tools/pn-pipeline/verify-fleet-gather.ps1` asserts on the gathered destination tree
  directly rather than through Seekr.
- **Both stacks share this host's IP**, so this pair does not reproduce the peer-set
  diversity the fleet exists for. It proves the *mechanism*; production provides the
  separate servers and IPs.

---

## 2. Prerequisites

Everything runs on this Windows dev box; the notes below reflect that.

1. **Docker Desktop** (Linux containers, Compose v2). Confirm with `docker compose version`.
2. **A bash shell** for the `.sh` helper scripts — Git Bash / MSYS (ships with Git for
   Windows). The scripts use `docker` under the hood, so Docker Desktop must be running.
3. **The real Seekr database** at `../data/seekr.db` (i.e. `<repo>/data/seekr.db`). This
   is the operator's ~1.3 GB, 1.27M-album library and is the seed for this env. It is
   **not** in git — you must already have it on the box. Without it, `seed-db.sh` aborts.
4. **Disk space** — the seeded DB volume is ~3.7 GB, container images a few GB, and
   downloaded audio grows `media/` without bound while the stack runs (see [§0](#0-start-here)).
5. **Outbound internet** — slskd must reach the Soulseek network.

You do **not** need a separate Seekr/Soularr image from any registry: this stack **builds
both from your local source** (`Dockerfile` at the repo root for Seekr, `../soularr/Dockerfile`
for Soularr) and pulls only the slskd image (`SLSKD_IMAGE`, default `registry.example/slskd:perf3`). "Latest Seekr/Soularr" therefore means
*your current working tree*, which is exactly what makes this usable for build-testing.

---

## 3. What's tracked vs generated

Only the **scaffolding** is committed; all runtime state is git-ignored (it includes
downloaded music and secrets-shaped config).

Tracked (edit these):

```
test-environment/
├── docker-compose.yml       # the stack definition (3 services, 1 network, 1 named volume)
├── docker-compose.agent.yml # OPT-IN overlay: adds the collection-agent + remote mode (§12)
├── prepare-env.sh           # first-run: media/ perms + a VERIFIED beets config (§4) — run before seed-db.sh
├── seed-db.sh               # one-time: copy the real DB into the named volume + mark ~300 wanted
├── mark-wanted.sh           # curate the wanted list against the live container (repeatable)
├── mark_wanted.py           # the marker that runs *inside* the seekr container (invoked by ↑)
├── wanted-artists.txt       # the artist list mark-wanted.sh reads
├── slskd/slskd.yml          # stack 1's slskd: real test Soulseek account + api key + slots
├── soularr/config.ini       # stack 1's Soularr: pre-wired to seekr + slskd, prod-shaped tuning
├── slskd2/slskd.yml         # stack 2's slskd — NO account here; it comes from .env (§1.1)
├── soularr2/config.ini      # stack 2's Soularr: worker_name soularr2, drives slskd2
├── agent-music/.gitkeep     # drop real music here for the collection-agent overlay (§12)
├── e2e-harness/             # browser-driven E2E tests + live probes (67 files) — see §9.1
└── README.md                # this file
```

Generated at runtime (git-ignored; safe to delete when the stack is down):

```
├── media/{slskd_downloads,completed,to_review,duplicates}/  # stack 1: downloaded / imported / review-queue / already-in-library audio
├── media2/{slskd_downloads,completed,to_review,duplicates}/ # stack 2: the same, on its own tree (§1.1)
├── media/music_download/                           # where PN gathers BOTH stacks' output
├── slskd/, slskd2/  (everything except slskd.yml)  # each slskd's own db, logs, shares, state
├── soularr/, soularr2/ (except config.ini)         # stats.db, caches, logs, beets config, lock
├── agent-music/  (everything except .gitkeep)       # real music you serve via the §12 overlay
└── build.log, *.log
```

Local-only — **git-ignored, create by hand** (not committed):

```
├── .env                     # Seekr env: API key, UI password, tokens, proxy (local test values)
└── docker-compose.agent.local.yml
                             # OPTIONAL box-specific overlay for §12: points the
                             #   collection-agent's /music at THIS box's real
                             #   collection (e.g. ./media/completed) instead of the
                             #   generic ./agent-music drop-zone. Layer it LAST so
                             #   its mount wins. Ignored by test-environment/.gitignore.
```

`.env` is **not tracked** — the repo-root `.gitignore` ignores every `.env` (it holds
secrets-shaped values). A fresh checkout won't have it; author it yourself (§10 documents
every key). The committed `env.example` at the repo root is the nearest template. Because
it's ignored, edits to it — e.g. rotating a token or repointing `PROXY_URL` — never show up
in `git status` and are yours alone to manage.

Empty `.gitkeep` files keep the `media/*` and `slskd/` dirs present on a fresh checkout so
the bind mounts resolve. The Seekr **database itself does not live in any of these dirs** —
it lives on a named Docker volume (`seekr-profile-db`), for the reason in
[delta #1](#production-fidelity-deltas).

### Where to find a real production database

Two different databases get called "the production DB" and they are not interchangeable:

| Path | What it is |
|---|---|
| `../data/seekr.db` | The **seed** for this env — what `seed-db.sh` copies into the volume. A point-in-time snapshot (~1.3 GB, 1.27M albums, 16k artists). Fine for load and build testing; **stale** for anything about current data. |
| `../beets-diagnostics/seekr.db` | A **current** copy of the live production DB. Kept refreshed by the operator; there will always be a copy here. This is the one to reconcile against when a question is about production's actual state — residue counts, ownership gaps, what a sync really did. |

`beets-diagnostics/` is **gitignored** (repo-root `.gitignore`) and holds several GB of
production data — `seekr.db`, a `beets.db` library, scan logs and one-off analysis scripts.
Never `git add -f` it, and never quote a figure from `../data/seekr.db` as a statement about
production. *(If this copy later moves to its own location, update this table.)*

Three rules when you open either of them:

- **Read-only, and from inside a container.** Opening a WAL database from the Windows host
  unlinks its `-wal`/`-shm` and leaves it unreadable to every other process until a restart.
  Use `sqlite3.connect('file:/path?mode=ro&immutable=1', uri=True)` via `docker exec`.
- **`immutable=1` ignores any sidecar**, which is what you want for a static forensic copy —
  but it also means a stale `-wal` sitting next to the file is silently skipped. Check the
  `.db` mtime against the sidecars before trusting freshness.
- **A raw file copy of a live DB drops the WAL.** A clean container stop does *not*
  checkpoint. To take your own snapshot, use `sqlite3`'s `.backup` from inside the running
  container — the result is one self-contained file with no sidecars to carry.

---

## 4. First-time setup

There are **two ways to populate the `seekr-profile-db` volume**, and you pick one for
the kind of work you're doing:

- **`seed-db.sh` (this section)** — clone the operator's full ~1.27M-album Discogs library
  and flag albums *wanted*. This is the **transfer-load** path: a huge catalogue with a
  wanted list Soularr can chew on. The owned albums here have **no files on disk**.
- **`import-collection` ([§13](#13-building-a-real-owned-collection-from-mediacompleted))** —
  build a **small, real library from the audio already downloaded under `media/completed`**.
  Every owned album has real files + a file manifest, which is what you need to exercise
  owned-album UI, downloads/audition, and the remote collection-agent ([§12](#12-remote-collection-mode-the-collection-agent)).
  The two are mutually exclusive on one volume — the last one you run wins.

The transfer-load path: two commands seed the DB and bring the stack up; a third curates a
good profiling load. Run everything **from inside `test-environment/`** in a bash shell:

```bash
cd test-environment

# 1. Build the images (prepare-env.sh reads the beets config and the `beet`
#    binary out of the soularr image, so it must exist first).
docker compose build

# 2. Prepare media/ permissions and the beets config, then VERIFY both.
#    Idempotent; safe to re-run any time. See "What prepare-env.sh fixes" below —
#    both failures it prevents are silent, and one of them is a 0% import rate.
./prepare-env.sh

# 3. Seed the DB. Copies ../data/seekr.db into the named volume `seekr-profile-db`
#    and flags ~300 albums wanted. Idempotent — re-run to reset the volume from scratch.
./seed-db.sh

# 4. Start all three services.
docker compose up -d

# 5. (Recommended) Replace the wanted list with a curated popular set that actually
#    produces transfers, then apply it immediately.
./mark-wanted.sh
docker compose restart soularr
```

**Why step 5 matters:** `seed-db.sh` flags the *first ~300 unowned rows*, which are mostly
obscure Discogs releases that fail Soulseek searches — that gives you *search* load but
almost no *transfer* load. `mark-wanted.sh` instead flags studio albums by household-name
artists that reliably download, which is what you want for transfer-path profiling. See
[§6](#6-controlling-the-load).

`mark-wanted.sh` can still only pick from what the library already has as unowned, and a
lot of that is bootlegs and interview discs. If you are testing Soularr itself — downloads,
claim release, the beets import tail — use `unown-popular.py` instead: it unowns famous
studio albums so they can be downloaded again, which is the only reliable way to get
transfers in this environment. See [§6](#unown-popularpy--transfer-load-on-demand-for-testing-soularr).

### What `prepare-env.sh` fixes

Both are setup faults with no error message — the stack comes up healthy and
appears to work.

1. **`media/` permissions.** Docker Desktop surfaces the bind-mounted host dirs
   as `root:root 0755`, but soularr and slskd run as uid 1000. The first symptom
   is a completed album that cannot be moved into `to_review` — and soularr's
   park is followed by `delete_from_wanted`, so the album ends up in neither the
   library, the wanted list, nor the review queue, with its audio stranded in
   the hidden `.staging/` dir. (Measured once: 598 MB across two albums.) The
   script chowns the four dirs and then *proves* a uid-1000 container can write
   to each.

2. **`soularr/beets/config.yaml`.** `run.sh` seeds this from the image **only
   when it is absent** and never reconciles it afterwards, and the image's copy
   carries `directory: /processed` — a path this stack does not mount. So:

   - A config left from before 2026-07-11 has `plugins: []`. Since beets 2.12
     **MusicBrainz is a plugin**, so beets ends up with no metadata source at
     all: every album scores zero candidates and parks in needs-review. A **0%
     import rate**, reported per album as *"no confident MusicBrainz match"* —
     which reads like a problem with that album's metadata.
   - `directory: /processed` files confident matches into a container path with
     no bind mount, so imported albums vanish on `docker compose down`, and the
     move becomes a cross-mount byte copy instead of a rename (defeating the
     single-parent `media/` mount, [delta 8](#production-fidelity-deltas)).

   The script writes the config with `directory: /media/completed` and the
   `DISCOGS_TOKEN` from `.env`, then asserts `beet version` actually loads the
   `musicbrainz` plugin. It **fails loudly** rather than leaving a config that
   cannot import. Re-run with `--force` to replace an existing config (the old
   one is kept as `config.yaml.bak.<timestamp>`).

   Diagnose by hand at any time:

   ```bash
   MSYS_NO_PATHCONV=1 docker run --rm -v "$(pwd -W)/soularr:/data:ro" \
     -e BEETSDIR=/data/beets --entrypoint beet seekr-soularr:latest version
   # "no plugins loaded"  => broken, nothing can ever import
   ```

Then confirm it's actually working — see [§8 Verifying end-to-end](#8-verifying-end-to-end).

### Access points once it's up

| What | URL / command | Credentials |
|------|---------------|-------------|
| Seekr web UI | http://127.0.0.1:8000/ui | user `admin` / password `seekr-dev-admin` |
| Seekr API docs | http://127.0.0.1:8000/docs | — (`SEEKR_ENABLE_DOCS=1`) |
| Seekr API | `http://127.0.0.1:8000` | header `X-API-Key: example-seekr-api-key` |
| Soularr API/UI (stack 1) | http://127.0.0.1:8265 | `/api/status` open; control, `/api/queue`, `/api/stats`: header `X-API-Key: drive-test-key` (see [delta #6](#production-fidelity-deltas)) |
| Soularr API/UI (stack 2) | http://127.0.0.1:8266 | as stack 1, key `test-soularr-api-key` — same daemon, second stack ([§1.1](#11-the-fleet-more-than-one-download-stack)) |
| slskd | **not published** — `docker exec slskd ...` / `docker exec slskd2 ...` only | web login `slskd`/`slskd` |

All host ports bind to `127.0.0.1` (loopback), matching prod. slskd is internal-only by
design ([delta #2](#production-fidelity-deltas)).

---

## 5. Everyday use

For a drive, use `./start-test-env.sh` ([§0](#0-start-here)); the commands below are for
working on a running stack.

```bash
docker compose up -d --build        # (re)build and (re)start; rebuilds changed source
docker compose ps                   # service status + health
docker compose logs -f soularr      # follow Soularr driving searches/downloads
docker compose logs -f seekr        # follow Seekr
docker compose restart soularr      # apply a new wanted list / config.ini change now
docker compose down                 # stop & remove containers (KEEPS the DB volume + host dirs)
docker compose down && docker compose up -d   # clean restart, same data
```

`docker compose down` never touches the external `seekr-profile-db` volume or the host
`media/`/`slskd/`/`soularr/` dirs, so your seeded library and downloads survive restarts.
To wipe the DB and start over, re-run `./seed-db.sh`.

---

## 6. Controlling the load

The wanted set = the workload. Three tools set it:

| Tool | Marks wanted | Gives you |
|---|---|---|
| `mark-wanted.sh` | albums already `owned=0` | search load, some transfers |
| `unown-popular.py` | famous albums it **unowns first** | reliable transfer + import load |
| `seed-db.sh` | first N `owned=0` rows, at seed time | search load only |

### `mark-wanted.sh` — curated, repeatable, no downtime

Replaces the entire wanted list with up to `PER_ARTIST` (default 15) distinct-title studio
albums (`release_type='Album'`, `owned=0`) for each artist in `wanted-artists.txt`. It runs
`mark_wanted.py` *inside the live `seekr` container*, so the stack stays up.

```bash
# Edit wanted-artists.txt (one artist per line; #-comments and blanks ignored), then:
./mark-wanted.sh                    # ~300 albums across the default 20 artists
PER_ARTIST=25 ./mark-wanted.sh      # deeper catalogue per artist → more load
docker compose restart soularr      # apply now (else Soularr picks it up at its next
                                    #  wanted refresh, every 900s)
```

The default 20 artists (Pink Floyd, The Beatles, Radiohead, Daft Punk, …) are
household names that reliably return real Soulseek results.

**Caveat:** this library is Discogs-sourced and most rows lack MusicBrainz IDs/artwork, so a
"studio album" can't be told apart from bootleg/live variants by metadata. Prolific artists
(Dylan, Miles Davis) will pull in some bootlegs. Trim `wanted-artists.txt`, lower
`PER_ARTIST`, or prune afterward for a cleaner set.

### `unown-popular.py` — transfer load on demand, for testing Soularr

The other two tools can only flag albums the library **already** says are unowned, and in
this Discogs-seeded database that residue is bootlegs, live sets and interview discs that
never match on Soulseek. You get a wanted list that generates searches and almost no
transfers — which is fine for profiling the search path and useless for testing anything
downstream of it. The download-failure, claim-release and beets-import paths are only
reachable by albums that actually *arrive*.

This script manufactures that load the other way round: it takes studio albums by
household-name artists — the ones that reliably download — and **unowns** them, so the
same albums can be fetched again.

```bash
# Runs INSIDE the seekr container; it writes the live DB the server is reading.
docker compose exec -T seekr python < unown-popular.py
```

It picks up to `PER_ARTIST` (4) distinct-title `release_type='Album'` rows for each of 18
artists — up to 72 albums — sets `owned=0, wanted=1, monitored=1` on them, and **clears the
existing wanted set first**, so the queue afterwards is exactly what the script chose.
Edit `ARTISTS` / `PER_ARTIST` at the top to resize the run.

**It writes `/db/seekr.db`, not `/data/seekr.db`.** `/data` holds a stale copy and the seed
backup; writing there changes nothing the running Seekr reads, and the script looks like it
worked. This is the same path `$SEEKR_DB_PATH` resolves to (see [§8](#8-verifying-end-to-end)).

**It deletes `album_claims` rows for the albums it picks, and that line is load-bearing.** A
lease left over from an earlier run hides its album from *every* stack, including the one
holding it — Seekr's claim `SELECT` excludes all live claims, the caller's own included. So
without the delete, a re-run marks albums wanted that no downloader can ever be handed, and
the fleet sits idle in front of a full queue for no visible reason.

**Unowning is safe here and only here.** It flips a DB flag; no files are touched, and the
albums are re-imported by beets when they land. It is still a destructive edit to the
wanted/owned state, so keep it to this environment — `./seed-db.sh` recreates the volume
from scratch if you want the seeded ownership back.

#### Why this is the efficient way to test Soularr

A run that downloads real albums exercises the parts that only break under real conditions:
the window and its admit pool, the per-peer download blocklist, claim release on failure,
the beets import tail, and the wanted-list removal that follows a successful import. The
claim-lifecycle work of 2026-09-04 was verified this way, and two of its defects were found
by *running* it rather than by reading the diff.

Watch the two numbers that have to track each other:

```bash
# Leases Seekr thinks each stack holds:
curl -s -H "X-API-Key: example-seekr-api-key" http://127.0.0.1:8000/downloader/workers

# What each stack is actually working. /api/status is keyless; 8265 is stack 1,
# 8266 is stack 2 (see "Access points").
for p in 8265 8266; do curl -s "http://127.0.0.1:$p/api/status"; echo; done
```

A stack's leases should equal `admitted + pending + checked_out + importing`. If leases sit
near the ceiling while those are near zero, claims are stranded. `checked_out` is the one
that is easy to miss — albums claimed and being searched are in neither `pending` nor
`admitted`, so without it a busy stack reads exactly like a stranded one.

`python e2e-harness/probe_fleet.py disjoint` asks a stricter version of the same question
(no album claimed twice, every stack holding work) and is the faster check when you just
want a pass/fail; the two commands above are what you watch while a run is in flight.

New wanted albums no longer need `docker compose restart soularr`. Claiming is
demand-driven, so a stack with a free window picks them up within about a minute (the
empty-claim backoff); it is the whole-wanted-list *eviction* read that still waits for
`wanted_refresh_interval`.

#### Don't wait on a download to reach a stack STATE

When what you are testing is a *state* — drained, paused-and-drained, shutting down with
albums still in flight — do not sit and wait for the in-flight albums to finish. One
unlucky peer will hold a single album for tens of minutes and there is no signal telling
you that is what is happening: the log just keeps emitting plausible progress.

Measured 2026-09-06 on one album (Pink Floyd – *A Saucerful of Secrets*): retries are
**per file**, capped at 5 attempts each, with escalating backoff — `attempt 2/5, requeue
in 60s`, `3/5 … 120s`, `5/5 … 480s`. Seven files retrying independently kept the stack at
`admitted: 1, transferring: 1` for **over 40 minutes**, and cancelling its transfers did not
reset anything — it escalated the attempt counter and bought another 8-minute backoff.
None of this is a bug; it is the retry ladder working. It is simply not something to
schedule a test around.

**Force the state instead: cancel the album's live transfers in slskd.** That is exactly
what a peer going away looks like, so Soularr's own failure handling runs for real — no
state is faked — and the stack drains within a poll or two.

```bash
# 1. List what is still live (anything whose state is not "Completed, *").
#    The slskd API key is PER STACK: slskd/slskd.yml and slskd2/slskd.yml hold
#    different strings (50 and 36 chars here), and using the wrong one against
#    the other stack gives a bare 401. Scope the match to the api_keys block --
#    slskd.yml has an earlier unrelated `key: ~`, and `my_api_key:` itself
#    matches a naive /key:/, so both of the obvious greps return junk.
KEY=$(awk '/api_keys:/{f=1} f && /^[[:space:]]+key:/{print $2; exit}' slskd/slskd.yml)
docker exec slskd sh -c "wget -q -O - --header='X-API-Key: $KEY' \
  http://localhost:5030/api/v0/transfers/downloads" > ./dl.json
#    Redirect to a RELATIVE path, not /tmp: the redirect runs on the host, and
#    Git Bash's /tmp is not the /tmp Windows Python resolves -- the same trap §8
#    documents for /db/seekr.db. Writing ./dl.json then reading it back works
#    from both.

# 2. Cancel each live transfer (username + file id from that JSON).
docker exec slskd sh -c "wget -q -O - --method=DELETE --header='X-API-Key: $KEY' \
  'http://localhost:5030/api/v0/transfers/downloads/<username>/<file-id>'"
```

Two things that cost time here:

- **Cancel without `?remove=true`.** The terminal records it leaves behind are the litter
  you need if you are testing anything that mops slskd up; removing them as you cancel
  leaves nothing to observe. Measured: 49 terminal transfers remained after a drain, and
  the paused-and-drained sweep took them to 0.
- **Read that JSON as UTF-8.** It carries characters outside cp1252 (album titles like
  *Hardwired… to Self‐Destruct* use U+2010), so on Windows a bare `json.load(open(...))`
  or an unset `PYTHONIOENCODING` dies with a `UnicodeDecodeError`/`UnicodeEncodeError`
  that reads like a corrupt response. Use `open(..., encoding='utf-8')` and
  `PYTHONIOENCODING=utf-8`.

**To pick albums by state rather than by grepping logs, use `/api/queue`.** It returns
`album_id`, `state`, `import_state`, `bytes_done`, `bytes_total` per album, which is how
you select a cohort of "downloading, not yet importing" albums and then watch precisely
those ids through to `Removed album … from Seekr wanted list (imported)`. That is the
honest shape of a pause test: albums admitted *before* the gate closed, tracked
end-to-end while the stack stays paused. Watching albums that were *already* importing
proves only that the import thread survives.

```bash
curl -s http://127.0.0.1:8266/api/queue    # 8265 = stack 1, 8266 = stack 2
```

### `seed-db.sh` — baseline, run at seed time

Marks `WANTED_TARGET` (default 300) unowned albums wanted while seeding. This is a *search*
load, not a transfer load (see §4). Override with `WANTED_TARGET=500 ./seed-db.sh`, or seed a
throwaway volume with `VOLUME=seekr-scratch-db ./seed-db.sh`. Re-running it recreates the
volume from scratch — use it to reset, not to tweak a running stack.

**The copy is verified, and that is not paranoia.** The script used to `cp` the multi-GB
database into the volume and trust it. On 2026-08-15 that produced a **silently corrupt copy**
on this box: the source verified `ok`, the copy was byte-for-byte the same *size*, and
`quick_check` on the copy reported b-tree pages referenced twice. A bulk read of a >1 GB file
across Docker Desktop's Windows file sharing is the suspect. Nothing downstream would have
noticed — the container starts, most queries work, and whatever you then measured in this
environment would be quietly wrong.

So the copy now goes through SQLite's own page-level backup API where that is safe, **every**
path ends in a mandatory `quick_check` that aborts the seed rather than handing you a bad
database, and a failed copy is retried. It is not simply "always use `backup()`" because of
the WAL: reading a source read-only requires `immutable=1`, and `immutable=1` does **not**
read `-wal` — so backing up straight from a source with a hot WAL would silently seed a
database missing every transaction still sitting in it. A clean container stop does not
checkpoint, so that WAL is routinely non-empty. When one is present the script copies both
files and lets SQLite replay the WAL on first open; the `quick_check` covers that path too.

---

## 7. Profiling

Soularr statistics are **on** (`enable_stats=True` in `config.ini`; `stats.db` lands under
`soularr/`), and Soularr's WebUI stats page (http://127.0.0.1:8265) shows per-run / per-album
/ per-file numbers.

The container **CPU-attribution ladder** works unchanged against these containers:

1. `docker stats` — coarse per-container CPU/mem.
2. `docker top soularr` — processes in the container.
3. `/proc/<pid>/task` per-thread jiffy deltas — per-thread attribution without ptrace
   (works on these containers and on prod). See the `container-cpu-attribution` memory for
   the ready-to-paste thread-sampler one-liner.
4. In-container `process_time` micro-benchmarks for a suspected hot function.

**Where a thread is blocked: py-spy.** Both Soularr containers carry `cap_add: [SYS_PTRACE]`
(test environment only), so `py-spy` can read the daemon's stacks. `pyspy-soularr.sh` installs
it into a container on first use and finds the daemon's pid:

```bash
./pyspy-soularr.sh dump                 # every thread of both daemons, now
./pyspy-soularr.sh dump soularr2        # one stack
./pyspy-soularr.sh watch 30 40 &        # dump a stack whenever its /api/status heartbeat is
                                        # >30 s old (every 20 s while it stays stale, 40 max)
ls pyspy-dumps/                         # gitignored; delete when done
```

The heartbeat is published by the driver's 5 s poll, so a stale one means the driver thread
is stuck, and the `monitor_downloads_windowed` thread in the dump names the call it is stuck
in. This is how F-16 of `docs/superpowers/reports/2026-09-28-test-env-config-drive.md` was
chased. The host's `.venv` also has `py-spy` (for a hung local pytest run: `.venv/Scripts/py-spy
dump --pid <pid>`); it cannot attach to processes inside the Docker VM.

This is the clean stack to reproduce transfer-path CPU work such as the bulk-transfer
polling and folder-cache issues documented in the project memories
(`soularr-bulk-transfer-polling`, `soularr-idle-cpu-folder-cache`).

**To dial load up/down for a profiling run:** grow/shrink the wanted set (§6), and/or tune
Soularr's window in `soularr/config.ini` (`[Download Settings] max_admitted_albums` /
`max_transferring_albums`, `[Search Settings] search_workers`). Most `config.ini` settings
hot-reload — the daemon watches the file's mtime; a few are baked at startup and need
`docker compose restart soularr` (they're listed in the `[Daemon]` comment block in the file).

---

## 8. Verifying end-to-end

After first run, confirm the whole triangle is live before you trust any measurement:

```bash
# Seekr healthy and serving the wanted list:
curl -s -H "X-API-Key: example-seekr-api-key" http://127.0.0.1:8000/health
# sqlite3 ships in the image. Run it via `sh -c '… "$SEEKR_DB_PATH" …'` so the
# container DB path never appears as a leading-slash token on the host command
# line — otherwise Git Bash rewrites `/db/seekr.db` into a Windows path.
docker exec seekr sh -c \
  'sqlite3 "$SEEKR_DB_PATH" "SELECT count(*) FROM albums WHERE wanted=1 AND monitored=1 AND owned=0;"'

# slskd logged into Soulseek (look for Connected / LoggedIn):
docker exec slskd sh -c 'wget -qO- --header="X-API-Key: example-slskd-api-key-for-local-testing" http://localhost:5030/api/v0/application' 2>/dev/null | head
docker compose logs slskd | grep -i -E "connected|logged in"

# Soularr searching/downloading:
docker compose logs -f soularr

# Bytes actually landing on disk:
ls -R media/slskd_downloads | head
```

A healthy first run reaches slskd `Connected`/`LoggedIn`, Soularr begins searching within a
cycle, audio appears under `media/slskd_downloads/` (then moves to `media/completed/`), and
Seekr's downloader panel shows non-zero stats.

---

## 9. Testing builds

Because the stack builds Seekr and Soularr from your working tree, it's the fastest way to
confirm a source change works in a real, integrated container — not just in unit tests.

**Test a Seekr change:**

```bash
# ...edit Seekr source in the repo root...
docker compose up -d --build seekr        # rebuild only seekr; other services untouched
docker compose logs -f seekr              # watch it boot + run migrations over the seeded DB
docker compose ps                         # wait for STATUS = healthy
```

Then exercise the change via the UI (http://127.0.0.1:8000/ui) or the API docs
(http://127.0.0.1:8000/docs). The `verify` skill in this repo documents driving a Seekr
instance for end-to-end checks and applies directly here.

**Run the unit suite (host, not the container):**

```bash
# From the repo root. ~3.2k tests, about 6 minutes
# (measured 2026-08-15: 3242 passed / 1 skipped / 609 subtests in 359 s).
./.venv/Scripts/python.exe -m unittest discover -s tests    # Linux/macOS: .venv/bin/python
./.venv/Scripts/python.exe -m pytest tests/ -q              # pytest also works if installed
```

Two traps worth knowing before you lose time to either:

- **The suite cannot run inside the container.** The Seekr image ships server modules only —
  there is no `/app/tests` and no `pytest`. `docker exec seekr python -m pytest` fails with
  `No module named pytest`, which reads like a broken environment and isn't.
- **Use the repo's `.venv`, not a bare `python`/`py -3.14`.** A system interpreter without
  `Pillow` fails *collection* on 16 test modules (`art_cache` imports `PIL` at module scope),
  so you get a wall of import errors that look nothing like a test failure. `requirements-dev.txt`
  on top of `requirements.txt` is what makes the suite runnable.

**Test a Soularr change:**

```bash
# ...edit ../soularr source...
docker compose up -d --build soularr
docker compose logs -f soularr
```

**Notes for build-testing:**

- `--build` only rebuilds; Docker layer-caches unchanged steps, so iterating is quick.
- A `Dockerfile` gotcha to remember: Seekr's Dockerfile copies server modules **by explicit
  name**. A brand-new top-level `.py` must be added to the `COPY` line or the container
  crashes on import (see the `dockerfile-explicit-copy-list` memory). Testing here catches
  that immediately — the container won't reach `healthy`.
- Seekr runs schema migrations on every boot against the seeded 1.3 GB DB; the healthcheck
  `start_period` is **90 s** to allow for it, deliberately matched to prod's (raised
  2026-07-29 after m021's FTS backfill measured 29 s over 1.41M albums). Keeping the two
  the same is the point of this stack, so change both or neither. A migration bug shows up
  as a boot failure in `docker compose logs seekr`. For scale: a single `CREATE INDEX` over
  the ~1.8M-album production DB measures ~33 s even when the indexed column is entirely
  NULL and the resulting index is empty — SQLite still scans every row to evaluate a
  partial index's `WHERE`. Budget accordingly before assuming an added index is free.
- **A stale image runs stale migrations.** The DB is only ever as current as the *image* that
  booted it — `docker compose up -d` (no `--build`) reuses a cached `seekr-seekr:latest`, so a
  migration you just added to source won't run and its table will be silently absent (this bit
  us: `album_files`/m017 missing until a rebuild). Always `up -d --build seekr` after touching
  `migrations.py` or any server module you rely on, and confirm the tail of
  `docker compose logs seekr` lists the new `Applying migration:` line.
- **Iterating on a module without a rebuild:** `docker cp db.py seekr:/app/db.py` (and so on)
  drops changed modules straight into the running container, which is much faster than a
  rebuild when you only want to exercise a function. Two caveats, both easy to be caught by:
  the **running uvicorn has already imported the old modules**, so the live API keeps the old
  behaviour until restart — this only helps for `docker exec seekr python -c ...` style checks
  in a fresh process; and **a restart silently reverts to the image's copies**, so a result you
  cannot reproduce after a restart was never really tested. Rebuild (`up -d --build seekr`)
  before believing any end-to-end result. Note that copying in `migrations.py` means an
  unexpected restart will apply the new migrations to the seeded volume.
- The **`seekr` CLI is not in the server image** (the Dockerfile ships server modules only).
  To run `seekr scan` / `import-collection` / `own` etc., use the `seekr-collection-agent`
  image, which bundles the CLI ([§13](#13-building-a-real-owned-collection-from-mediacompleted)).
- To test against a **fresh** DB (e.g. verifying migrations from a clean state), re-run
  `./seed-db.sh` then `docker compose up -d` — or, for a genuinely empty DB, reset the volume
  per [§13.1](#131-reset-to-a-fresh-db).

### 9.1 `e2e-harness/` — driving the running stack

The unit suite runs on the host against fakes. `e2e-harness/` is the other half: **67
tracked scripts that drive the stack you just started**, in a real browser or against
the real source APIs. Nothing here is collected by pytest — each file is a standalone
script with a `main()`, run deliberately, because each one costs real time, real
upstream requests, or both.

Two kinds of script live here, and they run in different places.

#### Browser-driven tests (`test_*.py`, `drive.py`, `recon.py`)

`drive.py` is the shared harness. It runs **inside the seekr container** — the host has
no browsers, the container ships Playwright's Chromium for the Spotify importer — logs
in through the real login form as a real user, and hands the caller a live page. Every
console error, page error and failed request is captured, so a silently-broken HTMX
swap or a blank CSRF token surfaces as a finding instead of passing quietly. It knows
three logins, one per permission group:

| Role | Username | Password |
|---|---|---|
| admin | `admin` | `seekr-dev-admin` |
| user | `pix` | `seekr-dev-user` |
| downloader | `user` | `seekr-dev-dl` |

```bash
# Copy the harness plus the test you want into the container, then run it there.
docker compose cp e2e-harness/drive.py seekr:/tmp/
docker compose cp e2e-harness/test_core_ui.py seekr:/tmp/
docker compose exec -e PYTHONPATH=/app:/tmp seekr python /tmp/test_core_ui.py
```

`PYTHONPATH=/app:/tmp` is not optional: a script run from `/tmp` puts `/tmp` on
`sys.path`, not `/app`, so `import db` fails without it. Screenshots land in
`e2e-harness/screenshots/` (git-ignored).

| Script | What it drives |
|---|---|
| `test_core_ui.py` | Library, artist and album surfaces. |
| `test_admin.py` | Settings, users, download log, CSRF. |
| `test_settings.py` | Settings save + users CRUD against the **real** field names. |
| `test_imports.py` | Every import surface. |
| `test_oneclick_add.py`, `test_oneclick_add2.py` | The one-click Add / Hide controls on an importer's ambiguity list. |
| `test_add_happy.py`, `test_add_poll.py` | One-click Add, happy path and badge-resolution behaviour. |
| `test_merge.py`, `test_merge_flags.py`, `test_split.py` | The merge and split flows end to end, verifying the DB afterwards — including that a merge never loses `owned`/`wanted`/`monitored` on a collapsed album. |
| `test_roles_mutate.py` | Whether a non-admin session can drive the artist-page mutations (it must not). |
| `test_owned_bytes.py` | The owned-album byte paths — audition, Range requests, ZIP. |
| `test_identity.py` | The admin **Identity** page — the identity gate's four logs. Checks the rendered counts against the DB, and two things a unit test structurally cannot: that the page renders in **milliseconds at 2.4M `album_provenance` rows** (it took 3.1–7.5 s before m031's partial index), and that it holds **zero** forms/buttons/inputs *counted in the DOM* rather than grepped from the HTML. |
| `test_remaining_paths.py` | The UI actions nothing else covers. |
| `test_player_shell.py`, `seed_player_scratch.py` | **Host-side, no stack** — see below. The global player and the `hx-boost` shell: the sign-in form must not be boosted, a boosted nav landing on `/login` must really navigate, and a click on the seek thumb must not freeze the progress bar. |
| `test_player_queue_logic.py` | **Host-side, no server at all.** The pure queue logic in `static/player-queue.js`, injected from disk into a blank page in system Edge — the unit layer for the player's JS, which pytest cannot execute. |
| `test_player_v2.py [section ...]` | **Host-side, no stack**, same scratch instance as `test_player_shell.py`. Player v2 in the browser, one section per feature (smoke, layout, persist, downloader, loop, autocontinue, close, clear, enqueue, robust, minors, review2, queue). The seed now holds three albums — Dummy (1994, 30 s tracks), Portishead (1997) and Massive Attack's Mezzanine (1998) with 4 s tracks — a Portishead → Massive Attack similarity row, and a downloader `dl` / `test-password`. Each section was first run red before its feature landed; do the same for a new one. |
| `recon.py` | Dumps the actionable controls on each page, so a targeted test can be written against real selectors instead of guessed ones. |

##### `test_player_shell.py` runs differently from everything above it

It does **not** use `drive.py`, does **not** run in the container, and does not need
the stack up. `seed_player_scratch.py` builds its own DB and music root (three
generated 30-second WAVs — the progress bar can only be tested against audio that
actually decodes), and the drive runs on the host against **system Edge**
(`channel="msedge"`), because Playwright's browsers are not installed here and
`playwright install` fails on this host.

```bash
./.venv/Scripts/python.exe test-environment/e2e-harness/seed_player_scratch.py /tmp/pscratch
SEEKR_DB_PATH=/tmp/pscratch/seekr.db SEEKR_API_KEY=verifykey \
  SEEKR_INSECURE_COOKIES=1 SEEKR_SESSION_SECRET=verifysecret \
  ./.venv/Scripts/python.exe -m uvicorn main:app --host 127.0.0.1 --port 8765 &
./.venv/Scripts/python.exe test-environment/e2e-harness/test_player_shell.py
```

Both env vars are load-bearing: without `SEEKR_API_KEY` startup aborts outright
(`JSON API is unauthenticated`), and without `SEEKR_INSECURE_COOKIES=1` the session
cookie is `Secure`, a plain-http client drops it, and every assertion sees HTTP 200
with the **sign-in page** body instead of the page it asked for.

**A green run proves nothing by itself** — these three defects are all "the page
quietly does the wrong thing", so each check passes against a tree where the defect
is absent for the wrong reason. Confirm the drive still detects them by checking the
pre-fix files out, restarting uvicorn (templates are cached, static is not), re-running,
then restoring. Against `0d07baa` the control run shows 0 error nodes and no `#player`
on sign-in, 18 nav links still on screen behind the sign-in form, and the seek bar
frozen at 2 while the audio ran 2.13 → 5.66.
| `check_fleet_config.py` | **Fleet.** Static, no containers: does any stack share a Soulseek account, media tree, slskd, API key or worker_name? Run before bringing a stack up. See [§1.1](#11-the-fleet-more-than-one-download-stack). |
| `probe_fleet.py` | **Fleet.** `workers` / `disjoint` / `guard` / `expiry` against the running stacks. `disjoint` also cross-references each stack's log against who holds the lease. |
| `fleet_fixture.py` | **Fleet.** Runs *inside* the seekr container; builds and drops the duplicate-artist collision fixture through `db`'s own helpers. Driven by `probe_fleet.py guard`. |
| `probe_import_fence.py` | **Fleet.** Runs *inside* a soularr container; drives the real import seam (`claims.may_import`) against the real Seekr. |
| `probe_notify_transport.py` | **Fleet.** Runs *inside* the seekr container; posts through the real `notify.send` to a loopback HTTP server and reads back what arrived on the wire. Contacts nothing outside the container. |
| `reset_pw.py` | Resets a test account's password when you've locked yourself out. |

#### Live probes (`probe_*.py`, `adjudicate_*.py`, `disamb.py`)

These are **measurement instruments for the collection-provenance work**, not tests —
they answer a question and print a number, and the numbers they produced are quoted in
[the provenance spec](../docs/superpowers/specs/2026-08-02-collection-provenance-design.md).
They are kept so those figures stay reproducible. Most are read-only; several are
two-phase, building evidence on the **host** from the snapshots and then running the
real source clients **in the container** so the proxy rotator and rate-limit profile are
the production ones.

The one you are most likely to want:

```bash
# What would the identity gate decide on YOUR library, before it decides anything?
# Phase 1 (host): build reference sets from the beets tags + the seekr snapshot.
./.venv/Scripts/python.exe test-environment/e2e-harness/probe_a5_verdicts.py build 60 > rs.json
# Phase 2 (container): run the real clients over them. Writes nothing.
docker compose cp rs.json seekr:/tmp/rs.json
docker compose cp e2e-harness/probe_a5_verdicts.py seekr:/tmp/
docker compose exec -e PYTHONPATH=/app seekr python /tmp/probe_a5_verdicts.py run /tmp/rs.json
```

> **Read the docstring before quoting any probe's figure.** Several carry an explicit
> statement of what their run can and cannot say — `probe_a5_verdicts.py`'s refusal rate,
> for instance, was a *ceiling* on the build it was written for. A figure lifted out of a
> probe's output without its caveat is how this project produced four wrong answers to the
> same question.

`disamb.py` deserves one note of its own: it holds a **frozen copy** of the
same-named-group bucket rule that B5 retired from `artistmerge.py`. Eight live probes
import its group set and the figures they measured have to stay reproducible. Nothing in
Seekr reads that rule any more, and nothing should — it is a historical instrument.

`slskd_transfers.py` / `diff_transfers.py` / `mark_real.py` are the transfer-side
equivalents: snapshot slskd's download list, diff two snapshots, or force a real transfer
so there is something to measure. `beets_probe.py` reports what beets' autotagger would
actually decide about a staged album, read-only.


---

## 10. Configuration reference

### `.env` (Seekr) — local test values, do **not** reuse on any exposed host

`.env` is **git-ignored** (repo-root `.gitignore`), so it's local to your box — create it
by hand from the keys below; it is not part of a fresh checkout.

| Key | Value here | Meaning |
|-----|-----------|---------|
| `SEEKR_API_KEY` | `example-seekr-api-key` | Enforced on API calls; must match `[Seekr] api_key` in `soularr/config.ini`. |
| `SEEKR_UI_PASSWORD` | `seekr-dev-admin` | Seeds the bootstrap `admin` web login. |
| `SEEKR_INSECURE_COOKIES` | `1` | Drops the cookie `Secure` flag so sessions work over plain `http://localhost`. |
| `SEEKR_ENABLE_DOCS` | `1` | Serves interactive API docs at `/docs`. |
| `DISCOGS_TOKEN` | set | Set to exercise live Discogs sync/search; blank = browse the imported DB only. |
| `PROXY_URL` / `RATE_LIMIT_PROFILE` / `PROXY_IP_COUNT` | `http://100.64.10.14:3128` / `proxy` / `13` | **13-IP tailnet proxy rotator.** `PROXY_IP_COUNT` tells the limiter how many egress IPs to rotate across — it unlocks parallelism, relaxes per-IP rate limits, and scales both server-side sync concurrency and the `seekr` importer's default worker count. **Prod runs 13 too, so this is no longer a delta** ([delta #4](#production-fidelity-deltas), re-measured 2026-08-28 — the "15 here / 6 in prod" this row used to claim were both wrong). |

| `SEEKR_CHECKIN_HOST_ALLOWLIST` | `soularr,soularr2` | **REQUIRED HERE, and a fresh `.env` without it breaks both stacks.** Self-registration bounds a stack's self-asserted `advertise_url` to the tailnet (`100.64.0.0/10`, design D10). This environment reaches its stacks by **docker DNS name** — `http://soularr:8265` — so without this allowlist Seekr answers every check-in `422`, neither stack ever joins, and (by design D8) neither claims or downloads anything. The stacks stay **up** and log the reason on a countdown, so the symptom is "two healthy containers doing nothing". **Production stacks are on the tailnet and need no entry.** |
| `SEEKR_PROVE_IDENTITY` | unset (⇒ **on**) | The identity gate. It defaults on, so this stack proves cross-reference ids against a reference set rather than guessing them from a name — the same as prod. It is the only setting that can make an import add fewer artists than it requested, so if you are profiling import throughput, know which side of it you are measuring. Override in `.env` or live from `/ui/settings`. |

`SEEKR_DB_PATH=/db/seekr.db` and `SOULARR_URL=http://soularr:8265` are set in
`docker-compose.yml`, not `.env`.

### `soularr/config.ini` — pre-wired, prod-shaped

Already points `[Seekr] host_url` at `http://seekr:8000`, `[Slskd] host_url` at
`http://slskd:5030`, uses beets for tagging, and carries production-intent `[Search Settings]` /
`[Download Settings]` / `[Daemon]` tuning. Every key is commented inline in the file. The
transfer dirs (`download_dir`, `processed_dir`, `needs_review_dir`) all point at subdirs of the
single `/media` mount — see [delta #8](#production-fidelity-deltas) for why that matters.

### `slskd/slskd.yml` — slskd settings, no Soulseek account

An API key Soularr authenticates with; download slots 100 / upload slots 5. The Soulseek
account is NOT here: it comes from `.env` (`SLSKD1_SLSK_*`, `SLSKD2_SLSK_*`), which
`start-test-env.sh` rotates every run. slskd reads this file after the environment, so a
`soulseek.username` here would override the rotated one.

---

## 11. Troubleshooting

| Symptom | Cause / fix |
|---------|-------------|
| `seed-db.sh`: `../data/seekr.db not found` | The real DB isn't on the box. You need `<repo>/data/seekr.db` first ([§2](#2-prerequisites)). |
| Seekr crash-loops with **"attempt to write a readonly database"** | The DB volume is owned by root. `seed-db.sh` runs as root and `chown`s the volume to `1000:1000` at the end — re-run it. Seekr runs as uid 1000. |
| Seekr won't reach `healthy` on a new build | Check `docker compose logs seekr`. Common: a new top-level module missing from the Dockerfile `COPY` list, or a migration error ([§9](#9-testing-builds)). |
| Lots of searches, ~no downloads | You're on the generic `seed-db.sh` wanted set (obscure albums). Run `./mark-wanted.sh` + restart soularr ([§6](#6-controlling-the-load)). |
| slskd never shows `LoggedIn` | Check outbound internet and `docker compose logs slskd`. The test Soulseek account may be rate-limited if hammered. |
| Soularr crash-loops right after a `down`/restart | It was `SIGKILL`ed mid-drain, leaving a stale lock. `stop_grace_period` is 60 s to avoid this; if it happens, `docker compose down` fully, then `up`. |
| Bootlegs/live albums in the wanted set | Expected — Discogs library lacks metadata to filter them. Trim `wanted-artists.txt` or prune. |
| Can't open slskd's web UI | Intentional — it's internal-only. Use `docker exec slskd ...`, or temporarily publish a *non-colliding* host port if you must watch transfers live. |

---

## 12. Remote-collection mode: the collection-agent

This is a **different feature** from the transfer-load triangle above and a **separate,
opt-in overlay** — it does not run in the default stack. Use it to build, connect, test,
and profile the `collection-agent` container: the image that lets a remote Seekr serve a
music collection over a Tailscale tailnet without holding the files itself. One container
does two jobs against the same read-only `/music` mount — a byte-serving agent (`/read`
with HTTP Range, port `8266`) and the bundled `seekr` CLI you scan the collection with.
Background: the `remote-collection-mode` memory, `collection-agent/README.md`, and the
Phase-5 profiling hand-off `docs/remote-collection-phase5-profiling.md`.

**How it changes the stack:** the overlay adds a `collection-agent` service and flips the
**seekr** service into `SEEKR_COLLECTION_MODE=remote` (`SEEKR_COLLECTION_URL=http://collection-agent:8266`).
In remote mode Seekr answers all listings/sizes from its own DB manifest (`album_files`)
and asks the agent only for **bytes** — so downloads and audition stream through the agent.
Everything else (DB volume, Soularr, slskd) is unchanged, so you keep the seeded library.

> **Only the music you put under `agent-music/` is actually playable.** The 1.27M seeded
> Discogs albums have no files on this box, so streaming/downloading them in remote mode
> just fails to reach bytes. You make a collection "real" by dropping files under
> `agent-music/` and scanning them (§12.3) — that scan creates the owned albums + manifests
> Seekr can then serve.

### 12.1 Build

Both the agent image and (if changed) Seekr build from your working tree. Always pass
**both** compose files so the overlay is in effect:

```bash
cd test-environment

# Drop some real music to serve first (git-ignored). A handful of tagged albums
# is plenty for functional testing; use a large sample only for scale profiling.
cp -r /path/to/some/albums/* agent-music/

# Build + start the transfer-load stack AND the agent, with seekr in remote mode.
docker compose -f docker-compose.yml -f docker-compose.agent.yml up -d --build
docker compose -f docker-compose.yml -f docker-compose.agent.yml ps   # wait for healthy
```

The agent image is built from the **repo root** (context `..`) so it can copy the shared
`pathsafe.py`, `collection_agent.py`, and the `seekr` CLI — the same rule as
`collection-agent/README.md`. It reaches `healthy` once `/health` answers and reports
`/music` mounted.

> Typing `-f docker-compose.yml -f docker-compose.agent.yml` on every command is tedious.
> Either `export COMPOSE_FILE=docker-compose.yml:docker-compose.agent.yml` for the session,
> or keep both flags — this README spells them out so it's unambiguous which stack you mean.

### 12.2 Connect (how the wiring works)

The overlay pre-wires the two-way contract; you shouldn't need to touch it:

- **Seekr → agent (bytes):** `SEEKR_COLLECTION_URL=http://collection-agent:8266`, authed with
  `SEEKR_COLLECTION_KEY=collection-dev-key` sent as `X-API-Key`. Must match the agent's own
  `SEEKR_COLLECTION_KEY` (it does — both are set to `collection-dev-key` in the overlay).
- **agent → Seekr (scan push):** the bundled CLI pushes owned albums + manifests to
  `SEEKR_URL=http://seekr:8000` with `SEEKR_API_KEY=example-seekr-api-key` (the same key the rest of
  the stack already uses).

Confirm the agent is up and can see the music, then that Seekr flipped to remote mode:

```bash
CF="-f docker-compose.yml -f docker-compose.agent.yml"

# Agent healthy + /music mounted (root_present should be true):
docker compose $CF exec collection-agent \
  python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8266/health').read().decode())"

# Seekr booted in remote mode (mode=remote, and the agent reachable):
curl -s -H "X-API-Key: example-seekr-api-key" http://127.0.0.1:8000/health
docker compose $CF logs seekr | grep -i "collection"   # remote-mode config line at boot
```

If `root_present` is false, the `agent-music/` bind came up empty — see the Windows mount
note in [§11 Troubleshooting](#11-troubleshooting) additions below.

### 12.3 Populate the manifest (scan from inside the agent)

The bundled CLI runs *next to the files* and pushes each owned album's metadata + file
manifest to Seekr. This is what makes the dropped music show up as owned, playable albums:

```bash
CF="-f docker-compose.yml -f docker-compose.agent.yml"

# First time (or after adding music): full scan to backfill manifests. Paths default
# to /music, and SEEKR_URL/SEEKR_API_KEY are already set on the service.
docker compose $CF exec collection-agent seekr scan

# Later, after appending albums: incremental (signature-cached; cache persists on /data).
docker compose $CF exec collection-agent seekr scan --incremental
```

> Per the `scan-incremental-flag` memory, `--incremental` won't repair DB-side ownership
> drift — run a full `seekr scan` once after any DB reseed (`./seed-db.sh`).

Verify the manifest landed (these rows are what remote mode serves):

```bash
docker compose $CF exec seekr sh -c 'sqlite3 "$SEEKR_DB_PATH" "SELECT count(*) FROM album_files;"'   # >0 after a scan
docker compose $CF exec seekr sh -c 'sqlite3 "$SEEKR_DB_PATH" "SELECT count(*) FROM albums WHERE owned=1;"'
```

### 12.4 Test end-to-end

Browse the scanned albums in the Seekr UI (http://127.0.0.1:8000/ui, `admin` /
`seekr-dev-admin`) and confirm the byte path works through the agent:

```bash
CF="-f docker-compose.yml -f docker-compose.agent.yml"

# Pick an owned album id that has files:
AID=$(docker compose $CF exec -T seekr sh -c 'sqlite3 "$SEEKR_DB_PATH" "SELECT album_id FROM album_files LIMIT 1;"' | tr -d '\r')

# The /ui/albums/... byte endpoints are session-gated (a bare curl gets 303 →
# /login), so log in first and keep the session cookie in a jar:
JAR=$(mktemp)
curl -s -c "$JAR" -b "$JAR" -o /dev/null \
  -d 'username=admin' -d 'password=seekr-dev-admin' \
  http://127.0.0.1:8000/login

# Audition (Range stream) — should return 200/206 with bytes:
curl -s -b "$JAR" -o /dev/null -w 'stream ttfb=%{time_starttransfer}s http=%{http_code}\n' \
  "http://127.0.0.1:8000/ui/albums/$AID/stream?index=0"

# Mid-file Range — should return 206 with exactly the requested byte count:
curl -s -b "$JAR" -H 'Range: bytes=100000-200000' -o /dev/null -w 'range http=%{http_code} bytes=%{size_download}\n' \
  "http://127.0.0.1:8000/ui/albums/$AID/stream?index=0"

# Whole-album ZIP download — streams N sequential agent /read calls, one per track:
curl -s -b "$JAR" -o /dev/null -w 'download total=%{time_total}s speed=%{speed_download}B/s http=%{http_code}\n' \
  "http://127.0.0.1:8000/ui/albums/$AID/download"

# Watch the agent actually get hit for bytes while the above run:
docker compose $CF logs -f collection-agent   # /read?path=… entries per file
```

A healthy remote setup: the UI shows the `agent-music/` albums as owned with working
play/download links, streams return `206` for a mid-file `Range`, ZIP downloads complete,
and the **agent** logs a `/read` per file (Seekr never hits it just to render a page —
listings come from the DB). This is also the fastest way to build-test an agent or
`storage.RemoteStorage` change: edit the source, `up -d --build collection-agent` (or
`seekr`), and re-run the two curls.

### 12.5 Profile

The Phase-5 hand-off `docs/remote-collection-phase5-profiling.md` is the full playbook
(what's already optimized, the candidates C1–C4, and the go/no-go bars). This overlay **is**
its "Option B" environment — production-shaped DB state plus the agent. Key points when
profiling here:

- **Inject latency — localhost hides the whole problem.** On a same-host bridge the agent is
  ≈ local, making every latency-sensitive result look pointless. Add tailnet-like RTT on the
  agent's interface (the overlay already grants `NET_ADMIN`); the slim image lacks `tc`, so
  install `iproute2` first:
  ```bash
  CF="-f docker-compose.yml -f docker-compose.agent.yml"
  docker compose $CF exec -u 0 collection-agent sh -c 'apt-get update && apt-get install -y iproute2'
  docker compose $CF exec -u 0 collection-agent tc qdisc add dev eth0 root netem delay 15ms 3ms
  # compare 15ms (direct WireGuard), 40ms, 80ms (relayed/DERP worst case); remove with:
  docker compose $CF exec -u 0 collection-agent tc qdisc del dev eth0 root
  ```
- **Measure the two workloads separately:** audition TTFB (cold vs warm, full vs mid-file
  Range) and whole-album download throughput. Run each twice — the warm number is what a
  hot-file cache (candidate C2) would improve. Compare remote-mode against local-mode for the
  same file as the baseline. Commands are in the hand-off §7.
- **CPU split — Seekr vs agent.** `docker stats` on **both** containers under load; both
  should stay low (STORED zip, no transcode). For per-thread attribution without ptrace, use
  the `/proc/<pid>/task` sampler from the `container-cpu-attribution` memory (py-spy needs
  `SYS_PTRACE`, which the agent doesn't have).

### 12.6 Teardown — don't leave the stack in remote mode

The profiling stack exists for transfer load; remote mode is a separate feature. When done,
drop the overlay so Seekr returns to local collection mode:

```bash
# Stop just the overlay world (removes the agent, recreates seekr in local mode on next up):
docker compose -f docker-compose.yml -f docker-compose.agent.yml down

# Back to the normal transfer-load stack:
docker compose up -d
```

`down` keeps the `seekr-profile-db` volume and `agent-music/`; only the `collection-agent-data`
scan cache is removable with `docker volume rm collection-agent-data`.

### Additions to §11 Troubleshooting (agent overlay)

| Symptom | Cause / fix |
|---------|-------------|
| `/health` shows `root_present: false` | `agent-music/` bind came up empty. On Docker Desktop for Windows, keep the path under `C:\Users`; a Git-Bash `mktemp -d` path isn't shareable with Docker Desktop. Put files under `test-environment/agent-music/` and re-`up`. |
| Agent container refuses to start | It fails closed without a key. The overlay sets `SEEKR_COLLECTION_KEY=collection-dev-key`; if you cleared it, either restore it or set `SEEKR_COLLECTION_ALLOW_OPEN=1` (open, only on a trusted net). |
| UI shows no play/download links in remote mode | Either the scan hasn't populated `album_files` (run §12.3) or Seekr can't reach the agent — `store.available()` caches `/health` for 15s, so links appear/disappear on a 15s granularity. Check `docker compose … logs collection-agent`. |
| Seekr still in local mode after adding the overlay | `SEEKR_COLLECTION_MODE` is restart-required; it only takes effect when the seekr container is (re)created. `up -d` with both `-f` files recreates it; a bare `restart` won't apply a new mode. |
| `tc: not found` | The slim agent image has no iproute2 — install it in-container first (§12.5). |
| A one-off `collection-agent` CLI container shows `(unhealthy)` | Benign. The image's healthcheck probes the agent's `:8266`, which isn't running when you use the container for a one-off `seekr scan` / `seekr import-collection` instead of the long-lived agent server. It has no bearing on the CLI run. |

---

## 13. Building a real owned collection from `media/completed`

`seed-db.sh` gives you a huge Discogs catalogue whose owned albums have **no files**.
When you instead want a **small, real library where every owned album has actual audio +
a file manifest** — for owned-album UI, downloads/audition, and the remote collection-agent
([§12](#12-remote-collection-mode-the-collection-agent)) — build the DB from the music that
the transfer pipeline has already downloaded under `media/completed/`.

The tool is the bundled **`seekr import-collection`**: it reads each album folder's tags,
resolves/adds the artist from Discogs (pulling that artist's discography into the catalogue),
matches the downloaded album against it, marks it **owned**, and pushes the album-relative
**file manifest** (`album_files`). Unlike `seekr scan` (§12.3), which only marks *existing*
catalogue rows owned, `import-collection` **populates the catalogue from empty**, so it works
against a fresh DB.

### 13.1 Reset to a fresh DB

`import-collection` needs a running server, so the flow is: wipe the volume → boot Seekr on
the empty DB (migrations build the schema) → import.

```bash
cd test-environment

# Stop anything using the volume, then recreate it EMPTY and hand it to uid 1000
# (seekr runs as 1000; a root-owned volume => "attempt to write a readonly database").
docker compose down
docker volume rm seekr-profile-db && docker volume create seekr-profile-db
MSYS_NO_PATHCONV=1 docker run --rm -v seekr-profile-db:/db python:3.14-slim chown -R 1000:1000 /db

# Boot ONLY seekr on the fresh DB (no soularr/slskd needed to import).
# --build matters: the built image can lag your working tree, and a stale image
# runs stale migrations — e.g. album_files (m017) is missing, so manifest pushes
# 404. Rebuilding from source guarantees the current schema.
docker compose up -d --build seekr
```

Confirm the schema is current (and empty):

```bash
docker exec seekr sh -c 'sqlite3 "$SEEKR_DB_PATH" \
  "SELECT (SELECT count(*) FROM albums) albums, (SELECT count(*) FROM album_files) files;"'
# expect: 0|0   — and no error about a missing album_files table
```

### 13.2 Import

The **seekr image does not bundle the `seekr` CLI** (the CLI ships for the collection host,
not the server). Run the importer from the **`seekr-collection-agent` image**, which does
bundle it (plus `mutagen`/`tqdm`), as a one-off container on `profile-net`:

```bash
# Build the CLI-bearing image once (repo root context).
docker build -f ../collection-agent/Dockerfile -t seekr-collection-agent:latest ..

# Import media/completed. PROXY_IP_COUNT sets client concurrency (one worker per
# egress IP); SEEKR_URL/API_KEY point the pushes at the running server. The
# DISCOGS_TOKEN that drives artist resolution lives on the SERVER (.env), not here.
WINPATH="$(pwd -W)/media/completed"
MSYS_NO_PATHCONV=1 docker run -d --name seekr-import --network profile-net \
  -v "${WINPATH}:/import:ro" \
  -e SEEKR_URL=http://seekr:8000 -e SEEKR_API_KEY=example-seekr-api-key \
  -e PROXY_IP_COUNT=13 \
  seekr-collection-agent:latest \
  seekr import-collection /import

docker logs -f seekr-import          # watch it resolve artists + mark owned
```

**What to expect:**

- **The first pass is slow, and the proxy only partly helps.** Each new artist triggers a
  full server-side Discogs discography sync; deep discographies (Bowie, Miles Davis, the
  Rolling Stones) dominate the time, and a single artist's sync is largely sequential. The
  15-IP proxy parallelizes *across* artists (≈2× here), not within one — so budget minutes,
  not seconds, on a first import.
- **`album_files` stays 0 until the very end.** Manifests flush in one batch after all
  workers join; a 0 mid-run is normal.
- The one-off container reports `(unhealthy)` — benign (see the §12 troubleshooting note).

### 13.3 Re-run to recover transient misses, and handle the rest

`import-collection` is idempotent — re-running **skips already-monitored artists** (no
re-sync) and just retries matching, so it's cheap. Run it a second time to recover albums
whose artist add hit a transient Discogs error the first time (in this collection the re-run
recovered Pink Floyd's *Dark Side of the Moon*, Radiohead, Tame Impala, and the Rolling
Stones):

```bash
docker rm seekr-import 2>/dev/null
# ...repeat the docker run from §13.2...
```

Albums still unmatched after a re-run fall into two buckets, reported in the import
summary's **UNMATCHED ALBUMS** list:

- **No source IDs in the tags → name-search fallback.** A folder whose files carry no
  MusicBrainz/Discogs id can only be matched by an artist/title *name* search. When the
  artist name is **ambiguous on Discogs** (e.g. *Taylor Swift* has two same-named artists),
  the importer can't safely pick one and skips it. Fix by monitoring the correct Discogs
  artist by hand (`seekr` add / the UI) or re-tagging the files with a source id, then
  re-running.
- **Genuinely not found** — a bootleg/obscure release with no Discogs match. Expected for a
  Soulseek-sourced collection; leave it or curate it out.

### 13.4 Verify

```bash
docker exec seekr sh -c 'sqlite3 "$SEEKR_DB_PATH" \
  "SELECT count(*) owned FROM albums WHERE owned=1;
   SELECT count(*) manifest_rows FROM album_files;"'

# List owned albums with their file counts:
docker exec seekr sh -c 'sqlite3 -header -column "$SEEKR_DB_PATH" \
  "SELECT ar.name artist, al.title, count(af.relpath) files
     FROM albums al JOIN artists ar ON ar.id=al.artist_id
     LEFT JOIN album_files af ON af.album_id=al.id
    WHERE al.owned=1 GROUP BY al.id ORDER BY ar.name, al.title;"'
```

Now browse the owned albums in the UI (http://127.0.0.1:8000/ui). Their **bytes are served
in LOCAL mode out of the box**: the seekr service mounts `./media/completed` read-only at
`/music` and sets `SEEKR_MUSIC_ROOT=/music`, which is what enables audition, HTTP-Range
streaming, the per-album and discography ZIPs, and `download_log` accounting. (Blank
`SEEKR_MUSIC_ROOT` suppresses every download link, so the symptom of that pair being absent
is not an error — it is a UI with no download controls at all.) Confirm:

```bash
docker exec seekr sh -c 'ls /music | head'          # artist dirs, not empty
curl -s -o /dev/null -w '%{http_code} %{size_download}\n' \
  -H 'Range: bytes=100000-200000' -b "$JAR" \
  'http://127.0.0.1:8000/ui/albums/<owned_album_id>/stream?index=0'
# expect: 206 100001
```

To serve the same bytes over the collection-agent instead, point the agent's `agent-music/`
at the same `media/completed` tree and follow
[§12](#12-remote-collection-mode-the-collection-agent) — the manifests this import wrote are
exactly what remote mode serves.

---

## Production-fidelity deltas

This env aims to mirror the real prod server (a different Linux host); the operator diffs
these manually. Items 1–3 are forced by this Windows test box.

1. **DB on a named volume** (`SEEKR_DB_PATH=/db/seekr.db`, volume `seekr-profile-db`) instead
   of a `./data` bind mount — concurrent SQLite opens (Soularr's wanted-list reads + Seekr's
   sync worker) wedge Docker Desktop's Windows file-share locking on a bind mount. Prod
   (Linux) keeps the DB wherever it normally lives. *(The `../data/seekr.db` that is bind-
   mounted into the seekr container at `/data` is unused for the DB — `SEEKR_DB_PATH` overrides
   it; that mount only shares the art/importer caches.)*
2. **slskd not host-published** — WinNAT reserved port ranges + an existing slskd on this host
   make host binds fail. Prod publishes slskd's ports normally.
3. **Images built from local source** for seekr/soularr vs prod's pre-built
   `registry.example/seekr:latest` / `registry.example/soularr:latest`. Same source; verify the tag and
   any prod build args.
4. **Proxy pool size — no longer a delta.** This env routes Seekr's outbound source traffic
   through a **13-IP** tailnet proxy rotator (`PROXY_URL=http://100.64.10.14:3128`,
   `PROXY_IP_COUNT=13`, `RATE_LIMIT_PROFILE=proxy`), and **prod runs 13 too**
   (operator-confirmed 2026-08-28). Egress headroom therefore matches prod and a wall-clock
   figure taken here transfers directly.

   *This item previously claimed 15 here and 6 in prod, implying ~2.5× more headroom than
   prod had. Both numbers were wrong.* Re-measured 2026-08-28 by counting distinct exit
   addresses over 30 consecutive connections through the rotator — exactly 13, agreeing
   with `PROXY_IP_COUNT=13` and with the 13 lanes each source client builds. Re-check with:

   ```bash
   for i in $(seq 1 30); do curl -s -x "$PROXY_URL" https://api.ipify.org; echo; done      | sort -u | wc -l
   ```

   Still set `PROXY_IP_COUNT` to match the pool you are profiling against — the pool can be
   grown, so this number is a current fact, not a constant.

   **`RATE_LIMIT_PROFILE` must stay `proxy` for any of that to apply.** Under `default`,
   `PROXY_IP_COUNT` is inert and every source client runs **one lane** at single-IP citizen
   rates however many IPs the pool has. That was this env's setting until 2026-08-02 and it
   is worth knowing what it cost: measured at one lane, a Discogs discography listing plus
   its per-master type lookups ran at **~0.5 req/s**, against the ~15 req/s a prod run of
   13,738 artists in ~7 h implies — roughly an order of magnitude slow, in the direction
   where an estimate taken here looks comfortable and is wrong. A full sync was not viable.

   `.env` is **not tracked**, so a fresh checkout does not inherit this. Confirm the lane
   count on any environment you did not set up yourself — one lane per source means the
   profile is wrong, not that the pool is small:

   ```bash
   docker exec seekr python -c "
   import sync; reg = sync.build_sources_from_env()
   for n in ('discogs','musicbrainz','deezer'):
       print(n, len(getattr(reg, n)._pool._lanes))"
   # expect: one lane per egress IP, i.e. PROXY_IP_COUNT each (13 today), NOT 1
   ```

   **Lanes only pay off under concurrency, so measure it that way.** A lane still throttles
   at the source's per-IP floor, and one thread borrows one lane at a time — so a
   *sequential* loop is no faster on 15 lanes than on 1 and will look like the change did
   nothing. Measured on this box against Discogs `/releases/{id}`, same 15 lanes throughout:

   | Shape | Rate |
   |---|---|
   | sequential, one thread | 0.35 req/s |
   | 15 threads over 15 lanes | **3.54 req/s** (30/30, no 429s) |

   The ceiling here is round-trip latency through the tailnet proxy (~4 s per call), not the
   rate limiter — so throughput scales with worker count until the per-IP floor binds.
   `MAX_WORKERS` unset auto-tracks `PROXY_IP_COUNT`, which is what you want.
5. **Secrets** — test env uses the known dev `SEEKR_API_KEY` / `SEEKR_UI_PASSWORD` and the test
   Soulseek account; prod uses real secrets.
6. **Soularr control keys are fixed test values** — `config.ini` has no `[API] api_key`; each
   stack takes its key from `SOULARR_API_KEY` in `docker-compose.yml` (`drive-test-key` on
   soularr, `test-soularr-api-key` on soularr2) and declares it to Seekr at check-in, so Seekr's
   fan-out can pause/stop/resume/import both. `/api/status` stays open; control, `/api/queue` and
   `/api/stats` need the key. Prod uses real secrets.
7. **Resource limits** — only Seekr's prod limits are visible in the repo (`docker-compose.yaml`:
   pids 512 / cpus 2.0), replicated here. Its `mem 2g` is NOT: the operator removed that limit
   from production long ago (Seekr uses ~650 MB there). slskd/soularr limits, `TZ`, and
   `SCRIPT_INTERVAL` are replicated from repo prod-intent files — confirm against the real prod
   soularr/slskd compose.
8. **Transfer dirs on a SINGLE parent mount** — soularr mounts `./media` once and `config.ini`
   points `download_dir`/`processed_dir`/`needs_review_dir`/`duplicates_dir` at the
   `media/{slskd_downloads,completed,to_review,duplicates}` subdirs. This is deliberate: with
   *separate* bind mounts (as prod currently has), a completed-album move between them is
   cross-mount, so `os.rename` fails `EXDEV` and `shutil.move` falls back to a full recursive
   byte copy+delete — profiled as ~50% of soularr's on-CPU time under download load (import
   threads), plus the same cost again in the beets `move: yes` step. A single parent mount makes
   those moves intra-mount renames (verified: 0 byte-copies). **Recommend prod adopt the same
   layout:** replace the three soularr binds with one
   `/mnt/data/soularr_downloads:/mnt/data/soularr_downloads` and point the config paths (and
   beets `directory`) at the subdirs.

---

## Related

- Design spec: `docs/superpowers/specs/2026-07-10-profiling-test-environment-design.md`
- Project memories: `profiling-test-environment`, `container-cpu-attribution`,
  `soularr-bulk-transfer-polling`, `soularr-idle-cpu-folder-cache`,
  `dockerfile-explicit-copy-list`, `local-dev-environment`.
