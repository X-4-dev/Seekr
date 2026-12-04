# MusicBrainz routing forwarder

> Part of the private MusicBrainz server. For the system as a whole — the mirror, client
> configuration, capacity and troubleshooting — see
> [`docs/musicbrainz/README.md`](../docs/musicbrainz/README.md). This file covers the
> forwarder itself.

A small HTTP service that fronts the private MusicBrainz mirror. Clients — beets
installs and Seekr's own sync — point their MusicBrainz client here instead of at
`musicbrainz.org`. Per request it decides whether the local database can answer, and for
the ones it cannot, spends a shared rate-limited proxy budget on everyone's behalf.

Design: `../docs/musicbrainz/forwarder-design.md`.
Deployment context: `../docs/musicbrainz/deployment-plan.md`.

## The three request shapes

Postgres serves two of MusicBrainz's three request shapes. Searches need Solr, and
the mirror's Solr holds **only** the indexes its clients use (release, release-group,
artist — loaded and refreshed by
[`tools/mb-search-refresh/`](../tools/mb-search-refresh/README.md)).

| Shape | Example | Routed to |
|---|---|---|
| **Lookup** | `/ws/2/release/<mbid>?inc=…` | mirror |
| **Browse** | `/ws/2/release-group?artist=<mbid>` | mirror |
| **Search**, `MBF_LOCAL_SEARCH` entity | `/ws/2/release?query=…` | mirror → (error, or zero results unless `MBF_LOCAL_SEARCH_EMPTY_UPSTREAM=0`) cache → upstream |
| **Search**, any other entity | `/ws/2/recording?query=…` | cache → upstream |
| Unrecognised | anything else under `/ws/2/` | mirror, and counted |

**By default local search falls back on zero results, not just errors.** The loaded
indexes are a few days old, so "nothing found" may mean "added since". In practice it
almost never did: of ~9,220 local-empty searches sent upstream from 09-29 to 10-03, 7
found anything, and each fallback cost 0.25–3 s and a share of the 3 req/s upstream budget.
**The mirror box runs with `MBF_LOCAL_SEARCH_EMPTY_UPSTREAM=0`** (since 2026-10-03): an
empty local answer is served as-is (`route=local_empty`), and only an error goes upstream.
The log route says why a
search left the mirror — `upstream_after_local_empty`, `cache_after_local_error`, … —
and `mbf_local_search{outcome="hit|empty|error"}` counts them. Local answers are never
written to the search cache: they are free, and the next index refresh replaces them.

**A browse request has a query string.** So the natural-looking rule — *"has a `?`, must
be a search"* — sends every browse to musicbrainz.org, produces **no error**, and returns
correct data slowly, forever. Browse is the bulk of Seekr's discography sync, so that bug
would forfeit most of the benefit while every dashboard stayed green.

Dispatch is therefore on the presence of a **`query` parameter**, never on the presence of
a query string. `forwarder/router.py` is that logic and `tests/test_forwarder_router.py`
is its guard.

## Configuration

Every value is an environment variable with a default; nothing is compiled in.

| Variable | Default | Notes |
|---|---|---|
| `MBF_LISTEN_HOST` | `0.0.0.0` | inside the container; the tailnet binding is the compose port publish |
| `MBF_LISTEN_PORT` | `5001` | |
| `MBF_MIRROR_URL` | `http://127.0.0.1:5000` | |
| `MBF_UPSTREAM_URL` | `https://musicbrainz.org` | |
| `MBF_PROXY_URL` | *(none)* | empty means no proxy, not a proxy of `""` |
| `MBF_LANE_COUNT` | `4` | one persistent connection each; the rotator gives each a different exit IP |
| `MBF_GLOBAL_RATE` | `3.0` | aggregate upstream searches/sec across **all** clients |
| `MBF_QUEUE_MAX_WAIT` | `2.0` | beyond this a search takes the direct escape rather than queueing |
| `MBF_CACHE_PATH` | `/data/search_cache.db` | |
| `MBF_CACHE_TTL_POSITIVE` | `604800` (7 d) | |
| `MBF_CACHE_TTL_NEGATIVE` | `86400` (24 h) | empty results are retried sooner |
| `MBF_USER_AGENT` | `seekr-mb-forwarder/1.0` | MusicBrainz asks for a real contact: set it in `forwarder/.env` on the server, never in the repo |
| `MBF_CONNECT_TIMEOUT` | `2.0` | upstream connect timeout |
| `MBF_READ_TIMEOUT` | `3.0` | upstream read timeout — the gap *between* bytes, not the whole body. Stalls are random per request, so 3 attempts × 3s beat 5s + a truncated retry |
| `MBF_REQUEST_TIMEOUT` | `9.0` | whole-request deadline for **searches**: the client gets a **504** by then, whatever is still running |
| `MBF_CLIENT_SOCKET_TIMEOUT` | `30.0` | idle limit on the client's own socket |
| `MBF_SHED_RETRIES` | `2` | paced retries of a 503 that musicbrainz.org marks as load shedding |
| `MBF_PATIENT_CLIENTS` | `whatlastgenre` | User-Agent prefixes of clients that wait indefinitely |
| `MBF_PATIENT_TIMEOUT` | `25.0` | their search deadline, in place of `MBF_REQUEST_TIMEOUT` |
| `MBF_PATIENT_READ_TIMEOUT` | `10.0` | their read timeout, in place of `MBF_READ_TIMEOUT` |
| `MBF_LOOKUP_CACHE_MB` | `64` | in-memory cache of mirror lookups/browses (~1,200 full releases); `0` disables |
| `MBF_LOOKUP_CACHE_TTL` | `3600` | seconds a cached lookup is served; the mirror only replicates daily |
| `MBF_LOCAL_SEARCH` | *(none)* | comma list of search entities the mirror's Solr answers; empty = every search upstream |
| `MBF_LOCAL_SEARCH_EMPTY_UPSTREAM` | `1` | `0` serves zero local results as final (`route=local_empty`); errors still go upstream |
| `MBF_LOCAL_SEARCH_TIMEOUT` | `3.0` | read timeout for a local search, never retried, so the upstream fallback still fits the deadline |
| `MBF_RETRY_TOTAL` | `2` | upstream retry budget, all types combined |
| `MBF_RETRY_STATUS` | `1` | retries on 5xx specifically — capped below total on purpose |
| `MBF_RETRY_BACKOFF` | `0.5` | backoff factor; single sleeps are clamped at 8 s |

### The client's patience is the budget

**beets abandons any request after 10 seconds** (`beetsplug/_utils/requests.py:99` sets
`timeout=10`) and then retries up to six times. Everything this service does after that
point is work nobody is waiting for: the client has already re-asked, so a slow success
spends upstream budget twice and turns one search into as many as seven.

Every timeout here is therefore sized against **10 s**, not against what the proxy can
manage. A single attempt is `queue 2 + connect 2 + read 3 = 7 s`, inside the budget. The
retry path may exceed it deliberately — by then upstream is unhealthy, and letting beets
retry is correct, because the client is where the timeout budget lives.

This was wrong in the first cut: queue 30 s and read 45 s, a **75 s** worst case against a
10 s client. The 45 s came from measuring the proxy (a 13.9 s response from a distant VPN
exit is healthy *for the proxy*) and forgetting to ask whether anyone would still be
listening. A slow exit is now a fast failure rather than wasted work.

`tests/test_forwarder_upstream.py::ClientTimeoutBudgetTest` pins this, so the numbers
cannot drift back without turning red.

### Every request is answered

Per-operation timeouts were not enough on their own. beets waits on the socket for as
long as the forwarder holds it open, and three waits here had **no bound at all**: lane
checkout (`queue.get()` once every lane was held by a stalled request), the direct escape
(one pooled connection, `pool_block=True`, and no pool timeout from requests), and a body
trickling in faster than `MBF_READ_TIMEOUT` but never finishing. Any one of them hung
beets, and the import behind it, indefinitely.

Each of those is now bounded. A lane or escape slot that does not come free within
`MBF_QUEUE_MAX_WAIT` returns **503**, and a body still arriving at the deadline returns
**504**. Over the top of that, the app answers every **search** within
`MBF_REQUEST_TIMEOUT` with a **504**, whatever the work behind it is doing. beets retries
both 503 and 504. An abandoned search that later succeeds is still cached, so the retry is
served locally.

**The deadline is per client.** beets gives up at 10s, so 9s is right for it and is the
default for any client not listed. WhatLastGenre sets **no** timeout and turns a 503/504
into a lost lookup, so it gets `MBF_PATIENT_TIMEOUT` (25s) and a 10s read timeout.
musicbrainz.org under load takes 4–8s to first byte on a large share of requests, and a
9s cut-off was throwing away 11% of WhatLastGenre's searches. Add a client to
`MBF_PATIENT_CLIENTS` only after checking that it really waits longer. Its budget stays
bounded, because a client that never gives up is the one a stall would hang forever.

Lookups and browses are cached in memory (`route="lookup_cache"`). Under a heavy beets run,
16% of lookups repeated a release already fetched: most within about 22s, while beets
re-fetches an album's candidates, and the rest about 50 minutes later. Only 200s are
stored. The cache is bounded by bytes, and a single body larger than a quarter of the
capacity is never stored. Unknown request shapes are not cached.

Lookups and browses are **not** held to that deadline. They go to the mirror, a local hop
already bounded by its own timeouts (5 s connect, 30 s read). Seekr's sync also pages
discographies through here, and a big artist's page can legitimately take longer than
beets' 10 s.

Watch `mbf_request_timeout`, `mbf_lane_wait_exceeded`, `mbf_direct_wait_exceeded` and
`mbf_upstream_deadline`. Each should sit near zero. `tests/test_forwarder_deadline.py`
pins every bound, and each was checked by removing it and confirming a test fails.

### Why the retry budget is bounded

Seekr's sync uses `default_retry()` — `total=8`, `backoff_factor=0.5` — which permits
about **128 s** of cumulative backoff. That is correct for a background job with nothing
waiting on it, and wrong here. Measured against a real upstream 503, one request was held
**130.4 s** before returning 503 anyway; beets would have timed out and retried long
before that, multiplying the load rather than waiting it out.

The forwarder uses `bounded_retry()` instead, capping the 5xx budget (`status`) *below*
the overall budget (`total`). The asymmetry is deliberate: a dropped connection is cheap
to retry and worth several attempts, whereas a server answering 503 quickly will keep
answering 503 and each attempt costs the caller a full backoff. Worst case is now
**≤16 s**.

## Deploying

On the mirror box the deployed copy is **plain files in `/opt/mb-forwarder`, not a git
checkout** (only `forwarder/` and `sources/{__init__,_lanes}.py`). Copy changed files
there, strip CRLF, and keep the server's own `DEFAULT_USER_AGENT` line in
`forwarder/config.py`. Then, from that directory:

```bash
docker compose -f forwarder/docker-compose.yml up -d --build
curl -s http://100.64.10.3:5001/health
```

**Publish on the tailnet address, never `0.0.0.0`.** Docker's DNAT is evaluated *before*
ufw's INPUT chain, so a container published on all interfaces is reachable from the
internet even though ufw defaults to deny. The bind address is the control here; ufw is
not.

**Two gates stand between a client and this service** — a Tailscale ACL and a ufw rule —
and both fail as a silent timeout. When a client cannot reach the forwarder, establish
which gate is shut before suspecting the service.

## Reading `/metrics`

Prometheus text format, on `/metrics` (outside `/ws/2/`, so it can never collide with a
proxied request).

The three worth watching:

- **`mbf_inflight_high_water`** — if this stays at **1**, the lane fan-out is doing
  nothing and the whole benefit is coming from the rate setting against a single IP.
- **`mbf_requests{route="mirror_fallback"}`** — the mirror was unreachable and the request
  went upstream instead. Non-zero in steady state means the mirror is down and imports are
  running at public-endpoint speed. This is deliberately distinct from `route="mirror"`;
  conflating them would let a deployment run for months on the fallback path with every
  log line claiming the mirror served it.
- **`mbf_rate_limit_hits`** — 429s, the only signal that the upstream rate is too high,
  because beets retries 429s six times silently and "no errors in the log" proves nothing.
  urllib3 never retries a 429 here (`CappedRetry`, since 2026-10-03): before that it
  slept a 429's Retry-After uncapped with the lane held, and this counter never saw it.
  Any Retry-After urllib3 does honour (413, 503) is capped at `backoff_max`, 8 s.

`mbf_upstream_busy` counts musicbrainz.org's 503 "server busy". It is **their load
shedding, not our rate**: the response carries `x-ratelimit-zone: search` or `global`
and `retry-after: 0`, and paced single probes get it too. It is **not rare**: 12–25% of
searches on 2026-09-18. `mbf_upstream_shed{zone=…}` splits it by zone. It must never be
treated as a rate-limit signal.

`mbf_upstream_retry{status=…}` counts the attempts urllib3 retried inside a fetch, which a
final 200 would otherwise hide. A status is a number, or an error name such as
`ReadTimeoutError`.

## Reading the log

Every upstream fetch logs one line that attributes its time:

```
upstream route=lane status=200 attempts=2 retried=ReadTimeoutError zone=- wait_ms=0 fetch_ms=6940 bytes=6154 error=-
```

`wait_ms` is our own queueing and pacing. `fetch_ms` is the proxy plus musicbrainz.org,
retries included. Requests of `unknown` shape also log their query string (`qs=`), since
nothing else identifies them.

A fetch still in flight 30s after it started logs `stuck fetch` with its thread's full
stack, once, and counts `mbf_stuck_fetch`. It should never fire. On 2026-09-18 a
lane-shaped request through the proxy blocked for 15+ minutes despite `timeout=(3, 15)`
and could not be reproduced on demand, so if it ever happens here, that stack is the
diagnosis. Every upstream socket also runs TCP keepalive (30s idle, 10s × 3 probes) and
`TCP_USER_TIMEOUT` (30s), so the kernel tears down a silently dead path and unblocks the
call. `ss -tno` inside the container shows `timer:(keepalive,…)` on the lane connections.

Logs rotate at 50 MB × 5 (`logging:` in the compose file). The daemon default had no
rotation. The search cache prunes expired rows at startup and hourly.

## Tests

```bash
./.venv/Scripts/python -m unittest discover -s tests -p 'test_forwarder_*'
```

`tests/test_forwarder_golden.py` is opt-in and touches the real network:

```bash
MBF_GOLDEN_URL=http://100.64.10.3:5001 \
  ./.venv/Scripts/python -m unittest tests.test_forwarder_golden -v
```
