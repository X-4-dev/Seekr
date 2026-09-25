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

import requests

from sources import SourceUnavailable, musicbrainz
from sources import RateLimiter
from sources.lookupcache import clear_all_caches
from sources.musicbrainz import (
    MusicBrainzClient,
    MusicBrainzError,
    artist_detail_parts,
    barcode_variants,
)


_MBID_A = "5b11f4ce-a62d-471e-81fc-a69a8278c7da"


def _make_client() -> MusicBrainzClient:
    return MusicBrainzClient(
        token="", user_agent="seekr-test/1.0 ( test@example.com )",
    )


class _FakeResp:
    def __init__(self, status_code=200, body=None, *, text="", headers=None):
        self.status_code = status_code
        self._body = body if body is not None else {}
        self.text = text
        self.headers = headers or {}

    def json(self):
        return self._body


class _FakeSession:
    def __init__(self, outcomes):
        self._outcomes = list(outcomes)

    def get(self, url, params=None, headers=None, timeout=None):
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def close(self):
        pass


def _client_over_http(outcomes) -> MusicBrainzClient:
    """A client faked at the SESSION, so the HTTP status is the input.

    Patching `get` presupposes the mapping under test: `get` is the lossy
    `get_json`, which is precisely what cannot tell a 404 from a 500.
    """
    client = _make_client()
    client._pool._lanes[0].session = _FakeSession(outcomes)
    # The session is fake but the rate limiter is not: MB ships min_sleep=1.0,
    # so every faked request still slept a real second. Zero it the way
    # test_base_client does -- the throttle has its own tests, and paying it
    # here only measures time.sleep.
    for lane in client._pool._lanes:
        lane.limiter = RateLimiter(min_sleep=0, max_sleep=0)
    return client


class NonexistentArtistTest(unittest.TestCase):
    """An MB artist id that 404s does not exist, and that is an ANSWER.

    `sync._catalogue_titles` abstains from a stage 2b tie whenever a rival's
    catalogue could not be read, and justifies it by asserting that every
    client already yields nothing without raising for "an artist the source
    does not know (... a Discogs/MusicBrainz 404)". MB did not: `get` is the
    lossy `get_json`, and `list_albums` raised on its None.

    MB's browse endpoint really does answer 404 for a well-formed MBID it
    does not hold — verified against the live service, which returns
    `{"error": "Not Found"}` with status 404.
    """

    def test_404_at_offset_zero_yields_nothing_without_raising(self):
        client = _client_over_http([_FakeResp(404, text="Not Found")])
        self.assertEqual(
            list(client.list_albums("00000000-0000-0000-0000-000000000001")),
            [],
        )

    def test_404_partway_through_pagination_still_raises(self):
        """The first page answered, so the artist exists. A 404 after that
        is a truncated read, and yielding what we already have as if it were
        the whole discography is what lets sync stamp synced_at on a partial
        catalogue."""
        first = _FakeResp(200, {
            "release-group-count": 150,
            "release-groups": [
                {"id": f"rg{i}", "title": f"RG{i}", "primary-type": "Album"}
                for i in range(100)
            ],
        })
        client = _client_over_http([first, _FakeResp(404, text="gone")])
        with self.assertRaises(MusicBrainzError):
            list(client.list_albums("artist-uuid"))

    def test_500_still_raises(self):
        client = _client_over_http([_FakeResp(500, text="boom")])
        with self.assertRaises(MusicBrainzError):
            list(client.list_albums("artist-uuid"))

    def test_read_timeout_still_raises(self):
        client = _client_over_http(
            [requests.exceptions.ReadTimeout("slow")])
        with self.assertRaises(MusicBrainzError):
            list(client.list_albums("artist-uuid"))


class ReleaseUrlRelsTest(unittest.TestCase):
    """A5 stage 1c: what Discogs release does one of OUR releases link to?

    `artist_url_rels` asks what an ARTIST links to and is worth one fact per
    artist. This asks what a RELEASE we can name from our own tags links to,
    which is one fact per release -- and that is the whole point, because
    `MIN_CORROBORATION` is 2 and Discogs' only other global key is the
    barcode, which this collection largely lacks.

    A 404 is an answer: MusicBrainz does not hold that release, so no editor
    ever linked it. Only a real outage may raise, for the same reason as
    everywhere else on the identification path.
    """

    def test_extracts_a_discogs_release_id(self):
        body = {"relations": [
            {"url": {"resource": "https://www.discogs.com/release/249504-x"}},
        ]}
        client = _client_over_http([_FakeResp(200, body)])
        self.assertEqual(client.release_url_rels("rel-1"),
                         {"discogs_release_id": 249504,
                          "discogs_master_id": None})

    def test_extracts_a_master_id_separately(self):
        """A master is not a release. Discogs' two id spaces overlap and
        resolve to unrelated records, so conflating them would attribute
        another artist's release."""
        body = {"relations": [
            {"url": {"resource": "https://www.discogs.com/master/1234"}},
        ]}
        client = _client_over_http([_FakeResp(200, body)])
        self.assertEqual(client.release_url_rels("rel-1"),
                         {"discogs_release_id": None,
                          "discogs_master_id": 1234})

    def test_ignores_non_discogs_links(self):
        body = {"relations": [
            {"url": {"resource": "https://www.wikidata.org/wiki/Q1"}},
            {"url": {"resource": "https://open.spotify.com/album/abc"}},
        ]}
        client = _client_over_http([_FakeResp(200, body)])
        self.assertEqual(client.release_url_rels("rel-1"),
                         {"discogs_release_id": None,
                          "discogs_master_id": None})

    def test_404_is_an_answer_not_an_outage(self):
        """MB does not hold that release. No editor linked it, which is a
        real "no" -- and it must not raise, or a missing release would look
        like a source outage and abstain."""
        client = _client_over_http([_FakeResp(404, text="Not Found")])
        self.assertEqual(client.release_url_rels("rel-1"),
                         {"discogs_release_id": None,
                          "discogs_master_id": None})

    def test_500_raises(self):
        client = _client_over_http([_FakeResp(500, text="boom")])
        with self.assertRaises(SourceUnavailable):
            client.release_url_rels("rel-1")

    def test_empty_id_costs_no_request(self):
        client = _client_over_http([])
        self.assertEqual(client.release_url_rels(""),
                         {"discogs_release_id": None,
                          "discogs_master_id": None})


class ListAlbumsFailureTest(unittest.TestCase):
    def test_raises_when_get_returns_none(self):
        """get_strict raises SourceUnavailable on HTTP/transport failure.
        list_albums must surface that as a MusicBrainzError so sync_artist
        refuses to stamp synced_at and the artist is retried on the next
        pass — a 404 is the ONLY status that yields nothing instead."""
        client = _make_client()
        with patch.object(client, "get_strict",
                          side_effect=SourceUnavailable("mb: down")):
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
        with patch.object(client, "get_strict", return_value=empty_body):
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
        with patch.object(client, "get_strict", return_value=body):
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
        with patch.object(client, "get_strict", return_value=body):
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

        with patch.object(client, "get_strict", side_effect=fake_get):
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
        with patch.object(client, "get_strict", side_effect=[page1, page2]):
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


class BarcodeVariantsTest(unittest.TestCase):
    """UPC-12 and EAN-13 are one number with different padding, and real tags
    carry it spaced or zero-stripped. The variant list is deliberately
    identical to the one probe_stage1_endpoints.py used to measure barcode
    reach at 96.7% -- if the shipped list differed, the probe's numbers would
    no longer describe the shipped code.
    """

    def test_ean13_drops_only_its_leading_zero(self):
        self.assertEqual(
            barcode_variants("0075678164125"),
            ["0075678164125", "75678164125"],
        )

    def test_upc12_gains_the_ean13_padding(self):
        self.assertEqual(
            barcode_variants("075678164125"),
            ["075678164125", "0075678164125", "75678164125"],
        )

    def test_short_code_pads_to_both_widths(self):
        self.assertEqual(
            barcode_variants("12345"),
            ["12345", "0000000012345", "000000012345"],
        )

    def test_separators_are_stripped(self):
        """Catalogues store '7 2438 49606 1 4'; the digits are the barcode."""
        self.assertEqual(
            barcode_variants("7 2438 49606 1 4"),
            ["724384960614", "0724384960614"],
        )

    def test_non_numeric_yields_nothing(self):
        """A tag reading 'none' is not a barcode. Returning it would spend a
        request proving that."""
        self.assertEqual(barcode_variants("none"), [])

    def test_empty_yields_nothing(self):
        self.assertEqual(barcode_variants(""), [])
        self.assertEqual(barcode_variants(None), [])

    def test_order_is_stable_and_deduped(self):
        for raw in ("0075678164125", "075678164125", "12345"):
            variants = barcode_variants(raw)
            self.assertEqual(len(variants), len(set(variants)))
            self.assertEqual(variants[0], "".join(c for c in raw if c.isdigit()))


# One recording, credited, as /ws/2/isrc/{isrc}?inc=artist-credits returns it.
# The ISRC identifies a RECORDING, so the credit is the track's -- which is
# why a featured guest can answer here and why Stage 2 is mandatory.
_ISRC_BODY = {
    "isrc": "GBAYE0601498",
    "recordings": [{
        "id": "rec-1",
        "title": "Bitter Sweet Symphony",
        "artist-credit": [{"artist": {"id": "art-1", "name": "The Verve"}}],
    }],
}


class _CacheIsolated(unittest.TestCase):
    """Base for tests of the cached identifier lookups.

    Lookup results are cached process-wide (sources/lookupcache.py), so a
    value cached by one test would be served to the next and the fake `get`
    would never run -- making a test pass while asserting nothing. Clearing
    per test keeps each one honest about the requests it actually makes.
    """

    def setUp(self):
        clear_all_caches()


class ReleaseByIsrcTest(_CacheIsolated):
    """Patches get_json_strict, not get: this route must tell MB's 404 for an
    ISRC it does not hold from an outage."""

    def test_returns_the_credited_artist(self):
        client = _make_client()
        with patch.object(client, "get_json_strict", return_value=_ISRC_BODY):
            self.assertEqual(client.release_by_isrc("GBAYE0601498"), {
                "recording_id": "rec-1",
                "release_id": None,
                "release_group_id": None,
                "artist_id": "art-1",
                "artist_name": "The Verve",
                "title": "Bitter Sweet Symphony",
            })

    def test_unknown_isrc_returns_none(self):
        client = _make_client()
        with patch.object(client, "get_json_strict", return_value=None):
            self.assertIsNone(client.release_by_isrc("ZZZZZ0000000"))

    def test_no_recordings_returns_none(self):
        client = _make_client()
        with patch.object(
            client, "get_json_strict", return_value={"recordings": []}
        ):
            self.assertIsNone(client.release_by_isrc("GBAYE0601498"))

    def test_recording_without_a_credit_returns_none(self):
        """The probe counts a route as answered only when a credit is
        present, because the artist id is the entire payload."""
        client = _make_client()
        body = {"recordings": [{"id": "rec-1", "artist-credit": []}]}
        with patch.object(client, "get_json_strict", return_value=body):
            self.assertIsNone(client.release_by_isrc("GBAYE0601498"))

    def test_outage_propagates(self):
        client = _make_client()
        with patch.object(
            client, "get_json_strict",
            side_effect=SourceUnavailable("musicbrainz: 503"),
        ):
            with self.assertRaises(SourceUnavailable):
                client.release_by_isrc("GBAYE0601498")

    def test_isrc_is_normalized_before_the_request(self):
        client = _make_client()
        seen = {}

        def fake(url, params=None, **kw):
            seen["url"] = url
            return _ISRC_BODY

        with patch.object(client, "get_json_strict", side_effect=fake):
            client.release_by_isrc(" gbaye-0601498 ")
        self.assertTrue(seen["url"].endswith("/isrc/GBAYE0601498"))

    def test_blank_isrc_makes_no_request(self):
        client = _make_client()
        with patch.object(client, "get_json_strict") as strict:
            self.assertIsNone(client.release_by_isrc("  "))
        strict.assert_not_called()


_SEARCH_BODY = {
    "releases": [{
        "id": "rel-9",
        "title": "Mezzanine",
        "release-group": {"id": "rg-9"},
        "artist-credit": [{"artist": {"id": "art-9", "name": "Massive Attack"}}],
    }],
}


class ReleaseByBarcodeTest(_CacheIsolated):
    def test_first_variant_that_answers_wins(self):
        client = _make_client()
        queries = []

        def fake(path, params=None):
            queries.append(params["query"])
            if params["query"] == "barcode:75678164125":
                return _SEARCH_BODY
            return {"releases": []}

        with patch.object(client, "get", side_effect=fake):
            got = client.release_by_barcode("0075678164125")
        self.assertEqual(got["artist_id"], "art-9")
        self.assertEqual(
            queries, ["barcode:0075678164125", "barcode:75678164125"])

    def test_stops_at_the_first_hit(self):
        client = _make_client()
        with patch.object(client, "get", return_value=_SEARCH_BODY) as get:
            client.release_by_barcode("0075678164125")
        self.assertEqual(get.call_count, 1)

    def test_all_variants_miss_returns_none(self):
        client = _make_client()
        with patch.object(client, "get", return_value={"releases": []}):
            self.assertIsNone(client.release_by_barcode("0075678164125"))

    def test_release_without_a_credit_is_not_an_answer(self):
        client = _make_client()
        body = {"releases": [{"id": "rel-9", "title": "X"}]}
        with patch.object(client, "get", return_value=body):
            self.assertIsNone(client.release_by_barcode("0075678164125"))

    def test_search_transport_failure_raises(self):
        """MB's search endpoint has no 404 -- a miss is 200 with an empty
        list. So a None from get() is always an outage, and returning it as
        'not found' would let a 503 become evidence."""
        client = _make_client()
        with patch.object(client, "get", return_value=None):
            with self.assertRaises(SourceUnavailable):
                client.release_by_barcode("0075678164125")

    def test_unusable_barcode_makes_no_request(self):
        client = _make_client()
        with patch.object(client, "get") as get:
            self.assertIsNone(client.release_by_barcode("none"))
        get.assert_not_called()


class ReleaseByCatnoLabelTest(_CacheIsolated):
    def test_quotes_both_terms(self):
        """A catalogue number like 'WAP 300' contains a space; unquoted it
        parses as two Lucene terms and matches the wrong release."""
        client = _make_client()
        seen = {}

        def fake(path, params=None):
            seen["query"] = params["query"]
            return _SEARCH_BODY

        with patch.object(client, "get", side_effect=fake):
            client.release_by_catno_label("WAP 300", "Warp Records")
        self.assertEqual(
            seen["query"], 'catno:"WAP 300" AND label:"Warp Records"')

    def test_escapes_quotes_and_backslashes(self):
        client = _make_client()
        seen = {}

        def fake(path, params=None):
            seen["query"] = params["query"]
            return _SEARCH_BODY

        with patch.object(client, "get", side_effect=fake):
            client.release_by_catno_label('12"' + "\\", "Warp")
        self.assertEqual(
            seen["query"], 'catno:"12\\"\\\\" AND label:"Warp"')


class ArtistQueryEscapingTest(unittest.TestCase):
    """An artist name is embedded in a Lucene phrase. An unescaped quote
    ('"Weird Al" Yankovic') ended the phrase early and garbled the query."""

    def _queries(self, call):
        client = _make_client()
        seen = []

        def fake(path, params=None):
            seen.append(params["query"])
            return {"artists": []}

        with patch.object(client, "get", side_effect=fake):
            call(client)
        return seen

    def test_every_artist_search_escapes_the_name(self):
        name = '"Weird Al" Yankovic'
        want = 'artist:"\\"Weird Al\\" Yankovic"'
        for call in (
            lambda c: c.resolve_artist(name),
            lambda c: c.search_artist_candidates(name),
            lambda c: c.search_artists(name),
        ):
            self.assertEqual(self._queries(call), [want])

    def test_returns_the_normalized_release(self):
        client = _make_client()
        with patch.object(client, "get", return_value=_SEARCH_BODY):
            self.assertEqual(
                client.release_by_catno_label("WAP 300", "Warp"), {
                    "recording_id": None,
                    "release_id": "rel-9",
                    "release_group_id": "rg-9",
                    "artist_id": "art-9",
                    "artist_name": "Massive Attack",
                    "title": "Mezzanine",
                })

    def test_missing_either_term_makes_no_request(self):
        """'001' is thousands of releases across labels, so a catalogue
        number alone is not a key."""
        client = _make_client()
        with patch.object(client, "get") as get:
            self.assertIsNone(client.release_by_catno_label("", "Warp"))
            self.assertIsNone(client.release_by_catno_label("WAP 300", ""))
        get.assert_not_called()

    def test_embedded_quotes_are_escaped(self):
        client = _make_client()
        seen = {}

        def fake(path, params=None):
            seen["query"] = params["query"]
            return {"releases": []}

        with patch.object(client, "get", side_effect=fake):
            client.release_by_catno_label('CAT"1', "Label")
        self.assertIn('\\"', seen["query"])


_URL_RELS_BODY = {
    "id": "art-1",
    "name": "Boards of Canada",
    "relations": [
        {"type": "free streaming",
         "url": {"resource": "https://www.deezer.com/artist/1234"}},
        {"type": "discogs",
         "url": {"resource":
                 "https://www.discogs.com/artist/5678-Boards-Of-Canada"}},
        {"type": "streaming",
         "url": {"resource": "https://open.spotify.com/artist/spot99"}},
        {"type": "wikidata",
         "url": {"resource": "https://www.wikidata.org/wiki/Q123"}},
    ],
}


class ArtistUrlRelsTest(_CacheIsolated):
    """Stage 1b: follow a PROVED MB id to an editor-curated link. Name-free,
    and measured 82.5% Deezer / 90.0% Discogs at n=80."""

    def test_extracts_siblings(self):
        client = _make_client()
        with patch.object(client, "get", return_value=_URL_RELS_BODY):
            self.assertEqual(client.artist_url_rels("art-1"), {
                "deezer_id": 1234,
                "discogs_id": 5678,
                "spotify_id": "spot99",
            })

    def test_locale_segment_is_tolerated(self):
        """MB stores localised links: deezer.com/en/artist/1234."""
        client = _make_client()
        body = {"relations": [
            {"url": {"resource": "https://www.deezer.com/en/artist/1234"}}]}
        with patch.object(client, "get", return_value=body):
            self.assertEqual(client.artist_url_rels("art-1")["deezer_id"], 1234)

    def test_no_links_returns_all_none_not_none(self):
        """An artist with no streaming links is a real answer. Returning None
        would invite the caller to retry an artist that will never have one."""
        client = _make_client()
        with patch.object(client, "get", return_value={"relations": []}):
            self.assertEqual(client.artist_url_rels("art-1"), {
                "deezer_id": None, "discogs_id": None, "spotify_id": None,
            })

    def test_discogs_release_url_is_not_read_as_an_artist(self):
        """discogs.com/release/5678 and discogs.com/artist/5678 are unrelated
        records. Conflating those id spaces binds the wrong row -- the same
        trap main.py's release-group regexes call out."""
        client = _make_client()
        body = {"relations": [
            {"url": {"resource": "https://www.discogs.com/release/5678"}},
            {"url": {"resource": "https://www.discogs.com/master/999"}},
        ]}
        with patch.object(client, "get", return_value=body):
            self.assertIsNone(client.artist_url_rels("art-1")["discogs_id"])

    def test_deezer_album_url_is_not_read_as_an_artist(self):
        client = _make_client()
        body = {"relations": [
            {"url": {"resource": "https://www.deezer.com/album/1234"}}]}
        with patch.object(client, "get", return_value=body):
            self.assertIsNone(client.artist_url_rels("art-1")["deezer_id"])

    def test_first_match_wins_per_source(self):
        client = _make_client()
        body = {"relations": [
            {"url": {"resource": "https://www.deezer.com/artist/111"}},
            {"url": {"resource": "https://www.deezer.com/artist/222"}},
        ]}
        with patch.object(client, "get", return_value=body):
            self.assertEqual(client.artist_url_rels("art-1")["deezer_id"], 111)

    def test_outage_raises_rather_than_reporting_no_links(self):
        """get() returns None on transport failure. Reporting that as "this
        artist has no Deezer link" would refuse a sibling id permanently --
        and Stage 1b is what rescues 5,275 Deezer-less artists."""
        client = _make_client()
        with patch.object(client, "get", return_value=None):
            with self.assertRaises(SourceUnavailable):
                client.artist_url_rels("art-1")

    def test_blank_id_makes_no_request(self):
        client = _make_client()
        with patch.object(client, "get") as get:
            self.assertEqual(client.artist_url_rels(""), {
                "deezer_id": None, "discogs_id": None, "spotify_id": None,
            })
        get.assert_not_called()


class ArtistByUrlTest(_CacheIsolated):
    """The Spotify route: one request turns a Spotify artist id into an
    authoritative MBID with no name involved. Measured 85.7% (n=56) and
    75.3% (n=300) on two real playlists."""

    def test_resolves_a_spotify_artist_url(self):
        client = _make_client()
        body = {"relations": [{"artist": {"id": "art-7", "name": "Four Tet"}}]}
        with patch.object(client, "get_json_strict", return_value=body):
            self.assertEqual(
                client.artist_by_url("https://open.spotify.com/artist/x"),
                {"artist_id": "art-7", "artist_name": "Four Tet"},
            )

    def test_unlinked_url_returns_none(self):
        """MB 404s a URL no editor has linked -- ~25% of a real playlist.
        That is an answer; the track bridge picks those up."""
        client = _make_client()
        with patch.object(client, "get_json_strict", return_value=None):
            self.assertIsNone(
                client.artist_by_url("https://open.spotify.com/artist/x"))

    def test_url_known_but_no_artist_relation_returns_none(self):
        """The probe counts this separately from "no MB url": the resource
        exists but relates to something that is not an artist."""
        client = _make_client()
        body = {"relations": [{"release": {"id": "rel-1"}}]}
        with patch.object(client, "get_json_strict", return_value=body):
            self.assertIsNone(
                client.artist_by_url("https://open.spotify.com/artist/x"))

    def test_sends_resource_and_artist_rels(self):
        client = _make_client()
        seen = {}

        def fake(url, params=None, **kw):
            seen.update({"url": url, "params": params})
            return {"relations": []}

        with patch.object(client, "get_json_strict", side_effect=fake):
            client.artist_by_url("https://open.spotify.com/artist/abc")
        self.assertTrue(seen["url"].endswith("/url"))
        self.assertEqual(
            seen["params"]["resource"], "https://open.spotify.com/artist/abc")
        self.assertEqual(seen["params"]["inc"], "artist-rels")

    def test_blank_url_makes_no_request(self):
        client = _make_client()
        with patch.object(client, "get_json_strict") as strict:
            self.assertIsNone(client.artist_by_url(""))
        strict.assert_not_called()

    def test_outage_propagates(self):
        client = _make_client()
        with patch.object(
            client, "get_json_strict",
            side_effect=SourceUnavailable("musicbrainz: 503"),
        ):
            with self.assertRaises(SourceUnavailable):
                client.artist_by_url("https://open.spotify.com/artist/x")




class TrackDurationTest(unittest.TestCase):
    """MusicBrainz reports `length` in MILLISECONDS.

    That is the one thing to get right here: taken as seconds, every MB
    duration is 1000x too large and agrees with nothing — which is worse
    than having no duration at all, because it looks like data.
    """

    def _release(self, track):
        return {"media": [{"position": 1, "tracks": [track]}]}

    def test_milliseconds_become_seconds(self):
        client = _make_client()
        with patch.object(client, "get", return_value=self._release(
                {"position": 1, "title": "One More Time", "length": 320000})):
            tracks = client._tracks_from_release("rel-1")
        self.assertEqual(tracks[0].duration_s, 320)

    def test_it_rounds_rather_than_truncating(self):
        """MB stores real measured lengths, so 224500 ms is 224.5 s. Rounding
        keeps it within stage 3's tolerance of a source that stores whole
        seconds; truncating biases every comparison one way.

        The exact-half input is pinned deliberately: the stdlib `round` is
        banker's rounding and answers 224 here, so this fails if anyone
        swaps the explicit half-up back for it."""
        client = _make_client()
        with patch.object(client, "get", return_value=self._release(
                {"position": 1, "title": "X", "length": 224500})):
            tracks = client._tracks_from_release("rel-1")
        self.assertEqual(tracks[0].duration_s, 225)

    def test_it_falls_back_to_the_recordings_length(self):
        """A track can carry no length of its own while its recording does."""
        client = _make_client()
        with patch.object(client, "get", return_value=self._release(
                {"position": 1, "title": "X",
                 "recording": {"title": "X", "length": 180000}})):
            tracks = client._tracks_from_release("rel-1")
        self.assertEqual(tracks[0].duration_s, 180)

    def test_no_length_anywhere_is_None(self):
        client = _make_client()
        with patch.object(client, "get", return_value=self._release(
                {"position": 1, "title": "X"})):
            tracks = client._tracks_from_release("rel-1")
        self.assertIsNone(tracks[0].duration_s)

    def test_a_null_length_is_None_not_zero(self):
        """MB sends `"length": null` for a track whose duration is unknown."""
        client = _make_client()
        with patch.object(client, "get", return_value=self._release(
                {"position": 1, "title": "X", "length": None})):
            tracks = client._tracks_from_release("rel-1")
        self.assertIsNone(tracks[0].duration_s)


class ArtistDetailPartsTest(unittest.TestCase):
    def test_type_area_and_disambiguation_in_that_order(self):
        self.assertEqual(
            artist_detail_parts({
                "type": "Group",
                "area": {"name": "United States"},
                "disambiguation": "1980s Seattle grunge band",
            }),
            ["Group", "United States", "1980s Seattle grunge band"],
        )

    def test_missing_and_blank_fields_are_dropped_not_blanked(self):
        # A namesake with no disambiguation must read "Group · GB", never
        # "Group · GB · " — the template joins whatever it is handed.
        self.assertEqual(
            artist_detail_parts({"type": "Group", "area": {"name": "  "},
                                 "disambiguation": None}),
            ["Group"],
        )

    def test_empty_document_is_an_empty_list_never_none(self):
        self.assertEqual(artist_detail_parts({}), [])


class SearchArtistsDetailTest(unittest.TestCase):
    def _search(self, artists):
        client = _make_client()
        with patch.object(client, "get", return_value={"artists": artists}):
            return client.search_artists("nirvana")

    def test_rows_carry_detail_parts(self):
        rows = self._search([{
            "id": _MBID_A, "name": "Nirvana", "score": 100, "type": "Group",
            "area": {"name": "United Kingdom"},
            "disambiguation": "1960s psychedelic band",
        }])
        self.assertEqual(
            rows[0]["detail_parts"],
            ["Group", "United Kingdom", "1960s psychedelic band"],
        )

    def test_a_row_with_nothing_to_say_carries_an_empty_list(self):
        rows = self._search([{"id": _MBID_A, "name": "Nirvana", "score": 100}])
        self.assertEqual(rows[0]["detail_parts"], [])


if __name__ == "__main__":
    unittest.main()
