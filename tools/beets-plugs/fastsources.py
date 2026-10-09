"""fastsources: let beets' metadata sources use the request rate they are allowed.

None of this changes which candidates a source returns or how they are scored,
except the MBID guard, which only removes nonsense (see 4). Measured on the music
server's imports (docs/handoff-2026-10-05-beets-performance-deep-dive.md), lookups
used under 10% of what MusicBrainz and Deezer allow, because beets sends one
request at a time.

1. MusicBrainz's hidden 4/s cap (P1-5). `musicbrainz.ratelimit` is not the only
   limit (beets 2.14.1): the session that applies it subclasses
   `TimeoutAndRetrySession`, whose `__init__` also mounts
   `RateLimitAdapter(rate_limit=0.25)` (beetsplug/_utils/requests.py), a
   hardcoded 0.25s gap slept with the adapter's lock held. The gap is set to 0 on
   the MusicBrainz session only, so `ratelimit` / `ratelimit_interval` is the one
   limit. Against musicbrainz.org beets forces 1/s through that same setting.

2. Parallel candidate fetches (P1-2, `parallel_fetches`). A search returns a few
   ids and beets' `albums_for_ids` fetches them one after another. For
   MusicBrainz, Deezer and Discogs they are fetched at once, results in the same
   order. A lookup then takes "search + slowest fetch", not "search + every
   fetch". Deezer also fetches an album's track list at the same time as the
   album (the track call needs only the id).

3. Deezer over one session (P1-4, P2-1, `deezer_session`). The plugin calls bare
   `requests.get`: a new TCP + TLS connection per call, no retry. It now shares one
   kept-alive session that retries connection errors, timeouts and 5xx. Deezer
   allows 50 requests per 5 seconds per IP and reports going over as HTTP 200 with
   `{"error": {"code": 4}}`, which the plugin drops as a missing candidate; the
   session paces to `deezer_per_5s` (default 40) and waits out a quota error and
   asks again. Never send Deezer through the proxy rotator: its edge refuses the
   VPN exits.

4. MBIDs are not Deezer or Discogs ids (P2-2, `mbid_guard`). When the files carry
   an album MBID, beets asks every source for it. Deezer's id pattern takes an
   MBID's leading digits (`3f1e…` -> album 3) and Discogs' an all-digit first
   block, so they fetch unrelated albums and score them as candidates. A string
   that is a whole MBID is no id for either.

Config (all optional; shown with the defaults):

    plugins: ... musicbrainz deezer discogs fastsources ...
    musicbrainz:
        ratelimit: 40          # what the mirror should take; beets' default is 1
        ratelimit_interval: 1
    fastsources:
        parallel_fetches: 4    # candidates fetched at once per source; 1 = off
        deezer_session: yes
        deezer_per_5s: 40
        mbid_guard: yes
"""
import collections
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from beets.plugins import BeetsPlugin

# Deezer's limit window, and how long to wait on its quota error before asking
# again. Module constants so the tests can shrink them.
DEEZER_WINDOW = 5.0
DEEZER_QUOTA_WAIT = 5.0
DEEZER_QUOTA_RETRIES = 3

_MBID = re.compile(r"^\s*[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\s*$",
                   re.IGNORECASE)
_local = threading.local()


# ------------------------------------------------------------------ 1. MusicBrainz


def _clear_adapter_gap(session):
    """Set every RateLimitAdapter mounted on `session` to no minimum gap.
    Returns how many it changed."""
    from beetsplug._utils.requests import RateLimitAdapter

    changed = 0
    for adapter in session.adapters.values():
        if isinstance(adapter, RateLimitAdapter) and adapter.rate_limit:
            adapter.rate_limit = 0
            changed += 1
    return changed


def unthrottle_musicbrainz():
    """Make `musicbrainz.ratelimit` the only limit on MusicBrainz requests.

    The session is a process-wide singleton made on first use, so this wraps
    the factory and also fixes one made before this ran."""
    from beetsplug._utils import musicbrainz as mb
    from beetsplug._utils.requests import SingletonMeta

    orig = mb.MusicBrainzAPI.create_session
    if not getattr(orig, "_fastsources", False):
        def create_session(self):
            session = orig(self)
            _clear_adapter_gap(session)
            return session

        create_session._fastsources = True
        mb.MusicBrainzAPI.create_session = create_session

    for instance in list(SingletonMeta._instances.values()):
        if isinstance(instance, mb.LimiterTimeoutSession):
            _clear_adapter_gap(instance)


# --------------------------------------------------------- 2. parallel candidates


def _source_classes():
    """The MusicBrainz, Deezer and Discogs plugin classes that import here."""
    classes = []
    for module, name in (("beetsplug.musicbrainz", "MusicBrainzPlugin"),
                         ("beetsplug.deezer", "DeezerPlugin"),
                         ("beetsplug.discogs", "DiscogsPlugin")):
        try:
            classes.append(getattr(__import__(module, fromlist=[name]), name))
        except (ImportError, AttributeError):
            pass  # not installed (discogs_client missing) or renamed
    return classes


def parallel_albums_for_ids(width):
    """An albums_for_ids that fetches up to `width` ids at once, in order."""
    def albums_for_ids(self, ids):
        ids = list(ids)
        if width <= 1 or len(ids) <= 1:
            return [self.album_for_id(id_) for id_ in ids]
        # A pool per call, as beets' own source fan-out does: nothing outlives
        # the lookup, and a slow call holds nobody else's thread.
        with ThreadPoolExecutor(max_workers=min(width, len(ids))) as pool:
            return list(pool.map(self.album_for_id, ids))

    albums_for_ids._fastsources = True
    return albums_for_ids


def parallelize_candidates(width):
    patched = []
    for cls in _source_classes():
        # Only the base class's sequential version: a source with its own
        # batched lookup keeps it.
        current = getattr(cls, "albums_for_ids")
        if "albums_for_ids" in cls.__dict__ and not getattr(current, "_fastsources", False):
            continue
        cls.albums_for_ids = parallel_albums_for_ids(width)
        patched.append(cls.__name__)
    return patched


# ---------------------------------------------------------------------- 3. Deezer


class RollingLimit:
    """At most `limit` request starts in any `window` seconds, shared by threads.

    Not discogspacer's Pacer, on purpose: each plugin file is deployed and
    enabled on its own (`plugins:`), so importing one from the other would tie
    their deploys together. And the two limits differ: Discogs counts a request
    when its response returns and reports its own count (Pacer settles and
    observes); Deezer's 50 per 5s needs neither."""

    def __init__(self, limit, window, clock=time.monotonic):
        self.limit = max(1, limit)
        self.window = window
        self._clock = clock
        self._lock = threading.Lock()
        self._starts = collections.deque()

    def acquire(self):
        while True:
            with self._lock:
                now = self._clock()
                while self._starts and self._starts[0] <= now - self.window:
                    self._starts.popleft()
                if len(self._starts) < self.limit:
                    self._starts.append(now)
                    return
                wait = self._starts[0] + self.window - now
            # Outside the lock, through time.sleep so beettiming records it.
            time.sleep(wait)


def _quota_error(response):
    """Deezer's "over quota": HTTP 200 and an error body with code 4."""
    if response.status_code != 200 or "json" not in response.headers.get("Content-Type", "json"):
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    error = body.get("error") if isinstance(body, dict) else None
    return isinstance(error, dict) and str(error.get("code")) == "4"


class DeezerRequests:
    """Stands in for the `requests` module inside beetsplug.deezer: `get` goes
    through one kept-alive, retrying, paced session; everything else (the
    exceptions the plugin catches) is the real module's."""

    def __init__(self, per_window, pool_size=16):
        import requests
        from requests.adapters import HTTPAdapter
        from urllib3.util.retry import Retry

        self._requests = requests
        self.session = requests.Session()
        retry = Retry(total=3, connect=3, read=2, status=2, backoff_factor=0.3,
                      status_forcelist=(500, 502, 503, 504),
                      allowed_methods=frozenset({"GET"}), raise_on_status=False)
        adapter = HTTPAdapter(pool_connections=4, pool_maxsize=pool_size, max_retries=retry)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self.limit = RollingLimit(per_window, DEEZER_WINDOW)

    def get(self, url, **kwargs):
        for attempt in range(DEEZER_QUOTA_RETRIES + 1):
            self.limit.acquire()
            response = self.session.get(url, **kwargs)
            if attempt == DEEZER_QUOTA_RETRIES or not _quota_error(response):
                return response
            time.sleep(DEEZER_QUOTA_WAIT)
        return response

    def __getattr__(self, name):
        return getattr(self._requests, name)


def deezer_over_one_session(per_window):
    from beetsplug import deezer

    if isinstance(deezer.requests, DeezerRequests):
        return deezer.requests
    deezer.requests = DeezerRequests(per_window)
    return deezer.requests


_prefetch_pool = None
_prefetch_lock = threading.Lock()


def _prefetcher():
    # Leaf work only (one GET each), so a shared pool can't deadlock on itself.
    global _prefetch_pool
    with _prefetch_lock:
        if _prefetch_pool is None:
            _prefetch_pool = ThreadPoolExecutor(max_workers=16,
                                                thread_name_prefix="fastsources-deezer")
        return _prefetch_pool


def prefetch_deezer_tracks():
    """Fetch a Deezer album's track list while its album record is fetched.

    DeezerPlugin.album_for_id GETs album/<id>, then album/<id>/tracks; the second
    needs only the id. The track GET is started first, and fetch_data hands its
    result over when the plugin asks for that URL on the same thread.

    Trade-off, kept deliberately: when the album turns out not to exist, the
    track GET was one request too many (of 40 per 5s; Deezer answers it with a
    200 error body, logged at debug). The ids come from Deezer's own search,
    and since the MBID guard no MBID fragments, so that is rare; the round trip
    it saves is on every album."""
    from beetsplug.deezer import DeezerPlugin

    album_for_id = DeezerPlugin.album_for_id
    fetch_data = DeezerPlugin.fetch_data
    if getattr(album_for_id, "_fastsources", False):
        return

    def prefetching_album_for_id(self, album_id):
        deezer_id = self._extract_id(album_id)
        if not deezer_id:
            return album_for_id(self, album_id)
        url = f"{self.album_url}{deezer_id}/tracks"
        future = _prefetcher().submit(fetch_data, self, url)
        previous = getattr(_local, "prefetched", None)
        _local.prefetched = {url: future}
        try:
            return album_for_id(self, album_id)
        finally:
            _local.prefetched = previous

    def prefetched_fetch_data(self, url):
        waiting = getattr(_local, "prefetched", None)
        if waiting and url in waiting:
            return waiting.pop(url).result()
        return fetch_data(self, url)

    prefetching_album_for_id._fastsources = True
    DeezerPlugin.album_for_id = prefetching_album_for_id
    DeezerPlugin.fetch_data = prefetched_fetch_data


# ------------------------------------------------------------------ 4. MBID guard


def guard_mbids():
    """A whole MBID is not a Deezer or Discogs id."""
    patched = []
    for cls in _source_classes():
        if cls.__name__ not in ("DeezerPlugin", "DiscogsPlugin"):
            continue
        orig = cls._extract_id
        if getattr(orig, "_fastsources", False):
            continue

        def _extract_id(self, url, _orig=orig):
            if url is not None and _MBID.match(str(url)):
                return None
            return _orig(self, url)

        _extract_id._fastsources = True
        cls._extract_id = _extract_id
        patched.append(cls.__name__)
    return patched


# ---------------------------------------------------------------------- plugin


class FastSources(BeetsPlugin):
    def __init__(self):
        super().__init__()
        self.config.add({
            "parallel_fetches": 4,
            "deezer_session": True,
            "deezer_per_5s": 40,
            "mbid_guard": True,
        })
        # Class-level patches, made at load: before the pluginload event, so
        # beettiming (which wraps the source instances then) times the new code.
        steps = [("MusicBrainz left at beets' own pacing", unthrottle_musicbrainz)]
        width = self.config["parallel_fetches"].get(int)
        if width > 1:
            steps.append(("candidates fetched one at a time",
                          lambda: parallelize_candidates(width)))
        if self.config["deezer_session"].get(bool):
            per_window = self.config["deezer_per_5s"].get(int)
            steps.append(("Deezer left on bare requests",
                          lambda: deezer_over_one_session(per_window)))
            if width > 1:
                steps.append(("Deezer track lists fetched after their album",
                              prefetch_deezer_tracks))
        if self.config["mbid_guard"].get(bool):
            steps.append(("MBIDs still read as Deezer/Discogs ids", guard_mbids))
        for what, step in steps:
            try:
                step()
            except (ImportError, AttributeError) as exc:
                # A beets without these internals (older or newer than 2.14):
                # that source keeps beets' own behaviour.
                self._log.warning("{}: {}", what, exc)
