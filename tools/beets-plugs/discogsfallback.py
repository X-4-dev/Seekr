"""discogsfallback: ask Discogs only when the other sources found no strong match.

beets asks every metadata source about every album, at the same time, and each
album waits for the slowest. Discogs is the slowest and the scarcest: 60 requests
a minute per IP, ~3.5 per album (a search, then a release and a master fetch per
result), which caps an import at ~1,000 albums an hour from one IP. Yet on the
music server's 2026-10-01 imports (1,886 lookups), 1,818 (96%) ended with a
strong match whose best candidate came from MusicBrainz or Deezer: Discogs' answer
did not change those.

With this plugin each album is looked up in two passes:

1. every source as usual, except that Discogs' text search returns nothing;
2. only when pass 1's recommendation is below `skip_at` (default `strong`),
   Discogs' search runs and its candidates join pass 1's, scored, sorted and
   recommended exactly as beets does it.

Behaviour change, deliberately small: an album with a strong MusicBrainz or Deezer
match no longer gets a Discogs candidate, so Discogs can't win it with a closer
one (on 10-01, at most 50 of 1,886 albums had a strong Discogs best match, and
some of those would still have had a strong match without it). Every album
without a strong match is asked exactly as before. Lookup by ID (an MBID or a
Discogs id in the files, or one typed at the prompt) is untouched, Discogs
included. Single tracks (`-s`, as-tracks) are untouched.

Latency: an album that needs Discogs waits for pass 1 and then for Discogs, one
after the other. Albums that don't (most) no longer wait for Discogs at all.

Config (optional):

    discogsfallback:
        skip_at: strong   # strong | medium: the pass-1 recommendation that is enough

The import log (`-v`) ends with how many albums Discogs was asked about.
"""
import threading
from contextlib import contextmanager

from beets.plugins import BeetsPlugin

SOURCE = "discogs"
_LEVELS = ("strong", "medium")

_lock = threading.Lock()
# id() of the item lists whose lookup is in pass 1. beets hands the same list
# object to every source's candidates() on its executor threads, so this reaches
# them where a thread-local wouldn't.
_deferred = set()
_stats = {"albums": 0, "asked": 0}


@contextmanager
def _without_discogs(items):
    key = id(items)
    with _lock:
        _deferred.add(key)
    try:
        yield
    finally:
        with _lock:
            _deferred.discard(key)


def _is_deferred(items):
    with _lock:
        return id(items) in _deferred


def _find_source():
    from beets.metadata_plugins import find_metadata_source_plugins

    return next((p for p in find_metadata_source_plugins()
                 if str(getattr(p, "data_source", "")).lower() == SOURCE), None)


def _skip_discogs_search_while_deferred(discogs):
    """Wrap this Discogs plugin's candidates(): nothing during pass 1."""
    inner = discogs.candidates
    if getattr(inner, "_discogsfallback", False):
        return

    def candidates(items, *args, **kwargs):
        if _is_deferred(items):
            return []
        return inner(items, *args, **kwargs)

    candidates._discogsfallback = True
    discogs.candidates = candidates


def _beets_internals():
    """The beets internals pass 2 uses to score Discogs' candidates exactly as
    tag_album scores everyone else's. Resolved once, at install: on a beets
    that renamed or reshaped one (they are private), the plugin then refuses to
    install, rather than failing album by album inside an error handler that
    only logs. Verified against beets 2.14.1."""
    import inspect

    from beets.autotag import match
    from beets.metadata_plugins import maybe_handle_plugin_error

    found = {
        "add_candidate": match._add_candidate,
        "sort_candidates": match._sort_candidates,
        "recommendation": match._recommendation,
        "Proposal": match.Proposal,
        "Recommendation": match.Recommendation,
        "VA_ARTISTS": match.VA_ARTISTS,
        "plugin_errors": maybe_handle_plugin_error,
    }
    shapes = {"add_candidate": ["source", "results", "info"],
              "sort_candidates": ["candidates"], "recommendation": ["results"]}
    for name, params in shapes.items():
        got = list(inspect.signature(found[name]).parameters)
        if got != params:
            raise AttributeError(f"beets' {name} takes {got}, expected {params}")
    if list(match.Proposal._fields) != ["candidates", "recommendation"]:
        raise AttributeError(f"beets' Proposal is {match.Proposal._fields}")
    return found


def two_pass_tag_album(orig, discogs, skip_at, beets=None):
    """beets' tag_album, with Discogs' search held back unless it's needed."""
    from beets import plugins

    b = beets or _beets_internals()
    threshold = b["Recommendation"][skip_at]

    def tag_album(source, search_artist=None, search_name=None, search_ids=[]):
        if search_ids:
            # Explicit ids: beets asks every source for them; keep it so.
            return orig(source, search_artist, search_name, search_ids)
        with _without_discogs(source.items):
            proposal = orig(source, search_artist, search_name, search_ids)
        with _lock:
            _stats["albums"] += 1
        if proposal.recommendation >= threshold:
            return proposal
        with _lock:
            _stats["asked"] += 1

        # The search terms and VA guess exactly as tag_album computes them.
        if not (search_artist and search_name):
            search_artist, search_name = source.artist, source.name
        va_likely = source.va_likely or (search_artist.lower() in b["VA_ARTISTS"])
        results = {m.info.identifier: m for m in proposal.candidates}
        # Only Discogs' own call is under beets' log-and-carry-on handler, as
        # in metadata_plugins.candidates; scoring below it is not, so a bug
        # there raises instead of quietly losing candidates.
        infos = []
        with b["plugin_errors"](discogs, "candidates"):
            infos = [i for i in discogs.candidates(source.items, search_artist,
                                                   search_name, va_likely)
                     if i is not None]
        for info in infos:
            # metadata_plugins.candidates sends this for every candidate.
            plugins.send("albuminfo_received", info=info)
            b["add_candidate"](source, results, info)
        ordered = b["sort_candidates"](results.values())
        return b["Proposal"](ordered, b["recommendation"](ordered))

    tag_album._discogsfallback = True
    return tag_album


class DiscogsFallback(BeetsPlugin):
    def __init__(self):
        super().__init__()
        self.config.add({"skip_at": "strong"})
        # Once every plugin has loaded, so the Discogs source exists.
        self.register_listener("pluginload", self._install)
        self.register_listener("import", self._report)

    def _install(self, **_kwargs):
        skip_at = self.config["skip_at"].as_str().strip().lower()
        if skip_at not in _LEVELS:
            self._log.warning("skip_at must be one of {}, got {!r}; using strong",
                              "/".join(_LEVELS), skip_at)
            skip_at = "strong"
        try:
            from beets.importer import tasks
        except ImportError as exc:
            self._log.warning("not deferring Discogs: {}", exc)
            return
        if getattr(tasks.tag_album, "_discogsfallback", False):
            return
        discogs = _find_source()
        if discogs is None:
            self._log.warning("not deferring Discogs: the discogs plugin is not loaded")
            return
        try:
            beets_internals = _beets_internals()
        except (ImportError, AttributeError, TypeError, ValueError) as exc:
            self._log.warning("not deferring Discogs: this beets differs from the "
                              "one the plugin was written for ({})", exc)
            return
        _skip_discogs_search_while_deferred(discogs)
        tasks.tag_album = two_pass_tag_album(tasks.tag_album, discogs, skip_at,
                                             beets_internals)

    def _report(self, **_kwargs):
        if _stats["albums"]:
            self._log.info("Discogs searched for {} of {} albums; the rest matched "
                           "well enough without it", _stats["asked"], _stats["albums"])
