"""Tests for sources/discogs.py.

Discogs was historically the anchor source (found via search_artists), but
now also exposes a conservative resolve_artist used to back-fill a Discogs
cross-reference for artists anchored elsewhere — see ResolveArtistTest for
the exact-name-only matching that guards against wrong outbound links. The
other bug-prone surface here is:

  - list_albums filtering (role=Main, type=master) and pagination
  - _classify_release format/description sniffing
  - tracklist parsing: vinyl-side -> medium mapping, disc/position parsing,
    heading skipping, and the missing/duplicate position renumbering

These are mostly pure functions, so the tests exercise them directly.

list_albums raises DiscogsError on a transport failure (get() -> None),
matching MusicBrainz.list_albums, so a dropped request can't silently
truncate a discography and let sync stamp synced_at. A legitimate 200-OK
with no master releases still yields nothing without raising.
"""

from __future__ import annotations

import contextlib
import threading
import time
import unittest
from unittest.mock import patch

import requests

from matching import normalize_title
from sources import RateLimiter, SourceUnavailable
from sources.lookupcache import clear_all_caches
from sources.discogs import (
    _MAX_DETAIL_WORKERS,
    _MAX_PAGE_WORKERS,
    DiscogsClient,
    DiscogsError,
    _Prefetch,
    _parse_position,
    _parse_tracklist,
    _vinyl_side_to_medium,
    clean_profile_markup,
    primary_image,
)


def _make_client() -> DiscogsClient:
    return DiscogsClient(token="", user_agent="seekr-test/1.0 ( test@example.com )")


def _master(id_, title, year=2000, role="Main", formats=None, main_release=None):
    item = {
        "id": id_,
        "title": title,
        "year": year,
        "type": "master",
        "role": role,
        "formats": formats or [],
    }
    if main_release is not None:
        item["main_release"] = main_release
    return item


# ---------------------------------------------------------------------------
# list_albums
# ---------------------------------------------------------------------------


class _FakeResp:
    """Minimal requests.Response stand-in, mirroring test_base_client's."""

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


def _client_over_http(outcomes) -> DiscogsClient:
    """A client whose HTTP layer is faked at the SESSION, not at get().

    Patching `get` presupposes the very mapping under test -- a 404 is only a
    404 once it has been through the response handling. These tests drive the
    whole path so the status code itself is the input.
    """
    client = _make_client()
    client._pool._lanes[0].session = _FakeSession(outcomes)
    # The session is fake but the rate limiter is not: Discogs ships
    # min_sleep=1.0, so every faked request still slept a real second. Zero it
    # the way test_base_client does -- the throttle has its own tests, and
    # paying it here only measures time.sleep.
    for lane in client._pool._lanes:
        lane.limiter = RateLimiter(min_sleep=0, max_sleep=0)
    return client


class NonexistentArtistTest(unittest.TestCase):
    """A Discogs artist id that 404s does not exist, and that is an ANSWER.

    `sync._catalogue_titles` abstains from a stage 2b tie whenever a rival's
    catalogue could not be read, because an outage must never let the rival
    that *did* answer win by default. It justifies that rule by asserting
    that all three clients already draw the distinction -- "an artist the
    source does not know yields NOTHING without raising (Deezer's code-800
    envelope, a Discogs/MusicBrainz 404)". Discogs did not: `get` is the
    lossy `get_json`, which maps 404, 500 and a read timeout all to None, and
    `list_albums` raised on the None. So a rival that provably is not an
    artist blocked the decision instead of losing it.

    Measured over the finished verdict census: 19 of 169 Discogs `tie`
    refusals (11.2%) carry at least one nonexistent rival, and 18 of those
    would be left with exactly one live rival. Discogs artist `194` alone
    accounts for 8 of them.
    """

    def test_404_on_the_first_page_yields_nothing_without_raising(self):
        client = _client_over_http([_FakeResp(404, text="not found")])
        self.assertEqual(list(client.list_albums(194)), [])

    def test_404_partway_through_pagination_still_raises(self):
        """Page 1 answered, so the artist exists. A 404 after that cannot
        mean "no such artist" -- it is a truncated read, and yielding the
        first page as if it were the whole discography is the bias the
        raise-on-partial-page rule exists to prevent."""
        page1 = _FakeResp(200, {
            "releases": [_master(1, "A")], "pagination": {"pages": 2},
        })
        client = _client_over_http([page1, _FakeResp(404, text="gone")])
        with self.assertRaises(DiscogsError):
            list(client.list_albums(123))

    def test_500_still_raises(self):
        """The narrow point is 404 vs everything else. A server error is
        still an outage and must still abstain."""
        client = _client_over_http([_FakeResp(500, text="boom")])
        with self.assertRaises(DiscogsError):
            list(client.list_albums(123))

    def test_read_timeout_still_raises(self):
        client = _client_over_http(
            [requests.exceptions.ReadTimeout("slow")])
        with self.assertRaises(DiscogsError):
            list(client.list_albums(123))

    def test_the_release_classify_lookup_stays_lossy(self):
        """A master's format lookup degrades to 'Album' on failure rather
        than raising -- unlike a listing page it is not evidence of a
        truncated discography -- so it must NOT be moved onto the strict path
        along with the listing."""
        listing = _FakeResp(200, {
            "releases": [_master(1, "A", main_release=9)],
            "pagination": {"pages": 1},
        })
        client = _client_over_http([listing, _FakeResp(500, text="boom")])
        result = list(client.list_albums(1, classify=True))
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][0].release_type, "Album")


#: Discogs answered 404. Distinct from None, which is a request that failed:
#: telling those two apart is what `get_strict` is for, so a fake that
#: conflated them could not test the thing under test.
_NOT_FOUND = object()


class _Responses:
    """Serves ONE queue to both `get` and `get_strict`.

    A test here is describing what Discogs returns, in order — not which
    wrapper asked for it. `list_albums` reads its listing pages through
    `get_strict` (a 404 is an answer) and a master's format lookup through
    `get` (a failure there degrades to 'Album'), so a queue bound to one
    method could no longer express a run that uses both.
    """

    def __init__(self, outcomes):
        self._outcomes = list(outcomes)
        self.call_count = 0

    def _next(self):
        self.call_count += 1
        if not self._outcomes:
            raise AssertionError("unexpected extra Discogs request")
        return self._outcomes.pop(0)

    def get(self, path, params=None):
        outcome = self._next()
        return None if outcome is _NOT_FOUND else outcome

    def get_strict(self, path, params=None):
        outcome = self._next()
        if outcome is _NOT_FOUND:
            return None
        if outcome is None:
            raise SourceUnavailable("discogs: request did not answer")
        return outcome


@contextlib.contextmanager
def _responses(client, outcomes):
    served = _Responses(outcomes)
    with patch.object(client, "get", side_effect=served.get),          patch.object(client, "get_strict", side_effect=served.get_strict):
        yield served


class ListAlbumsTest(unittest.TestCase):
    def _list(self, pages):
        """pages: what Discogs returns, in sequence. See _Responses."""
        client = _make_client()
        with _responses(client, pages):
            return list(client.list_albums(123))

    def test_raises_on_transport_failure(self):
        client = _make_client()
        with _responses(client, [None]):
            with self.assertRaises(DiscogsError):
                list(client.list_albums(123))

    def test_raises_on_failure_partway_through_pagination(self):
        """A page-2 failure must raise, not silently truncate the
        discography after page 1's results."""
        page1 = {"releases": [_master(1, "A")], "pagination": {"pages": 2}}
        client = _make_client()
        with _responses(client, [page1, None]):
            with self.assertRaises(DiscogsError):
                list(client.list_albums(123))

    def test_missing_pagination_block_raises(self):
        """`pages` is what tells "that was everything" apart from "that was
        page 1 of 9". Defaulting a missing count to 1 ended pagination
        immediately, so the discography was truncated to the first 100
        releases, no error was raised, and sync stamped synced_at on the
        truncated result."""
        page = {"releases": [_master(i, f"R{i}") for i in range(100)]}
        client = _make_client()
        with _responses(client, [page]):
            with self.assertRaises(DiscogsError):
                list(client.list_albums(123))

    def test_non_integer_pages_raises(self):
        page = {"releases": [_master(1, "A")], "pagination": {"pages": None}}
        client = _make_client()
        with _responses(client, [page]):
            with self.assertRaises(DiscogsError):
                list(client.list_albums(123))

    def test_empty_releases_without_pagination_does_not_raise(self):
        """An empty page has nothing to truncate, so a missing pagination
        block there is not evidence of a lost discography — it must stay the
        'artist has no releases' path rather than becoming an error that
        blocks synced_at forever."""
        self.assertEqual(self._list([{"releases": []}]), [])

    def test_empty_releases_does_not_raise(self):
        """A legitimate 200-OK with no master releases yields nothing."""
        result = self._list([{"releases": [], "pagination": {"pages": 1}}])
        self.assertEqual(result, [])

    def test_yields_album_and_master_id(self):
        result = self._list([{
            "releases": [_master(555, "The Record", year=1999)],
            "pagination": {"pages": 1},
        }])
        self.assertEqual(len(result), 1)
        album, master_id = result[0]
        self.assertEqual(master_id, 555)
        self.assertEqual(album.title, "The Record")
        self.assertEqual(album.year, 1999)
        # source_album_id is the RELEASE this album maps to, which for a
        # master is its main_release. A master id is NOT a release id — the
        # two id spaces overlap and resolve to unrelated records — so a
        # master with no main_release has no release id at all.
        self.assertIsNone(album.source_album_id)

    def test_skips_non_main_role(self):
        # Standalone releases (type="release") with role=Main ARE now included;
        # only non-Main roles are skipped.
        result = self._list([{
            "releases": [
                _master(1, "Keep — master/Main"),
                {"id": 2, "title": "Standalone single", "type": "release",
                 "role": "Main"},
                {"id": 3, "title": "Appearance", "type": "master",
                 "role": "Appearance"},
            ],
            "pagination": {"pages": 1},
        }])
        # master_ids: 1 for the master, None for the standalone release
        self.assertEqual([m for _, m in result], [1, None])
        self.assertEqual(result[1][0].title, "Standalone single")

    def test_standalone_release_has_none_master_id(self):
        result = self._list([{
            "releases": [
                {"id": 99, "title": "Old Single", "type": "release",
                 "role": "Main", "year": 1975, "formats": []},
            ],
            "pagination": {"pages": 1},
        }])
        self.assertEqual(len(result), 1)
        album, master_id = result[0]
        self.assertIsNone(master_id)
        self.assertEqual(album.title, "Old Single")
        self.assertEqual(album.source_album_id, "99")

    def _standalone_type(self, fmt):
        """release_type of a type='release' listing item carrying `format`."""
        result = self._list([{
            "releases": [
                {"id": 99, "title": "R", "type": "release", "role": "Main",
                 "format": fmt},
            ],
            "pagination": {"pages": 1},
        }])
        return result[0][0].release_type

    def test_standalone_release_typed_from_its_format_string(self):
        # type='release' listing items carry a flat `format` STRING, never
        # the `formats` list the classifier used to read — which is why every
        # Discogs-sourced album in the library came out as 'Album'. No extra
        # request is needed for these.
        self.assertEqual(self._standalone_type('7", 45 RPM, Single'), "Single")
        self.assertEqual(self._standalone_type('12", 33 ⅓ RPM, EP'), "EP")
        self.assertEqual(self._standalone_type("CD, Album, Compilation"),
                         "Compilation")
        self.assertEqual(self._standalone_type("CD, Album"), "Album")

    def test_format_string_promo_single_still_reads_as_single(self):
        # The real shape of Discogs release 10477295.
        self.assertEqual(self._standalone_type('7", Promo, Smplr, Single'),
                         "Single")

    def test_missing_format_string_falls_back_to_album(self):
        self.assertEqual(self._standalone_type(None), "Album")

    def test_format_string_abbreviations(self):
        # The flat string abbreviates: 'Comp' is the second most common
        # descriptor in a real catalogue after 'Promo'.
        self.assertEqual(self._standalone_type("CD, Comp, Promo"),
                         "Compilation")
        self.assertEqual(self._standalone_type('12", Maxi-Single'), "Single")

    def test_medium_alone_does_not_imply_a_type(self):
        # A 7" is usually a single but Discogs says so explicitly when it is;
        # guessing from the medium would mistype EPs and one-sided oddities.
        self.assertEqual(self._standalone_type('7", Promo'), "Album")

    def test_ep_matches_whole_tokens_only(self):
        self.assertEqual(self._standalone_type("CD, Deep Listening"), "Album")

    def test_master_maps_to_its_main_release_not_its_own_id(self):
        # Discogs master ids and release ids are separate spaces that
        # overlap: master 21070 is The Cure's 'Killing An Arab' while
        # release 21070 is an unrelated Maas record. Storing a master id as
        # a release id would fetch another artist's tracklist.
        result = self._list([
            {"releases": [_master(21070, "Killing An Arab", main_release=424930)],
             "pagination": {"pages": 1}},
            {"formats": [{"name": "Vinyl", "descriptions": ["7\"", "Single"]}]},
        ])
        album, master_id = result[0]
        self.assertEqual(master_id, 21070)
        self.assertEqual(album.source_album_id, "424930")

    def test_master_type_comes_from_its_main_release(self):
        # The listing carries no format data for masters, and the master page
        # has no `formats` either — only the release page does.
        result = self._list([
            {"releases": [_master(1, "Single Record", main_release=99)],
             "pagination": {"pages": 1}},
            {"formats": [{"name": "Vinyl", "descriptions": ["7\"", "Single"]}]},
        ])
        self.assertEqual(result[0][0].release_type, "Single")

    def test_classify_false_skips_the_detail_request(self):
        # _anchor_titles islices 100 items purely for their titles. Paying a
        # release lookup per master there would turn a bounded probe into up
        # to 100 extra requests on the artist-add path.
        client = _make_client()
        page = {
            "releases": [_master(i, f"R{i}", main_release=900 + i)
                         for i in range(5)],
            "pagination": {"pages": 1},
        }
        with _responses(client, [page]) as g:
            result = list(client.list_albums(123, classify=False))
        self.assertEqual(g.call_count, 1)
        self.assertEqual(len(result), 5)
        # The release id is still resolved — it costs nothing and callers
        # that store it must not get a different answer.
        self.assertEqual(result[0][0].source_album_id, "900")
        self.assertTrue(all(a.release_type == "Album" for a, _ in result))

    def test_known_type_skips_the_master_lookup(self):
        # The typing lookup is one request per master on EVERY sync. Once a
        # row has been typed, the stored answer is reused instead.
        client = _make_client()
        page = {
            "releases": [_master(1, "Killing An Arab", main_release=424930)],
            "pagination": {"pages": 1},
        }
        with _responses(client, [page]) as g:
            result = list(client.list_albums(
                123, known_types={normalize_title("Killing An Arab"): "Single"},
            ))
        self.assertEqual(g.call_count, 1)
        self.assertEqual(result[0][0].release_type, "Single")

    def test_known_type_is_replayed_not_downgraded(self):
        # upsert_albums lets Discogs overwrite release_type, so a skipped
        # lookup must re-send the stored value. Yielding the 'Album' default
        # would clobber a correct Single on every sync.
        client = _make_client()
        page = {
            "releases": [_master(1, "Comp", main_release=5)],
            "pagination": {"pages": 1},
        }
        with _responses(client, [page]):
            result = list(client.list_albums(
                123, known_types={normalize_title("Comp"): "Compilation"},
            ))
        self.assertEqual(result[0][0].release_type, "Compilation")

    def test_unknown_title_still_pays_for_the_lookup(self):
        client = _make_client()
        page = {
            "releases": [_master(1, "New Record", main_release=7)],
            "pagination": {"pages": 1},
        }
        detail = {"formats": [{"name": "Vinyl", "descriptions": ["7\"", "Single"]}]}
        with _responses(client, [page, detail]) as g:
            result = list(client.list_albums(
                123, known_types={normalize_title("Other"): "Single"},
            ))
        self.assertEqual(g.call_count, 2)
        self.assertEqual(result[0][0].release_type, "Single")

    def test_known_type_does_not_suppress_free_standalone_typing(self):
        # A standalone release costs nothing to type, and its live `format`
        # string is more current than whatever was stored.
        client = _make_client()
        page = {
            "releases": [{"id": 9, "title": "S", "type": "release",
                          "role": "Main", "format": '7", Single'}],
            "pagination": {"pages": 1},
        }
        with _responses(client, [page]) as g:
            result = list(client.list_albums(
                123, known_types={normalize_title("S"): "Album"},
            ))
        self.assertEqual(g.call_count, 1)
        self.assertEqual(result[0][0].release_type, "Single")

    def test_master_without_main_release_makes_no_extra_request(self):
        client = _make_client()
        page = {"releases": [_master(1, "A")], "pagination": {"pages": 1}}
        with _responses(client, [page]) as g:
            result = list(client.list_albums(123))
        self.assertEqual(g.call_count, 1)
        self.assertEqual(result[0][0].release_type, "Album")

    def test_master_detail_failure_falls_back_to_album(self):
        # Enrichment must never raise: a failed detail fetch is not evidence
        # of a truncated discography, unlike a failed listing page.
        result = self._list([
            {"releases": [_master(1, "A", main_release=99)],
             "pagination": {"pages": 1}},
            None,
        ])
        self.assertEqual(result[0][0].release_type, "Album")

    def test_bad_year_clamped_to_none(self):
        result = self._list([{
            "releases": [_master(1, "Future", year=3050)],
            "pagination": {"pages": 1},
        }])
        self.assertIsNone(result[0][0].year)

    def test_paginates_across_pages(self):
        page1 = {
            "releases": [_master(1, "A")],
            "pagination": {"pages": 2},
        }
        page2 = {
            "releases": [_master(2, "B")],
            "pagination": {"pages": 2},
        }
        result = self._list([page1, page2])
        self.assertEqual([m for _, m in result], [1, 2])


# ---------------------------------------------------------------------------
# Listing pages: page size and concurrent fetching
# ---------------------------------------------------------------------------


class _PagedListing:
    """A fake Discogs listing keyed by page number, not call order.

    Pages are fetched on worker threads, so a queue served in arrival order
    could not say which page a request asked for. `delay(page)` is the
    response time; `pages_reported(page)` is the count each page carries,
    so a test can make the catalogue shrink or grow mid-read.
    """

    def __init__(self, pages, *, delay=lambda p: 0.0,
                 pages_reported=None, fail_at=None):
        self.pages = pages
        self.delay = delay
        self.pages_reported = pages_reported or (lambda p: pages)
        self.fail_at = fail_at
        self.requested: list[int] = []
        self.params: list[dict] = []
        self.in_flight = 0
        self.most_in_flight = 0
        self._lock = threading.Lock()

    def get_strict(self, path, params=None):
        page = params["page"]
        with self._lock:
            self.requested.append(page)
            self.params.append(dict(params))
            self.in_flight += 1
            self.most_in_flight = max(self.most_in_flight, self.in_flight)
        try:
            time.sleep(self.delay(page))
        finally:
            with self._lock:
                self.in_flight -= 1
        if page == self.fail_at:
            raise SourceUnavailable("discogs: request did not answer")
        return {
            "releases": [_master(page * 1000 + i, f"P{page}-{i}")
                         for i in range(2)],
            "pagination": {"pages": self.pages_reported(page)},
        }


def _lanes_client(lanes: int) -> DiscogsClient:
    # Proxy profile: one lane per exit IP. The URL is never dialled --
    # get_strict is faked -- it only selects the multi-lane profile.
    return DiscogsClient(
        token="", user_agent="seekr-test/1.0 ( test@example.com )",
        proxy_url="http://127.0.0.1:9", rate_limit_profile="proxy",
        proxy_ip_count=lanes,
    )


def _ids(result):
    return [m for _, m in result]


def _expected_ids(*pages):
    return [p * 1000 + i for p in pages for i in range(2)]


class ListingPagesTest(unittest.TestCase):
    def _run(self, listing, *, lanes=4, **kwargs):
        client = _lanes_client(lanes)
        with patch.object(client, "get_strict", side_effect=listing.get_strict):
            return list(client.list_albums(1, classify=False, **kwargs))

    def test_asks_for_500_per_page(self):
        # Discogs documents 100 as the maximum but serves 500, and an
        # uncached page costs time in proportion to the artist's whole
        # catalogue, not the page: a fifth as many pages is a fifth the time.
        listing = _PagedListing(1)
        self._run(listing)
        self.assertEqual(listing.params[0]["per_page"], 500)

    def test_later_pages_are_fetched_in_parallel_and_yielded_in_order(self):
        # Later pages answer FIRST, so an implementation that yielded in
        # completion order would scramble the discography.
        listing = _PagedListing(9, delay=lambda p: 0.1 + (9 - p) * 0.03)
        started = time.monotonic()
        result = self._run(listing, lanes=4)
        elapsed = time.monotonic() - started
        self.assertEqual(_ids(result), _expected_ids(*range(1, 10)))
        # One after another: ~2.0 s. Three at a time: ~0.8 s. The bound sits
        # between them with room for a loaded box either side.
        self.assertLess(elapsed, 1.5)

    def test_one_artist_never_has_more_pages_in_flight_than_the_cap(self):
        # MEASURED 2026-10-03: 13 pages of ONE mega-artist at once made
        # Discogs answer 502 "unavailable" on page after page, through every
        # retry, and the listing failed (Beethoven, Mozart, Handel all
        # three). Spare lanes must not be spent piling onto one artist.
        listing = _PagedListing(30, delay=lambda p: 0.02)
        result = self._run(listing, lanes=13)
        self.assertEqual(_ids(result), _expected_ids(*range(1, 31)))
        self.assertLessEqual(listing.most_in_flight, _MAX_PAGE_WORKERS)
        self.assertGreater(listing.most_in_flight, 1)

    def test_one_lane_reads_pages_one_by_one(self):
        listing = _PagedListing(3)
        result = self._run(listing, lanes=1)
        self.assertEqual(_ids(result), _expected_ids(1, 2, 3))
        self.assertEqual(listing.requested, [1, 2, 3])

    def test_a_failed_page_raises_after_the_pages_before_it(self):
        # A truncated read must raise, so sync never stamps synced_at on it.
        listing = _PagedListing(6, fail_at=4)
        client = _lanes_client(4)
        seen = []
        with patch.object(client, "get_strict", side_effect=listing.get_strict):
            with self.assertRaises(DiscogsError):
                for _, master_id in client.list_albums(1, classify=False):
                    seen.append(master_id)
        self.assertEqual(seen, _expected_ids(1, 2, 3))

    def test_a_404_after_page_one_is_a_truncated_read(self):
        client = _lanes_client(4)
        page1 = {"releases": [_master(1, "A")], "pagination": {"pages": 3}}

        def get_strict(path, params=None):
            return page1 if params["page"] == 1 else None  # None = 404

        with patch.object(client, "get_strict", side_effect=get_strict):
            with self.assertRaises(DiscogsError):
                list(client.list_albums(1, classify=False))

    def test_a_catalogue_that_shrank_mid_read_ends_where_it_says(self):
        # Page 1 promised 5 pages; page 3 says there are only 3. Pages 4 and
        # 5 may already have been fetched ahead, but are not yielded -- the
        # same answer as reading the pages one by one.
        listing = _PagedListing(
            5, pages_reported=lambda p: 5 if p < 3 else 3)
        result = self._run(listing, lanes=4)
        self.assertEqual(_ids(result), _expected_ids(1, 2, 3))

    def test_a_catalogue_that_grew_mid_read_is_read_to_its_new_end(self):
        listing = _PagedListing(
            3, pages_reported=lambda p: 3 if p < 3 else 4)
        result = self._run(listing, lanes=4)
        self.assertEqual(_ids(result), _expected_ids(1, 2, 3, 4))

    def test_nothing_past_page_one_is_fetched_until_it_is_read(self):
        # The bounded title probes islice. A probe satisfied by page 1 must
        # cost one request, not one per lane.
        listing = _PagedListing(20)
        client = _lanes_client(4)
        with patch.object(client, "get_strict", side_effect=listing.get_strict):
            gen = client.list_albums(1, classify=False)
            next(gen)
            next(gen)  # both page-1 items
            gen.close()
        time.sleep(0.1)
        self.assertEqual(listing.requested, [1])

    def test_stopping_early_stops_the_workers(self):
        listing = _PagedListing(40, delay=lambda p: 0.03)
        client = _lanes_client(2)
        # The fake stays patched in while we watch: unpatched, a straggling
        # worker would hit the real client, fail at once and go uncounted.
        with patch.object(client, "get_strict", side_effect=listing.get_strict):
            gen = client.list_albums(1, classify=False)
            for _ in range(3):  # into page 2, which starts the workers
                next(gen)
            gen.close()
            time.sleep(0.3)
            settled = len(listing.requested)
            time.sleep(0.2)
            # Each worker finishes the request it is on and takes no more.
            self.assertEqual(len(listing.requested), settled)
        self.assertLess(settled, 10)

    def test_workers_fetch_inside_the_cancel_scope(self):
        # What lets a worker's own request stop retrying once the consumer
        # has gone (sources._lanes.cancel_scope): the fetch must see it.
        from sources._lanes import cancelled
        prefetch = _Prefetch(
            lambda key: (time.sleep(0.2), cancelled())[1], ["k"], 1, "test")
        time.sleep(0.05)
        prefetch.cancelled = True
        self.assertTrue(prefetch.result("k"))

    def test_concurrent_off_reads_one_by_one(self):
        listing = _PagedListing(4)
        result = self._run(listing, lanes=4, concurrent=False)
        self.assertEqual(_ids(result), _expected_ids(1, 2, 3, 4))
        self.assertEqual(listing.requested, [1, 2, 3, 4])


class _Details:
    """Fake /releases/{id} lookups keyed by id, safe across threads."""

    SINGLE = {"formats": [{"name": "Vinyl", "descriptions": ['7"', "Single"]}]}

    def __init__(self, delay=0.0):
        self.delay = delay
        self.asked: list[str] = []
        self.in_flight = 0
        self.most_in_flight = 0
        self._lock = threading.Lock()

    def get(self, path, params=None):
        with self._lock:
            self.asked.append(path)
            self.in_flight += 1
            self.most_in_flight = max(self.most_in_flight, self.in_flight)
        try:
            time.sleep(self.delay)
            return self.SINGLE
        finally:
            with self._lock:
                self.in_flight -= 1


class MasterLookupsTest(unittest.TestCase):
    """A master's type needs one /releases lookup (its main_release). On a
    first sync that is one request per master, and they used to go one after
    another inside the listing: most of an artist's Discogs time for a
    mid-sized catalogue (Glenn Miller: 338 requests, ~127 s)."""

    def _page(self, n, **extra):
        return {"releases": [_master(i, f"T{i}", main_release=900 + i)
                             for i in range(n)],
                "pagination": {"pages": 1}, **extra}

    def _list(self, client, page, details, **kwargs):
        with patch.object(client, "get_strict", return_value=page), \
             patch.object(client, "get", side_effect=details.get):
            return list(client.list_albums(1, **kwargs))

    def test_lookups_run_a_few_at_a_time_and_keep_their_order(self):
        details = _Details(delay=0.15)
        started = time.monotonic()
        result = self._list(_lanes_client(13), self._page(12), details)
        elapsed = time.monotonic() - started
        self.assertEqual([m for _, m in result], list(range(12)))
        self.assertTrue(all(a.release_type == "Single" for a, _ in result))
        self.assertEqual(len(details.asked), 12)
        # One by one: 12 x 0.15 = 1.8 s. Four at a time: ~0.45 s.
        self.assertLess(elapsed, 1.2)
        self.assertLessEqual(details.most_in_flight, _MAX_DETAIL_WORKERS)
        self.assertGreater(details.most_in_flight, 1)

    def test_known_types_and_classify_false_still_cost_nothing(self):
        details = _Details()
        known = {normalize_title(f"T{i}"): "EP" for i in range(0, 12, 2)}
        result = self._list(_lanes_client(13), self._page(12), details,
                            known_types=known)
        self.assertEqual(sorted(details.asked),
                         sorted(f"/releases/{900 + i}" for i in range(1, 12, 2)))
        self.assertEqual([a.release_type for a, _ in result][:2], ["EP", "Single"])

        details = _Details()
        self._list(_lanes_client(13), self._page(12), details, classify=False)
        self.assertEqual(details.asked, [])

    def test_concurrent_off_looks_up_one_by_one_in_order(self):
        details = _Details()
        self._list(_lanes_client(13), self._page(5), details, concurrent=False)
        self.assertEqual(details.asked, [f"/releases/{900 + i}" for i in range(5)])
        self.assertEqual(details.most_in_flight, 1)

    def test_stopping_early_stops_the_lookups(self):
        details = _Details(delay=0.05)
        client = _lanes_client(13)
        with patch.object(client, "get_strict", return_value=self._page(60)), \
             patch.object(client, "get", side_effect=details.get):
            gen = client.list_albums(1)
            next(gen)
            gen.close()
            # Watched while still patched (see test_stopping_early_stops_the_workers).
            time.sleep(0.3)
            settled = len(details.asked)
            time.sleep(0.2)
            self.assertEqual(len(details.asked), settled)
        self.assertLess(settled, 20)


# ---------------------------------------------------------------------------
# _classify_release
# ---------------------------------------------------------------------------


class ClassifyReleaseTest(unittest.TestCase):
    def setUp(self):
        self.client = _make_client()

    def _classify(self, *, names=(), descs=()):
        item = {"formats": [{
            "name": names[0] if names else "",
            "descriptions": list(descs),
        }]}
        return self.client._classify_release(item)

    def test_defaults_to_album(self):
        self.assertEqual(self._classify(), "Album")

    def test_single_and_ep_take_precedence(self):
        self.assertEqual(self._classify(descs=["Single", "Compilation"]), "Single")
        self.assertEqual(self._classify(descs=["EP", "Live"]), "EP")

    def test_richer_categories(self):
        self.assertEqual(self._classify(descs=["Compilation"]), "Compilation")
        self.assertEqual(self._classify(descs=["Live"]), "Live")
        self.assertEqual(self._classify(descs=["Soundtrack"]), "Soundtrack")
        self.assertEqual(self._classify(descs=["Remixes"]), "Remix")
        self.assertEqual(self._classify(descs=["Mixtape"]), "Mixtape")
        self.assertEqual(self._classify(descs=["Demo"]), "Demo")

    def test_name_field_also_sniffed_for_single(self):
        self.assertEqual(self._classify(names=["Single"]), "Single")


# ---------------------------------------------------------------------------
# Position / medium parsing
# ---------------------------------------------------------------------------


class ParsePositionTest(unittest.TestCase):
    def test_disc_dash_form(self):
        self.assertEqual(_parse_position("1-01", 1), (1, 1))
        self.assertEqual(_parse_position("2-03", 1), (2, 3))

    def test_vinyl_side_form(self):
        self.assertEqual(_parse_position("A1", 9), (1, 1))
        self.assertEqual(_parse_position("C2", 9), (2, 2))

    def test_plain_number_uses_default_medium(self):
        self.assertEqual(_parse_position("5", 1), (1, 5))

    def test_empty_yields_none_position(self):
        self.assertEqual(_parse_position("", 1), (1, None))

    def test_unparsable_remainder(self):
        # vinyl letter but junk after it -> medium known, position None
        self.assertEqual(_parse_position("A", 1), (1, None))

    def test_format_prefix_is_not_a_vinyl_side(self):
        # 'CD1-3' and 'CD2-3' used to BOTH land on medium 2 (the 'C' of
        # 'CD' read as side C), collapsing a double CD into one disc.
        self.assertEqual(_parse_position("CD1-3", 9), (1, 3))
        self.assertEqual(_parse_position("CD2-03", 9), (2, 3))
        self.assertEqual(_parse_position("DVD1-2", 9), (1, 2))
        self.assertEqual(_parse_position("CD 2-1", 9), (2, 1))
        self.assertEqual(_parse_position("DVD4", 9), (9, 4))

    def test_bare_format_label_keeps_default_medium(self):
        # 'Video' was medium 11 ('V' as the 22nd side).
        self.assertEqual(_parse_position("Video", 1), (1, None))
        self.assertEqual(_parse_position("BD", 3), (3, None))


class VinylSideTest(unittest.TestCase):
    def test_side_to_medium(self):
        self.assertEqual(_vinyl_side_to_medium("A"), 1)
        self.assertEqual(_vinyl_side_to_medium("B"), 1)
        self.assertEqual(_vinyl_side_to_medium("C"), 2)
        self.assertEqual(_vinyl_side_to_medium("D"), 2)
        self.assertEqual(_vinyl_side_to_medium("E"), 3)


# ---------------------------------------------------------------------------
# Tracklist parsing
# ---------------------------------------------------------------------------


class ParseTracklistTest(unittest.TestCase):
    def test_headings_skipped(self):
        tl = [
            {"type_": "heading", "title": "Bonus Tracks", "position": ""},
            {"type_": "track", "title": "Song", "position": "1"},
        ]
        tracks = _parse_tracklist(tl)
        self.assertEqual(len(tracks), 1)
        self.assertEqual(tracks[0].title, "Song")

    def test_null_title_becomes_unknown(self):
        # tracks.title is NOT NULL; a null used to fail save_tracks forever.
        tracks = _parse_tracklist(
            [{"type_": "track", "title": None, "position": "1"}])
        self.assertEqual(tracks[0].title, "Unknown")

    def test_double_cd_with_format_prefix_keeps_both_discs(self):
        tl = [
            {"type_": "track", "title": "a", "position": "CD1-1"},
            {"type_": "track", "title": "b", "position": "CD1-2"},
            {"type_": "track", "title": "c", "position": "CD2-1"},
        ]
        self.assertEqual(
            [(t.medium_number, t.position) for t in _parse_tracklist(tl)],
            [(1, 1), (1, 2), (2, 1)])

    def test_medium_derived_from_position(self):
        tl = [
            {"type_": "track", "title": "a", "position": "1-01"},
            {"type_": "track", "title": "b", "position": "2-01"},
        ]
        tracks = _parse_tracklist(tl)
        self.assertEqual([(t.medium_number, t.position) for t in tracks],
                         [(1, 1), (2, 1)])

    def test_missing_positions_numbered_sequentially(self):
        tl = [
            {"type_": "track", "title": "a", "position": ""},
            {"type_": "track", "title": "b", "position": ""},
        ]
        tracks = _parse_tracklist(tl)
        self.assertEqual([t.position for t in tracks], [1, 2])

    def test_duplicate_positions_renumbered(self):
        tl = [
            {"type_": "track", "title": "a", "position": "A1"},
            {"type_": "track", "title": "b", "position": "A1"},
        ]
        tracks = _parse_tracklist(tl)
        # Both parse to medium 1 pos 1; collision -> sequential 1,2.
        self.assertEqual([t.position for t in tracks], [1, 2])
        self.assertTrue(all(t.medium_number == 1 for t in tracks))

    def test_index_sub_tracks_are_parsed(self):
        # Real shape of Discogs master 1000017 (Mahler 8): the whole album
        # lives in sub_tracks under 'index' entries. Skipping the index
        # without descending yields zero tracks, so the album is never
        # stamped and its artist reports incomplete_tracks forever.
        tl = [
            {"type_": "heading", "title": "Symphonie No. 8", "position": ""},
            {
                "type_": "index", "title": "Erster Teil", "position": "",
                "sub_tracks": [
                    {"type_": "track", "title": "Veni", "position": "1-1"},
                    {"type_": "track", "title": "Imple", "position": "1-2"},
                ],
            },
            {
                "type_": "index", "title": "Zweiter Teil", "position": "",
                "sub_tracks": [
                    {"type_": "track", "title": "Poco Adagio", "position": "2-1"},
                ],
            },
        ]
        tracks = _parse_tracklist(tl)
        self.assertEqual(
            [(t.medium_number, t.position, t.title) for t in tracks],
            [(1, 1, "Veni"), (1, 2, "Imple"), (2, 1, "Poco Adagio")],
        )

    def test_track_with_sub_tracks_counted_once(self):
        # A playable track that also carries sub_tracks (movement break-down)
        # must not be emitted twice — once for itself and once per child.
        tl = [
            {
                "type_": "track", "title": "Suite", "position": "1",
                "sub_tracks": [
                    {"type_": "track", "title": "Movement I", "position": ""},
                ],
            },
        ]
        tracks = _parse_tracklist(tl)
        self.assertEqual([t.title for t in tracks], ["Suite"])

    def test_nested_index_sub_tracks_are_parsed(self):
        tl = [
            {
                "type_": "index", "title": "Act I", "position": "",
                "sub_tracks": [
                    {
                        "type_": "index", "title": "Scene 1", "position": "",
                        "sub_tracks": [
                            {"type_": "track", "title": "Aria", "position": "1-1"},
                        ],
                    },
                ],
            },
        ]
        tracks = _parse_tracklist(tl)
        self.assertEqual([t.title for t in tracks], ["Aria"])

    def test_index_without_sub_tracks_still_skipped(self):
        tl = [
            {"type_": "index", "title": "Untracked section", "position": ""},
            {"type_": "track", "title": "Song", "position": "1"},
        ]
        tracks = _parse_tracklist(tl)
        self.assertEqual([t.title for t in tracks], ["Song"])


# ---------------------------------------------------------------------------
# fetch_tracks
# ---------------------------------------------------------------------------


class FetchTracksTest(unittest.TestCase):
    def _fetch(self, response):
        client = _make_client()
        with patch.object(client, "get", return_value=response):
            return client.fetch_tracks(42)

    def test_none_on_transport_failure(self):
        self.assertIsNone(self._fetch(None))

    def test_none_on_empty_tracklist(self):
        self.assertIsNone(self._fetch({"tracklist": []}))

    def test_parses_tracklist(self):
        tracks = self._fetch({"tracklist": [
            {"type_": "track", "title": "Intro", "position": "1"},
            {"type_": "track", "title": "Outro", "position": "2"},
        ]})
        self.assertEqual([t.title for t in tracks], ["Intro", "Outro"])

    def test_master_endpoint(self):
        client = _make_client()
        with patch.object(client, "get", return_value={"tracklist": []}) as g:
            client.fetch_tracks(42)
        self.assertEqual(g.call_args.args[0], "/masters/42")


class FetchTracksForReleaseTest(unittest.TestCase):
    """Standalone Discogs releases (type='release') have no master page, so
    /masters/{id} cannot serve them. They are a large share of any artist's
    catalogue — singles, splits, promos — and their tracklists live at
    /releases/{id}."""

    def _fetch(self, response):
        client = _make_client()
        with patch.object(client, "get", return_value=response) as g:
            tracks = client.fetch_tracks_for_release(1469870)
        return tracks, g

    def test_uses_release_endpoint(self):
        _, g = self._fetch({"tracklist": []})
        self.assertEqual(g.call_args.args[0], "/releases/1469870")

    def test_none_on_transport_failure(self):
        tracks, _ = self._fetch(None)
        self.assertIsNone(tracks)

    def test_none_on_empty_tracklist(self):
        tracks, _ = self._fetch({"tracklist": []})
        self.assertIsNone(tracks)

    def test_parses_tracklist(self):
        # Real shape of Discogs release 1469870 ('Shake Dog Shake'): a 7"
        # single whose sides carry the medium.
        tracks, _ = self._fetch({"tracklist": [
            {"type_": "track", "title": "Shake Dog Shake", "position": "A"},
            {"type_": "track", "title": "The Top", "position": "B"},
        ]})
        self.assertEqual([t.title for t in tracks],
                         ["Shake Dog Shake", "The Top"])
        self.assertTrue(all(t.medium_number == 1 for t in tracks))


# ---------------------------------------------------------------------------
# search_artists
# ---------------------------------------------------------------------------


class SearchArtistsTest(unittest.TestCase):
    def _search(self, response):
        client = _make_client()
        with patch.object(client, "get", return_value=response):
            return client.search_artists("query")

    def test_maps_fields_and_skips_idless(self):
        results = self._search({"results": [
            {"id": 7, "title": "Real Artist", "thumb": "t.jpg"},
            {"title": "No ID here"},  # dropped
        ]})
        self.assertEqual(results, [
            {"discogs_id": 7, "name": "Real Artist", "thumb": "t.jpg"},
        ])

    def test_empty_on_none(self):
        self.assertEqual(self._search(None), [])


class CleanProfileMarkupTest(unittest.TestCase):
    def test_name_refs_unwrap(self):
        self.assertEqual(
            clean_profile_markup("Founded by [a=Jane Doe] on [l=Warp]."),
            "Founded by Jane Doe on Warp.",
        )

    def test_numeric_refs_dropped(self):
        self.assertEqual(
            clean_profile_markup("See [a123456] and [l98765]."),
            "See  and .",
        )

    def test_url_tags_keep_display_text(self):
        self.assertEqual(
            clean_profile_markup("[url=https://example.com]their site[/url]"),
            "their site",
        )
        self.assertEqual(
            clean_profile_markup("[url]https://example.com[/url]"),
            "https://example.com",
        )

    def test_format_tags_stripped(self):
        self.assertEqual(
            clean_profile_markup("[b]Bold[/b] and [i]italic[/i]"),
            "Bold and italic",
        )

    def test_excess_blank_lines_collapsed(self):
        self.assertEqual(
            clean_profile_markup("para one\n\n\n\npara two"),
            "para one\n\npara two",
        )


class GetArtistMetaTest(unittest.TestCase):
    def _meta(self, payload):
        client = _make_client()
        with patch.object(client, "get", return_value=payload):
            return client.get_artist_meta(1)

    def test_prefers_primary_image(self):
        meta = self._meta({
            "profile": "Bio of [a=Someone].",
            "images": [
                {"type": "secondary", "uri": "s.jpg", "uri150": "s150.jpg"},
                {"type": "primary", "uri": "p.jpg", "uri150": "p150.jpg"},
            ],
        })
        self.assertEqual(meta.image, "p.jpg")
        self.assertEqual(meta.thumb, "p150.jpg")
        self.assertEqual(meta.bio, "Bio of Someone.")

    def test_falls_back_to_first_image(self):
        meta = self._meta({
            "profile": "",
            "images": [{"type": "secondary", "uri": "s.jpg", "uri150": "s150.jpg"}],
        })
        self.assertEqual(meta.image, "s.jpg")
        self.assertIsNone(meta.bio)  # empty profile -> None, not ""

    def test_no_images_no_profile(self):
        meta = self._meta({"profile": "", "images": []})
        self.assertIsNone(meta.thumb)
        self.assertIsNone(meta.image)
        self.assertIsNone(meta.bio)

    def test_none_on_transport_failure(self):
        self.assertIsNone(self._meta(None))


# ---------------------------------------------------------------------------
# resolve_artist
# ---------------------------------------------------------------------------


class ResolveArtistTest(unittest.TestCase):
    def _resolve(self, name, results):
        """results: list of /database/search 'results' entries get() returns."""
        client = _make_client()
        with patch.object(client, "get", return_value={"results": results}):
            return client.resolve_artist(name)

    def _hit(self, id_, title):
        return {"id": id_, "title": title, "thumb": ""}

    def test_exact_name_match(self):
        self.assertEqual(self._resolve("Radiohead", [self._hit(45, "Radiohead")]), 45)

    def test_folds_accents_and_punctuation(self):
        # normalize_title folding: accents/quotes differ but still match.
        self.assertEqual(
            self._resolve("Sigur Ros", [self._hit(7, "Sigur Rós")]), 7,
        )

    def test_first_exact_match_wins_over_later(self):
        results = [self._hit(1, "Nirvana"), self._hit(2, "Nirvana")]
        self.assertEqual(self._resolve("Nirvana", results), 1)

    def test_no_exact_match_returns_none(self):
        # Conservative: a near-but-not-equal name must not produce a link.
        self.assertIsNone(
            self._resolve("Beatles", [self._hit(9, "The Beatles Tribute")]),
        )

    def test_empty_results_returns_none(self):
        self.assertIsNone(self._resolve("Nobody", []))

    def test_transport_failure_returns_none(self):
        client = _make_client()
        with patch.object(client, "get", return_value=None):
            self.assertIsNone(client.resolve_artist("Anyone"))


_SEARCH_HIT = {"results": [{"id": 249504, "master_id": 96559,
                            "title": "Daft Punk - Discovery"}]}

# A Discogs release. The identifiers/labels shape is what A2b will compare;
# `artists` is the only place an artist ID appears -- search results carry
# just an "Artist - Title" string.
_RELEASE_BODY = {
    "id": 249504,
    "master_id": 96559,
    "title": "Discovery",
    "artists": [{"id": 1289, "name": "Daft Punk"}],
    "labels": [{"name": "Virgin", "catno": "7243 8 49606 1 4"}],
    "identifiers": [
        {"type": "Barcode", "value": "7 24384 96061 4"},
        {"type": "Matrix / Runout", "value": "irrelevant"},
    ],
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


class GetReleaseTest(_CacheIsolated):
    """Discogs search results name an artist only as text inside
    "Artist - Title". Stage 1's entire output is an artist ID, so the release
    itself has to be fetched -- which is exactly what the probe did to score
    agreement ("resolve the release to its artist ids (not names)")."""

    def test_returns_ids_and_identifiers(self):
        client = _make_client()
        with patch.object(client, "get", return_value=_RELEASE_BODY):
            self.assertEqual(client.get_release(249504), {
                "release_id": 249504,
                "master_id": 96559,
                "artist_id": 1289,
                "artist_name": "Daft Punk",
                "title": "Discovery",
                "label": "Virgin",
                "catno": "7243 8 49606 1 4",
                "barcode": "7 24384 96061 4",
            })

    def test_master_id_zero_becomes_none(self):
        """Discogs writes 0 for "no master", which is not an id."""
        client = _make_client()
        body = dict(_RELEASE_BODY, master_id=0)
        with patch.object(client, "get", return_value=body):
            self.assertIsNone(client.get_release(1)["master_id"])

    def test_release_without_artists_returns_none(self):
        client = _make_client()
        body = dict(_RELEASE_BODY, artists=[])
        with patch.object(client, "get", return_value=body):
            self.assertIsNone(client.get_release(1))

    def test_only_barcode_identifiers_are_read(self):
        """Matrix/runout strings live in the same list and are not barcodes."""
        client = _make_client()
        body = dict(_RELEASE_BODY, identifiers=[
            {"type": "Matrix / Runout", "value": "ABC-123"}])
        with patch.object(client, "get", return_value=body):
            self.assertIsNone(client.get_release(1)["barcode"])

    def test_transport_failure_raises(self):
        client = _make_client()
        with patch.object(client, "get", return_value=None):
            with self.assertRaises(SourceUnavailable):
                client.get_release(1)


class SearchByBarcodeTest(_CacheIsolated):
    """Measured 63.3% answered at n=30 -- the weakest route kept, and kept
    because Discogs has only two."""

    def test_tries_each_padding_variant(self):
        client = _make_client()
        seen = []
        # The release must actually carry the barcode, or the verification
        # added after Discogs was found not to filter will refuse it.
        matching = dict(_RELEASE_BODY, identifiers=[
            {"type": "Barcode", "value": "0075678164125"}])

        def fake(path, params=None):
            if path.startswith("/releases/"):
                return matching
            seen.append(params["barcode"])
            if params["barcode"] == "75678164125":
                return _SEARCH_HIT
            return {"results": []}

        with patch.object(client, "get", side_effect=fake):
            got = client.search_by_barcode("0075678164125")
        self.assertEqual(seen, ["0075678164125", "75678164125"])
        self.assertEqual(got["artist_id"], 1289)

    def test_resolves_the_release_for_its_artist_id(self):
        client = _make_client()
        calls = []

        def fake(path, params=None):
            calls.append(path)
            return _RELEASE_BODY if path.startswith("/releases/") \
                else _SEARCH_HIT

        with patch.object(client, "get", side_effect=fake):
            got = client.search_by_barcode("724384960614")
        self.assertEqual(calls, ["/database/search", "/releases/249504"])
        self.assertEqual(got["artist_id"], 1289)

    def test_searches_releases_only(self):
        client = _make_client()
        seen = {}

        def fake(path, params=None):
            if path.startswith("/releases/"):
                return _RELEASE_BODY
            seen.update(params)
            return _SEARCH_HIT

        with patch.object(client, "get", side_effect=fake):
            client.search_by_barcode("724384960614")
        self.assertEqual(seen["type"], "release")

    def test_no_results_returns_none(self):
        client = _make_client()
        with patch.object(client, "get", return_value={"results": []}):
            self.assertIsNone(client.search_by_barcode("724384960614"))

    def test_release_not_carrying_the_barcode_is_refused(self):
        """Discogs' barcode= parameter does NOT filter. Verified live against
        the API: searching barcode=000000000000 returns three real releases
        whose own barcodes are '0 56775 09082 1', None and '886979846029'.

        Accepting the top hit would attribute an artist from a release we
        never matched -- the "silence means yes" inversion this whole design
        exists to remove. The release is fetched anyway for its artist id, so
        checking its barcode costs nothing.
        """
        client = _make_client()
        wrong = dict(_RELEASE_BODY, identifiers=[
            {"type": "Barcode", "value": "886979846029"}])

        def fake(path, params=None):
            return wrong if path.startswith("/releases/") else _SEARCH_HIT

        with patch.object(client, "get", side_effect=fake):
            self.assertIsNone(client.search_by_barcode("000000000000"))

    def test_release_with_no_barcode_at_all_is_refused(self):
        """Unverifiable is not the same as matching. Discogs returned exactly
        this shape live."""
        client = _make_client()
        no_barcode = dict(_RELEASE_BODY, identifiers=[])

        def fake(path, params=None):
            return no_barcode if path.startswith("/releases/") else _SEARCH_HIT

        with patch.object(client, "get", side_effect=fake):
            self.assertIsNone(client.search_by_barcode("724384960614"))

    def test_padding_differences_still_match(self):
        """The release's own barcode is spaced and the search key is not;
        they are the same barcode and must not be refused."""
        client = _make_client()
        spaced = dict(_RELEASE_BODY, identifiers=[
            {"type": "Barcode", "value": "7 24384 96061 4"}])

        def fake(path, params=None):
            return spaced if path.startswith("/releases/") else _SEARCH_HIT

        with patch.object(client, "get", side_effect=fake):
            got = client.search_by_barcode("0724384960614")
        self.assertEqual(got["artist_id"], 1289)

    def test_keeps_searching_variants_after_refusing_a_mismatch(self):
        """A refusal on one padding variant must not end the lookup.

        The two variants must resolve to DIFFERENT releases, as they would
        in reality -- get_release is cached, so asking twice for the same id
        correctly returns the same answer both times.
        """
        client = _make_client()
        wrong = dict(_RELEASE_BODY, id=999, identifiers=[
            {"type": "Barcode", "value": "111111111111"}])
        good = dict(_RELEASE_BODY, id=249504, identifiers=[
            {"type": "Barcode", "value": "75678164125"}])
        seen = []

        def fake(path, params=None):
            if path == "/releases/999":
                return wrong
            if path == "/releases/249504":
                return good
            seen.append(params["barcode"])
            hit_id = 999 if params["barcode"] == "0075678164125" else 249504
            return {"results": [{"id": hit_id, "master_id": 0, "title": "A - B"}]}

        with patch.object(client, "get", side_effect=fake):
            got = client.search_by_barcode("0075678164125")
        self.assertIsNotNone(got)
        self.assertEqual(got["release_id"], 249504)
        self.assertEqual(seen, ["0075678164125", "75678164125"])

    def test_unusable_barcode_makes_no_request(self):
        client = _make_client()
        with patch.object(client, "get") as get:
            self.assertIsNone(client.search_by_barcode("none"))
        get.assert_not_called()

    def test_transport_failure_raises(self):
        client = _make_client()
        with patch.object(client, "get", return_value=None):
            with self.assertRaises(SourceUnavailable):
                client.search_by_barcode("724384960614")


class SearchByCatnoLabelTest(_CacheIsolated):
    """Measured 90.0% answered at n=30 -- Discogs' strongest Stage 1 route."""

    def test_sends_both_as_real_fields(self):
        """Discogs takes catno= and label= as search fields, so this narrows
        at search time rather than after."""
        client = _make_client()
        seen = {}

        def fake(path, params=None):
            if path.startswith("/releases/"):
                return _RELEASE_BODY
            seen.update(params)
            return _SEARCH_HIT

        with patch.object(client, "get", side_effect=fake):
            client.search_by_catno_label("7243 8 49606 1 4", "Virgin")
        self.assertEqual(seen["catno"], "7243 8 49606 1 4")
        self.assertEqual(seen["label"], "Virgin")
        self.assertEqual(seen["type"], "release")

    def test_returns_the_resolved_artist(self):
        client = _make_client()

        def fake(path, params=None):
            return _RELEASE_BODY if path.startswith("/releases/") \
                else _SEARCH_HIT

        with patch.object(client, "get", side_effect=fake):
            got = client.search_by_catno_label("CAT1", "Virgin")
        self.assertEqual(got["artist_id"], 1289)
        self.assertEqual(got["master_id"], 96559)

    def test_missing_either_term_makes_no_request(self):
        client = _make_client()
        with patch.object(client, "get") as get:
            self.assertIsNone(client.search_by_catno_label("", "Virgin"))
            self.assertIsNone(client.search_by_catno_label("CAT1", ""))
        get.assert_not_called()

    def test_no_results_returns_none(self):
        client = _make_client()
        with patch.object(client, "get", return_value={"results": []}):
            self.assertIsNone(client.search_by_catno_label("CAT1", "Virgin"))




class TrackDurationTest(unittest.TestCase):
    """Discogs writes a duration as "m:ss", which is a string and not a count.

    The parser read `position` and `title` out of each entry and left this
    behind. Unlike Deezer's integer seconds it needs parsing, and the formats
    in real data are "4:32", "1:02:33" and "" — the last is a track Discogs
    holds no duration for, which must not become 0.
    """

    def test_minutes_and_seconds(self):
        tracks = _parse_tracklist(
            [{"type_": "track", "position": "1", "title": "A", "duration": "4:32"}])
        self.assertEqual(tracks[0].duration_s, 272)

    def test_hours_minutes_and_seconds(self):
        """A DJ mix or a live set runs past an hour. Parsed as m:ss it would
        read as 62 seconds and agree with nothing."""
        tracks = _parse_tracklist(
            [{"type_": "track", "position": "1", "title": "Set", "duration": "1:02:33"}])
        self.assertEqual(tracks[0].duration_s, 3753)

    def test_an_empty_duration_is_None_not_zero(self):
        tracks = _parse_tracklist(
            [{"type_": "track", "position": "1", "title": "A", "duration": ""}])
        self.assertIsNone(tracks[0].duration_s)

    def test_a_missing_duration_is_None(self):
        tracks = _parse_tracklist([{"type_": "track", "position": "1", "title": "A"}])
        self.assertIsNone(tracks[0].duration_s)

    def test_junk_is_None_rather_than_an_exception(self):
        for junk in ("?", "n/a", "4:", ":32", "4:xx", "-1:00"):
            with self.subTest(junk=junk):
                tracks = _parse_tracklist(
                    [{"type_": "track", "position": "1", "title": "A", "duration": junk}])
                self.assertIsNone(tracks[0].duration_s)

    def test_whitespace_is_tolerated(self):
        tracks = _parse_tracklist(
            [{"type_": "track", "position": "1", "title": "A", "duration": " 3:07 "}])
        self.assertEqual(tracks[0].duration_s, 187)

    def test_seconds_past_59_are_still_read(self):
        """Real Discogs data carries "0:75". It is sloppy but unambiguous,
        and refusing it loses a comparable track for nothing."""
        tracks = _parse_tracklist(
            [{"type_": "track", "position": "1", "title": "A", "duration": "0:75"}])
        self.assertEqual(tracks[0].duration_s, 75)

    def test_a_zero_length_duration_is_None(self):
        """"0:00" parses cleanly to 0, which is the one value that must not
        survive as a number: it would agree with every other zero."""
        tracks = _parse_tracklist(
            [{"type_": "track", "position": "1", "title": "A",
              "duration": "0:00"}])
        self.assertIsNone(tracks[0].duration_s)


class PrimaryImageTest(unittest.TestCase):
    def test_prefers_the_primary_over_an_earlier_secondary(self):
        self.assertEqual(
            primary_image({"images": [
                {"type": "secondary", "uri150": "no.jpg"},
                {"type": "primary", "uri150": "yes.jpg"},
            ]}),
            {"type": "primary", "uri150": "yes.jpg"},
        )

    def test_falls_back_to_the_first_when_none_is_primary(self):
        self.assertEqual(
            primary_image({"images": [{"uri150": "first.jpg"}]}),
            {"uri150": "first.jpg"},
        )

    def test_none_when_there_are_no_images(self):
        self.assertIsNone(primary_image({"images": []}))
        self.assertIsNone(primary_image({}))


if __name__ == "__main__":
    unittest.main()
