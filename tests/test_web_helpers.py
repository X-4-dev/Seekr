"""Tests for the pure helpers in web.py — the album sort/filter logic and
the CSRF / config predicates. The Jinja-rendering route handlers need a
full Request + template stack and are out of scope here; this covers the
decision logic those routes delegate to."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import matching
import web
from db import Database


class PrepareAlbumsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()
        self.aid, _ = self.db.add_artist(
            source="discogs", source_artist_id="1", name="A", monitor_mode="all",
        )
        self.db.upsert_albums(self.aid, [
            self._rec("Beta", 2001, "Album"),
            self._rec("Alpha", 2000, "EP"),
            self._rec("NoYear", None, "Album"),
        ])
        rows = self.db.get_albums_for_artist(self.aid)
        # Own one so the owned/missing filters have something to split on.
        owned_id = next(r["id"] for r in rows if r["title"] == "Beta")
        self.db.set_owned(owned_id, True)

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    @staticmethod
    def _rec(title, year, rtype):
        return {
            "title": title, "year": year, "thumb": None, "release_type": rtype,
            "source": "discogs", "source_priority": 0, "discogs_master_id": 1,
            "mb_release_group_id": None, "deezer_album_id": None,
        }

    def _titles(self, **kw):
        params = dict(sort="year", direction="asc", owned="all")
        params.update(kw)
        return [a["title"]
                for a in web._prepare_albums(self.db, self.aid, **params).albums]

    def test_year_sort_puts_null_year_last(self):
        self.assertEqual(self._titles(sort="year"), ["Alpha", "Beta", "NoYear"])

    def test_title_sort(self):
        self.assertEqual(
            self._titles(sort="title"), ["Alpha", "Beta", "NoYear"],
        )

    def test_descending_direction(self):
        self.assertEqual(
            self._titles(sort="title", direction="desc"),
            ["NoYear", "Beta", "Alpha"],
        )

    def test_owned_filter(self):
        self.assertEqual(self._titles(owned="owned"), ["Beta"])

    def test_missing_filter(self):
        self.assertEqual(set(self._titles(owned="missing")), {"Alpha", "NoYear"})

    def test_release_type_filter(self):
        self.assertEqual(set(self._titles(rtype="Album")), {"Beta", "NoYear"})
        self.assertEqual(self._titles(rtype="EP"), ["Alpha"])

    def test_release_type_filter_combines_with_owned(self):
        self.assertEqual(self._titles(owned="missing", rtype="Album"), ["NoYear"])

    def test_release_types_offered_in_canonical_order(self):
        # Album precedes EP in the canonical order regardless of insertion.
        page = web._prepare_albums(
            self.db, self.aid, sort="year", direction="asc", owned="all",
        )
        self.assertEqual(page.release_types, ["Album", "EP"])

    def test_unknown_release_type_falls_back_to_all(self):
        # A type the artist has no releases of is ignored, not an empty table.
        page = web._prepare_albums(
            self.db, self.aid, sort="year", direction="asc", owned="all",
            rtype="Soundtrack",
        )
        self.assertEqual(page.rtype, "all")
        self.assertEqual(len(page.albums), 3)

    def test_invalid_params_normalised(self):
        page = web._prepare_albums(
            self.db, self.aid, sort="bogus", direction="sideways", owned="weird",
            rtype="weird",
        )
        self.assertEqual(
            (page.sort, page.direction, page.owned, page.rtype),
            ("year", "asc", "all", "all"),
        )


class CsrfHelperTest(unittest.TestCase):
    @staticmethod
    def _req(session=None, headers=None):
        return SimpleNamespace(
            session=session or {},
            headers=headers or {},
        )

    def test_value_ok_matches_session_token(self):
        req = self._req(session={"csrf": "tok"})
        self.assertTrue(web._csrf_value_ok(req, "tok"))

    def test_value_rejects_mismatch(self):
        req = self._req(session={"csrf": "tok"})
        self.assertFalse(web._csrf_value_ok(req, "other"))

    def test_value_rejects_when_no_session_token(self):
        req = self._req(session={})
        self.assertFalse(web._csrf_value_ok(req, "anything"))

    def test_header_ok_reads_header(self):
        req = self._req(session={"csrf": "tok"}, headers={"X-CSRF-Token": "tok"})
        self.assertTrue(web._csrf_header_ok(req))

    def test_ctx_includes_csrf(self):
        req = self._req(session={"csrf": "tok"})
        ctx = web._ctx(req, extra="value")
        self.assertEqual(ctx["csrf"], "tok")
        self.assertEqual(ctx["extra"], "value")


class ConfigPredicateTest(unittest.TestCase):
    def test_ui_enabled_tracks_user_count(self):
        class _Db:
            def __init__(self, n):
                self._n = n

            def count_users(self):
                return self._n

        self.assertFalse(web._ui_enabled(_Db(0)))
        self.assertTrue(web._ui_enabled(_Db(1)))


class ClientIpTest(unittest.TestCase):
    @staticmethod
    def _req(headers=None, host="9.9.9.9"):
        return SimpleNamespace(
            headers=headers or {},
            client=SimpleNamespace(host=host) if host else None,
        )

    def test_prefers_leftmost_forwarded_for(self):
        # Caddy appends; the original client is the first hop.
        req = self._req(headers={"x-forwarded-for": "1.2.3.4, 10.0.0.1"})
        self.assertEqual(web._client_ip(req), "1.2.3.4")

    def test_falls_back_to_peer_without_header(self):
        self.assertEqual(web._client_ip(self._req()), "9.9.9.9")

    def test_empty_when_no_header_and_no_client(self):
        self.assertEqual(web._client_ip(self._req(host=None)), "")


class UserAgentTest(unittest.TestCase):
    def test_truncates_to_cap(self):
        req = SimpleNamespace(headers={"user-agent": "x" * 1000})
        self.assertEqual(len(web._user_agent(req)), web._USER_AGENT_MAX)

    def test_missing_is_empty(self):
        self.assertEqual(web._user_agent(SimpleNamespace(headers={})), "")


class CountingStreamTest(unittest.TestCase):
    """_counting_stream tallies delivered bytes and reports the final
    disposition exactly once, without ever breaking the response."""

    def test_completed_reports_total_bytes(self):
        seen = []
        out = list(web._counting_stream(
            iter([b"ab", b"cde"]), lambda n, s, _t: seen.append((n, s))))
        self.assertEqual(out, [b"ab", b"cde"])
        self.assertEqual(seen, [(5, "completed")])

    def test_aborted_on_early_close(self):
        seen = []
        gen = web._counting_stream(
            iter([b"ab", b"cde"]), lambda n, s, _t: seen.append((n, s)))
        self.assertEqual(next(gen), b"ab")
        gen.close()  # mimics a client disconnect (GeneratorExit)
        # Aborted accounting is deferred to the stream-log writer thread.
        self.assertTrue(web._flush_stream_logs(timeout=5))
        self.assertEqual(seen, [(2, "aborted")])

    def test_error_status_and_propagates(self):
        seen = []

        def boom():
            yield b"ab"
            raise ValueError("boom")

        with self.assertRaises(ValueError):
            list(web._counting_stream(
                boom(), lambda n, s, _t: seen.append((n, s))))
        self.assertEqual(seen, [(2, "error")])

    def test_on_done_failure_does_not_break_stream(self):
        def boom(_n, _s, _t):
            raise RuntimeError("logging blew up")

        out = list(web._counting_stream(iter([b"x"]), boom))
        self.assertEqual(out, [b"x"])  # response unaffected


class PrepareAlbumsPagingTest(unittest.TestCase):
    """_prepare_albums — the title filter and the offset/limit slice that let
    a 2,125-release discography render a page at a time.

    A fake db here rather than a real one: these cases are about the slicing
    and filtering arithmetic over a known list, and building 10+ albums through
    upsert_albums would obscure that.
    """

    class _FakeDb:
        def __init__(self, albums):
            self._albums = albums

        def get_albums_for_artist(self, artist_id, *, owned_only=False):
            albums = list(self._albums)
            return [a for a in albums if a["owned"]] if owned_only else albums

    def _db(self, titles):
        return self._FakeDb([
            {"id": i, "title": t, "year": 2000 + i, "owned": 0,
             "release_type": "Album", "path": None}
            for i, t in enumerate(titles)
        ])

    def _call(self, db, **kw):
        params = dict(sort="year", direction="asc", owned="all")
        params.update(kw)
        return web._prepare_albums(db, 1, **params)

    def test_returns_total_and_has_more(self):
        p = self._call(self._db([f"Album {i}" for i in range(10)]), limit=4)
        self.assertEqual(len(p.albums), 4)
        self.assertEqual(p.total, 10)
        self.assertTrue(p.has_more)

    def test_offset_slices_further_in(self):
        p = self._call(self._db([f"Album {i}" for i in range(10)]),
                       offset=8, limit=4)
        self.assertEqual([a["title"] for a in p.albums],
                         ["Album 8", "Album 9"])

    def test_last_page_reports_no_more(self):
        p = self._call(self._db([f"Album {i}" for i in range(10)]),
                       offset=8, limit=4)
        self.assertFalse(p.has_more)

    def test_offset_past_the_end_is_empty_not_an_error(self):
        p = self._call(self._db([f"Album {i}" for i in range(3)]),
                       offset=99, limit=4)
        self.assertEqual(p.albums, [])
        self.assertFalse(p.has_more)
        self.assertEqual(p.total, 3)

    def test_negative_offset_is_clamped(self):
        p = self._call(self._db([f"Album {i}" for i in range(5)]),
                       offset=-3, limit=2)
        self.assertEqual([a["title"] for a in p.albums], ["Album 0", "Album 1"])

    def test_no_limit_returns_everything(self):
        p = self._call(self._db([f"Album {i}" for i in range(10)]))
        self.assertEqual(len(p.albums), 10)
        self.assertEqual(p.total, 10)
        self.assertFalse(p.has_more)

    def test_title_filter_is_case_insensitive_substring(self):
        p = self._call(self._db(["Kid A", "OK Computer", "Amnesiac"]), q="COMP")
        self.assertEqual([a["title"] for a in p.albums], ["OK Computer"])

    def test_title_filter_narrows_the_total(self):
        p = self._call(self._db(["Kid A", "OK Computer", "Amnesiac"]), q="kid")
        self.assertEqual(p.total, 1)

    def test_title_filter_composes_with_paging(self):
        titles = [f"Live {i}" for i in range(5)] + [f"Studio {i}" for i in range(5)]
        p = self._call(self._db(titles), q="live", limit=2)
        self.assertEqual(len(p.albums), 2)
        self.assertEqual(p.total, 5)
        self.assertTrue(p.has_more)

    def test_blank_title_filter_is_no_filter(self):
        p = self._call(self._db(["Kid A", "OK Computer"]), q="   ")
        self.assertEqual(p.total, 2)

    def test_release_types_survive_the_title_filter(self):
        # The type dropdown's options must stay stable regardless of the active
        # text filter, or filtering empties the menu you filter with.
        p = self._call(self._db(["Kid A", "OK Computer"]), q="zzz")
        self.assertEqual(p.release_types, ["Album"])
        self.assertEqual(p.total, 0)


class DisplayNameTest(unittest.TestCase):
    """The collection's bucket folders carry a leading sort marker on disk;
    the UI prints the plain name. The table lives in matching so db can key
    the listing's sort index off the same entries — see
    migrations.ARTIST_ORDER_KEY."""

    def test_bucket_marker_is_dropped(self):
        self.assertEqual(matching.display_name("#Compilations"), "Compilations")

    def test_match_is_case_and_punctuation_insensitive(self):
        # Keyed on the normalize_title fold, the same one normalized_name
        # stores — so the rail, the sort and the printed name can't disagree.
        self.assertEqual(matching.display_name(" #COMPILATIONS "),
                         "Compilations")


class InitialTest(unittest.TestCase):
    """The drawer divider buckets on the fold, not the raw first character,
    so it names the same letter the rail filters and the listing sorts by."""

    def setUp(self):
        self.initial = web.templates.env.filters["initial"]

    def test_plain_name(self):
        self.assertEqual(self.initial("Radiohead"), "R")

    def test_accents_fold_to_the_base_letter(self):
        # Was '#', while the rail and the sort both said A.
        self.assertEqual(self.initial("Ágætis"), "A")
        self.assertEqual(self.initial("Björk"), "B")

    def test_leading_punctuation_is_stripped(self):
        self.assertEqual(self.initial("...And You Will Know Us"), "A")
        self.assertEqual(self.initial("#Compilations"), "C")

    def test_names_that_fold_to_a_non_letter_stay_in_the_hash_bucket(self):
        for name in ("#1 Dads", "2Pac", "東京", "!!!", "", None):
            self.assertEqual(self.initial(name), "#", name)

    def test_ordinary_name_is_untouched(self):
        self.assertEqual(matching.display_name("Radiohead"), "Radiohead")

    def test_a_real_hash_name_keeps_its_hash(self):
        # Not a general leading-'#' strip: '#1 Dads' is an actual band.
        self.assertEqual(matching.display_name("#1 Dads"), "#1 Dads")

    def test_missing_name_passes_through(self):
        self.assertIsNone(matching.display_name(None))
        self.assertEqual(matching.display_name(""), "")

    def test_registered_as_a_template_filter(self):
        self.assertIs(web.templates.env.filters["display_name"],
                      matching.display_name)

if __name__ == "__main__":
    unittest.main()
