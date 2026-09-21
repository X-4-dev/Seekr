"""The identity page: what the gate refused, disputed, quarantined, dropped.

Two things are being pinned here, and only one of them is the rendering.

The other is that the page stays READ-ONLY. m027 and m028 both refuse a
status/dismissed_at/assignee column because a finding that grows an actionable
column has become the review list R18 forbids -- and a page is just as capable
of growing one as a table is. `test_page_offers_no_verb` is the guard: it fails
the moment someone puts a form or a button on this page, which is exactly when
somebody should be made to argue for it.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import main
import web
import webauth
from db import Database

try:
    from starlette.testclient import TestClient
    _HAS_TESTCLIENT = True
except ImportError:                                   # pragma: no cover
    _HAS_TESTCLIENT = False


def _album(title, **kw):
    rec = {
        "title": title, "year": 2000, "thumb": None, "release_type": "Album",
        "source": "deezer", "source_priority": 3,
        "discogs_master_id": None, "mb_release_group_id": None,
        "deezer_album_id": None,
    }
    rec.update(kw)
    return rec


@unittest.skipUnless(_HAS_TESTCLIENT, "httpx/TestClient not installed")
class _Fixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()

        self._saved = {
            "db": main.db,
            "state_db": getattr(main.app.state, "db", None),
            "api_key": main.SEEKR_API_KEY,
        }
        main.db = self.db
        main.app.state.db = self.db
        main.SEEKR_API_KEY = "test-key"

        web._login_throttle = webauth.LoginThrottle()
        self.client = TestClient(main.app)
        self.client.__enter__()
        # Session cookies are Secure, so the TestClient only replays them
        # over https.
        self.client.base_url = "https://testserver"

        self.db.create_user(
            "admin", webauth.hash_password("adminpass1"), "admin", "Admin")
        self.db.create_user(
            "dl", webauth.hash_password("dlpass1234"), "downloader", "Downie")

    def tearDown(self):
        self.client.__exit__(None, None, None)
        main.db = self._saved["db"]
        main.app.state.db = self._saved["state_db"]
        main.SEEKR_API_KEY = self._saved["api_key"]
        self.db.close()
        self._tmp.cleanup()

    def _login(self, username="admin", password="adminpass1"):
        r = self.client.post(
            "/login",
            data={"username": username, "password": password},
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 303)

    def _get(self):
        r = self.client.get("/ui/identity")
        self.assertEqual(r.status_code, 200)
        return r.text

    def _content(self):
        """Just this page's own <main>, without the chrome.

        base.html carries a logout form, a search box and their buttons on
        every page, so a whole-document scan for "is there a verb here" can
        only ever answer yes. The read-only guard is about what THIS template
        renders.
        """
        body = self._get()
        # Matched on the opening tag's PREFIX, not the whole tag: <main>
        # also carries id="page" now (the boost swap target), and a literal
        # full-tag search breaks on any future attribute too.
        start = body.index('<main class="container"')
        return body[start:body.index("</main>", start)]


class IdentityPageAccessTest(_Fixture):
    def test_admin_can_view(self):
        self._login()
        self.assertIn("Identity", self._get())

    def test_downloader_is_bounced(self):
        self._login("dl", "dlpass1234")
        r = self.client.get("/ui/identity", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("/ui", r.headers["location"])

    def test_anonymous_is_bounced_to_login(self):
        r = self.client.get("/ui/identity", follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertIn("/login", r.headers["location"])


class IdentityPageEmptyStateTest(_Fixture):
    """Nothing is back-filled into any of these tables, so a long-running
    library can legitimately show four zeros. The page has to say why rather
    than look broken -- for most installs this IS the page."""

    def test_renders_with_no_findings_at_all(self):
        self._login()
        body = self._get()
        self.assertIn("No import has been dropped", body)
        self.assertIn("No anchor dispute recorded", body)
        self.assertIn("No proved collision recorded", body)
        self.assertIn("Nothing is quarantined", body)

    def test_explains_that_nothing_is_back_filled(self):
        self._login()
        self.assertIn("Nothing here is back-filled", self._get())


class IdentityPageContentTest(_Fixture):
    def _seed(self):
        aid, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id="mb-1",
            name="Portishead", mb_id="mb-1")
        self.db.upsert_albums(
            aid,
            [_album("Dummy", deezer_album_id="d1"),
             _album("Third", deezer_album_id="d2")],
            source_artist_id="dz-9", origin="sync")
        albums = self.db.get_albums_for_artist(aid)
        self.db.set_owned(albums[0]["id"], True)
        self.db.quarantine_provenance("deezer", "dz-9")
        self.db.record_import_drop(
            name="Unplaceable Name", door="spotify",
            identifiers_tried=["name:Unplaceable Name", "track:Some Song"])
        self.db.record_anchor_dispute(
            name="Disputed", source="deezer", declared="111", proved="222",
            evidence=["isrc:GBAAA0000001", "barcode:5051234"])
        self.db.record_proved_collision(
            name="Collided", column="mb_id", value="mb-1",
            held_by_artist_id=aid, evidence=["isrc:GBBBB0000002"])
        return aid

    def test_drop_row_shows_name_door_and_identifiers(self):
        self._seed()
        self._login()
        body = self._get()
        self.assertIn("Unplaceable Name", body)
        self.assertIn("spotify", body)
        self.assertIn("track:Some Song", body)

    def test_dispute_row_shows_both_ids(self):
        self._seed()
        self._login()
        body = self._get()
        self.assertIn("Disputed", body)
        # Both the id the row was created under and the one proved: showing
        # only the winner would hide which id to distrust.
        self.assertIn("111", body)
        self.assertIn("222", body)

    def test_collision_row_links_to_the_holding_artist(self):
        aid = self._seed()
        self._login()
        body = self._get()
        self.assertIn("Collided", body)
        self.assertIn(f'href="/ui/artists/{aid}"', body)

    def test_quarantine_row_separates_owned_from_unowned(self):
        self._seed()
        self._login()
        body = self._get()
        self.assertIn("dz-9", body)
        self.assertIn("Portishead", body)
        # 2 albums quarantined under the id, exactly 1 of them owned. The
        # owned one re-proves itself from file tags at the next scan; the
        # distinction is the whole reason the column is there.
        rows = self.db.quarantined_provenance_summary()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["albums"], 2)
        self.assertEqual(rows[0]["owned_albums"], 1)

    def test_overview_counts_every_category(self):
        self._seed()
        overview = self.db.identity_overview()
        self.assertEqual(overview["import_drops"], 1)
        self.assertEqual(overview["anchor_disputes"], 1)
        self.assertEqual(overview["proved_collisions"], 1)
        self.assertEqual(overview["quarantined_albums"], 2)
        self.assertEqual(overview["quarantined_ids"], 1)

    def test_overview_is_not_the_capped_list_length(self):
        """The lists are capped at 500; the counts must not be. A page that
        derived its total from len(capped_list) would understate the very
        thing it exists to report, and only on the libraries that need it."""
        for i in range(12):
            self.db.record_import_drop(
                name=f"Name {i}", door="lastfm", identifiers_tried=[])
        rows = self.db.import_drop_summary(limit=5)
        self.assertEqual(len(rows), 5)
        self.assertEqual(self.db.identity_overview()["import_drops"], 12)


class QuarantineIndexPlanTest(unittest.TestCase):
    """m031's index is PARTIAL, and a partial index regresses SILENTLY.

    SQLite uses one only where the query's WHERE provably implies the index's,
    so an edit that changes nothing about the RESULTS -- `quarantined` instead
    of `quarantined = 1`, a function around the column, an extra OR -- drops
    every one of these queries back to a full scan of `album_provenance` with
    no error and no failing assertion about row counts.

    That is not a hypothetical cost. Measured on the 2026-08-15 production
    snapshot (2,408,037 provenance rows, 46 of them quarantined), the page
    rendered in 3.1-7.5 SECONDS without this index and 0.6 ms with it. A test
    that only checked the numbers would have passed at both.

    So this asserts the PLAN, against the string db.py actually ships.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "plan.db"))
        self.db.init()

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _plan(self, sql, params=()):
        with self.db._ro() as conn:
            return [r["detail"] for r in
                    conn.execute("EXPLAIN QUERY PLAN " + sql, params)]

    def test_migration_creates_the_partial_index(self):
        with self.db._ro() as conn:
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND "
                "name='idx_album_provenance_quarantined'").fetchone()
        self.assertIsNotNone(row, "m031 did not create the index")
        self.assertIn("WHERE quarantined = 1", row["sql"],
                      "the index stopped being PARTIAL — it now costs every "
                      "provenance write and 2.4M entries of disk")

    def test_summary_uses_the_index(self):
        plan = self._plan(Database._QUARANTINE_SUMMARY_SQL, (500,))
        self.assertIn("idx_album_provenance_quarantined", " | ".join(plan),
                      plan)

    def test_overview_counts_use_the_index(self):
        for sql in (Database._QUARANTINE_COUNT_SQL,
                    Database._QUARANTINE_IDS_SQL):
            with self.subTest(sql=sql.split("FROM")[0].strip()):
                plan = self._plan(sql)
                self.assertIn("idx_album_provenance_quarantined",
                              " | ".join(plan), plan)

    def test_no_quarantine_query_falls_back_to_an_unindexed_scan(self):
        """The failure mode stated positively.

        Note what does NOT count as one: "SCAN album_provenance USING COVERING
        INDEX idx_album_provenance_quarantined" is the GOOD plan -- SQLite says
        SCAN for a full walk of an index too. The regression is a step that
        touches album_provenance with no index at all, so the test looks for a
        step naming the table and lacking "USING".
        """
        for sql, params in ((Database._QUARANTINE_SUMMARY_SQL, (500,)),
                            (Database._QUARANTINE_COUNT_SQL, ()),
                            (Database._QUARANTINE_IDS_SQL, ())):
            with self.subTest(sql=sql.split("FROM")[0].strip()):
                bare = [d for d in self._plan(sql, params)
                        if "album_provenance" in d and "USING" not in d]
                self.assertEqual(
                    bare, [],
                    f"unindexed scan of album_provenance: {bare}")


class IdentityPageIsReadOnlyTest(_Fixture):
    """THE GUARD. This page must never grow a verb.

    m027/m028 refuse an actionable column on the tables; the same rule has to
    hold for the surface over them, because 'a button on a page' is how a log
    becomes a queue without anyone deciding to make one.
    """

    def test_page_offers_no_verb(self):
        self._login()
        body = self._content()
        for markup in ("<form", "<button", "hx-post", "hx-delete", "hx-put"):
            with self.subTest(markup=markup):
                self.assertNotIn(
                    markup, body,
                    f"{markup!r} appeared on /ui/identity. This page is a log, "
                    "not a work queue (R18) — see the module docstring before "
                    "relaxing this.")

    def test_renders_the_assertion_that_pins_it(self):
        self._login()
        self.assertIn(
            "ranks nothing, suggests nothing, and changes nothing",
            self._content())

    def test_does_not_prefill_a_merge(self):
        """A collision is evidence two rows are one artist, and the merge page
        is the remedy -- but pre-filling it is ACTING on the finding, which
        C153 ruled unbuilt. Link to the page, never to a decided merge."""
        aid, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id="mb-x", name="Twin",
            mb_id="mb-x")
        self.db.record_proved_collision(
            name="Twin", column="mb_id", value="mb-x",
            held_by_artist_id=aid, evidence=["isrc:X"])
        self._login()
        body = self._content()
        self.assertIn('href="/ui/merge-split-artists"', body)
        # No query string, no ids: the merge page takes ids the operator types.
        self.assertNotIn("/ui/merge-split-artists?", body)


class IdentityPageEscapingTest(_Fixture):
    """Every string on this page came from outside: an artist name is whatever
    MusicBrainz holds, and `identifiers_tried` is built from a feed's own
    values. Autoescaping is on globally, but a macro is exactly the place it
    quietly stops being (one `|safe` and the page is an injection point), so
    the property is asserted here rather than assumed."""

    _PAYLOAD = '<img src=x onerror=alert(1)>'

    def test_name_is_escaped(self):
        self.db.record_import_drop(
            name=self._PAYLOAD, door="lastfm", identifiers_tried=[])
        self._login()
        body = self._get()
        self.assertNotIn(self._PAYLOAD, body)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", body)

    def test_evidence_is_escaped_through_the_macro(self):
        self.db.record_import_drop(
            name="Harmless", door="lastfm",
            identifiers_tried=[self._PAYLOAD, "name:Harmless"])
        self._login()
        body = self._get()
        self.assertNotIn(self._PAYLOAD, body)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", body)


class IdentityPageGateStateTest(_Fixture):
    def test_warns_when_the_gate_is_off(self):
        self._login()
        with patch("web.settings_catalog.resolve_typed", return_value=False):
            body = self._get()
        self.assertIn("The gate is currently", body)

    def test_no_warning_when_the_gate_is_on(self):
        self._login()
        body = self._get()   # on by default
        self.assertNotIn("The gate is currently", body)


if __name__ == "__main__":       # pragma: no cover
    unittest.main()
