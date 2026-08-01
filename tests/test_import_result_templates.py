"""The importer result panels, rendered.

Every one of the six name-based importers shares _import_result_row.html, and
a summary bucket that is tallied but never displayed is invisible to the
operator — which for the ambiguity bucket means the artists it holds are
silently absent from the library with nothing on screen to say so.

Asserted against the RENDERED html rather than the summary dict on purpose:
Jinja resolves a missing key to an empty string instead of raising, so a
template that forgot the row, or named the wrong key, would leave every
dict-level test green. These are rendered under StrictUndefined so that a
missing key is an error here even though it never is in production.
"""

from __future__ import annotations

import unittest

import jinja2

import web

# Every panel that RENDERS an _import_artist_list summary. Seven, not six:
# _listenbrainz_feed_result.html is a macro definition rather than a panel,
# and the two release-centric importers render through it — so the single
# edit there covers both, and rendering that file directly yields nothing.
RESULT_TEMPLATES = [
    "_lastfm_result.html",
    "_lastfm_similar_result.html",
    "_listenbrainz_chart_result.html",
    "_listenbrainz_library_result.html",
    "_spotify_result.html",
    "_listenbrainz_fresh_result.html",
    "_listenbrainz_releases_chart_result.html",
]

PUNK = "11111111-1111-1111-1111-111111111111"
DNB = "22222222-2222-2222-2222-222222222222"


def _summary(**kw):
    """A summary shaped exactly as _import_artist_list builds one."""
    base = {
        # Each panel labels its own seed differently (seed_key/seed_value),
        # so the fixture carries every label the six of them read.
        "tag": "punk", "seed_artist": "Bad Religion", "playlist": "Mix",
        "chart": "top", "seeds_used": 2, "playlist_name": "Mix",
        "seeds_considered": 4, "total_tracks": 10, "releases": 3,
        "candidates": 3, "unique_artists": 3, "mode": "artists",
        "truncated": False, "albums_marked": 0, "feed_albums_marked": 0,
        "feed_releases_matched": 0, "feed_releases_unmatched": 0,
        "seed": "seed", "requested": 3,
        "added": 1, "already_existing": 0, "no_mbid": 0, "ambiguous": 0,
        "failed": 0, "errors": [], "resync_existing": False,
        "added_names": ["Someone"], "already_existing_names": [],
        "no_mbid_names": [], "ambiguous_names": [], "ambiguous_details": [],
        "genres_albums_tagged": 0, "url": "", "tracks": 0, "skipped": 0,
        "matched": 0, "unmatched_names": [], "unmatched": 0,
    }
    base.update(kw)
    return base


def _ambiguous_summary():
    return _summary(
        added=0, ambiguous=1, ambiguous_names=["Culture Shock"],
        ambiguous_details=[{
            "name": "Culture Shock",
            "candidates": [
                {"mb_id": PUNK, "name": "Culture Shock", "score": 100,
                 "exact": True, "release_groups": 12,
                 "disambiguation": "ex Subhumans, UK punk band"},
                {"mb_id": DNB, "name": "Culture Shock", "score": 90,
                 "exact": True, "release_groups": 9,
                 "disambiguation": "Drum & Bass Producer"},
            ],
            "existing": [{"id": 7, "name": "Culture Shock",
                          "source": "deezer", "source_artist_id": "410770",
                          "mb_id": None}],
        }],
    )


class AmbiguityRowTest(unittest.TestCase):
    def setUp(self):
        # A missing context key is a silent blank in production; make it an
        # error here so a template that names the wrong key cannot pass.
        self.env = web.templates.env.overlay(undefined=jinja2.StrictUndefined)

    def _render(self, name, summary):
        return self.env.get_template(name).render(
            summary=summary, error=None, request=None,
        )

    def test_every_panel_shows_the_ambiguity_bucket(self):
        for name in RESULT_TEMPLATES:
            with self.subTest(template=name):
                html = self._render(name, _ambiguous_summary())
                self.assertIn("Several artists share this name", html)
                self.assertIn("Culture Shock", html)

    def test_every_candidate_is_named_with_its_disambiguation(self):
        # The whole point of the refusal: the operator needs enough to add
        # the right one by MBID, which means both ids and MB's own comments.
        for name in RESULT_TEMPLATES:
            with self.subTest(template=name):
                html = self._render(name, _ambiguous_summary())
                self.assertIn(PUNK, html)
                self.assertIn(DNB, html)
                self.assertIn("ex Subhumans, UK punk band", html)
                self.assertIn("Drum &amp; Bass Producer", html)

    def test_every_candidate_shows_how_much_it_released(self):
        # The guard refuses only when two candidates BOTH hold real
        # catalogues, so the sizes are what turn the refusal into a decision
        # the operator can make. They reached the summary dict before they
        # reached the page — Jinja renders a missing key as blank, so the
        # dict-level assertion in test_lastfm passed while the operator saw
        # nothing. Only a rendered assertion catches that.
        for name in RESULT_TEMPLATES:
            with self.subTest(template=name):
                html = self._render(name, _ambiguous_summary())
                self.assertIn("12 releases", html)
                self.assertIn("9 releases", html)

    def test_a_candidate_with_no_count_shows_no_count(self):
        # release_groups is absent on any refusal recorded before the probe
        # existed, and StrictUndefined is not production: a blank must render
        # as nothing, not as "None releases".
        summary = _ambiguous_summary()
        for c in summary["ambiguous_details"][0]["candidates"]:
            c["release_groups"] = None
        html = self._render(RESULT_TEMPLATES[0], summary)
        self.assertNotIn("None release", html)
        self.assertNotIn("releases", html)

    def test_one_release_is_not_pluralised(self):
        summary = _ambiguous_summary()
        summary["ambiguous_details"][0]["candidates"][0]["release_groups"] = 1
        html = self._render(RESULT_TEMPLATES[0], summary)
        self.assertIn("1 release<", html)

    def test_same_named_rows_already_held_are_linked(self):
        for name in RESULT_TEMPLATES:
            with self.subTest(template=name):
                html = self._render(name, _ambiguous_summary())
                self.assertIn("Already in your library", html)
                self.assertIn('/ui/artists/7', html)

    def test_a_clean_import_renders_a_zero_not_an_empty_row(self):
        for name in RESULT_TEMPLATES:
            with self.subTest(template=name):
                html = self._render(name, _summary())
                self.assertIn("Several artists share this name", html)
                self.assertNotIn("Already in your library", html)

    def test_ambiguity_is_not_labelled_as_not_found(self):
        # These artists were found — twice over. Filing them under "not found
        # on any source" would tell the operator to stop looking.
        html = self._render("_lastfm_result.html", _ambiguous_summary())
        not_found = html.index("Not found on any source")
        ambiguous = html.index("Several artists share this name")
        self.assertNotEqual(not_found, ambiguous)


if __name__ == "__main__":
    unittest.main()
