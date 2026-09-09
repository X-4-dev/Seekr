# Seekr collection agent

Runs on the machine that holds your music collection and lets a remote Seekr
server serve that collection over a Tailscale tailnet — so Seekr is decoupled
from the files. This one container does two jobs against the same read-only
`/music` mount:

1. **Byte-serving agent** (`collection_agent.py`, port `8266`) — streams file
   contents with HTTP Range so Seekr can proxy downloads and audition
   (`<audio>` seeking) straight through.
2. **Collection inventory** (`/list`, `/inventory`) — the server's scan walks
   the collection through these. Each artist folder is parsed *here*, next to
   the files, and returned as one answer: a full scan costs roughly one request
   per artist directory rather than one per file. The parse has to happen on
   this side because duration comes from the decoded audio header rather than a
   tag, and ID3v1/APEv2 live at the file *tail*.
3. **`seekr-agent`** — the operator CLI. One HTTP call per command, straight to
   the Seekr API. `docker exec collection-agent seekr-agent scan` starts a
   **server-side** scan and tails it.

## Configuring the Seekr server side

The agent is only half of it — the server has to be told to use it. Set these on
the **seekr** service, not here:

| Setting | Value | Notes |
| --- | --- | --- |
| `SEEKR_COLLECTION_MODE` | `remote` | Default is `local` (read the files from a mount). **Restart required** — the mode is snapshotted at boot so no in-flight request can switch backends mid-stream. |
| `SEEKR_COLLECTION_URL` | `http://<agent-tailnet-ip>:8266` | Blank disables remote mode even when the mode is `remote`, falling back to local. |
| `SEEKR_COLLECTION_KEY` | the shared secret | Must match the agent's `SEEKR_COLLECTION_KEY`. Sent as `X-API-Key` on every `/read` and `/stat`. Held as a secret: env-only, never stored in the DB, and masked in the Settings UI. |

The two keys point in **opposite directions** and are easy to transpose:
`SEEKR_COLLECTION_KEY` authenticates *Seekr → agent* (byte reads), while
`SEEKR_API_KEY` authenticates *agent → Seekr* (the CLI's scan pushes). Getting
them the wrong way round fails at the first download with a `403`, not at
startup.

Seekr keeps answering **listings and size previews from its own DB**, so an
album with no `album_files` manifest is invisible to downloads no matter how
healthy the agent is — see [Troubleshooting](#downloadsaudition-404-in-the-ui-get-uialbumsiddownloadpreview--404).

> **Rehearse it locally first.** `test-environment/` has a ready-made overlay
> (`docker-compose.agent.yml`) that runs Seekr in remote mode against this agent
> on one box, with copy-pasteable verification for Range streams and ZIP
> downloads, plus teardown that returns the stack to local mode. See
> [§12 Remote-collection mode](../test-environment/README.md#12-remote-collection-mode-the-collection-agent).

## Topology

```
┌─────────────── Tailscale tailnet (ACL-restricted) ───────────────┐
│                                                                  │
│   Seekr server  ──/list, /inventory, /read (X-API-Key)──▶  coll- │
│   (anywhere)                                             ection- │
│                 ◀──seekr-agent: API calls───────────────  agent  │
│                                                     (by the mount)│
└──────────────────────────────────────────────────────────────────┘
                                                      /music (ro)
```

The agent is defense-in-depth behind the tailnet ACL: bind it to the tailnet
(or loopback) only, and require the shared key.

## Build

Built from the **repo root** (it copies the shared `pathsafe.py`,
`collection_agent.py`, and the `seekr` CLI):

```sh
docker build -f collection-agent/Dockerfile -t seekr-collection-agent .
```

## Run

```sh
docker run -d --name collection-agent \
  -v /path/to/your/music:/music:ro \
  -v collection-agent-data:/data \
  -e SEEKR_COLLECTION_KEY=<shared-secret> \
  -e SEEKR_URL=http://<seekr-tailnet-ip>:8001 \
  -e SEEKR_API_KEY=<seekr-api-key> \
  -p 8266:8266 \
  seekr-collection-agent
```

Then scan the collection from inside the container (paths default to `/music`):

```sh
docker exec -it collection-agent seekr-agent scan --incremental
# Run a FULL scan (omit --incremental) once to backfill the file manifests:
# on first deploy of the manifest feature, and after any DB rebuild/restore
# (which leaves albums owned but their album_files manifest empty). Incremental
# skips unchanged dirs, so it never re-walks them to rebuild the manifest.
docker exec -it collection-agent seekr-agent scan
```

## Diagnostics

The image bundles the [`seekr-diag`](../README.md#diagnostics) suite with
`SEEKR_DIAG_ROLE=agent`, so the collection-side diagnostics run next to the
files:

```sh
docker exec collection-agent seekr-diag doctor      # mount, server reach + key, mutagen, /data, disk
docker exec collection-agent seekr-diag files       # zero-byte audio, audio-less album folders, root junk
docker exec collection-agent seekr-diag resolution  # folders the scan binds to the wrong artist
```

`resolution` needs the monitored-library data the server holds; it fetches it
automatically over the server API using the same `SEEKR_URL` / `SEEKR_API_KEY`
the bundled CLI uses. Server-side commands (`proxy`, `sync`, `albums`, `db`,
`dedupe`) are refused here with a pointer to run them in the seekr container;
`seekr-diag --help` lists what's available.

## Environment

| Variable | Default | Purpose |
| --- | --- | --- |
| `SEEKR_COLLECTION_ROOT` | `/music` | Directory the agent serves (and the CLI scans). |
| `SEEKR_COLLECTION_KEY` | *(unset)* | Shared secret Seekr sends as `X-API-Key`. **Required** — the agent fails closed without it. |
| `SEEKR_COLLECTION_ALLOW_OPEN` | *(unset)* | Set to `1` to run with no key on a fully trusted tailnet (not recommended). |
| `SEEKR_AGENT_HOST` / `SEEKR_AGENT_PORT` | `0.0.0.0` / `8266` | Agent bind address. |
| `SEEKR_URL` | `http://localhost:8000` | Seekr server base URL the CLI pushes to (use the tailnet IP, e.g. `http://100.64.0.x:8001`). |
| `SEEKR_API_KEY` | *(unset)* | Seekr server API key for the CLI's pushes (the reverse direction from `SEEKR_COLLECTION_KEY`). |
| `SEEKR_API_KEY` | the Seekr API key | Used by `seekr-agent` to reach the server. Note this points the OPPOSITE way to `SEEKR_COLLECTION_KEY`. |
| `SEEKR_HTTP_TIMEOUT` | `300` | Per-request timeout for the CLI's calls, seconds (floor 60). **Raise it if a scan reports `artists_add_recovered`** — that counter means the server finished an add after the client had given up. `POST /artists` makes the server add *and* initial-sync the artist inline, and POST is never retried. Measured in production: one add took the server **771s**. The scan now recovers such an add by asking what the server holds and matching on the cross-reference it sent, so the folder still gets owned; the counter is the signal that the budget is too tight. |
| `XDG_CACHE_HOME` | `/data` | Where the incremental-scan signature cache persists (mount `/data`). |

## Endpoints

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| GET | `/health` | none | Liveness + whether `/music` is mounted (container healthcheck). |
| GET | `/read?path=<rel>` | `X-API-Key` | Stream a file (Range → `206`/`200`/`416`). |
| GET | `/stat?path=<rel>` | `X-API-Key` | `{size, mtime}` (fallback/diagnostic). |

`path` is relative to `SEEKR_COLLECTION_ROOT`; `..`, absolute paths, backslashes
and symlink escapes are refused (`pathsafe`, shared with the server).

## Troubleshooting

### Downloads/audition 404 in the UI (`GET /ui/albums/<id>/download/preview` → 404)

In remote mode Seekr lists an album's files from its **DB file manifest**
(`album_files`), not by asking this agent — the agent only streams bytes. When
that manifest is empty for an album there's nothing to list, so the download and
audition actions 404 even though the album shows as owned (the button renders on
`owned` + `path`, which can both be set while the manifest is missing).

The manifest goes empty whenever ownership survives but `album_files` doesn't —
most often **after a DB rebuild or restore**, or when only
a scan has run (`--incremental` skips unchanged dirs, so it never
re-walks them to rebuild the manifest).

Confirm it's the manifest, against the **Seekr server's** DB (not this agent).
Open it **read-only** — these are diagnostic reads against a live WAL database,
and `file:…?mode=ro` keeps them from taking a write lock or creating sidecars:

```sh
# one album (id from the 404 URL):
sqlite3 "file:seekr.db?mode=ro" "SELECT count(*) FROM album_files WHERE album_id=<id>;"
# library-wide — owned albums vs. those missing a manifest (equal == all empty):
sqlite3 "file:seekr.db?mode=ro" "SELECT
  (SELECT count(*) FROM albums WHERE owned=1 AND path IS NOT NULL),
  (SELECT count(*) FROM albums a WHERE a.owned=1 AND a.path IS NOT NULL
     AND NOT EXISTS (SELECT 1 FROM album_files f WHERE f.album_id=a.id));"
```

Fix: run a **full** scan (omit `--incremental`) from inside the agent so it
re-walks every album dir and re-pushes the manifest for all owned albums:

```sh
docker exec -it collection-agent seekr-agent scan
```

It's working when `POST /albums/files` shows up in the Seekr server log and the
`album_files` count above climbs past 0. The scan pushes over
`SEEKR_URL`/`SEEKR_API_KEY`; if those are wrong the scan runs but silently reaches
nothing (no `/albums/*` calls in the Seekr log) — a transposed tailnet IP in
`SEEKR_URL` is an easy way to hit this.
