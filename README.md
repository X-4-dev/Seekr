# Seekr

[![tests](https://github.com/X-4-dev/Seekr/actions/workflows/test.yml/badge.svg)](https://github.com/X-4-dev/Seekr/actions)

Seekr is a self-hosted music collection tracker. You tell it which artists you follow; it pulls their full discographies from Discogs, MusicBrainz, and Deezer, tracks which albums you own, and gives you a list of everything you're still missing.

The core use case is a **wanted list**: mark artists or individual albums as wanted, and seekr returns those releases with full track listings, ready to hand off to a download client or shopping list.

Artists are source-agnostic — each is anchored on whichever service first identified them (Discogs, MusicBrainz, or Deezer) and cross-referenced to the others opportunistically. This means an artist who only exists on MusicBrainz or Deezer can still be tracked without a matching Discogs entry.

---

## Table of contents

- [How it works](#how-it-works)
- [Limitations](#limitations)
- [Quick start](#quick-start)
- [Web UI](#web-ui)
- [Configuration](#configuration)
- [Tuning workers and rate limits](#tuning-workers-and-rate-limits)
- [Walkthrough: from artist to wanted list](#walkthrough-from-artist-to-wanted-list)
- [CLI reference](#cli-reference)
- [API reference](#api-reference)
- [Artist identity](#artist-identity-proving-a-cross-reference-id)
- [Importers](#importers)
- [Related artists & discovery](#related-artists--discovery)
- [Artwork & biographies](#artwork--biographies)
- [Downloading your albums](#downloading-your-albums)
- [Auditioning owned albums](#auditioning-owned-albums)
- [Download activity log](#download-activity-log)
- [Downloader (Soularr)](#downloader-soularr)
- [Deployment & security](#deployment--security)
- [Troubleshooting](#troubleshooting)
- [Data & backups](#data--backups)
- [Project structure](#project-structure)
- [Diagnostics](#diagnostics)
- [Architecture](#architecture)
- [Local development](#local-development)
- [Extending seekr](#extending-seekr)

---

## How it works

1. **Add an artist** — seekr anchors them on one of three sources (Discogs, MusicBrainz, or Deezer), then fills in the other two. Where the caller supplies evidence — an id from a file tag, an ISRC, a barcode, a catalogue number — the missing ids are **proved** against it rather than guessed from a name search (see [Artist identity](#artist-identity-proving-a-cross-reference-id)). Where it does not, a name search still runs and the id it returns is recorded as a guess.
2. **Sync** — albums are upserted into a local SQLite database. Duplicate titles from different sources are merged, with the highest-priority source winning. Release types are normalised across sources to one of: Album, EP, Single, Compilation, Live, Soundtrack, Remix, Mixtape, Demo, or Other. All releases are kept — nothing is filtered. MusicBrainz wins on release-type classification (it has the richest vocabulary) while other metadata follows the configured source priority.
3. **Ownership** — mark albums as owned via the API, CLI, or by importing a tagged music collection (which reads tag IDs for accurate artist resolution). Owned albums drop out of the missing/wanted lists.
4. **Wanted list** — mark artists or albums as wanted. seekr fetches track listings for those albums (trying each configured source in priority order) and exposes them via `/wanted`.

Track listings are fetched lazily — by default only for monitored, unowned albums — and only when a wanted flag is set or a sync is triggered. Owned albums are skipped by default (you already have them), but a sync can opt into fetching their track listings too: `POST /sync` with `--owned-tracks` (owned only) or `--all-tracks` (owned + missing). See the [CLI](#cli-reference) and [Sync API](#sync) sections.

---

## Limitations

- **No push notifications** — there's no webhook or notification system. You poll `/wanted` or run the CLI to check for new releases.
- **Per-IP rate limits on all three sources** — Discogs (60/min), MusicBrainz (~60/min), and Deezer (~600/min) all throttle by source IP. A single-IP sync of a large library can take a day or more on Discogs alone. The sync respects these limits automatically; to go faster, route through a multi-IP sticky proxy (see [Tuning workers and rate limits](#tuning-workers-and-rate-limits)).
- **A name search is still the last resort, and it is still a guess** — when an artist arrives with no evidence beyond its name (CLI `add`, the Add page, a Spotify playlist), the secondary-source id resolution does a name search and takes the best match. Ambiguous or common names ("Phoenix", "James") may pick the wrong artist on MusicBrainz or Deezer. Two things narrow this now. The [identity gate](#artist-identity-proving-a-cross-reference-id) (`SEEKR_PROVE_IDENTITY`, on by default) refuses to attach an id that a supplied reference set contradicts, and every id is stamped with its origin (`supplied` / `name` / `overlap`) so a guess is visible afterwards rather than indistinguishable from a fact. The scan and collection importers largely sidestep the problem by reading source ids straight out of your file tags.
- **The identity gate can refuse to add an artist** — it is the only setting that can. An import entry whose identity cannot be established at any door is dropped rather than added under a guessed id, and recorded in the `import_drops` table. That trade is deliberate (an artist added under the wrong id is silent; one not added is recorded), but it means a discovery import's `requested` count and its `added` count can legitimately differ. See [Artist identity](#artist-identity-proving-a-cross-reference-id).
- **Album deduplication is title-based (with a tracklist-backed second pass)** — albums from different sources are merged by normalised title at sync time. A same-titled release from two sources becomes one row. Releases whose titles differ (e.g. "Splitting The Atom" vs "Splitting The Atom EP") land as separate rows, then a post-sync **dedupe pass** (`SEEKR_DEDUPE_ALBUMS`, on by default) merges any pair whose *tracklists* prove identical and remembers the merged-away title so a later sync doesn't re-create it. With `SEEKR_DEDUPE_ACROSS_SAME_NAMED` (also on by default) that pass reaches across **same-named artist rows** too, which is what stops one row being marked owned by the scan while its twin's copy stays unowned and re-wanted forever; a row must share a *multi-track* release before it is paired, so two genuinely different same-named artists are not merged on a same-titled single. What still slips through is a genuine edition difference — a deluxe edition with bonus tracks has a different tracklist, so it stays a distinct entry by design.
- **Collaborations create multiple artist rows** — a release credited to two artists is imported under each one separately. This is intentional (you get the full discography of each contributor) but means the same album appears in two artist views.
- **Single-process server** — the container runs uvicorn with `--workers 1`. The in-process write lock, the module-level job locks (full sync, per-artist sync, add, Last.fm import, Discogs back-fill), and the `BackgroundTasks`-based scheduler all assume one process; do not scale this horizontally.

---

## Quick start

```bash
# 1. Copy the example env file and configure it
cp env.example .env
#    Edit .env and set, at minimum:
#      DISCOGS_TOKEN  — your Discogs personal access token
#      SEEKR_API_KEY  — a long random secret (e.g. `openssl rand -base64 36`).
#                       On a trusted LAN you may instead set
#                       SEEKR_ALLOW_OPEN_API=1 to run the API unauthenticated.

# 2. Start the server
docker compose up -d
```

The API is available at `http://localhost:8000`; the unauthenticated health probe is at `/health`. The interactive API docs (`/docs`, ReDoc at `/redoc`, schema at `/openapi.json`) are **off by default** — set `SEEKR_ENABLE_DOCS=1` to expose them.

> **seekr refuses to start with an unauthenticated API.** If `SEEKR_API_KEY` is unset, every JSON endpoint (add/delete artists, trigger syncs, the rate-limited source proxies) is reachable by anyone — unsafe on the open internet — so the server fails closed at boot, logging exactly how to fix it. Set `SEEKR_API_KEY`, or, only on a trusted/local network, set `SEEKR_ALLOW_OPEN_API=1` to opt into an open API deliberately. See [Deployment & security](#deployment--security).

A browser **web UI** lives at `/ui`. It's opt-in: set `SEEKR_UI_PASSWORD` to enable it (leave it blank and only the JSON API is served). From the UI you can browse and search the library, add artists, work the wanted list, filter by genre, trigger syncs, and — with your music mounted into the container — download owned albums as ZIPs. Login is a signed-cookie session; because seekr expects to sit behind TLS the cookie is `Secure` by default, so for local plain-HTTP testing set `SEEKR_INSECURE_COOKIES=1`. The full page-by-page tour, including the three permission groups, is in [Web UI](#web-ui).

> **Note:** `docker-compose.yaml` references `.env` via `env_file`. The compose stack will not start without it — even if every variable inside has its default. Create at minimum an empty `.env` (but ideally one with a real `DISCOGS_TOKEN`).

---

## Web UI

seekr ships a server-rendered browser UI (HTMX + Jinja2, no build step) served by the same uvicorn process at `/ui`. It's **opt-in**: set `SEEKR_UI_PASSWORD` to enable it (leave it blank and only the JSON API is exposed). On first run that password seeds an **admin** account; after that you manage accounts and their **permission group** from the Users page.

Login establishes a signed-cookie session, which also authorises JSON API calls — so the UI works whether or not `SEEKR_API_KEY` is set. State-changing actions carry a per-session CSRF token, and cookies are `Secure` by default (for local plain-HTTP testing set `SEEKR_INSECURE_COOKIES=1`). Failed logins are throttled in-app: 5 attempts per username and 50 across all usernames per 5-minute window, after which further attempts get a 429 until the window drains. For IP-level banning on top of that, see the CrowdSec notes in the bundled `Caddyfile`.

Three permission groups exist:

- **admin** — full access (everything below).
- **user** — browse the whole library, mark albums/artists wanted, and use the **Add**, **Last.fm** (tag and similar), **Discover**, and **Wanted** pages (including removing wanted releases and reordering the queue). They can't mark ownership, un-want from an artist page, change an artist's monitoring (the monitor control is hidden on Add/Last.fm too), run a sync, or reach Settings/Users.
- **downloader** — restricted to the Library and artist pages, sees only *owned* albums there, and can audition their tracks in the browser, download per-track, and use the per-album and full-discography ZIP downloads. Can't reach the **Download log** (that's admin-only).

Every page, control, and mutation outside a group's remit is hidden in the UI **and** refused by the server (`webauth.can_access` is the allowlist the middleware enforces).

| Page | Path | What it does |
|---|---|---|
| **Library** | `/ui` | Paged, A–Z jump-rail listing of monitored artists with images. Infinite-scroll (HTMX), search box, and a **Genres** tab that opens a genre picker; picking a genre filters the library to it. |
| **Artist detail** | `/ui/artists/{id}` | Hero image + biography, genre tags (linking into the filtered library), and the album table with sort, owned-filter, and release-type-filter controls (the type dropdown lists only the types actually present on this artist, in canonical order). Inline actions: toggle owned/wanted per album, want-all, change monitor mode, fetch a track listing on demand, re-sync the artist, delete, and (when enabled) ZIP downloads. Below the discography, a **Related Artists** strip lists the artists *you own* that Last.fm/ListenBrainz consider similar, each linking to its page (see [Related artists & discovery](#related-artists--discovery)). For an **owned** album whose files are mounted, the "tracks" panel becomes an **audition player** — click any track to play it in the browser through the global player (a persistent per-account queue with loop and auto-continue into the next owned album), plus a per-track download alongside the whole-album ZIP (see [Auditioning owned albums](#auditioning-owned-albums)). |
| **Add** | `/ui/add` | Discogs artist search → add + initial sync (runs in the background with a live status panel). A **Want** dropdown chooses what to mark wanted on add: nothing, the whole discography, or *popular releases only* (the albums holding the artist's top tracks — see `SEEKR_POPULAR_TRACKS_DEFAULT`). |
| **Last.fm tag** | `/ui/lastfm` | Import the top artists of a Last.fm tag (background job + polling status panel). Shares the Add page's monitor-mode and **Want** scope controls, plus a **Skip** offset to page past artists already imported from earlier runs. |
| **Last.fm similar** | `/ui/lastfm-similar` | Import the artists Last.fm considers **similar** to a seed artist you name — same background job, monitor-mode, Want scope, and Skip offset as the tag importer (see [Last.fm tag importer](#lastfm-tag-importer)). |
| **Spotify** | `/ui/spotify` | Import a **public Spotify playlist** — no Spotify account or API key needed (see [Spotify playlist importer](#spotify-playlist-importer)). Two modes: add every credited artist, or track-level (add primary artists and mark only the albums containing the playlist's tracks wanted). |
| **ListenBrainz** | `/ui/listenbrainz` | Import from [ListenBrainz](https://listenbrainz.org/) — MusicBrainz-native, so artists anchor straight on their MBID (see [ListenBrainz importers](#listenbrainz-importers)). Three importers on one page: the **sitewide charts** (most-scrobbled artists over a time window), **fresh releases** (the artists behind newly-out/upcoming albums, wanting those specific releases), and **similar-from-library** (seedless — fans your owned artists out to their ListenBrainz neighbours). Shares the Add page's monitor-mode / **Want** / **Skip** controls. Admins additionally get a **genre backfill** panel that fills ListenBrainz genre tags across the whole library. |
| **Discover** | `/ui/recommendations` | Artists your library keeps pointing at but you don't own yet, ranked by how many of your artists list them as related (Last.fm + ListenBrainz similarity). One-click **Add** pulls a recommendation into the library (marking its popular releases wanted), reusing the Add page's background job. See [Related artists & discovery](#related-artists--discovery). |
| **Queue** | `/ui/queue` | The wanted list *and* what the downloader is doing with it. Grouped by artist, with bulk un-want and a plain-text export at `/ui/wanted.txt`. Artist groups can be **dragged into a manual order**; that order is persisted and drives the order the downloader works the queue (it flows through `GET /wanted` — see [Step 6](#step-6--the-wanted-list)). Un-reordered artists stay in date-added (FIFO) order behind any you've ranked. Live per-album downloader state is patched in on a 15s tick from `/ui/partials/queue-states`, which does **no database work** — it returns only the states inside the downloader's admit window (tens of rows) rather than re-running the unpaged wanted scan, so the tick costs the same whether you have 50 wanted albums or 50,000. The full list refreshes rarely, and never while a selection, an open group, or a drag is in flight. `/ui/wanted` still resolves — it redirects here, because bookmarks and Soularr's docs point at the old path. |
| **Import activity** | `/ui/imports` | Reached from the Queue page ("Import history →"), and sharing its nav entry. Shows what the downloader has recently **imported** and what recently **failed**, read live from Soularr's stats rather than from seekr's own DB, and polled every 60s. This is where a wanted album that quietly stopped moving becomes visible — it's the other half of the queue: the queue says what you asked for, this says what actually landed. |
| **Sync** | `/ui/sync` | Start a full sync (skip-window, name prefix, track scope) with a live status panel, plus a "Check sources" button that probes each source's connectivity. |
| **Downloader** | `/ui/downloader` | *(admin only)* Status and control for a [Soularr](#downloader-soularr) downloader on the tailnet: live admitted/transferring/pending counts and a Run / Pause / Resume control. Liveness is read from Soularr's heartbeat (a stale one shows as **Down**), so a crashed daemon can't masquerade as running. |
| **Settings** | `/ui/settings` | Edit non-sensitive configuration live (see [Configuration](#configuration)); secrets render masked and stay env-only. Includes a restart button for keys that take effect only on restart. |
| **Users** | `/ui/users` | *(admin only)* Manage accounts: create users (with an optional **display name** distinct from the login handle), reset passwords, set the permission group (admin / user / downloader), rename, and delete users. Guard rails prevent removing or demoting the last admin. Changes bite immediately: sessions are revalidated against the user table on every request, so a delete, role change, or password reset takes effect on the target's next request — not at cookie expiry. |
| **Download log** | `/ui/download-log` | *(admin only)* Recent download and audition-stream activity — who pulled which album, from which IP, and how many bytes actually moved — with a per-IP roll-up that flags a single account seen from multiple IPs (possible account sharing). See [Download activity log](#download-activity-log). |
| **Scan collection** | `/ui/scan` | *(admin only)* Runs the [collection scan](#filesystem-scan) — walk the music collection, mark matched albums owned, record where each one lives, and push its file manifest so downloads and audition can serve it. Reports before you start whether the collection is reachable, which beats finding out in a failed run. Options mirror the [`POST /scan`](#collection-scan) body; the panel polls while the run is active and then renders the outcome: the headline counts, which **tier** bound each album, why albums matched nothing (with `--diagnose`), and which folders' tags failed to resolve. One scan runs at a time. |
| **Empty artists** | `/ui/empty-artists` | *(admin only)* A maintenance sweep of artists carrying no useful albums, split into four buckets by the remedy that fits: **re-syncable** (zero albums but linked to a source and not yet synced — a background *sync sweep* pulls the discography and marks their *popular releases* wanted), **dead at source** (zero albums, a completed sync returned nothing — a wrong or empty source link, so **delete** only), **phantom** (zero albums and no source link, so re-sync can't help — bulk **delete** only), and **empty shells** (they list releases but you own none — **add to Wanted**, with a *Want* dropdown choosing the popular releases only (default) or the whole unowned discography, and an optional *resync discography first* box, unticked by default, that re-pulls each artist's release list from its source before marking anything). The whole-discography scope respects each artist's monitor mode rather than forcing monitor-all, so a deliberately narrowed artist stays narrowed. Selection is per-row (whole bucket by default); the sync sweep runs sequentially through the shared per-artist-sync lock so it never contends with a manual sync. |
| **Identity** | `/ui/identity` | *(admin only)* **Read-only.** What the [identity gate](#artist-identity-proving-a-cross-reference-id) refused, disputed, quarantined and dropped — the four logs (`import_drops`, `anchor_disputes`, `proved_collisions`, and the quarantined rows of `album_provenance`) that until now were readable only from `sqlite3`. Counts across the top, then a table per category with the evidence behind each row. **It offers no verb**: nothing here dismisses, retries, adds anyway, or proposes a merge, because a finding that grows an action has become the review list the design forbids — a test fails if a form or button ever appears on it. A collision's holder links to that artist's page (navigation, not a suggestion); the remedy, if you decide two rows are one, is the merge page, which takes ids you type. Most libraries will see zeros: nothing is back-filled, so these logs start accumulating when the gate is first turned on. |
| **Merge / split artists** | `/ui/merge-split-artists` | *(admin only)* Fold one artist row into another, or move a namesake's releases off a row that holds two artists — **by row id, which the operator supplies**. The page finds nothing and suggests nothing: until August 2026 two pages did (`/ui/duplicate-artists` bucketed same-named groups by how much of a catalogue they shared, `/ui/mixed-discography` listed rows whose sources returned disjoint catalogues), and both answered "are these two rows the same artist?" by comparing two Seekr rows to each other — the question that had already failed four times, and the two pages were found contradicting each other about the same artists. What settles identity is a source catalogue or a file tag, and it lives outside Seekr's own rows. **Review merge** previews the plan — which albums move, which collapse into a release the kept row already holds, and any owned-on-two-paths warning — before anything is written, marks any cross-reference id that was only ever *guessed* from a name search, and lets the operator pick which row's ids the merged row keeps (default: the row holding the most albums, overridable). The merge is **operator-confirmed and has no undo**: it deletes the victim row(s) after moving/collapsing their albums onto the survivor. Nothing destroyed is unrecoverable in the sense that matters — a re-sync and a re-scan rebuild the same discography and ownership from source — but choosing the correct `mb_id` when prompted is what stops the twin being re-minted on the next sync. **Review split** previews which albums would move to the new row, which stay, and which are **unsettled** (carrying ids from both sides — those stay put and are listed with the sources involved, because guessing is what created the mess); the split creates or reuses a second row anchored on its own cross-reference id and moves the albums, deleting nothing. |

On the six importer pages (Last.fm tag/similar, Spotify, and the three ListenBrainz artist importers) the **result panel is itself actionable**: alongside the summary it lists the names the importer *refused to choose between* — MusicBrainz holds several distinct artists under that name — and the *namesakes* it passed over, each with its MusicBrainz disambiguation comment, a one-click **Add** that imports exactly the candidate you pick, and a **Hide** for names you've dealt with. Picking a candidate never re-asks the ambiguous question, so the guard cannot refuse your own decision.

Long-running actions (add, per-artist sync, full sync, the Last.fm tag/similar, Spotify, and ListenBrainz imports, the ListenBrainz genre backfill, and the empty-artists sync sweep) run as background tasks guarded by their own locks and surface progress through polling status panels, so a browser timeout never orphans the work. Every importer panel shows a live **`done / total` counter** rather than a static "Importing…", including a leading `0 / N` that marks the moment the importer's pre-phase (playlist scrape, chart fetch, seed gather) finished — which is the part that used to be indistinguishable from a hang. Polls still return `204 No Content` until the number actually moves, so a long run never re-announces the panel to a screen reader every two seconds.

---

## Configuration

All configuration is via environment variables. Copy `env.example` to `.env` to get started.

Non-sensitive settings can also be edited from the web UI's **Settings** page: an edit is stored in seekr's database and overrides the environment value until you reset it. Settings fall into three buckets:

- **Live** — take effect on the next request, no restart: the genre knobs, `MAX_WORKERS`, the artist-metadata knobs (`SEEKR_BIO_SOURCE`, `SEEKR_META_REFRESH_DAYS`, `SEEKR_ART_CACHE`), `SEEKR_MUSIC_ROOT`, `SEEKR_DEDUPE_ALBUMS`, `SEEKR_DEDUPE_ACROSS_SAME_NAMED`, `SEEKR_PROVE_IDENTITY`, `SEEKR_B2_REPORT_NAME_ORIGIN`, `SEEKR_POPULAR_TRACKS_DEFAULT`, the related-artists knobs (`SEEKR_BUILD_SIMILAR_GRAPH`, `SEEKR_SIMILAR_TTL_DAYS`, `SEEKR_SIMILAR_COUNT`), and `SEEKR_DOWNLOAD_LOG_RETENTION_DAYS`.
- **Restart-required** — baked into the source clients or the storage backend at startup (source priority, user agents, proxy/rate-limit shape, HTTP timeouts, `SEEKR_COLLECTION_MODE`). These are flagged "applies after restart" on the page, which offers a restart button.
- **Env-only** — sensitive values (tokens, keys, passwords, secrets, and `PROXY_URL`) are never editable from the browser and render masked.

| Variable | Required | Description |
|---|---|---|
| `DISCOGS_TOKEN` | Yes | [Discogs personal access token](https://www.discogs.com/settings/developers) |
| `MB_TOKEN` | No | MusicBrainz token — unauthenticated requests work but are more aggressively rate-limited |
| `DEEZER_TOKEN` | No | Deezer access token (most Deezer endpoints work without one) |
| `LASTFM_API_KEY` | No | Last.fm API key for the tag importer. seekr ships a bundled public key, so the importer works with no setup; set your own to use a private key's rate budget. |
| `LISTENBRAINZ_TOKEN` | No | ListenBrainz user token (free: sign in at listenbrainz.org, copy it from listenbrainz.org/settings/). Its popularity API, one of the sources behind "popular releases only", answers 401 without one, so that source is skipped. Charts, similar artists and genres work without it. |
| `SOURCE_PRIORITY` | No | Comma-separated source order for album metadata and track lookups (default: `discogs,musicbrainz,deezer`) |
| `SEEKR_DEDUPE_ALBUMS` | No | When on (default), a post-sync pass merges albums that are the same release spelled differently across sources (e.g. "Splitting The Atom" vs "Splitting The Atom EP") once their tracklists prove identical, and remembers the merged-away title so a later sync doesn't re-create it. Set to `0` to leave such duplicates as separate rows. Applies live. |
| `SEEKR_DEDUPE_ACROSS_SAME_NAMED` | No | When on (default), that same dedupe pass may also collapse a release held under a **same-named artist row**. MusicBrainz carries duplicate entities for one artist and the discovery importers add them by MBID, so the same release can end up under two rows — one marked owned by the scan, the other left unowned and re-wanted forever. A row must share a *multi-track* release before it is paired, so two genuinely different same-named artists (who can each have a single of the same name) are not merged. Set to `0` to keep the per-artist behaviour only. Applies live. |
| `SEEKR_PROVE_IDENTITY` | No | The **identity gate**, on by default. Attach a cross-reference id to a new artist only when the evidence it arrived with *proves* that id; an unproven id is attached provisionally with its catalogue quarantined, and an id nothing supports is not attached at all. Off, an id is taken from a name search and attached unless an existing row provably contradicts it — which is how one artist's discography ends up under a same-named artist's row. **This is the only setting that can cause an artist not to be added at all.** Prefer editing it in the UI (a DB override beats this file and applies live). Applies live. See [Artist identity](#artist-identity-proving-a-cross-reference-id). |
| `SEEKR_B2_REPORT_NAME_ORIGIN` | No | Report-only diagnostic, off by default. **It never writes.** On a re-POST of an artist seekr already holds, also re-prove the cross-reference ids that came from the old path's name search and log whether the evidence agrees with the id held or names a different one. Costs a full identity proof per source for most of the library, so turn it on for a deliberate scan and off again. Needs `SEEKR_PROVE_IDENTITY` on and a reference set, which only the collection scan builds. Applies live. |
| `MUSICBRAINZ_API_BASE` | No | Base URL for MusicBrainz. Empty (the default) uses `musicbrainz.org`. Point it at a private mirror's **forwarder** — e.g. `http://100.64.10.3:5001/ws/2` — to serve artist discographies and entity lookups from a local database instead of the rate-limited public API. **The forwarder, never the mirror itself**: artist *searches* still need the public API, and only the forwarder routes those. Applies after restart. |
| `SEEKR_NTFY_URL` | No | Full [ntfy](https://ntfy.sh) topic URL for alerts, e.g. `https://ntfy.sh/my-seekr-alerts`. Blank (the default) disables alerting entirely — the panel still shows a stalled download stack, but nothing is sent. Applies live. |
| `SEEKR_NTFY_TOKEN` | No | Bearer token for a **private** ntfy topic. Blank posts to an unprotected one, which is ntfy's own default and fine for an unguessable topic name — but a public topic is readable *and writable* by anyone who learns it. Env-only (secret). |
| `SEEKR_ALERT_ON_WORKER_DOWN` | No | Alert when a registered, enabled [download stack](#more-than-one-download-stack) has not claimed, renewed or released an album for 30 minutes, and again when it returns. Default `0` (**off**), so setting a notification URL for anything else does not silently start paging you about download stacks. Needs `SEEKR_NTFY_URL` too. Applies live. |
| `SEEKR_POPULAR_TRACKS_DEFAULT` | No | Default top-track count for the "popular releases only" want scope on the Add and Last.fm (tag/similar) importers: the albums containing the artist's N most-streamed tracks (Last.fm, Deezer fallback) are marked wanted. Range 1–100. Default: `10`. Applies live. |
| `SEEKR_BUILD_SIMILAR_GRAPH` | No | When on (default), each artist sync stores that artist's Last.fm + ListenBrainz similar-artists list, powering the artist page's **Related Artists** strip and the **Discover** page. Set to `0` to skip the fetch and leave those lists empty. Applies live. See [Related artists & discovery](#related-artists--discovery). |
| `SEEKR_SIMILAR_TTL_DAYS` | No | How long stored similar-artist edges stay fresh: a sync or backfill re-fetches an artist's related artists only once they're older than this, so re-syncs inside the window cost no extra API calls. Range 1–3650. Default: `30`. Applies live. |
| `SEEKR_SIMILAR_COUNT` | No | How many related artists to store per artist. Larger gives richer Related Artists / Discover lists at the cost of a bit more work during the initial backfill. Range 1–100. Default: `40`. Applies live. |
| `SEEKR_GENRE_MIN_SHARE` | No | Minimum fraction (0–1) of an artist's genre-tagged albums a genre must appear on to count as that artist's genre — drives the displayed tags, the genre filter, and the genres-page counts alike. Raise toward `0.5` for core-only genres. The aggregation is materialized into the `artist_genres` table and rebuilt automatically when this (or any other genre knob) changes, so an edit shows up on the next page load with no re-scan. Default: `0.30`. |
| `SEEKR_GENRE_MIN_ALBUMS_FOR_AGG` | No | Small-catalog fallback: artists with this many or fewer genre-tagged albums keep all their genres (too little to aggregate). Default: `2`. |
| `SEEKR_GENRE_MAX_PER_ARTIST` | No | Hard cap on genres shown per artist — of those clearing the share rule, only the top N by popularity (album count) are kept. Default: `5`. |
| `SEEKR_BIO_SOURCE` | No | Where artist biographies come from: `discogs` (default — the profile rides along free with the image fetch), `lastfm` (wiki text, reads better, one extra call per artist, CC-BY-SA with attribution), or `off`. Applies live. |
| `SEEKR_META_REFRESH_DAYS` | No | How often (days) sync re-fetches an artist's images and bio. Higher values spare the rate budget. Default: `30`. Applies live. |
| `SEEKR_ART_CACHE` | No | When on (default), sync downloads every artist image and album cover into a persistent local cache and the UI serves them from disk forever after, so artwork survives dead source URLs. Set to `0` to serve redirects to source CDNs instead. Applies live. |
| `SEEKR_ART_CACHE_DIR` | No | Directory the image cache lives in. Default: `art-cache/` next to the SQLite DB (inside the Docker `/data` volume). Images are recompressed to display size on ingest — budget very roughly ~5 KB per album cover and ~30 KB per artist image. |
| `SEEKR_API_KEY` | No | Shared secret — if set, requests must include `X-API-Key: <value>` (only `/health` and the web UI's login/static assets are exempt); a valid web-UI session also authorises requests. **When unset, seekr refuses to start** (the API would be open) unless `SEEKR_ALLOW_OPEN_API=1`. |
| `SEEKR_ALLOW_OPEN_API` | No | Opt-in escape hatch for the unauthenticated-API startup guard. With `SEEKR_API_KEY` unset, set this to `1` to let seekr boot with an open JSON API — **only** on a trusted/local network. Leave blank on anything internet-exposed. |
| `SEEKR_ENABLE_DOCS` | No | Set to `1` to serve the interactive API docs (`/docs`), ReDoc (`/redoc`), and the OpenAPI schema (`/openapi.json`). Off by default — they enumerate the whole API surface, which a public deploy needn't advertise. |
| `SEEKR_UI_PASSWORD` | No | Bootstrap admin password for the browser UI at `/ui`. On first run it seeds an `admin` account; thereafter manage accounts and permission groups (admin / user / downloader) from the Users page. Leave blank to keep the UI disabled until an account exists. The JSON API is unaffected. seekr is meant to run behind TLS — session cookies are `Secure` by default. |
| `SEEKR_INSECURE_COOKIES` | No | Set to `1` to drop the `Secure` flag on the UI session cookie, so logins work over plain `http://localhost`. **Local testing only** — never set this on a network-exposed deployment. |
| `SEEKR_SESSION_SECRET` | No | Cookie-signing secret for UI sessions. Auto-generated and persisted next to the DB on first run if unset; set explicitly only to control the value. |
| `SEEKR_SESSION_MAX_AGE` | No | UI session lifetime in seconds (signed-cookie max-age). Default: `604800` (7 days). A non-positive or non-numeric value is ignored and falls back to the default. Lower it for a shorter re-login window on shared or higher-risk deployments. |
| `SEEKR_DB_PATH` | No | SQLite database path (default: `seekr.db` locally, `/data/seekr.db` in the container) |
| `USER_AGENT` | No | User-Agent for Discogs and Deezer requests |
| `MB_USER_AGENT` | No | User-Agent for MusicBrainz (must include real contact per [MusicBrainz TOS](https://musicbrainz.org/doc/MusicBrainz_API/Rate_Limiting)) |
| `PROXY_URL` | No | Route outbound HTTP through this proxy. Designed for a connection-bound sticky proxy (e.g. HAProxy over Wireguard tunnels) that pins each persistent connection to one exit IP. Sources are per-IP throttled, so N upstream IPs lift a proxied source's ceiling by ~N. Two clients opt out for reasons of their own: MusicBrainz when `MUSICBRAINZ_API_BASE` points at the tailnet forwarder, and Deezer under `DEEZER_DIRECT` (on by default). |
| `DEEZER_DIRECT` | No | Send Deezer straight out of the host instead of through `PROXY_URL`. Deezer allows 50 req/5s **per IP** — enough for one machine — and its edge answers a hot exit IP with an opaque `403 Access Denied` HTML page rather than a 429, so rotator IPs cost Deezer reliability and buy it no rate. The tell is a URL that 403s from seekr but answers instantly to `curl` on the host. Only affects installs that *have* a proxy. Restart required. Default: on. |
| `DEEZER_DIRECT_LANES` | No | Concurrent Deezer connections in direct mode. They share the host's single IP, so the per-IP budget is split between them: this changes how much of the budget is in flight at once, never how large it is. Restart required. Default: `4`. |
| `RATE_LIMIT_PROFILE` | No | `default` (single-IP citizen rates, one lane) or `proxy` (one lane per upstream IP, each a persistent connection throttled at that source's per-IP floor) |
| `PROXY_IP_COUNT` | No | Number of upstream IPs the proxy exposes. In `proxy` mode this **is** the lane count — set it to equal your real pool size. Default: `1` (single lane). |
| `PROXY_VERIFY_LANES` | No | Set to `1` to run a startup self-check (proxy mode only) that opens `PROXY_IP_COUNT` simultaneous connections and warns if fewer distinct exit IPs are seen than lanes. Advisory; never blocks startup. Echo endpoint via `PROXY_VERIFY_ECHO_URL` (default api.ipify.org). |
| `MAX_WORKERS` | No | Default worker count for `/sync`. If unset, tracks `PROXY_IP_COUNT` (one worker per upstream IP). Override to push harder or back off without changing IP count. |
| `HTTP_CONNECT_TIMEOUT` | No | TCP/TLS connect timeout in seconds (default: 10) |
| `HTTP_READ_TIMEOUT` | No | Response read timeout in seconds (default: 30) |
| `SEEKR_MUSIC_ROOT` | No | Music library path *as the server sees it* (in Docker: the read-only mount, e.g. `/music` — see the commented volume in `docker-compose.yaml`). Enables ZIP downloads and in-browser [audition](#auditioning-owned-albums) of owned albums from the web UI at the locations reported by the collection scan. Blank (default) disables and hides the download/audition links. Unused in remote collection mode, where the agent serves both the inventory and the bytes. |
| `SEEKR_DOWNLOAD_LOG_RETENTION_DAYS` | No | How long (days) to keep [download-activity](#download-activity-log) rows (who downloaded/streamed what, from which IP). Older rows are pruned on startup. IP and User-Agent are personal data, so keep this no longer than you need; `0` retains everything forever. Default: `180`. Applies live. |
| `SOULARR_URL` | No | Base URL of a [Soularr](#downloader-soularr) downloader's API server on the tailnet, e.g. `http://100.64.0.x:8265` (no trailing path). Enables the admin **Downloader** panel — reading Soularr's status and triggering run/pause/resume. Editable from the Settings page; blank (default) disables the panel. Status polling needs only this; the controls also need `SOULARR_API_KEY`. |
| `SOULARR_API_KEY` | No | Shared secret seekr sends as `X-API-Key` when forwarding run/pause/resume to Soularr; must equal Soularr's `[API] api_key`. **Independent of `SEEKR_API_KEY`** — that secures the reverse (Soularr → seekr data path); this secures seekr → Soularr (control path). Env-only and masked. Blank leaves the panel status-only. |
| `SEEKR_COLLECTION_MODE` | No | `local` (default — the music library is a mount seekr can read directly) or `remote` (the library lives on another host and its bytes are fetched from a [collection agent](collection-agent/README.md) over the tailnet). **Restart required**: the mode is snapshotted at boot so no in-flight request can switch backends mid-stream. |
| `SEEKR_COLLECTION_URL` | No | Base URL of the collection agent, e.g. `http://100.64.0.x:8080`. Blank **disables remote mode even when the mode says `remote`**, silently falling back to local — so setting the mode without the URL changes nothing. |
| `SEEKR_COLLECTION_KEY` | No | Shared secret seekr sends to the collection agent when reading bytes. Env-only and masked. Easy to transpose with `SEEKR_API_KEY` and they point opposite ways: this one authenticates **seekr → agent** (byte reads), `SEEKR_API_KEY` authenticates **agent → seekr** (the manifest/ownership pushes the agent's bundled CLI makes). A 404 where you expected a 403 usually means you swapped them. |

Data is persisted to `./data/` via a Docker volume.

---

## Tuning workers and rate limits

The default config is safe for a single-IP machine syncing one artist at a time. The fastest legitimate way to scale up is to route seekr through a connection-bound sticky proxy: each source's rate limit is enforced per source IP, so N upstream IPs deliver roughly N× the per-source ceiling.

### How the tuning works

In `proxy` mode each source opens **one lane per upstream IP** — a lane is a persistent connection that, behind a connection-bound sticky proxy, pins to a single exit IP for its lifetime. Each lane is throttled at that source's raw per-IP floor, so every IP independently stays within its cap *regardless of how requests are distributed*. (This is why there's no division: throttling happens per lane, and one lane owns one IP.)

Three knobs interact, and only one of them needs explicit attention in most cases:

1. **`PROXY_URL`** — points at the sticky proxy (e.g. HAProxy over Wireguard tunnels to a commercial VPN). Use `balance leastconn` so a reopened lane refills a vacated backend rather than doubling onto a live one.
2. **`RATE_LIMIT_PROFILE=proxy`** — switches each source from a single citizen lane to one lane per IP, each at the per-IP floor. Requires `PROXY_URL` (without it, the clients fall back to a single lane and log a warning).
3. **`PROXY_IP_COUNT`** — the lane count. Set it to **equal** your real upstream pool size. Too high over-subscribes (two lanes share an IP at 2× its rate → ban risk); too low idles IPs.

`MAX_WORKERS` (the parallel sync worker count) defaults to `PROXY_IP_COUNT`, so a single env var controls both lane count and concurrency. Override `MAX_WORKERS` only when you want them to diverge (e.g. push higher concurrency than IP count for a one-time bulk load).

### Per-IP floors used in proxy mode

| Source | Per-IP floor | Reasoning |
|---|---|---|
| Discogs | 1.0s (60/min) | Per-IP, **measured** — see [Is the Discogs limit per IP or per key?](#is-the-discogs-limit-per-ip-or-per-key). The tightest of the three. |
| MusicBrainz | 1.0s (60/min) | Documented "be a good citizen" rate. Their server is more lenient in practice but we stay at docs. |
| Deezer | *n/a — not proxied by default* | Documented ~50 req/5sec per IP, which one host can spend by itself. See [`DEEZER_DIRECT`](#configuration): 4 lanes on the host's own IP at an aggregate 8 req/s. Set `DEEZER_DIRECT=0` to put it back on the rotator at a 0.1s per-lane floor. |

With `PROXY_IP_COUNT=6` you get 6 lanes for each proxied source, each running at its per-IP floor — an aggregate of roughly 360/min for Discogs and 360/min for MB, with each individual IP still capped at its per-IP rate. Deezer is not in that multiplication unless you turn `DEEZER_DIRECT` off: direct, its ceiling is ~480/min regardless of `PROXY_IP_COUNT`, because it is one IP's budget rather than N.

Direct mode is also where the *aggregate* has to be reasoned about rather than the lane: `RATE_FLOOR_DEEZER_DIRECT` is the one floor measured **per IP** instead of per lane, and the lane count is multiplied into it internally. Four lanes at the 0.125s default means one request every 0.125s from the host, not four.

> **Set `PROXY_IP_COUNT` to your pool's real size — measure it, don't guess.**
> `python diagnostics/diagnose_proxy.py concurrent -n <N>` reports how many
> *distinct* exit IPs `N` simultaneous connections actually get. Setting the
> count **above** the real pool is the harmful direction: lanes double up and
> each shared IP takes 2× its cap, which shows up as 429s that look like a
> source-side limit rather than a config error. Setting it below just idles IPs.

### Is the Discogs limit per IP or per key?

**Per IP.** The token only selects which ceiling that IP's counter is judged
against — 60/min authenticated, 25/min anonymous — it does not create a separate
bucket. So **a second Discogs API key buys no extra throughput**; only more exit
IPs do, and they do so linearly.

Measured by `tools/probe_discogs_ratelimit_key.py`, which reads
`X-Discogs-Ratelimit-Used` (the bucket reports its own occupancy on every
response, so no 429 is needed to see which bucket a request landed in):

| Arm | Setup | Result |
|---|---|---|
| baseline | 1 IP, 1 token | `Used` +1 per request — instrument valid |
| **ip** | 6 concurrent IPs, **same** token, 72 requests | each lane a private `0..11`; **zero 429s** |
| **token** | 1 pinned IP, authenticated vs anonymous | **one shared counter**; only the advertised cap changed |
| ceiling | 1 IP, burst | 429 at exactly the 61st request |

The one way the key affects throughput is the tier: if `DISCOGS_TOKEN` is unset,
every IP silently drops from 60/min to 25/min with no error.

### Recipes

**Initial bulk sync with 6 upstream IPs**

```env
PROXY_URL=http://your-haproxy:port
RATE_LIMIT_PROFILE=proxy
PROXY_IP_COUNT=6
# MAX_WORKERS unset — auto-tracks PROXY_IP_COUNT
```

A library that would take a week on a single IP shrinks to roughly a day at this setting.

**Scaling down to 3 IPs later**

```env
PROXY_IP_COUNT=3
```

Lane count and worker count re-scale automatically. No other changes — but re-run `diagnostics/diagnose_proxy.py concurrent` to confirm the pool still exposes at least that many distinct IPs.

**Direct connection (no proxy)**

```env
PROXY_URL=
# With PROXY_URL unset, the clients always run single-lane. RATE_LIMIT_PROFILE=proxy
# without a PROXY_URL falls back to one lane and logs a warning at startup.
```

Or set `RATE_LIMIT_PROFILE=default` explicitly.

**Push harder during a one-time backfill**

```env
PROXY_IP_COUNT=6
MAX_WORKERS=12   # twice the IP count
```

This raises concurrency without changing the per-IP floors, which can help when worker phases drift out of sync and one source briefly has slack while another is saturated. Watch the logs — if you see persistent 429/503 responses, dial `MAX_WORKERS` back to `PROXY_IP_COUNT`.

### Verifying your topology

Two sanity checks before relying on the multiplier:

1. **Confirm the proxy exposes `PROXY_IP_COUNT` distinct exit IPs at once.** A lane only helps if simultaneous lanes land on *different* IPs. The bundled diagnostic measures exactly this from inside the container:

   ```bash
   python diagnostics/diagnose_proxy.py concurrent   # uses PROXY_URL / PROXY_IP_COUNT
   python diagnostics/diagnose_proxy.py sticky       # confirms one connection keeps its IP
   ```

   `concurrent` should report as many distinct IPs as lanes. If it reports fewer, lower `PROXY_IP_COUNT` to match (or add upstreams) — otherwise two lanes share an IP and exceed its rate cap. You can also have seekr run this check at startup with `PROXY_VERIFY_LANES=1` (it warns and continues). Re-run after any change to your VPN/HAProxy pool.

2. **Measure the actual achievable rate.** Watch `docker logs -f seekr` during a real sync — the per-artist log lines (`[i/N] <name>: <albums> albums, <tracks> tracks`) give you a wall-clock-throughput floor without needing a separate probe. If the multiplier doesn't show up, the proxy is likely not handing distinct IPs to concurrent lanes (see check #1).

### When the limits aren't the bottleneck

A note of realism: even at 6 IPs the Discogs ceiling of ~360/min remains the dominant constraint, because each artist sync makes several Discogs calls (artist lookup + paginated releases + master lookups). MusicBrainz and Deezer per-IP floors are loose enough that they won't be exercised in steady-state sync. Tuning their floors lower has no measurable effect; tuning `PROXY_IP_COUNT` upward does, linearly, until Discogs caps you again.

---

## Walkthrough: from artist to wanted list

This section traces what actually happens inside seekr, step by step, so you can understand the data model without reading the code.

### Step 1 — Adding an artist

Adding an artist requires identifying them by `source` and `source_artist_id` — the source-native identifier on Discogs, MusicBrainz, or Deezer. The CLI and importers do this for you; calling `POST /artists` directly requires you to supply both.

When an artist is added, seekr does three things immediately:

1. **Insert the row** — anchored on the supplied source, with optional cross-references to the other two sources.
2. **Cross-source ID resolution** — if cross-references weren't supplied, the server searches MusicBrainz and Deezer by name to fill in any missing IDs. These let later syncs pull discographies from sources beyond the anchoring one.
3. **Initial discography sync** — immediately fetches the artist's full release list from each source for which an ID is known. See Step 2.

The artist is stored with a `monitor_mode` you choose at add-time:

| Mode | Meaning |
|---|---|
| `all` | Every release is automatically monitored (the default) |
| `selected` | Only releases you manually flag are monitored |
| `none` | The artist is tracked but no releases are monitored — useful for ownership scanning without generating a wanted list |

### Step 2 — Building the discography

For each source, seekr pages through the artist's releases and writes them into the local database. A few things happen during this process:

**Release types** — all releases are kept; nothing is filtered out at sync time. Each release is normalised to one of: Album, EP, Single, Compilation, Live, Soundtrack, Remix, Mixtape, Demo, or Other. MusicBrainz wins release-type classification on merged records (it has the richest vocabulary); other sources contribute best-effort types. The `monitored` and `owned` flags — not the release type — control what surfaces in the missing/wanted lists.

**Deduplication** — releases from different sources are matched by normalised title (lowercased, punctuation stripped, accents folded). If Discogs and MusicBrainz both report "Dummy", they become a single database row, not two. The row keeps the metadata (title, year, release type) from whichever source has higher priority.

**The `monitored` flag** is set at insert time based on the artist's `monitor_mode`:
- `monitor_mode = all` → every album starts with `monitored = 1`
- `monitor_mode = selected` or `none` → every album starts with `monitored = 0`

`monitored` controls whether an album appears in the missing list. Unmonitored albums are stored in the database but invisible to the wanted workflow.

### Step 3 — Marking ownership

seekr tracks which albums you already have via the `owned` flag. There are three ways to set it:

- **Manually** — `seekr-agent own <album_id>` or `POST /albums/{id}/own`
- **Filesystem scan** — the server walks your music collection, matches folder names against the database by artist and album title, and marks matched albums as owned. Artist folders not yet in the database are resolved and added by identity (MusicBrainz/Discogs/Deezer ids from the album's tags first, Discogs name search as a fallback), then their albums are marked owned in the same pass. Run it from the **Scan collection** admin page, `POST /scan`, or `seekr-agent scan`; pass `--no-add-artists` to reconcile only what the library already holds.
- **Collection importer** — reads MusicBrainz, Discogs, or Deezer artist IDs from MP3 tag frames (written by beets at tagging time) to identify each album's contributing artist(s) accurately, then adds any artist not yet monitored and marks the album owned. Multi-value tags (collaborations) fan out: the album is registered under each contributing artist's discography.

When an album is marked owned, it is also set `monitored = 0`. Owned albums disappear from the missing and wanted lists automatically — you already have them.

### Step 4 — The missing list

`GET /artists/{id}/missing` returns albums where `monitored = 1` and `owned = 0`. This is the gap between what you're tracking and what you own. Track listings are included in the response if they've been fetched.

### Step 5 — Marking wanted and fetching tracks

The `wanted` flag is a separate layer on top of monitored/missing. It signals "I actively want to find this" rather than just "this is missing".

When you mark an artist wanted (`POST /artists/{id}/wanted`, or the Wanted button in the UI), seekr:

1. Checks whether any monitored, unowned albums are missing track listings
2. If so, fetches tracks for those albums — trying each source in priority order (Discogs → MusicBrainz → Deezer by default), using the first that returns results
3. Sets `wanted = 1` on all monitored, unowned albums for that artist

Track fetching uses the source IDs resolved during sync: Discogs master IDs, MusicBrainz release group IDs, or Deezer album IDs. This is why track listings appear on the wanted list without a separate manual step.

You can also mark individual albums wanted with `seekr-agent want <album_id>` or `POST /albums/{id}/wanted`, which does the same track fetch for just that album.

### Step 6 — The wanted list

`GET /wanted` returns every album where `wanted = 1`, `monitored = 1`, and `owned = 0`. Each entry includes the full track listing nested by disc, grouped by artist. This is the endpoint designed to be consumed by a download client or shopping list.

**Queue order.** Artists come back in the order the downloader should work them: any you've manually ranked by dragging groups on the [Queue page](#web-ui) lead, in your chosen order, and the rest follow FIFO by when they were first added to the queue (a newly wanted artist lands at the back rather than jumping ahead alphabetically). The manual rank lives in `artists.priority` (NULL = automatic) and is honoured by `GET /wanted` itself, so reordering in the UI changes the order Soularr picks albums up — no separate API call.

`GET /wanted/artists` returns a summary: just the artists that have at least one wanted album, with a count, in the same queue order.

### Flag summary

| Flag | Set when | Cleared when |
|---|---|---|
| `monitored` | Album inserted with the parent artist in `monitor_mode = all`; or manually flagged in `selected` mode | Album marked as owned |
| `owned` | Marked owned via API, scan, or importer | Manually unmarked (`set_owned(album_id, False)` — no DELETE endpoint currently exposed) |
| `wanted` | You explicitly mark the artist or album as wanted | Manually unmarked; or album marked as owned |

An album only appears on the wanted list when all three conditions align: `monitored = 1`, `owned = 0`, `wanted = 1`.

> `monitor_mode` is set at artist-creation time and can be changed afterwards via `PUT /artists/{id}/monitor-mode` (or `seekr-agent monitor-mode <artist_id> <mode>`). Changing it backfills `albums.monitored` to match the new mode — every album in `all`, none in `selected`/`none` — except albums whose `monitor_override` flag is set (currently, owned albums), which are left untouched. The `wanted` flag is preserved across a mode change: an album that becomes unmonitored simply drops off the wanted list, and switching back to `all` restores it.

---

## CLI reference

The **`seekr-agent`** CLI ships in the collection-agent image and drives the
server over its API. Every command is one HTTP call to an endpoint that also
backs the web UI, so nothing it does is unavailable from a browser.

> **It replaced a 7,314-line `seekr` CLI** that ran on the host and carried its
> own copy of `matching.py`, its own artist resolver and its own copies of
> several server constants. Nothing enforced that any of those agreed with the
> server's — measured 2026-09-09, they did, but by luck rather than by
> construction, and one edit either side would have broken it silently. The
> collection scan it used to run now runs **server-side**, behind the same
> `Storage` seam the download routes use, so it works identically against a
> local mount and a remote collection agent.

```bash
# The agent image already carries it:
docker exec collection-agent seekr-agent --help

# Configuration (set on the collection-agent container):
SEEKR_URL=http://seekr-host:8000   # default http://localhost:8000
SEEKR_API_KEY=your_key             # required by every endpoint except /health
```

```bash
seekr-agent search <query>             # Search Discogs for artists
seekr-agent add --source discogs --source-id 42 --name "Hybrid"
                                       #   Add an artist by its source identity
seekr-agent remove <artist_id>         # Stop monitoring (deletes albums + tracks)
seekr-agent monitor-mode <artist_id> <all|selected|none>

seekr-agent artists [--slim]           # List artists (--slim: ids + cross-refs only)
seekr-agent albums <artist_id>         # List an artist's albums
seekr-agent missing <artist_id>        # List unowned monitored albums

seekr-agent sync                       # Sync every artist
seekr-agent sync --artist <artist_id>  # Sync one
seekr-agent backfill-discogs           # Resolve a Discogs id for artists lacking one

seekr-agent want <album_id>            # Mark an album wanted
seekr-agent unwant <album_id>          # Clear the wanted flag
seekr-agent wanted                     # List wanted releases
seekr-agent own <album_id> [--path REL]  # Mark an album owned

seekr-agent user list
seekr-agent user add --username U --password P [--role admin|user] [--name N]
seekr-agent user remove --user-id N

seekr-agent lastfm-tag-import <tag> [--count N] [--skip N] [--monitor-mode MODE]
seekr-agent lastfm-similar-import <artist> [--count N] [--skip N]

seekr-agent scan                       # Run a collection scan ON THE SERVER
                                       #   --dry-run, --incremental,
                                       #   --no-add-artists, --tag-first,
                                       #   --diagnose, --workers N,
                                       #   --album-id-tier,
                                       #   --monitor-mode MODE, --no-wait
seekr-agent scan-cancel                # Stop it at the next artist folder
```

Exit codes: **0** success, **1** the server refused the request, **2** the
server is unreachable or the arguments were wrong.

### Scanning the collection

A scan walks the music collection, matches each album folder against the
library, marks matches owned, records where each album lives, and pushes its
file manifest so downloads and audition can serve it.

It runs **on the server**, from the [Scan collection](#) admin page or from
`POST /scan`. `seekr-agent scan` starts that job and tails it:

```bash
docker exec collection-agent seekr-agent scan --incremental --diagnose
```

- **`--incremental`** skips album folders whose audio is unchanged since the
  last successful scan. It reacts to filesystem changes only — but the
  signature cache now lives in the database (migration 040), so a rebuild drops
  it and there is no stale cache left to mislead the next run. A folder that
  matched nothing is always retried.
- **`--diagnose`** attributes every no-match to a cause — `digit-mismatch`,
  `empty-discography`, `too-short-for-fuzzy`, `near-miss` with its similarity
  ratio, and so on — and reports which tags failed to resolve and why. Opt-in,
  because it re-walks every candidate by character similarity.
- **`--no-add-artists`** reconciles only what the library already holds. Much
  faster — but not free: a folder whose files carry artist ids still resolves
  them, because that is how it binds to a row the library *does* hold under a
  name the folder does not use. A folder with no tags at all is left alone.
- **`--tag-first`** reads identity from file tags before trying the folder
  name — the old `import-collection` ordering, as a flag on the one scan rather
  than a second command.

Because the scan runs server-side it takes no path: it reads whatever
`SEEKR_COLLECTION_MODE` selects, a local `/music` mount or the collection
agent. One scan runs at a time — across the API and the page both — and a
second request gets `409`.

Ctrl-C stops the **tail**, not the run: the scan is a background job on the
server and closing a poll loop does not reach it. `seekr-agent scan-cancel`
is the gesture that does; it stops at the next artist folder and leaves
everything already written in place.

**Examples:**

```bash
seekr-agent add --source discogs --source-id 5129 --name "Hybrid"
seekr-agent want 4471
seekr-agent missing 12
seekr-agent scan --incremental --diagnose
seekr-agent lastfm-tag-import shoegaze --count 50
seekr-agent lastfm-similar-import "Slowdive" --count 30
```

> **Identifiers:** `<artist_id>` and `<album_id>` are the **local** ids printed
> by `seekr-agent artists` and `seekr-agent albums` — not Discogs, MusicBrainz
> or Deezer ids. `add` is the exception: `--source-id` is the id in the source
> you name.

---

## API reference

If API key auth is enabled, add `-H "X-API-Key: YOUR_KEY"` to every request below.

Interactive Swagger docs: `http://localhost:8000/docs`. OpenAPI schema: `/openapi.json`. Both are **disabled by default** — set `SEEKR_ENABLE_DOCS=1` to expose them (and `/redoc`).

### Health

```bash
# Unauthenticated liveness/readiness probe — verifies DB is reachable.
curl http://localhost:8000/health
# => {"status": "ok"}  (200) or 503 if the DB is unreachable
```

The `/health`, `/docs`, `/openapi.json`, and `/redoc` paths bypass API key auth so orchestrator probes and humans can hit them. (The docs paths exist only when `SEEKR_ENABLE_DOCS=1`; `/health` is always served.)

### Artists

```bash
# List all monitored artists
curl http://localhost:8000/artists

# Filter by name
curl "http://localhost:8000/artists?q=port"

# Filter by genre (comma-separated genre ids; OR semantics — returns artists
# for whom ANY of them is an aggregated genre, i.e. it clears the share rule and
# survives the top-N popularity cap — the same set shown as that artist's tags).
# Composes with q (AND).
curl "http://localhost:8000/artists?genres=3,7"

# List the genres in use, each with a count of artists it's an aggregated genre
# for (powers the web UI's genres page and any custom filter). A genre that is
# never an aggregated genre for any artist — a one-off, or always capped out —
# is omitted.
curl http://localhost:8000/genres

# Get a single artist by local id
curl http://localhost:8000/artists/42

# Search Discogs for an artist (name search)
curl "http://localhost:8000/artists/search?q=Portishead"

# Browse an artist's Discogs releases (paginated; path param is a Discogs ID, NOT a local id)
curl "http://localhost:8000/artists/search/releases/123456?page=1&per_page=50"

# Add an artist to monitor (triggers initial sync)
# 'source' must be 'discogs', 'musicbrainz', or 'deezer'.
# 'source_artist_id' is the identifier on that source (UUID for MB, integer otherwise).
# Cross-references (discogs_id, mb_id, deezer_id) are optional — when omitted the
# server resolves the missing sources, proving each id against 'reference_set'
# where one was sent and falling back to a name search where it wasn't.
curl -X POST http://localhost:8000/artists \
  -H "Content-Type: application/json" \
  -d '{
    "source": "discogs",
    "source_artist_id": "123456",
    "name": "Portishead",
    "discogs_id": 123456,
    "monitor_mode": "all"
  }'

# The full body, as the `seekr-agent` CLI sends it. 'reference_set' is the evidence
# this artist arrives with — releases attributable to them by something other
# than a name search (see "Artist identity"). Every field of a release is
# optional: a door supplies what it has, and a release carrying only a title
# is discarded as evidence.
curl -X POST http://localhost:8000/artists \
  -H "Content-Type: application/json" \
  -d '{
    "source": "musicbrainz",
    "source_artist_id": "8f6bd1e4-fbe1-4f50-aa9b-94c450ec0f11",
    "name": "Portishead",
    "monitor_mode": "all",
    "want": "none",
    "origins": {"mb_id": "supplied"},
    "drop_if_empty": true,
    "reference_set": {
      "version": 1,
      "origin": "files",
      "releases": [
        {"title": "Dummy", "year": 1994, "source": "musicbrainz",
         "artist_id": "8f6bd1e4-fbe1-4f50-aa9b-94c450ec0f11",
         "release_group_id": "50f14b83-1e73-3c40-9b30-6dc9e1e3fedc",
         "barcode": "042282855121", "catalognum": "8558551",
         "label": "Go! Beat",
         "track_titles": ["Mysterons", "Sour Times"],
         "track_durations": [305, 254],
         "credited_artist_ids": ["8f6bd1e4-fbe1-4f50-aa9b-94c450ec0f11"]}
      ]
    }
  }'

# Sync a single artist (albums + tracks)
curl -X POST http://localhost:8000/artists/42/sync

# Mark all missing albums for an artist as wanted (fetches tracks if needed)
curl -X POST http://localhost:8000/artists/42/wanted

# Unmark all wanted albums for an artist
curl -X DELETE http://localhost:8000/artists/42/wanted

# Remove an artist entirely (cascades to their albums and tracks)
curl -X DELETE http://localhost:8000/artists/42

# Change an artist's monitor mode (backfills albums.monitored)
curl -X PUT http://localhost:8000/artists/42/monitor-mode \
  -H "Content-Type: application/json" \
  -d '{"monitor_mode": "selected"}'
```

Three further fields govern how the row is created:

| Field | Default | Meaning |
|---|---|---|
| `reference_set` | absent | The evidence this artist arrives with. Drives the [identity gate](#artist-identity-proving-a-cross-reference-id): missing cross-reference ids are proved against these releases instead of guessed from the name. Optional, so an older CLI keeps working. |
| `origins` | all `supplied` | Where each supplied cross-ref id came from, per column — `supplied` (the caller was genuinely given it), `name` (the caller resolved it from a name search, i.e. it is a guess), or `overlap`. A client that name-resolved an id **must** say so: it is what lets the merge preview tell an operator which id not to keep. |
| `drop_if_empty` | `false` | Drop the row again if the initial sync completes cleanly and finds no releases at all, instead of keeping a shell with nothing to want and nothing to own. Set by callers that *guessed* the identity (the collection scan resolves folder names in bulk and is such a guesser); left `false` for an artist a human picked on the Add page. |

`monitor_mode` options: `all` (monitor every release), `selected` (manual selection), `none` (track only). It is set at artist-creation time and can be changed afterwards via `PUT /artists/{id}/monitor-mode`, which backfills `albums.monitored` to match (owned albums excepted).

`POST /artists` is idempotent at the (`discogs_id` / `mb_id` / `deezer_id`) layer: if any provided cross-reference already matches an existing row, the server returns **409 Conflict** with a structured detail carrying the existing artist's local id:

```json
{ "detail": { "detail": "Artist already monitored", "artist_id": 42 } }
```

Importers use this to recover from races without losing track of which artist they intended to add.

> **Path parameter naming:** the `{artist_id}` in routes above is the **local DB primary key** assigned at insert time, returned in the `id` field on `/artists` and in the `artist_id` field on the `POST /artists` response. It is **not** the Discogs ID. The one exception is `/artists/search/releases/{discogs_id}` which is a raw passthrough to the Discogs API — that route takes a Discogs ID because Discogs's API does.

### Local (placeholder) artists

One route, for one job: hold a **blocked** name as a local placeholder that still carries the albums found in its folder. The filesystem scan calls it for a bucket folder — "Various Artists", "Soundtrack", "Unknown Artist" — that it used to skip outright, so those albums become browsable, downloadable and auditionable instead of invisible. See [Blocked artists](#blocked-artists).

The whole folder goes in one call — the row, the albums, their paths, their file manifests and their genres. That is deliberate: the alternative is a general "create an album from nothing" primitive, which nothing in seekr should have. A placeholder album is written through the same bulk writers the scan uses, so it is indistinguishable from any other owned album to the download and audition paths.

```bash
curl -X POST http://localhost:8000/artists/local \
  -H "Content-Type: application/json" \
  -d '{
        "name": "Various Artists",
        "albums": [{
          "title": "Ministry Of Sound: The Annual 1999",
          "year": 1998,
          "path": "/music/Various Artists/Ministry Of Sound",
          "release_type": "Album",
          "files": [{"relpath": "01 - Intro.flac", "size": 24117248, "mtime": 1699999999}]
        }]
      }'
# => {"status": "ok", "artist_id": 4210, "created": true, "albums": 1}
```

**Refused with `409` unless the name really is on the block list**, and that gate is the point rather than a formality: this route is the one door in the API that creates artist rows out of nothing but a name, so what makes it safe is that the operator has already said the name is a bucket. A blank `name` is a `400`.

### Source-direct artist lookup

These three endpoints proxy the underlying source's "get artist by ID" call. Used internally by the collection importer to disambiguate which source a tag-embedded numeric ID belongs to by comparing the returned name against the directory name.

```bash
# Get the canonical name for an artist on each source
curl http://localhost:8000/sources/discogs/artists/123456
curl http://localhost:8000/sources/musicbrainz/artists/8538e728-ca0b-4321-b7e5-cff6565dd4c0
curl http://localhost:8000/sources/deezer/artists/123456

# All three return: {"id": ..., "name": ...} on hit, 404 on miss, 502 on transient error.
```

### Source-direct release/album lookup

These proxy a source's "get release/album by ID" call so the collection importer can translate album-level IDs read from file tags into the canonical IDs seekr stores. 404 means "no such release/album on this source"; transient failures surface as 502 so the importer retries rather than misclassifying.

```bash
# MB release UUID -> {id, title, release_group_id}
curl http://localhost:8000/sources/musicbrainz/releases/<uuid>

# Discogs release id -> {id, title, master_id}  (master_id null for standalone releases)
curl http://localhost:8000/sources/discogs/releases/123456

# Deezer album id -> {id, title}
curl http://localhost:8000/sources/deezer/albums/123456

# MB release-group UUID -> its external links, for the scan's cross-namespace
# bridge: {id, title, deezer_album_id, discogs_master_id, discogs_release_id}
# — each null when MusicBrainz has no such link. The two Discogs ids are
# reported separately and must never be conflated (different id spaces).
# No links is a valid answer, not a 404.
curl http://localhost:8000/sources/musicbrainz/release-groups/<uuid>

# Find albums anywhere in the library by a source id (OR-ed; at least one
# required). This is the lookup that binds a release filed under a different
# contributor than the folder names.
curl "http://localhost:8000/albums/by-source-id?discogs_release_id=424930"
```

### Albums

```bash
# List all albums for an artist (artist_id = local DB id)
curl http://localhost:8000/artists/42/albums

# List monitored albums not yet owned (with track listings)
curl http://localhost:8000/artists/42/missing

# Mark an album as owned. The optional JSON body records the album's
# directory relative to the music root (the scan sends this; it powers the
# web UI's ZIP downloads). On an already-owned album the call just updates
# the stored path.
curl -X POST http://localhost:8000/albums/100/own
curl -X POST http://localhost:8000/albums/100/own \
  -H "Content-Type: application/json" \
  -d '{"path": "Portishead/Dummy (1994)"}'

# Bulk form of the own call: one write transaction for the whole batch.
# This is what the scan actually calls. Each item may also carry a
# mb_release_group_id, which back-fills the album's release-group id from the
# cross-namespace bridge; those are applied one at a time after the owns,
# because each is independently refusable (already set, or claimed by a
# sibling album of the same artist) and one refusal must not abort the batch.
# Unknown album ids are skipped and reported back rather than failing the batch.
curl -X POST http://localhost:8000/albums/own \
  -H "Content-Type: application/json" \
  -d '{"items": [
        {"album_id": 100, "path": "Portishead/Dummy (1994)"},
        {"album_id": 101, "path": "Portishead/Third (2008)",
         "mb_release_group_id": "0d0c1e35-1a3c-3d64-9a5b-4c98a8a3b6f1"}
      ]}'
# => {"status": "ok", "updated": 2, "missing": []}

# Replace one album's file manifest — (relpath, size, mtime) per file, with
# relpath POSIX and relative to the ALBUM directory (not the music root), so
# it survives a move. Written by the collection scan; read by the remote-collection
# backend to serve listings and ZIP size previews without touching the
# collection host. See migration 017.
curl -X POST http://localhost:8000/albums/100/files \
  -H "Content-Type: application/json" \
  -d '{"files": [
        {"relpath": "01 Mysterons.flac", "size": 41234567, "mtime": 1699999999},
        {"relpath": "CD2/02 Sour Times.flac", "size": 39876543, "mtime": 1699999999}
      ]}'

# Bulk form, one write transaction for the whole batch — what the scan
# actually calls. Same per-item semantics; unknown album ids are reported,
# not fatal.
curl -X POST http://localhost:8000/albums/files \
  -H "Content-Type: application/json" \
  -d '{"items": [{"album_id": 100, "files": [
        {"relpath": "01 Mysterons.flac", "size": 41234567, "mtime": 1699999999}
      ]}]}'
# => {"status": "ok", "updated": 1, "missing": []}

# Replace an album's genres (the importers call this with the genres read
# from the album's file tags; sent independently of ownership so a re-tag
# refreshes them). An empty list clears the album's genres.
curl -X POST http://localhost:8000/albums/100/genres \
  -H "Content-Type: application/json" \
  -d '{"genres": ["Trip-Hop", "Electronic"]}'

# Bulk form: replace the genres of many albums in one write transaction.
# Same per-item semantics as the single-album route. This is what the scan
# and collection importers actually call — they batch per-album genre pushes
# (one tx per 50 albums) to amortize the per-commit WAL fsync and the HTTP
# round trip. Unknown album ids are skipped, not fatal: the response reports
# how many rows were updated and lists any ids that didn't exist, so one
# stale id can't sink the whole batch.
curl -X POST http://localhost:8000/albums/genres \
  -H "Content-Type: application/json" \
  -d '{"items": [
        {"album_id": 100, "genres": ["Trip-Hop", "Electronic"]},
        {"album_id": 101, "genres": ["Ambient"]}
      ]}'
# => {"status": "ok", "updated": 2, "missing": []}

# Mark a specific album as wanted
curl -X POST http://localhost:8000/albums/100/wanted

# Unmark a specific album as wanted
curl -X DELETE http://localhost:8000/albums/100/wanted

# Fetch and store tracks for a single album
curl -X POST http://localhost:8000/albums/100/tracks
```

### Wanted

```bash
# List all wanted missing albums (with full track listings)
curl http://localhost:8000/wanted

# List artists that have at least one wanted album
curl http://localhost:8000/wanted/artists
```

### Sync

```bash
# Trigger a full background sync of all artists
curl -X POST http://localhost:8000/sync

# Sync with options: 8 workers, only artists starting with "B"
curl -X POST "http://localhost:8000/sync?workers=8&prefix=B"

# Skip artists already synced in the last 7 days
curl -X POST "http://localhost:8000/sync?skip_synced_within=7d"

# Also fetch track listings for owned albums (default fetches missing only)
curl -X POST "http://localhost:8000/sync?tracks=owned"
curl -X POST "http://localhost:8000/sync?tracks=all"

# The single-artist sync takes the same parameter
curl -X POST "http://localhost:8000/artists/42/sync?tracks=all"
```

`workers` (1–64) overrides the default for this request only. When omitted, the default is computed at server startup from (in order): `MAX_WORKERS` env var, then `PROXY_IP_COUNT` env var, then `4`. The response echoes the value actually used in its `workers` field.

`skip_synced_within` accepts a number followed by a unit: `s`, `m`, `h`, `d`, or `w` (e.g. `12h`, `30m`, `7d`). Artists that have never been synced are always included regardless of this setting.

`tracks` selects which albums get track listings fetched: `missing` (default — monitored, unowned), `owned` (albums you own), or `all` (both). Accepted by both `POST /sync` and `POST /artists/{id}/sync`. The "fully synced" stamp used by `skip_synced_within` is unaffected — it always tracks missing-album completeness, so an owned album with no tracks available from any source can't keep an artist perpetually unstamped. `owned`/`all` on a full sync can be a large one-time backfill against the per-IP rate limits.

Only one full sync runs at a time; subsequent `POST /sync` calls return `{"status": "sync_already_running"}` until the in-flight job finishes.

```bash
# Whether a full sync is currently running (the web UI's sync panel polls this)
curl http://localhost:8000/sync/status
# => {"running": true|false}
```

### Discogs back-fill

```bash
# Resolve a Discogs id for every artist that lacks one (background job).
curl -X POST http://localhost:8000/artists/backfill-discogs
# => {"status": "backfill_started", "prefix": null}

# Limit to artists whose name starts with a prefix (trailing '*'/'%' tolerated)
curl -X POST "http://localhost:8000/artists/backfill-discogs?prefix=B"
```

Artists anchored on MusicBrainz or Deezer before add-time Discogs resolution existed carry `discogs_id = NULL`, so their pages show no Discogs link. This walks them once, resolving each by name search; it's rate-limited Discogs work, so it runs in the background and logs progress. Re-running is safe — already-filled rows are skipped. Like the full sync, only one back-fill runs at a time; an overlapping call returns `{"status": "backfill_already_running"}`. Also available as `seekr-agent backfill-discogs`.

### Last.fm import

```bash
# Add the top `count` artists of a Last.fm tag (synchronous; each added artist
# gets a full initial sync, so a large count can take minutes). See the
# Importers section for the full behaviour and the CLI equivalent.
curl -X POST http://localhost:8000/import/lastfm-tag \
  -H "Content-Type: application/json" \
  -d '{"tag": "shoegaze", "count": 50, "offset": 0, "monitor_mode": "all", "resync_existing": false}'

# Add the artists Last.fm considers similar to a seed artist (same shape and
# semantics as the tag import, seeded by a name instead of a tag).
curl -X POST http://localhost:8000/import/lastfm-similar \
  -H "Content-Type: application/json" \
  -d '{"artist": "Slowdive", "count": 30, "offset": 0, "monitor_mode": "all", "resync_existing": false}'
```

`offset` (default `0`) pages past the first N results — handy for pulling a second batch from the same tag/seed without re-importing the ones you already have. It is named `offset` on both endpoints, matching the ListenBrainz imports below; the web UI's form calls the same knob **Skip**.

How deep it can go differs by source, because the ceiling is theirs, not seekr's. A Last.fm **tag** ranking paginates without limit — popular tags run past 100,000 artists — so `offset` is bounded only by the 100,000 typo guard `count` shares. **`artist.getSimilar` serves at most 250 artists per seed and ignores paging**, so `offset` there is capped at `249`; a larger value is refused (422) rather than quietly importing nothing.

Both endpoints run the work synchronously in the request and return the same `{requested, added, already_existing, no_mbid, failed}` summary (the similar import also echoes the resolved `seed_artist`).

### Related-artists backfill

```bash
# Build/refresh the persisted similar-artist edges for one batch of stale
# artists (those with missing or aged-out edges). Resumable — call repeatedly
# until "remaining" is 0. See Related artists & discovery for the driver script.
curl -X POST http://localhost:8000/import/similar-backfill \
  -H "Content-Type: application/json" \
  -d '{"batch": 200}'
# => {"processed": 200, "stored": 7431, "remaining": 1840, "last_id": 245}
```

`batch` (default `200`, max `5000`) caps how many artists this call processes; optional `ttl_days` overrides `SEEKR_SIMILAR_TTL_DAYS` for what counts as stale (`0` forces a full re-fetch); `after_id` (default `0`) is a resume cursor — only artists with a larger id are considered, and the response's `last_id` is what you pass as the next call's `after_id` so consecutive batches always advance (essential with `ttl_days: 0`, where a just-refetched artist still counts as stale). Honours `SEEKR_BUILD_SIMILAR_GRAPH` — a disabled graph does no work and just reports the current `remaining`. The [`tools/backfill_similar.py`](#related-artists--discovery) driver loops this until the whole library is filled.

### ListenBrainz import

Five synchronous endpoints, all feeding the same add-and-sync path (see [ListenBrainz importers](#listenbrainz-importers) for the behaviour behind each). ListenBrainz needs no API key.

```bash
# Sitewide artist charts — the most-scrobbled artists over a time window.
curl -X POST http://localhost:8000/import/listenbrainz-chart \
  -H "Content-Type: application/json" \
  -d '{"range": "month", "count": 25, "offset": 0, "want_scope": "popular"}'

# Sitewide album charts — the most-listened albums over a time window, wanting
# exactly those charting release-groups (`want_scope` defaults to "none": only
# the charting albums are wanted, not each artist's whole discography).
curl -X POST http://localhost:8000/import/listenbrainz-releases-chart \
  -H "Content-Type: application/json" \
  -d '{"range": "month", "count": 25, "offset": 0}'

# Fresh releases — the artists behind newly-out/upcoming albums, wanting those
# specific release-groups (`want_scope` defaults to "none": only the fresh
# albums are wanted, not each artist's whole discography).
curl -X POST http://localhost:8000/import/listenbrainz-fresh \
  -H "Content-Type: application/json" \
  -d '{"days": 7, "sort": "release_date", "past": true, "future": false}'

# Similar-from-library — seedless: every artist you own is a seed, and their
# ListenBrainz neighbours are added. `max_seeds` caps how many owned artists
# seed the run (blank/absent = all).
curl -X POST http://localhost:8000/import/listenbrainz-similar-library \
  -H "Content-Type: application/json" \
  -d '{"per_seed": 8, "max_seeds": 50, "want_scope": "popular", "popular_top_n": 5}'

# Genre backfill — fill ListenBrainz genre tags across the library. `limit`
# caps how many albums are considered this run (idempotent/resumable — re-run
# to continue). `overwrite_owned` also replaces owned albums' file-scanned
# genres with ListenBrainz's, but only where ListenBrainz has genres for them.
curl -X POST http://localhost:8000/import/listenbrainz-genres \
  -H "Content-Type: application/json" \
  -d '{"limit": 500, "overwrite_owned": false}'
```

The chart, album-chart, fresh, and similar imports return the usual `{requested, added, already_existing, no_mbid, ambiguous, empty, anchor_refused, blocked, namesakes, failed}` summary (see [What every discovery importer does with an entry](#what-every-discovery-importer-does-with-an-entry)) (plus per-importer extras — the album-chart and fresh imports add `feed_albums_marked` / `feed_releases_matched` / `feed_releases_unmatched`, similar adds seed tallies, etc.). The genre backfill returns `{albums_considered, release_groups, chunks, albums_tagged, owned_overwritten, overwrite_owned, errors}`. On a large library the backfill is a very long, network-bound job — use `limit` to run it in windowed chunks, or drive it from the admin panel on `/ui/listenbrainz`, which runs it in the background with live progress.

### Users

Account and permission-group management — the JSON counterpart of the admin-only Users page, used by the `seekr-agent user` commands. Roles are `admin` (full access), `user` (browse + mark wanted + Add/Last.fm/Wanted), and `downloader` (Library + owned-album downloads only); see [Web UI](#web-ui) for the full breakdown. Passwords must be at least 8 characters and are never returned (responses omit the hash).

```bash
# List accounts
curl http://localhost:8000/users
# => [{"id": 1, "username": "admin", "name": "admin", "role": "admin", "created_at": "..."}]

# Create a user (201 Created; 409 if the username already exists).
# 'name' is the display name shown in the UI (distinct from the login handle).
curl -X POST http://localhost:8000/users \
  -H "Content-Type: application/json" \
  -d '{"username": "bob", "name": "Bob", "password": "s3cret-pw", "role": "downloader"}'

# Reset a password / change a role / rename the display name
curl -X PUT http://localhost:8000/users/2/password -H "Content-Type: application/json" -d '{"password": "new-s3cret"}'
curl -X PUT http://localhost:8000/users/2/role     -H "Content-Type: application/json" -d '{"role": "admin"}'
curl -X PUT http://localhost:8000/users/2/name     -H "Content-Type: application/json" -d '{"name": "Robert"}'

# Suspend an account without deleting it. A disabled user can't log in, and
# any live session is revoked on its next request. Non-destructive — role,
# display name, password hash and download-log history are untouched, so
# re-enabling restores access.
curl -X PUT http://localhost:8000/users/2/disabled \
  -H "Content-Type: application/json" \
  -d '{"disabled": true}'

# Delete a user
curl -X DELETE http://localhost:8000/users/2
```

The last remaining admin is protected: demoting (`PUT …/role`) or deleting (`DELETE …`) it returns **409 Conflict**, so the instance can never be left without an administrator. These endpoints are gated by `SEEKR_API_KEY` — and unlike the rest of the JSON API they are **never open**: when no key is configured (where other endpoints fall back to an open API), anonymous calls to `/users` are refused, so an open data API can't be used to mint UI accounts. A logged-in admin session still reaches them. Also available as `seekr-agent user list|add|remove`.

### Collection scan

Reconcile the collection on disk against the library. Runs in the background —
one at a time — and reads the collection through the configured
[storage backend](#remote-collection-mode), so the same request works against a
local mount and a remote agent. See [Filesystem scan](#filesystem-scan) for what
each option does.

```bash
# Start a scan
curl -X POST http://localhost:8000/scan \
  -H 'Content-Type: application/json' \
  -d '{"incremental": true, "diagnose": true}'
# => 202 {"started": true}
# => 409 if a scan is already running

# Watch it
curl http://localhost:8000/scan/status
# => {"running": true, "cancelling": false,
#     "progress": {"done": 412, "total": 9317},
#     "summary": null, "error": null}

# Stop it — takes effect at the next artist folder
curl -X POST http://localhost:8000/scan/cancel
# => 202 {"cancelling": true}
# => 409 if no scan is running

# When it finishes, the same endpoint carries the outcome
# => {"running": false, "progress": null, "error": null,
#     "summary": {"artist_dirs": 9317, "cancelled": false,
#                 "lookups_available": true,
#                 "stats": {"albums_marked_owned": 118,
#                           "albums_matched_via_tag_id": 4021,
#                           "albums_matched_via_title": 806},
#                 "no_match_causes": {"digit-mismatch": 12},
#                 "unmatched": [...], "unmatched_total": 84,
#                 "fallback": [...], "fallback_total": 3,
#                 "degraded": {}, "degraded_counts": {}}}
```

| Field | Default | |
|---|---|---|
| `dry_run` | `false` | Report without writing anything |
| `incremental` | `false` | Skip folders whose audio is unchanged (migration 040) |
| `add_artists` | `true` | Resolve and add artists not yet in the library |
| `tag_first` | `false` | Read identity from file tags before the folder name |
| `album_id_tier` | `false` | Resolve an album's beets id upstream when the free release-group match misses. **Off by default, and measured** — see below |
| `diagnose` | `false` | Attribute each no-match to a cause, and report unresolved tags |
| `monitor_mode` | `all` | Monitor mode for artists added during the scan |
| `workers` | `1` | Artist folders processed at once (1–32) |

Bounds live on the request model, so the OpenAPI schema advertises exactly what
the server accepts — an out-of-range `workers` is **422**, not a clamped value.

`summary` is gated on `running`, so a mid-run poll can never show the previous
run's result. **The scan only ever adds ownership; it never un-owns**, which is
what makes a partial or failed run safe. If the collection cannot be read the
scan stops **before changing anything** and records no signatures, so the next
`incremental` run cannot skip folders this one never looked at — `error` says so
specifically rather than "check the logs".

**One scan at a time means one scan on the whole server**, not one per door:
`POST /scan` and the **Scan collection** page share a single lock and a single
run state, so a scan started from either is visible and stoppable from the
other. They used to hold separate locks, which meant two scans could run at
once, interleaving their ownership writes and each recording a signature cache
reflecting work the other had partly done.

**`POST /scan/cancel`** stops a run at the next artist folder boundary (the
page has a **Stop scan** button on the running panel). There is deliberately no
way to abandon a folder mid-flight: stopping between folders means what has
been written is a *prefix* of what a full run would have written, and the
folders never visited kept no signature, so the next run does them. The summary
reports `cancelled` and `artist_dirs_cancelled`.

`summary.stats` carries **`upstream_reachable_xref`** and
**`upstream_reachable_tag_id`** — how many albums would reach each tier that
costs an upstream call. They are exact rather than estimates (the scan knows
which tiers missed) and they cost nothing, because the scan counts them while
it already has the folder open. They are what the `album_id_tier` decision
should rest on.

`summary.lookups_available` says whether the run could reach the sources at
all. `false` means artist resolution, the MusicBrainz bridge and the album-id
tier were **all off** — which is correct only for a run deliberately given no
source registry, such as `tools/scan_dryrun.py`.

### Downloader control

Admin-only proxy to a [Soularr](#downloader-soularr) downloader's control API, configured via `SOULARR_URL` / `SOULARR_API_KEY`. These power the **Downloader** panel; like `/users` they are **never open** on a keyless API (admin session or `X-API-Key` only).

```bash
# Read Soularr's status (never 500s — an unconfigured/unreachable/run-once
# downloader comes back as a structured result the UI can render).
curl http://localhost:8000/downloader/status
# reachable, live:  {"configured": true, "reachable": true, "exists": true,
#                    "state": "running", "heartbeat_age": 4.1, "stale": false,
#                    "admitted": 3, "transferring": 2, "pending": 17, ...}
# not configured:   {"configured": false, "reachable": false, "error": "..."}
# unreachable:      {"configured": true,  "reachable": false, "error": "timed out"}

# Forward a control action to Soularr (X-API-Key: SOULARR_API_KEY is added
# server-side). Run collapses the idle sleep; pause/resume gate admission of
# new albums (in-flight downloads always finish).
curl -X POST http://localhost:8000/downloader/run
curl -X POST http://localhost:8000/downloader/pause
curl -X POST http://localhost:8000/downloader/resume
# => {"ok": true, "command": "run", "signalled": true}

# Queue a force import: Soularr pauses admission, waits for in-flight transfers
# to reach a terminal state, imports everything staged, then restores whatever
# pause state it found. Progress appears under `force_import` in the status.
curl -X POST http://localhost:8000/downloader/import
```

If `SOULARR_URL`/`SOULARR_API_KEY` are unset the control routes short-circuit with a "not configured" message; a Soularr 401/403 (key mismatch / no key configured on Soularr) or an unreachable host map to a `502` with an admin-facing reason rather than a generic error. `owned` state is **not** affected by any of this — it is reconciled by the collection scan, never by Soularr.

### Download fleet

The claim protocol and the worker registry behind [more than one download stack](#more-than-one-download-stack). Downloaders call the claim routes; the registry routes are operator-only.

```bash
# Lease up to `limit` wanted albums to a worker, in wanted order. Never leases
# the same album to two workers. The album stays WANTED -- a claim is a lease,
# not a state change -- so a lease that expires returns the album to the pool.
curl -X POST http://localhost:8000/wanted/claim \
     -H "Content-Type: application/json" \
     -d '{"worker": "soularr2", "limit": 20}'
# => {"albums": [...], "ttl_seconds": 600}

# Keep holding them. Returns the ids seekr no longer agrees you hold, so a
# partitioned worker can stop working albums that have been reassigned.
curl -X POST http://localhost:8000/wanted/claim/renew \
     -H "Content-Type: application/json" \
     -d '{"worker": "soularr2", "album_ids": [11, 12]}'
# => {"lost": [12], "ttl_seconds": 600}

# Ask for particular albums back before importing them (the restart case:
# downloaded, but this worker no longer holds the lease). Granted only if still
# wanted and unheld -- which is what stops two stacks filing the same album.
curl -X POST http://localhost:8000/wanted/claim/resume \
     -H "Content-Type: application/json" \
     -d '{"worker": "soularr2", "album_ids": [11]}'

# Give them back -- finished, or paused and not going to start them.
curl -X POST http://localhost:8000/wanted/claim/release \
     -H "Content-Type: application/json" \
     -d '{"worker": "soularr2", "album_ids": [11, 12]}'

# The registry. Admin-only: worker identity is asserted, not authenticated, so
# only an operator may set the base_url seekr's control plane will talk to.
curl http://localhost:8000/downloader/workers
curl -X PUT http://localhost:8000/downloader/workers/soularr2 \
     -H "Content-Type: application/json" \
     -d '{"base_url": "http://stack2:8265", "enabled": true}'
# Forgetting a stack leaves its live claims alone: the reaper frees them on
# expiry, exactly as for a worker that went quiet. Deleting them here would
# hand the albums to another stack while the first is still downloading them.
curl -X DELETE http://localhost:8000/downloader/workers/soularr2
```

---

## Blocked artists

A list of names and MusicBrainz ids **no importer may look up**, maintained by you on `/ui/artist-blocks` (admin only). It is checked at three doors:

- **Every discovery importer**, *before* the worker pool — Last.fm tags, ListenBrainz charts/feeds, Spotify playlists, similar-from-library. A refused entry lands in the panel's `blocked` bucket and still counts toward `requested`, so the buckets account for every name the source offered.
- **The collection scan**, as the folder-level rule that tells a compilation bucket from an artist. It fires *before* name-binding, so a `Compilations` folder can never latch onto an already-monitored same-named row.
- **By MusicBrainz id**, for a folder whose tags carry a blocked identity under a name you didn't anticipate.

The list ships seeded with the compilation credits that used to be hardcoded in three separate places (`Various Artists`, `Various`, `VA`, `V.A.`, `Various Artist`, `Verschiedene`, `Compilation(s)`, `#Compilations`, `Non-Album`, `Verschillende artiesten`, plus the MusicBrainz various-artists UUID). **They are ordinary rows — you can delete any of them.** Deleting `Various Artists` re-admits an entity holding 289,533 release groups; syncing it enumerates that catalogue 100 per page on one thread, measured at 1.2–2.1 hours holding an entire import open. The page warns before it lets you.

Matching is on the **whole name after folding** — case, accents and punctuation are ignored, so `V.A.` and `VA` are one entry — never a substring, so `Various Cruelties` and `Various Production` still import. The folding is the same one `artists.normalized_name` stores, which is also what makes the page's "already in your library" count an indexed lookup rather than a scan.

### What a block does to an artist that has albums

A block is not only a refusal. An artist matching the list is **frozen**, whether it was already in your library or arrives during a scan:

- It **stays in the library** and keeps every album it owns — listenable, downloadable, counted in your collection stats. The library index badges the row `blocked` rather than hiding it.
- It **never syncs**: no discography pull, no track fetch, no popularity or similar-artist lookup, no artwork or bio fetch. Nothing about it costs a source request, and its `synced_at` stays empty so unblocking leaves it eligible for a real first sync.
- Its **unowned releases are hidden**, and nothing under it can be wanted or handed to the downloader. The rows are hidden, never deleted — **deleting the block restores all of it**, wanted flags included.
- Its name is **not offered in the Add search**, since adding it could only produce a placeholder.

Un-wanting always keeps working: it is the repair action for albums wanted before the block landed.

When the collection scan meets a blocked folder (`Various Artists`, `Compilations`, …) it **holds it as a local placeholder** — an artist row with `source='local'`, no external identity, and album rows written straight from the folders on disk (owned, unmonitored, never wanted). Before this, those folders were dropped whole and their albums entered the catalogue nowhere. The discovery importers hold a blocked name the same way, so it exists as a container even before a scan fills it in.

Deleting the artist row itself stays your decision on the artist's own page.

```bash
# The list, for callers outside the server. The scan reads the table
# directly, once per run.
curl -H "X-API-Key: $SEEKR_API_KEY" http://localhost:8000/artist-blocks
# => [{"id": 1, "name": "Various Artists", "match_key": "various artists",
#      "mb_id": "", "note": "...", "created_at": "...", "in_library": 0}, ...]
```

There is deliberately **no built-in fallback list**. The host-side CLI carried one, because a scan could run while unable to reach the server and falling back to nothing would let a bucket folder latch onto a real row. Server-side that cannot happen — the scan reads the table in-process — and a second, stale source of truth for something the operator controls on a page would be worse than none. The consequence is that m032's seed is now the only thing that puts the default names there, so an operator who deletes every row has an empty blocklist and meant to.

---

## Artist identity: proving a cross-reference id

Every artist row can hold three cross-reference ids — `mb_id`, `discogs_id`, `deezer_id` — and getting one wrong is the most damaging thing that can quietly happen to a library. The row keeps its name, its page still renders, and the next sync fills it with a *different* artist's discography. Albums you own stop matching the rows that represent them, and albums you don't own get re-wanted forever.

Until August 2026 those ids came from a **name search** on each source. A name search returns the most popular namesake, so for any of the thousands of names two real artists share it was a guess — and nothing recorded that it was one. The rule now inverts the question:

> Never ask a source *"who is the artist called X?"*
>
> Ask *"which artist id's catalogue matches the releases I can already attribute to this artist?"*

That gate is `SEEKR_PROVE_IDENTITY`, **on by default**. Turning it off restores the old add path exactly, on the next add.

### The reference set

The evidence an artist arrives with, and the one thing the gate cannot work without. A reference set is a list of releases attributable to the artist by something that is *not* seekr's own name search — each carrying whatever the door had: a source artist id, a release or release-group id, an ISRC, a barcode, a catalogue number + label, a tracklist, track durations, and the full list of artists the release's own credit names.

Today one door builds one: the **collection scan**, from your file tags (`origin: "files"`). It reads the tags it is already opening each album to read, and send the result on the `reference_set` field of [`POST /artists`](#artists). A release carrying only a *title* is not evidence and is dropped — a title is what the name search already gives you.

An artist arriving with no reference set (the Add page, the discovery importers, a bare `seekr-agent add`) is not refused. The gate governs what gets **attached**, and with nothing to prove an id against it leaves the previous behaviour in place for that add.

### The ladder

`identityproof.py` is pure — no IO, no network, no DB. `sync.prove_identity` fetches; `identityproof` decides. Every decision is a threshold on something countable (identifiers matched, tracks matched, seconds of duration difference); there are no scores, rankings or probabilities. One source's id is proved at a time.

| Stage | Question | Cost |
|---|---|---|
| **0** | Does the reference set already name an id in the target source's own namespace? | Free |
| **1** | Ask the target source who made a release we already attribute here — by ISRC, barcode, catalogue number + label, or release id. | One request per release per route |
| **1b** | Follow a **proved** MBID to its sibling Deezer/Discogs id through MusicBrainz's editor-curated URL relationships. Second-line: it buys nothing if stage 1 already proved the id, but it is most of Deezer's reach (67.6% → 82.5% of owned artists). | One request |
| **1c** | A second global key for Discogs, via release URL relationships — the only Discogs route that isn't the barcode most collections lack. | Bounded per artist |
| **2** | **Corroboration, mandatory.** Two *distinct* reference releases must name the same id before it is proved. Evidence is keyed on the release, not on the lookup that answered, so one record carrying both an ISRC and a barcode counts once. | Free |
| **2c** | A credit naming several artists makes a stage-1 answer a fact about the **release**, not about this row — which dissolves a tie without spending a request. Runs before 2b on purpose. | Free |
| **2b** | Break a genuine tie by **catalogue overlap**: whose discography holds the releases our tags already attribute here. Only on a refusal, only with rivals, and only for a *tie* — never a collision between two independently corroborated ids. | A discography fetch |
| **3** | Verify a lone unrivalled candidate by comparing **tracklists** — our tracks against theirs, matched on title and duration (±5s), rather than their titles against ours. | A tracklist fetch |

### Three verdicts

- **`proved`** — two independent reference releases resolved to this id. Attached, trusted, and recorded in `artists.<column>_origin` as `supplied`.
- **`provisional`** — exactly one release named it, and nothing rivals it. The id is **attached anyway**, because withholding it would throw away a real, downloadable catalogue — and then every album row that arrived under it is flagged `quarantined` in `album_provenance`, so it contributes no evidence to any later identity decision. A later sync with a larger reference set can promote it and clear the quarantine.
- **`refused`** — nothing supports the id. It is simply not attached, so the artist is added with fewer sources rather than the wrong ones.

Stages 2b and 3 produce a fourth *stage* but not a fourth status: their id is attached un-quarantined and its origin recorded as `overlap`, kept deliberately distinct from `proved` because it is a different class of evidence.

A **source outage is never a refusal.** `SourceUnavailable` propagates out of `prove_identity` rather than being converted into "no", because a refusal derived from a 503 would go on to delete a real artist.

### A refusal is recoverable

A verdict is not permanent. When you download an album and the next collection scan marks it owned, that artist's reference set grows — and the identification **re-runs against the stronger evidence**. This is the narrowest thing that can be: only a `proved` id is attached on this path (a provisional one may only be attached where the sync that fetches its catalogue is followed by the quarantine that flags it, which is the add path), a provisional id whose re-proof *agrees* is promoted and its quarantine cleared, and **nothing is overwritten** — a contradicted id is reported and left, because acting on it means retracting a catalogue and doing that silently on a re-POST is the kind of cleverness this design forbids.

An id whose origin is `supplied`, `proved` or `overlap` is a fact and is not re-proved at all. An id whose origin is `name`, or absent, is the old path's guess — re-proving *those* is what `SEEKR_B2_REPORT_NAME_ORIGIN` turns on, and it only ever reports.

### What a proved contradiction does at each door

| Door | Result |
|---|---|
| A **discovery import** (Last.fm, ListenBrainz, Spotify) | The add is **refused** — no row is created. Tallied in the `anchor_refused` summary bucket, with the artist named. |
| An **owned** artist (found by the collection scan) | The row is kept — it is backed by files on disk, so it must exist. The contradiction is written to `anchor_disputes` instead. |

Only a *proved* disagreement counts. Silence is not a contradiction (6.6% of owned artists carry no release key at all), and neither is a *provisional* one — refusing an import on the strength of a single reference release would be the guessing this design removes.

### What it records, and what it deliberately doesn't

Four tables. All four are **logs, not work queues** — no status column, no `dismissed_at`, no assignee. The moment one grows an actionable column it has become the review list this design exists to avoid.

| Table | Holds |
|---|---|
| `album_provenance` (m026) | Which `(source, source_artist_id)` each album arrived under, plus its `quarantined` flag. The upsert that builds an album row COALESCEs every source's ids onto one row, so without this "MusicBrainz returned this" and "Deezer returned this" are indistinguishable afterwards. |
| `import_drops` (m027) | Import entries no door could place, and what was tried. Keyed on `(name, door)`, because an entry Spotify cannot place may be trivially placeable from Last.fm. |
| `anchor_disputes` (m028) | The reference set proved an id that is not the one the row was created under. |
| `proved_collisions` (m028) | An id the ladder *proved* is already held by another row — under the old rules two guesses disagreeing, under this one evidence that the two rows are one artist. Nothing is merged on it automatically; the [merge page](#web-ui) is the operator-driven remedy. |

Nothing is back-filled into any of them. Which existing rows came from a guess is not knowable retroactively, so provenance accumulates from the next sync forward.

**Where to read them.** The admin **Identity** page (`/ui/identity`) renders all four, with the evidence behind each row and true totals rather than a capped count. It is read-only by construction — see the [Web UI](#web-ui) table.

### Before you trust it on your own library

`SEEKR_PROVE_IDENTITY` is the only setting that can cause an artist **not** to be added. To see what it would refuse on *your* library before it refuses anything, run the harness probe against a copy of your database — it reports and writes nothing:

```bash
# Phase 1, on the host: build reference sets from your beets tags + a seekr snapshot.
python test-environment/e2e-harness/probe_a5_verdicts.py build 60 > rs.json

# Phase 2, in the container, so the real clients / proxy / rate limits apply.
docker cp rs.json seekr:/tmp/rs.json
docker cp test-environment/e2e-harness/probe_a5_verdicts.py seekr:/tmp/
docker exec -e PYTHONPATH=/app seekr python /tmp/probe_a5_verdicts.py run /tmp/rs.json
```

Read its docstring before quoting a figure from it: it states explicitly what a given run can and cannot say.

Prefer setting the gate from **Settings** (`/ui/settings`) rather than `.env`: a DB override takes precedence over the file, and the UI value applies live where an `.env` change needs the container recreated.

The full design, its measurements, and the claims register behind every figure quoted here live in [`docs/superpowers/specs/2026-08-02-collection-provenance-design.md`](docs/superpowers/specs/2026-08-02-collection-provenance-design.md).

---

## Importers

### Filesystem scan

Walk the music collection and mark albums as owned. Expects the standard
`Artist/Album (Year)/` directory layout.

**The scan runs on the server**, from the **Scan collection** admin page or
`POST /scan`. It reads the collection through the same `Storage` seam the
download routes use, so one implementation covers both a local `/music` mount
and a remote collection agent — the scan never learns which it is on. With a
remote agent, each artist folder is parsed *next to the files* and returned as
one answer, so a full scan costs roughly one request per artist directory.

Artist folders that aren't yet monitored are resolved and added by identity —
MusicBrainz/Discogs/Deezer ids read from the album's tags first, Discogs name
search as a fallback — and their albums are marked owned in the same pass. Each
folder's tags also build a
**[reference set](#artist-identity-proving-a-cross-reference-id)**, sent with
the artist so the remaining source ids are proved against real releases instead
of guessed from the name.

```bash
docker exec collection-agent seekr-agent scan [--dry-run] [--incremental] \
    [--no-add-artists] [--tag-first] [--diagnose] [--workers N] \
    [--album-id-tier] \
    [--monitor-mode none|all|selected] [--no-wait]
```

| Flag | Default | Effect |
| --- | --- | --- |
| `--dry-run` | off | Report what would be marked owned without changing anything |
| `--incremental` | off | Skip album folders whose audio is unchanged since the last successful scan. The signature cache lives in the database (migration 040), keyed on the album's path **relative to the collection root** — so it is stable across a switch between local and remote mode, and a database rebuild drops it rather than leaving a stale cache that skips the folders the rebuild un-owned. A folder that matched nothing is never cached, so it is always retried. |
| `--no-add-artists` | off | Reconcile only artists already in the library. Much faster, though a folder whose files carry artist ids still resolves them — that is how it binds to a row held under a different name. A folder with no tags is left alone |
| `--tag-first` | off | Read identity from file tags before trying the folder name — the old `import-collection` ordering, as a flag on the one scan rather than a second command |
| `--album-id-tier` | off | Resolve an album's beets-unified id through an upstream lookup when the free release-group match misses. **Measured on a 70,667-album collection: 7,906 albums reach it, 7,829 of them (99%) already bind correctly by title, and its real upside is about 16 albums — bought with 7,906–15,812 rate-limited calls, 10–20 minutes on a 23.6-minute scan.** Every run reports `upstream_reachable_tag_id`, so re-derive the trade on your own collection rather than inheriting this one |
| `--monitor-mode` | `all` | Monitor mode for artists added during the scan |
| `--workers` | `1` | How many artist folders to process at once (1–32). The scan resolves artists through the same rate-limited sources the sync uses, so this bounds how hard one operation leans on a shared pool — it is not a machine-capacity number |
| `--diagnose` | off | Attribute every no-match to a cause — `digit-mismatch`, `empty-discography`, `too-short-for-fuzzy`, `near-miss` with its similarity ratio, `unmatchable-title` — with the nearest candidate, and report which file tags failed to resolve and why (`mb_404`, `name_mismatch`, `va_uuid`, `api_failure`, `unknown_format`). Opt-in: it re-walks every candidate by character similarity |
| `--no-wait` | off | Start the scan and return instead of tailing it to completion |

**Every scan maintains the track index** (m041) the music player searches and
orders by. It used to be the `--index-tracks` flag; the flag is still accepted
and does nothing. Reading every file's tags is 87% of a folder's read cost
(0.215s → 1.523s per folder), so it is cheap only with `--incremental`: the
scan hands the agent each folder's cached signatures and only albums whose
files changed are tag-read. A scan **without** `--incremental` re-reads every
file — about 10.5 h on a 24,916-folder collection — and is the way to rebuild
the whole index. Migration 047 forgets the cached signatures of albums that
have no index yet, so the first incremental scan after upgrading reads those
albums once.

One scan runs at a time — **on the whole server, not per door**. `POST /scan`
and the **Scan collection** page share one lock and one run state, so a scan
started from either is visible and stoppable from the other. If the collection
cannot be read the scan **stops before changing anything** and says so — it
records no signatures, so the next `--incremental` run cannot skip folders this
one never looked at.

**The scan only ever adds ownership. It never un-owns**, which is what makes a
partial or failed run safe.

**Stopping a run.** A full scan can take hours. `seekr-agent scan-cancel`,
`POST /scan/cancel`, or the **Stop scan** button on the running panel asks it
to stop at the next artist folder — Ctrl-C out of `scan`'s tail stops the
*tail*, not the run. There is deliberately no way to abandon a folder
mid-flight: stopping between folders means what has been written is a *prefix*
of what a full run would have written, and the folders never visited kept no
signature, so the next run does them.

Every matched album's directory (relative to the collection root) is reported
to the server, powering the web UI's
[ZIP downloads](#downloading-your-albums) — a full scan over an already-owned
library backfills these locations. The scan also reads each matched album's
genre frame (`TCON`) and its file manifest and pushes both, for every match
whether or not it was already owned, so a re-scan after re-tagging refreshes
them.

### Collection importer

> **Folded into the scan (2026-09-09).** `import-collection` was a separate CLI
> command; its behaviour is now `--tag-first` on the one
> [filesystem scan](#filesystem-scan). The two had already converged on the same
> resolver, so this is one runner with a flag rather than two code paths — and
> it runs server-side like the rest of the scan. Everything below describes what
> that flag does.

Bulk-import a music library tagged by [beets](https://beets.io/) (or any tagger
that writes MusicBrainz / Discogs / Deezer artist ids into file tags). Reads
source ids from the tags to identify each album's contributing artist(s), then
adds those artists if they aren't yet monitored and marks the album owned.

Expects the standard beets path format:
```
$albumartist/$album ($year)/disc-track title.mp3
e.g. Portishead/Dummy (1994)/1-01 Mysterons.mp3
```

**How it resolves artists:**

For each album it reads the `MusicBrainz Album Artist Id` (or `MusicBrainz Artist Id` as fallback) from one representative MP3 file. beets writes a single value when the source was MusicBrainz (a UUID), or a numeric ID when the source was Discogs or Deezer.

- **UUID** → resolved via MusicBrainz; artist anchored on `source=musicbrainz`.
- **Numeric** → probed against Discogs and Deezer in parallel; whichever returned name matches the directory name wins. (Required because Discogs and Deezer use overlapping numeric ID spaces and the same integer may exist on both with totally unrelated artists.)
- **Multi-value tag** (semicolon-separated, used by beets for collaborations like "Artist A vs Artist B") → each contributing artist is resolved and added separately. The album is marked owned under each artist's discography.
- **Tagless** or unresolvable → falls back to searching Discogs by directory name (the pre-tag-based behaviour). A name that returns *two* same-named Discogs artists is refused rather than guessed: a bare folder name carries no disambiguation suffix, so it genuinely cannot say which "Savage" it means.

**When several rows in your library share the folder's name** — MusicBrainz holds distinct artists of one name, and the discovery importers mint a bare-MB twin beside an established row — the folder's own tags decide, by intersecting the artist id in the files against those rows. That costs no upstream call and is evidence rather than a pick. With no tag naming any of them the folder falls through to the identity ladder instead of latching onto whichever row came first (`artists_same_named_narrowed_by_tag` / `artists_same_named_ambiguous` in the summary).

**And when a folder binds by name to a row its files disagree with** — the row carries one MBID, the files name a different artist who also answers to that name — the tag wins and the folder is rebound (`artists_rebound_by_tag`). Agreement is decided in memory, so a correctly-monitored folder pays nothing; a rebind target must share the folder name, so a mistag pointing at an unrelated artist can never drag a whole discography off its binding.

Various Artists (the MusicBrainz "various artists" UUID) is never resolved — importing it as a single artist would attach tens of thousands of compilations to one row. Both that id and the bucket **folder names** come from the [blocked-artists list](#blocked-artists) you control on `/ui/artist-blocks`; the scan reads it **once per run**, before any worker starts, so an edit made mid-scan cannot leave one worker refusing a name another has already admitted. The folder is not discarded, though: it is [held as a local placeholder](#what-a-block-does-to-an-artist-that-has-albums) carrying its own albums, so a compilation shelf stays playable without any artist row having captured it.

**And then the ids are proved, not assumed.** Everything above decides which artist a folder is *about*; the [identity gate](#artist-identity-proving-a-cross-reference-id) decides which **cross-reference ids** the resulting row is allowed to carry. The tags the importer has already read become that artist's reference set — release-group ids, release ids, ISRCs, barcodes, catalogue numbers, tracklists and durations — and each missing source id is looked up *from a release* rather than from the name. An id two reference releases agree on is attached and trusted; one only a single release names is attached but its catalogue quarantined; one nothing supports is not attached at all. Where a folder's own tags prove an artist id that contradicts the anchor the row was created under, the row is **kept** (it owns files on disk) and the contradiction is recorded in `anchor_disputes`.

**How it matches albums to owned:**

Once the artist is resolved, the importer reads two more tag frames per album to decide which row in seekr's DB the folder corresponds to:

- `MusicBrainz Release Group Id` — matches seekr's `mb_release_group_id` column directly, no API call. beets writes this for MB-sourced imports, so MB-sourced libraries resolve owned-album status for free.
- `MusicBrainz Album Id` — beets's unified album-ID field, populated regardless of backend (UUID for MB, numeric for Discogs/Deezer). The importer resolves it via the server: UUIDs map to release-group via MusicBrainz; numeric IDs are probed against both Discogs (release → master) and Deezer (album) in parallel and disambiguated by title, mirroring the artist resolver's pattern.

If no tagged ID resolves, the importer falls back to title/year matching against the artist's full album list — the pre-tag-based behaviour. The summary breaks this down via `albums_matched_via_tag_id` and `albums_matched_via_title` so you can see which path is carrying your library.

**Genres.** For every album it matches, the importer also reads the file's ID3 genre frame (`TCON`, where beets writes the genre) and pushes it to the server for that album row. Pushes are **batched** through the bulk `POST /albums/genres` endpoint (one write transaction per ~50 albums) rather than one request per album, to amortize the per-commit WAL fsync and the HTTP round trip across a large import. This populates the per-artist genres shown in the web UI and the library's genre filter. Genres are set whether or not the album was already owned, so re-running the import after re-tagging refreshes them; the summary counts them via `albums_genres_set`. Because genres come from your files, only owned albums get them — artists you only track/want have no genre and won't match a genre filter.

It runs as part of the [collection scan](#filesystem-scan):

```bash
docker exec collection-agent seekr-agent scan --tag-first --monitor-mode all --workers 4
```

`--tag-first` reads identity from the files' tags before trying the folder
name. Every other option is the scan's — see its
[flag table](#filesystem-scan).

**What it reports.** The scan summary breaks resolution down per album
(`albums_resolved_via_tags`, `albums_resolved_via_name_search`,
`albums_skipped_various_artists`, `albums_skipped_compilation_name`,
`tag_resolve_name_mismatch`, `tag_resolve_mb_404`, …) so you can see how each
album was handled. `albums_skipped_compilation_name` counts albums in bucket
folders (`Compilations`, `Various Artists`, …) that skipped the Discogs
name-search fallback — add more such folder names on the
[blocked-artists page](#blocked-artists).

**The old `--fallback-report` TSV is now part of the summary.** Run with
`--diagnose` and the result carries every folder whose tags did not resolve,
with the reason per id: `mb_404` (a dead MusicBrainz id), `name_mismatch` (the
collision guard refused a numeric id that mapped to an unrelated artist),
`va_uuid` (the various-artists id, correct behaviour), `api_failure`
(transient), `unknown_format` (a tagging problem). The five point in different
directions, which is why "unresolved" alone was never enough to act on. It
shows on the Scan collection page and in `GET /scan/status`.

**Scan cache.** The per-folder signature cache lives in the database
(migration 040), keyed on each album's path *relative to the collection root*.
There is no cache file and no `--rebuild-cache`: omit `--incremental` for a
full walk. See [`--incremental`](#filesystem-scan) for why the relative key
matters.

### Last.fm tag importer

Discover artists by genre/tag instead of by name. Given a [Last.fm](https://www.last.fm/) tag — `shoegaze`, `post-rock`, `trip-hop`, anything in their tag taxonomy — seekr fetches the tag's top artists (Last.fm's `tag.gettopartists`) and adds them. Modelled on Lidarr's Last.fm "Tag" import list, but tag-only (no user-library or recommendation lists).

Each returned artist carries a MusicBrainz id, which seekr anchors on (`source=musicbrainz`) and feeds straight into the normal [`POST /artists`](#data-flow-post-artists) add-and-sync path — dedup, cross-resolve to Deezer, initial discography sync. Last.fm leaves the MusicBrainz id empty for many artists; those are **skipped** and counted in the summary rather than guessed at by name.

Available two ways, both hitting the same `POST /import/lastfm-tag` endpoint:

```bash
# CLI
seekr lastfm-tag-import shoegaze --count 50 --monitor-mode all
```

…or the **Last.fm tag** page in the web UI (a tag box + count + monitor mode + want scope + skip).

| Option | Default | Description |
|---|---|---|
| `tag` | — | The Last.fm tag to import (required) |
| `--count` | `25` | How many top artists to import. Bounded at 100,000 as a typo guard, not by the source: a tag's ranking paginates and popular tags run past 100,000 artists. Every imported artist is also fully synced, so a five-figure count is hours of rate-limited work. |
| — | — | **There is no `--skip` on the CLI.** To start part-way down a ranking, use the web UI's **Skip** box or the API's `offset` field. |
| `--monitor-mode` | `all` | Monitor mode for added artists — `none`, `all`, or `selected`. `all` (the default) monitors every album of each imported artist; a large import will therefore mark many albums monitored at once. Use `selected` or `none` to add and sync the artists without auto-monitoring their albums. |
| `--resync-existing` | off | Re-sync artists that are already in the library (refreshes their discographies to pick up releases added since their last sync). Off by default because each re-sync spends rate-limited source calls. |

The web form additionally exposes the **Want** scope (the same control as the Add page): mark nothing wanted, the whole discography, or *popular releases only* (the albums holding each artist's top tracks — see `SEEKR_POPULAR_TRACKS_DEFAULT`).

Every matched artist gets a full initial sync, so a large `--count` can take several minutes. The JSON endpoint runs the work synchronously in the request (the CLI sizes its request timeout to the count automatically); the web UI instead starts the import in the background and polls a status panel, so the page returns immediately and the result is waiting even if you navigate away. Per-artist syncs run in parallel bounded by `MAX_WORKERS`/`PROXY_IP_COUNT` (the same worker model as `/sync`). The summary reports `requested`, `added`, `already_existing`, `no_mbid`, `failed` and the several buckets described under [What every discovery importer does with an entry](#what-every-discovery-importer-does-with-an-entry).

**Similar-artists variant.** The **Last.fm similar** page (`/ui/lastfm-similar`), CLI `seekr lastfm-similar-import <artist>`, and `POST /import/lastfm-similar` do the same thing seeded by an **artist name** instead of a tag: they pull the artists Last.fm considers similar (`artist.getsimilar`) and run them through the identical add-and-sync path, options, and summary. Use it to fan a library out from a handful of anchor artists.

**API key.** The importer needs a Last.fm API key. seekr ships a bundled public key so it works with no setup; set `LASTFM_API_KEY` (free at <https://www.last.fm/api/account/create>) to use your own key's rate budget instead of sharing the bundled one.

### Spotify playlist importer

Import any **public** Spotify playlist from the **Spotify** page (`/ui/spotify`) — no Spotify account, API key, or Premium subscription. seekr reads the playlist the same way an anonymous visitor's browser does: a bundled headless Chromium captures the web player's own session once (cached at `$XDG_CACHE_HOME/seekr/spotify-session.json`, so later imports skip the browser until the ~1-hour token expires), then the tracklist is paged over plain HTTP.

Two modes, chosen per import:

- **All artists** *(default)* — every artist credited on the playlist (features included) is deduplicated and added through the normal add-and-sync path (resolved by name across MusicBrainz → Deezer → Discogs, like the Last.fm importer's no-MBID path). An optional checkbox also marks each imported artist's missing albums wanted.
- **Track-level** — only each track's *primary* artist is added, and instead of wanting whole discographies, seekr matches each playlist track title against the artist's synced albums and marks just the best containing album wanted (studio releases beat live albums and compilations; already-owned albums satisfy the track and mark nothing). Titles that don't match anything are counted and listed in the result panel.

Matching is exact (accent/punctuation-folded) rather than fuzzy, so a remaster suffix or retitled edit can land in the unmatched list — visible, never silently wrong. Playlists are read up to 2000 tracks; longer ones are truncated and flagged. The Spotify requests are deliberately few (one page per 100 tracks) and never go through the rotating proxy, since the anonymous session is tied to the IP that captured it.

### ListenBrainz importers

[ListenBrainz](https://listenbrainz.org/) is the open, MusicBrainz-native listening database. Because every artist it returns carries a MusicBrainz id, seekr anchors them straight on their MBID and feeds them through the normal add-and-sync path (the rare entry without one goes down the shared resolution path described [below](#what-every-discovery-importer-does-with-an-entry)). No API key or account is needed. All five live on the **ListenBrainz** page (`/ui/listenbrainz`) as background jobs with polling status panels, and each has a synchronous JSON endpoint (see [ListenBrainz import](#listenbrainz-import)).

- **Sitewide artist charts** (`POST /import/listenbrainz-chart`) — the most-scrobbled artists across all of ListenBrainz over a time `range` (`week`, `month`, `year`, `all_time`, …). `count` artists are added, past an `offset` into the ranking so you can page down to lesser-known artists. Artist-centric — the chart names no albums, so **Want** derives them (whole discography or the popular slice). Shares the Add page's monitor-mode / **Want** scope controls.
- **Sitewide album charts** (`POST /import/listenbrainz-releases-chart`) — the most-*listened* albums across all of ListenBrainz over a time `range`, the album counterpart to the artist chart. `count` albums are imported past an `offset`; each album's artist is added as needed and, release-centric like fresh releases, `want_scope` defaults to `none` so **exactly those charting release-groups** are wanted (via a per-artist hook) — widen it to `all`/`popular` to also want each artist's broader catalogue.
- **Fresh releases** (`POST /import/listenbrainz-fresh`) — the artists behind albums released (or upcoming) inside a `days` window, ordered by `sort` (`release_date`, `confidence`, …). Release-centric: `want_scope` defaults to `none`, so only the specific fresh release-groups are wanted (via a per-artist hook), not each artist's whole discography — widen it to `all`/`popular` to want the broader catalogue too. `past`/`future` toggle whether already-out and not-yet-released albums are included.
- **Similar-from-library** (`POST /import/listenbrainz-similar-library`) — **seedless**: every artist you already own is a seed, and ListenBrainz's `per_seed` nearest neighbours to each are pulled, unioned, and added. `max_seeds` caps how many owned artists seed the run (blank = all). Use it to grow a library outward from what you already have, with no anchor to name.
- **Genre backfill** *(admin only)* (`POST /import/listenbrainz-genres`) — fills ListenBrainz genre tags onto the library independently of any artist import. It targets **unowned albums that have a MusicBrainz release-group id and no genres yet** — the gap left by wanted-but-unowned albums added before genre enrichment existed, which otherwise stay untagged until they're downloaded and file-scanned. Albums are grouped by release-group and their tags fetched in parallel batches; the pass is **idempotent and resumable** (an already-genred album is skipped next run), so `limit` lets you work a huge library in windowed chunks. An opt-in **`overwrite_owned`** flag additionally replaces owned albums' file-scanned genres with ListenBrainz's — but only where ListenBrainz actually has genres for the album (an LB-empty album keeps its file genres), and note a later the collection scan re-reads the file tags, so that overwrite is not permanent. The admin panel on `/ui/listenbrainz` runs it in the background with a live "N albums, M/T batches" progress counter.

Per-artist syncs across all five run in parallel bounded by `MAX_WORKERS`/`PROXY_IP_COUNT`, the same worker model as `/sync`. There are no CLI equivalents — these importers are UI/API only.

### What every discovery importer does with an entry

The Last.fm, Spotify and ListenBrainz importers all funnel through one shared routine, so they behave identically past the point where the feed hands over a name. Six things can happen to an entry, and **every one of them is counted** — the buckets always sum back to `requested`, so an import can never quietly lose an artist.

**The feed supplied a MusicBrainz id.** It is used directly and recorded as `supplied`, because seekr did not guess it. (Whether *Last.fm* guessed it is Last.fm's business and not something the row can honestly assert either way.)

**It didn't.** Then, in order:

1. **Resolve the name on MusicBrainz.** If MusicBrainz holds several distinct artists under that name and nothing separates them, the entry stops here and lands in the **`ambiguous`** bucket — it does *not* fall through to Deezer or Discogs, because the *name* is what is ambiguous and the next source is no more trustworthy. The result panel lists each candidate with its MusicBrainz disambiguation comment and an **Add** button that imports exactly the one you pick (and a **Hide** button for names you've dealt with). Picking a candidate is not a re-run of the ambiguous resolve — nothing consults the name again, so the guard cannot refuse your own decision.
2. **The Spotify artist id**, where the door supplied one — one MusicBrainz request, name-free.
3. **The track bridge** (`trackbridge.py`), which rescues most of what step 2 misses because the two fail for unrelated reasons. It turns a *named track* into a global identifier: title + artist + duration → a Deezer track search (accepting a match within ±5s) → the track's ISRC → the artist that ISRC belongs to. This replaced the bare Deezer-then-Discogs name searches that used to stand here — the worst of the three doors, because a name search returns the most popular namesake and either pollutes a row with someone else's discography or fuses two real artists into one.
4. **Nothing placed it.** The entry is **dropped, not queued**, and recorded in `import_drops` with the identifiers that were tried. A row with no releases is an empty shell you would have to delete by hand, so adding one is not a kindness; but the drop is recorded, which is what keeps the rule falsifiable.

Beyond those, three outcomes are worth knowing by name:

| Bucket | Meaning |
|---|---|
| `namesakes` | The entry **did** import, but MusicBrainz holds another real artist of the same name that was passed over. Not a problem and not skipped work — you are simply entitled to know a second one exists, which is the only way you can decide to hold both. Listed with the same one-click **Add** as the ambiguity list. |
| `empty` | The name resolved to an identity whose sources hold **no releases at all**. The row is not kept, so this bucket is the only record the name was tried. |
| `anchor_refused` | The reference set *proved* the declared anchor wrong (see [Artist identity](#artist-identity-proving-a-cross-reference-id)). Only ever non-zero with `SEEKR_PROVE_IDENTITY` on. |
| `blocked` | The entry is on your [blocked-artists list](#blocked-artists), so it was refused **before** the worker pool. Seeded with the compilation credits (`Various Artists` and friends): the entity is real and the id is correct, but syncing it means enumerating 289,533 release groups, 100 per page, on one thread — which held an entire import for over an hour while the panel said "Importing…". The match is on the whole name after folding, so `Various Cruelties` and `Various Production` still import. |
| `source_unavailable` | A source was down mid-resolution. Counted as a **failure** with its own error line naming the artist, not as "already in your library" — and deliberately kept out of `import_drops`, so a later run retries the name instead of a transient 503 becoming a permanent drop. |

Alongside those, `added`, `already_existing`, `no_mbid` and `failed` carry their obvious meanings, and each has a matching `*_names` list so the panel can show you exactly who fell into it.

**Progress.** Every importer panel shows a live `done / total` counter rather than a static "Importing…", so a slow import and a wedged one are distinguishable. The count is reported once with `done = 0` *before* the worker pool starts — that leading zero is the moment the importer's pre-phase finished (a playlist scrape, a chart fetch, a library-wide seed gather), which is exactly the part that used to look like a hang. Polling still returns `204 No Content` until the number actually moves, so a long run doesn't re-announce the panel to a screen reader every two seconds.


---

## Related artists & discovery

Last.fm and ListenBrainz each publish a per-artist "similar artists" ranking. seekr merges the two into one deduplicated list (Last.fm seeded by name, ListenBrainz by MusicBrainz id) and **persists** it, so it can surface related artists in two places without re-hitting the rate-limited APIs on every page view:

- **Related Artists** on the artist page — the artists *you already own* that are similar to the one you're viewing, in similarity order, each linking to its page. This is the default, read-only surface (visible to every role that can see artist pages).
- **Discover** (`/ui/recommendations`, admin/user) — the flip side: artists your library keeps pointing at but you **don't** own, ranked by how many of your artists list them as related ("your library most points at these"). Each row has a one-click **Add** that runs the normal add-and-sync and marks the artist's popular releases wanted.

### How the edges get built

Similarity is stored in an `artist_similar` table, one row per *(your artist → ranked neighbour)*. Whether a neighbour is one you own is resolved at query time (by MusicBrainz id or folded name), so the lists stay correct as you add and remove artists — no rebuild needed.

Edges are populated two ways, both gated by `SEEKR_BUILD_SIMILAR_GRAPH` (on by default):

- **On sync** — every artist sync refreshes that artist's edges if they're missing or older than `SEEKR_SIMILAR_TTL_DAYS` (default 30). So a normal full sync warms the whole graph as a side effect, and steady-state syncing keeps it current for free.
- **Backfill** — to fill an existing library up front (rather than waiting for the next full sync), run the host-side driver, which loops `POST /import/similar-backfill` in resumable batches until every artist is covered:

  ```bash
  # Fill the whole library (uses SEEKR_URL / SEEKR_API_KEY, like the other host tools)
  python -m tools.backfill_similar

  # Bigger batches, a single batch, or force a full re-fetch regardless of age
  python -m tools.backfill_similar --batch 500
  python -m tools.backfill_similar --once
  python -m tools.backfill_similar --ttl-days 0
  ```

  Each batch fetches `SEEKR_SIMILAR_COUNT` (default 40) neighbours per artist through the same rate-limited source clients as sync, so a large library takes a while — watch progress with `docker logs -f seekr`. It's idempotent and safe to interrupt; a re-run resumes where it left off.

Turning `SEEKR_BUILD_SIMILAR_GRAPH` off stops the fetching and leaves both lists empty (existing edges are kept, just not refreshed).

---

## Artwork & biographies

The web UI shows an image for each artist (a hero shot on the detail page, a small thumb in the library) and a cover for each album, plus a biography on the artist page. This metadata is gathered during sync and is entirely presentation-only — a failure here never blocks or fails a discography sync.

**Where it comes from.** Sync fetches each artist's images from Deezer first (the best free artist-image source), falling back to Discogs to fill gaps. Biographies come from whichever source `SEEKR_BIO_SOURCE` selects: `discogs` (default — the profile text rides along free with the image call), `lastfm` (wiki text, one extra call per artist, CC-BY-SA), or `off`. Album covers use the merged source thumb, falling back to the [Cover Art Archive](https://coverartarchive.org/)'s deterministic front-cover URL for MusicBrainz-only albums.

**Refresh cadence.** A per-artist `meta_synced_at` stamp gates re-fetching: images/bio are refreshed only when that stamp is older than `SEEKR_META_REFRESH_DAYS` (default 30), so metadata doesn't tax every sync. Switching `SEEKR_BIO_SOURCE` re-fetches just the bio on the next sync without waiting out the window. Bios are stored in the database (the `artists.profile` column) alongside the source they came from (`bio_source`), so they ride along with a DB backup.

**The image cache.** With `SEEKR_ART_CACHE` on (the default), sync downloads every image once into a persistent disk cache (`art_cache.py`) and the UI serves it from a local file forever after — so the UI never depends on a third-party CDN URL staying alive, and browsing never leaks page views to source CDNs. The cache lives at `SEEKR_ART_CACHE_DIR` (default `art-cache/` next to the DB, inside the Docker `/data` volume); failed/absent images are negative-marked and retried after 30 days. The UI's `<img>` tags always point at seekr's own art routes (`/ui/art/artist/{id}/{kind}`, `/ui/art/album/{id}`), which resolve the URL from the DB row server-side — no caller-supplied URL is ever fetched (no SSRF surface). With the cache off, those routes redirect to the source URL instead, so the templates don't change.

**Cache size.** Sources serve far bigger images than the UI ever renders (Discogs primaries are full-resolution scans; the artist hero is 116px), so images are recompressed on ingest: downscaled to their display size class — album covers to 128px, artist images to 512px, never upscaled — and re-encoded as WebP. Expect roughly ~5 KB per cover and ~30 KB per artist image. A cache populated before this existed (or after heavy meta churn) can be brought in line with the one-off pass below — it shrinks every oversized file in place and, with `--prune`, deletes files no DB row references anymore (nothing else ever deletes from the cache). Safe to run while seekr is up:

```sh
docker exec seekr python art_migrate.py --dry-run   # survey what would change
docker exec seekr python art_migrate.py             # recompress in place
docker exec seekr python art_migrate.py --prune     # also delete orphans
```

---

## Downloading your albums

Owned albums can be downloaded from the web UI — a single album from its row (`download`), every owned album of an artist from the **Download ZIP** button on the artist page, or a single track from the [audition](#auditioning-owned-albums) panel. Each download opens a **size-confirmation modal** first (walked once, so it reports the real file count and byte total before you commit), then offers two ways to take it:

- **ZIP** — one archive to unzip later. Built on the fly and streamed immediately: entries are stored uncompressed (audio is already compressed), nothing is staged on disk, and a discography ZIP is laid out as `Artist/Album (Year)/track…`. Because the size isn't known up front, browsers show indeterminate progress and an interrupted download can't resume.
- **Files** — each track saved on its own (loose files), handy on a phone where nothing needs unzipping. A per-track download from the audition panel is always a single loose file (there's nothing to zip), named `Album (Year) - 01 track.flac`.

Downloads are a **web-UI-only** feature — there's no JSON API equivalent. Every download (and every audition stream) is recorded in the [download activity log](#download-activity-log) with the bytes actually delivered.

This is the one feature that needs the server to touch your actual music files, so it takes a little more setup than the rest of seekr. Three pieces, all optional until you want it:

### 1. Mount the music library into the container (read-only)

By default the container has no access to your music — it only stores metadata. Give it a read-only view of the library by uncommenting the second volume in `docker-compose.yaml` and pointing it at your host path:

```yaml
    volumes:
      - ./data:/data
      - /srv/music:/music:ro      # host path : container path : read-only
```

The mapping is `HOST_PATH:CONTAINER_PATH:ro`. The host side (`/srv/music`) is wherever your library actually lives on the machine running Docker; the container side (`/music`) is the path the server sees. `:ro` makes the mount read-only — seekr only ever reads, never writes, so there's no reason to grant write access. Editing a volume requires recreating the container (`docker compose up -d`), so this step is not live.

### 2. Set `SEEKR_MUSIC_ROOT`

Set `SEEKR_MUSIC_ROOT` to the **container-side** mount path — `/music` for the example above — in `.env` (or on the Settings page, where it applies live without a restart). Blank (the default) disables downloads and hides every download link.

> **One root, since the scan moved server-side (2026-09-09).** `SEEKR_MUSIC_ROOT` is the path the *server* sees — the container mount, `/music`. The scan reads the collection through the same backend the download routes use, so there is no second root to keep in step; album directories are stored **relative to the collection root**, which is what makes the same value work under a local mount and a remote agent alike. In remote mode the variable is unused entirely: the collection agent's own `SEEKR_COLLECTION_ROOT` names the tree, and the server never touches the filesystem. Scan the *root* of the library, not a subfolder, or the relative paths will not line up with what the agent reports.

### 3. Run the collection scan

The scan reports each matched album's directory along with marking it owned, and the server stores it (in `albums.path`). Only albums that are both **owned** and **located** get a download link.

Albums owned by **earlier** scans (before this feature, or before the path was learned) need **one full, non-`--incremental` re-scan** to backfill their locations — the incremental signature cache skips unchanged folders *before* the path-backfill check runs, so an incremental scan won't repair them. Manual owns (`seekr-agent own`, the web UI's *own* button) carry no location and stay non-downloadable until the next scan finds them on disk.

### Behaviour at download time

An album whose folder has since moved or vanished returns 404 — re-scan to fix. A discography ZIP silently skips any vanished folders and includes the rest, 404ing only when nothing at all is downloadable. The ZIP builder skips symlinks and re-validates that every path stays under the music root, so a tampered DB row or planted link can't pull in files from outside the library.

---

## Auditioning owned albums

Before downloading an album you can **play it in the browser** to confirm it's the right rip. On the artist page, the **tracks** panel of any *owned* album whose files are mounted becomes an audition player instead of the stored track listing: every on-disk audio file is a click-to-play row wired to a native `<audio>` element, with a per-track download alongside.

This shares all of the [download setup](#downloading-your-albums) — it needs the music mounted, `SEEKR_MUSIC_ROOT` set, and the album owned-and-located by a scan. No extra configuration; when downloads are enabled, audition is too. (Tracks panels for *unowned* albums, or when no music is mounted, still show the plain stored track listing fetched from the sources.)

**Playback behaviour:**

- **One global player.** Clicking a track, or **play** / **next** / **queue** on an album row, feeds a single player docked at the bottom of every page. Navigating around seekr never stops the music. **Play all**, **Shuffle**, **Queue all**, **Play similar** / **Queue similar** and the genre ▶ / + buttons seed it too.
- **A queue that follows you.** The queue, the playing track and its position are saved per account on the server, so they survive a reload and a closed tab, and show up on another device you sign in from. **Clear queue** in the queue panel empties it, after a confirmation.
- **Keeps going.** When the queue runs out, the player continues into your next owned album by the same artist (in year order), then an owned album by a similar artist, then a random owned album. An album you queue yourself always plays before anything picked this way.
- **Loop.** The loop button cycles *off* → *loop queue* (the whole queue, whatever albums are in it) → *loop track*.
- **Mini, full, or closed.** The chevron shrinks the bar to a small corner card and back (remembered per browser). **✕** closes the player without losing the queue; a **Now playing** button in the top bar brings it back.
- **Format support.** Browsers can decode MP3, FLAC, Ogg/Opus, M4A/AAC, and WAV — those play inline. Formats a browser can't decode (`.ape`, `.wv`, `.wma`, `.aiff`, DSD, …) are still **listed**, greyed-out and marked "not streamable", and remain downloadable — they just can't be auditioned in place.
- **Seeking.** The stream endpoint serves HTTP range requests (`206 Partial Content`), so the `<audio>` scrubber can seek without re-downloading from the start.

**It counts as data transfer.** Streaming a FLAC album moves the same gigabytes as downloading it, so every audition stream is recorded in the [download activity log](#download-activity-log) (as an `album-stream` row) with the bytes actually delivered — an account can't sidestep the sharing monitor by streaming instead of downloading.

Like downloads, audition is **web-UI-only** and confined to the `downloader`/`user`/`admin` groups by the same server-side allowlist; the underlying stream route (`GET /ui/albums/{id}/stream`) refuses any album that isn't owned-and-located.

---

## Download activity log

Because a shared login can pull (or stream) a lot of data, seekr records every download and audition stream so an admin can attribute the traffic. The **Download log** page (`/ui/download-log`, admin-only) shows recent activity — who, what album, from which IP and User-Agent, how many bytes actually moved, and whether it completed — plus a **per-IP roll-up** that flags any single account seen from **2 or more** distinct IPs in the window, the tell-tale of account sharing. The page shows the most recent 500 rows over a rolling 30-day window.

Each row is written when a transfer *starts* (`status = started`) and updated when it ends (`completed` / `aborted` / `error`) with `bytes_sent` — the true bytes delivered, which for an aborted or range-limited transfer is less than the up-front `planned_bytes` estimate. The `kind` column distinguishes the surfaces:

| `kind` | Surface |
|---|---|
| `album` | Whole-album ZIP |
| `artist` | Discography ZIP |
| `album-file` | One loose file from an album — the album's "Files" option, or a per-track download from the audition panel |
| `artist-file` | One loose file from a discography's "Files" option |
| `album-stream` | An audition stream (in-browser playback) |

The row keeps a **denormalized snapshot** of the username, role, and album title, so it stays legible after the account or album is later deleted; a deleted user's `user_id` is nulled (`ON DELETE SET NULL`) but the history survives for audit. IP and User-Agent are personal data, so old rows are pruned on startup according to **`SEEKR_DOWNLOAD_LOG_RETENTION_DAYS`** (default 180; `0` keeps everything forever) — set it to the shortest window your monitoring actually needs. The real client IP is taken from `X-Forwarded-For` when seekr sits behind the bundled reverse proxy.

---

## Downloader (Soularr)

seekr doesn't fetch audio itself — it produces the **wanted list** and lets an external downloader act on it. [Soularr](https://github.com/X-4-dev/Seekr) is that downloader: it pulls `GET /wanted` from seekr, finds and downloads each album through slskd, and signals "done" by calling `DELETE /albums/{id}/wanted` to drop the album from the list. That data path predates this integration and runs **Soularr → seekr**.

On top of it, seekr can act as the **control plane** for a Soularr instance: the admin **Downloader** panel (`/ui/downloader`) reads Soularr's status and triggers run / pause / resume over HTTP. This control path runs the reverse direction, **seekr → Soularr**. Soularr stays its own container — seekr never spawns, stops, or restarts it; lifecycle belongs to each host's container runtime.

The intended topology is two containers on a [Tailscale](https://headscale.com/) tailnet secured by ACLs: Soularr reaches seekr on `:8001` (data), seekr reaches Soularr's API server on `:8265` (control). The API keys below are defense-in-depth on top of the network boundary.

**`owned` is never reported by Soularr.** Soularr only ever *removes* albums from the wanted list; it does not mark anything owned. Ownership is reconciled separately by the collection scan walking the music library (see [Importers](#importers) and [Downloading your albums](#downloading-your-albums)). So the end-to-end loop is: mark wanted → Soularr downloads it into the library and un-wants it → a later the collection scan finds the files and marks the album owned.

### Configuring it

Two independent secrets, one per direction — **don't conflate them**:

| Secret | Direction | In seekr | In Soularr |
|---|---|---|---|
| `SEEKR_API_KEY` | Soularr → seekr (data) | `SEEKR_API_KEY` env | `[Seekr] api_key`, sent as `X-API-Key` |
| `SOULARR_API_KEY` | seekr → Soularr (control) | `SOULARR_API_KEY` env | `[API] api_key` / `SOULARR_API_KEY` |

1. On Soularr, enable its API server (listens on `:8265`; `API_ENABLED=true` is the Docker default) and set `[API] api_key`. Point Soularr at seekr with `[Seekr] host_url` and `[Seekr] api_key = <SEEKR_API_KEY>`.
2. On seekr, set `SOULARR_URL = http://<soularr-tailscale-ip>:8265` and `SOULARR_API_KEY` to the same value as Soularr's `[API] api_key`. `SOULARR_URL` is editable from the Settings page; `SOULARR_API_KEY` is env-only.
3. Open **Admin → Downloader**. With only `SOULARR_URL` set you get live status (read-only); add `SOULARR_API_KEY` to enable the Run / Pause / Resume controls.

The Soularr control surface (outbound `X-API-Key`, the daemon control primitives, and the `[API]` control endpoints) lives in the **[`soularr/`](soularr/README.md) directory of this repo** — that vendored copy is what ships, and `docker-compose.yaml`'s `../soularr` build context resolves into it. An older upstream build has no `[API]` control endpoints and ignores `[Seekr] api_key`.

**Daemon vs run-once.** Control works in both Soularr modes, but `DAEMON_MODE=true` is recommended: a long-lived daemon takes the low-latency `SIGUSR1` wake, so **Run now** starts a cycle within a second and pause/resume apply immediately. In run-once / cron mode (`DAEMON_MODE=false`) there's no persistent process to signal — `/api/run`, `/api/pause`, `/api/resume` write a `control.json` the next scheduled launch reads, so commands apply within one `SCRIPT_INTERVAL` and the panel often shows "No daemon" between runs. Functional, just not live.

The relevant Soularr `config.ini` / environment:

```ini
[Seekr]
host_url = http://<seekr-tailnet-ip>:8001
api_key  = ${SEEKR_API_KEY}        ; must equal seekr's SEEKR_API_KEY

[API]
api_key  = ${SOULARR_API_KEY}      ; the control secret seekr will send
# With no key the mutating endpoints are disabled (403) — the safe default.
# Only set true on a fully trusted network to allow keyless control:
allow_unauthenticated_control = false
```

```yaml
    environment:
      - DAEMON_MODE=true          # recommended for live control
      - API_ENABLED=true          # starts the metrics + control API on :8265 (default true)
      - SOULARR_API_KEY=<control secret>   # resolves ${SOULARR_API_KEY} above
    ports:
      - "8265:8265"
```

`config.ini` precedence: a non-empty `[API] api_key` wins; if blank, the `SOULARR_API_KEY` env var is the fallback. Using `api_key = ${SOULARR_API_KEY}` keeps the secret env-only.

### Migrating an already-running Soularr

If a Soularr instance is already reading seekr's wanted list and you're adding the control path, sequence the changes so the data path never 403s. The one hazard: the moment seekr enforces `SEEKR_API_KEY`, any Soularr call **without** a matching `X-API-Key` gets a 403 and the wanted pull silently returns empty. So set Soularr's outbound key *before* seekr starts requiring one. The control wiring is independent and goes on last.

```
1. Upgrade Soularr to this repo's `soularr/` build     (no behavior change yet)
2. Soularr: set [Seekr] api_key = <future SEEKR_API_KEY>   ── data path, send side
3. Seekr:   set SEEKR_API_KEY = <same value>; restart      ── data path, enforce
   └─ verify the wanted pull still works before continuing
4. Soularr: enable + secure the [API] control surface       ── control path, Soularr
5. Seekr:   set SOULARR_URL + SOULARR_API_KEY; restart      ── control path, seekr
   └─ verify from the Downloader panel
```

If you already enforce `SEEKR_API_KEY` and Soularr already sends it, steps 1–3 are a no-op — jump to step 4.

### Verifying the control path

From the seekr host, with an admin session or `X-API-Key`:

```bash
# Status read-through — mirrors Soularr's /api/status, annotated.
curl -s http://localhost:8001/downloader/status
#    reachable+live: {"configured":true,"reachable":true,"exists":true,
#                     "state":"running","stale":false,"admitted":..,"pending":..}

# Trigger a cycle (forwards X-API-Key to Soularr), then pause / resume.
curl -s -X POST http://localhost:8001/downloader/run
#    => {"ok": true, "command": "run", "signalled": true}
curl -s -X POST http://localhost:8001/downloader/pause
curl -s -X POST http://localhost:8001/downloader/resume
```

End-to-end loop sanity: mark an album wanted in seekr → Soularr downloads it and calls `DELETE /wanted` → a later the collection scan finds the files and marks it owned. The Downloader panel never marks anything owned itself.

If a control call fails:

| Symptom on seekr | Meaning | Fix |
|---|---|---|
| `502` / "Soularr rejected the API key" (upstream 401) | `SOULARR_API_KEY` ≠ Soularr's `[API] api_key` | Make the two values match; restart the side you changed |
| `502` / "Soularr has no control API key configured" (upstream 403) | Soularr has no key set and `allow_unauthenticated_control` is false | Set `[API] api_key` / `SOULARR_API_KEY` on Soularr |
| Panel shows **Unreachable** | `SOULARR_URL` wrong, the API server not running, or ACL/port closed | Check `API_ENABLED`, the `:8265` mapping, and `curl` from the seekr host |
| `400` / "downloader not configured" | `SOULARR_URL`/`SOULARR_API_KEY` unset on seekr | Set them (status needs only the URL; controls need both) |
| Soularr logs show `403` on the wanted pull | `[Seekr] api_key` missing/wrong after seekr enforced `SEEKR_API_KEY` | Set `[Seekr] api_key` to match `SEEKR_API_KEY` (the step-2/3 hazard) |

### Rolling back control

The control wiring is additive and removable without touching the data path:

- **Disable control from seekr only:** clear `SOULARR_API_KEY` (controls go status-only) or clear `SOULARR_URL` (panel disabled). No Soularr change needed.
- **Close the control surface on Soularr:** set `API_ENABLED=false` (drops the `:8265` listener) or clear `[API] api_key`/`SOULARR_API_KEY` (mutating endpoints return 403). The daemon keeps downloading the wanted list.
- **Full revert:** redeploy the previous Soularr image. The data path is unaffected as long as `[Seekr] api_key` still matches `SEEKR_API_KEY` (or both are unset).

### What the panel shows

- **Liveness from the heartbeat, not the reported state.** A crashed daemon leaves its last `state` (e.g. `running`) frozen in its status file, so the panel keys off heartbeat *age* instead: a stale heartbeat renders as **Down** regardless of `state`. The threshold is generous (~15 min) because an idle daemon only heartbeats once per its poll interval (Soularr's default is 300s).
- **Counts**: `admitted` (albums handed to slskd, downloading or queued), `transferring` (actively moving bytes), `pending` (wanted backlog awaiting admission), and `importing` (downloaded, waiting on or inside the beets import — deliberately *not* counted in `admitted`, since an importing album holds no slskd slot), plus version, cycle, slskd health, and last-cycle outcome when Soularr sends them.
- **Why it is paused, when it is.** Soularr reports `state: paused` for both an operator pause and its own disk-headroom gate, so the panel reads `pause_reason` to tell them apart: a disk pause is labelled as one, shows the free space left, and offers **Pause** rather than a **Resume** that could not help — it clears itself when space is freed. A stack in `[Offload] mode = rclone` stays paused until its move has finished even with space free again, and the panel says it is waiting for the offload (Soularr's `offload_hold`) instead of calling the disk low. With more than one stack the pool headline reports capacity ("2 of 2 stacks up") instead, and the per-stack table names the one that is disk-paused.
- **Not-configured / unreachable / run-once** states each render a friendly message rather than a blank panel — Soularr may legitimately be down, or in run-once/cron mode with no daemon reporting.

### What the controls do

- **Run now** collapses Soularr's idle sleep and starts a cycle promptly.
- **Pause** suspends admission of *new* albums; in-flight downloads finish and import normally (so after a pause you'll see `admitted`/`transferring` drain). **Resume** re-enables admission. A paused stack also stops claiming and hands back the albums it has not started, so the rest of the fleet can work them.
- **Stop** is a pause that does not wait: it cancels every download in progress (removing its slskd transfers and partial files) and releases its claim straight away, so the rest of the fleet can pick those albums up. Imports beets has already started still finish. It asks for confirmation, and **Resume** starts the stack again. Needs a Soularr with `/api/stop`; an older one reports the command as refused.
- **Force import** pauses admission, waits for in-flight transfers to reach a terminal state, runs the import over everything staged, and then restores whatever pause state it found.

### More than one download stack

Soulseek allows one live session per account, and how many peers you can reach is bounded by your exit IP — so downloading faster means **more stacks**, not more threads. A **stack** is one slskd + one Soularr + one media tree, with its own Soulseek account and its own `worker_name`, all pointed at this one seekr. seekr stays the single source of truth for what is wanted; only the scarce things are multiplied.

**Work is handed out by claim, not by fetching.** Each stack leases only what it can start now, and seekr never leases the same album to two stacks. A lease is renewed while the stack works and expires if it goes quiet, so an album whose stack dies or is stopped goes back in the pool **still wanted** — nothing is lost and nothing is downloaded twice. A stack that pauses (an operator, or its own disk-headroom gate) stops claiming and hands back what it has not started, so the rest of the fleet picks that work up instead of waiting behind it.

**Register each stack** so the panel can see and drive it. Registration is operator-only and deliberately separate from claiming: a worker asserts its own name when it claims, so a worker that could also set its own `base_url` could point seekr's control plane at a host of its choosing.

```bash
curl -X PUT -H "X-API-Key: $SEEKR_API_KEY" -H "Content-Type: application/json" \
     -d '{"base_url":"http://stack2:8265","enabled":true}' \
     http://localhost:8000/downloader/workers/soularr2
```

An unregistered stack still claims and downloads, but it is invisible to the panel and to alerting — so register every one, or the fan-out silently stops covering it. With a fleet the panel's headline reports **capacity** ("2 of 2 stacks up") rather than one stack's state, a switcher scopes it to a single stack, and a per-stack table shows each one's state, heartbeat and live claim count.

**A stack that stops taking work is the failure with no other symptom** — its API still answers, the wanted list still drains, just at half rate. Set `SEEKR_NTFY_URL` and `SEEKR_ALERT_ON_WORKER_DOWN=1` to be told once when a registered stack has not claimed, renewed or released for 30 minutes, and once more when it returns.

**Four things must never be shared between stacks**, and each fails silently: the Soulseek account (one live session per username — the stacks disconnect each other and flap), the media tree (each imports the other's half-finished albums), Soularr's `/data` (its verification beets library and lock are per-stack by design), and `worker_name` (two stacks under one name renew and release each other's claims).

The control buttons are admin-only and CSRF-protected like every other state-changing form. Under the hood the panel calls a small admin-only JSON proxy (`GET /downloader/status`, `POST /downloader/{run,pause,resume}`) that forwards to Soularr with the `X-API-Key` header — see the [API reference](#downloader-control). The status read never fails the page: an unreachable or misconfigured downloader comes back as a structured result, not a 500.

---

## Deployment & security

Seekr exposes a control surface — [downloads and in-browser audition](#downloading-your-albums) of your music, adding/deleting artists, triggering rate-limited syncs, and managing accounts — so anything internet-exposed should be locked down. The defaults fail closed where it matters; this section is the checklist for a public deployment.

### 1. Terminate TLS in front of seekr

seekr speaks plain HTTP and expects a reverse proxy to handle HTTPS — its session cookies are marked `Secure` (TLS-only) by default. The bundled **`Caddyfile`** is a ready-to-edit example that does this and more:

- Automatic Let's Encrypt certificates and HTTP→HTTPS redirect.
- A hardened response-header set: HSTS, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, a tuned `Referrer-Policy` / `Permissions-Policy`, and a **Content-Security-Policy** matched to the current templates (the CSP comments explain each relaxation and how to tighten it).
- A JSON access log carrying the real client IP, read by the CrowdSec config in [`crowdsec/`](crowdsec/README.md).
- A second, tailnet-only site for the private listener (see [§5](#5-public-listener-only-downloaders-from-the-internet)).

Before use, edit the placeholders listed at the top of the file: public domain, ACME `email`, the host's public and Tailscale addresses, and the private (tailnet) name. The file has two sites, public → `127.0.0.1:8080` (`SEEKR_PUBLIC_PORT`) and private → `127.0.0.1:8000`, and expects Caddy on the host or on Docker `network_mode: host`. For a public-only deployment, delete the private site, drop the public site's `bind`, and point it at `8000`. **Do not publish seekr's ports on a public interface**; only the proxy should be reachable from the internet. Caddy is one option; any TLS-terminating proxy (nginx, Traefik, HAProxy) works as long as it forwards to the right seekr port (see [§5](#5-public-listener-only-downloaders-from-the-internet)).

### 2. Authenticate the JSON API

Set **`SEEKR_API_KEY`** to a long random secret (`openssl rand -base64 36`); every request then needs `X-API-Key: <value>` (only `/health` and the web UI's own login/static assets are exempt, and a valid UI session also authorises API calls). With it unset, the JSON API is open to anyone who can reach the server — so **seekr refuses to boot in that state**, logging the fix, unless you set **`SEEKR_ALLOW_OPEN_API=1`** to opt in deliberately (trusted/local network only). The account-management endpoints (`/users`) are *never* open to anonymous callers even in open-API mode, because they can mint UI admin accounts.

### 3. Keep the API docs off

The interactive docs (`/docs`, `/redoc`, `/openapi.json`) enumerate the entire API surface and are **off by default**. Leave them off on a public deploy; set **`SEEKR_ENABLE_DOCS=1`** only when you want to explore the API locally.

### 4. Accounts, sessions, and login throttling

The browser UI is opt-in via **`SEEKR_UI_PASSWORD`**, which seeds the bootstrap `admin` on first run; thereafter manage accounts and their [permission group](#web-ui) (admin / user / downloader) from the Users page. Notes for hardening:

- **Cookies are `Secure` by default.** Only set `SEEKR_INSECURE_COOKIES=1` for local plain-HTTP testing — never on a network-exposed instance.
- **Session lifetime** is 7 days; shorten it with `SEEKR_SESSION_MAX_AGE` (seconds) on shared or higher-risk deployments. The signing secret is auto-generated and persisted next to the DB (`.seekr_session_secret`); set `SEEKR_SESSION_SECRET` only to control it.
- **Live revocation.** Sessions are revalidated against the user table on every request, so deleting a user, changing a role, or resetting a password takes effect on that user's next request — not at cookie expiry.
- **Failed logins are throttled in-app**: 5 attempts per username and 50 across all usernames per 5-minute sliding window, after which `/login` returns `429` until the window drains. This bounds online password guessing and the CPU an attacker can burn (each unthrottled failure costs a full PBKDF2 verification). It can't ban the offending IP — the app can't trust client IPs behind a proxy — so pair it with an **edge ban**: the `Caddyfile`'s public access log feeds the CrowdSec scenario in [`crowdsec/`](crowdsec/README.md), which bans repeated failed `POST /login` on the public site.

### 5. Public listener: only downloaders from the internet

To serve the internet *and* a private network (e.g. a Tailscale tailnet) from one instance while keeping admins and users private, set **`SEEKR_PUBLIC_PORT`** (e.g. `8080`). The container then listens on two ports:

| Port | Who reaches it | What it allows |
|---|---|---|
| `8000` (private) | the tailnet, Soularr, collection agents | everything, as before: every role, `X-API-Key` |
| `SEEKR_PUBLIC_PORT` | **only** the internet-facing proxy | **downloader sessions only**; no API key, no open API |

On the public port, an admin or user who enters the right password gets the same generic "Incorrect username or password", so the page never confirms a privileged password; the log records the real reason. A session cookie minted on the tailnet and replayed through the public edge is dropped on every request, not just at login. A downloader who is promoted loses their public session on their next request. Failed public logins have their own throttle, so a password spray from the internet can't lock tailnet admins out of signing in.

The listener is identified by the **local port** the connection arrived on, never by client IP or headers: behind Docker every client shows up as the bridge gateway. So the restriction is only as good as the routing. Point the public proxy at `SEEKR_PUBLIC_PORT` and **only** there, and make sure `8000` can't be reached from the internet (publish it on loopback or the tailnet address only). A malformed `SEEKR_PUBLIC_PORT` refuses to boot.

The bundled `Caddyfile` is set up for this split. Its **public** site serves the internet from `127.0.0.1:8080`, and its **private** site serves the tailnet from `127.0.0.1:8000`. The private site's name can be resolved only by the tailnet's private DNS, but DNS is not the barrier: anyone can send that hostname to the public IP. The private site is protected by binding it to the Tailscale address only, plus a `remote_ip` guard that drops non-tailnet clients. Both were verified with a live Caddy: the private name sent to the public IP never reaches the upstream, and a non-tailnet source sent to the tailnet IP is dropped. That needs Caddy to see the host's interfaces, so run it on the host or with Docker `network_mode: host`. CrowdSec reads only the public site's log ([`crowdsec/README.md`](crowdsec/README.md) explains why).

If the private name's **public** DNS belongs to someone else's live site:
- **Certificates:** Let's Encrypt can't issue a certificate for it. Use `tls internal` and install Caddy's root on every tailnet device, or use DNS-01 if you control that domain's DNS.
- **Lapsed overrides:** any device where the tailnet DNS override lapses resolves the name to the real site. That happens with Tailscale off, or with the browser's own Secure DNS / DNS-over-HTTPS bypassing the system resolver. The browser then shows that site with a valid certificate and sends it seekr's session cookie for that hostname. The cookie is useless off the tailnet, because the private listener is unreachable and the public one drops admin sessions. But a user who doesn't notice may type their seekr password into someone else's page. A name under a domain you own avoids both problems.

### Pre-exposure checklist

- [ ] TLS terminating proxy in front (e.g. the `Caddyfile`); seekr's `8000` not published publicly.
- [ ] `SEEKR_API_KEY` set (or `SEEKR_ALLOW_OPEN_API=1` consciously chosen for a trusted LAN).
- [ ] `SEEKR_ENABLE_DOCS` unset (docs hidden).
- [ ] `SEEKR_INSECURE_COOKIES` unset (cookies stay `Secure`).
- [ ] A strong `SEEKR_UI_PASSWORD`, and the `admin` password rotated if it was ever set to something weak.
- [ ] `./data` writable by UID 1000 (the container's user) so the DB and art cache persist.
- [ ] Serving both the internet and a tailnet? `SEEKR_PUBLIC_PORT` set, the public proxy pointed at it (not `8000`), and `8000` unreachable from the internet. Then sign in publicly as an admin and confirm it's refused.

---

## Troubleshooting

**`docker compose up` fails with "env file not found"**
Compose requires a `.env` file because `docker-compose.yaml` declares `env_file: - .env`. Run `cp env.example .env` and set at minimum `DISCOGS_TOKEN`.

**Sync seems stuck / very slow**
Each source throttles by source IP — Discogs at 60/min is the tightest. A large library (hundreds of artists) can take many hours against a single IP. Progress is in the container logs: `docker logs -f seekr`. To accelerate, route through a multi-IP sticky proxy and set `PROXY_IP_COUNT` to your upstream pool size — see [Tuning workers and rate limits](#tuning-workers-and-rate-limits) for the full recipe.

**`urllib3` warns about "read timeout"**
`urllib3` sometimes labels connect timeouts as "read timeout=X" in its warnings — the value reported is actually the connect timeout. If you see these frequently under load, raise `HTTP_CONNECT_TIMEOUT` (default 10s) rather than `HTTP_READ_TIMEOUT`.

**Wrong MusicBrainz or Deezer artist resolved**
This happens on the name-based path — the CLI `add` command, the Add page, or `POST /artists` with no cross-references *and* no `reference_set`. The scan and collection importers read source ids straight out of your file tags and build a reference set from them, so the [identity gate](#artist-identity-proving-a-cross-reference-id) proves each id against real releases rather than guessing from the name.

Two remedies, in order. If the row now holds **two artists' catalogues**, use **Merge / split artists** (`/ui/merge-split-artists`, admin only) — the split moves the namesake's releases onto their own row, and both actions preview before they write. If the row simply carries a **wrong id**, the merge preview marks any cross-reference that was only ever *guessed* from a name search (that's what `artists.mb_id_origin` / `deezer_id_origin` / `discogs_id_origin` record), so you can see which one to distrust; editing the column directly in the SQLite DB still works and is the shortest route for a single row. Re-running the collection scan over the affected artist's folder afterwards is what stops the wrong id being re-derived.

**An import added fewer artists than it requested**
That is usually correct behaviour, not a failure, and the result panel says which. The buckets always sum back to `requested`: `ambiguous` (MusicBrainz holds several artists of that name — pick one from the panel's list), `empty` (the name resolved, but the identity holds no releases at all), `anchor_refused` (the reference set proved the declared anchor wrong), `blocked` (on your [blocked-artists list](#blocked-artists), refused before the pool), or an entry no door could place, which is dropped and recorded in the `import_drops` table. Only `failed` and `source_unavailable` are worth retrying as-is. See [What every discovery importer does with an entry](#what-every-discovery-importer-does-with-an-entry).

**An import panel sits on "Importing…" for a long time**
Every panel now shows a live `done / total` counter, so first check whether it's moving. A counter still at `0 / N` means the importer's *pre-phase* is running — a playlist scrape, a chart fetch, or the library-wide seed gather the similar-from-library importer does. A counter that has stopped moving means one artist is holding the pool: an artist with an enormous catalogue is enumerated in full, 100 releases per page, sequentially on one thread, and the summary is only published once every worker has drained. `Various Artists` was the pathological case (289,533 release groups, measured at 1.2–2.1 hours for that one entry) and is refused before the pool by the seeded [blocked-artists list](#blocked-artists) — but any genuinely huge discography can still dominate a run, and the fix for a recurring one is to add it to that list.

**Healthcheck failing / container restarting**
`/health` checks SQLite is reachable. The most common cause of failures is permissions on the `./data` volume — the container runs as UID 1000 and needs write access. `chown -R 1000:1000 ./data` on the host typically resolves it.

**`401`/`403` everywhere after setting `SEEKR_API_KEY`**
Every request except `/health` and the docs paths needs `X-API-Key: <value>`. Don't forget to set `SEEKR_API_KEY` in your CLI environment as well as the server's `.env`.

**Albums showing up twice for the same release**
The sync-time deduplicator matches by normalised title, and the post-sync dedupe pass (`SEEKR_DEDUPE_ALBUMS`, on by default) additionally merges differently-titled rows whose *tracklists* are identical. What survives as two rows is a genuine edition difference — "Dummy" vs "Dummy: Deluxe Edition" with extra tracks — because the tracklists differ. To clean up duplicates that predate the dedupe pass, run `python -m tools.dedupe_albums` (dry-run) then `--apply` (see [Diagnostics](#diagnostics)); true edition differences still need manual DB cleanup if you want them collapsed.

**No download links appear in the web UI**
Download links only show for albums that are both **owned** and **located**. Check, in order: (1) `SEEKR_MUSIC_ROOT` is set to the container-side mount path (e.g. `/music`) — if it's blank, every link is hidden; (2) the `/music` volume is actually mounted (`docker exec seekr ls /music` should list your library — recreate the container with `docker compose up -d` after editing the volume); (3) you've run a full, non-`--incremental` the collection scan since enabling the feature, so the server has learned each album's path. Manual owns carry no path until a scan finds them on disk.

**Every artist logs `NOT stamping synced_at (errors=0, incomplete_tracks=True)` and `0 tracks`**
This is not an error. `errors=0` means every source call succeeded and the albums *were* written; the message means only that at least one monitored, unowned album still has no tracklist after the run, so `synced_at` is withheld. Two things make it look worse than it is. First, `--skip-synced-within` **selects for** the artists that can't stamp: one that stamps is skipped for the window, one that can't is in every run, so after a full sync the next run's population is mostly the failing ones — "it started happening to everything" is usually the filter sorting your library, not a new fault. Check the `sync: N artists (of M) … (skipped K recently-synced)` header before assuming a regression. Second, `0 tracks` together with **zero 429s** and almost no failures means no HTTP request was made at all, not that requests failed — the track fetch skips any source whose id column is empty and returns silently. If it persists after a full sync on a current build, the album genuinely has no obtainable tracklist upstream (a MusicBrainz release group with no releases or no `media`, or a Deezer album answering code 800), and sync will keep retrying it on each pass.

**A download returns 404**
The album's folder has moved or vanished since the last scan (or `SEEKR_MUSIC_ROOT` and the collection root the scan walked point at different trees, so the stored relative path doesn't resolve under the server's root). Re-scan to refresh the stored paths, and confirm the server's `SEEKR_MUSIC_ROOT` and the collection the scan reads point at the same tree — see [Downloading your albums](#downloading-your-albums).

---

## Data & backups

The authoritative application state lives in a single SQLite file — including artist biographies and any UI-saved setting overrides. The only thing kept outside it is the artwork image cache (`art-cache/`, alongside the DB in the `/data` volume): worth backing up to avoid re-downloading, but fully regenerable, since a later sync re-fetches any missing image.

| Mode | DB location |
|---|---|
| Docker (default) | `./data/seekr.db` on the host (mapped to `/data/seekr.db` in the container) |
| Local dev (default) | `./seekr.db` next to your working directory |
| Override | Set `SEEKR_DB_PATH` to any path you like |

SQLite runs in WAL mode, so the live directory may also contain `seekr.db-wal` and `seekr.db-shm` files. For a safe hot backup, use the SQLite `.backup` command or `sqlite3 seekr.db ".backup '/path/to/backup.db'"` — copying just the `.db` file while the server is running can lose recent writes.

To restore: stop the container, replace the file, restart. The schema migration runner will run any new migrations idempotently on startup; downgrading to an older codebase against a newer DB is not supported.

There's no separate config to back up — settings live in environment variables (your `.env`) plus any overrides saved from the web UI's Settings page, which are stored in the same SQLite file and ride along with the DB backup. Sensitive values (tokens, passwords, secrets, `PROXY_URL`) stay env-only and are never written to the DB.

**Working copies in this repo.** A current copy of the live production database is kept at `beets-diagnostics/seekr.db`, and `data/seekr.db` holds the older, smaller snapshot that seeds the test environment. Both directories are gitignored; the two are **not** interchangeable, and quoting a figure from the seed as a statement about production is the easiest mistake to make here. See [`test-environment/README.md`](test-environment/README.md#where-to-find-a-real-production-database) for which to use and how to open either one safely — a WAL database opened from a Windows host is left unreadable to every other process until a restart.

---

## Project structure

```
.
├── main.py               # FastAPI app: JSON API routes, auth middleware, lifespan
├── web.py                # Server-rendered web UI (HTMX + Jinja2): /ui, downloads, art, settings
├── webauth.py            # Pure request-gating decision (session vs API key); unit-tested
├── downloader.py         # HTTP proxy shim to a Soularr downloader's control API (status + run/pause/resume)
├── settings.py           # Config catalog: env→DB-override resolution, validation, UI editability
├── sync.py               # Per-artist + bulk sync orchestration, source registry, meta fetch
├── db.py                 # SQLite data access layer (writes serialised via lock)
├── migrations.py         # Idempotent schema migrations
├── matching.py           # Title normalisation + cross-source album matching
├── dedupe.py             # Post-sync merge of same-release albums with identical tracklists
├── identityproof.py      # The identity ladder's DECISIONS: verdicts, corroboration, thresholds (pure — no IO)
├── referenceset.py       # The evidence an artist arrives with, as a wire schema (pure)
├── trackbridge.py        # Turn a named track into a global identifier: title+artist+duration → ISRC → artist (pure)
├── artistresolve.py      # Choosing between same-named MusicBrainz entities (catalogue-overlap evidence)
├── artistmerge.py        # What merging one artist row into another does (operator-confirmed)
├── artistsplit.py        # What moving a namesake's releases off a row does (operator-confirmed)
├── storage.py            # Music-file backends: local mount or remote collection over the tailnet
├── pathsafe.py           # Path containment/traversal guards for the file-serving routes
├── art_cache.py          # Persistent on-disk image cache (artist/album artwork)
├── art_migrate.py        # One-off cache recompression/prune pass (see Artwork & biographies)
├── zipstream.py          # Streaming ZIP builder for the album downloads
├── collection_agent.py   # Remote-collection agent: serves file bytes from the host holding the music
├── templates/            # Jinja2 templates for the web UI (pages + HTMX partials)
├── static/               # CSS + bundled htmx.min.js (no build step)
├── sources/              # Source clients
│   ├── __init__.py       #   BaseClient + LanePool + RateLimiter + RemoteAlbum/RemoteTrack
│   ├── discogs.py        #   Discogs client (releases, masters, artist meta/bio)
│   ├── musicbrainz.py    #   MusicBrainz client
│   ├── deezer.py         #   Deezer client (releases + artist images)
│   ├── lastfm.py         #   Last.fm client (tag → top artists; artist bios)
│   ├── listenbrainz.py   #   ListenBrainz client (charts, fresh releases, similar, genre tags)
│   └── spotify_scrape.py #   Anonymous Spotify web-player scrape (playlist importer; no API key)
│
├── diagnostics/          # Diagnostics suite — shipped in BOTH images as `seekr-diag`
│   ├── cli.py            #   The seekr-diag dispatcher (role-gated command table)
│   ├── diagnose_albums.py#   Why a multi-source album merge failed (needs DB)
│   ├── diagnose_resolution.py# Collection folders bound to the wrong same-named artist
│   ├── diagnose_proxy.py #   Raw proxy stickiness / rotation / idle behaviour
│   ├── diagnose_sync.py  #   Reproduce a real sync's HTTP through the proxy
│   ├── seekr-diag        #   /usr/local/bin shim installed by both Dockerfiles
│   └── checks/           #   Check framework + db / files / doctor sweeps
│
├── tools/                # Host-side one-shot tools + measurement probes (see tools/README.md)
│   ├── dedupe_albums.py  #   One-time cross-source duplicate cleanup (also in-image: seekr-diag dedupe)
│   ├── backfill_similar.py#  Fill the related-artists similarity graph (needs a running server)
│   ├── import_listenbrainz.py# One-off ListenBrainz top-albums chart import (needs a running server)
│   ├── export_residue.py #   Save/re-apply the operator state a rebuild would destroy (B1/R8)
│   ├── apply_b2prime.py  #   Act on the adjudicated overturn list — the one tool here that mutates identity
│   ├── report_residue.py #   Recompute the identity residue (never quote that figure from prose)
│   └── probe_*.py, verify_*.py, adjudicate_*.py
│                         #   Read-only measurement probes for the provenance work; each one
│                         #   exists because a figure was about to be asserted unmeasured
│
├── collection-agent/     # Container for the remote-collection agent (Dockerfile, run.sh, build)
├── test-environment/     # Self-contained Seekr + Soularr + slskd stack for real-load testing
│   └── e2e-harness/      #   Browser-driven end-to-end tests + live provenance probes
├── tests/                # Test suite (unittest, run with pytest)
├── docs/                 # Specs, implementation plans and hand-off notes
│   └── superpowers/specs/2026-08-02-collection-provenance-design.md
│                         #   The identity/provenance design and its claims register
│
├── seekr                 # Single-file CLI (chmod +x; or `python seekr`).
│                         #   Self-contained: includes the HTTP client,
│                         #   the collection scan filesystem importer, and
│                         #   the collection scan tag-aware importer
│                         #   all inline. Only stdlib + `requests` needed
│                         #   for the core commands; mutagen + tqdm are
│                         #   used by collectioninv to read album tags.
│
├── Dockerfile            # Multi-stage Alpine build, non-root user, tini PID 1
├── docker-compose.yaml   # Single-service compose with /data volume + healthcheck
├── Caddyfile             # Example TLS-terminating reverse proxy (HTTPS, security
│                         #   headers/CSP, JSON access log for CrowdSec). Public +
│                         #   tailnet-only sites; edit the placeholders before use.
├── crowdsec/             # CrowdSec acquisition + login-bruteforce scenario
│                         #   for the public Caddy site. See crowdsec/README.md.
├── build_seekr.sh        # Build & push to a private registry
├── env.example           # Annotated env-var template
├── requirements.txt      # Server runtime dependencies
└── requirements-dev.txt  # Test-only deps on top of runtime: httpx (TestClient),
                          #   coverage, and mutagen — six test modules build REAL
                          #   FLAC/MP3 files rather than mocking the tag layer
```

> **Note on flattening:** the on-disk source clients are in a real `sources/` package; the docs view may show them flattened (`discogs.py`, `musicbrainz.py`, etc. at the top level alongside `__init__.py`). They are imported as `sources.discogs`, `sources.musicbrainz`, `sources.deezer` regardless.

---

## Diagnostics

The diagnostics suite ships **inside both Docker images** behind one umbrella command, `seekr-diag`, so a production problem can be diagnosed where the data lives:

```bash
docker exec seekr seekr-diag doctor              # server container
docker exec collection-agent seekr-diag doctor   # collection-agent container (remote mode)
seekr-diag --help                                # lists the commands available in that container
```

Each image sets `SEEKR_DIAG_ROLE`, and the dispatcher only offers the commands that can work there:

| Command | What it does | server | agent |
|---|---|:-:|:-:|
| `doctor` | Quick health sweep (seconds): DB reachability, config smells, one ping per source through the real clients, proxy echo, art cache, collection mode/mount — or, on the agent: `/music` mount, server reachability + API-key validity, mutagen, `/data` writability, disk space. Points at the deep command to run next. | ✓ | ✓ |
| `db` | Deep **read-only** DB integrity sweep: `integrity_check`/`foreign_key_check`, migration level, genre-aggregation drift, stale wanted albums (search black hole), admin-lockout and alias-shadow smells. | ✓ | |
| `files` | Collection sweep: zero-byte/unstattable audio, album folders without audio, junk at the root; on the server it also diffs the m017 file manifests against disk. | ✓ | ✓ |
| `resolution` | Which folders the scan would bind to the **wrong same-named artist**. On the agent it fetches DB-side data over the server API automatically (`--via db\|api` to force). | ✓ | ✓ |
| `albums` | Why a multi-source album merge failed (`survey` / `artist <id>` / `mb-probe`). | ✓ | |
| `proxy` | Raw proxy stickiness / rotation / idle behaviour (`sticky` / `rotate` / `concurrent` / `idle` / `all`). | ✓ | |
| `sync` | Reproduce a real sync's HTTP through the proxy with the real source clients. | ✓ | |
| `dedupe` | The one *mutating* command: one-time cross-source duplicate-album merge ([tools/dedupe_albums.py](tools/README.md)). Dry-run by default; `--apply` is irreversible — back up first. | ✓ | |

Sweep commands (`doctor` / `db` / `files`) take `--json` for machine-readable output and exit non-zero only when something is a hard FAIL, so they can sit in cron. Everything except `dedupe --apply` is read-only (`mode=ro` — a diagnostic can never take the server's writer lock).

The suite also runs from a host checkout (`python -m diagnostics.cli <command>`, or each script directly with `python diagnostics/<script>.py <subcommand>`); with no `SEEKR_DIAG_ROLE` set, every command is available. The one-shot **operational** scripts (state-changing imports/backfills) are not diagnostics and live in [`tools/`](tools/README.md).

Per-script details for the four standalone diagnostics:

| Script | Purpose | Needs |
|---|---|---|
| `diagnose_albums.py` | Why a multi-source album merge failed — `survey` finds artists whose album rows are missing a cross-source ID the artist row has; `artist <id>` re-pulls from MB/Discogs and diffs against the DB; `mb-probe` checks a raw MusicBrainz response. | The seekr DB (`SEEKR_DB_PATH`, else `./seekr.db`); the `artist`/`mb-probe` subcommands also read the same `DISCOGS_TOKEN` / `MB_TOKEN` / `USER_AGENT` env vars sync.py uses. |
| `diagnose_resolution.py` | Which collection folders the scan would bind to the **wrong same-named artist** (or fail to match). Reproduces the collection scan's folder→artist binding offline and uses the files' MusicBrainz tags as ground truth to classify each miss (misrouted / missing / discography gap / unmonitored / ambiguous). Read-only. | The on-disk, beets-tagged library, plus DB-side data from either the seekr DB directly or a running server's API (`SEEKR_URL` / `SEEKR_API_KEY`; auto-selected, `--via db\|api` to force). |
| `diagnose_proxy.py` | Raw proxy behaviour for the per-lane rate-limit model — `sticky`, `rotate`, `concurrent`, `idle`, `all`. Instruments urllib3's connection creation to tell genuine connection *reuse* from a silent *reconnect*. Self-contained (only `requests`/`urllib3`). | `PROXY_URL` / `PROXY_IP_COUNT`. |
| `diagnose_sync.py` | Reproduce a real sync's HTTP through the proxy — for "a plain GET passes the proxy but an actual sync fails". Drives the **real** source clients against live artists, so request shapes, auth, keep-alive, the rate limiter, the retry budget, and the 429 re-GET match production. Reuses `diagnose_proxy`'s connection counter. No DB needed. | `PROXY_URL` plus the source env vars; subcommands `discogs` / `musicbrainz` / `deezer` / `sync` / `retry` / `all`. |
```bash
# Inside the containers
docker exec seekr seekr-diag doctor
docker exec seekr seekr-diag db --json
docker exec seekr seekr-diag albums survey
docker exec seekr seekr-diag proxy concurrent
docker exec seekr seekr-diag dedupe            # dry run; add --apply to merge
docker exec collection-agent seekr-diag resolution

# From a host checkout (role-ungated)
python -m diagnostics.cli doctor
python diagnostics/diagnose_sync.py all
python -m tools.backfill_similar               # operational tool, not a diagnostic
```

---

## Architecture

### Process model

The server is a single uvicorn worker. Background work (full syncs) runs via FastAPI `BackgroundTasks` in the same process. This is deliberate:

- A module-level `threading.Lock` (`_full_sync_lock`) prevents overlapping full syncs.
- All writes go through `db._tx()` which acquires a module-level write lock before opening a `BEGIN IMMEDIATE` transaction. Concurrent writers from multiple threads serialise cleanly.
- Scaling horizontally would break all of these. Keep `--workers 1`.

### Data flow: `POST /artists`

Both `main.add_artist` (the JSON API) and `web.add_artist` (the UI) delegate to one shared pipeline, `sync.add_and_sync_artist`, so dedup/resolve/add/initial-sync behave identically regardless of entry point. (`main` translates its result into the API's 409 contract; `web` parks it in a status panel.)

```
HTTP request
    │ {source, source_artist_id, name, [discogs_id], [mb_id], [deezer_id],
    │  monitor_mode, [reference_set], [origins], [drop_if_empty]}
    ▼
sync.add_and_sync_artist
    ├─► db.find_artist_by_any_cross_ref       (idempotency check; "exists" → 409 on the API)
    │
    ├─ (with a reference set, and SEEKR_PROVE_IDENTITY on) ────────────────┐
    │   ├─► prove_identity(<anchor source>)   validate the DECLARED anchor │
    │   │      └─ proved disagreement → refuse the add (an import), or     │
    │   │         record it in anchor_disputes (an owned artist)           │
    │   ├─► prove_identity("musicbrainz")     FIRST — stage 1b follows a   │
    │   │                                     proved MBID to its siblings  │
    │   ├─► prove_identity("deezer")          proved / provisional / refused
    │   └─► prove_identity("discogs")                                      │
    │                                          (identityproof.py decides;  │
    │                                           sync.py does the fetching) │
    ├─ (without one) ──────────────────────────────────────────────────────┤
    │   ├─► sources.musicbrainz.resolve_artist (name → MB ID — a guess,    │
    │   └─► sources.deezer.resolve_artist       recorded as origin 'name') │
    │                                                                      │
    ├─► db.add_artist                         (returns new local id) ◄─────┘
    └─► sync.sync_artist(artist_id)
            ├─► _collect_discogs     ─┐ (only if discogs_id present)
            ├─► _collect_musicbrainz ─┼─► merge by normalised title
            ├─► _collect_deezer       ┘   (source_priority wins; MB wins release_type)
            ├─► db.upsert_albums
            ├─► _fetch_tracks_for_artist  (only monitored & unowned, by track_scope)
            │       └─► tries each source in priority order
            ├─► _fetch_artist_meta        (images + bio, gated by SEEKR_META_REFRESH_DAYS)
            └─► _warm_art_for_artist      (download artwork into the disk cache; if SEEKR_ART_CACHE)
    │
    ├─► db.quarantine_provenance(...)         (per provisional id: flag every album
    │                                          row it produced so it contributes no
    │                                          evidence to a later identity decision)
    └─► db.remove_artist(...)                 (only if drop_if_empty and the sync
                                               completed cleanly with zero releases)
```

If the sync raises, `add_and_sync_artist` calls `db.remove_artist(artist_id)` to roll back the row — no half-added artists. A caller that *guessed* the identity can additionally pass `drop_if_empty`, which rolls the row back when the sync succeeds but finds no releases at all, rather than leaving an empty shell somebody has to delete by hand.

Each source's `_collect_*` step is guarded by whether the corresponding cross-reference ID is present on the artist row. An artist anchored on MusicBrainz with no Discogs or Deezer IDs will only sync from MusicBrainz; that's the expected behaviour for artists who don't exist on all three services.

### Source clients

Each client in `sources/` subclasses `BaseClient`, which provides:

- A `LanePool` of N lanes. Each lane is a `requests.Session` holding one persistent connection (with retry-on-5xx) plus its own `RateLimiter`. `get_json` borrows a lane for the whole call — including the 429 `Retry-After` re-GET, so the retry stays on the same IP — and the checkout queue caps in-flight requests to N.
- Common (connect, read) timeout handling driven by `HTTP_CONNECT_TIMEOUT` / `HTTP_READ_TIMEOUT`.

The `RateLimiter` locks only when reading/writing the counter — the actual `time.sleep()` happens outside the lock, so concurrent threads serialise their sleeps independently rather than pile up behind a single lock.

Lane count and floors come from `RATE_LIMIT_PROFILE`:
- `default` — one lane at single-IP citizen rates (safe for all three sources from one machine).
- `proxy` — N = `PROXY_IP_COUNT` lanes, each a persistent connection throttled at that source's per-IP floor. Behind a connection-bound sticky proxy each lane pins to one exit IP, so per-lane throttling caps each IP directly — no division, and the aggregate ceiling lifts by ~N for N IPs. **All three sources throttle per-IP.** Discogs — the tightest, and the only one where this was ever in doubt — is *measured* (`tools/probe_discogs_ratelimit_key.py`; see [Is the Discogs limit per IP or per key?](#is-the-discogs-limit-per-ip-or-per-key)). MusicBrainz and Deezer rest on their documented per-IP rates and have not been probed.

### Source priority

`SOURCE_PRIORITY` (default `discogs,musicbrainz,deezer`) controls two things:

1. **Album metadata wins** — when two sources report the same album (matched by normalised title), the higher-priority source's title/year/thumb are kept. **`release_type` is an exception**: MusicBrainz always wins for it, regardless of source priority, because MB is the only source with a rich type vocabulary (Compilation/Live/Soundtrack/Remix/Mixtape/Demo/Other on top of Album/EP/Single).
2. **Track fetch order** — when fetching track listings, sources are tried in priority order; the first one that returns a non-empty list wins. Each source also has an internal fallback, because "the obvious endpoint returned nothing" is usually a gap in one record rather than an absent tracklist:
   - **Discogs** prefers a master's canonical de-duplicated tracklist, and falls back to the release page when there is no master (a standalone release) or the master comes back empty. It also descends into `sub_tracks`: on work-structured releases — classical above all, but also megamixes, DJ medleys and box sets — the top level is headings and `index` entries with every real track hanging off them.
   - **MusicBrainz** ranks the release group's releases (earliest Official first, which avoids reissue bonus tracks) and tries them **in order** until one yields tracks, capped at 3 attempts. MB routinely files a release with empty `media` alongside a sibling holding the full tracklist, and the ranking puts the empty one first about as often as not.
   - **Deezer** falls back to the tracklist embedded in the album payload when `/album/{id}/tracks` returns nothing — but never after a *partial* pagination failure, where a known-partial list is already in hand and the embedded list is capped.

Cross-source IDs are stored once per album (`mb_release_group_id`, `discogs_master_id`, `discogs_release_id`, `deezer_album_id`), so re-fetching tracks doesn't re-resolve them. The two Discogs columns are **never compared against each other** — masters and releases are different id spaces that overlap, so crossing them binds an unrelated record.

### Performance: caches, materialized views, and connection tuning

The library and artist pages are read-heavy and were once dominated by per-request recomputation. Several layers now keep the hot paths cheap; all of them are correctness-preserving (a cold cache or a pending rebuild just does the work inline, exactly as the old code did).

- **Materialized `artist_genres` table** (m010). The per-artist genre aggregation — the share-rule + top-N popularity formula behind every genre tag, the library genre filter, and the genres-page counts — used to run as a correlated aggregate query on every read. It's now materialized into a junction table. `db.Database` keeps it current without a cron: `set_album_genres`/`set_album_genres_bulk` refresh just the touched artists, and a **generation counter** triggers a full rebuild whenever the formula knobs change. The counter is bumped on any settings write and starts stale at process boot, so each startup rebuilds once (also repairing drift from any `album_genres` writes that happened while the process was down). Because the table is created empty by the migration (the knobs resolve through the settings catalog, which migrations can't reach), the first read after startup builds it.
- **In-process caches.** Collection stats (the library header counts), the genre list, and resolved settings values are memoized on the `Database` instance and invalidated by their writers (e.g. `upsert_albums`/`set_owned`/`remove_artist` drop the stats cache; settings writes clear the value cache and the genre-formula param cache). These back hot reads — every art request and every page that checks whether downloads are enabled hits the settings cache — so a fresh `SELECT` per call was pure waste.
- **Startup warm.** A daemon thread runs `db.warm_caches()` at boot (the `artist_genres` rebuild plus the genre-list and stats caches), so the first `/ui` hit after a restart doesn't pay the lazy first-read cost on the request path. A failure there is non-fatal — the first request just falls back to building lazily.
- **Persisted `normalized_name`** (m011). Library search and the A–Z letter rail fold artist names through `matching.normalize_title`. That folding used to run per row via a `seekr_normalize` SQL callback (into Python, on every keystroke, twice per request). The folded form is deterministic, so it's now stored in an indexed `COLLATE NOCASE` column and SQLite's prefix `LIKE` uses the index directly.
- **Per-connection SQLite PRAGMAs.** Each thread's connection opens WAL with `synchronous=NORMAL` (drops one fsync per commit — corruption-safe under WAL; the only exposure is losing the *last* committed transaction on an OS crash/power loss, never a damaged file), `temp_store=MEMORY`, a ~16 MB page cache (`cache_size=-16000`), and a 256 MB `mmap_size` for memory-mapped reads.

### Schema migrations

`migrations.py` is an append-only list of `(name, function, manages_own_tx)` migrations. A `schema_migrations` table tracks which have already run. Migrations execute at startup via `db.init()`. To add one, **append** a new function to `MIGRATIONS` — never reorder or delete existing entries.

Currently shipped migrations:

| # | Name | What it does |
|---|---|---|
| 001 | `initial_schema` | Creates the `artists`, `albums`, and `tracks` tables together with their indexes, in one place. (Earlier per-step migrations were folded into this before the source-agnostic schema was introduced.) |
| 002 | `unique_cross_refs` | Replaces the non-unique partial indexes on `artists.discogs_id` / `mb_id` / `deezer_id` with **UNIQUE** partial indexes. The non-unique form left it possible for two `artists` rows to point at the same external artist if two `POST /artists` requests raced past the application-level pre-check before either insert landed — common during collection imports, where collaborations cause the same contributing artist to be resolved from multiple albums in parallel. The unique form forces the second insert to fail hard at the DB layer; `db.add_artist` catches the `IntegrityError`, looks up the existing row by any cross-ref, and returns its `id` — so the caller's "ensure this artist is monitored" intent is satisfied either way. |
| 003 | `settings` | Adds the generic key/value `settings` table backing runtime state that isn't artist/album data. |
| 004 | `genres` | Adds `genres` (one row per distinct genre, deduped on a normalized key) and the `album_genres` junction. Genres are album-level, read from the user's file tags by the importers; an artist's genres are aggregated from its albums using a share rule (a genre must appear on a configurable fraction of the artist's tagged albums — see `SEEKR_GENRE_MIN_SHARE`) capped to the top N most popular (`SEEKR_GENRE_MAX_PER_ARTIST`), so a one-off album doesn't pollute the set and a sprawling tag list stays tidy. The aggregation was originally derived purely at query time; m010 later materialized it into an `artist_genres` table for speed (kept current automatically, so tuning the rule still needs no manual re-scan or rebuild — see m010). Both junction sides cascade on delete. |
| 005 | `artists_name_index` | Adds an index on `artists(name COLLATE NOCASE)`. The library view, its COUNT, and the bulk-sync path all order by name; this makes the common unfiltered listing index-ordered instead of a full-table sort per request. |
| 006 | `artist_meta` | Adds the artwork/bio columns: `image` (full-size hero image URL; `thumb` keeps the small one), `bio_source` (which source `profile` came from), and `meta_synced_at` (when images/bio were last refreshed — gates re-fetching against `SEEKR_META_REFRESH_DAYS`). `profile`/`thumb` have existed since m001 and are now populated by the sync meta fetch. See [Artwork & biographies](#artwork--biographies). |
| 007 | `album_path` | Adds `albums.path` — the album's directory relative to the music root (POSIX form), written by the collection scan and read by the web UI's ZIP download routes. NULL = location unknown. Preserved across un-own (like `wanted`). See [Downloading your albums](#downloading-your-albums). |
| 008 | `users` | Adds the `users` table (id, `username` UNIQUE COLLATE NOCASE, `password_hash`, `role`, `created_at`) backing named accounts and permission groups. `password_hash` is the self-describing `pbkdf2_sha256$<iterations>$<salt>$<hash>` string from `webauth.hash_password`, so the work factor travels with each hash. No rows are seeded by the migration — `main.py` bootstraps an `admin` from `SEEKR_UI_PASSWORD` on startup when the table is empty, so existing single-password deployments keep working. See [User accounts & roles](#web-ui). |
| 009 | `user_role_rename` | One-line data fix: renames any `users.role = 'users'` to `'user'`. The middle permission group briefly shipped under the plural literal; the auth middleware logs out sessions whose role it doesn't recognise, so rows carrying the old value are renamed in place rather than left unusable. |
| 010 | `artist_genres` | Materializes the per-artist genre aggregation (formerly recomputed on every read) into an `artist_genres` junction table, with a reverse `(genre_id, artist_id)` index so the library's genre filter is index-only. Both FKs cascade on delete. The table is **created empty** — populating it needs the share-rule knobs, which resolve through the settings catalog (DB-override→env→default) that migrations can't see — so the first read after startup builds it, and a background warm at startup pre-pays that cost off the request path. `db.Database` keeps it current automatically: a per-artist refresh on `set_album_genres`, and a generation-counter-guarded full rebuild whenever the formula knobs change (a UI/settings write bumps the counter; the next read rebuilds). That generation counter starts stale every process, so each startup rebuilds once — which also repairs any drift from album_genres writes that landed while this process wasn't running. Net effect for the user is unchanged from the old query-time form: edit a genre knob and the next page reflects it, no manual re-scan. **New `album_genres` writers must go through `db.set_album_genres`/`set_album_genres_bulk`** (or otherwise refresh this table), or the materialized view drifts until the next rebuild. |
| 011 | `artists_normalized_name` | Adds `artists.normalized_name` (`matching.normalize_title` output: lowercased, punctuation stripped, accents folded; `COLLATE NOCASE`) plus an index on it, and backfills every existing row. The library search and A–Z letter rail previously folded names at query time via a `seekr_normalize` SQL callback — a per-row trip into the Python interpreter that full-scanned `artists` on every keystroke (and twice per request: page rows + header COUNT). The stored, indexed column lets SQLite's prefix `LIKE` use the index instead. **Invariant:** any path that writes `artists.name` must write `normalized_name` in step (today `add_artist` is the only name writer). |
| 012 | `users_name` | Adds `users.name` — a **display name** distinct from the login `username` — and backfills it to the username for existing rows so nothing renders blank. Surfaced on the Users page and settable via `seekr-agent user add --name` and the Users page. |
| 013 | `download_log` | Adds the `download_log` table backing the [Download activity log](#download-activity-log) — one row per album/discography download **or audition stream**, recording user/role/IP/User-Agent snapshots, `kind`, target id, denormalized title, `planned_bytes` vs actual `bytes_sent`, and a `started`→`completed`/`aborted`/`error` status. `user_id` is `ON DELETE SET NULL` (a deleted account's history survives for audit) while the denormalized `username`/`title` keep the row legible after the referenced rows are gone. Indexed on `user_id` and `started_at`. Rows are pruned on startup per `SEEKR_DOWNLOAD_LOG_RETENTION_DAYS`. |
| 014 | `artist_priority` | Adds `artists.priority` — the manual [Wanted-queue](#step-6--the-wanted-list) rank set by dragging artist groups on `/ui/queue`. `NULL` means automatic (fall back to date-added FIFO); a non-NULL value is the manual rank (lower = higher in the queue). Honoured directly by `GET /wanted`, so the UI order drives the downloader. |
| 015 | `album_aliases` | Adds `album_aliases` — cross-source dedup memory. When two sources spell the same release differently, both land as separate rows and the [dedupe pass](#limitations) (`SEEKR_DEDUPE_ALBUMS`) merges them once their tracklists prove identical; this table records each merged-away `(artist_id, normalized_title)` → canonical `album_id` so the *next* sync's upsert redirects the variant onto the survivor instead of re-creating it (and re-fetching its tracks through the rate-limited proxy). The PK mirrors the `albums` unique key for a single keyed lookup; both FKs cascade, so dropping an artist or the canonical album clears its aliases and a re-added album can't be shadowed by a stale redirect. |
| 016 | `users_disabled` | Adds `users.disabled` — suspend an account without deleting it. A disabled user can't log in, and any live session is revoked on its next request (the auth middleware re-reads the row and treats it like a revoked one). Non-destructive: role, display name, password hash, and download-log references are untouched, so re-enabling restores access. `DEFAULT 0` leaves every existing account active. |
| 017 | `album_files` | Adds `album_files` — the per-album file manifest, `(album_id, relpath) → size, mtime`, with `relpath` in POSIX form **relative to the album directory** (not the music root), so it survives a move and is independent of `albums.path`. A local mount can answer "what files make up this album" with a live `os.walk` + `stat`; a remote collection reached over a tailnet cannot afford a per-file round trip at hundreds of thousands of tracks. the collection scan already walks every album, so it records the manifest here and the remote storage backend serves listings and ZIP size previews straight from the DB — leaving the remote host responsible only for streaming bytes. FK cascades on album delete. |
| 018 | `artist_similar` | Adds `artist_similar` — the persisted similarity edges behind [Related artists & discovery](#related-artists--discovery). Last.fm and ListenBrainz each expose a per-artist "similar artists" ranking, which sync unions into one list; previously those edges seeded imports and were then discarded. Storing them lets the artist page list the related artists you *own* and the Discover page rank the ones you *don't* by how many of your artists point at them, without re-hitting the rate-limited APIs on every view. The neighbour is stored by name plus its normalized form (matching `artists.normalized_name`, so ownership resolves by a case/accent-folded match) and its MusicBrainz id when the source supplied one. |
| 019 | `album_source_id_indexes` | Partial indexes on `albums.deezer_album_id`, `discogs_master_id`, and `mb_release_group_id` for the scan's **global** album-id lookup. The scan's per-artist tiers only see the bound artist's rows, so a release filed under a different contributor is invisible to them; the global lookup resolves an album by source id across the whole library, which without these is a full scan of ~1.4M rows per unmatched album. Partial (`WHERE ... IS NOT NULL`) because most rows carry at most one of the three. |
| 020 | `album_release_key` | Adds a per-row "which release is this" key so tallies can count **releases** rather than rows. An album is filed once per credited artist (`UNIQUE(artist_id, normalized_title)`) — that's what makes an artist page work, since a collaboration has to appear under each contributor — but it means a naive `COUNT(*)` over `albums` overcounts a collaboration once per credit. The column is `VIRTUAL` (`ALTER TABLE` cannot add a `STORED` one), so it costs no rewrite of the table. |
| 021 | `album_search_index` | Adds `album_search`, an **FTS5** virtual table over album title + artist name, so the UI can search the catalogue rather than only the ~18k artist names. `LIKE '%term%'` cannot use an index and scans every row — unusable at ~1.3M albums, and a prefix-only match isn't the question users are asking. The index is kept current by **triggers** (`album_search_ai` / `_ad` / `_au` on `albums`, plus `album_search_artist_rename` on `artists`), not by application code, so any writer stays consistent automatically. |
| 022 | `artists_dead_probe_index` | A partial index making the library status strip's "dead at source" count affordable. `db.count_dead_at_source()` runs on **every library page view**; without the index it is a full `SCAN` of `artists`, and that table carries ~31 MiB of `profile` bio text, so the scan pages all of it in — measured 65–88 ms at 18k artists against a 50 ms budget. Partial on `WHERE synced_at IS NOT NULL`. Partial indexes regress silently, so assert `EXPLAIN QUERY PLAN` against the real SQL string when touching that query. |
| 023 | `artist_cross_ref_origin` | Adds `artists.mb_id_origin` / `deezer_id_origin` / `discogs_id_origin` — whether each cross-reference id is a **fact** the caller supplied (an MBID typed into Add, or one Last.fm returned) or a **guess** this codebase made by searching the source's catalogue for the artist's *name*. Nothing recorded the difference, and the two are not interchangeable: sync's `_resolve_distinct` refuses to attach a sibling id whose owning row carries a contradicting `mb_id`, and that refusal is only as good as the id it trusts. The merge page also surfaces the origin, so an operator judging which row's ids to keep can see which are guesses. |
| 024 | `artist_split_findings` | **Dropped again by migration 030 — this table no longer exists.** It held rows that sync observed holding **two artists' catalogues** (one `artists` row that two sources disagree about), backing the retired Mixed discography page. The detection that filled it compared one row's per-source release lists to each other to decide identity, which the provenance work forbids, so B5 removed it; the split *remedy* is untouched and still reachable from [Merge / split artists](#web-ui). 024 still runs on a fresh database and 030 drops it immediately after — migrations are replayed, not rewritten. |
| 025 | `album_discogs_release_id` | Adds `albums.discogs_release_id` plus a partial index. Discogs `/artists/{id}/releases` returns two item types: a **master** (canonical de-duplicated tracklist at `/masters/{id}`) and a **standalone release** with no master page — singles, splits, promos, roughly half a large artist's catalogue — whose tracklist exists only at `/releases/{id}`. Sync stored only the master id, so a standalone release landed with **no source id in any column**: the track fetch had nothing to call, made no request, logged nothing, and left `tracks_synced_at` NULL forever, which in turn kept its artist from ever stamping `synced_at`. **Master and release ids are different id spaces that overlap** — master `21070` and release `21070` are unrelated records — so the two columns are never compared or OR-ed against each other. Nothing is back-filled: the id isn't derivable from what's stored, and each artist's next sync fills it from the listing already being fetched. |
| 026 | `album_provenance` | Adds `album_provenance` — which `(source, source_artist_id)` each album arrived under, plus a `quarantined` flag and `first_seen`. `upsert_albums` merges by `(artist_id, normalized_title)` and COALESCEs every source's ids onto one row, so after the merge "MusicBrainz returned this" and "Deezer returned this" are indistinguishable on `albums` — which is exactly why a mis-resolved Deezer id was untraceable when 95.7% of album rows come from a sync. The key includes `source_artist_id` so an album keeps a record of **every** id it has arrived under (an artist's id changing, a quarantine promote/discard, a merge re-homing albums). `quarantined` lives here rather than on `albums` for the same reason the table exists: a flag on `albums` would be laundered away by the COALESCE merge, while a flag per `(album, source, source_artist_id)` survives it. Nothing is back-filled — which existing rows came from a guess is not knowable retroactively — so provenance accumulates from the next sync forward. See [Artist identity](#artist-identity-proving-a-cross-reference-id). |
| 027 | `import_drops` | Adds `import_drops` — discovery-import entries no door could place, keyed on `(name, door)` with the identifiers that were tried and a `times_seen` counter. An artist no source can place has no discography to fetch, so it is dropped rather than queued; but a drop with no record would make that rule unfalsifiable. **Deliberately not a work queue**: no status, no `dismissed_at`, no assignee — the moment it grows an actionable column it has become the review list the design exists to forbid. Keyed on the door as well as the name because an entry Spotify cannot place may be trivially placeable from Last.fm. |
| 028 | `identity_findings` | Adds two tables, both logs rather than queues for the same reason as 027. `anchor_disputes` — the reference set proves an artist id that is **not** the one the row was created under; for an import the add is refused, but an owned artist's row must exist (it is backed by files on disk), so the contradiction is recorded instead. Keyed on `(source, declared, proved)`, keeping both ids because *which* wrong id is the evidence. `proved_collisions` — an id the ladder **proved** is already held by another row. Under the old rules that was two guesses disagreeing; under the identity gate it is evidence that the two rows are one artist. Nothing is merged on it: this makes the population countable so the merge rule gets chosen from data rather than from argument. Worth knowing that a collision is not an error today — `db.add_artist` catches the UNIQUE violation and returns the conflicting row with `created=False`, so this table is the only trace anything happened. |
| 029 | `track_duration` | Adds `tracks.duration_s` — the per-track duration all three sources were already sending and every parser was throwing away (Deezer's integer `duration`, Discogs's `"m:ss"` text, MusicBrainz's `length` in milliseconds). Without it the identity ladder's tracklist stage was unbuildable for want of durations to compare, while the data was being fetched and paid for the whole time. **NULL, not 0**, for a track whose source gives none: the comparison drops a track carrying no duration, because a title-only match is a name judgement wearing a tracklist's clothes — but a zero would *not* be dropped and would compare equal to every other zero, so a `DEFAULT 0` would quietly make every un-synced track a zero-second one. Nothing is back-filled; each album's next track sync fills it from the payload already being fetched. No index — nothing looks a track up *by* its duration. |
| 030 | `drop_artist_split_findings` | Drops m024's `artist_split_findings` table. Nothing writes findings any more: B5 retired the sync-time detection that filled it, which compared one Seekr row's per-source release lists to each other to decide identity — the row-to-row comparison the provenance work forbids. The table held 1,246 findings over 18,235 artists on the 2026-08-13 snapshot, but none had ever been dismissed or acted on, so this destroys no operator judgement. The split **remedy** is untouched and still reachable from [Merge / split artists](#web-ui). |
| 031 | `provenance_quarantined_index` | A **partial** index on `album_provenance(source, source_artist_id, album_id) WHERE quarantined = 1`, for the [Identity page](#web-ui). `album_provenance` is the second-largest table in the schema — 2,408,037 rows on the 2026-08-15 snapshot — and `quarantined` had no index at all, because until that page nothing ever *selected* on it. All three of the page's quarantine queries read those 2.4M rows to find 46, measured at 502 ms / 1,328 ms / 1.5–4.9 s, so the page took **3.1–7.5 seconds to render, every view**; with the index it is **0.6 ms**. Partial because the flag is overwhelmingly 0 — a full index would be 2.4M entries answering a question about a handful, and would tax every provenance write. The column order matches the summary's `GROUP BY` so the grouping reads the index in order. **Partial indexes regress silently**: SQLite uses one only where the query's `WHERE` provably implies the index's, so changing `quarantined = 1` to `quarantined > 0` returns identical rows and quietly restores the 2.4M-row scan. The queries are therefore hoisted to constants in `db.py` and `tests/test_identity_page.py` asserts `EXPLAIN QUERY PLAN` against those shipped strings — the same lesson as m022. |
| … | | **Migrations 032–039 are not documented here** — a standing gap, not a statement about them. See `migrations.py`, which carries the reasoning per migration. |
| 040 | `album_scan_signatures` | The collection scan's `--incremental` cache: `(root_key, album_relpath)` → the folder's audio signature. It lived in a JSON file under `$XDG_CACHE_HOME` on whichever host ran the old CLI, keyed on the **absolute** path — so the same album was a different entry under the agent's `/music` than under a host mount, and switching collection mode silently invalidated the whole cache with no symptom but a slow run. `album_relpath` is the only key stable across both backends, and it is the spelling `album_files.relpath` already uses. Living in the database also means a **rebuild drops it**, which closes the trap where `--incremental` skipped precisely the folders a drop-and-reimport had un-owned. `root_key` identifies a *collection*, not a mount, and must never be derived from the mount path or the mode — that reintroduces the bug. `newest_mtime` is nanoseconds and needs 64 bits. |

The third tuple element (`manages_own_tx`) is reserved for migrations that need to toggle `PRAGMA foreign_keys` — which can't be done inside a transaction. Such migrations manage their own `BEGIN`/`COMMIT` and call `_record()` themselves. Neither m001 nor m002 needs this; future table-rebuild migrations might.

### Importers

The collection scan runs **server-side**, in `collectionscan.py`, and reads the
collection through the `Storage` seam — so one implementation covers both a
local `SEEKR_MUSIC_ROOT` mount and a remote collection agent, and the scan never
learns which it is on. It was host-side until September 2026, implemented inline
in the single-file `seekr` CLI and driving the server over HTTP, because the
container did not mount the music directory. The remote-collection agent removed
that constraint: the parse still happens next to the files (`collectioninv.py`,
copied into both images), but everything that needs the database now happens in
the process that has one.

---

## Local development

```bash
pip install -r requirements.txt
DISCOGS_TOKEN=your_token uvicorn main:app --reload
```

Useful tips:

- The database is created automatically as `seekr.db` on first run. Schema migrations run automatically on startup. Override the location with `SEEKR_DB_PATH`.
- `uvicorn --reload` is fine for iterating on routes, but be aware that the in-memory `_full_sync_lock` is reset on every reload — don't trust the "already running" guard across hot reloads.
- Logs go to stdout, formatted with timestamps. uvicorn's own loggers are reconfigured at startup to match the rest of the app's format — see the top of `main.py`.
- The interactive API docs at `/docs` are the fastest way to explore endpoints during development — set `SEEKR_ENABLE_DOCS=1` to turn them on (they're off by default). Running `uvicorn` locally with no `SEEKR_API_KEY` also trips the unauthenticated-API startup guard, so set a key or `SEEKR_ALLOW_OPEN_API=1` for local work.

The `seekr-agent` CLI ships in the collection-agent image and needs nothing
installed — `docker exec collection-agent seekr-agent …`. It is a passthrough
to the API (`requests` and argparse, nothing else), so running it outside that
image needs only `requests`.

### Running the tests

The project ships a `unittest` suite (under `tests/`, ~3,680 tests) covering the pure helpers (title normalisation, album matching, duration parsing), the [identity ladder](#artist-identity-proving-a-cross-reference-id) (`identityproof` verdicts and thresholds, `referenceset` normalisation — and `trackbridge`), the `Database` schema + ownership/monitor-mode interactions, the settings catalog and migrations, each source client, the art cache and ZIP streamer, the collection observer (`collectioninv`: tag reading, signatures, manifests) and the scan's decision half (`collectionscan`: the match tiers, artist resolution, the reference-set lead rule), the auth layer (`webauth`: the per-role request-gating matrix, password hashing/verification, and the login throttle — `test_web_auth.py`), and the JSON API + web UI routes (exercised through the real ASGI stack with Starlette's `TestClient`). It's a regression safety net, not exhaustive end-to-end coverage — for that, see [`test-environment/e2e-harness/`](test-environment/README.md#91-e2e-harness--driving-the-running-stack), which drives a real browser against a real stack.

The route tests need `httpx` (which backs `TestClient`), and six modules build real tagged FLAC/MP3 files with `mutagen` rather than mocking the tag layer, so install the dev requirements rather than just the runtime ones:

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements-dev.txt   # Linux/macOS: .venv/bin/python
.venv/Scripts/python -m unittest discover -v
```

Takes about **6 minutes** (measured 2026-08-15: 3242 passed / 1 skipped / 609 subtests in 359 s), with no network or third-party service required. The DB tests use a throwaway file under `tempfile.TemporaryDirectory()`, so nothing persists between runs.

> **Use the repo's `.venv`, not a bare `python` or `py -3.14`.** A system interpreter without `Pillow` fails *collection* on 16 test modules (`art_cache` imports `PIL` at module scope), producing a wall of import errors that looks nothing like a test failure. `requirements-dev.txt` on top of `requirements.txt` is what makes the suite runnable. The suite also cannot run **inside** the container: the image ships server modules only, so there is no `/app/tests` and no `pytest`.

The same suite runs in CI on every push and pull request to `main` via `.github/workflows/test.yml`. The workflow file lives under `.github/workflows/` because that path is recognised by both GitHub Actions and Gitea/Forgejo Actions, so the same file works on either host.

---

## Extending seekr

### Adding a new source

1. Create `sources/<name>.py` with a client class that subclasses `BaseClient`.
2. Implement the minimum surface: `resolve_artist(name) -> Optional[external_id]`, list-albums-for-artist, and `fetch_tracks(external_id) -> Optional[list[RemoteTrack]]`.
3. Add a `<name>_id` column to the `artists` table via a new migration and update the `source` `CHECK` constraint to include the new name. (Also add an index on the new column following the pattern of `idx_artists_mb_id`.)
4. Wire the client into `SourceRegistry` in `sync.py` and add a `_collect_<name>` helper alongside the existing `_collect_discogs` / `_collect_musicbrainz` / `_collect_deezer`. Guard the call in `sync_artist` on `if artist.get("<name>_id"):` so artists without that cross-reference don't crash.
5. Add a `/sources/<name>/artists/{<name>_id}` lookup endpoint in `main.py` (mirror the existing `lookup_discogs_artist` / `lookup_musicbrainz_artist` / `lookup_deezer_artist` shape). If host-side importers need to resolve artists by ID on the new source, also add a matching `fetch_<name>_artist` helper to the `seekr-agent` CLI alongside the existing `fetch_discogs_artist` / `fetch_mb_artist` / `fetch_deezer_artist` helpers (they live in the `§ client` section of the single-file CLI).
6. Add the new source's name to the `SOURCE_PRIORITY` parsing default.

### Adding a new HTTP route

1. Add the route to `main.py`. Place literal-path routes (`/artists/search/...`) **before** any variable route on the same prefix (`/artists/{artist_id}`) — FastAPI matches in registration order.
2. Read/write the database through the `db` instance only — never open a SQLite connection directly. The write lock matters.
3. If the route triggers a long-running operation, return immediately and dispatch via `BackgroundTasks`. Wrap with a non-blocking lock if it must not overlap with itself (see `_full_sync_lock` for the pattern).

### Adding a migration

Append a new `_mNNN_description` function to the `MIGRATIONS` list in `migrations.py`. Each function takes a `sqlite3.Connection` and runs whatever DDL/DML it needs. Do not modify existing migrations — production databases will already have them applied. If your migration needs to toggle `PRAGMA foreign_keys` (e.g. for a table rebuild), set the third tuple element to `True` and manage your own transactions.
