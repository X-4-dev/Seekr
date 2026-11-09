"""settings.py - configuration catalog, resolution, and validation.

Single source of truth for every variable seekr reads from the
environment, plus the machinery that lets the non-sensitive ones be
edited from the web UI and persisted in SQLite (the generic key/value
`settings` table, namespaced as ``config.<ENV_NAME>``).

Precedence for an editable key: DB override -> environment -> built-in
default. A UI edit therefore always wins over `.env` — the page would
lie otherwise — and deleting the DB row ("reset") reverts to env/default.

Sensitive values (tokens, passwords, secrets, the proxy URL with embedded
credentials) are never DB-backed and never editable: they stay exclusively
in the environment and render masked, exactly as the read-only page did.

Registry-bound settings (proxy lanes, rate-limit profile, source priority,
user agents, HTTP timeouts) are structurally baked into the SourceRegistry
at lifespan startup, so their edits apply on the next restart — the UI
flags them by comparing current resolved values against a boot snapshot.
The genre knobs and MAX_WORKERS are resolved at call time and apply live,
as do the RATE_FLOOR_* keys — those are pushed onto the live registry's
lanes after every save, because the restart that would otherwise apply
them kills any collection scan in flight.
"""

from __future__ import annotations

import dataclasses
import os
import re
from typing import Optional
from urllib.parse import urlsplit

# Variable kinds drive how a value is rendered. Secrets never leave the
# server at all — the page shows only that they're set and how long they
# are; URLs get any embedded password redacted before rendering.
KIND_SECRET = "secret"
KIND_URL = "url"
KIND_PLAIN = "plain"

# Hard ceiling on sync concurrency. sync.py re-exports this as
# MAX_PARALLEL_ARTISTS; it lives here so the MAX_WORKERS validator and the
# worker clamp share one bound without an import cycle.
MAX_PARALLEL_ARTISTS = 64

_DB_PREFIX = "config."

_TRUTHY = ("1", "true", "yes", "on")
_FALSY = ("0", "false", "no", "off")

_SOURCES = ("discogs", "musicbrainz", "deezer")


@dataclasses.dataclass(frozen=True)
class Setting:
    """One catalog entry. ``default`` is the concrete value resolution
    falls back to (None = no fixed default, e.g. MAX_WORKERS tracks
    PROXY_IP_COUNT at call time); ``default_label`` is the human label the
    page shows for an unset value and may describe rather than equal it."""

    name: str
    kind: str
    default_label: str
    desc: str
    editable: bool = False
    sensitive: bool = False
    restart_required: bool = False
    value_type: str = "str"  # str | int | float | bool | enum | csv | url
    choices: tuple[str, ...] = ()
    min_value: Optional[float] = None
    max_value: Optional[float] = None
    exclusive_min: bool = False
    default: Optional[str] = None


# Catalog of every variable seekr reads from the environment, mirroring
# env.example's grouping and prose. Hardcoded here rather than parsed from
# env.example because the Docker image ships only server-side code — the
# example file is host-side documentation and isn't in the image.
SECTIONS = (
    {
        "title": "Required",
        "required": True,
        "vars": (
            Setting(
                "DISCOGS_TOKEN", KIND_SECRET, "",
                "Discogs personal access token — the primary metadata source. "
                "Get one at discogs.com/settings/developers.",
                sensitive=True,
            ),
        ),
    },
    {
        "title": "Optional sources",
        "vars": (
            Setting(
                "MB_TOKEN", KIND_SECRET, "anonymous requests",
                "MusicBrainz token. Works without one, but authenticated "
                "requests are less likely to be rate-limited.",
                sensitive=True,
            ),
            Setting(
                "DEEZER_TOKEN", KIND_SECRET, "anonymous requests",
                "Deezer token. Leave blank to use the API anonymously.",
                sensitive=True,
            ),
            Setting(
                "LASTFM_API_KEY", KIND_SECRET, "bundled public key",
                "Last.fm API key for the tag importer. Set your own to use a "
                "private key's rate budget instead of sharing the bundled one.",
                sensitive=True,
            ),
            Setting(
                "LISTENBRAINZ_TOKEN", KIND_SECRET, "anonymous requests",
                "ListenBrainz user token (free: listenbrainz.org/settings/). "
                "Needed for ListenBrainz popularity data in 'popular "
                "releases only' — without it that source is skipped. The "
                "other ListenBrainz features work without one.",
                sensitive=True,
            ),
        ),
    },
    {
        "title": "Source behavior",
        "vars": (
            Setting(
                "SOURCE_PRIORITY", KIND_PLAIN, "discogs,musicbrainz,deezer",
                "Comma-separated source priority for album metadata (title, "
                "year, type, cover) -- lower index wins. Track lookups have "
                "their own orders below.",
                editable=True, restart_required=True,
                value_type="csv", choices=_SOURCES,
                default="discogs,musicbrainz,deezer",
            ),
            Setting(
                "TRACK_SOURCE_PRIORITY", KIND_PLAIN, "musicbrainz,discogs,deezer",
                "Order in which sources are asked for an album's TRACKLIST; "
                "the first that has one wins and is what the downloader "
                "matches files against. MusicBrainz first: its tracklist is "
                "the earliest official release (no reissue bonus tracks), "
                "nearly always carries durations, and a local mirror answers "
                "it without touching Discogs' 60/min-per-IP budget. Deezer "
                "last: it often lists one particular edition. Only sources "
                "also in SOURCE_PRIORITY are asked; enabled sources left off "
                "this list are asked after the listed ones. Applies "
                "immediately on save; tracklists already stored are not "
                "refetched.",
                editable=True,
                value_type="csv", choices=_SOURCES,
                default="musicbrainz,discogs,deezer",
            ),
            Setting(
                "DURATION_SOURCE_PRIORITY", KIND_PLAIN, "musicbrainz,deezer,discogs",
                "Order in which sources are asked for missing track "
                "DURATIONS -- when the winning tracklist lacks them, and by "
                "the duration fill. Only durations are copied, and only from "
                "a tracklist that lines up track for track, so a source's "
                "edition does not matter here; what does is how cheaply it "
                "answers and how often it has durations. Discogs last: its "
                "master tracklists often have none. Only sources also in "
                "SOURCE_PRIORITY are asked; enabled sources left off this "
                "list are asked after the listed ones. Applies immediately "
                "on save.",
                editable=True,
                value_type="csv", choices=_SOURCES,
                default="musicbrainz,deezer,discogs",
            ),
            Setting(
                "USER_AGENT", KIND_PLAIN, "seekr/2.0 +https://github.com/seekr",
                "User-Agent sent on Discogs and Deezer requests.",
                editable=True, restart_required=True,
                default="seekr/2.0 +https://github.com/seekr",
            ),
            Setting(
                "MB_USER_AGENT", KIND_PLAIN,
                "placeholder contact — override for production",
                "User-Agent for MusicBrainz. Their TOS requires real contact "
                "info (email or URL) so they can reach you if the client "
                "misbehaves.",
                editable=True, restart_required=True,
                default="seekr/2.0 ( seekr@example.com )",
            ),
            Setting(
                "SEEKR_DEDUPE_ALBUMS", KIND_PLAIN, "on",
                "After a track sync, merge albums that are the same release "
                "spelled differently across sources (e.g. \"Splitting The "
                "Atom\" vs \"Splitting The Atom EP\") when their tracklists are "
                "identical. Off leaves such duplicates as separate rows.",
                editable=True,
                value_type="bool",
                default="1",
            ),
            Setting(
                "SEEKR_DEDUPE_ACROSS_SAME_NAMED", KIND_PLAIN, "on",
                "Let that merge also collapse a release held under a "
                "SAME-NAMED artist row. MusicBrainz carries duplicate entities "
                "for one artist and the discovery importers add them by MBID, "
                "so the same release ends up under two rows — one marked owned "
                "by the scan, the other left unowned and re-wanted forever. A "
                "row must share a multi-track release before it is paired, so "
                "two genuinely different same-named artists — who can each have "
                "a single of the same name — are not merged. Off keeps the "
                "per-artist behaviour only.",
                editable=True,
                value_type="bool",
                default="1",
            ),
            Setting(
                "SEEKR_B2_REPORT_NAME_ORIGIN", KIND_PLAIN, "off",
                "Report only — never writes. On a re-POST of an artist we "
                "already hold, also re-prove the cross-reference ids that "
                "arrived as GUESSES — origin 'name', or no recorded origin "
                "at all, which is how every id attached before migration "
                "023 reads — and log whether the evidence agrees with the "
                "id held or names a different one. An overturn was measured "
                "wrong 64% (Deezer) / 80% (Discogs) of the time against a "
                "4.2% / 10.3% base rate, so the disagreements are a "
                "high-precision work list rather than a diff to apply. "
                "Nothing is attached, promoted or retracted whatever it "
                "finds. NOTE this fires only on a re-POST of an "
                "already-monitored artist: the collection scan does not "
                "re-POST one (it short-circuits on the monitored branch), so "
                "a bulk run is NOT a driver for it "
                "(C122). The library-wide report is "
                "tools/probe_b2prime_report.py. Requires "
                "SEEKR_PROVE_IDENTITY.",
                editable=True,
                value_type="bool",
                default="0",
            ),
            Setting(
                "SEEKR_PROVE_IDENTITY", KIND_PLAIN, "on",
                "Attach a cross-reference id to a new artist only when the "
                "evidence it arrived with proves that id (A5). On — the "
                "default since v2 — an id nothing proves is simply not "
                "attached, so the artist is added with fewer sources rather "
                "than the wrong ones. Off, the id is taken from a name search "
                "and attached unless an existing row provably contradicts it, "
                "which is how one artist's discography ends up under a "
                "same-named artist's row; that is the defect this gate exists "
                "to close, so turning it off restores it. This is the only "
                "setting that can cause an artist NOT to be added: an import "
                "whose identity cannot be established anywhere is dropped and "
                "recorded. Turning it off restores the previous add path "
                "exactly, on the next add.",
                editable=True,
                value_type="bool",
                default="1",
            ),
            Setting(
                "SEEKR_POPULAR_TRACKS_DEFAULT", KIND_PLAIN, "10",
                "Default top-track count for the 'popular releases only' "
                "wanted scope when adding or importing artists: the albums "
                "containing the artist's N most-streamed tracks are marked "
                "wanted. Popularity comes from Last.fm; ListenBrainz and "
                "Deezer are asked when Last.fm has nothing, or when its "
                "answer barely matches the artist's catalogue (a namesake's "
                "chart).",
                editable=True,
                value_type="int", min_value=1, max_value=100,
                default="10",
            ),
            Setting(
                "SEEKR_BUILD_SIMILAR_GRAPH", KIND_PLAIN, "on",
                "After a sync, store each artist's Last.fm + ListenBrainz "
                "similar-artists list so the artist page can show Related "
                "Artists you own and the Recommendations page can rank ones "
                "you don't. Off leaves those lists empty and skips the fetch.",
                editable=True,
                value_type="bool",
                default="1",
            ),
            Setting(
                "SEEKR_SIMILAR_TTL_DAYS", KIND_PLAIN, "30",
                "How long stored similar-artist edges stay fresh. A sync or "
                "backfill re-fetches an artist's related artists only once "
                "they are older than this, so re-syncs inside the window cost "
                "no extra API calls.",
                editable=True,
                value_type="int", min_value=1, max_value=3650,
                default="30",
            ),
            Setting(
                "SEEKR_SIMILAR_COUNT", KIND_PLAIN, "40",
                "How many related artists to store per artist. Larger gives "
                "richer Related Artists and Recommendations lists at the cost "
                "of a bit more work during the initial backfill.",
                editable=True,
                value_type="int", min_value=1, max_value=100,
                default="40",
            ),
        ),
    },
    {
        "title": "Security",
        "vars": (
            Setting(
                "SEEKR_API_KEY", KIND_SECRET, "API-key auth disabled",
                "Shared-secret API key; requests must send it as X-API-Key. "
                "A valid web-UI login also authorises API calls for that "
                "session.",
                sensitive=True,
            ),
            Setting(
                "SEEKR_UI_PASSWORD", KIND_SECRET, "web UI disabled",
                "Bootstrap admin password: seeds an 'admin' account on first "
                "run, then manage users from the Users page. Blank disables "
                "the browser UI until an account exists (JSON API unaffected).",
                sensitive=True,
            ),
            Setting(
                "SEEKR_INSECURE_COOKIES", KIND_PLAIN, "off",
                "Drop the Secure flag on the session cookie. Only for local "
                "plain-HTTP testing — leave blank in any real deployment.",
                sensitive=True,
            ),
            Setting(
                "SEEKR_SESSION_SECRET", KIND_SECRET,
                "auto-generated, persisted next to the DB",
                "Cookie-signing secret for UI sessions. When blank, a random "
                "secret is generated on first run and reused across restarts.",
                sensitive=True,
            ),
            Setting(
                "SEEKR_SMTP_HOST", KIND_PLAIN, "e-mail disabled",
                "SMTP server used to send password-reset and account-change "
                "e-mail. Blank (with SEEKR_SMTP_FROM and SEEKR_BASE_URL) "
                "disables e-mail reset. Environment only.",
            ),
            Setting(
                "SEEKR_SMTP_PORT", KIND_PLAIN, "587 (465 with ssl)",
                "SMTP server port. Blank uses 587 for STARTTLS and 465 for "
                "implicit TLS (SEEKR_SMTP_SECURITY=ssl).",
            ),
            Setting(
                "SEEKR_SMTP_SECURITY", KIND_PLAIN, "starttls",
                "Transport security: starttls (default), ssl (implicit TLS) "
                "or none. Anything else is treated as starttls.",
            ),
            Setting(
                "SEEKR_SMTP_USERNAME", KIND_PLAIN, "no login",
                "SMTP login name. Blank sends without authenticating.",
            ),
            Setting(
                "SEEKR_SMTP_PASSWORD", KIND_SECRET, "no password",
                "SMTP login password. Never shown, never stored in the "
                "database, and never logged.",
                sensitive=True,
            ),
            Setting(
                "SEEKR_SMTP_FROM", KIND_PLAIN, "e-mail disabled",
                "Sender address on outgoing e-mail, e.g. "
                "seekr@example.com. Required for e-mail reset.",
            ),
            Setting(
                "SEEKR_BASE_URL", KIND_URL, "e-mail disabled",
                "The PUBLIC-LISTENER address used to build password-reset "
                "links, e.g. https://seekr.example.com (no trailing slash). "
                "Must be reachable by the people who receive the e-mail. "
                "Required for e-mail reset.",
            ),
            Setting(
                "SEEKR_TEMP_PASSWORD_DAYS", KIND_PLAIN, "7",
                "Days an admin-issued temporary password stays valid before "
                "the account must be reset again. Whole number, 1 or more.",
            ),
        ),
    },
    {
        "title": "Genre aggregation",
        "vars": (
            Setting(
                "SEEKR_GENRE_MIN_SHARE", KIND_PLAIN, "0.30",
                "Minimum fraction of an artist's genre-tagged albums a genre "
                "must appear on to count as that artist's.",
                editable=True,
                value_type="float", min_value=0.0, max_value=1.0,
                default="0.30",
            ),
            Setting(
                "SEEKR_GENRE_MIN_ALBUMS_FOR_AGG", KIND_PLAIN, "2",
                "Artists with this many or fewer genre-tagged albums keep all "
                "their genres (too little data to aggregate).",
                editable=True,
                value_type="int", min_value=0,
                default="2",
            ),
            Setting(
                "SEEKR_GENRE_MAX_PER_ARTIST", KIND_PLAIN, "5",
                "Hard cap on genres shown per artist; only the most popular "
                "qualifying genres are kept.",
                editable=True,
                value_type="int", min_value=1,
                default="5",
            ),
        ),
    },
    {
        "title": "Artist metadata",
        "vars": (
            Setting(
                "SEEKR_BIO_SOURCE", KIND_PLAIN, "discogs",
                "Where artist biographies come from: Discogs profiles ride "
                "along free with the image fetch; Last.fm wiki text reads "
                "better but adds one call per artist. 'off' disables bios.",
                editable=True,
                value_type="enum", choices=("discogs", "lastfm", "off"),
                default="discogs",
            ),
            Setting(
                "SEEKR_META_REFRESH_DAYS", KIND_PLAIN, "30",
                "How often sync refreshes artist images and bios. Higher "
                "values spare the rate budget; metadata this static rarely "
                "needs more.",
                editable=True,
                value_type="int", min_value=1,
                default="30",
            ),
            Setting(
                "SEEKR_ART_CACHE", KIND_PLAIN, "on",
                "Store every image in a persistent local cache (sync "
                "downloads them; the UI serves from disk), so artwork "
                "survives dead source URLs. Off serves redirects to the "
                "source CDNs instead.",
                editable=True,
                value_type="bool",
                default="1",
            ),
            Setting(
                "SEEKR_ART_CACHE_DIR", KIND_PLAIN,
                "art-cache/ next to the database",
                "Directory the image cache lives in. The default sits "
                "beside the SQLite DB, inside the Docker /data volume.",
            ),
        ),
    },
    {
        "title": "Music library",
        "vars": (
            Setting(
                "SEEKR_MUSIC_ROOT", KIND_PLAIN, "downloads disabled",
                "Path to the music library as this server sees it (the "
                "read-only mount inside the container, e.g. /music). Used when "
                "SEEKR_COLLECTION_MODE is 'local'. Enables ZIP downloads and "
                "audition of owned albums at the locations the collection "
                "scan recorded. Blank disables and hides the download links.",
                editable=True,
            ),
        ),
    },
    {
        "title": "Remote collection",
        "vars": (
            Setting(
                "SEEKR_COLLECTION_MODE", KIND_PLAIN, "local",
                "Where Seekr reads the music collection from. 'local' (default) "
                "serves the SEEKR_MUSIC_ROOT mount; 'remote' proxies a "
                "collection agent over the tailnet (SEEKR_COLLECTION_URL/_KEY), "
                "serving listings from the DB manifest and streaming bytes from "
                "the agent. Changing the mode needs a restart.",
                editable=True, restart_required=True,
                value_type="enum", choices=("local", "remote"),
                default="local",
            ),
            Setting(
                "SEEKR_COLLECTION_URL", KIND_URL, "remote collection disabled",
                "Base URL of the collection agent on the tailnet, e.g. "
                "http://100.64.0.x:8266 (no trailing path). Only used when "
                "SEEKR_COLLECTION_MODE is 'remote'; blank there disables and "
                "hides the download/play links.",
                editable=True, value_type="url",
            ),
            Setting(
                "SEEKR_COLLECTION_KEY", KIND_SECRET, "agent auth disabled",
                "Shared secret seekr sends as X-API-Key to the collection "
                "agent; must equal the agent's SEEKR_COLLECTION_KEY. Only used "
                "when SEEKR_COLLECTION_MODE is 'remote'.",
                sensitive=True,
            ),
        ),
    },
    {
        "title": "Download log",
        "vars": (
            Setting(
                "SEEKR_DOWNLOAD_LOG_RETENTION_DAYS", KIND_PLAIN, "180",
                "How long to keep download-activity rows (who downloaded what, "
                "from which IP). Older rows are pruned on startup. IP and "
                "User-Agent are personal data, so keep this no longer than you "
                "need; 0 retains everything forever.",
                editable=True,
                value_type="int", min_value=0,
                default="180",
            ),
        ),
    },
    {
        "title": "Downloader / Soularr",
        "vars": (
            Setting(
                "SOULARR_URL", KIND_URL, "downloader control disabled",
                "Base URL of the Soularr WebUI on the tailnet, e.g. "
                "http://100.64.0.x:8265 (no trailing path). Lets seekr read "
                "Soularr's status and trigger run/pause/resume. Blank disables "
                "the downloader panel.",
                editable=True,
                value_type="url",
            ),
            Setting(
                "SOULARR_API_KEY", KIND_SECRET, "control commands disabled",
                "Shared secret seekr sends as X-API-Key when forwarding "
                "run/pause/resume to Soularr; must equal Soularr's "
                "[WebUI] api_key / SOULARR_API_KEY. Independent of "
                "SEEKR_API_KEY (which secures the reverse, data-path "
                "direction). Status polling needs only SOULARR_URL; the "
                "mutating controls need this too.",
                sensitive=True,
            ),
            Setting(
                "SEEKR_NTFY_URL", KIND_URL, "alerts disabled",
                "Full ntfy topic URL, e.g. https://ntfy.sh/my-seekr-alerts. "
                "Seekr posts a line here when a download stack stops taking "
                "work. Blank disables alerting entirely -- the fleet panel "
                "still shows a stalled stack, but nothing is sent. The PN "
                "pipeline uses ntfy too, so one topic can carry both.",
                editable=True,
                value_type="url",
            ),
            Setting(
                "SEEKR_NTFY_TOKEN", KIND_SECRET, "unprotected topic",
                "Bearer token for a PRIVATE ntfy topic. Leave blank for an "
                "unprotected one, which is ntfy's own default and fine for an "
                "unguessable topic name -- but a public topic is readable and "
                "writable by anyone who learns it, so set this if the topic "
                "carries anything you would not publish.",
                sensitive=True,
            ),
            Setting(
                "SEEKR_ALERT_ON_WORKER_DOWN", KIND_PLAIN, "off",
                "Alert when a registered, enabled download stack has not "
                "claimed, renewed or released for 30 minutes -- at two stacks "
                "a silently dead one halves throughput while every panel reads "
                "healthy. OFF by default, so setting SEEKR_NTFY_URL for "
                "anything else does not start paging you about download "
                "stacks. Needs SEEKR_NTFY_URL as well as this.",
                editable=True,
                value_type="bool",
                default="0",
            ),
            Setting(
                "SEEKR_EXPIRE_STALE_CHECKINS", KIND_PLAIN, "on",
                "Mark a self-registered stack as DEPARTED when it stops "
                "checking in for 30 minutes (six missed check-ins). Nothing "
                "else expires a registry row, so without this a stack that "
                "died hard -- SIGKILL, power cut, host crash -- stays listed "
                "as present for ever and is never drained off the end of the "
                "pipeline. A departure is not a deletion: the stack rejoins "
                "automatically the next time it registers. ON by default; it "
                "is a switch rather than a constant because this is the one "
                "path that departs a row without the stack asking, and an "
                "operator debugging a flapping network needs to turn it off "
                "without a rebuild.",
                editable=True,
                value_type="bool",
                default="1",
            ),
            Setting(
                "SEEKR_CHECKIN_HOST_ALLOWLIST", KIND_PLAIN, "tailnet only",
                "Extra hosts or CIDRs a self-registering download stack may "
                "advertise itself at, beyond the tailnet range 100.64.0.0/10. "
                "Comma-separated; names and CIDRs both accepted. Empty by "
                "default, which is correct for a tailnet-only fleet. This "
                "bounds the SELF-ASSERTED base_url a stack sends at check-in "
                "-- the operator PUT is deliberately unbounded, because an "
                "operator may legitimately point Seekr anywhere.",
                editable=True,
                default="",
            ),
        ),
    },
    {
        "title": "Outbound proxy",
        "vars": (
            Setting(
                "PROXY_URL", KIND_URL, "direct connection",
                "Route all outbound source traffic through this proxy. Meant "
                "for a connection-bound sticky proxy that pins each persistent "
                "connection to one upstream IP.",
                sensitive=True,  # the URL embeds the proxy credentials
            ),
            Setting(
                "MUSICBRAINZ_API_BASE", KIND_PLAIN, "musicbrainz.org",
                "Base URL for MusicBrainz, e.g. "
                "http://100.64.10.3:5001/ws/2 to use the private mirror's "
                "forwarder. Serves artist discographies and entity lookups from "
                "the local database instead of the rate-limited public API. "
                "Point it at the FORWARDER, never the mirror itself: artist "
                "searches still need the public API and only the forwarder "
                "routes those. Empty uses musicbrainz.org.",
            ),
            Setting(
                "DEEZER_DIRECT", KIND_PLAIN, "on",
                "Send Deezer straight out of this host instead of through the "
                "proxy. Deezer allows 50 requests/5s per IP, which one "
                "machine can spend on its own, and its edge answers a hot "
                "exit IP with a 403 HTML page -- so the rotator costs Deezer "
                "reliability and buys it nothing. Only affects installs that "
                "HAVE a proxy: without one, Deezer already leaves by this "
                "host. Every other source is untouched.",
                editable=True, restart_required=True,
                value_type="bool",
                default="1",
            ),
            Setting(
                "DEEZER_DIRECT_LANES", KIND_PLAIN, "4",
                "Concurrent Deezer connections when DEEZER_DIRECT is on. They "
                "all share this host's one IP, so the per-IP budget is split "
                "between them -- raising this does NOT raise the request "
                "rate (RATE_FLOOR_DEEZER_DIRECT sets that); it only keeps the "
                "budget spent while requests are in flight rather than idle "
                "waiting for round-trips.",
                editable=True, restart_required=True,
                value_type="int", min_value=1, max_value=32,
                default="4",
            ),
            Setting(
                "MB_LOCAL_LANES", KIND_PLAIN, "4",
                "Concurrent connections to your MusicBrainz mirror (when "
                "MUSICBRAINZ_API_BASE points at one). Like "
                "DEEZER_DIRECT_LANES, raising this does NOT raise the request "
                "rate -- RATE_FLOOR_MUSICBRAINZ_LOCAL sets that, split "
                "between the connections. One connection waits out each "
                "response (~85 ms from the mirror) as well as the floor "
                "before its next call: MEASURED 2026-10-02 against an 85 ms "
                "fake mirror at the 20/s floor, 1 connection made 7.0 "
                "req/s and 4 made 13.6.",
                editable=True, restart_required=True,
                value_type="int", min_value=1, max_value=16,
                default="4",
            ),
            Setting(
                "RATE_LIMIT_PROFILE", KIND_PLAIN, "default",
                "'default' uses single-IP citizen sleeps (one lane); 'proxy' "
                "opens one lane per upstream IP, each throttled at the "
                "source's per-IP floor.",
                editable=True, restart_required=True,
                value_type="enum", choices=("default", "proxy"),
                default="default",
            ),
            Setting(
                "PROXY_IP_COUNT", KIND_PLAIN, "1",
                "Number of upstream IPs the proxy exposes. In proxy mode this "
                "is the lane count — set it equal to the real pool size.",
                editable=True, restart_required=True,
                value_type="int", min_value=1,
                default="1",
            ),
            Setting(
                "PROXY_VERIFY_LANES", KIND_PLAIN, "off",
                "Startup self-check that opens PROXY_IP_COUNT connections and "
                "warns if the proxy exposes fewer distinct exit IPs than "
                "lanes. Advisory only.",
                editable=True, restart_required=True,
                value_type="bool",
                default="0",
            ),
            Setting(
                "PROXY_VERIFY_ECHO_URL", KIND_PLAIN, "api.ipify.org",
                "IP-echo endpoint the lane self-check calls; must report the "
                "caller's IP.",
                editable=True, restart_required=True,
                value_type="url",
                default="https://api.ipify.org?format=json",
            ),
            Setting(
                "MAX_WORKERS", KIND_PLAIN, "tracks PROXY_IP_COUNT",
                "Worker count for /sync and the collection importer. Unset, "
                "it follows PROXY_IP_COUNT so each worker maps to one "
                "upstream IP on average.",
                editable=True,
                value_type="int", min_value=1, max_value=MAX_PARALLEL_ARTISTS,
            ),
        ),
    },
    {
        # Seconds between calls on ONE lane -- i.e. per exit IP, because a lane
        # is pinned to one. Every floor is unset by default and falls back to
        # the value compiled into its client, so an untouched install paces
        # exactly as it always has.
        #
        # These exist because the budget is not Seekr's alone. Anything else
        # routed through the same proxy -- another stack's beets import, say --
        # spends the SAME per-IP allowance, and nothing coordinates the
        # tenants. The right floor therefore depends on what else is running
        # and can only be found by watching a real run, so these apply LIVE:
        # restarting to try a value would kill the scan you were measuring.
        "title": "Source rate limits",
        "vars": (
            Setting(
                "RATE_FLOOR_DEEZER", KIND_PLAIN, "0.2, or 0.12 per proxy lane",
                "Seconds between the starts of Deezer calls on one lane. "
                "Deezer publishes 50 requests/5s per IP, so 0.1 would sit "
                "exactly ON that ceiling; the 0.12 default leaves a little "
                "for a co-tenant, and raising it buys more headroom. "
                "A 403 from api.deezer.com is that ceiling being enforced. "
                "Applies immediately on save — no restart.",
                editable=True, value_type="float",
                min_value=0.0, exclusive_min=True, max_value=60.0,
            ),
            Setting(
                "RATE_FLOOR_DEEZER_DIRECT", KIND_PLAIN, "0.125",
                "Seconds between Deezer calls when DEEZER_DIRECT is on. "
                "Unlike every other floor here this one is PER IP, not per "
                "lane: the direct lanes share this host's single address, so "
                "the value is divided between them. 0.1 is Deezer's "
                "published ceiling exactly; the default 0.125 (8 req/s) "
                "leaves a fifth of it spare for the artwork fetches that "
                "leave by the same address. Applies immediately on save.",
                editable=True, value_type="float",
                min_value=0.0, exclusive_min=True, max_value=60.0,
            ),
            Setting(
                "RATE_FLOOR_DISCOGS", KIND_PLAIN, "1.05",
                "Seconds between the starts of Discogs calls on one lane. "
                "Discogs allows 60 requests/minute per IP -- and per IP is "
                "the whole story: a second token buys nothing. 1.0 would sit "
                "exactly on that ceiling. Applies immediately on save.",
                editable=True, value_type="float",
                min_value=0.0, exclusive_min=True, max_value=60.0,
            ),
            Setting(
                "RATE_FLOOR_MUSICBRAINZ", KIND_PLAIN, "1.05",
                "Seconds between the starts of calls to musicbrainz.org on "
                "one lane. The published limit is 1 request/second per IP, "
                "so 1.0 would sit exactly on it. Ignored when "
                "MUSICBRAINZ_API_BASE points at a mirror -- see "
                "RATE_FLOOR_MUSICBRAINZ_LOCAL. Applies immediately on save.",
                editable=True, value_type="float",
                min_value=0.0, exclusive_min=True, max_value=60.0,
            ),
            Setting(
                "RATE_FLOOR_MUSICBRAINZ_LOCAL", KIND_PLAIN, "0.05",
                "Seconds between calls when MUSICBRAINZ_API_BASE points at "
                "your own mirror, across ALL MB_LOCAL_LANES connections "
                "together. 0.05 (20/s) was measured against a ~47/s "
                "ceiling, but nothing enforces an AGGREGATE limit -- every "
                "beets install on the mirror draws on the same box, and the "
                "remaining headroom is all that absorbs a burst. Applies "
                "immediately on save.",
                editable=True, value_type="float",
                min_value=0.0, exclusive_min=True, max_value=60.0,
            ),
            Setting(
                "RATE_FLOOR_LASTFM", KIND_PLAIN, "0.25",
                "Seconds between Last.fm calls on one lane. Last.fm publishes no "
                "hard per-IP figure; this is a politeness floor, and the "
                "budget is shared with anything else on the same exit IP. "
                "Applies immediately on save.",
                editable=True, value_type="float",
                min_value=0.0, exclusive_min=True, max_value=60.0,
            ),
            Setting(
                "RATE_FLOOR_LISTENBRAINZ", KIND_PLAIN, "0.35",
                "Seconds between ListenBrainz calls on one lane. LB allows "
                "30 requests per ~10 s per IP (3/s), so below 0.334 a busy "
                "lane spends the window faster than it refills. LB also "
                "signals headroom through X-RateLimit-* headers, which back "
                "off on their own above this floor. Applies immediately on save.",
                editable=True, value_type="float",
                min_value=0.0, exclusive_min=True, max_value=60.0,
            ),
        ),
    },
    {
        "title": "HTTP timeouts",
        "vars": (
            Setting(
                "HTTP_CONNECT_TIMEOUT", KIND_PLAIN, "10",
                "Seconds to wait for the TCP/TLS handshake. urllib3 sometimes "
                "mislabels these as read timeouts in its warnings.",
                editable=True, restart_required=True,
                value_type="float", min_value=0.0, exclusive_min=True,
                default="10",
            ),
            Setting(
                "HTTP_READ_TIMEOUT", KIND_PLAIN, "30",
                "Seconds to wait for the response once connected — balances "
                "slow endpoints against failing fast enough to retry.",
                editable=True, restart_required=True,
                value_type="float", min_value=0.0, exclusive_min=True,
                default="30",
            ),
        ),
    },
)

_BY_NAME: dict[str, Setting] = {
    s.name: s for section in SECTIONS for s in section["vars"]
}

EDITABLE_NAMES = tuple(s.name for s in _BY_NAME.values() if s.editable)
RESTART_NAMES = tuple(
    s.name for s in _BY_NAME.values() if s.editable and s.restart_required
)


def get(name: str) -> Setting:
    return _BY_NAME[name]


def db_key(name: str) -> str:
    return _DB_PREFIX + name


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


def _db_value(db, name: str) -> Optional[str]:
    """The stored DB override for an editable key, or None. Non-editable
    (sensitive) keys never consult the DB, so a smuggled row can't take
    effect."""
    if db is None or not _BY_NAME[name].editable:
        return None
    value = db.get_setting(db_key(name))
    if value is None:
        return None
    value = value.strip()
    return value or None


def resolve(db, name: str, file_values: Optional[dict] = None) -> tuple[Optional[str], str]:
    """Explicitly configured value of `name` and where it came from:
    ``("...", "custom")`` for a DB override, ``"env"`` for the process
    environment, ``"file"`` for a local .env file (display-only, supplied
    by the caller), or ``(None, "")`` when nowhere set. Built-in defaults
    are deliberately absent — callers that need the effective value use
    :func:`resolve_effective`."""
    value = _db_value(db, name)
    if value is not None:
        return value, "custom"
    value = os.environ.get(name, "").strip()
    if value:
        return value, "env"
    if file_values:
        value = (file_values.get(name) or "").strip()
        if value:
            return value, "file"
    return None, ""


def resolve_effective(db, name: str) -> Optional[str]:
    """What the running process actually uses: DB override -> environment ->
    built-in default. No .env-file fallback — a file the process never
    loaded doesn't configure it. None when the key has no fixed default
    (MAX_WORKERS) and is unset."""
    value = _db_value(db, name)
    if value is not None:
        return value
    value = os.environ.get(name, "").strip()
    if value:
        return value
    return _BY_NAME[name].default


def resolve_typed(db, name: str):
    """`resolve_effective` coerced to the key's declared type. An invalid
    explicit value (junk in the env — DB rows are validated at write time)
    falls back to the built-in default rather than raising, so a bad .env
    line can't take down query paths that read settings live."""
    setting = _BY_NAME[name]
    raw = resolve_effective(db, name)
    if raw is None:
        return None
    try:
        return _coerce(setting, raw)
    except ValueError:
        if setting.default is None:
            return None
        return _coerce(setting, setting.default)


def resolve_overrides(db) -> dict[str, str]:
    """All stored DB overrides, keyed by ENV_NAME — what the lifespan hands
    build_sources_from_env so the registry build consults UI edits first."""
    overrides: dict[str, str] = {}
    for name in EDITABLE_NAMES:
        value = _db_value(db, name)
        if value is not None:
            overrides[name] = value
    return overrides


def boot_snapshot(db) -> dict[str, Optional[str]]:
    """Resolved values of every restart-required key, captured at lifespan
    startup. The settings page compares current resolutions against this to
    flag edits that are waiting for a restart."""
    return {name: resolve_effective(db, name) for name in RESTART_NAMES}


def values_differ(name: str, a: Optional[str], b: Optional[str]) -> bool:
    """Whether two raw values of `name` differ *semantically* — coerced to
    the declared type first, so '10' vs '10.0' or 'on' vs '1' don't flag a
    phantom pending restart. Uncoercible values compare as raw strings."""
    def _typed(raw: Optional[str]):
        if raw is None:
            return None
        try:
            return _coerce(_BY_NAME[name], raw)
        except ValueError:
            return raw
    return _typed(a) != _typed(b)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _coerce(setting: Setting, raw: str):
    """Convert a raw string to the setting's python type, raising ValueError
    (with a user-facing message) when it doesn't parse or is out of bounds."""
    vt = setting.value_type
    if vt == "int":
        try:
            value = int(raw)
        except ValueError:
            raise ValueError("must be a whole number")
        _check_bounds(setting, value)
        return value
    if vt == "float":
        try:
            value = float(raw)
        except ValueError:
            raise ValueError("must be a number")
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("must be a finite number")
        _check_bounds(setting, value)
        return value
    if vt == "bool":
        low = raw.strip().lower()
        if low in _TRUTHY:
            return True
        if low in _FALSY:
            return False
        raise ValueError("must be on/off (1/0, true/false, yes/no)")
    if vt == "enum":
        low = raw.strip().lower()
        if low not in setting.choices:
            raise ValueError(
                "must be one of: " + ", ".join(setting.choices)
            )
        return low
    if vt == "csv":
        tokens = [t.strip().lower() for t in raw.split(",")]
        tokens = [t for t in tokens if t]
        if not tokens:
            raise ValueError("must list at least one source")
        unknown = [t for t in tokens if t not in setting.choices]
        if unknown:
            raise ValueError(
                f"unknown source(s): {', '.join(unknown)} — "
                "valid: " + ", ".join(setting.choices)
            )
        if len(tokens) != len(set(tokens)):
            raise ValueError("duplicate sources are not allowed")
        return tokens
    if vt == "url":
        parts = urlsplit(raw)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError("must be an http(s) URL")
        return raw
    # plain string
    if not raw.strip():
        raise ValueError("must not be empty")
    return raw.strip()


def _check_bounds(setting: Setting, value) -> None:
    lo, hi = setting.min_value, setting.max_value
    if lo is not None:
        if setting.exclusive_min:
            if value <= lo:
                raise ValueError(f"must be greater than {lo:g}")
        elif value < lo:
            raise ValueError(f"must be at least {lo:g}")
    if hi is not None and value > hi:
        raise ValueError(f"must be at most {hi:g}")


def coerce_or_none(name: str, raw: Optional[str]):
    """Coerce a raw CONFIG value to the key's declared type, or None when it
    is empty, unknown, or fails the key's own rules.

    The lenient sibling of validate(): for boot paths reading env/.env, where
    a bad line must not abort startup — but must also not resolve DIFFERENTLY
    from the same text typed into the settings page. resolve_typed() applies
    exactly these rules on the live path, so a boot path that hand-rolls its
    own parsing will disagree with it, and the value will appear to change the
    moment an operator saves anything.

    None means "unset" and callers are expected to fall back to their own
    built-in, exactly as resolve_typed() does for a key with no fixed default.
    """
    if raw is None:
        return None
    raw = raw.strip()
    if not raw:
        return None
    setting = _BY_NAME.get(name)
    if setting is None:
        return None
    try:
        return _coerce(setting, raw)
    except ValueError:
        return None


def validate(name: str, raw: str) -> str:
    """Validate one editable key's submitted value and return the normalized
    string to store in the DB. Raises ValueError with a message suitable for
    inline display; KeyError/ValueError for unknown or non-editable keys."""
    setting = _BY_NAME.get(name)
    if setting is None or not setting.editable:
        raise ValueError("not an editable setting")
    raw = (raw or "").strip()
    if not raw:
        raise ValueError("must not be empty")
    value = _coerce(setting, raw)
    if setting.value_type == "bool":
        return "1" if value else "0"
    if setting.value_type == "csv":
        return ",".join(value)
    if setting.value_type in ("int", "float", "enum"):
        return str(value)
    return value


# ---------------------------------------------------------------------------
# Display helpers
# ---------------------------------------------------------------------------


# scheme://user:password@ -- the password runs to the last '@' before a '/' or
# whitespace, so a password containing '@' is masked whole, while an '@' later
# in the path or query is never mistaken for the end of the userinfo. The
# username may be empty ('http://:token@proxy') or carry a raw '@'
# ('http://me@corp.com:pw@proxy'); either must still have its password masked.
_URL_CREDENTIAL_RE = re.compile(
    r"(?i)\b([a-z][a-z0-9+.\-]*://[^\s:/]*):[^\s/]*@")


def redact_url(value: str) -> str:
    """Mask the password in every scheme://user:pass@host URL in `value` so a
    proxy credential never reaches the page. `value` may be a bare URL or an
    exception message that embeds one.

    This used to split on the LAST '@' and the '//' before it, so an '@' or
    '//' later in the URL moved the split past the credential and printed the
    password in the clear ('http://u:pw@proxy/a?next=http://b@c'), and a URL
    with no credential but an '@' in its query came back mangled."""
    return _URL_CREDENTIAL_RE.sub(r"\1:••••@", value)
