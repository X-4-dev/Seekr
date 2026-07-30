"""
Thread-aware slskd client proxy and slskd version detection.
"""
import re
import threading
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


def slskd_version_check(version, target="0.22.2"):
    def parse(v):
        parts = []
        for component in v.split(".")[:3]:
            # Strip anything non-numeric (handles "0.22.2-rc1", "0.22.2+build", etc.)
            digits = re.match(r"\d+", component)
            parts.append(int(digits.group()) if digits else 0)
        # Pad to 3 components in case of short versions like "0.22"
        while len(parts) < 3:
            parts.append(0)
        return tuple(parts)
    try:
        return parse(version) > parse(target)
    except Exception:
        return False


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
            if soularr.slskd_version_check(version, target="0.0.0"):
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
