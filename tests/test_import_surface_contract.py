"""The UI route and the JSON API model must expose the same knobs.

`web.py` and `main.py` are **parallel** consumers of `sync.py`, not layers: the
UI does not call the JSON API, it imports `import_lastfm_tag` and friends
directly, exactly as the API endpoints do. Nothing makes the two surfaces agree
about which parameters they hand down, so a knob added to one can silently be
missed on the other -- and was. Both Last.fm models went without an `offset`
field while the UI route and both ListenBrainz models had one, which meant the
JSON API could take a prefix of a tag ranking and nothing else. It went
unnoticed until someone read the two files side by side.

`tests/test_reference_set_contract.py` is the precedent: two hand-kept
declarations of one thing drift, and nothing notices, so the tripwire has to be
written by hand.

This test compares the *parameter sets* of each pair. Names differ across the
surfaces by design (a form field `skip` is the model's `offset`), and a few
model fields are deliberately pinned by the UI rather than exposed, so both
kinds of exception are declared below -- and each declaration is itself checked
for staleness, because an allowlist nobody prunes eventually hides the very
drift it was written to catch.
"""

from __future__ import annotations

import inspect
import unittest

import annotated_types

import collectionscan
import main
import web

#: (label, web.py route function, main.py request model). Every operation that
#: exists on both surfaces. Adding one to a single surface is itself the bug
#: this file is about, so a new entry here with a missing half should fail
#: loudly rather than be quietly omitted from the list.
#:
#: The collection scan is not an importer, but it is the same shape of hazard:
#: two parallel consumers of one runner, each with its own hand-written
#: parameter list. It is covered here from the day it was written rather than
#: after the same drift happens a third time.
IMPORTERS = [
    ("lastfm-tag", "lastfm_import", "LastfmTagImportRequest"),
    ("lastfm-similar", "lastfm_similar_import", "LastfmSimilarImportRequest"),
    ("listenbrainz-chart", "listenbrainz_chart_import",
     "ListenBrainzChartImportRequest"),
    ("listenbrainz-releases-chart", "listenbrainz_releases_chart_import",
     "ListenBrainzReleasesChartImportRequest"),
    ("listenbrainz-library", "listenbrainz_library_import",
     "ListenBrainzLibraryImportRequest"),
    ("listenbrainz-fresh", "listenbrainz_fresh_import",
     "ListenBrainzFreshImportRequest"),
    ("collection-scan", "scan_start", "ScanRequest"),
]

#: Framework plumbing on the UI routes -- not knobs, and they have no model
#: counterpart by definition. `csrf` is a browser-form concern; the JSON API
#: authenticates with an API key instead.
FRAMEWORK_PARAMS = frozenset({"request", "background_tasks", "csrf"})

#: The same knob under two names. The UI says "skip" because that is what the
#: form label reads; the model says "offset" because that is the importer's
#: keyword. Mapped rather than renamed: renaming the form field would break
#: every bookmarked import form, and renaming the model field would break the
#: published API.
ALIASES = {"skip": "offset"}

#: Model fields the UI deliberately pins instead of exposing, with why. These
#: are decisions, not gaps -- but they must be *stated*, because "the UI does
#: not send this" is indistinguishable from "someone forgot" when you are
#: reading two files in different directories.
UI_PINNED = {
    ("listenbrainz-fresh", "past"): (
        "web.py hard-codes past=True. Turning it off yields *only* upcoming "
        "releases, which is a niche mode the form does not offer; the UI "
        "exposes the `future` checkbox on top of it instead."
    ),
    ("collection-scan", "artist_dirs"): (
        "For post-import scans, where the caller knows which folders it wrote. "
        "The UI always scans the whole collection."
    ),
}


def _web_knobs(fn) -> set[str]:
    """The UI route's parameters, minus plumbing, under the model's names."""
    params = set(inspect.signature(fn).parameters) - FRAMEWORK_PARAMS
    return {ALIASES.get(p, p) for p in params}


def _model_knobs(model) -> set[str]:
    return set(model.model_fields)


class ImportSurfaceContractTest(unittest.TestCase):
    def _pair(self, web_fn: str, model_name: str):
        fn = getattr(web, web_fn, None)
        model = getattr(main, model_name, None)
        self.assertIsNotNone(fn, f"web.{web_fn} is gone -- update IMPORTERS")
        self.assertIsNotNone(
            model, f"main.{model_name} is gone -- update IMPORTERS")
        return fn, model

    def test_both_surfaces_expose_the_same_knobs(self):
        for label, web_fn, model_name in IMPORTERS:
            with self.subTest(importer=label):
                fn, model = self._pair(web_fn, model_name)
                ui, api = _web_knobs(fn), _model_knobs(model)
                pinned = {f for (imp, f) in UI_PINNED if imp == label}

                missing_from_api = ui - api
                self.assertEqual(
                    missing_from_api, set(),
                    f"{label}: the UI accepts {sorted(missing_from_api)} but "
                    f"main.{model_name} has no such field. Add it to the "
                    f"model (and forward it), or add an alias if the API "
                    f"already calls it something else.",
                )

                missing_from_ui = api - ui - pinned
                self.assertEqual(
                    missing_from_ui, set(),
                    f"{label}: main.{model_name} accepts "
                    f"{sorted(missing_from_ui)} but the UI route does not. "
                    f"Add it to web.{web_fn}, or record it in UI_PINNED with "
                    f"the reason the UI fixes it.",
                )

    def test_the_alias_map_is_still_load_bearing(self):
        """A stale alias silently excuses a real mismatch. If a form field is
        renamed to match its model, the alias must go."""
        used = set()
        for _, web_fn, _ in IMPORTERS:
            fn = getattr(web, web_fn, None)
            if fn is not None:
                used |= set(inspect.signature(fn).parameters) & set(ALIASES)
        self.assertEqual(
            set(ALIASES) - used, set(),
            "ALIASES maps names no UI route uses any more -- delete them.",
        )

    def test_the_pinned_list_is_still_load_bearing(self):
        """Same hazard from the other direction: an exemption for a field the
        UI has since started exposing (or that no longer exists) would hide the
        next real omission."""
        for (label, field), reason in UI_PINNED.items():
            with self.subTest(importer=label, field=field):
                entry = [i for i in IMPORTERS if i[0] == label]
                self.assertTrue(entry, f"UI_PINNED names unknown importer {label}")
                _, web_fn, model_name = entry[0]
                fn, model = self._pair(web_fn, model_name)
                self.assertIn(
                    field, _model_knobs(model),
                    f"{label}: UI_PINNED excuses {field!r}, which the model no "
                    f"longer has. Delete the entry.",
                )
                self.assertNotIn(
                    field, _web_knobs(fn),
                    f"{label}: UI_PINNED excuses {field!r}, but the UI route "
                    f"now accepts it. Delete the entry.",
                )
                self.assertTrue(reason.strip(), "an exemption needs a reason")


class SingleFlightContractTest(unittest.TestCase):
    """Two surfaces onto one job must share the lock that says it is running.

    The parameter comparison above is a contract about what each surface
    ACCEPTS. It says nothing about shared state, and that is precisely the gap
    the scan fell through: `main` held a module-level `threading.Lock` and
    `web`'s panel held its own, so "one scan at a time" was true of each door
    and false between them. Two runs then wrote ownership, manifests, genres
    and signatures for overlapping album ids, each recording a signature cache
    reflecting work the other had partly done -- and neither surface could
    display the other's progress.

    The importers are the other half of the rule and are asserted here too: an
    importer has exactly ONE door, so sharing a lock between two of them would
    make an unrelated pair mutually exclusive.
    """

    def test_the_scan_surfaces_share_one_run(self):
        self.assertIs(main.SCAN_RUN, collectionscan.SCAN_RUN)
        self.assertIs(web._scan_panel.lock, collectionscan.SCAN_RUN.lock)
        self.assertIs(web._scan_panel.state, collectionscan.SCAN_RUN.state)

    def test_a_scan_running_on_one_surface_is_visible_on_the_other(self):
        self.assertTrue(main.SCAN_RUN.begin())
        try:
            self.assertTrue(web._scan_panel.lock.locked())
        finally:
            main.SCAN_RUN.release()

    def test_the_api_refuses_while_the_page_holds_the_run(self):
        self.assertTrue(web._scan_panel.lock.acquire(blocking=False))
        try:
            self.assertFalse(main.SCAN_RUN.begin())
        finally:
            web._scan_panel.lock.release()

    def test_no_two_importer_panels_share_a_lock(self):
        """Each importer is the only door onto its own job, and any pair of
        them may legitimately run at once."""
        panels = {name: obj for name, obj in vars(web).items()
                  if isinstance(obj, web._ImportPanel)
                  and name != "_scan_panel"}
        self.assertGreater(len(panels), 1, "no importer panels found")
        locks = [id(p.lock) for p in panels.values()]
        self.assertEqual(len(set(locks)), len(locks),
                         f"two of {sorted(panels)} share a lock")


class RankedImportBoundsTest(unittest.TestCase):
    """The four ranked importers must bound `offset` at the depth their source
    actually ranks to, taken from the shared constant rather than a literal.

    This is the half of the contract a parameter-name comparison cannot see. A
    hard-coded 249 or 999 in a model would pass every test above and then drift
    the moment the measured ceiling changes -- and these ceilings are somebody
    else's service, so they can change without warning. Pinning them to the
    constants means one edit moves both surfaces together (the UI side is
    asserted by test_web_routes.test_skip_is_capped_to_each_sources_reachable_depth,
    which reads the same names).
    """

    #: model -> the constant its offset ceiling must be derived from. The tag
    #: import has no source ceiling at all: a Last.fm tag paginates as deep as
    #: it goes, so only the typo guard applies.
    EXPECTED_OFFSET_CEILING = {
        "LastfmTagImportRequest": lambda: main.MAX_IMPORT_COUNT,
        "LastfmSimilarImportRequest": lambda: main.SIMILAR_MAX - 1,
        "ListenBrainzChartImportRequest": lambda: main.LB_CHART_DEPTH - 1,
        "ListenBrainzReleasesChartImportRequest":
            lambda: main.LB_CHART_DEPTH - 1,
    }

    def _ceiling(self, model, field: str):
        meta = model.model_fields[field].metadata
        le = [m.le for m in meta if isinstance(m, annotated_types.Le)]
        self.assertEqual(
            len(le), 1, f"{model.__name__}.{field} has no single upper bound")
        return le[0]

    def test_offset_is_bounded_at_the_sources_real_depth(self):
        for name, expected in self.EXPECTED_OFFSET_CEILING.items():
            with self.subTest(model=name):
                model = getattr(main, name)
                self.assertEqual(self._ceiling(model, "offset"), expected())

    def test_count_shares_one_generous_ceiling(self):
        """`count` is bounded only by the typo guard everywhere, on purpose:
        over-asking for a count is harmless (the source returns what it has),
        while over-asking for an offset returns nothing at all."""
        for name in self.EXPECTED_OFFSET_CEILING:
            with self.subTest(model=name):
                model = getattr(main, name)
                self.assertEqual(
                    self._ceiling(model, "count"), main.MAX_IMPORT_COUNT)


if __name__ == "__main__":
    unittest.main()
