"""Tests for the `seekr import-collection` machinery: Discogs search
disambiguation, source-lookup 404 tolerance, the 409 artist_id extractor,
ID3 tag readers (with a fake mutagen ID3), and the resolve/add/cache
helpers that drive per-artist import. These run against fake clients and
fake tag objects — no mutagen, no network, no real MP3s."""

from __future__ import annotations

import importlib.util
import sys
import threading
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_seekr_cli():
    cached = sys.modules.get("_seekr_cli_under_test")
    if cached is not None:
        return cached
    loader = SourceFileLoader("_seekr_cli_under_test", str(_REPO_ROOT / "seekr"))
    spec = importlib.util.spec_from_loader("_seekr_cli_under_test", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_seekr_cli_under_test"] = mod
    loader.exec_module(mod)
    return mod


cli = _load_seekr_cli()


class _FakeClient:
    """Maps (method, path) -> response. get/post route through it."""

    def __init__(self, get_map=None, post_map=None):
        self._get = get_map or {}
        self._post = post_map or {}
        self.posts = []

    def get(self, path, *, tolerate=(), **params):
        val = self._get.get(path)
        return val() if callable(val) else val

    def post(self, path, payload=None):
        self.posts.append((path, payload))
        val = self._post.get(path, {"status": "ok"})
        return val() if callable(val) else val


def _ctx(client, *, dry_run=False, monitor_mode="none", **caches):
    return cli._CollectionCtx(
        client=client,
        dry_run=dry_run,
        monitor_mode=monitor_mode,
        monitored_by_discogs=caches.get("by_discogs", {}),
        monitored_by_mb=caches.get("by_mb", {}),
        monitored_by_deezer=caches.get("by_deezer", {}),
        monitored_by_name=caches.get("by_name", {}),
        monitored_lock=threading.Lock(),
        stats={},
        stats_lock=threading.Lock(),
        unmatched=[],
        unmatched_lock=threading.Lock(),
    )


RG = "84e0fefe-ab7e-414c-a7d1-707ef357f3a4"
XREF_PATH = f"/sources/musicbrainz/release-groups/{RG}"


def _album(**kw):
    kw.setdefault("title", "Forever")
    kw.setdefault("year", 2015)
    kw.setdefault("path", "/music/Alesso/Forever (2015)")
    return cli.AlbumMeta(**kw)


class MatchAlbumViaXrefTest(unittest.TestCase):
    """The cross-namespace bridge: the folder's files carry a MusicBrainz
    release-group id, but the album row was supplied by Deezer or Discogs and
    holds no MB id at all, so neither cheap id tier can bind them. One MB
    lookup translates between the two id spaces.
    """

    def _run(self, candidates, *, xref=None, rgids=(RG,), client=None):
        client = client or _FakeClient(get_map={XREF_PATH: xref})
        ctx = _ctx(client)
        got = cli._match_album_via_xref(
            ctx, _album(mb_release_group_ids=list(rgids)), candidates)
        return got, ctx, client

    def test_binds_a_deezer_row_through_the_release_group(self):
        cand = {"id": 7, "title": "Forever", "deezer_album_id": 8244766,
                "discogs_master_id": None, "mb_release_group_id": None}
        got, _ctx_, _ = self._run(
            [cand], xref={"deezer_album_id": 8244766, "discogs_master_id": None})
        self.assertEqual(got, (cand, RG))

    def test_binds_a_discogs_row_through_the_release_group(self):
        cand = {"id": 8, "title": "Forever", "deezer_album_id": None,
                "discogs_master_id": 751852, "mb_release_group_id": None}
        got, _ctx_, _ = self._run(
            [cand], xref={"deezer_album_id": None, "discogs_master_id": 751852})
        self.assertEqual(got, (cand, RG))

    def test_no_match_when_the_ids_differ(self):
        cand = {"id": 9, "title": "Forever", "deezer_album_id": 1,
                "discogs_master_id": 2, "mb_release_group_id": None}
        got, _ctx_, _ = self._run(
            [cand], xref={"deezer_album_id": 999, "discogs_master_id": 888})
        self.assertIsNone(got)

    def test_a_release_group_with_no_links_is_not_a_match(self):
        # Nulls on both sides must not compare equal — that would bind the
        # first candidate that also happens to have no ids.
        cand = {"id": 10, "title": "Forever", "deezer_album_id": None,
                "discogs_master_id": None, "mb_release_group_id": None}
        got, _ctx_, _ = self._run(
            [cand], xref={"deezer_album_id": None, "discogs_master_id": None})
        self.assertIsNone(got)

    def test_no_lookup_without_a_release_group_id_in_the_tags(self):
        client = _FakeClient(get_map={XREF_PATH: {"deezer_album_id": 1}})
        got, _ctx_, client = self._run(
            [{"id": 1, "deezer_album_id": 1}], rgids=(), client=client)
        self.assertIsNone(got)

    def test_an_upstream_failure_is_swallowed(self):
        client = _FakeClient(get_map={XREF_PATH: cli._RequestFailed(502, "down")})
        got, ctx, _ = self._run(
            [{"id": 1, "deezer_album_id": 1, "discogs_master_id": None}],
            client=client)
        self.assertIsNone(got)
        self.assertEqual(ctx.stats.get("album_xref_api_failures"), 1)

    def test_a_numeric_release_group_id_is_never_looked_up(self):
        # beets writes the Discogs MASTER id into mb_releasegroupid for a
        # Discogs-sourced import, so the value is not a MusicBrainz id at all
        # and the lookup can only ever 400. The 2026-07-29 scan burned 10 such
        # round trips (3 of them on the literal '0' beets writes when a Discogs
        # release has no master).
        calls = []

        class _Counting(_FakeClient):
            def get(self, path, *, tolerate=(), **params):
                calls.append(path)
                return {"deezer_album_id": 1, "discogs_master_id": None}

        client = _Counting()
        ctx = _ctx(client)
        got = cli._match_album_via_xref(
            ctx, _album(mb_release_group_ids=["981863", "0"]),
            [{"id": 1, "deezer_album_id": 1, "discogs_master_id": None}])
        self.assertIsNone(got)
        self.assertEqual(calls, [])

    def test_a_uuid_alongside_a_numeric_id_is_still_looked_up(self):
        # Skipping the junk must not skip the real id sitting next to it.
        cand = {"id": 7, "title": "Forever", "deezer_album_id": 8244766,
                "discogs_master_id": None, "mb_release_group_id": None}
        got, _ctx_, _ = self._run(
            [cand], rgids=("0", RG),
            xref={"deezer_album_id": 8244766, "discogs_master_id": None})
        self.assertEqual(got, (cand, RG))

    def test_the_lookup_is_cached_across_albums(self):
        # Every album of a re-released artist can share a release group; paying
        # MusicBrainz's per-IP floor twice for the same id is pure waste.
        calls = []

        class _Counting(_FakeClient):
            def get(self, path, *, tolerate=(), **params):
                calls.append(path)
                return {"deezer_album_id": 8244766, "discogs_master_id": None}

        client = _Counting()
        ctx = _ctx(client)
        cand = {"id": 7, "title": "Forever", "deezer_album_id": 8244766,
                "discogs_master_id": None, "mb_release_group_id": None}
        for _ in range(3):
            cli._match_album_via_xref(
                ctx, _album(mb_release_group_ids=[RG]), [cand])
        self.assertEqual(len(calls), 1)


class _ParamClient:
    """Fake client that keys responses on the query params, and counts calls."""

    def __init__(self, responses=None):
        self.responses = responses or {}
        self.calls = []

    def get(self, path, *, tolerate=(), **params):
        self.calls.append((path, params))
        for key, val in params.items():
            if (key, str(val)) in self.responses:
                return self.responses[(key, str(val))]
        return []


GLOBAL_PATH = "/albums/by-source-id"


class MatchAlbumViaGlobalIdTest(unittest.TestCase):
    """The global id tier: find a release ANYWHERE in the library.

    Every tier above it compares against the discography of the artist the
    folder bound to, so a release filed under a different contributor is
    invisible — the normal case for a collaboration or a multi-composer
    compilation. 31 of the 2026-07-29 scan's 157 no-match albums were in
    exactly that state, 27 of them unowned.
    """

    def _album(self, **kw):
        kw.setdefault("title", "Marshmallows")
        kw.setdefault("year", 2016)
        kw.setdefault("path", "/music/Captain Hook, Freedom Fighters/x")
        return cli.AlbumMeta(**kw)

    def test_a_uuid_release_group_binds_without_a_title_check(self):
        # A UUID is globally unique, so a hit needs no corroboration — the
        # same rule _cache_hit_for_tag_id applies to artist ids. The stored
        # title legitimately differs from the folder's (§14.5).
        row = {"id": 9, "title": "Lady of the Stars", "artist_id": 3,
               "owned": 0}
        client = _ParamClient({("mb_release_group_id", RG): [row]})
        got = cli._match_album_via_global_id(
            _ctx(client), self._album(mb_release_group_ids=[RG]))
        self.assertEqual(got, [row])

    def test_a_numeric_id_must_agree_on_title(self):
        # Discogs and Deezer numeric id spaces overlap heavily, so a bare
        # integer is not an identity on its own. This is the album-level
        # twin of the artist-side collision guard.
        wrong = {"id": 10, "title": "Ready Or Not", "artist_id": 4, "owned": 0}
        client = _ParamClient({("deezer_album_id", "555"): [wrong],
                               ("discogs_master_id", "555"): [wrong]})
        ctx = _ctx(client)
        got = cli._match_album_via_global_id(
            ctx, self._album(tag_album_ids=["555"]))
        self.assertEqual(got, [])
        self.assertEqual(ctx.stats.get("albums_global_id_title_rejected"), 1)

    def test_a_numeric_id_whose_title_agrees_is_accepted(self):
        right = {"id": 11, "title": "Marshmallows", "artist_id": 5, "owned": 0}
        client = _ParamClient({("deezer_album_id", "555"): [right]})
        got = cli._match_album_via_global_id(
            _ctx(client), self._album(tag_album_ids=["555"]))
        self.assertEqual(got, [right])

    def test_every_row_carrying_the_id_is_returned(self):
        # The same release is routinely duplicated across contributor rows.
        # Owning only one leaves the other unowned and re-wantable (§5a).
        rows = [{"id": 1, "title": "X", "artist_id": 7, "owned": 1},
                {"id": 2, "title": "X", "artist_id": 8, "owned": 0}]
        client = _ParamClient({("mb_release_group_id", RG): rows})
        got = cli._match_album_via_global_id(
            _ctx(client), self._album(mb_release_group_ids=[RG]))
        self.assertEqual([r["id"] for r in got], [1, 2])

    def test_a_numeric_release_group_is_looked_up_as_a_discogs_master(self):
        # beets writes the Discogs MASTER id into its MusicBrainz-named
        # release-group field (§14.4).
        row = {"id": 12, "title": "Marshmallows", "artist_id": 6, "owned": 0}
        client = _ParamClient({("discogs_master_id", "981863"): [row]})
        got = cli._match_album_via_global_id(
            _ctx(client), self._album(mb_release_group_ids=["981863"]))
        self.assertEqual(got, [row])
        self.assertTrue(all(p.get("mb_release_group_id") is None
                            for _, p in client.calls))

    def test_the_zero_sentinel_is_never_looked_up(self):
        client = _ParamClient()
        got = cli._match_album_via_global_id(
            _ctx(client), self._album(mb_release_group_ids=["0"]))
        self.assertEqual(got, [])
        self.assertEqual(client.calls, [])

    def test_no_ids_costs_no_call(self):
        client = _ParamClient()
        self.assertEqual(
            cli._match_album_via_global_id(_ctx(client), self._album()), [])
        self.assertEqual(client.calls, [])

    def test_lookups_are_memoised_including_negatives(self):
        # A negative is the common case and must not be re-asked once per
        # album folder carrying the id.
        client = _ParamClient()
        ctx = _ctx(client)
        for _ in range(3):
            cli._match_album_via_global_id(
                ctx, self._album(mb_release_group_ids=[RG]))
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(ctx.stats.get("album_global_id_cache_hits"), 2)

    def test_an_api_failure_is_swallowed_and_not_cached(self):
        # A 502 is about the request, not the id; the next album deserves a
        # fresh attempt. Same contract as _release_group_xref.
        client = _ParamClient({("mb_release_group_id", RG):
                               cli._RequestFailed(502, "down")})
        ctx = _ctx(client)
        for _ in range(2):
            got = cli._match_album_via_global_id(
                ctx, self._album(mb_release_group_ids=[RG]))
            self.assertEqual(got, [])
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(ctx.stats.get("album_global_id_api_failures"), 2)


class NumericReleaseGroupIsNotAnIdTierTest(unittest.TestCase):
    """A numeric mb_releasegroupid is a Discogs MASTER id (§14.4, re-confirmed
    against beets.db: 1,489 such rows). Binding on it looks free and correct,
    and was built — then measured over the whole collection: 4 new bindings,
    none of them unowned, against 132 that disagree with the title tier and
    are largely wrong. A Discogs master is not a release identity. This test
    exists so nobody re-adds it from first principles."""

    def _match(self, rgids, candidates):
        return cli._match_album_by_tag_ids(
            _ctx(_FakeClient()), _album(mb_release_group_ids=list(rgids)),
            candidates)

    def test_a_numeric_release_group_does_not_bind_a_discogs_master(self):
        cand = {"id": 3, "title": "Ready Or Not",
                "discogs_master_id": 981863, "mb_release_group_id": None}
        self.assertIsNone(self._match(["981863"], [cand]))

    def test_a_uuid_release_group_still_binds_normally(self):
        cand = {"id": 5, "title": "Forever", "discogs_master_id": None,
                "mb_release_group_id": RG}
        self.assertEqual(self._match([RG], [cand]), cand)


class SearchArtistTest(unittest.TestCase):
    def _search(self, name, results):
        client = _FakeClient(get_map={"/artists/search": results})
        return cli.search_artist(client, name)

    def test_no_results_returns_none(self):
        self.assertIsNone(self._search("Nobody", []))

    def test_ambiguous_same_name_returns_none(self):
        # "Nirvana" + "Nirvana (2)" both match modulo the disambiguation
        # suffix — a bare folder name can't choose, so refuse to guess rather
        # than silently monitoring the wrong artist.
        self.assertIsNone(self._search("Nirvana", [
            {"name": "Nirvana (2)", "discogs_id": 2},
            {"name": "Nirvana", "discogs_id": 1},
        ]))

    def test_single_exact_match_resolves(self):
        # Unambiguous: one same-named artist (other results don't match).
        r = self._search("Portishead", [
            {"name": "Portishead", "discogs_id": 1},
            {"name": "Portishead Tribute", "discogs_id": 2},
        ])
        self.assertEqual(r["discogs_id"], 1)

    def test_lone_disambiguated_artist_is_findable(self):
        # Only a suffixed entry comes back: ignoring the suffix makes it match
        # the bare query, so it resolves instead of falling through.
        r = self._search("Dubstar", [{"name": "Dubstar (2)", "discogs_id": 5}])
        self.assertEqual(r["discogs_id"], 5)

    def test_falls_back_to_first_when_no_exact(self):
        r = self._search("X", [{"name": "Totally Other", "discogs_id": 9}])
        self.assertEqual(r["discogs_id"], 9)

    def test_failure_passes_through(self):
        client = _FakeClient(get_map={"/artists/search": cli._RequestFailed(500, "x")})
        self.assertTrue(cli.request_failed(cli.search_artist(client, "X")))


class ProcessCollectionCompilationTest(unittest.TestCase):
    def test_compilation_album_is_skipped(self):
        # A TCMP-flagged compilation album under a composer-list folder must be
        # skipped: no resolution/own attempt, and the skip stat is bumped.
        client = _FakeClient()
        ctx = _ctx(client)
        albums = {"Rainy Day Classical": cli.AlbumMeta(
            title="Rainy Day Classical", year=2025, path="/x",
            is_compilation=True,
        )}
        cli._process_collection_artist(
            ctx, "Antonio Vivaldi, Johann Sebastian Bach", albums,
        )
        self.assertEqual(client.posts, [])
        self.assertEqual(ctx.stats.get("albums_skipped_compilation_tag"), 1)


class FetchSourceArtistTest(unittest.TestCase):
    def test_200_returns_body(self):
        client = _FakeClient(get_map={"/sources/discogs/artists/5": {"id": 5, "name": "B"}})
        self.assertEqual(cli.fetch_discogs_artist(client, 5)["name"], "B")

    def test_404_returns_none(self):
        client = _FakeClient(get_map={"/sources/deezer/artists/5": cli._RequestFailed(404, "miss")})
        self.assertIsNone(cli.fetch_deezer_artist(client, 5))

    def test_500_returns_failure(self):
        client = _FakeClient(get_map={"/sources/musicbrainz/artists/u": cli._RequestFailed(500, "down")})
        self.assertTrue(cli.request_failed(cli.fetch_mb_artist(client, "u")))


class ExistingIdFrom409Test(unittest.TestCase):
    def test_int_artist_id(self):
        f = cli._RequestFailed(409, body={"detail": {"artist_id": 42}})
        self.assertEqual(cli._existing_id_from_409(f), 42)

    def test_string_artist_id_coerced(self):
        f = cli._RequestFailed(409, body={"detail": {"artist_id": "42"}})
        self.assertEqual(cli._existing_id_from_409(f), 42)

    def test_missing_returns_none(self):
        self.assertIsNone(cli._existing_id_from_409(cli._RequestFailed(409, body={})))

    def test_non_dict_detail_returns_none(self):
        f = cli._RequestFailed(409, body={"detail": "just a string"})
        self.assertIsNone(cli._existing_id_from_409(f))


class _FakeFrame:
    def __init__(self, desc, text):
        self.desc = desc
        self.text = text if isinstance(text, list) else [text]


class _FakeID3:
    """Callable like mutagen.id3.ID3(path): returns an object with getall."""

    def __init__(self, frames):
        self._frames = frames

    def __call__(self, path):
        return SimpleNamespace(getall=lambda key: self._frames if key == "TXXX" else [])


class _ID3NoHeader(Exception):
    pass


class ReadTagIdsTest(unittest.TestCase):
    def test_reads_album_artist_id_preferred(self):
        frames = [
            _FakeFrame(cli._ALBUM_ARTIST_ID_DESC, ["uuid-aa"]),
            _FakeFrame(cli._TRACK_ARTIST_ID_DESC, ["uuid-tt"]),
        ]
        ids = cli._read_artist_ids_from_file(Path("x.mp3"), _FakeID3(frames), _ID3NoHeader)
        self.assertEqual(ids, ["uuid-aa"])

    def test_falls_back_to_track_artist_id(self):
        frames = [_FakeFrame(cli._TRACK_ARTIST_ID_DESC, ["uuid-tt"])]
        ids = cli._read_artist_ids_from_file(Path("x.mp3"), _FakeID3(frames), _ID3NoHeader)
        self.assertEqual(ids, ["uuid-tt"])

    def test_no_header_returns_empty(self):
        def boom(path):
            raise _ID3NoHeader()
        self.assertEqual(
            cli._read_artist_ids_from_file(Path("x"), boom, _ID3NoHeader), [],
        )

    def test_reads_album_ids(self):
        frames = [
            _FakeFrame(cli._ALBUM_RELEASE_GROUP_ID_DESC, ["rg-1"]),
            _FakeFrame(cli._ALBUM_ID_DESC, ["alb-1"]),
        ]
        rg, alb = cli._read_album_ids_from_file(Path("x.mp3"), _FakeID3(frames), _ID3NoHeader)
        self.assertEqual((rg, alb), (["rg-1"], ["alb-1"]))


class LookupAndCacheTest(unittest.TestCase):
    def test_lookup_by_each_cross_ref(self):
        rec = cli.ArtistRecord(artist_id=5, name="A", discogs_id=10)
        ctx = _ctx(_FakeClient(), by_discogs={10: rec})
        resolved = cli.ResolvedArtist(
            source="discogs", source_artist_id="10", name="A", discogs_id=10,
        )
        self.assertIs(cli._lookup_existing_artist(ctx, resolved), rec)

    def test_register_populates_all_maps(self):
        ctx = _ctx(_FakeClient())
        rec = cli.ArtistRecord(
            artist_id=5, name="A", discogs_id=10, mb_id="u", deezer_id=20,
        )
        cli._register_in_cache(ctx, rec)
        self.assertIs(ctx.monitored_by_discogs[10], rec)
        self.assertIs(ctx.monitored_by_mb["u"], rec)
        self.assertIs(ctx.monitored_by_deezer[20], rec)
        self.assertIn(cli.artist_lookup_key("A"), ctx.monitored_by_name)


class AddResolvedArtistTest(unittest.TestCase):
    def _resolved(self):
        return cli.ResolvedArtist(
            source="discogs", source_artist_id="10", name="New", discogs_id=10,
        )

    def test_dry_run_registers_placeholder(self):
        ctx = _ctx(_FakeClient(), dry_run=True)
        self.assertEqual(cli._add_resolved_artist(ctx, self._resolved()), -1)
        self.assertEqual(ctx.stats.get("artists_added"), 1)

    def test_success(self):
        client = _FakeClient(post_map={"/artists": {"artist_id": 99, "albums_synced": 4}})
        ctx = _ctx(client)
        self.assertEqual(cli._add_resolved_artist(ctx, self._resolved()), 99)
        self.assertEqual(ctx.stats.get("artists_added"), 1)
        self.assertIn(10, ctx.monitored_by_discogs)

    def test_409_with_existing_id(self):
        failed = cli._RequestFailed(409, body={"detail": {"artist_id": 77}})
        client = _FakeClient(post_map={"/artists": failed})
        ctx = _ctx(client)
        self.assertEqual(cli._add_resolved_artist(ctx, self._resolved()), 77)
        self.assertEqual(ctx.stats.get("artists_already_monitored"), 1)

    def test_409_without_id_is_api_failure(self):
        failed = cli._RequestFailed(409, body={"detail": {}})
        client = _FakeClient(post_map={"/artists": failed})
        ctx = _ctx(client)
        self.assertIsNone(cli._add_resolved_artist(ctx, self._resolved()))
        self.assertEqual(ctx.stats.get("artists_api_failures"), 1)

    def test_transient_failure(self):
        client = _FakeClient(post_map={"/artists": cli._RequestFailed(503, "down")})
        ctx = _ctx(client)
        self.assertIsNone(cli._add_resolved_artist(ctx, self._resolved()))
        self.assertEqual(ctx.stats.get("artists_api_failures"), 1)

    def test_permanent_failure(self):
        client = _FakeClient(post_map={"/artists": cli._RequestFailed(400, "bad")})
        ctx = _ctx(client)
        self.assertIsNone(cli._add_resolved_artist(ctx, self._resolved()))
        self.assertEqual(ctx.stats.get("artists_add_rejected"), 1)


class ResolveFromNameTest(unittest.TestCase):
    def test_bucket_folder_skipped(self):
        ctx = _ctx(_FakeClient())
        self.assertIsNone(cli._resolve_from_name(ctx, "Various Artists"))
        self.assertEqual(ctx.stats.get("albums_skipped_compilation_name"), 1)

    def test_resolves_real_artist(self):
        client = _FakeClient(get_map={
            "/artists/search": [{"name": "Radiohead", "discogs_id": 3, "thumb": None}],
        })
        ctx = _ctx(client)
        resolved = cli._resolve_from_name(ctx, "Radiohead")
        self.assertEqual(resolved.discogs_id, 3)

    def test_no_results_counted(self):
        client = _FakeClient(get_map={"/artists/search": []})
        ctx = _ctx(client)
        self.assertIsNone(cli._resolve_from_name(ctx, "Ghost"))
        self.assertEqual(ctx.stats.get("name_search_no_results"), 1)


class ProcessCollectionArtistPathTest(unittest.TestCase):
    """The own POST from import-collection carries the album dir relative
    to the music root, and already-owned rows get their path backfilled."""

    def _setup(self, *, owned, db_path=None):
        rec = cli.ArtistRecord(artist_id=1, name="Portishead", discogs_id=5)
        row = {"id": 10, "title": "Dummy", "year": 1994, "owned": owned}
        if db_path is not None:
            row["path"] = db_path
        client = _FakeClient(get_map={
            "/artists/search": [
                {"name": "Portishead", "discogs_id": 5, "thumb": None}],
            "/artists/1/albums": [row],
        })
        ctx = _ctx(client, by_discogs={5: rec})
        ctx.music_root = Path("/music")
        album = cli.AlbumMeta(
            title="Dummy", year=1994,
            path=str(Path("/music/Portishead/Dummy (1994)")),
        )
        return client, ctx, album

    def test_own_post_carries_relpath(self):
        client, ctx, album = self._setup(owned=0)
        cli._process_collection_artist(ctx, "Portishead", {"Dummy": album})
        self.assertIn(
            ("/albums/10/own", {"path": "Portishead/Dummy (1994)"}),
            client.posts,
        )

    def test_already_owned_without_path_backfills(self):
        client, ctx, album = self._setup(owned=1)
        cli._process_collection_artist(ctx, "Portishead", {"Dummy": album})
        self.assertIn(
            ("/albums/10/own", {"path": "Portishead/Dummy (1994)"}),
            client.posts,
        )
        self.assertEqual(ctx.stats.get("albums_path_updated"), 1)

    def test_already_owned_with_matching_path_no_post(self):
        client, ctx, album = self._setup(
            owned=1, db_path="Portishead/Dummy (1994)")
        cli._process_collection_artist(ctx, "Portishead", {"Dummy": album})
        self.assertEqual(
            [p for p in client.posts if p[0].endswith("/own")], [])


class ReferenceSetPayloadTest(unittest.TestCase):
    """A3: the evidence an owned artist arrives with, built from every folder
    it has rather than only the album being resolved."""

    def test_build_uses_every_album_the_artist_has(self):
        """R9's two-release corroboration needs more than the album being
        resolved, and _process_collection_artist already holds them all."""
        albums = {
            "Discovery": cli.AlbumMeta(
                title="Discovery", year=2001, path="/a",
                mb_release_group_ids=["rg-1"]),
            "Homework": cli.AlbumMeta(
                title="Homework", year=1997, path="/b", barcode="724384960629"),
        }
        payload = cli._build_reference_set(albums)
        self.assertEqual(payload["version"], cli.REFERENCE_SET_VERSION)
        self.assertEqual(payload["origin"], "files")
        self.assertEqual(len(payload["releases"]), 2)

    def test_compilations_are_excluded(self):
        """Spec 5.8 trap 1: a various-artists release resolves to 'Various
        Artists' or an arbitrary contributor and would argue for the wrong
        artist."""
        albums = {
            "Now 42": cli.AlbumMeta(
                title="Now 42", year=1999, path="/a",
                is_compilation=True, barcode="724384960629"),
        }
        self.assertEqual(cli._build_reference_set(albums)["releases"], [])

    def test_a_release_with_no_evidence_is_omitted(self):
        """A title alone is what the name search already gives us."""
        albums = {"X": cli.AlbumMeta(title="X", year=2000, path="/a")}
        self.assertEqual(cli._build_reference_set(albums)["releases"], [])

    def test_track_signal_alone_counts_as_evidence(self):
        """It is the bridge's input, and an owned folder with no release key
        still supplies it."""
        albums = {"X": cli.AlbumMeta(
            title="X", year=2000, path="/a",
            track_titles=["A", "B"], track_durations=[100, 200])}
        releases = cli._build_reference_set(albums)["releases"]
        self.assertEqual(len(releases), 1)
        self.assertEqual(releases[0]["track_titles"], ["A", "B"])

    def test_namespace_travels_with_the_keys(self):
        """13.28: a catno is a key only inside its own source's namespace, so
        A5 must know which source issued the spelling."""
        albums = {"Discovery": cli.AlbumMeta(
            title="Discovery", year=2001, path="/a",
            artist_ids=["c8b03190-306c-4120-bb0b-6f2ebfc06ea9"],
            catalognum="7243 8496062 9", label="Virgin")}
        release = cli._build_reference_set(albums)["releases"][0]
        self.assertEqual(release["source"], "musicbrainz")
        self.assertEqual(release["artist_id"],
                         "c8b03190-306c-4120-bb0b-6f2ebfc06ea9")

    def test_a_numeric_artist_id_gets_no_namespace(self):
        """Numeric means Deezer OR Discogs and the tag does not say which.
        Unset makes A5 skip the catno route; a wrong guess makes it look up
        nonsense in the wrong namespace."""
        albums = {"X": cli.AlbumMeta(
            title="X", year=2000, path="/a", artist_ids=["4085"],
            catalognum="ABC 1", label="Verve")}
        release = cli._build_reference_set(albums)["releases"][0]
        self.assertNotIn("source", release)
        self.assertEqual(release["artist_id"], "4085")

    def test_empty_collection_yields_an_empty_envelope(self):
        payload = cli._build_reference_set({})
        self.assertEqual(payload["releases"], [])
        self.assertEqual(payload["version"], cli.REFERENCE_SET_VERSION)


class ReferenceSetIsSentTest(unittest.TestCase):
    def test_reference_set_rides_along_with_post_artists(self):
        client = _FakeClient(post_map={"/artists": {"artist_id": 7}})
        ctx = _ctx(client)
        resolved = cli.ResolvedArtist(
            source="musicbrainz", source_artist_id="mb-1", name="Daft Punk",
            mb_id="mb-1",
            reference_set={"version": cli.REFERENCE_SET_VERSION,
                           "origin": "files",
                           "releases": [{"barcode": "724384960629"}]},
        )
        cli._add_resolved_artist(ctx, resolved)
        body = [p[1] for p in client.posts if p[0] == "/artists"][0]
        self.assertEqual(body["reference_set"]["releases"][0]["barcode"],
                         "724384960629")

    def test_an_empty_reference_set_is_not_sent(self):
        """Omitted rather than sent as an empty envelope: a server too old to
        know the field ignores it, so a new CLI against an old server loses
        the evidence and nothing else."""
        client = _FakeClient(post_map={"/artists": {"artist_id": 7}})
        ctx = _ctx(client)
        resolved = cli.ResolvedArtist(
            source="musicbrainz", source_artist_id="mb-1", name="Daft Punk",
            mb_id="mb-1",
            reference_set={"version": cli.REFERENCE_SET_VERSION,
                           "origin": "files", "releases": []},
        )
        cli._add_resolved_artist(ctx, resolved)
        body = [p[1] for p in client.posts if p[0] == "/artists"][0]
        self.assertNotIn("reference_set", body)

    def test_no_reference_set_at_all_is_not_sent(self):
        client = _FakeClient(post_map={"/artists": {"artist_id": 7}})
        ctx = _ctx(client)
        resolved = cli.ResolvedArtist(
            source="musicbrainz", source_artist_id="mb-1", name="Daft Punk",
            mb_id="mb-1")
        cli._add_resolved_artist(ctx, resolved)
        body = [p[1] for p in client.posts if p[0] == "/artists"][0]
        self.assertNotIn("reference_set", body)


if __name__ == "__main__":
    unittest.main()
