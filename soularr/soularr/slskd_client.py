"""
Thread-aware slskd client proxy, slskd version detection, the availability probe
every driver gates on, and the per-album record of searches slskd cut short.
"""
import re
import threading
import time
import logging

import slskd_api

import soularr

logger = logging.getLogger("soularr")


class _SlskdClientProxy:
    """
    Thread-aware proxy around slskd_api.SlskdClient.

    slskd_api builds one SlskdClient on a single requests.Session and shares it
    across every sub-API. requests.Session is not thread-safe, so when the search
    and match phases run in parallel (search_workers > 1) we must not let multiple
    worker threads hammer one shared Session. This proxy lazily creates a separate
    SlskdClient — and therefore a separate Session/connection pool — per thread,
    forwarding all attribute access (slskd.searches, slskd.users, ...) to the
    calling thread's own client. Construction is cheap (no network call when an
    API key is used), so the per-thread cost is just an extra Session.
    """

    def __init__(self):
        self._local = threading.local()
        self._kwargs = None

    def configure(self, **kwargs):
        """Store the connection settings and drop any previously built clients."""
        self._kwargs = kwargs
        self._local = threading.local()

    def _client(self):
        client = getattr(self._local, "client", None)
        if client is None:
            if self._kwargs is None:
                raise RuntimeError("slskd client used before initialize_api_clients()")
            client = slskd_api.SlskdClient(**self._kwargs)
            self._local.client = client
        return client

    def __getattr__(self, name):
        # Only reached for names not set on the proxy itself (e.g. "searches"),
        # so this forwards real API access to the per-thread client without
        # shadowing configure()/_client()/_local/_kwargs.
        return getattr(self._client(), name)


# Cached answer to "is slskd answering?", shared by every caller. slskd_available()
# is consulted once per failed album and once per poll cycle, so an uncached probe
# would become an HTTP call per album; the cache collapses a burst into one. Guarded
# by its own lock because the search workers call it concurrently.
_health_lock = threading.Lock()
_health_checked_at = None
_health_available = False


def _probe_slskd():
    """
    One cheap call that proves the slskd API is answering. Raises whatever the
    client raises; the caller decides what a failure means.

    application.state() is the canonical probe. AttributeError means an older
    slskd_api without it — not an outage — so fall back to a searches listing,
    exactly as wait_for_slskd_healthy does.
    """
    try:
        soularr.slskd.application.state()
    except AttributeError:
        soularr.slskd.searches.get_all()


def record_slskd_health(available):
    """
    Publish the result of a probe someone else already made (wait_for_slskd_healthy)
    so slskd_available() doesn't immediately contradict it with a stale cached value.
    """
    global _health_checked_at, _health_available
    with _health_lock:
        _health_checked_at = time.monotonic()
        _health_available = bool(available)


def invalidate_slskd_health():
    """Drop the cached answer so the next slskd_available() probes for real."""
    global _health_checked_at, _health_available
    with _health_lock:
        _health_checked_at = None
        _health_available = False


def slskd_available():
    """
    True when slskd answered a cheap API call within the last
    slskd_health_interval seconds.

    This is the gate that keeps an slskd outage from being mistaken for a run of
    empty search results. Without it a stopped slskd made every album "fail its
    search", and with the shipped defaults (remove_wanted_on_failure on, the
    search denylist off) each of those failures removed the album from Seekr's
    wanted list on the first attempt — one outage emptied the queue. Callers use
    it two ways: the drivers refuse to admit new albums while it is False, and
    the failure accounting refuses to accrue strikes or delete anything.

    Deliberately conservative: ANY error from the probe reads as unavailable.
    There is no failure mode of the probe that makes dropping an album safer, and
    the cost of a false "unavailable" is only that some albums stay wanted a while
    longer.

    The answer is cached for slskd_health_interval seconds (0 = probe every call).
    A negative answer is cached the same as a positive one, so a long outage costs
    one probe per interval rather than one per album.
    """
    global _health_checked_at, _health_available
    interval = soularr.slskd_health_interval or 0
    with _health_lock:
        if (_health_checked_at is not None
                and (time.monotonic() - _health_checked_at) < interval):
            return _health_available
        try:
            _probe_slskd()
            available = True
        except Exception as ex:
            if _health_available or _health_checked_at is None:
                # Log the transition into an outage, not every re-probe during one.
                logger.warning(f"slskd is not answering ({ex}); treating it as unavailable.")
            available = False
        _health_checked_at = time.monotonic()
        _health_available = available
        return available


class SearchDisrupted(Exception):
    """
    Raised when a search's slskd interaction was cut short, so its result says
    nothing about the album.

    The availability gate above cannot cover an slskd RESTART. A search created
    moments before slskd went away dies with it; by the time the poll window
    expires slskd is answering again, so `slskd_available()` says True and the
    empty harvest reads as a genuine "no results" — and the album is dropped for
    a miss that never happened. The knowledge has to travel with the search
    itself, which is what this exception is for.
    """


# Albums whose most recent search was disrupted. The exception is raised deep in
# _run_search, which knows the query but not the album; search_for_album catches it
# and records the id here, so the failure accounting can refuse the album at the
# same choke point that already handles outages. An entry lives only until that
# album's next search produces real evidence (see search_for_album), so a restart
# cannot make an album permanently undroppable.
_disrupted_lock = threading.Lock()
_disrupted_searches = set()


def note_search_disrupted(album_id):
    """Record that this album's last search was cut short by slskd."""
    with _disrupted_lock:
        _disrupted_searches.add(album_id)


def clear_search_disruption(album_id):
    """
    Retire the marker: this album's search produced a real answer (results, or a
    confirmed-empty result set), so its next failure is evidence again.
    """
    with _disrupted_lock:
        _disrupted_searches.discard(album_id)


def search_was_disrupted(album_id):
    """True while this album's last search is known to have been cut short."""
    with _disrupted_lock:
        return album_id in _disrupted_searches


def clear_all_search_disruptions():
    """Drop every marker. Called at the start of a run, with the failure list."""
    with _disrupted_lock:
        _disrupted_searches.clear()


def parse_slskd_version(version):
    """
    Parse a slskd version string into a (major, minor, patch) tuple, or None when
    there is nothing numeric in it to parse.

    None is the distinction slskd_version_check cannot express. That function
    answers a yes/no comparison, so "older than the target" and "I could not read
    this at all" both come back False — and the caller needs them apart, because
    they mean different things to an operator: one is "your slskd is old", the
    other is "I guessed at your slskd's version, and if I guessed wrong every
    directory listing for the rest of this run parses with the wrong shape and
    matching silently finds nothing".

    Deliberately lenient about everything else: a component's trailing junk is
    stripped ("0.22.2-rc1", "0.22.2+build"), missing components pad with zero
    ("0.22" -> (0, 22, 0)), and a component with no leading digits counts as zero.
    Only a version with no numeric component ANYWHERE is unparseable.
    """
    if not isinstance(version, str):
        return None
    parts = []
    numeric_components = 0
    for component in version.split(".")[:3]:
        # Strip anything non-numeric (handles "0.22.2-rc1", "0.22.2+build", etc.)
        digits = re.match(r"\d+", component)
        if digits:
            numeric_components += 1
            parts.append(int(digits.group()))
        else:
            parts.append(0)
    if not numeric_components:
        return None
    # Pad to 3 components in case of short versions like "0.22"
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def slskd_version_check(version, target="0.22.2"):
    """True when `version` is strictly newer than `target`. Unparseable = False."""
    parsed = parse_slskd_version(version)
    parsed_target = parse_slskd_version(target)
    if parsed is None or parsed_target is None:
        return False
    return parsed > parsed_target


def is_slskd_version_supported():
    """
    Returns whether the connected slskd is newer than 0.22.2, memoizing the
    result so the version endpoint is only queried once per run. The directory
    API response shape changed after 0.22.2, so callers use this to decide
    whether to index into the result.
    """
    if soularr.slskd_version_supported is None:
        # Deliberately not wrapped: a failure here must NOT be memoized. Answering
        # False because the endpoint was unreachable would make every directory
        # response for the rest of the process parse with the wrong shape, and
        # matching would silently find nothing for the whole run. The caller
        # (_fetch_directory) retries this inside its folder_fetch_retries loop.
        version = soularr.slskd.application.version()
        soularr.slskd_version_supported = soularr.slskd_version_check(version)
        if not soularr.slskd_version_supported:
            # "not supported" covers two very different states: a healthy but old
            # slskd, and a version string we could not parse at all. Only the
            # latter is an error, so don't report a working install as broken.
            if soularr.parse_slskd_version(version) is not None:
                logger.info(
                    f"Connected slskd reports version {version}, which is <= 0.22.2. "
                    f"Using the pre-0.22.2 directory response shape. Updating your "
                    f"slskd is recommended."
                )
            else:
                logger.warning(
                    f"Could not parse the slskd version number: {version!r}. Assuming "
                    f"the pre-0.22.2 directory response shape; if this slskd is in "
                    f"fact newer, directory listings will not match. This would most "
                    f"likely be fixed by updating your slskd."
                )
    return soularr.slskd_version_supported
