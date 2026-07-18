# Seekr collection agent

Runs on the machine that holds your music collection and lets a remote Seekr
server serve that collection over a Tailscale tailnet — so Seekr is decoupled
from the files. This one container does two jobs against the same read-only
`/music` mount:

1. **Byte-serving agent** (`collection_agent.py`, port `8266`) — streams file
   contents with HTTP Range so Seekr can proxy downloads and audition
   (`<audio>` seeking) straight through.
2. **Bundled `seekr` CLI** — so you run `seekr scan` (and `sync`, `own`, …)
   *inside* this container, next to the files, with no separately installed
   CLI. The scan pushes each owned album's metadata and **file manifest** to
   the Seekr server; Seekr then answers listings and size previews from its own
   DB and only asks this agent for bytes.

Seekr reaches this agent with `SEEKR_COLLECTION_MODE=remote` +
`SEEKR_COLLECTION_URL` / `SEEKR_COLLECTION_KEY` (Phase 4).

## Topology

```
┌─────────────── Tailscale tailnet (ACL-restricted) ───────────────┐
│                                                                  │
│   Seekr server  ──HTTP /read?path=… (X-API-Key)──▶  collection-  │
│   (anywhere)    ◀──scan pushes: /albums/own,/files,…──  agent    │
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
docker exec -it collection-agent seekr scan --incremental
# Run a FULL scan (omit --incremental) once to backfill the file manifests:
# on first deploy of the manifest feature, and after any DB rebuild/restore
# (which leaves albums owned but their album_files manifest empty). Incremental
# skips unchanged dirs, so it never re-walks them to rebuild the manifest.
docker exec -it collection-agent seekr scan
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
| `SEEKR_MUSIC_ROOT` | `/music` | Scan root for the CLI (so `seekr scan` needs no path arg). |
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
`seekr scan --incremental` has run (incremental skips unchanged dirs, so it never
re-walks them to rebuild the manifest).

Confirm it's the manifest, against the **Seekr server's** DB (not this agent):

```sh
# one album (id from the 404 URL):
sqlite3 seekr.db "SELECT count(*) FROM album_files WHERE album_id=<id>;"
# library-wide — owned albums vs. those missing a manifest (equal == all empty):
sqlite3 seekr.db "SELECT
  (SELECT count(*) FROM albums WHERE owned=1 AND path IS NOT NULL),
  (SELECT count(*) FROM albums a WHERE a.owned=1 AND a.path IS NOT NULL
     AND NOT EXISTS (SELECT 1 FROM album_files f WHERE f.album_id=a.id));"
```

Fix: run a **full** scan (omit `--incremental`) from inside the agent so it
re-walks every album dir and re-pushes the manifest for all owned albums:

```sh
docker exec -it collection-agent seekr scan
```

It's working when `POST /albums/files` shows up in the Seekr server log and the
`album_files` count above climbs past 0. The scan pushes over
`SEEKR_URL`/`SEEKR_API_KEY`; if those are wrong the scan runs but silently reaches
nothing (no `/albums/*` calls in the Seekr log) — a transposed tailnet IP in
`SEEKR_URL` is an easy way to hit this.
