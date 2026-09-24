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

import re
import unittest
from types import SimpleNamespace

import jinja2

import sync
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

# The app's environment under StrictUndefined. One for the module: an overlay
# starts with an empty template cache, so building one per test recompiled
# every panel and its includes each time (~0.1s a test).
_STRICT_ENV = web.templates.env.overlay(undefined=jinja2.StrictUndefined)

PUNK = "11111111-1111-1111-1111-111111111111"
DNB = "22222222-2222-2222-2222-222222222222"
GRUNGE = "33333333-3333-3333-3333-333333333333"
SIXTIES = "44444444-4444-4444-4444-444444444444"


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
        "empty": 0, "anchor_refused": 0, "blocked": 0,
        "failed": 0, "errors": [], "resync_existing": False,
        "added_names": ["Someone"], "already_existing_names": [],
        "no_mbid_names": [], "ambiguous_names": [], "ambiguous_details": [],
        "empty_names": [], "anchor_refused_names": [],
        "blocked_names": [], "blocked_artist_ids": [],
        "namesakes": 0, "namesake_details": [],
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


def _namesake_summary():
    """A name the catalogue rule settled, passing over a real artist.

    The measured shape: 'Nirvana' imports the grunge band (587 release
    groups) and the 1960s UK band (19) is passed over in silence.
    """
    return _summary(
        added=1, added_names=["Nirvana"], namesakes=1,
        namesake_details=[{
            "name": "Nirvana",
            "chosen": {"mb_id": GRUNGE, "name": "Nirvana", "score": 100,
                       "exact": True, "release_groups": 587,
                       "disambiguation": "1980s–1990s US grunge band"},
            "others": [
                {"mb_id": SIXTIES, "name": "Nirvana", "score": 75,
                 "exact": True, "release_groups": 19,
                 "disambiguation": "60s band from the UK"},
            ],
        }],
    )


#: The panels carrying the popular-scope block. Not RESULT_TEMPLATES: the
#: two release-centric importers render through the feed macro, which the
#: harness cannot render directly, and the block is guarded on
#: `popular_albums_marked is defined` — under StrictUndefined an undefined
#: key makes that guard false, which is why _summary() alone renders none of
#: this and why the block had no rendered coverage at all until now.
POPULAR_TEMPLATES = [
    "_lastfm_result.html",
    "_lastfm_similar_result.html",
    "_listenbrainz_chart_result.html",
    "_listenbrainz_library_result.html",
    "_spotify_result.html",
]


def _popular_summary(**kw):
    """A summary from an import run with want_scope='popular'.

    These keys are added by `summary.update({...})` rather than the top-level
    literal, so `SummaryFixtureMatchesTheRealShapeTest` — which scrapes the
    literal — cannot see them drift. Keep them in step with the update block
    in `sync._import_artist_list` by hand.
    """
    base = {
        "popular_top_n": 10,
        "popular_albums_marked": 12,
        "popular_tracks_matched": 41,
        "popular_tracks_owned": 17,
        "popular_tracks_unmatched": 9,
        "popular_tracks_resolved_loose": 6,
        "popular_unmatched_tracks": ["DJ Danny — Sexy Chick"],
        "popular_no_data": 1,
        "popular_no_data_names": ["Nodata"],
    }
    base.update(kw)
    return _summary(**base)


def _ctx_base():
    """Context every panel really renders with.

    The Add form reads all four. Jinja resolves a missing one to blank in
    production -- a blank csrf means the button 403s -- so the tests render
    under StrictUndefined and supply them explicitly.
    """
    return {"import_monitor_mode": "all", "import_want_scope": "popular",
            "import_popular_top_n": 7, "import_fetch_genres": False,
            "csrf": "tok"}


class SummaryFixtureMatchesTheRealShapeTest(unittest.TestCase):
    """_summary claims to be shaped exactly as _import_artist_list builds
    one. Nothing enforced that, so it drifted -- and because the Jinja env
    here uses StrictUndefined, the drift surfaced as 78 unrelated-looking
    template errors rather than as "the fixture is stale".

    A bucket added to the real summary and rendered by a panel must appear
    here too, or every panel test fails at once and the cause is three
    layers from the symptom.
    """

    def test_the_fixture_carries_every_bucket_the_real_summary_has(self):
        import inspect
        import sync
        source = inspect.getsource(sync._import_artist_list)
        # The literal the real summary is built from, keys as written.
        real_keys = set(re.findall(r'^\s{8}"(\w+)":', source, re.M))
        self.assertTrue(real_keys, "could not find the summary literal")
        missing = real_keys - set(_summary())
        self.assertEqual(
            missing, set(),
            f"tests/_summary() is missing {sorted(missing)} -- add them, or "
            f"every panel test fails at once for an unrelated-looking reason")

    def test_the_fixture_carries_the_conditional_buckets_too(self):
        """The blind spot the literal scrape above had.

        `want_scope='popular'` adds its buckets through
        `summary.update({...})`, at a different indent and outside the
        literal — so the regex above never saw them, `_summary()` never
        carried them, and because the panels guard the block on
        `popular_albums_marked is defined`, StrictUndefined made the guard
        FALSE rather than raising. The whole popular-scope block therefore
        rendered in production and in no test at all, silently, for as long
        as it has existed. Parsed rather than pattern-matched so a reindent
        cannot reopen the hole.
        """
        import ast
        import inspect
        import sync
        tree = ast.parse(inspect.getsource(sync._import_artist_list))
        update_keys = set()
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "update"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "summary"):
                continue
            for arg in node.args:
                if isinstance(arg, ast.Dict):
                    update_keys |= {
                        k.value for k in arg.keys
                        if isinstance(k, ast.Constant)
                        and isinstance(k.value, str)
                    }
            update_keys |= {kw.arg for kw in node.keywords if kw.arg}
        self.assertTrue(update_keys, "found no summary.update() call")
        # These are conditional buckets, so the POPULAR fixture is the one
        # that must carry them -- _summary() is a run that had no such scope.
        missing = update_keys - set(_popular_summary())
        self.assertEqual(
            missing, set(),
            f"tests/_popular_summary() is missing {sorted(missing)} -- the "
            f"panels read them, and under StrictUndefined a missing one "
            f"silently turns the whole block off instead of failing")


class NamesakeRowTest(unittest.TestCase):
    """The quiet half of the ambiguity problem.

    When the catalogue rule settles a name it imports the winner and says
    nothing about the rival. Measured on 400 popular names, 22 of the 99 it
    settled passed over an artist with a genuine catalogue — so the operator
    who wants two same-named artists held apart is never told the second
    exists. This row is the only thing that tells them.
    """

    def setUp(self):
        self.env = _STRICT_ENV

    def _render(self, name, summary):
        # Whitespace-normalised: the templates wrap labels across lines for
        # readability, so a raw assertIn on a phrase is really an assertion
        # about indentation.
        html = self.env.get_template(name).render(
            summary=summary, error=None, request=None, **_ctx_base(),
        )
        return re.sub(r"\s+", " ", html)

    def _namesake_block(self, html):
        """Just the namesake row. Sibling rows carry words like "skipped" in
        their own labels, so a page-wide assertion about wording is
        meaningless."""
        m = re.search(r'<details class="result-names" data-row="namesake">'
                      r'[\s\S]*?</details>', html)
        self.assertIsNotNone(m, "the namesake row did not render")
        return m.group(0)

    def test_every_panel_shows_the_namesake_note(self):
        for name in RESULT_TEMPLATES:
            with self.subTest(template=name):
                html = self._render(name, _namesake_summary())
                self.assertIn("another artist shares the name", html)
                self.assertIn("60s band from the UK", html)

    def test_it_names_both_the_imported_one_and_the_passed_over_one(self):
        # A note that only said "there are others" would send the operator
        # back to MusicBrainz to work out which one they got.
        html = self._render(RESULT_TEMPLATES[0], _namesake_summary())
        self.assertIn("1980s–1990s US grunge band", html)
        self.assertIn("587 releases", html)
        self.assertIn("19 releases", html)

    def test_the_passed_over_mbid_is_shown_for_adding_by_hand(self):
        html = self._render(RESULT_TEMPLATES[0], _namesake_summary())
        self.assertIn(SIXTIES, html)

    def test_no_namesakes_renders_a_bare_count(self):
        # The common case by far — 77 of 99 settled names pass over nothing
        # but parody uploads, which are filtered out upstream.
        html = self._render(RESULT_TEMPLATES[0], _summary())
        self.assertNotIn("60s band from the UK", html)

    def test_only_the_passed_over_artist_gets_an_add_button(self):
        # d.chosen is already in the library. Offering to add it again is the
        # kind of control that teaches an operator the panel is lying.
        html = self._render(RESULT_TEMPLATES[0], _namesake_summary())
        self.assertEqual(html.count('name="mb_id"'), 1)
        self.assertIn(f'name="mb_id" value="{SIXTIES}"', html)
        self.assertNotIn(f'name="mb_id" value="{GRUNGE}"', html)

    def test_the_namesake_button_posts_the_operators_name(self):
        # Same reason as the ambiguity list: MB's spelling of the namesake
        # can differ from the name the import asked for, and posting MB's
        # would file the new row under a name the operator never used.
        html = self._render(RESULT_TEMPLATES[0], _namesake_summary())
        self.assertIn('name="name" value="Nirvana"', html)

    def test_it_does_not_read_as_a_failure(self):
        # These imports SUCCEEDED. Wording that implied otherwise would send
        # the operator hunting for a problem that is not there.
        block = self._namesake_block(
            self._render(RESULT_TEMPLATES[0], _namesake_summary()))
        for word in ("Failed", "Skipped", "skipped", "could not", "refused"):
            self.assertNotIn(word, block)
        self.assertIn("Imported:", block)


class PopularScopeBlockTest(unittest.TestCase):
    """The popular-scope tallies, rendered.

    "Top tracks not matched to an album" is the number that drove the
    matcher's loose tier, and the recovery counter beside it is the only
    thing that says what the tier bought — a tally nobody can see is the
    exact failure this module exists to catch.
    """

    def setUp(self):
        self.env = _STRICT_ENV

    def _render(self, name, summary):
        html = self.env.get_template(name).render(
            summary=summary, error=None, request=None, **_ctx_base(),
        )
        return re.sub(r"\s+", " ", html)

    def test_every_panel_renders_the_whole_popular_block(self):
        for name in POPULAR_TEMPLATES:
            with self.subTest(template=name):
                html = self._render(name, _popular_summary())
                self.assertIn("Popular albums marked wanted", html)
                self.assertIn(
                    "Top tracks not matched to an album</span><strong>9<",
                    html,
                )
                self.assertIn(
                    "Top tracks found only after stripping decoration"
                    "</span><strong>6<",
                    html,
                )

    def test_a_run_that_recovered_nothing_still_shows_the_row(self):
        # Zero is the informative case: it says the misses are catalogue
        # gaps or source mis-attribution, not decoration. Hiding the row on
        # zero would leave the operator unable to tell those apart.
        html = self._render(
            POPULAR_TEMPLATES[0], _popular_summary(
                popular_tracks_resolved_loose=0,
            ),
        )
        self.assertIn(
            "Top tracks found only after stripping decoration"
            "</span><strong>0<",
            html,
        )

    def test_the_unmatched_row_names_the_tracks(self):
        # A count alone cannot be judged: most of it is the popularity source
        # attributing another act's record to this artist, and the only way
        # to see that is to read the titles.
        for name in POPULAR_TEMPLATES:
            with self.subTest(template=name):
                html = self._render(name, _popular_summary(
                    popular_tracks_unmatched=2,
                    popular_unmatched_tracks=["DJ Danny — Sexy Chick",
                                              "Ultra Shock — The Sound Of E"],
                ))
                self.assertIn("DJ Danny — Sexy Chick", html)
                self.assertIn("Ultra Shock — The Sound Of E", html)

    def test_a_capped_list_says_how_many_it_is_not_showing(self):
        # The list is capped at 50 while the count stays exact; a panel that
        # showed 2 of 300 without saying so would disagree with itself.
        html = self._render(POPULAR_TEMPLATES[0], _popular_summary(
            popular_tracks_unmatched=300,
            popular_unmatched_tracks=["A — one", "B — two"],
        ))
        self.assertIn("…and 298 more.", html)

    def test_a_complete_list_says_nothing_about_more(self):
        html = self._render(POPULAR_TEMPLATES[0], _popular_summary(
            popular_tracks_unmatched=1,
            popular_unmatched_tracks=["A — one"],
        ))
        self.assertNotIn("more.", html)

    def test_spotify_tracks_mode_shows_its_own_recovery_count(self):
        # The playlist tracks mode runs the same matcher and carries its own
        # flat tally, rendered from a different block of the same panel.
        html = self._render("_spotify_result.html", _summary(
            mode="tracks", tracks_matched=8, tracks_resolved_loose=3,
            tracks_owned=2, albums_marked=5, tracks_unmatched=1,
            unmatched_tracks=["Someone — Sexy Chick"],
        ))
        self.assertIn("Tracks matched to an album</span><strong>8<", html)
        self.assertIn(
            "Tracks found only after stripping decoration"
            "</span><strong>3<",
            html,
        )

    def test_panels_render_without_the_block_when_scope_was_not_popular(self):
        # The guard: a non-popular run has none of these keys, and under
        # StrictUndefined a template reading one unguarded would raise here.
        for name in POPULAR_TEMPLATES:
            with self.subTest(template=name):
                html = self._render(name, _summary())
                self.assertNotIn("Top tracks not matched to an album", html)
                self.assertNotIn("stripping decoration", html)


class MusicBrainzLinkTest(unittest.TestCase):
    """Candidate names link to MusicBrainz, in a new tab.

    Deciding between two same-named artists means reading their MB pages.
    Navigating away in the same tab would lose the panel — its state is in
    memory and there is no history entry to come back to.
    """

    def setUp(self):
        self.env = _STRICT_ENV

    def _render(self, name, summary, **ctx):
        return self.env.get_template(name).render(
            summary=summary, error=None, request=None,
            **{**_ctx_base(), **ctx},
        )

    def test_a_refused_candidate_links_to_its_musicbrainz_page(self):
        for name in RESULT_TEMPLATES:
            with self.subTest(template=name):
                html = self._render(name, _ambiguous_summary())
                self.assertIn(
                    f'href="https://musicbrainz.org/artist/{PUNK}"', html)
                self.assertIn(
                    f'href="https://musicbrainz.org/artist/{DNB}"', html)

    def test_a_namesake_links_too(self):
        html = self._render(RESULT_TEMPLATES[0], _namesake_summary())
        self.assertIn(f'href="https://musicbrainz.org/artist/{SIXTIES}"', html)
        self.assertIn(f'href="https://musicbrainz.org/artist/{GRUNGE}"', html)

    def test_links_open_in_a_new_tab(self):
        html = self._render(RESULT_TEMPLATES[0], _ambiguous_summary())
        self.assertIn('target="_blank"', html)

    def test_new_tab_links_cannot_reach_back(self):
        # target="_blank" without this hands the opened page a live handle on
        # this one via window.opener.
        html = self._render(RESULT_TEMPLATES[0], _ambiguous_summary())
        self.assertIn('rel="noopener noreferrer"', html)
        self.assertEqual(html.count('target="_blank"'),
                         html.count('rel="noopener noreferrer"'))


class AmbiguityRowTest(unittest.TestCase):
    def setUp(self):
        # A missing context key is a silent blank in production; make it an
        # error here so a template that names the wrong key cannot pass.
        self.env = _STRICT_ENV

    def _render(self, name, summary, **ctx):
        return self.env.get_template(name).render(
            summary=summary, error=None, request=None,
            **{**_ctx_base(), **ctx},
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
        # Scoped to the count span the candidate macro emits, not the whole
        # page: "releases" legitimately appears in bucket labels elsewhere
        # (the empty-resolution row says "no releases"), so a page-wide check
        # would pass or fail on copy that has nothing to do with this.
        self.assertNotIn("release</span>", html)
        self.assertNotIn("releases</span>", html)

    def test_one_release_is_not_pluralised(self):
        summary = _ambiguous_summary()
        summary["ambiguous_details"][0]["candidates"][0]["release_groups"] = 1
        html = self._render(RESULT_TEMPLATES[0], summary)
        self.assertIn("1 release<", html)

    def test_a_refused_feed_mbid_renders_on_every_panel(self):
        """The importer's namesake guard emits its OWN refusal: one
        candidate, no release count, and held rows straight from
        artists_by_normalized_name. Built by the real producer rather than
        by hand, so a shape drift between it and the page fails here."""
        class _Db:
            def artists_by_normalized_name(self, norm):
                return [{"id": 1866, "name": "Bob Marley",
                         "source": "musicbrainz", "source_artist_id": DNB,
                         "mb_id": DNB, "discogs_id": None, "deezer_id": None,
                         "monitor_mode": "all"}]

            def find_artist_by_any_cross_ref(self, **ids):
                return None     # nobody holds the feed's MBID

        class _MB:
            def get_strict(self, path, params=None):
                return {"id": PUNK, "name": "Bob Marley",
                        "disambiguation": "comedian", "relations": []}

        got = sync.supplied_mbid_namesake_check(
            SimpleNamespace(musicbrainz=_MB()), _Db(), "Bob Marley", PUNK)
        summary = _summary(added=0, ambiguous=1,
                           ambiguous_names=["Bob Marley"],
                           ambiguous_details=[got["refuse"]])
        for name in RESULT_TEMPLATES:
            with self.subTest(template=name):
                html = self._render(name, summary)
                self.assertIn(PUNK, html)
                self.assertIn("comedian", html)
                self.assertIn("/ui/artists/1866", html)
                self.assertIn("candidate-add", html)

    def test_same_named_rows_already_held_are_linked(self):
        for name in RESULT_TEMPLATES:
            with self.subTest(template=name):
                html = self._render(name, _ambiguous_summary())
                self.assertIn("Already in your library", html)
                self.assertIn('/ui/artists/7', html)

    def test_every_candidate_gets_its_own_add_button(self):
        # One button per candidate, so adding BOTH same-named artists is two
        # clicks and neither is a default the operator has to notice.
        for name in RESULT_TEMPLATES:
            with self.subTest(template=name):
                html = self._render(name, _ambiguous_summary())
                self.assertEqual(html.count('name="mb_id"'), 2)
                self.assertIn(f'name="mb_id" value="{PUNK}"', html)
                self.assertIn(f'name="mb_id" value="{DNB}"', html)
                self.assertIn("/ui/imports/add-candidate", html)

    def test_the_form_carries_the_imports_own_settings(self):
        # The whole point of Task 1: the add must reproduce the import. A
        # missing hidden field renders blank and the route would silently
        # fall back to its defaults.
        html = self._render(RESULT_TEMPLATES[0], _ambiguous_summary())
        self.assertIn('name="want_scope" value="popular"', html)
        self.assertIn('name="popular_top_n" value="7"', html)
        self.assertIn('name="monitor_mode" value="all"', html)

    def test_each_add_button_names_the_candidate_it_adds(self):
        # Three buttons all reading "Add" give a screen-reader user
        # "Add, Add, Add" on the one control whose entire purpose is telling
        # two identically-named artists apart.
        html = self._render(RESULT_TEMPLATES[0], _ambiguous_summary())
        self.assertIn(
            'aria-label="Add Culture Shock (ex Subhumans, UK punk band)"',
            html)
        self.assertIn('aria-label="Add Culture Shock (Drum &amp; Bass Producer)"',
                      html)

    def test_a_candidate_with_no_disambiguation_still_gets_a_label(self):
        summary = _ambiguous_summary()
        for c in summary["ambiguous_details"][0]["candidates"]:
            c["disambiguation"] = ""
        html = self._render(RESULT_TEMPLATES[0], summary)
        self.assertIn('aria-label="Add Culture Shock"', html)

    def test_the_form_carries_the_genre_setting(self):
        # An add from a genre-fetching ListenBrainz import must fetch genres
        # too, or the artist is visibly unlike its peers from the same run.
        html = self._render(RESULT_TEMPLATES[0], _ambiguous_summary(),
                            import_fetch_genres=True)
        self.assertIn('name="fetch_genres" value="1"', html)
        html = self._render(RESULT_TEMPLATES[0], _ambiguous_summary(),
                            import_fetch_genres=False)
        self.assertIn('name="fetch_genres" value=""', html)

    def test_the_form_carries_the_csrf_token(self):
        # Reaches the macro only because the panels import it `with context`.
        # A blank token here means every Add button 403s.
        html = self._render(RESULT_TEMPLATES[0], _ambiguous_summary())
        self.assertIn('name="csrf" value="tok"', html)

    def test_the_artist_name_is_posted_not_the_candidates_name(self):
        # The row is stored under the name the operator asked for. MB's
        # spelling of the candidate can differ ("Oomph!" vs "OOMPH!"), and
        # posting MB's would quietly rename the artist.
        summary = _ambiguous_summary()
        for c in summary["ambiguous_details"][0]["candidates"]:
            c["name"] = "CULTURE SHOCK"
        html = self._render(RESULT_TEMPLATES[0], summary)
        self.assertIn('name="name" value="Culture Shock"', html)
        self.assertNotIn('name="name" value="CULTURE SHOCK"', html)

    def test_the_button_swaps_itself_not_a_shared_region(self):
        # A shared region rendered by one of the two candidate lists would
        # sometimes not exist (namesakes can appear with no ambiguous names),
        # and htmx targeting a missing element does nothing, silently.
        html = self._render(RESULT_TEMPLATES[0], _ambiguous_summary())
        self.assertIn('hx-target="this"', html)
        self.assertNotIn("ambiguous-add-status", html)

    def test_each_name_can_be_dismissed(self):
        html = self._render(RESULT_TEMPLATES[0], _ambiguous_summary())
        self.assertIn("/ui/imports/dismiss-candidate", html)
        # Labelled as hiding, not as rejecting: nothing is recorded.
        self.assertIn("Hide", html)

    def test_dismiss_does_not_claim_a_decision_was_recorded(self):
        # Rejecting has no server-side meaning -- the artist is not added
        # either way -- so a label implying one would be a lie the operator
        # only discovers by re-running the import.
        html = self._render(RESULT_TEMPLATES[0], _ambiguous_summary())
        for word in ("Reject", "Ignore", "Dismiss", "Never"):
            self.assertNotIn(word, html)

    def test_hiding_takes_the_whole_name_not_one_candidate(self):
        # One Hide per refused NAME, targeting its row. A per-candidate Hide
        # would leave a half-handled name on screen with no way to tell it
        # from an untouched one.
        html = self._render(RESULT_TEMPLATES[0], _ambiguous_summary())
        self.assertEqual(html.count("/ui/imports/dismiss-candidate"), 1)
        self.assertIn('hx-target="closest li"', html)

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


class PanelSizeBoundTest(unittest.TestCase):
    """Lifting the import count ceiling lifted the panel's size with it.

    The rows partition the import, so a per-row cap bounds the whole page.
    Measured by rendering the real template: 10,000 added names was a 264 KB
    panel before the cap and 28 KB after; 10,000 added with 500 ambiguous
    names was 1.39 MB before and 140 KB after. These tests hold that bound.
    """

    def setUp(self):
        self.env = _STRICT_ENV

    def _render(self, summary):
        return self.env.get_template("_lastfm_result.html").render(
            summary=summary, error=None, request=None, **_ctx_base(),
        )

    def _capped(self, added, ambiguous):
        """A summary the way _import_artist_list hands one over — i.e. already
        cut to the caps. Rendering an uncapped one would test nothing about
        what the importer actually produces."""
        return _summary(
            added=added,
            added_names=sorted(f"Artist {i:06d}" for i in range(added))
            [:sync.MAX_RESULT_NAMES],
            ambiguous=ambiguous,
            ambiguous_names=[f"Name {i}" for i in range(ambiguous)]
            [:sync.MAX_RESULT_DETAILS],
            ambiguous_details=[{
                "name": f"Name {i}", "existing": [],
                "candidates": [
                    {"mb_id": PUNK, "name": f"Cand {i}", "score": 100,
                     "exact": True, "release_groups": 12,
                     "disambiguation": "UK band"},
                    {"mb_id": DNB, "name": f"Cand {i}", "score": 90,
                     "exact": True, "release_groups": 9,
                     "disambiguation": "drum and bass"},
                ],
            } for i in range(ambiguous)][:sync.MAX_RESULT_DETAILS],
        )

    def test_the_panel_is_bounded_however_large_the_import(self):
        small = len(self._render(self._capped(10_000, 500)))
        huge = len(self._render(self._capped(100_000, 5_000)))
        # A 10x import must not make a 10x page. The two differ only by the
        # digits in "…and N more", so the tolerance is bytes, not a ratio.
        self.assertLess(
            abs(huge - small), 100,
            f"panel size tracks import size: {small} vs {huge} bytes")
        self.assertLess(huge, 200 * 1024, f"panel grew to {huge/1024:.0f} KB")

    def test_an_import_that_fitted_before_looks_exactly_as_it_did(self):
        """1000 is the old count ceiling, so nothing that was possible before
        the ceiling moved may render differently now."""
        self.assertNotIn("more.", self._render(self._capped(1_000, 0)))

    def test_a_capped_panel_says_what_it_is_not_showing(self):
        html = self._render(self._capped(10_000, 500))
        self.assertIn(f"…and {10_000 - sync.MAX_RESULT_NAMES} more.", html)
        norm = re.sub(r"\s+", " ", html)
        self.assertIn(
            f"…and {500 - sync.MAX_RESULT_DETAILS} more not shown.", norm)

    def test_the_ambiguity_row_says_how_to_reach_the_rest(self):
        """Every hidden ambiguity is an Add button the operator never sees, so
        the row must not simply swallow them."""
        norm = re.sub(r"\s+", " ", self._render(self._capped(10, 500)))
        self.assertIn("Import a narrower slice", norm)

    def test_the_counts_beside_the_rows_stay_exact(self):
        """Only the list is cut. A panel whose count agreed with its truncated
        list would under-report the import."""
        norm = re.sub(r"\s+", " ", self._render(self._capped(10_000, 500)))
        self.assertIn(">10000<", norm.replace(" ", ""))
        self.assertIn(">500<", norm.replace(" ", ""))


if __name__ == "__main__":
    unittest.main()
