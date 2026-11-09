"""Tests for main.py route handlers.

The FastAPI routes are plain functions, so we exercise them directly with
main.db / main.sources swapped for a temp DB and a fake source registry.
This covers the request validation, error mapping (HTTPException codes),
and response shapes without needing an HTTP client (httpx/TestClient) —
keeping the suite dependency-free for CI.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import threading
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

import collectioninv
import collectionscan
import main
import sync
from starlette.testclient import TestClient
from db import Database

_MB_RG = "11111111-2222-3333-4444-555555555555"
from sources import RemoteTrack, SourceUnavailable


class _FakeClient:
    """One source client: get() returns a canned body, search/resolve are
    settable, and any of them can be made to raise.

    `get_strict` is modelled on the REAL strict contract rather than aliased
    to `get`, because the difference between the two is the whole point of the
    source-lookup endpoints: a body is an answer, None is "the source holds no
    such record", and SourceUnavailable is "the source did not answer". A fake
    that collapsed the last two would let a 502-vs-404 regression pass.

    Deezer's own not-found is HTTP 200 plus an `error` envelope, so the fake
    reproduces `DeezerClient._answered`: code 800 is a clean miss, any other
    envelope is a fault.
    """

    def __init__(self, *, get_body=None, get_raises=False,
                 search=None, resolve=None):
        self._get_body = get_body
        self._get_raises = get_raises
        self._search = search if search is not None else []
        self._resolve = resolve

    def get(self, path, params=None):
        if self._get_raises:
            raise RuntimeError("boom")
        return self._get_body

    def get_strict(self, path, params=None):
        if self._get_raises:
            raise SourceUnavailable("boom")
        body = self._get_body
        err = (body or {}).get("error") if isinstance(body, dict) else None
        if isinstance(err, dict):
            if err.get("code") == 800:
                return None
            raise SourceUnavailable(str(err))
        return body

    def search_artists(self, q):
        return self._search

    def search_artists_strict(self, q, per_page=10):
        if self._get_raises:
            raise SourceUnavailable("boom")
        return self._search

    def resolve_artist(self, name):
        return self._resolve


class _FakeSources:
    def __init__(self, discogs=None, musicbrainz=None, deezer=None):
        self.discogs = discogs or _FakeClient()
        self.musicbrainz = musicbrainz or _FakeClient()
        self.deezer = deezer or _FakeClient()


class _MainFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Database(str(Path(self._tmp.name) / "test.db"))
        self.db.init()
        self._saved_db = main.db
        self._saved_sources = getattr(main, "sources", None)
        main.db = self.db
        main.sources = _FakeSources()
        # Make sure no prior test left the full-sync lock held.
        if main._full_sync_lock.locked():
            main._full_sync_lock.release()

    def tearDown(self):
        main.db = self._saved_db
        if self._saved_sources is not None:
            main.sources = self._saved_sources
        if main._full_sync_lock.locked():
            main._full_sync_lock.release()
        self.db.close()
        self._tmp.cleanup()

    def _add_artist(self, name="Test", **kw):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id=kw.pop("sid", "1"),
            name=name, **kw,
        )
        return aid


class HealthTest(_MainFixture):
    def test_ok(self):
        self.assertEqual(main.health(), {"status": "ok"})


class SessionSecretTest(unittest.TestCase):
    """_load_or_create_session_secret: explicit env wins; otherwise a secret
    is generated and persisted next to the DB and reused on the next call."""

    def test_explicit_env_wins(self):
        with patch.dict("os.environ", {"SEEKR_SESSION_SECRET": "explicit"}):
            self.assertEqual(main._load_or_create_session_secret(), "explicit")

    def test_generates_and_persists(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "seekr.db")
            with patch.dict(os.environ, {"SEEKR_DB_PATH": db_path}, clear=False):
                os.environ.pop("SEEKR_SESSION_SECRET", None)
                first = main._load_or_create_session_secret()
                second = main._load_or_create_session_secret()
            # resolve() canonicalises the tmp path (Windows short paths etc.),
            # so check the secret file under the same resolved parent the
            # function uses rather than the literal tmp string. Assert inside
            # the with-block, before the tempdir (and the file) are removed.
            secret_path = Path(db_path).resolve().parent / ".seekr_session_secret"
            self.assertTrue(first)
            self.assertEqual(first, second)  # persisted + reused
            self.assertTrue(secret_path.exists())


class ArtistReadTest(_MainFixture):
    def test_list_and_filter(self):
        self._add_artist("Portishead", sid="1")
        self._add_artist("Massive Attack", sid="2")
        self.assertEqual(len(main.list_artists(q=None)), 2)
        filtered = main.list_artists(q="port")
        self.assertEqual([a["name"] for a in filtered], ["Portishead"])

    def test_list_artists_slim_returns_cross_ref_columns_only(self):
        self._add_artist("Portishead", sid="1", discogs_id=11,
                         mb_id="mbid-1", deezer_id=21)
        rows = main.list_artists(q=None, slim=True)
        self.assertEqual(len(rows), 1)
        # Slim carries the identity + cross-ref columns the importers need...
        self.assertEqual(
            rows[0],
            {"id": rows[0]["id"], "name": "Portishead",
             "discogs_id": 11, "mb_id": "mbid-1", "deezer_id": 21},
        )
        # ...and nothing else (no bio/profile, no genres hydration).
        self.assertNotIn("profile", rows[0])
        self.assertNotIn("genres", rows[0])

    def test_get_artist_404(self):
        with self.assertRaises(HTTPException) as cm:
            main.get_artist(999)
        self.assertEqual(cm.exception.status_code, 404)

    def test_get_artist_ok(self):
        aid = self._add_artist()
        self.assertEqual(main.get_artist(aid)["id"], aid)

    def test_search_artists_passthrough(self):
        main.sources = _FakeSources(
            discogs=_FakeClient(search=[{"discogs_id": 1, "name": "X"}]),
        )
        self.assertEqual(main.search_artists("x")[0]["name"], "X")

    def test_disambiguation_suffix_stripped_on_serve(self):
        # The DB keeps the Discogs disambiguation suffix; the JSON API
        # strips it so consumers don't search external services for "(2)".
        aid = self._add_artist("Dubstar (2)", sid="9")
        self.assertEqual(self.db.get_artist(aid)["name"], "Dubstar (2)")
        self.assertEqual(main.get_artist(aid)["name"], "Dubstar")
        self.assertEqual(
            [a["name"] for a in main.list_artists(q=None)], ["Dubstar"]
        )


class AddArtistTest(_MainFixture):
    def setUp(self):
        super().setUp()
        # POST /artists' name-resolution behaviour, which is the gate-OFF
        # path: `SEEKR_PROVE_IDENTITY` is on by default since v2 and skips
        # the name search entirely. Pinned so these keep testing what they
        # were written to test — the fallback an operator can still select.
        self.db.set_setting("config.SEEKR_PROVE_IDENTITY", "0")

    def _body(self, **kw):
        base = dict(source="discogs", source_artist_id="100",
                    name="New", discogs_id=100)
        base.update(kw)
        return main.ArtistAddRequest(**base)

    def test_empty_source_artist_id_400(self):
        with self.assertRaises(HTTPException) as cm:
            main.add_artist(self._body(source_artist_id=""))
        self.assertEqual(cm.exception.status_code, 400)

    def test_duplicate_cross_ref_409(self):
        self._add_artist("Existing", sid="100", discogs_id=100)
        with self.assertRaises(HTTPException) as cm:
            main.add_artist(self._body())
        self.assertEqual(cm.exception.status_code, 409)

    def test_cross_ref_409_still_backfills_and_still_carries_the_artist_id(self):
        # The 409 branch raises before the result dict is read, so the backfill
        # is only ever a side effect here — and the scan's _add_resolved_artist
        # parses artist_id out of this body, so its shape must not drift.
        mb = "aabb1d9f-be12-45b3-a84d-a1fc3e8181fd"
        existing = self._add_artist("DJ Tiësto", sid="6197", discogs_id=6197)
        with self.assertRaises(HTTPException) as cm:
            main.add_artist(self._body(
                source="musicbrainz", source_artist_id=mb, name="Tiësto",
                discogs_id=6197, mb_id=mb))
        self.assertEqual(cm.exception.status_code, 409)
        self.assertEqual(cm.exception.detail["artist_id"], existing)
        self.assertEqual(self.db.get_artist(existing)["mb_id"], mb)

    def test_ok_path_triggers_sync(self):
        # The initial sync now runs inside sync.add_and_sync_artist, so patch
        # sync_artist where it's looked up (the sync module), not on main.
        report = SimpleNamespace(albums_synced=3, tracks_fetched=2,
                                 artist_name="New", errors=[])
        with patch.object(sync, "sync_artist", return_value=report) as sync_mock:
            res = main.add_artist(self._body())
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["albums_synced"], 3)
        sync_mock.assert_called_once()

    def test_rollback_on_sync_failure(self):
        with patch.object(sync, "sync_artist", side_effect=RuntimeError("x")):
            with self.assertRaises(HTTPException) as cm:
                main.add_artist(self._body())
        self.assertEqual(cm.exception.status_code, 500)
        # The half-added row was rolled back.
        self.assertIsNone(self.db.find_artist_by_any_cross_ref(discogs_id=100))

    def test_resolve_uses_de_disambiguated_name(self):
        # MB/Deezer don't know the Discogs "(2)" suffix, so resolution must
        # search the stripped name even though we persist the full one.
        seen: list[str] = []

        class _RecordingClient(_FakeClient):
            def resolve_artist(self, name):
                seen.append(name)
                return None

            def search_artist_candidates(self, name):
                # The MB half of the resolve chain goes through the guard
                # now, which searches instead of resolving. Same question
                # being asked, so the same recording — no candidates keeps
                # the outcome ("nothing attached") identical.
                seen.append(name)
                return []

        main.sources = _FakeSources(
            musicbrainz=_RecordingClient(), deezer=_RecordingClient(),
        )
        report = SimpleNamespace(albums_synced=0, tracks_fetched=0,
                                 artist_name="Dubstar (2)", errors=[])
        with patch.object(sync, "sync_artist", return_value=report):
            res = main.add_artist(self._body(name="Dubstar (2)"))
        self.assertEqual(seen, ["Dubstar", "Dubstar"])
        # The stored name keeps the suffix for disambiguation.
        self.assertEqual(
            self.db.get_artist(res["artist_id"])["name"], "Dubstar (2)"
        )


class AddArtistOriginsTest(_MainFixture):
    """POST /artists' `origins`. Without it every id posted to this endpoint
    is recorded 'supplied', which is right for the UI Add page but wrong for
    the `seekr` scan's Discogs NAME-search fallback — the one client that
    posts a guess. A guess stored as a fact is the defect the origin columns
    exist to prevent."""

    def _sync_report(self):
        return SimpleNamespace(albums_synced=1, tracks_fetched=0,
                               artist_name="New", errors=[])

    def _add(self, **kw):
        body = main.ArtistAddRequest(
            source="discogs", source_artist_id="100", name="New",
            discogs_id=100, **kw)
        with patch.object(sync, "sync_artist", return_value=self._sync_report()):
            return main.add_artist(body)

    def _origin(self, artist_id, column):
        with self.db._ro() as conn:
            return conn.execute(
                f"SELECT {column}_origin AS o FROM artists WHERE id = ?",
                (artist_id,),
            ).fetchone()["o"]

    def test_omitted_origins_means_supplied(self):
        res = self._add()
        self.assertEqual(self._origin(res["artist_id"], "discogs_id"),
                         "supplied")

    def test_a_name_resolved_id_is_recorded_as_a_guess(self):
        res = self._add(origins={"discogs_id": "name"})
        self.assertEqual(self._origin(res["artist_id"], "discogs_id"), "name")

    def test_an_unknown_origin_is_rejected_at_the_boundary(self):
        # A Literal, so pydantic answers this with a 422 rather than letting
        # an unvalidated word reach a column name interpolated into SQL.
        from pydantic import ValidationError
        with self.assertRaises(ValidationError):
            main.ArtistAddRequest(
                source="discogs", source_artist_id="100", name="New",
                discogs_id=100, origins={"discogs_id": "vibes"})

    def test_an_unknown_column_is_rejected_at_the_boundary(self):
        from pydantic import ValidationError
        with self.assertRaises(ValidationError):
            main.ArtistAddRequest(
                source="discogs", source_artist_id="100", name="New",
                discogs_id=100, origins={"profile": "name"})


class AddArtistWantScopeTest(_MainFixture):
    """The `want` field on POST /artists. Default 'none' is CLI-compat
    critical: the `seekr` scan posts here and must not start flooding the
    Wanted page."""

    def _body(self, **kw):
        base = dict(source="discogs", source_artist_id="100",
                    name="New", discogs_id=100)
        base.update(kw)
        return main.ArtistAddRequest(**base)

    def _sync_report(self):
        return SimpleNamespace(albums_synced=1, tracks_fetched=0,
                               artist_name="New", errors=[])

    def test_default_want_none_marks_nothing(self):
        with patch.object(sync, "sync_artist", return_value=self._sync_report()), \
             patch.object(main, "want_popular_for_artist") as popular:
            res = main.add_artist(self._body())
        popular.assert_not_called()
        self.assertNotIn("wanted", res)
        self.assertEqual(self.db.get_all_wanted_missing(), [])

    def test_want_popular_on_ok(self):
        stats = {"tracks_matched": 1, "tracks_owned": 0, "tracks_unmatched": 0,
                 "albums_marked": 1, "unmatched": [], "top_tracks_found": 5,
                 "popularity_source": "lastfm"}
        with patch.object(sync, "sync_artist", return_value=self._sync_report()), \
             patch.object(main, "want_popular_for_artist",
                          return_value=stats) as popular:
            res = main.add_artist(self._body(want="popular", popular_top_n=5))
        popular.assert_called_once()
        self.assertEqual(popular.call_args.kwargs["top_n"], 5)
        self.assertEqual(res["wanted"], "popular")
        self.assertEqual(res["popular"], stats)

    def test_want_all_on_ok(self):
        with patch.object(sync, "sync_artist", return_value=self._sync_report()), \
             patch.object(main, "fetch_tracks_only_for_artist", return_value=0):
            res = main.add_artist(self._body(want="all"))
        self.assertEqual(res["wanted"], "all")

    def test_want_popular_on_exact_exists(self):
        # A bare re-add by the same (source, source_artist_id) with no
        # cross-refs returns 200 "exists" — the want step still runs, so
        # re-adding is the natural way to (re-)want someone.
        self.db.add_artist(source="discogs", source_artist_id="100",
                           name="New", monitor_mode="all")
        stats = {"tracks_matched": 0, "tracks_owned": 0, "tracks_unmatched": 0,
                 "albums_marked": 0, "unmatched": [], "top_tracks_found": 0,
                 "popularity_source": None}
        body = main.ArtistAddRequest(
            source="discogs", source_artist_id="100", name="New",
            want="popular",
        )
        with patch.object(main, "want_popular_for_artist",
                          return_value=stats) as popular:
            res = main.add_artist(body)
        self.assertEqual(res["status"], "exists")
        popular.assert_called_once()
        self.assertEqual(res["wanted"], "popular")

    def test_want_not_applied_on_cross_ref_409(self):
        self._add_artist("Existing", sid="55", discogs_id=100)
        with patch.object(main, "want_popular_for_artist") as popular:
            with self.assertRaises(HTTPException) as cm:
                main.add_artist(self._body(want="popular"))
        self.assertEqual(cm.exception.status_code, 409)
        popular.assert_not_called()

    def test_popular_top_n_bounds_rejected(self):
        from pydantic import ValidationError
        for bad in (0, 101):
            with self.assertRaises(ValidationError):
                self._body(want="popular", popular_top_n=bad)


class ListenBrainzConstantSyncTest(unittest.TestCase):
    def test_literals_derive_from_source_tuples(self):
        # The API's accepted values must be THE tuples the source client
        # accepts — a hand-copied Literal drifts when LB adds a range.
        from typing import get_args

        from sources.listenbrainz import (
            FRESH_SORTS, MAX_FRESH_DAYS, SITEWIDE_RANGES,
        )
        self.assertEqual(set(get_args(main.ListenBrainzRange)),
                         set(SITEWIDE_RANGES))
        self.assertEqual(set(get_args(main.ListenBrainzFreshSort)),
                         set(FRESH_SORTS))
        field = main.ListenBrainzFreshImportRequest.model_fields["days"]
        les = [m.le for m in field.metadata if hasattr(m, "le")]
        self.assertEqual(les, [MAX_FRESH_DAYS])


class LastfmImportEndpointsTest(_MainFixture):
    """The JSON import endpoints forward want_scope/popular_top_n."""

    def test_tag_endpoint_forwards_want_fields(self):
        with patch.object(main, "import_lastfm_tag",
                          return_value={"ok": True}) as imp:
            main.import_lastfm_tag_endpoint(main.LastfmTagImportRequest(
                tag="shoegaze", want_scope="popular", popular_top_n=5,
            ))
        self.assertEqual(imp.call_args.kwargs["want_scope"], "popular")
        self.assertEqual(imp.call_args.kwargs["popular_top_n"], 5)

    def test_tag_endpoint_defaults_keep_want_all(self):
        with patch.object(main, "import_lastfm_tag",
                          return_value={"ok": True}) as imp:
            main.import_lastfm_tag_endpoint(
                main.LastfmTagImportRequest(tag="shoegaze"),
            )
        self.assertEqual(imp.call_args.kwargs["want_scope"], "all")
        self.assertIsNone(imp.call_args.kwargs["popular_top_n"])

    def test_similar_endpoint_forwards_want_fields(self):
        with patch.object(main, "import_lastfm_similar",
                          return_value={"ok": True}) as imp:
            main.import_lastfm_similar_endpoint(
                main.LastfmSimilarImportRequest(
                    artist="Radiohead", want_scope="popular", popular_top_n=3,
                ),
            )
        self.assertEqual(imp.call_args.kwargs["want_scope"], "popular")
        self.assertEqual(imp.call_args.kwargs["popular_top_n"], 3)

    def test_popular_top_n_bounds_rejected(self):
        from pydantic import ValidationError
        with self.assertRaises(ValidationError):
            main.LastfmTagImportRequest(tag="x", popular_top_n=0)
        with self.assertRaises(ValidationError):
            main.LastfmSimilarImportRequest(artist="x", popular_top_n=101)

    def test_deep_count_accepted_over_the_old_thousand(self):
        """A Last.fm tag can hold six figures of artists (measured: 126,339 for
        "rock"), so a five-figure count is a legitimate request."""
        with patch.object(main, "import_lastfm_tag",
                          return_value={"ok": True}) as imp:
            main.import_lastfm_tag_endpoint(
                main.LastfmTagImportRequest(tag="rock", count=10000),
            )
        self.assertEqual(imp.call_args.args[-1], 10000)

    def test_count_past_the_ceiling_is_refused_by_the_model(self):
        """This used to be a hand-rolled 400 raised inside the endpoint, which
        meant the bound appeared nowhere in the OpenAPI schema and the same
        mistake returned a different shape here than on the ListenBrainz
        imports. It is a model constraint now, so it never reaches the
        handler."""
        from pydantic import ValidationError
        with self.assertRaises(ValidationError):
            main.LastfmTagImportRequest(
                tag="rock", count=main.MAX_IMPORT_COUNT + 1)
        with self.assertRaises(ValidationError):
            main.LastfmSimilarImportRequest(
                artist="Radiohead", count=main.MAX_IMPORT_COUNT + 1)
        for model, seed in ((main.LastfmTagImportRequest, "tag"),
                            (main.LastfmSimilarImportRequest, "artist")):
            with self.subTest(model=model.__name__):
                with self.assertRaises(ValidationError):
                    model(**{seed: "x"}, count=0)

    def test_a_blank_seed_is_refused_by_the_model(self):
        """Whitespace-only too — the constraint strips before it measures, so
        the endpoint can no longer be handed a seed it must remember to
        strip."""
        from pydantic import ValidationError
        for model, seed in ((main.LastfmTagImportRequest, "tag"),
                            (main.LastfmSimilarImportRequest, "artist")):
            with self.subTest(model=model.__name__):
                for blank in ("", "   ", "\t\n"):
                    with self.assertRaises(ValidationError):
                        model(**{seed: blank})
                # And a real seed arrives already stripped.
                self.assertEqual(
                    getattr(model(**{seed: "  rock  "}), seed), "rock")

    def test_offset_is_forwarded_to_both_lastfm_importers(self):
        """The knob the JSON API never had. Without it a caller could only take
        a prefix of a ranking that now runs to six figures."""
        with patch.object(main, "import_lastfm_tag",
                          return_value={"ok": True}) as imp:
            main.import_lastfm_tag_endpoint(main.LastfmTagImportRequest(
                tag="rock", count=25, offset=5000))
        self.assertEqual(imp.call_args.kwargs["offset"], 5000)

        with patch.object(main, "import_lastfm_similar",
                          return_value={"ok": True}) as imp:
            main.import_lastfm_similar_endpoint(
                main.LastfmSimilarImportRequest(
                    artist="Radiohead", count=25, offset=200))
        self.assertEqual(imp.call_args.kwargs["offset"], 200)

    def test_offset_defaults_to_zero_so_existing_callers_are_unaffected(self):
        with patch.object(main, "import_lastfm_tag",
                          return_value={"ok": True}) as imp:
            main.import_lastfm_tag_endpoint(
                main.LastfmTagImportRequest(tag="rock"))
        self.assertEqual(imp.call_args.kwargs["offset"], 0)

    def test_offset_is_bounded_by_each_sources_real_depth(self):
        """A tag paginates without limit, so only the typo guard bounds it.
        artist.getSimilar serves 250 per seed, so 249 is the deepest rank that
        exists — asking past it would import nothing."""
        from pydantic import ValidationError
        self.assertEqual(
            main.LastfmTagImportRequest(
                tag="rock", offset=main.MAX_IMPORT_COUNT).offset,
            main.MAX_IMPORT_COUNT)
        with self.assertRaises(ValidationError):
            main.LastfmTagImportRequest(
                tag="rock", offset=main.MAX_IMPORT_COUNT + 1)

        self.assertEqual(
            main.LastfmSimilarImportRequest(
                artist="R", offset=main.SIMILAR_MAX - 1).offset, 249)
        with self.assertRaises(ValidationError):
            main.LastfmSimilarImportRequest(
                artist="R", offset=main.SIMILAR_MAX)

    def test_every_import_model_states_its_bounds_in_the_schema(self):
        """The point of moving validation onto the models: a bound enforced by
        a hand-rolled `if` is invisible to /docs and to generated clients, so
        they cheerfully send a value the server will reject."""
        schema = main.app.openapi()["components"]["schemas"]
        for model in ("LastfmTagImportRequest", "LastfmSimilarImportRequest",
                      "ListenBrainzChartImportRequest",
                      "ListenBrainzReleasesChartImportRequest"):
            with self.subTest(model=model):
                props = schema[model]["properties"]
                for field in ("count", "offset"):
                    self.assertIn(field, props, f"{model}.{field} missing")
                    self.assertIn("maximum", props[field])
                    self.assertIn("minimum", props[field])

    def test_listenbrainz_chart_count_and_offset_bounds(self):
        """count and offset are bounded differently on purpose.

        Over-asking on `count` is harmless — the chart returns everything it
        has and the panel says how many that was. Over-asking on `offset` is
        not: ListenBrainz ranks 1000 deep (measured — offset=999 returns one
        row, offset=1000 returns none), so a larger offset yields an empty
        import. The model refuses it rather than letting it silently return
        nothing.
        """
        from pydantic import ValidationError
        for model in (main.ListenBrainzChartImportRequest,
                      main.ListenBrainzReleasesChartImportRequest):
            with self.subTest(model=model.__name__):
                ok = model(count=10000, offset=main.LB_CHART_DEPTH - 1)
                self.assertEqual((ok.count, ok.offset), (10000, 999))
                with self.assertRaises(ValidationError):
                    model(count=main.MAX_IMPORT_COUNT + 1)
                with self.assertRaises(ValidationError):
                    model(offset=main.LB_CHART_DEPTH)

    def test_genre_backfill_endpoint_forwards_params(self):
        with patch.object(main, "enrich_library_genres",
                          return_value={"albums_tagged": 5}) as e:
            res = main.import_listenbrainz_genres_endpoint(
                main.ListenBrainzGenreBackfillRequest(limit=100, overwrite_owned=True))
        self.assertEqual(res["albums_tagged"], 5)
        kw = e.call_args.kwargs
        self.assertEqual(kw["limit"], 100)
        self.assertTrue(kw["overwrite_owned"])


class SyncSingleTest(_MainFixture):
    def test_404(self):
        with self.assertRaises(HTTPException) as cm:
            main.sync_single(999, tracks="missing")
        self.assertEqual(cm.exception.status_code, 404)

    def test_ok_forwards_track_scope(self):
        aid = self._add_artist()
        report = SimpleNamespace(albums_synced=1, tracks_fetched=0,
                                 artist_name="Test", errors=[])
        with patch.object(main, "sync_artist", return_value=report) as sm:
            res = main.sync_single(aid, tracks="all")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(sm.call_args.kwargs["track_scope"], "all")


class ArtistWantedTest(_MainFixture):
    def test_mark_wanted_404(self):
        with self.assertRaises(HTTPException) as cm:
            main.mark_artist_wanted(999)
        self.assertEqual(cm.exception.status_code, 404)

    def test_mark_wanted_ok(self):
        aid = self._add_artist(monitor_mode="all")
        self.db.upsert_albums(aid, [{
            "title": "A", "year": 2000, "thumb": None, "release_type": "Album",
            "source": "discogs", "source_priority": 0, "discogs_master_id": 1,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        with patch.object(main, "fetch_tracks_only_for_artist", return_value=0):
            res = main.mark_artist_wanted(aid)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(len(self.db.get_all_wanted_missing()), 1)

    def test_unmark_wanted_404(self):
        with self.assertRaises(HTTPException):
            main.unmark_artist_wanted(999)

    def test_unmark_wanted_ok(self):
        aid = self._add_artist()
        self.assertEqual(main.unmark_artist_wanted(aid)["status"], "ok")


class RemoveAndMonitorTest(_MainFixture):
    def test_remove_404(self):
        with self.assertRaises(HTTPException):
            main.remove_artist(999)

    def test_remove_ok(self):
        aid = self._add_artist()
        self.assertEqual(main.remove_artist(aid)["status"], "ok")
        self.assertIsNone(self.db.get_artist(aid))

    def test_monitor_mode_404(self):
        with self.assertRaises(HTTPException):
            main.set_monitor_mode(999, main.MonitorModeRequest(monitor_mode="none"))

    def test_monitor_mode_ok(self):
        aid = self._add_artist(monitor_mode="all")
        res = main.set_monitor_mode(aid, main.MonitorModeRequest(monitor_mode="none"))
        self.assertEqual(res["monitor_mode"], "none")


class SourceLookupTest(_MainFixture):
    def test_discogs_artist_ok(self):
        main.sources = _FakeSources(
            discogs=_FakeClient(get_body={"id": 7, "name": "Band"}),
        )
        self.assertEqual(
            main.lookup_discogs_artist(7),
            {"id": 7, "name": "Band", "thumb": None, "detail_parts": []})

    def test_discogs_artist_404_on_empty(self):
        main.sources = _FakeSources(discogs=_FakeClient(get_body=None))
        with self.assertRaises(HTTPException) as cm:
            main.lookup_discogs_artist(7)
        self.assertEqual(cm.exception.status_code, 404)

    def test_discogs_artist_502_on_error(self):
        main.sources = _FakeSources(discogs=_FakeClient(get_raises=True))
        with self.assertRaises(HTTPException) as cm:
            main.lookup_discogs_artist(7)
        self.assertEqual(cm.exception.status_code, 502)

    def test_mb_artist_invalid_id_400(self):
        with self.assertRaises(HTTPException) as cm:
            main.lookup_musicbrainz_artist("not-a-uuid")
        self.assertEqual(cm.exception.status_code, 400)

    def test_mb_artist_ok(self):
        uuid = "8538e728-ca0b-4321-b7e5-cff6565dd4c0"
        main.sources = _FakeSources(
            musicbrainz=_FakeClient(get_body={"id": uuid, "name": "Band"}),
        )
        self.assertEqual(main.lookup_musicbrainz_artist(uuid)["name"], "Band")

    def test_deezer_artist_error_envelope_404(self):
        main.sources = _FakeSources(
            deezer=_FakeClient(get_body={"error": {"code": 800}}),
        )
        with self.assertRaises(HTTPException) as cm:
            main.lookup_deezer_artist(7)
        self.assertEqual(cm.exception.status_code, 404)


class MusicBrainzReleaseGroupXrefTest(_MainFixture):
    """The cross-namespace bridge the scan uses when a collection folder's
    MusicBrainz id can't match a Seekr row sourced from Deezer or Discogs.
    MB carries the links; this exposes them as the ids Seekr stores."""

    UUID = "84e0fefe-ab7e-414c-a7d1-707ef357f3a4"

    def _rg(self, *urls):
        return {
            "id": self.UUID, "title": "Forever",
            "relations": [{"type": "free streaming", "url": {"resource": u}}
                          for u in urls],
        }

    def test_extracts_deezer_and_discogs_ids(self):
        main.sources = _FakeSources(musicbrainz=_FakeClient(get_body=self._rg(
            "https://www.deezer.com/album/8244766",
            "https://www.discogs.com/master/751852",
        )))
        got = main.lookup_musicbrainz_release_group(self.UUID)
        self.assertEqual(got["deezer_album_id"], 8244766)
        self.assertEqual(got["discogs_master_id"], 751852)
        self.assertEqual(got["title"], "Forever")

    def test_tolerates_locale_prefixes_and_slugs(self):
        # MB stores whatever URL the editor pasted: Deezer localises the path
        # and Discogs appends a title slug.
        main.sources = _FakeSources(musicbrainz=_FakeClient(get_body=self._rg(
            "https://www.deezer.com/en/album/8244766",
            "https://www.discogs.com/de/master/751852-Alesso-Forever",
        )))
        got = main.lookup_musicbrainz_release_group(self.UUID)
        self.assertEqual(got["deezer_album_id"], 8244766)
        self.assertEqual(got["discogs_master_id"], 751852)

    def test_a_discogs_release_link_is_not_a_master(self):
        # The id spaces are different, so a /release/ link must never reach
        # discogs_master_id. It is now reported separately instead.
        main.sources = _FakeSources(musicbrainz=_FakeClient(get_body=self._rg(
            "https://www.discogs.com/release/751852",
        )))
        got = main.lookup_musicbrainz_release_group(self.UUID)
        self.assertIsNone(got["discogs_master_id"])
        self.assertEqual(got["discogs_release_id"], 751852)

    def test_release_link_tolerates_locale_and_slug(self):
        main.sources = _FakeSources(musicbrainz=_FakeClient(get_body=self._rg(
            "https://www.discogs.com/de/release/751852-Alesso-Forever",
        )))
        got = main.lookup_musicbrainz_release_group(self.UUID)
        self.assertEqual(got["discogs_release_id"], 751852)

    def test_master_link_does_not_populate_the_release_id(self):
        main.sources = _FakeSources(musicbrainz=_FakeClient(get_body=self._rg(
            "https://www.discogs.com/master/751852",
        )))
        got = main.lookup_musicbrainz_release_group(self.UUID)
        self.assertEqual(got["discogs_master_id"], 751852)
        self.assertIsNone(got["discogs_release_id"])

    def test_no_links_yields_nulls_not_404(self):
        # A release group with no external links is a valid answer: the bridge
        # simply can't help this album. 404 would read as "bad id".
        main.sources = _FakeSources(musicbrainz=_FakeClient(get_body=self._rg()))
        got = main.lookup_musicbrainz_release_group(self.UUID)
        self.assertIsNone(got["deezer_album_id"])
        self.assertIsNone(got["discogs_master_id"])
        self.assertIsNone(got["discogs_release_id"])

    def test_invalid_uuid_400(self):
        with self.assertRaises(HTTPException) as cm:
            main.lookup_musicbrainz_release_group("../etc/passwd")
        self.assertEqual(cm.exception.status_code, 400)

    def test_unknown_release_group_404(self):
        main.sources = _FakeSources(musicbrainz=_FakeClient(get_body=None))
        with self.assertRaises(HTTPException) as cm:
            main.lookup_musicbrainz_release_group(self.UUID)
        self.assertEqual(cm.exception.status_code, 404)

    def test_upstream_failure_502(self):
        main.sources = _FakeSources(musicbrainz=_FakeClient(get_raises=True))
        with self.assertRaises(HTTPException) as cm:
            main.lookup_musicbrainz_release_group(self.UUID)
        self.assertEqual(cm.exception.status_code, 502)


class ReleaseGroupBackfillTest(_MainFixture):
    """The scan writes back the release-group id it had to resolve through the
    bridge, so the next scan binds on the id tier directly instead of paying the
    lookup again. Riding on the own POST it already sends keeps it free."""

    RG = "84e0fefe-ab7e-414c-a7d1-707ef357f3a4"

    def setUp(self):
        super().setUp()
        self.aid = self._add_artist(monitor_mode="all")
        # Deezer-sourced rows: no mb_release_group_id, which is exactly the
        # shape the bridge exists for (half the production library looks like
        # this).
        self.db.upsert_albums(self.aid, [
            {"title": "Forever", "year": 2015, "thumb": None,
             "release_type": "Album", "source": "deezer", "source_priority": 2,
             "discogs_master_id": None, "mb_release_group_id": None,
             "deezer_album_id": 8244766},
            {"title": "Other", "year": 2016, "thumb": None,
             "release_type": "Album", "source": "deezer", "source_priority": 2,
             "discogs_master_id": None, "mb_release_group_id": None,
             "deezer_album_id": 999},
        ])
        rows = self.db.get_albums_for_artist(self.aid)
        self.album = next(a for a in rows if a["title"] == "Forever")
        self.other = next(a for a in rows if a["title"] == "Other")

    def test_own_persists_the_release_group_id(self):
        main.mark_owned(self.album["id"],
                        main.AlbumOwnRequest(mb_release_group_id=self.RG))
        got = self.db.get_album(self.album["id"])
        self.assertEqual(got["mb_release_group_id"], self.RG)
        self.assertEqual(got["owned"], 1)

    def test_bulk_own_persists_the_release_group_id(self):
        main.mark_owned_bulk(main.AlbumOwnBulkRequest(items=[
            main.AlbumOwnBulkItem(album_id=self.album["id"],
                                  mb_release_group_id=self.RG),
        ]))
        self.assertEqual(
            self.db.get_album(self.album["id"])["mb_release_group_id"], self.RG)

    def test_an_existing_release_group_id_is_never_overwritten(self):
        # The row's own sync-time id is authoritative; a bridge-resolved one is
        # an inference. Never let the inference win.
        self.db.set_album_release_group_id(self.album["id"], "aaaaaaaa-bbbb-"
                                           "cccc-dddd-eeeeeeeeeeee")
        main.mark_owned(self.album["id"],
                        main.AlbumOwnRequest(mb_release_group_id=self.RG))
        self.assertEqual(self.db.get_album(self.album["id"])["mb_release_group_id"],
                         "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")

    def test_a_release_group_already_held_by_a_sibling_is_refused(self):
        # Two rows of one artist claiming the same release group makes the id
        # tier ambiguous — it would bind whichever the query returned first.
        self.db.set_album_release_group_id(self.other["id"], self.RG)
        ok = self.db.set_album_release_group_id(self.album["id"], self.RG)
        self.assertFalse(ok)
        self.assertIsNone(self.db.get_album(self.album["id"])["mb_release_group_id"])

    def test_own_without_a_release_group_id_is_unchanged(self):
        main.mark_owned(self.album["id"], main.AlbumOwnRequest(path="A/B (2015)"))
        got = self.db.get_album(self.album["id"])
        self.assertIsNone(got["mb_release_group_id"])
        self.assertEqual(got["path"], "A/B (2015)")

    def test_a_malformed_release_group_id_is_rejected(self):
        with self.assertRaises(HTTPException) as cm:
            main.mark_owned(self.album["id"],
                            main.AlbumOwnRequest(mb_release_group_id="not-a-uuid"))
        self.assertEqual(cm.exception.status_code, 422)


class GlobalIdTierWireContractTest(_MainFixture):
    """The global-id tier joined to the real database method.

    Both halves are unit-tested against fakes, which proves neither speaks the
    other's language. `global_id_probes` emits COLUMN NAMES and run_scan feeds
    them to `db.find_albums_by_source_id` as keyword arguments -- so a probe
    naming a column that method does not accept is a TypeError at scan time,
    on the one tier that only runs when everything cheaper has already failed.
    Nothing else covers that seam.

    Replaces the CLI-side version of this test, which drove the same tier over
    HTTP against /albums/by-source-id.
    """

    def setUp(self):
        super().setUp()
        self.b = self._add_artist(name="Freedom Fighters", sid="2")
        self.db.upsert_albums(self.b, [{
            "title": "Marshmallows", "year": 2016, "thumb": None,
            "release_type": "Album", "source": "deezer", "source_priority": 0,
            "discogs_master_id": None, "mb_release_group_id": None,
            "deezer_album_id": 555,
        }])

    def _lookup(self):
        return lambda column, value: self.db.find_albums_by_source_id(
            **{column: value})

    def _obs(self, title, **kw):
        return collectioninv.AlbumObservation(
            title=title, year=2016, reldir=f"A/{title}", **kw)

    def test_every_probe_column_is_a_real_query_parameter(self):
        """The contract itself, stated directly: each column `global_id_probes`
        can emit must be a keyword `find_albums_by_source_id` accepts."""
        import inspect
        accepted = set(
            inspect.signature(self.db.find_albums_by_source_id).parameters)
        obs = self._obs(
            "x", mb_release_group_ids=[_MB_RG, "981863"],
            tag_album_ids=["555"])
        emitted = {column for column, _v, _t
                   in collectionscan.global_id_probes(obs)}
        self.assertTrue(emitted)
        self.assertEqual(emitted - accepted, set())

    def test_the_tier_finds_the_row_through_the_real_db_method(self):
        found = collectionscan.match_album_via_global_id(
            self._obs("Marshmallows", tag_album_ids=["555"]),
            lookup=self._lookup())
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["title"], "Marshmallows")
        # The row must carry everything the owning step reads off it.
        for key in ("id", "title", "owned"):
            self.assertIn(key, found[0])

    def test_a_discogs_shaped_release_group_does_not_blow_up(self):
        """beets writes the Discogs master id -- and the literal "0" -- into
        its MusicBrainz-named field constantly. Neither may reach the query as
        an MB id, and neither may raise."""
        found = collectionscan.match_album_via_global_id(
            self._obs("Marshmallows", mb_release_group_ids=["0", "981863"]),
            lookup=self._lookup())
        self.assertEqual(found, [])

    def test_an_unknown_id_is_a_clean_miss_not_an_error(self):
        found = collectionscan.match_album_via_global_id(
            self._obs("Nothing", tag_album_ids=["999999"]),
            lookup=self._lookup())
        self.assertEqual(found, [])

    def test_a_musicbrainz_id_reaches_the_right_column(self):
        self.db.upsert_albums(self.b, [{
            "title": "Tagged", "year": 2016, "thumb": None,
            "release_type": "Album", "source": "musicbrainz",
            "source_priority": 0, "discogs_master_id": None,
            "mb_release_group_id": _MB_RG, "deezer_album_id": None,
        }])
        found = collectionscan.match_album_via_global_id(
            self._obs("Quite Different", mb_release_group_ids=[_MB_RG]),
            lookup=self._lookup())
        self.assertEqual([r["title"] for r in found], ["Tagged"])


class AlbumEndpointsTest(_MainFixture):
    def setUp(self):
        super().setUp()
        self.aid = self._add_artist(monitor_mode="all")
        self.db.upsert_albums(self.aid, [{
            "title": "A", "year": 2000, "thumb": None, "release_type": "Album",
            "source": "discogs", "source_priority": 0, "discogs_master_id": 1,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        self.album_id = self.db.get_albums_for_artist(self.aid)[0]["id"]

    def test_albums_by_source_id_finds_it_regardless_of_artist(self):
        rows = main.albums_by_source_id(discogs_master_id=1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "A")
        self.assertEqual(rows[0]["artist_id"], self.aid)

    def test_albums_by_source_id_unknown_returns_empty(self):
        self.assertEqual(main.albums_by_source_id(deezer_album_id=42), [])

    def test_albums_by_source_id_requires_at_least_one_id(self):
        # Without this a bare call would return a slice of the whole library.
        with self.assertRaises(HTTPException) as cm:
            main.albums_by_source_id()
        self.assertEqual(cm.exception.status_code, 422)

    def test_albums_by_source_id_rejects_a_non_uuid_release_group(self):
        # beets writes the Discogs master id (or "0") into its
        # MusicBrainz-named field, so junk reaches this endpoint routinely.
        with self.assertRaises(HTTPException) as cm:
            main.albums_by_source_id(mb_release_group_id="981863")
        self.assertEqual(cm.exception.status_code, 422)

    def test_artist_albums_404(self):
        with self.assertRaises(HTTPException):
            main.artist_albums(999)

    def test_artist_albums_ok(self):
        self.assertEqual(len(main.artist_albums(self.aid)), 1)

    def test_missing_albums_ok(self):
        self.assertEqual(len(main.missing_albums(self.aid)), 1)

    def test_mark_owned_then_already_owned(self):
        self.assertEqual(main.mark_owned(self.album_id)["status"], "ok")
        self.assertEqual(main.mark_owned(self.album_id)["status"], "already_owned")

    def test_mark_owned_404(self):
        with self.assertRaises(HTTPException):
            main.mark_owned(999)

    def test_mark_owned_with_path_stores_it(self):
        res = main.mark_owned(
            self.album_id, main.AlbumOwnRequest(path="Test/A (2000)"))
        self.assertEqual(res["status"], "ok")
        self.assertEqual(self.db.get_album(self.album_id)["path"],
                         "Test/A (2000)")

    def test_mark_owned_already_owned_updates_path(self):
        main.mark_owned(self.album_id)
        res = main.mark_owned(
            self.album_id, main.AlbumOwnRequest(path="Test/A (2000)"))
        self.assertEqual(res["status"], "already_owned")
        self.assertEqual(self.db.get_album(self.album_id)["path"],
                         "Test/A (2000)")

    def test_mark_owned_rejects_bad_paths(self):
        for bad in ("../escape", "/abs/path", "a\\b", "x/../y", "C:evil", ""):
            with self.assertRaises(HTTPException) as cm:
                main.mark_owned(
                    self.album_id, main.AlbumOwnRequest(path=bad or " "))
            self.assertEqual(cm.exception.status_code, 422, msg=repr(bad))
        self.assertIsNone(self.db.get_album(self.album_id)["path"])

    def test_artist_albums_include_path(self):
        main.mark_owned(
            self.album_id, main.AlbumOwnRequest(path="Test/A (2000)"))
        rows = main.artist_albums(self.aid)
        self.assertEqual(rows[0]["path"], "Test/A (2000)")

    def test_album_wanted_toggle(self):
        self.assertEqual(main.mark_album_wanted(self.album_id)["status"], "ok")
        self.assertEqual(main.unmark_album_wanted(self.album_id)["status"], "ok")

    def test_unmark_wanted_follows_a_merged_away_id(self):
        # A downloader holds an album id for the whole download and calls this
        # when the import finishes. If a dedupe merge landed in that window the
        # id no longer exists, and a 404 leaves the SURVIVOR wanted -- so it is
        # offered again, downloaded again and thrown away as a duplicate, every
        # cycle. Redirecting un-wants the album the caller actually imported.
        main.mark_album_wanted(self.album_id)
        survivor_id = self.album_id
        old_id = survivor_id + 5000  # an id that no longer exists
        with self.db._tx() as conn:
            conn.execute(
                "INSERT INTO album_merges (old_album_id, survivor_album_id, merged_at)"
                " VALUES (?, ?, ?)", (old_id, survivor_id, "2026-08-27T00:00:00"),
            )

        self.assertEqual(main.unmark_album_wanted(old_id)["status"], "ok")
        self.assertEqual(self.db.get_album(survivor_id)["wanted"], 0)

    def test_unmark_wanted_still_404s_for_an_id_that_never_existed(self):
        with self.assertRaises(main.HTTPException) as cm:
            main.unmark_album_wanted(self.album_id + 9999)
        self.assertEqual(cm.exception.status_code, 404)

    def test_set_album_genres_ok_and_404(self):
        res = main.set_album_genres(
            self.album_id, main.AlbumGenresRequest(genres=["Trip-Hop"]))
        self.assertEqual(res["status"], "ok")
        self.assertEqual(
            [g["name"] for g in self.db.get_genres_for_album(self.album_id)],
            ["Trip-Hop"],
        )
        with self.assertRaises(HTTPException):
            main.set_album_genres(
                999, main.AlbumGenresRequest(genres=["Rock"]))

    def test_set_album_genres_bulk_reports_missing(self):
        res = main.set_album_genres_bulk(main.AlbumGenresBulkRequest(items=[
            main.AlbumGenresBulkItem(
                album_id=self.album_id, genres=["Trip-Hop", "Electronic"]),
            main.AlbumGenresBulkItem(album_id=999, genres=["Rock"]),
        ]))
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["updated"], 1)
        self.assertEqual(res["missing"], [999])
        self.assertEqual(
            {g["name"] for g in self.db.get_genres_for_album(self.album_id)},
            {"Trip-Hop", "Electronic"},
        )

    def test_mark_owned_bulk_marks_and_reports_missing(self):
        res = main.mark_owned_bulk(main.AlbumOwnBulkRequest(items=[
            main.AlbumOwnBulkItem(album_id=self.album_id, path="Test/A (2000)"),
            main.AlbumOwnBulkItem(album_id=999, path=None),
        ]))
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["updated"], 1)
        self.assertEqual(res["missing"], [999])
        row = self.db.get_album(self.album_id)
        self.assertEqual(row["owned"], 1)
        self.assertEqual(row["path"], "Test/A (2000)")

    def test_mark_owned_bulk_rejects_bad_paths(self):
        with self.assertRaises(HTTPException) as cm:
            main.mark_owned_bulk(main.AlbumOwnBulkRequest(items=[
                main.AlbumOwnBulkItem(album_id=self.album_id, path="../escape"),
            ]))
        self.assertEqual(cm.exception.status_code, 422)
        # The batch 422'd before any write: the album stays unowned.
        self.assertEqual(self.db.get_album(self.album_id)["owned"], 0)

    def test_set_album_files_ok_and_404(self):
        res = main.set_album_files(self.album_id, main.AlbumFilesRequest(files=[
            main.AlbumFileItem(relpath="01 track.flac", size=2000, mtime=1.0),
        ]))
        self.assertEqual(res["status"], "ok")
        rows = self.db.get_album_files(self.album_id)
        self.assertEqual([r["relpath"] for r in rows], ["01 track.flac"])
        with self.assertRaises(HTTPException) as cm:
            main.set_album_files(999, main.AlbumFilesRequest(files=[]))
        self.assertEqual(cm.exception.status_code, 404)

    def test_set_album_files_bulk_reports_missing(self):
        res = main.set_album_files_bulk(main.AlbumFilesBulkRequest(items=[
            main.AlbumFilesBulkItem(album_id=self.album_id, files=[
                main.AlbumFileItem(relpath="a.flac", size=1, mtime=1.0),
                main.AlbumFileItem(relpath="CD1/b.flac", size=2, mtime=2.0),
            ]),
            main.AlbumFilesBulkItem(album_id=999, files=[
                main.AlbumFileItem(relpath="c.flac", size=3, mtime=3.0)]),
        ]))
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["updated"], 1)
        self.assertEqual(res["missing"], [999])
        self.assertEqual(
            [r["relpath"] for r in self.db.get_album_files(self.album_id)],
            ["CD1/b.flac", "a.flac"])

    def test_set_album_files_rejects_traversal_relpath(self):
        for bad in ("../escape.flac", "/abs.flac", "a\\b.flac", "C:x.flac"):
            with self.subTest(bad=bad):
                with self.assertRaises(HTTPException) as cm:
                    main.set_album_files_bulk(main.AlbumFilesBulkRequest(items=[
                        main.AlbumFilesBulkItem(album_id=self.album_id, files=[
                            main.AlbumFileItem(relpath=bad, size=1, mtime=1.0)]),
                    ]))
                self.assertEqual(cm.exception.status_code, 422)
        # Nothing hostile reached the manifest.
        self.assertEqual(self.db.get_album_files(self.album_id), [])

    def test_fetch_album_tracks_no_tracks_found(self):
        with patch.object(main, "fetch_tracks_for_single_album", return_value=None):
            res = main.fetch_album_tracks(self.album_id)
        self.assertEqual(res["status"], "no_tracks_found")

    def test_fetch_album_tracks_ok_then_already_synced(self):
        with patch.object(
            main, "fetch_tracks_for_single_album",
            return_value=[RemoteTrack(1, 1, "Song")],
        ):
            res = main.fetch_album_tracks(self.album_id)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["tracks_fetched"], 1)
        # Second call short-circuits on tracks_synced_at.
        self.assertEqual(
            main.fetch_album_tracks(self.album_id)["status"], "already_synced",
        )


class WantedAggregateTest(_MainFixture):
    def test_empty_aggregates(self):
        self.assertEqual(main.get_wanted(), [])
        self.assertEqual(main.get_wanted_artists(), [])

    def test_artist_name_disambiguation_stripped(self):
        # /wanted, /wanted/artists and /missing all echo the artist name;
        # each must strip the Discogs disambiguation suffix.
        aid = self._add_artist("Dubstar (2)", monitor_mode="all")
        self.db.upsert_albums(aid, [{
            "title": "A", "year": 2000, "thumb": None, "release_type": "Album",
            "source": "discogs", "source_priority": 0, "discogs_master_id": 1,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        album_id = self.db.get_albums_for_artist(aid)[0]["id"]
        self.db.set_album_wanted(album_id, True)

        self.assertEqual(main.get_wanted()[0]["artistName"], "Dubstar")
        self.assertEqual(main.get_wanted_artists()[0]["name"], "Dubstar")
        self.assertEqual(main.missing_albums(aid)[0]["artistName"], "Dubstar")


class FullSyncTest(_MainFixture):
    class _FakeBG:
        """BackgroundTasks stand-in that runs the task synchronously so the
        lock lifecycle (acquire in handler, release in _run) is exercised."""
        def add_task(self, fn, *a, **kw):
            fn(*a, **kw)

    def _call(self, **kw):
        # full_sync's workers/prefix/skip_synced_within/tracks carry FastAPI
        # Query() defaults that only resolve under the HTTP stack; pass them
        # explicitly when invoking the handler directly.
        params = dict(workers=None, prefix=None,
                      skip_synced_within=None, tracks="missing",
                      fill_durations=False, durations_only=False)
        params.update(kw)
        return main.full_sync(self._FakeBG(), **params)

    def test_sync_started_echoes_tracks(self):
        with patch.object(main, "sync_all_artists", return_value=[]):
            res = self._call(tracks="owned")
        self.assertEqual(res["status"], "sync_started")
        self.assertEqual(res["tracks"], "owned")
        # _run released the lock.
        self.assertFalse(main._full_sync_lock.locked())

    def test_already_running(self):
        main._full_sync_lock.acquire()
        try:
            res = self._call()
            self.assertEqual(res["status"], "sync_already_running")
        finally:
            main._full_sync_lock.release()

    def test_invalid_skip_duration_400(self):
        with self.assertRaises(HTTPException) as cm:
            self._call(skip_synced_within="garbage")
        self.assertEqual(cm.exception.status_code, 400)
        # Validation happens before the lock is taken, so it's never held.
        self.assertFalse(main._full_sync_lock.locked())

    def test_prefix_wildcard_stripped(self):
        captured = {}

        def fake(sources, db, **kw):
            captured.update(kw)
            return []

        with patch.object(main, "sync_all_artists", side_effect=fake):
            self._call(prefix="B*")
        self.assertEqual(captured["name_prefix"], "B")

    def test_sync_status_reflects_lock(self):
        self.assertFalse(main.sync_status()["running"])


class UsersApiTest(_MainFixture):
    """The JSON /users endpoints the CLI drives. Handlers are called
    directly (like the rest of this module) and assert on the HTTPException
    codes for the guard rails."""

    def _create(self, username="bob", password="bobpass1234",
                role="downloader", name="Bob"):
        return main.create_user(main.UserCreateRequest(
            username=username, password=password, role=role, name=name,
        ))

    def test_create_lists_and_hides_hash(self):
        created = self._create(name="Bob Jones")
        self.assertEqual(created["username"], "bob")
        self.assertEqual(created["name"], "Bob Jones")
        self.assertEqual(created["role"], "downloader")
        self.assertNotIn("password_hash", created)
        listed = main.list_users()
        self.assertEqual([u["username"] for u in listed], ["bob"])
        self.assertNotIn("password_hash", listed[0])

    def test_create_short_password_400(self):
        with self.assertRaises(HTTPException) as cm:
            self._create(password="short")
        self.assertEqual(cm.exception.status_code, 400)

    def test_create_bad_role_400(self):
        with self.assertRaises(HTTPException) as cm:
            self._create(role="superuser")
        self.assertEqual(cm.exception.status_code, 400)

    def test_create_bad_username_400(self):
        for bad in ("o'brien", "bob smith", "<script>", "A" * 65):
            with self.subTest(username=bad):
                with self.assertRaises(HTTPException) as cm:
                    self._create(username=bad)
                self.assertEqual(cm.exception.status_code, 400)

    def test_create_duplicate_409(self):
        self._create(username="Bob")
        with self.assertRaises(HTTPException) as cm:
            self._create(username="bob")  # case-insensitive clash
        self.assertEqual(cm.exception.status_code, 409)

    def test_create_blank_name_400(self):
        with self.assertRaises(HTTPException) as cm:
            self._create(name="   ")
        self.assertEqual(cm.exception.status_code, 400)

    def test_put_email_sets_clears_and_409_on_duplicate(self):
        uid = self._create()["id"]
        other = self._create(username="carol", name="Carol")["id"]
        res = main.set_user_email(
            uid, main.UserEmailRequest(email=" Bob@Example.COM "))
        self.assertEqual(res["email"], "Bob@Example.COM")
        self.assertEqual(self.db.get_user(uid)["email"], "Bob@Example.COM")
        with self.assertRaises(HTTPException) as cm:
            main.set_user_email(
                other, main.UserEmailRequest(email="bob@example.com"))
        self.assertEqual(cm.exception.status_code, 409)
        self.assertIsNone(self.db.get_user(other)["email"])
        res = main.set_user_email(uid, main.UserEmailRequest(email=None))
        self.assertIsNone(res["email"])
        self.assertIsNone(self.db.get_user(uid)["email"])
        main.set_user_email(uid, main.UserEmailRequest(email="  "))
        self.assertIsNone(self.db.get_user(uid)["email"])
        with self.assertRaises(HTTPException) as cm:
            main.set_user_email(9999, main.UserEmailRequest(email="a@b.co"))
        self.assertEqual(cm.exception.status_code, 404)

    def test_put_email_notifies_old_address(self):
        uid = self._create()["id"]
        self.db.update_user_email(uid, "old@example.com")
        import mailer
        cfg = object()
        with patch.object(mailer, "load_config", return_value=cfg), \
                patch.object(mailer, "send_in_background") as send:
            main.set_user_email(
                uid, main.UserEmailRequest(email="new@example.com"))
        send.assert_called_once()
        self.assertEqual(send.call_args.args[1], "old@example.com")

    def test_put_email_invalid_400(self):
        uid = self._create()["id"]
        with self.assertRaises(HTTPException) as cm:
            main.set_user_email(uid, main.UserEmailRequest(email="nope"))
        self.assertEqual(cm.exception.status_code, 400)
        self.assertIsNone(self.db.get_user(uid)["email"])

    def test_create_with_email_invalid_400_duplicate_409(self):
        created = main.create_user(main.UserCreateRequest(
            username="bob", password="bobpass1234", role="user", name="Bob",
            email=" Bob@Example.com "))
        self.assertEqual(created["email"], "Bob@Example.com")
        with self.assertRaises(HTTPException) as cm:
            main.create_user(main.UserCreateRequest(
                username="x", password="bobpass1234", role="user", name="X",
                email="bad"))
        self.assertEqual(cm.exception.status_code, 400)
        with self.assertRaises(HTTPException) as cm:
            main.create_user(main.UserCreateRequest(
                username="y", password="bobpass1234", role="user", name="Y",
                email="bob@example.COM"))
        self.assertEqual(cm.exception.status_code, 409)
        self.assertIsNone(self.db.get_user_by_username("y"))

    def test_get_users_includes_email_and_flag_not_hash(self):
        self._create()
        main.create_user(main.UserCreateRequest(
            username="tmp", password="bobpass1234", role="user", name="T",
            email="t@example.com", temporary=True))
        listed = {u["username"]: u for u in main.list_users()}
        for u in listed.values():
            self.assertNotIn("password_hash", u)
            self.assertIn("email", u)
            self.assertIn("must_change_password", u)
            self.assertIn("temp_password_set_at", u)
        self.assertEqual(listed["tmp"]["email"], "t@example.com")
        self.assertTrue(listed["tmp"]["must_change_password"])

    def test_set_name_ok(self):
        uid = self._create()["id"]
        res = main.set_user_name(uid, main.UserNameRequest(name="  New Name  "))
        self.assertEqual(res["name"], "New Name")  # stripped
        self.assertEqual(self.db.get_user(uid)["name"], "New Name")

    def test_set_name_blank_400(self):
        uid = self._create()["id"]
        with self.assertRaises(HTTPException) as cm:
            main.set_user_name(uid, main.UserNameRequest(name=""))
        self.assertEqual(cm.exception.status_code, 400)

    def test_set_name_404(self):
        with self.assertRaises(HTTPException) as cm:
            main.set_user_name(999, main.UserNameRequest(name="Ghost"))
        self.assertEqual(cm.exception.status_code, 404)

    def test_set_password_hashes(self):
        uid = self._create()["id"]
        # A key caller: no session, so the body's temporary flag applies.
        main.set_user_password(uid, main.UserPasswordRequest(password="newpass1234"),
                               SimpleNamespace(session={}))
        import webauth
        stored = self.db.get_user(uid)["password_hash"]
        self.assertTrue(webauth.verify_password("newpass1234", stored))

    def test_set_password_404(self):
        with self.assertRaises(HTTPException) as cm:
            main.set_user_password(999, main.UserPasswordRequest(password="newpass1234"),
                                   SimpleNamespace(session={}))
        self.assertEqual(cm.exception.status_code, 404)

    def test_set_role_ok(self):
        # Need a second admin so the target isn't the only one.
        self._create(username="admin", password="adminpass1", role="admin")
        uid = self._create(username="bob")["id"]
        res = main.set_user_role(uid, main.UserRoleRequest(role="admin"))
        self.assertEqual(res["role"], "admin")
        self.assertEqual(self.db.get_user(uid)["role"], "admin")

    def test_cannot_demote_only_admin_409(self):
        uid = self._create(username="admin", password="adminpass1", role="admin")["id"]
        with self.assertRaises(HTTPException) as cm:
            main.set_user_role(uid, main.UserRoleRequest(role="downloader"))
        self.assertEqual(cm.exception.status_code, 409)
        self.assertEqual(self.db.get_user(uid)["role"], "admin")

    def test_cannot_delete_only_admin_409(self):
        uid = self._create(username="admin", password="adminpass1", role="admin")["id"]
        with self.assertRaises(HTTPException) as cm:
            main.delete_user(uid)
        self.assertEqual(cm.exception.status_code, 409)
        self.assertIsNotNone(self.db.get_user(uid))

    def test_delete_ok(self):
        # An admin remains, so deleting the downloader is allowed.
        self._create(username="admin", password="adminpass1", role="admin")
        uid = self._create(username="bob")["id"]
        self.assertEqual(main.delete_user(uid)["status"], "ok")
        self.assertIsNone(self.db.get_user(uid))


class DownloaderRouteTest(_MainFixture):
    """The /downloader/* routes resolve SOULARR_URL/SOULARR_API_KEY from
    settings and delegate the HTTP to downloader.py. Here we verify the
    config wiring and response wrapping; downloader.py's own shaping is
    covered in test_downloader.py."""

    def test_status_resolves_url_and_passes_through(self):
        self.db.set_setting("config.SOULARR_URL", "http://host:8265")
        captured = {}

        def fake_status(base_url, **kw):
            captured["base_url"] = base_url
            return {"configured": True, "reachable": True, "state": "running"}

        with patch.object(main.downloader, "status", fake_status):
            result = main.downloader_status()
        self.assertEqual(captured["base_url"], "http://host:8265")
        self.assertEqual(result["state"], "running")

    def test_status_unconfigured_is_structured_not_500(self):
        with patch.dict(os.environ, {"SOULARR_URL": ""}, clear=False):
            result = main.downloader_status()
        self.assertFalse(result["configured"])
        self.assertFalse(result["reachable"])

    def test_command_forwards_action_url_and_key(self):
        self.db.set_setting("config.SOULARR_URL", "http://host:8265")
        captured = {}

        def fake_command(base_url, api_key, action, **kw):
            captured.update(base_url=base_url, api_key=api_key, action=action)
            return 200, {"ok": True, "command": action, "signalled": True}

        with patch.object(main.downloader, "command", fake_command), \
                patch.dict(os.environ, {"SOULARR_API_KEY": "sekret"}, clear=False):
            resp = main.downloader_run()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(captured,
                         {"base_url": "http://host:8265",
                          "api_key": "sekret", "action": "run"})
        body = json.loads(resp.body)
        self.assertTrue(body["ok"])

    def test_command_maps_each_action(self):
        # SOULARR_URL is set deliberately. Without it there are no download
        # workers, and any short-circuit before the forward -- the fleet layer
        # has one, and downloader.command has its own -- makes the mapping
        # unobservable, so the test would pass while asserting nothing.
        self.db.set_setting("config.SOULARR_URL", "http://host:8265")
        seen = []

        def fake_command(base_url, api_key, action, **kw):
            seen.append(action)
            return 200, {"ok": True, "command": action}

        with patch.object(main.downloader, "command", fake_command):
            main.downloader_run()
            main.downloader_pause()
            main.downloader_resume()
            main.downloader_import()
            main.downloader_stop()
        self.assertEqual(seen, ["run", "pause", "resume", "import", "stop"])

    def test_command_not_configured_returns_400(self):
        with patch.dict(os.environ,
                        {"SOULARR_URL": "", "SOULARR_API_KEY": ""}, clear=False):
            resp = main.downloader_pause()
        self.assertEqual(resp.status_code, 400)
        body = json.loads(resp.body)
        self.assertFalse(body["ok"])

    def test_command_upstream_error_status_preserved(self):
        self.db.set_setting("config.SOULARR_URL", "http://host:8265")

        def fake_command(base_url, api_key, action, **kw):
            return 502, {"ok": False, "upstream_status": 401, "error": "x"}

        with patch.object(main.downloader, "command", fake_command), \
                patch.dict(os.environ, {"SOULARR_API_KEY": "k"}, clear=False):
            resp = main.downloader_run()
        self.assertEqual(resp.status_code, 502)


class ReferenceSetAcceptanceTest(unittest.TestCase):
    """A3/D12: POST /artists is where identity is decided, so it is where the
    evidence has to arrive. Threaded through and logged here; A5 is what will
    actually consult it."""

    def _post(self, **body):
        payload = {"source": "musicbrainz", "source_artist_id": "mb-1",
                   "name": "Videoclub"}
        payload.update(body)
        with patch.object(main, "add_and_sync_artist") as add:
            add.return_value = {"status": "added", "artist_id": 7,
                                "albums_synced": 0}
            main.add_artist(main.ArtistAddRequest(**payload))
        return add.call_args.kwargs

    def test_a_reference_set_reaches_add_and_sync_artist(self):
        kwargs = self._post(reference_set={
            "version": 1, "origin": "files",
            "releases": [{"title": "Euphories", "barcode": "724384960629"}],
        })
        self.assertEqual(
            kwargs["reference_set"]["releases"][0]["barcode"], "724384960629")

    def test_absent_reference_set_passes_none(self):
        """Every existing caller omits it; they must be unaffected."""
        self.assertIsNone(self._post()["reference_set"])

    def test_none_valued_fields_are_stripped_before_the_hop(self):
        """exclude_none keeps the payload the shape referenceset.normalize
        produces -- a key present-but-null is not the same as absent, and A5
        reads presence."""
        kwargs = self._post(reference_set={
            "version": 1, "origin": "files",
            "releases": [{"title": "X", "isrc": "GBDUW0000059"}],
        })
        release = kwargs["reference_set"]["releases"][0]
        self.assertNotIn("barcode", release)
        self.assertEqual(release["isrc"], "GBDUW0000059")

    def test_a_junk_reference_set_is_rejected_by_validation(self):
        from pydantic import ValidationError
        with self.assertRaises(ValidationError):
            main.ArtistAddRequest(
                source="musicbrainz", source_artist_id="mb-1", name="V",
                reference_set={"releases": "not-a-list"})


class ReferenceSetThreadingTest(unittest.TestCase):
    """add_and_sync_artist accepts the parameter without consulting it."""

    def test_signature_accepts_reference_set(self):
        import inspect
        params = inspect.signature(sync.add_and_sync_artist).parameters
        self.assertIn("reference_set", params)
        self.assertIsNone(params["reference_set"].default,
                          "must default to None so existing callers are safe")




class DropIfEmptyAcceptanceTest(_MainFixture):
    """C70: the guard that drops an artist whose sync found no releases at all
    is opt-in, and until now `POST /artists` was the one door that could not
    ask for it. The 2026-08-05 production scan created 64 rows and 17 of them
    are empty shells; the whole rest of the database holds none.

    Opt-in stays opt-in. sync.py's recorded reason is that "found nothing"
    only means "wrong artist" when something GUESSED the identity -- the scan
    resolves folder names in bulk and is a guesser, the Add page was handed an
    artist a human picked. So the flag is per-request and defaults False.
    """

    def _post(self, *, result=None, **body):
        payload = {"source": "musicbrainz", "source_artist_id": "mb-1",
                   "name": "Videoclub"}
        payload.update(body)
        with patch.object(main, "add_and_sync_artist") as add:
            add.return_value = result or {
                "status": "ok", "existed_by": None, "artist_id": 7,
                "albums_synced": 3, "tracks_fetched": 0,
            }
            response = main.add_artist(main.ArtistAddRequest(**payload))
        return add.call_args.kwargs, response

    def test_drop_if_empty_reaches_add_and_sync_artist(self):
        kwargs, _ = self._post(drop_if_empty=True)
        self.assertIs(kwargs["drop_if_empty"], True)

    def test_absent_drop_if_empty_defaults_false(self):
        """Every existing caller omits it, and the Add page must keep the
        artist a human picked. Refusing that is a separate decision."""
        kwargs, _ = self._post()
        self.assertIs(kwargs["drop_if_empty"], False)

    def test_an_empty_verdict_is_reported_as_status_empty(self):
        _, response = self._post(drop_if_empty=True, result={
            "status": "empty", "existed_by": None, "artist_id": 4242,
            "albums_synced": 0, "tracks_fetched": 0, "cross_refs_written": {},
        })
        self.assertEqual(response["status"], "empty")

    def test_an_empty_verdict_reports_no_artist_id(self):
        """sync returns the id the row briefly held, for logging only -- it no
        longer exists. Handing it to a client invites a write against a
        deleted row."""
        _, response = self._post(drop_if_empty=True, result={
            "status": "empty", "existed_by": None, "artist_id": 4242,
            "albums_synced": 0, "tracks_fetched": 0, "cross_refs_written": {},
        })
        self.assertIsNone(response["artist_id"])

    def test_an_empty_verdict_never_reaches_the_want_scope(self):
        """_apply_want_scope dereferences artist_id and would want albums on a
        row that was just deleted."""
        with patch.object(main, "_apply_want_scope") as want:
            self._post(drop_if_empty=True, want="all", result={
                "status": "empty", "existed_by": None, "artist_id": 4242,
                "albums_synced": 0, "tracks_fetched": 0,
                "cross_refs_written": {},
            })
        want.assert_not_called()


class NamesakeCheckAcceptanceTest(_MainFixture):
    """`namesake_check`: POST /artists runs the importers' feed-MBID guard.

    tools/import_listenbrainz.py reaches Seekr through this door with the
    MBID ListenBrainz's chart credited, which is ListenBrainz's own
    name->id mapping -- the same feed-supplied identity that minted 48
    wrong-artist rows through the server importers on 2026-09-22. Opt-in,
    because this is also the operator's door: an MBID a human picked is
    added as told. The check itself is tested in
    test_import_namesake_guard.py; these cover the door.
    """

    FEED = "11111111-1111-1111-1111-111111111111"

    def _post(self, *, check=None, result=None, **body):
        payload = {"source": "musicbrainz", "source_artist_id": self.FEED,
                   "mb_id": self.FEED, "name": "Bob Marley"}
        payload.update(body)
        with patch.object(main, "add_and_sync_artist") as add, \
                patch.object(main, "supplied_mbid_namesake_check") as guard:
            add.return_value = result or {
                "status": "ok", "existed_by": None, "artist_id": 7,
                "albums_synced": 3, "tracks_fetched": 0,
            }
            if isinstance(check, Exception):
                guard.side_effect = check
            else:
                guard.return_value = check
            response = main.add_artist(main.ArtistAddRequest(**payload))
        return add, guard, response

    def test_absent_the_flag_nothing_is_checked(self):
        """The operator's door adds what it is told."""
        add, guard, _ = self._post(check={"refuse": {}})
        guard.assert_not_called()
        add.assert_called_once()

    def test_a_refusal_adds_nothing_and_reports_the_namesake(self):
        report = {"name": "Bob Marley", "existing": [{"id": 1866}],
                  "candidates": [{"mb_id": self.FEED,
                                  "disambiguation": "comedian"}]}
        add, _, response = self._post(namesake_check=True,
                                      check={"refuse": report})
        add.assert_not_called()
        self.assertEqual(response["status"], "namesake_refused")
        self.assertIsNone(response["artist_id"])
        self.assertEqual(response["namesake"], report)

    def test_a_refusal_never_reaches_the_want_scope(self):
        with patch.object(main, "_apply_want_scope") as want:
            self._post(namesake_check=True, want="all",
                       check={"refuse": {"name": "Bob Marley"}})
        want.assert_not_called()

    def test_a_proven_match_is_added_onto_the_held_row(self):
        held = "22222222-2222-2222-2222-222222222222"
        add, _, _ = self._post(namesake_check=True, check={
            "reuse": {"mb_id": held, "discogs_id": 77}})
        kw = add.call_args.kwargs
        self.assertEqual(kw["mb_id"], held)
        self.assertEqual(kw["source_artist_id"], held)
        self.assertEqual(kw["discogs_id"], 77)

    def test_no_clash_adds_as_before(self):
        add, guard, _ = self._post(namesake_check=True, check=None)
        guard.assert_called_once()
        self.assertEqual(add.call_args.kwargs["mb_id"], self.FEED)

    def test_musicbrainz_down_is_a_503_not_an_add(self):
        from fastapi import HTTPException
        from sources import SourceUnavailable
        with self.assertRaises(HTTPException) as caught:
            self._post(namesake_check=True, check=SourceUnavailable("down"))
        self.assertEqual(caught.exception.status_code, 503)

    def test_a_blocked_name_is_left_to_the_add_path(self):
        """add_and_sync_artist holds a blocked name as a placeholder; a
        namesake report must not pre-empt that."""
        self.db.add_artist_block(name="Bob Marley")
        add, guard, _ = self._post(namesake_check=True,
                                   check={"refuse": {}})
        guard.assert_not_called()
        add.assert_called_once()

    def test_the_real_check_refuses_end_to_end(self):
        """Unpatched guard, real database, fake MusicBrainz: a held
        'Bob Marley' and a feed MBID MB calls the comedian."""
        held = "22222222-2222-2222-2222-222222222222"
        self.db.add_artist(source="musicbrainz", source_artist_id=held,
                           name="Bob Marley", mb_id=held)

        class _MB:
            def get_strict(self, path, params=None):
                return {"id": NamesakeCheckAcceptanceTest.FEED,
                        "name": "Bob Marley", "disambiguation": "comedian",
                        "relations": []}
        main.sources.musicbrainz = _MB()
        with patch.object(main, "add_and_sync_artist") as add:
            response = main.add_artist(main.ArtistAddRequest(
                source="musicbrainz", source_artist_id=self.FEED,
                mb_id=self.FEED, name="Bob Marley", namesake_check=True))
        add.assert_not_called()
        self.assertEqual(response["status"], "namesake_refused")
        self.assertEqual(
            response["namesake"]["candidates"][0]["disambiguation"],
            "comedian")


class ScanEndpointTest(unittest.TestCase):
    """POST /scan and GET /scan/status.

    The runner itself is tested in test_collectionscan.py; what these cover is
    the surface: the bounds live on the model (not hand-rolled 400s), one run
    at a time, and a poll can never see a half-updated state.
    """

    def setUp(self):
        # One ScanRun backs BOTH surfaces (see collectionscan.SCAN_RUN), so
        # resetting it here resets the /ui/scan panel too — which is the point
        # of it being one object.
        main.SCAN_RUN.state = {"progress": None, "summary": None,
                               "error": None}
        # A prior test may have left it held.
        main.SCAN_RUN.release()
        # `sources` is a module global assigned in the lifespan, and the
        # storage backend resolves from the DB. Neither is what these tests are
        # about, and TestClient does not run the lifespan, so both are supplied
        # here -- run_scan is patched in every test, so nothing reads them.
        self._saved_sources = getattr(main, "sources", None)
        main.sources = object()
        self.addCleanup(setattr, main, "sources", self._saved_sources)
        patcher = patch.object(main.storage, "get_storage", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(main.app)

    def _post(self, **body):
        return self.client.post("/scan", json=body)

    # --- starting -----------------------------------------------------------

    def test_a_scan_starts_and_reports_accepted(self):
        with patch.object(main.collectionscan, "run_scan",
                          return_value={"stats": {}}) as run:
            r = self._post(add_artists=False)
        self.assertEqual(r.status_code, 202)
        self.assertTrue(r.json()["started"])
        self.assertTrue(run.called)

    def test_the_options_reach_the_runner(self):
        with patch.object(main.collectionscan, "run_scan",
                          return_value={"stats": {}}) as run:
            self._post(dry_run=True, incremental=True, add_artists=False,
                       monitor_mode="none", workers=3, diagnose=True,
                       tag_first=True)
        kwargs = run.call_args.kwargs
        self.assertTrue(kwargs["dry_run"])
        self.assertTrue(kwargs["incremental"])
        self.assertFalse(kwargs["add_artists"])
        self.assertEqual(kwargs["monitor_mode"], "none")
        self.assertEqual(kwargs["workers"], 3)
        self.assertTrue(kwargs["diagnose"])
        self.assertTrue(kwargs["tag_first"])
        self.assertIsNone(kwargs["artist_dirs"])

    # --- targeted (artist_dirs) ---------------------------------------------

    def test_artist_dirs_reach_the_runner_and_are_echoed(self):
        with patch.object(main.collectionscan, "run_scan",
                          return_value={"stats": {}}) as run:
            r = self._post(artist_dirs=["Radiohead", "AC_DC", "Radiohead"])
        self.assertEqual(r.status_code, 202)
        # Echoed so a client can tell this server from one that ignored the
        # field and started a full walk.
        self.assertEqual(r.json()["artist_dirs"], 2)
        self.assertEqual(run.call_args.kwargs["artist_dirs"],
                         ["Radiohead", "AC_DC", "Radiohead"])

    def test_a_full_scan_echoes_no_artist_dirs(self):
        with patch.object(main.collectionscan, "run_scan",
                          return_value={"stats": {}}):
            r = self._post()
        self.assertIsNone(r.json()["artist_dirs"])

    def test_a_bad_artist_dir_is_refused_not_dropped(self):
        for bad in ("", ".", "..", ".hidden", "A/B", "A\\B", "A\x00B"):
            with self.subTest(bad=bad), \
                    patch.object(main.collectionscan, "run_scan") as run:
                r = self._post(artist_dirs=["Fine", bad])
                self.assertEqual(r.status_code, 422)
                self.assertFalse(run.called)

    def test_an_empty_artist_dirs_list_is_refused(self):
        """Not read as "scan everything": a caller that computed no folders
        must not trigger the walk it was trying to avoid."""
        with patch.object(main.collectionscan, "run_scan") as run:
            r = self._post(artist_dirs=[])
        self.assertEqual(r.status_code, 422)
        self.assertFalse(run.called)

    def test_artist_dirs_are_capped(self):
        with patch.object(main.collectionscan, "run_scan") as run:
            r = self._post(artist_dirs=[f"a{i}" for i in range(
                main.MAX_SCAN_ARTIST_DIRS + 1)])
        self.assertEqual(r.status_code, 422)
        self.assertFalse(run.called)

    def test_the_retired_index_tracks_field_is_accepted_and_ignored(self):
        """Every scan indexes now. The collection agent's CLI deploys
        separately and an older one still sends the field; refusing it
        would break the agent's scan until both containers are rebuilt."""
        with patch.object(main.collectionscan, "run_scan",
                          return_value={"stats": {}}) as run:
            r = self._post(incremental=True, index_tracks=True)
        self.assertEqual(r.status_code, 202)
        self.assertNotIn("index_tracks", run.call_args.kwargs)

    def test_the_schema_no_longer_advertises_index_tracks(self):
        model = main.app.openapi()[
            "components"]["schemas"]["ScanRequest"]["properties"]
        self.assertNotIn("index_tracks", model)

    def test_a_second_scan_is_refused_while_one_runs(self):
        """Two concurrent scans would race on the same ownership writes and
        each record signatures the other's work invalidates."""
        self.assertTrue(main.SCAN_RUN.begin())
        try:
            r = self._post()
        finally:
            main.SCAN_RUN.release()
        self.assertEqual(r.status_code, 409)

    # --- validation ---------------------------------------------------------

    def test_workers_above_the_ceiling_is_422_not_400(self):
        """Bounds live on the model. Hand-rolled `if ...: raise
        HTTPException(400)` is what left two importers answering 400-with-a-
        string where everything else answered 422-with-a-structured-body, and
        advertising unbounded integers in the OpenAPI schema."""
        self.assertEqual(self._post(workers=10_000).status_code, 422)

    def test_workers_below_one_is_422(self):
        self.assertEqual(self._post(workers=0).status_code, 422)

    def test_an_unknown_monitor_mode_is_422(self):
        self.assertEqual(self._post(monitor_mode="sideways").status_code, 422)

    def test_the_schema_advertises_the_worker_bounds(self):
        """A generated client must not be able to send a value the server
        rejects. Generated directly rather than fetched: /openapi.json is
        gated behind SEEKR_ENABLE_DOCS so a public deploy does not advertise
        the API, and the bound is a property of the model either way."""
        model = main.app.openapi()[
            "components"]["schemas"]["ScanRequest"]["properties"]
        self.assertEqual(model["workers"]["maximum"], main.MAX_SCAN_WORKERS)
        self.assertEqual(model["workers"]["minimum"], 1)

    def test_the_schema_advertises_the_monitor_modes(self):
        model = main.app.openapi()[
            "components"]["schemas"]["ScanRequest"]["properties"]
        self.assertEqual(sorted(model["monitor_mode"]["enum"]),
                         ["all", "none", "selected"])

    # --- status -------------------------------------------------------------

    def test_status_is_idle_before_anything_runs(self):
        body = self.client.get("/scan/status").json()
        self.assertFalse(body["running"])
        self.assertIsNone(body["summary"])
        self.assertIsNone(body["error"])

    def test_status_reports_the_summary_when_the_run_finishes(self):
        with patch.object(main.collectionscan, "run_scan",
                          return_value={"stats": {"albums_marked_owned": 3}}):
            self._post()
        body = self.client.get("/scan/status").json()
        self.assertFalse(body["running"])
        self.assertEqual(body["summary"]["stats"]["albums_marked_owned"], 3)

    def test_a_failed_scan_reports_an_error_and_no_summary(self):
        with patch.object(main.collectionscan, "run_scan",
                          side_effect=RuntimeError("boom")):
            self._post()
        body = self.client.get("/scan/status").json()
        self.assertIsNone(body["summary"])
        self.assertIsNotNone(body["error"])

    def test_an_unreachable_collection_says_so_rather_than_failing_generically(self):
        """ScanAborted is its own type precisely so the surface can name the
        cause: nothing was scanned and nothing was written."""
        with patch.object(main.collectionscan, "run_scan",
                          side_effect=main.collectionscan.ScanAborted(
                              "agent unreachable")):
            self._post()
        body = self.client.get("/scan/status").json()
        self.assertIn("collection", body["error"].lower())

    def test_the_error_does_not_leak_an_exception_repr(self):
        """Detail stays in the log; the client gets a message. The same
        discipline sync_single applies, for the same reason -- a raw exception
        carries proxy URLs, paths and upstream internals."""
        with patch.object(main.collectionscan, "run_scan",
                          side_effect=RuntimeError(
                              "connect to http://100.64.0.38:8266 failed")):
            self._post()
        body = self.client.get("/scan/status").json()
        self.assertNotIn("100.64.0.38", body["error"])

    def test_progress_is_reported_while_running(self):
        seen = {}

        def slow(_sources, _db, _storage, **kwargs):
            kwargs["progress"](2, 10)
            seen["mid"] = main.scan_status()
            return {"stats": {}}

        with patch.object(main.collectionscan, "run_scan", side_effect=slow):
            self._post()
        self.assertEqual(seen["mid"]["progress"], {"done": 2, "total": 10})
        self.assertTrue(seen["mid"]["running"])

    def test_a_running_state_carrying_a_summary_still_reports_none(self):
        """The gate, tested directly.

        Two things keep a mid-run poll from flashing the previous run's
        result, and they are independent: the state machine never BUILDS a
        running state that carries a summary (every write replaces the dict
        wholesale, and the running ones set summary=None), and scan_status
        gates on `running` anyway. The invariant is asserted below; this
        asserts the gate, by constructing the state the invariant forbids. If
        a future edit makes such a state reachable, the gate is what stops it
        reaching a page, so it needs a test that does not depend on the
        invariant holding.
        """
        main.SCAN_RUN.state = {
            "progress": {"done": 1, "total": 10},
            "summary": {"stats": {"albums_marked_owned": 1}},
            "error": "a stale error too",
        }
        self.assertTrue(main.SCAN_RUN.begin())
        try:
            body = main.scan_status()
        finally:
            main.SCAN_RUN.release()
        self.assertTrue(body["running"])
        self.assertIsNone(body["summary"])
        self.assertIsNone(body["error"])

    def test_no_running_state_is_ever_built_carrying_a_summary(self):
        """The invariant behind the gate. Captures every state the job
        publishes and checks none of them is both running and carrying a
        result."""
        states = []

        def slow(_sources, _db, _storage, **kwargs):
            for done in range(1, 4):
                kwargs["progress"](done, 3)
                # `running` is now the lock rather than a field, so it is read
                # the way scan_status reads it: lock first, then state.
                states.append((main.SCAN_RUN.running,
                               dict(main.SCAN_RUN.state)))
            return {"stats": {}}

        with patch.object(main.collectionscan, "run_scan",
                          return_value={"stats": {"albums_marked_owned": 1}}):
            self._post()                      # leaves a summary behind
        with patch.object(main.collectionscan, "run_scan", side_effect=slow):
            self._post()
        self.assertTrue(states)
        for running, state in states:
            if running:
                self.assertIsNone(state["summary"])
                self.assertIsNone(state["error"])

    # --- cancelling ---------------------------------------------------------

    def test_cancelling_an_idle_scan_is_409(self):
        self.assertEqual(self.client.post("/scan/cancel").status_code, 409)

    def test_a_cancel_reaches_the_runner_as_should_stop(self):
        """The endpoint sets a flag; the runner polls it. Asserting the wiring
        rather than the flag is what catches an endpoint that sets a field
        nothing reads."""
        seen = {}

        def _capture(_sources, _db, _storage, **kwargs):
            seen["should_stop"] = kwargs.get("should_stop")
            return {"stats": {}}

        with patch.object(main.collectionscan, "run_scan",
                          side_effect=_capture):
            self._post()
        self.assertIsNotNone(seen["should_stop"])
        self.assertFalse(seen["should_stop"]())
        main.SCAN_RUN.cancelled.set()
        try:
            self.assertTrue(seen["should_stop"]())
        finally:
            main.SCAN_RUN.cancelled.clear()

    def test_status_reports_that_a_stop_was_asked_for(self):
        self.assertTrue(main.SCAN_RUN.begin())
        try:
            self.assertEqual(self.client.post("/scan/cancel").status_code, 202)
            self.assertTrue(main.scan_status()["cancelling"])
        finally:
            main.SCAN_RUN.release()

    def test_the_lock_is_released_even_when_the_run_raises(self):
        """Otherwise one failure wedges the endpoint until a restart."""
        with patch.object(main.collectionscan, "run_scan",
                          side_effect=RuntimeError("boom")):
            self._post()
        self.assertFalse(main.SCAN_RUN.running)
        with patch.object(main.collectionscan, "run_scan",
                          return_value={"stats": {}}):
            self.assertEqual(self._post().status_code, 202)


if __name__ == "__main__":
    unittest.main()
