"""Tests for sources/musicbrainz.py — focused on failure-mode semantics
that have caused silent data-loss bugs in the past.

The 2026-05 incident: a server-side type= filter in the /release-group
browse URL was malformed (pipe-delimited list, which MB doesn't accept),
making MB return 200 OK with release-group-count=0 for every artist.
`list_albums` then silently returned, sync_artist stamped synced_at as
if the artist had genuinely no releases, and 14k+ artists ended up with
no mb_release_group_id populated on any of their albums.

The tests here lock in two guarantees:
  1. list_albums RAISES on transport failure (not silent return).
  2. list_albums passes through MB's 200-OK-empty case as a normal empty
     iterator (an artist legitimately having no release groups is fine).
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from sources import musicbrainz
from sources.musicbrainz import MusicBrainzClient, MusicBrainzError


def _make_client() -> MusicBrainzClient:
    return MusicBrainzClient(
        token="", user_agent="seekr-test/1.0 ( test@example.com )",
    )


class ListAlbumsFailureTest(unittest.TestCase):
    def test_raises_when_get_returns_none(self):
        """get_json returns None on HTTP/transport failure. list_albums must
        surface that as an exception so sync_artist refuses to stamp
        synced_at and the artist is retried on the next pass."""
        client = _make_client()
        with patch.object(client, "get", return_value=None):
            with self.assertRaises(MusicBrainzError):
                list(client.list_albums("d818f471-6f94-4758-8ef6-55c45f29c328"))

    def test_empty_200_passes_through(self):
        """A real artist with zero release groups (or one whose releases
        have all been merged away) is a legitimate 200-OK with an empty
        list. That must NOT raise — it should just yield nothing."""
        client = _make_client()
        empty_body = {
            "release-group-count": 0,
            "release-group-offset": 0,
            "release-groups": [],
        }
        with patch.object(client, "get", return_value=empty_body):
            result = list(
                client.list_albums("d818f471-6f94-4758-8ef6-55c45f29c328")
            )
        self.assertEqual(result, [])

    def test_missing_release_group_count_raises(self):
        """The page count is what tells "that was everything" apart from
        "that was page 1 of 9". Defaulting a missing count to 0 made the
        offset check pass immediately, so the discography was truncated to
        the first 100 release groups, no error was raised, and sync_artist
        stamped synced_at on the truncated result — the same silent
        truncation this module's other guards exist to prevent."""
        client = _make_client()
        body = {
            "release-groups": [
                {"id": f"rg{i}", "title": f"RG{i}", "primary-type": "Album"}
                for i in range(100)
            ],
        }  # no release-group-count
        with patch.object(client, "get", return_value=body):
            with self.assertRaises(MusicBrainzError):
                list(client.list_albums("artist-uuid"))

    def test_non_integer_release_group_count_raises(self):
        client = _make_client()
        body = {
            "release-group-count": "lots",
            "release-groups": [
                {"id": "rg1", "title": "RG1", "primary-type": "Album"},
            ],
        }
        with patch.object(client, "get", return_value=body):
            with self.assertRaises(MusicBrainzError):
                list(client.list_albums("artist-uuid"))


class ListAlbumsQueryShapeTest(unittest.TestCase):
    def test_no_type_filter_in_params(self):
        """Regression guard for the 2026-05 incident: the request must NOT
        carry a `type=` param. MB's browse endpoint doesn't accept the
        pipe-delimited list we used to send, and matched zero results for
        every artist. Client-side _classify handles type filtering."""
        client = _make_client()
        captured: list[dict] = []

        def fake_get(_path, params=None):
            captured.append(dict(params or {}))
            return {
                "release-group-count": 0,
                "release-groups": [],
            }

        with patch.object(client, "get", side_effect=fake_get):
            list(client.list_albums("d818f471-6f94-4758-8ef6-55c45f29c328"))

        self.assertEqual(len(captured), 1)
        self.assertNotIn(
            "type", captured[0],
            "list_albums must not send a type= filter — MB doesn't accept the "
            "pipe-delimited list, and client-side _classify already filters.",
        )
        # Sanity: the other params we DO need are still there.
        self.assertEqual(
            captured[0].get("artist"), "d818f471-6f94-4758-8ef6-55c45f29c328",
        )
        self.assertEqual(captured[0].get("limit"), 100)


class ResolveArtistTest(unittest.TestCase):
    """resolve_artist shares the shape of the Deezer fix: normalize_title
    comparison instead of raw .lower(), and a logged best-effort fallback
    (ranked by MB search `score`) instead of a blind artists[0]."""

    def _resolve(self, name, artists):
        client = _make_client()
        with patch.object(client, "get", return_value={"artists": artists}):
            return client.resolve_artist(name)

    @staticmethod
    def _artist(uuid, name, score=0):
        return {"id": uuid, "name": name, "score": score}

    def test_none_when_no_results(self):
        self.assertIsNone(self._resolve("Nobody", []))

    def test_punctuation_insensitive_match(self):
        rid = self._resolve(
            "Rag’n’Bone Man",                                  # curly U+2019
            [self._artist("uuid-rag", "Rag'n'Bone Man", score=100)],
        )
        self.assertEqual(rid, "uuid-rag")

    def test_score_breaks_ties_among_same_name(self):
        rid = self._resolve(
            "The Beatles",
            [
                self._artist("uuid-low", "The Beatles", score=50),
                self._artist("uuid-high", "The Beatles", score=100),
            ],
        )
        self.assertEqual(rid, "uuid-high")

    def test_no_name_match_picks_best_score_not_first(self):
        rid = self._resolve(
            "Unmatchable Name",
            [
                self._artist("uuid-a", "Something Else", score=40),
                self._artist("uuid-b", "Another Thing", score=90),
            ],
        )
        self.assertEqual(rid, "uuid-b")

    def test_score_as_string_is_coerced(self):
        """MB has historically returned score as a string; must not crash."""
        rid = self._resolve(
            "Mismatch",
            [
                self._artist("uuid-a", "X", score="55"),
                self._artist("uuid-b", "Y", score="80"),
            ],
        )
        self.assertEqual(rid, "uuid-b")


class ClassifyTest(unittest.TestCase):
    """_classify prefers a recognised secondary type over the primary."""

    def test_secondary_type_wins(self):
        rg = {"primary-type": "Album", "secondary-types": ["Compilation"]}
        self.assertEqual(MusicBrainzClient._classify(rg), "Compilation")

    def test_primary_type_when_no_secondary(self):
        rg = {"primary-type": "Album", "secondary-types": []}
        self.assertEqual(MusicBrainzClient._classify(rg), "Album")

    def test_unknown_primary_is_other(self):
        self.assertEqual(MusicBrainzClient._classify({"primary-type": "Mystery"}), "Other")


class ListAlbumsParseTest(unittest.TestCase):
    def test_parses_and_paginates(self):
        client = _make_client()
        page1 = {
            "release-group-count": 2,
            "release-groups": [
                {"id": "rg1", "title": "First", "primary-type": "Album",
                 "first-release-date": "1994-08-22"},
            ],
        }
        page2 = {
            "release-group-count": 2,
            "release-groups": [
                {"id": "rg2", "title": "Second", "primary-type": "EP",
                 "first-release-date": "1700"},  # out-of-range year -> None
            ],
        }
        with patch.object(client, "get", side_effect=[page1, page2]):
            albums = list(client.list_albums("artist-uuid"))
        self.assertEqual([a.title for a in albums], ["First", "Second"])
        self.assertEqual(albums[0].year, 1994)
        self.assertEqual(albums[0].source_album_id, "rg1")
        self.assertEqual(albums[1].release_type, "EP")
        self.assertIsNone(albums[1].year)


class FetchTracksTest(unittest.TestCase):
    def test_picks_earliest_official_and_parses_media(self):
        client = _make_client()
        rg_body = {"releases": [
            {"id": "rel-late", "status": "Official", "date": "2010"},
            {"id": "rel-early", "status": "Official", "date": "1994"},
        ]}
        rel_body = {"media": [
            {"position": 1, "tracks": [
                {"position": 1, "title": "Mysterons"},
                {"position": 2, "recording": {"title": "Sour Times"}},  # title via recording
            ]},
            {"position": 2, "tracks": [
                {"position": 1, "title": "Disc2"},
            ]},
        ]}
        captured = []

        def fake_get(path, params=None):
            captured.append(path)
            return rg_body if path.startswith("/release-group/") else rel_body

        with patch.object(client, "get", side_effect=fake_get):
            tracks = client.fetch_tracks("rg-id")

        # The earliest Official release (1994) was chosen.
        self.assertIn("/release/rel-early", captured[1])
        self.assertEqual(len(tracks), 3)
        self.assertEqual(tracks[1].title, "Sour Times")  # from recording fallback
        self.assertEqual(tracks[2].medium_number, 2)

    def test_none_when_rg_missing(self):
        client = _make_client()
        with patch.object(client, "get", return_value=None):
            self.assertIsNone(client.fetch_tracks("rg"))

    def test_none_when_no_releases(self):
        client = _make_client()
        with patch.object(client, "get", return_value={"releases": []}):
            self.assertIsNone(client.fetch_tracks("rg"))

    def test_falls_through_a_release_with_no_media(self):
        # MB routinely carries a release whose media list is empty while a
        # sibling in the same group has the full tracklist. Taking only the
        # best-ranked release and giving up left the album with no tracks
        # forever, which kept its artist from ever stamping synced_at.
        # Real case: release group 013fdcb2 ('Musica Poetica'), whose first
        # 1976 Official release has media=[] and whose sibling has 136 tracks.
        client = _make_client()
        rg_body = {"releases": [
            {"id": "rel-empty", "status": "Official", "date": "1976"},
            {"id": "rel-full", "status": "Official", "date": "1976"},
        ]}
        bodies = {
            "/release/rel-empty": {"media": []},
            "/release/rel-full": {"media": [
                {"position": 1, "tracks": [{"position": 1, "title": "Real"}]},
            ]},
        }
        captured = []

        def fake_get(path, params=None):
            captured.append(path)
            if path.startswith("/release-group/"):
                return rg_body
            return bodies[path]

        with patch.object(client, "get", side_effect=fake_get):
            tracks = client.fetch_tracks("rg-id")

        self.assertEqual([t.title for t in tracks], ["Real"])
        self.assertIn("/release/rel-empty", captured)
        self.assertIn("/release/rel-full", captured)

    def test_release_fetch_failure_tries_the_next_release(self):
        client = _make_client()
        rg_body = {"releases": [
            {"id": "a", "status": "Official", "date": "1990"},
            {"id": "b", "status": "Official", "date": "1991"},
        ]}

        def fake_get(path, params=None):
            if path.startswith("/release-group/"):
                return rg_body
            if path == "/release/a":
                return None  # transport failure
            return {"media": [
                {"position": 1, "tracks": [{"position": 1, "title": "B1"}]},
            ]}

        with patch.object(client, "get", side_effect=fake_get):
            tracks = client.fetch_tracks("rg-id")
        self.assertEqual([t.title for t in tracks], ["B1"])

    def test_release_attempts_are_bounded(self):
        # A release group can carry dozens of empty releases; at MB's 1 req/s
        # floor, trying them all would stall the whole sync on one album.
        client = _make_client()
        rg_body = {"releases": [
            {"id": f"r{i}", "status": "Official", "date": "1990"}
            for i in range(20)
        ]}
        calls = []

        def fake_get(path, params=None):
            calls.append(path)
            if path.startswith("/release-group/"):
                return rg_body
            return {"media": []}

        with patch.object(client, "get", side_effect=fake_get):
            self.assertIsNone(client.fetch_tracks("rg-id"))
        release_calls = [c for c in calls if c.startswith("/release/")]
        self.assertEqual(len(release_calls), musicbrainz._MAX_RELEASE_ATTEMPTS)

    def test_still_prefers_the_earliest_official(self):
        # The fall-through must not change which release wins when the best
        # one does have media — reissue bonus tracks stay excluded.
        client = _make_client()
        rg_body = {"releases": [
            {"id": "late", "status": "Official", "date": "2010"},
            {"id": "early", "status": "Official", "date": "1994"},
        ]}
        captured = []

        def fake_get(path, params=None):
            captured.append(path)
            if path.startswith("/release-group/"):
                return rg_body
            return {"media": [
                {"position": 1, "tracks": [{"position": 1, "title": "T"}]},
            ]}

        with patch.object(client, "get", side_effect=fake_get):
            client.fetch_tracks("rg-id")
        self.assertEqual(captured[1], "/release/early")
        self.assertEqual(len(captured), 2)  # no needless second release fetch


class SearchArtistCandidatesTest(unittest.TestCase):
    """The ambiguity signal behind the MB resolution guard.

    resolve_artist collapses several exact-name entities to whichever scores
    highest, silently. MusicBrainz deliberately holds distinct entities of the
    same name, so this exposes the whole ranked list with the exact-match
    verdict attached — the same single request resolve_artist already makes,
    so detecting ambiguity costs nothing.
    """

    def _candidates(self, name, artists):
        client = _make_client()
        with patch.object(client, "get", return_value={"artists": artists}):
            return client.search_artist_candidates(name)

    @staticmethod
    def _artist(uuid, name, score=0, disambiguation=None):
        a = {"id": uuid, "name": name, "score": score}
        if disambiguation is not None:
            a["disambiguation"] = disambiguation
        return a

    def test_the_ambiguous_case_returns_both_entities(self):
        # Two real "Culture Shock" artists. This is the case the whole plan
        # exists for, and resolve_artist reports only the punk band.
        out = self._candidates("Culture Shock", [
            self._artist("punk-uuid", "Culture Shock", 100,
                         "ex Subhumans, UK punk band"),
            self._artist("dnb-uuid", "Culture Shock", 90,
                         "Drum & Bass Producer, James Pountney"),
        ])
        self.assertEqual([c["mb_id"] for c in out], ["punk-uuid", "dnb-uuid"])
        self.assertTrue(all(c["exact"] for c in out))
        self.assertEqual(out[1]["disambiguation"],
                         "Drum & Bass Producer, James Pountney")

    def test_near_matches_are_returned_but_not_marked_exact(self):
        # The caller needs the whole ranked list in ONE request: with no
        # exact match it falls back to the best-scoring hit, exactly as
        # resolve_artist does. Dropping the near matches here would force a
        # second search and blow the call budget.
        out = self._candidates("Culture Shock", [
            self._artist("other-uuid", "Culture Shocked", 95),
            self._artist("exact-uuid", "Culture Shock", 80),
        ])
        self.assertEqual([c["exact"] for c in out], [False, True])

    def test_exactness_uses_the_same_folding_as_resolve_artist(self):
        # normalize_title, not .lower() — curly quotes, accents, punctuation.
        out = self._candidates("Rag’n’Bone Man", [
            self._artist("uuid-rag", "Rag'n'Bone Man", 100),
        ])
        self.assertTrue(out[0]["exact"])

    def test_sorted_by_score_descending(self):
        out = self._candidates("X", [
            self._artist("low", "X", 10),
            self._artist("high", "X", 99),
            self._artist("mid", "X", 50),
        ])
        self.assertEqual([c["mb_id"] for c in out], ["high", "mid", "low"])

    def test_score_as_string_is_coerced(self):
        # MB has historically returned score as a string; sorting must not
        # crash or compare lexically ("9" > "80").
        out = self._candidates("X", [
            self._artist("a", "X", "9"),
            self._artist("b", "X", "80"),
        ])
        self.assertEqual([c["mb_id"] for c in out], ["b", "a"])

    def test_entries_without_an_id_are_dropped(self):
        out = self._candidates("X", [
            {"name": "X", "score": 100},
            self._artist("real", "X", 50),
        ])
        self.assertEqual([c["mb_id"] for c in out], ["real"])

    def test_missing_disambiguation_is_an_empty_string(self):
        # It is rendered straight into a log line and an operator-facing
        # report, so None would surface as the word "None".
        out = self._candidates("X", [self._artist("a", "X", 10)])
        self.assertEqual(out[0]["disambiguation"], "")

    def test_empty_and_failed_searches_return_no_candidates(self):
        self.assertEqual(self._candidates("Nobody", []), [])
        client = _make_client()
        with patch.object(client, "get", return_value=None):
            self.assertEqual(client.search_artist_candidates("Nobody"), [])

    def test_one_request_per_call(self):
        client = _make_client()
        with patch.object(client, "get", return_value={"artists": []}) as g:
            client.search_artist_candidates("X")
        self.assertEqual(g.call_count, 1)


class ReleaseGroupTitlesTest(unittest.TestCase):
    """A bounded probe, deliberately unlike list_albums.

    list_albums paginates to completion and RAISES on failure, because a
    truncated discography written to the database is data loss. This is
    evidence-gathering for a decision that is refused without it, so a
    failure is missing evidence, not a broken sync — and one page is enough
    to test catalogue overlap.
    """

    def _body(self, titles, count=None):
        return {
            "release-group-count": len(titles) if count is None else count,
            "release-group-offset": 0,
            "release-groups": [{"id": f"rg-{i}", "title": t}
                               for i, t in enumerate(titles)],
        }

    def test_returns_normalized_titles(self):
        client = _make_client()
        with patch.object(client, "get",
                          return_value=self._body(["Sequence", "Café Tacuba"])):
            out = client.release_group_titles("mb-1")
        # normalize_title folds case and accents, so the caller can compare
        # against an anchor catalogue folded the same way.
        self.assertEqual(out, {"sequence", "cafe tacuba"})

    def test_does_not_paginate_even_when_more_pages_exist(self):
        # THE budget guarantee. list_albums would walk all 900 here; an
        # ambiguous add probes several candidates, so paginating would turn
        # a 3-second decision into minutes at MB's 1 req/sec floor.
        client = _make_client()
        body = self._body(["One", "Two"], count=900)
        with patch.object(client, "get", return_value=body) as g:
            out = client.release_group_titles("mb-1")
        self.assertEqual(g.call_count, 1)
        self.assertEqual(out, {"one", "two"})

    def test_transport_failure_is_an_empty_set_not_a_raise(self):
        client = _make_client()
        with patch.object(client, "get", return_value=None):
            self.assertEqual(client.release_group_titles("mb-1"), set())

    def test_missing_release_group_count_does_not_raise(self):
        # list_albums raises here on purpose. This must not: it never writes
        # anything, so a malformed page costs a refusal, not corruption.
        client = _make_client()
        with patch.object(client, "get",
                          return_value={"release-groups":
                                        [{"id": "rg", "title": "One"}]}):
            self.assertEqual(client.release_group_titles("mb-1"), {"one"})

    def test_blank_and_missing_titles_are_dropped(self):
        # normalize_title empties symbol-only titles ("+", "( )"), and an
        # empty string would match another empty string and count as
        # evidence of overlap that does not exist.
        client = _make_client()
        body = {"release-groups": [
            {"id": "a", "title": "Real"},
            {"id": "b", "title": ""},
            {"id": "c"},
            {"id": "d", "title": "+++"},
        ]}
        with patch.object(client, "get", return_value=body):
            self.assertEqual(client.release_group_titles("mb-1"), {"real"})

    def test_limit_is_passed_through_to_the_request(self):
        client = _make_client()
        with patch.object(client, "get", return_value=self._body([])) as g:
            client.release_group_titles("mb-1", limit=25)
        self.assertEqual(g.call_args.kwargs["params"]["limit"], 25)
        self.assertEqual(g.call_args.kwargs["params"]["artist"], "mb-1")


class ReleaseGroupCountTest(unittest.TestCase):
    """Catalogue size, for telling a real artist from a namesake that shares
    nothing but the name. One request, and the TOTAL rather than a page."""

    def test_reads_the_total_not_the_page(self):
        # The whole reason this is not len(release_group_titles(...)): that
        # would cap at the page size, and an artist with 1042 release groups
        # and one with 100 would both come back as 100 — exactly the
        # comparison this exists to make.
        client = _make_client()
        body = {"release-group-count": 1042, "release-group-offset": 0,
                "release-groups": [{"id": "rg-1", "title": "One"}]}
        with patch.object(client, "get", return_value=body) as g:
            self.assertEqual(client.release_group_count("mb-1"), 1042)
        self.assertEqual(g.call_count, 1)
        # limit=1: the count is a header field, so the page is pure waste.
        self.assertEqual(g.call_args.kwargs["params"]["limit"], 1)
        self.assertEqual(g.call_args.kwargs["params"]["artist"], "mb-1")

    def test_transport_failure_is_zero_not_a_raise(self):
        client = _make_client()
        with patch.object(client, "get", return_value=None):
            self.assertEqual(client.release_group_count("mb-1"), 0)

    def test_an_exception_is_zero_not_a_raise(self):
        client = _make_client()
        with patch.object(client, "get", side_effect=RuntimeError("boom")):
            self.assertEqual(client.release_group_count("mb-1"), 0)

    def test_missing_or_junk_count_is_zero(self):
        client = _make_client()
        for body in ({}, {"release-group-count": None},
                     {"release-group-count": "lots"},
                     {"release-group-count": -5}):
            with self.subTest(body=body):
                with patch.object(client, "get", return_value=body):
                    self.assertEqual(client.release_group_count("mb-1"), 0)

    def test_a_string_count_is_coerced(self):
        # MB has historically returned numeric fields as strings; `score` on
        # the artist search still does.
        client = _make_client()
        with patch.object(client, "get",
                          return_value={"release-group-count": "42"}):
            self.assertEqual(client.release_group_count("mb-1"), 42)


if __name__ == "__main__":
    unittest.main()
