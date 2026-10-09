"""fastsources: let beets' metadata sources use the request rate they are allowed.

MusicBrainz. `musicbrainz.ratelimit` is not the only limit on beets' MusicBrainz
requests (beets 2.14.1). The session (`LimiterTimeoutSession`) applies that
setting, but it subclasses `TimeoutAndRetrySession`, whose `__init__` also mounts
`RateLimitAdapter(rate_limit=0.25)` on http:// and https://
(beetsplug/_utils/requests.py): a hardcoded 0.25s minimum gap between request
starts, slept with the adapter's lock held. The two limits are in series, so
MusicBrainz never goes faster than 4 requests a second, whatever `ratelimit`
says. Against a private mirror that takes ~50 a second, that caps concurrent
lookups at ~3,300 albums an hour (~4.3 requests per album).

This plugin sets that adapter's gap to 0 on the MusicBrainz session only, so
`musicbrainz.ratelimit` / `ratelimit_interval` is the one limit. It changes no
other session (lyrics, fetchart...), and no request or result. Against
musicbrainz.org beets forces 1 request a second through the same setting, so
the public server stays paced.

Set the rate you want the mirror to take, leaving room for its other clients:

    plugins: ... musicbrainz fastsources ...
    musicbrainz:
        host: <mirror>
        ratelimit: 40
        ratelimit_interval: 1

The other source speed-ups (parallel candidate fetches, Deezer keep-alive and
pacing, MBIDs read as Deezer ids) belong here as well; see
docs/handoff-2026-10-05-beets-performance-deep-dive.md (P1-2, P1-4, P2-1, P2-2).
"""
from beets.plugins import BeetsPlugin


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


class FastSources(BeetsPlugin):
    def __init__(self):
        super().__init__()
        try:
            unthrottle_musicbrainz()
        except (ImportError, AttributeError) as exc:
            # A beets without these internals (older or newer than 2.14): its
            # MusicBrainz requests keep whatever limits it has.
            self._log.warning("MusicBrainz left at beets' own pacing: {}", exc)
