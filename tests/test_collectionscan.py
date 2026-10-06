"""Tests for collectionscan — the decision half of the collection scan.

The tier NAMES matter as much as the matches. P6's differential compares them
against the CLI's own stat names (albums_matched_via_tag_id / _title /
_xref_bridge / _global_id), so a tier that quietly answers under another tier's
name reads as agreement when it is not.
"""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import collectioninv
import collectionscan
import storage
from db import Database


_RG = "11111111-2222-3333-4444-555555555555"
_MBID_404 = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
_VA_MBID = "89ad4ac3-39f7-470e-963a-56509c546377"
_RG_RELEASE = "99999999-8888-7777-6666-555555555555"


def _obs(title, year=None, **kw):
    """One album observation, as the storage backend would hand it over."""
    return collectioninv.AlbumObservation(
        title=title, year=year, reldir=f"Artist/{title}", **kw)


class MatchAlbumTest(unittest.TestCase):
    """The two artist-scoped tiers that need no upstream call.

    Tier order is the CLI's, and it is load-bearing: an id beats a title,
    because a release stored under a different title from the folder (regional,
    edition, reissue, alternate) is exactly what the id tier exists to catch.
    """

    def test_an_exact_title_and_year_matches(self):
        rows = [{"id": 1, "title": "Kid A", "year": 2000}]
        hit, tier = collectionscan.match_album(_obs("Kid A", 2000), rows)
        self.assertEqual(hit["id"], 1)
        self.assertEqual(tier, "title")

    def test_a_release_group_tag_beats_the_title(self):
        """The whole point of the id tier: "No Answer" and "The Electric Light
        Orchestra" are the same release under two titles, and only the tag
        knows it."""
        rows = [
            {"id": 1, "title": "No Answer", "year": 1971,
             "mb_release_group_id": "rg-1"},
            {"id": 2, "title": "The Electric Light Orchestra", "year": 1971},
        ]
        hit, tier = collectionscan.match_album(
            _obs("The Electric Light Orchestra", 1971,
                 mb_release_group_ids=["rg-1"]),
            rows)
        self.assertEqual(hit["id"], 1)
        self.assertEqual(tier, "tag_id")

    def test_a_release_group_tag_that_matches_nothing_falls_through(self):
        rows = [{"id": 1, "title": "Kid A", "year": 2000}]
        hit, tier = collectionscan.match_album(
            _obs("Kid A", 2000, mb_release_group_ids=["rg-nobody"]), rows)
        self.assertEqual(hit["id"], 1)
        self.assertEqual(tier, "title")

    def test_no_candidates_matches_nothing(self):
        self.assertIsNone(collectionscan.match_album(_obs("Kid A"), []))

    def test_no_match_at_all_returns_none(self):
        rows = [{"id": 1, "title": "Amnesiac", "year": 2001}]
        self.assertIsNone(collectionscan.match_album(_obs("Kid A", 2000), rows))

    def test_a_wrong_year_still_matches_on_title_alone(self):
        rows = [{"id": 1, "title": "Kid A", "year": 1900}]
        hit, _tier = collectionscan.match_album(_obs("Kid A", 2000), rows)
        self.assertEqual(hit["id"], 1)

    def test_the_matcher_is_the_real_one_not_a_copy(self):
        """matching.normalize_title folds far more aggressively than the CLI's
        stale copy did. This asserts we are on the server's side of that
        difference, which is the entire reason this work exists."""
        rows = [{"id": 1, "title": "Vol. 2", "year": None}]
        hit, _tier = collectionscan.match_album(_obs("Volume 2"), rows)
        self.assertEqual(hit["id"], 1)

    def test_a_digit_mismatch_is_not_fuzzed_over(self):
        """find_matching_album guards its fuzzy tier with a digit multiset
        check precisely so "Vol 1" never matches "Vol 2"."""
        rows = [{"id": 1, "title": "Vol 2", "year": None}]
        self.assertIsNone(collectionscan.match_album(_obs("Vol 1"), rows))

    # --- the beets-unified tag_album_ids sub-tier --------------------------

    def test_a_resolved_tag_album_id_matches(self):
        """beets writes one unified TXXX:MusicBrainz Album Id, which may be an
        MB release UUID, a Discogs release id, or a Deezer album id. Resolving
        it costs an upstream call, so it is injected rather than reached for."""
        rows = [{"id": 7, "title": "Something Else", "year": 1999,
                 "deezer_album_id": 4242}]
        hit, tier = collectionscan.match_album(
            _obs("Folder Title", 1999, tag_album_ids=["4242"]), rows,
            resolve_album_id=lambda _tid, _title: {"deezer_album_id": 4242})
        self.assertEqual(hit["id"], 7)
        self.assertEqual(tier, "tag_id")

    def test_an_unresolvable_tag_album_id_falls_through_quietly(self):
        rows = [{"id": 1, "title": "Kid A", "year": 2000}]
        hit, tier = collectionscan.match_album(
            _obs("Kid A", 2000, tag_album_ids=["nonsense"]), rows,
            resolve_album_id=lambda _tid, _title: None)
        self.assertEqual(tier, "title")

    def test_no_resolver_means_no_upstream_call_is_attempted(self):
        """A caller that cannot resolve (offline, or a dry run that must make
        no calls) still gets the tiers that need nothing."""
        rows = [{"id": 1, "title": "Kid A", "year": 2000}]
        hit, tier = collectionscan.match_album(
            _obs("Kid A", 2000, tag_album_ids=["4242"]), rows)
        self.assertEqual(tier, "title")

    def test_the_resolver_is_not_called_when_the_rg_tier_already_hit(self):
        """Each resolve is a rate-limited upstream call. The cheap tier must
        short-circuit it, or a fully-tagged collection pays for a lookup it
        never needed on every album."""
        calls = []
        rows = [{"id": 1, "title": "X", "mb_release_group_id": "rg-1"}]
        collectionscan.match_album(
            _obs("X", mb_release_group_ids=["rg-1"], tag_album_ids=["4242"]),
            rows,
            resolve_album_id=lambda tid, title: calls.append(tid))
        self.assertEqual(calls, [])


class TierNameTest(unittest.TestCase):
    """The tier vocabulary is a published contract with P6's differential."""

    def test_the_tier_names_are_the_clis(self):
        self.assertEqual(
            collectionscan.TIERS,
            ("tag_id", "title", "xref_bridge", "global_id"))


class BlocklistTest(unittest.TestCase):
    """Bucket folders must never be resolved or matched as a single artist.

    The check fires BEFORE name-binding, which is the whole point: a
    "Compilations" folder that reaches name-binding latches onto a same-named
    monitored row, and every album under it then reads back as not in that
    artist's discography.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.db = Database(str(Path(self._tmp.name) / "t.db"))
        self.db.init()

    def test_a_blocked_name_is_a_bucket(self):
        self.db.add_artist_block(name="Various Artists")
        self.assertTrue(
            collectionscan.is_blocked_dir(self.db, "Various Artists"))

    def test_an_unblocked_name_is_not_a_bucket(self):
        self.assertFalse(collectionscan.is_blocked_dir(self.db, "Radiohead"))

    def test_the_check_folds_the_way_the_block_table_does(self):
        """Blocks are stored under normalize_title, which strips punctuation
        and folds '&' to 'and'. If the two sides folded differently, a name
        blocked on the page would not be blocked by the scan -- and the
        operator would have no way to tell."""
        self.db.add_artist_block(name="V.A.")
        self.assertTrue(collectionscan.is_blocked_dir(self.db, "VA"))

    def test_case_and_surrounding_space_do_not_matter(self):
        self.db.add_artist_block(name="Compilations")
        self.assertTrue(
            collectionscan.is_blocked_dir(self.db, "  compilations  "))

    def test_an_empty_name_is_not_a_bucket(self):
        self.assertFalse(collectionscan.is_blocked_dir(self.db, ""))

    def test_there_is_no_builtin_fallback_list(self):
        """The CLI carried _BUILTIN_BLOCK_NAMES because a scan could run while
        unable to reach the server, and falling back to nothing would let a
        bucket folder latch onto a real row. Server-side that cannot happen --
        this is a local SELECT -- so a built-in list would only be a second,
        stale source of truth for something the operator controls on a page.
        """
        self.assertFalse(hasattr(collectionscan, "_BUILTIN_BLOCK_NAMES"))
        self.assertFalse(hasattr(collectionscan, "_SKIP_ARTIST_NAMES"))
        self.assertFalse(hasattr(collectionscan, "_VA_MB_UUIDS"))

    def test_the_server_already_seeds_what_the_cli_hard_coded(self):
        """This is why dropping the fallback costs nothing: m032 SEEDS
        artist_blocks with the same names the CLI carries as built-ins, so a
        brand-new database already blocks them. The CLI's copy was never the
        only source of truth -- it was a second one, for a case (no server
        reachable) that no longer exists.
        """
        for bucket in ("Various Artists", "VA", "V.A.", "Compilations",
                       "#Compilations", "Non-Album",
                       "Verschillende artiesten"):
            with self.subTest(bucket=bucket):
                self.assertTrue(
                    collectionscan.is_blocked_dir(self.db, bucket),
                    f"{bucket!r} is not blocked on a fresh database")

    def test_a_real_artist_is_not_blocked_by_the_seed(self):
        for name in ("Radiohead", "Various Cheeses", "Compilation Records"):
            with self.subTest(name=name):
                self.assertFalse(collectionscan.is_blocked_dir(self.db, name))

    def test_an_emptied_blocklist_is_honoured_as_empty(self):
        """An operator who deleted every row meant it."""
        self.db.add_artist_block(name="Various Artists")
        blocks = self.db.artist_blocks()
        for row in blocks:
            self.db.remove_artist_block(row["id"])
        self.assertFalse(
            collectionscan.is_blocked_dir(self.db, "Various Artists"))

class _FakeStorage:
    """A storage backend built from a plain dict, so run_scan can be driven
    without a filesystem or an agent.

    `tree` maps artist dir -> list of (album_reldir_suffix, kwargs). Raises
    whatever `raise_on_list` / `raise_on_inventory` hold, so the abort paths
    are exercised the way a real unreachable agent exercises them.
    """

    def __init__(self, tree=None):
        self.tree = tree or {}
        self.raise_on_list = None
        self.raise_on_inventory = None
        self.inventory_calls = []
        self.signal_calls = []
        self.tag_calls = []
        #: (reldir, known_signatures) per call.
        self.known_calls = []
        #: Transient (retryable) failures to serve before answering, as a
        #: flaky tailnet or a restarting agent would.
        self.transient_list_failures = 0
        self.transient_inventory_failures = 0
        #: After this many successful inventory calls, the agent goes away
        #: and stays away — a mid-run outage rather than a blip.
        self.fail_inventory_after = None

    def available(self):
        return True

    def list_artist_dirs(self):
        if self.transient_list_failures > 0:
            self.transient_list_failures -= 1
            raise storage.CollectionUnavailable("agent unreachable")
        if self.raise_on_list is not None:
            raise self.raise_on_list
        return sorted(self.tree)

    def inventory(self, artist_reldir, *, with_track_signal=True,
                  with_track_tags=False, known_signatures=None):
        self.inventory_calls.append(artist_reldir)
        self.known_calls.append((artist_reldir, known_signatures))
        self.signal_calls.append((artist_reldir, with_track_signal))
        #: (reldir, with_track_tags) per call. Separate from signal_calls
        #: because the two flags gate two separate full parses of every
        #: audio file, and a test that watches only one cannot see the
        #: other being asked for by mistake.
        self.tag_calls.append((artist_reldir, with_track_tags))
        if self.transient_inventory_failures > 0:
            self.transient_inventory_failures -= 1
            raise storage.CollectionUnavailable("agent unreachable")
        if (self.fail_inventory_after is not None
                and len(self.signal_calls) > self.fail_inventory_after):
            raise storage.CollectionUnavailable("agent unreachable")
        if self.raise_on_inventory is not None:
            raise self.raise_on_inventory
        albums = []
        for title, kwargs in self.tree.get(artist_reldir, []):
            kwargs = dict(kwargs)
            reldir = f"{artist_reldir}/{title}"
            signature = kwargs.pop("signature", (1, 10, 100))
            # What the real parse does with the cache: an album still at its
            # known signature is not tag-read.
            if (not with_track_tags
                    or (known_signatures or {}).get(reldir) == signature):
                kwargs.pop("track_tags", None)
            albums.append(collectioninv.AlbumObservation(
                title=title,
                year=kwargs.pop("year", None),
                reldir=reldir,
                signature=signature,
                **kwargs))
        return collectioninv.ArtistInventory(
            version=collectioninv.INVENTORY_VERSION,
            reldir=artist_reldir, name=artist_reldir, albums=albums)


class _FakeClock:
    """A monotonic clock that advances only when something sleeps.

    Every retry assertion here is about the SCHEDULE — how long it waits and
    when it gives up — so a real clock would make the suite both slow and
    flaky while testing the machine's timer rather than our arithmetic.
    """

    def __init__(self):
        self.now = 0.0
        self.slept = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds

    @property
    def total_slept(self) -> float:
        return sum(self.slept)


class _FlakyCall:
    """Fails `times` times, then returns `value`.

    Records the clock at each attempt when given one. The schedule has to be
    asserted from those timestamps rather than from the individual sleep
    calls: the backoff is deliberately sliced into short waits so it can
    notice a cancel, so one 4s backoff arrives as eight 0.5s sleeps.
    """

    def __init__(self, times, value="ok", exc=None, clock=None):
        self.remaining = times
        self.value = value
        self.exc = exc or storage.CollectionUnavailable("agent unreachable")
        self.calls = 0
        self._clock = clock
        self.at = []

    def __call__(self):
        self.calls += 1
        if self._clock is not None:
            self.at.append(self._clock.time())
        if self.remaining > 0:
            self.remaining -= 1
            raise self.exc
        return self.value

    @property
    def gaps(self):
        """Seconds between successive attempts."""
        return [round(b - a, 6) for a, b in zip(self.at, self.at[1:])]


class AgentRetryTest(unittest.TestCase):
    """A blip between Seekr and the collection agent must not cost a run.

    The budget is deliberately long (minutes), which makes two things matter
    more than the happy path: that a PERMANENT failure never enters the loop,
    and that Cancel is answered during a backoff rather than after it.
    """

    def _retry(self, call, clock=None, **kw):
        clock = clock or _FakeClock()
        kw.setdefault("what", "test call")
        return collectionscan._with_agent_retry(
            call, sleep=clock.sleep, clock=clock.time, **kw,
        ), clock

    def test_a_call_that_succeeds_is_not_delayed(self):
        call = _FlakyCall(times=0)
        result, clock = self._retry(call)
        self.assertEqual(result, "ok")
        self.assertEqual(call.calls, 1)
        self.assertEqual(clock.slept, [])

    def test_a_transient_failure_is_retried_and_the_value_returned(self):
        clock = _FakeClock()
        call = _FlakyCall(times=3, clock=clock)
        result, _ = self._retry(call, clock=clock)
        self.assertEqual(result, "ok")
        self.assertEqual(call.calls, 4)
        self.assertEqual(call.gaps, [1.0, 2.0, 4.0])

    def test_a_permanent_failure_is_not_retried_at_all(self):
        # A transposed API key or a version mismatch answers the same way on
        # attempt fifty. Retrying it just delays the verdict, once per folder.
        call = _FlakyCall(times=1, exc=OSError("collection agent returned 403"))
        with self.assertRaises(OSError):
            self._retry(call)
        self.assertEqual(call.calls, 1)

    def test_it_gives_up_after_the_budget_and_reraises(self):
        call = _FlakyCall(times=10_000)
        with self.assertRaises(storage.CollectionUnavailable):
            self._retry(call)

    def test_it_waits_at_least_the_full_budget_before_giving_up(self):
        clock = _FakeClock()
        call = _FlakyCall(times=10_000)
        with self.assertRaises(storage.CollectionUnavailable):
            self._retry(call, clock=clock)
        self.assertGreaterEqual(
            clock.total_slept, collectionscan.AGENT_RETRY_BUDGET_S,
        )

    def test_the_backoff_grows_and_then_caps(self):
        clock = _FakeClock()
        call = _FlakyCall(times=10_000, clock=clock)
        with self.assertRaises(storage.CollectionUnavailable):
            self._retry(call, clock=clock)
        self.assertEqual(call.gaps[:5], [1.0, 2.0, 4.0, 8.0, 16.0])
        self.assertEqual(
            set(call.gaps[5:]), {30.0},
            "the backoff must cap rather than grow without bound",
        )

    def test_cancel_is_answered_during_a_backoff_not_after_it(self):
        """A 30s sleep would make Cancel look hung for up to 30 seconds.

        The operator has already decided; making them watch a spinner for
        half a minute is how a working feature reads as a broken one.
        """
        clock = _FakeClock()
        call = _FlakyCall(times=10_000)
        stop = []

        def should_stop():
            # Not stopping yet on the first check, so the helper is genuinely
            # partway into a wait rather than refusing to start one.
            stop.append(1)
            return len(stop) > 1

        with self.assertRaises(storage.CollectionUnavailable):
            self._retry(call, clock=clock, should_stop=should_stop)
        self.assertLessEqual(
            clock.total_slept, 1.0,
            "the backoff was served in full despite a cancel",
        )

    def test_a_cancel_before_the_first_wait_stops_immediately(self):
        clock = _FakeClock()
        call = _FlakyCall(times=10_000)
        with self.assertRaises(storage.CollectionUnavailable):
            self._retry(call, clock=clock, should_stop=lambda: True)
        self.assertEqual(clock.slept, [])
        self.assertEqual(call.calls, 1)


def _minimal_ctx(**overrides):
    """A _ScanContext with everything named, for driving one helper directly.

    _ScanContext is frozen and declares all its fields precisely so a missing
    dependency cannot hide; spelling them out here keeps that property in the
    tests rather than defaulting past it.
    """
    fields = dict(
        db=None, storage=overrides.pop("storage_backend", None),
        sources_registry=None, lookups=None, blocks=(), xref=None,
        album_tag_resolver=None, global_lookup=lambda *a, **k: None,
        cached={}, cached_by_dir={}, dry_run=False, incremental=False,
        add_artists=False,
        monitor_mode="all", diagnose=False, tag_first=False, should_stop=None,
    )
    fields.update(overrides)
    return collectionscan._ScanContext(**fields)


class AgentBlipDuringScanTest(unittest.TestCase):
    """A blip costs a folder's wait; an outage costs the run its REMAINING
    folders — never the work it had already finished."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.db = Database(str(Path(self._tmp.name) / "t.db"))
        self.db.init()
        # Instant backoff. The schedule is AgentRetryTest's subject; these
        # tests are about what the RUN does, and should not take five minutes
        # of wall clock to say so. Patched rather than passed because run_scan
        # deliberately exposes no knob for it.
        patcher = patch.object(
            collectionscan, "_AGENT_RETRY_BACKOFF", (0.0,))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, backend, **kw):
        kw.setdefault("add_artists", False)
        return collectionscan.run_scan(None, self.db, backend, **kw)

    def _no_budget(self):
        return patch.object(collectionscan, "AGENT_RETRY_BUDGET_S", 0.0)

    def _own(self, artist, title, source_id="1"):
        """Seed a monitored artist + album so the folder MATCHES.

        Signatures follow retry-on-no-match: only a folder that matched
        something is cached. A folder with no library row behind it keeps no
        signature no matter how the run ends, so a test about preserving
        signatures has to give it one to preserve.
        """
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id=source_id, name=artist)
        self.db.upsert_albums(aid, [{
            "title": title, "year": None, "thumb": None,
            "release_type": "Album", "source": "discogs",
            "source_priority": 0, "discogs_master_id": None,
            "mb_release_group_id": None, "deezer_album_id": None,
        }])
        return aid

    # --- the initial listing ------------------------------------------------

    def test_a_blip_on_the_initial_listing_no_longer_kills_the_run(self):
        backend = _FakeStorage({"Radiohead": [("OK Computer", {})]})
        backend.transient_list_failures = 3
        summary = self._run(backend)
        self.assertEqual(summary["artist_dirs"], 1)
        self.assertFalse(summary.get("agent_lost"))

    def test_the_initial_listing_still_aborts_when_the_budget_runs_out(self):
        backend = _FakeStorage({"Radiohead": []})
        backend.transient_list_failures = 10_000
        with self._no_budget(), self.assertRaises(collectionscan.ScanAborted):
            self._run(backend)

    def test_a_permanent_listing_failure_is_not_retried(self):
        backend = _FakeStorage({"Radiohead": []})
        backend.raise_on_list = OSError("collection agent returned HTTP 403")
        with self.assertRaises(collectionscan.ScanAborted):
            self._run(backend)

    # --- per-folder ---------------------------------------------------------

    def test_a_blip_on_one_folder_no_longer_fails_that_folder(self):
        backend = _FakeStorage({"Radiohead": [("OK Computer", {})]})
        backend.transient_inventory_failures = 2
        summary = self._run(backend)
        self.assertEqual(summary["stats"].get("artist_dirs_failed", 0), 0)
        self.assertNotIn("inventory_failed", summary["degraded"])

    def test_a_slow_folder_fails_only_that_folder(self):
        """The 2026-09-23 production regression, in one test.

        An --index-tracks run met two mega-folders whose inventory read could
        not finish inside the read timeout. Because that arrived as
        CollectionUnavailable, the scan spent the whole 300s budget retrying a
        call that could never succeed and then stopped the entire run. The
        agent was up throughout.
        """
        backend = _FakeStorage({
            "A": [("One", {})], "B": [("Two", {})], "C": [("Three", {})],
        })
        backend.raise_on_inventory = storage.CollectionReadTimeout(
            "collection agent too slow for /inventory after 600s")
        summary = self._run(backend, workers=1)
        self.assertFalse(summary["agent_lost"])
        self.assertNotIn("agent_unreachable", summary["degraded"])
        self.assertEqual(summary["stats"].get("artist_dirs_failed"), 3)

    def test_a_slow_folder_is_not_retried_on_the_unreachable_budget(self):
        # Retrying makes it worse: the agent keeps walking the folder after we
        # hang up, so each attempt adds a concurrent walk of the same folder.
        backend = _FakeStorage({"A": [("One", {})]})
        backend.raise_on_inventory = storage.CollectionReadTimeout("too slow")
        self._run(backend, workers=1)
        self.assertEqual(backend.inventory_calls.count("A"), 1)

    def test_a_sustained_outage_stops_the_run_and_says_so(self):
        backend = _FakeStorage({
            "A": [("One", {})], "B": [("Two", {})], "C": [("Three", {})],
        })
        backend.fail_inventory_after = 1
        with self._no_budget():
            summary = self._run(backend, workers=1)
        self.assertTrue(summary["agent_lost"])
        self.assertIn("agent_unreachable", summary["degraded"])

    def test_a_sustained_outage_keeps_the_signatures_already_earned(self):
        """The regression that matters most.

        run_scan writes the incremental signature cache ONCE, after the folder
        loop. An abort that propagates out of run_scan skips that line and
        discards the whole run — which is exactly how restarting the container
        to stop a scan loses its entire pass. Losing a run to a dead agent the
        same way would be the same bug with a different trigger.
        """
        self._own("A", "One", source_id="1")
        self._own("B", "Two", source_id="2")
        backend = _FakeStorage({
            "A": [("One", {})], "B": [("Two", {})], "C": [("Three", {})],
        })
        backend.fail_inventory_after = 1
        with self._no_budget():
            summary = self._run(backend, workers=1)
        self.assertTrue(summary["agent_lost"])
        cached = self.db.get_scan_signatures(
            collectionscan.db_module.DEFAULT_SCAN_ROOT_KEY)
        self.assertIn(
            "A/One", cached,
            "the folder scanned before the agent died kept no signature, so "
            "the next --incremental run redoes it",
        )

    def test_a_sustained_outage_stops_visiting_further_folders(self):
        # Otherwise a dead agent costs the full budget per folder: on 24,000
        # folders the run never finishes.
        backend = _FakeStorage({f"{i:03d}": [("X", {})] for i in range(30)})
        backend.fail_inventory_after = 1
        with self._no_budget():
            self._run(backend, workers=1)
        self.assertLess(
            len(backend.inventory_calls), 30,
            "every folder was still visited after the agent was declared gone",
        )

    @staticmethod
    def _stop_after_first_check():
        """False at the folder boundary, True once a retry is under way.

        A should_stop that is True from the start never reaches the retry at
        all -- _scan_one_dir returns at its first check, before inventory is
        called -- so a test using one asserts nothing about cancelling DURING
        a wait, however it is named.
        """
        calls = []

        def should_stop():
            calls.append(1)
            return len(calls) > 1

        return should_stop

    def test_a_cancel_during_a_retry_is_not_blamed_on_the_agent(self):
        # NOTE: no _no_budget() here. Exhausting the budget is the other
        # path; this one has to be the cancel arriving first.
        backend = _FakeStorage({"A": [("One", {})]})
        backend.fail_inventory_after = 0
        summary = self._run(backend, workers=1,
                            should_stop=self._stop_after_first_check())
        self.assertTrue(
            backend.inventory_calls,
            "the retry path was never entered, so this proves nothing",
        )
        self.assertTrue(summary["cancelled"])
        self.assertFalse(
            summary["agent_lost"],
            "a run the operator stopped was not let down by the agent",
        )

    def test_a_folder_abandoned_by_a_cancel_counts_as_cancelled(self):
        # Not as agent-down: the operator would otherwise be shown a list of
        # "unreachable" folders for a run they stopped themselves, and sent
        # to debug an agent that was fine.
        backend = _FakeStorage({"A": [("One", {})]})
        backend.fail_inventory_after = 0
        summary = self._run(backend, workers=1,
                            should_stop=self._stop_after_first_check())
        self.assertNotIn("agent_unreachable", summary["degraded"])
        self.assertEqual(
            summary["stats"].get("artist_dirs_skipped_agent_down", 0), 0)
        self.assertEqual(summary["stats"].get("artist_dirs_cancelled", 0), 1)

    def test_a_cancel_while_waiting_for_the_listing_is_not_an_error(self):
        """Cancelling during the initial retry must not read as a fault.

        The listing can now wait minutes before failing, which is exactly
        when an operator watching a stalled panel presses Cancel. Reporting
        ScanAborted then puts "check the collection agent or the music
        mount" in front of someone whose agent is merely slow, for a run
        they stopped on purpose.
        """
        backend = _FakeStorage({"A": [("One", {})]})
        backend.transient_list_failures = 10_000
        summary = self._run(backend,
                            should_stop=self._stop_after_first_check())
        self.assertTrue(summary["cancelled"])
        self.assertFalse(summary["agent_lost"])
        self.assertEqual(summary["artist_dirs"], 0)

    def test_the_track_signal_reread_is_retried_before_it_degrades(self):
        """The re-read falls back to thinner evidence rather than failing.

        That is right when the collection is genuinely unreadable and wrong
        for a blip: this run's identity proof is what decides which artist a
        folder binds to, and a weaker one fails closed at best and binds the
        wrong row at worst. Degrading is the floor, not the first response.
        """
        # Driven directly: this path is reached only from the ADD flow, which
        # needs a source registry and a resolved artist. Building all that to
        # observe one retry would test the add flow, not the retry.
        backend = _FakeStorage({"A": [("One", {})]})
        report = collectionscan._ScanReport()
        ctx = _minimal_ctx(storage_backend=backend)
        # Read the lean inventory BEFORE arming the blip, so the failures
        # land on the re-read under test rather than on the setup.
        lean = backend.inventory("A", with_track_signal=False)
        backend.transient_inventory_failures = 2

        fresh = collectionscan._with_track_signal(ctx, report, "A", lean)

        self.assertEqual(
            backend.transient_inventory_failures, 0,
            "the track-signal re-read gave up on the first blip",
        )
        self.assertIsNotNone(fresh)
        self.assertEqual(
            report.stats.get("track_signal_reread_failed", 0), 0)

    def test_the_track_signal_reread_still_degrades_once_the_budget_is_gone(self):
        # The fallback is the floor and must survive: losing the folder means
        # no artist at all, and thinner evidence fails closed.
        backend = _FakeStorage({"A": [("One", {})]})
        backend.transient_inventory_failures = 10_000
        report = collectionscan._ScanReport()
        ctx = _minimal_ctx(storage_backend=backend)
        lean = collectioninv.ArtistInventory(
            version=collectioninv.INVENTORY_VERSION,
            reldir="A", name="A", albums=[])

        with self._no_budget():
            fresh = collectionscan._with_track_signal(ctx, report, "A", lean)

        self.assertIs(fresh, lean, "the caller lost its fallback inventory")
        self.assertEqual(
            report.stats.get("track_signal_reread_failed", 0), 1)

    def test_the_listing_still_aborts_when_nobody_cancelled(self):
        backend = _FakeStorage({"A": [("One", {})]})
        backend.transient_list_failures = 10_000
        with self._no_budget(), self.assertRaises(collectionscan.ScanAborted):
            self._run(backend, should_stop=lambda: False)


class ScanResultRenderingTest(unittest.TestCase):
    """The three ways a run can end must each get their own headline.

    A run stopped by a dead agent is not a cancellation and not a clean walk,
    and the operator's next move (check the agent) differs from both. Rendered
    through the real template, because a Jinja branch that never fires reports
    a successful scan of however many folders it managed.
    """

    def _render(self, **summary):
        import web
        base = {
            "dry_run": False, "cancelled": False, "agent_lost": False,
            "artist_dirs": 30, "stats": {}, "degraded": {},
            "degraded_counts": {}, "unmatched": [], "unmatched_total": 0,
            "lookups_available": True,
        }
        base.update(summary)
        out = web.templates.get_template("_scan_result.html").render(
            summary=base, error=None)
        # Collapsed because the phrases wrap across source lines.
        return " ".join(out.split())

    def test_a_clean_run_says_what_it_walked(self):
        self.assertIn("Walked 30 artist folders", self._render())

    def test_twin_merges_and_refusals_are_listed_for_review(self):
        out = self._render(
            auto_merged=[("$uicideboy$", "27301 into 7: 2 album(s) moved, 1 folded")],
            auto_merged_total=1,
            auto_merge_refused=[("Prometheus", "kept 4 apart from 3: different ids")],
            auto_merge_refused_total=1)
        self.assertIn("1 duplicate artist row(s) merged", out)
        self.assertIn("27301 into 7", out)
        self.assertIn("1 same-named artist row(s) not merged", out)
        self.assertIn('href="/ui/merge-split-artists"', out)

    def test_a_dry_run_says_the_twins_would_be_merged(self):
        out = self._render(dry_run=True, auto_merged_total=1,
                           auto_merged=[("X", "2 into 1: 0 album(s) moved")])
        self.assertIn("1 duplicate artist row(s) would be merged", out)

    def test_a_cancelled_run_says_stopped_early(self):
        out = self._render(cancelled=True,
                           stats={"artist_dirs_cancelled": 4})
        self.assertIn("Stopped early", out)
        self.assertNotIn("Walked 30", out)

    def test_a_lost_agent_gets_its_own_headline_and_count(self):
        out = self._render(
            agent_lost=True,
            stats={"artist_dirs_skipped_agent_down": 29},
            degraded={"agent_unreachable": ["B", "C"]},
            degraded_counts={"agent_unreachable": 2},
        )
        self.assertIn("the collection went away", out)
        self.assertIn("29 of 30 artist folders were not visited", out)
        self.assertNotIn("Walked 30", out)
        self.assertNotIn("Stopped early", out)

    def test_a_lost_agent_says_the_next_run_resumes(self):
        # The operator's real question after this banner is "have I lost the
        # last six hours?" -- the answer is no, and it has to be on the page.
        out = self._render(agent_lost=True,
                           stats={"artist_dirs_skipped_agent_down": 29})
        self.assertIn("resumes from there", out)


class RunScanTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.db = Database(str(Path(self._tmp.name) / "t.db"))
        self.db.init()

    def _artist(self, name, source_id="1", source="discogs"):
        aid, _ = self.db.add_artist(
            source=source, source_artist_id=source_id, name=name)
        return aid

    def _album(self, artist_id, title, year=None, **extra):
        row = {"title": title, "year": year, "thumb": None,
               "release_type": "Album", "source": "discogs",
               "source_priority": 0, "discogs_master_id": None,
               "mb_release_group_id": None, "deezer_album_id": None}
        row.update(extra)
        self.db.upsert_albums(artist_id, [row])
        for a in self.db.get_albums_for_artist(artist_id):
            if a["title"] == title:
                return a["id"]
        raise AssertionError(f"album {title!r} was not created")

    def _run(self, storage_backend, **kw):
        kw.setdefault("add_artists", False)
        return collectionscan.run_scan(None, self.db, storage_backend, **kw)

    # --- the core behaviour ------------------------------------------------

    def test_a_matching_album_is_marked_owned(self):
        aid = self._artist("Radiohead")
        alb = self._album(aid, "Kid A", 2000)
        self._run(_FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}))
        self.assertTrue(self.db.get_album(alb)["owned"])

    def test_the_scan_records_the_path_it_found_the_album_at(self):
        aid = self._artist("Radiohead")
        alb = self._album(aid, "Kid A", 2000)
        self._run(_FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}))
        self.assertEqual(self.db.get_album(alb)["path"], "Radiohead/Kid A")

    def test_a_dry_run_writes_nothing(self):
        aid = self._artist("Radiohead")
        alb = self._album(aid, "Kid A", 2000)
        self._run(_FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}),
                  dry_run=True)
        self.assertFalse(self.db.get_album(alb)["owned"])

    def test_an_album_that_matches_nothing_is_left_alone(self):
        aid = self._artist("Radiohead")
        alb = self._album(aid, "Amnesiac", 2001)
        summary = self._run(
            _FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}))
        self.assertFalse(self.db.get_album(alb)["owned"])
        self.assertEqual(summary["stats"].get("albums_not_matched"), 1)

    def test_a_newly_owned_album_is_named_in_the_log(self):
        """Per-album narration, restored.

        The scan moving server-side turned these three outcomes into counters
        only, so a real run said HOW MANY albums it owned and never WHICH.
        The old CLI logged each one; because it ran in the collection-agent
        container, that read as "the agent logs". Re-running with --dry-run is
        not a substitute: it changes nothing, so it cannot confirm what a real
        run actually did.
        """
        aid = self._artist("Radiohead")
        self._album(aid, "Kid A", 2000)
        with self.assertLogs("seekr.collectionscan", level="INFO") as cm:
            self._run(_FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}))
        self.assertTrue(
            any("marked owned: Radiohead — Kid A" in line for line in cm.output),
            cm.output,
        )

    def test_a_backfilled_location_is_named_in_the_log(self):
        aid = self._artist("Radiohead")
        alb = self._album(aid, "Kid A", 2000)
        self.db.set_owned(alb, True)
        with self.assertLogs("seekr.collectionscan", level="INFO") as cm:
            self._run(_FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}))
        self.assertTrue(
            any("updated path: Radiohead — Kid A" in line for line in cm.output),
            cm.output,
        )

    def test_an_unmatched_album_is_named_in_the_log(self):
        # WARNING, as it was before: the summary's `unmatched` list is capped
        # for rendering, so on a large run the page shows a sample and the log
        # is the only place the whole set exists.
        self._artist("Radiohead")
        with self.assertLogs("seekr.collectionscan", level="WARNING") as cm:
            self._run(_FakeStorage({"Radiohead": [("Amnesiac", {})]}))
        self.assertTrue(
            any("no match: Radiohead — Amnesiac" in line for line in cm.output),
            cm.output,
        )

    def test_an_album_already_owned_at_the_right_path_stays_quiet(self):
        # Most albums in a re-scan are this. Narrating them would bury the
        # lines that mean something under the ones that mean nothing changed.
        aid = self._artist("Radiohead")
        alb = self._album(aid, "Kid A", 2000)
        self.db.set_owned(alb, True)
        self._run(_FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}))
        with self.assertLogs("seekr.collectionscan", level="INFO") as cm:
            self._run(_FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}))
        # Scoped to the per-album lines: the run legitimately logs other
        # things, so assertNoLogs would pass or fail for unrelated reasons.
        narration = [line for line in cm.output
                     if "marked owned:" in line or "updated path:" in line]
        self.assertEqual(narration, [], "a no-op re-scan narrated an album")

    def test_a_dry_run_does_not_narrate_an_album_twice(self):
        # The [DRY] line already names it; a second line saying it was owned
        # would be a lie as well as a duplicate.
        aid = self._artist("Radiohead")
        self._album(aid, "Kid A", 2000)
        with self.assertLogs("seekr.collectionscan", level="INFO") as cm:
            self._run(_FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}),
                      dry_run=True)
        self.assertFalse(
            any("marked owned:" in line for line in cm.output), cm.output)
        self.assertTrue(
            any("[DRY] would own" in line for line in cm.output), cm.output)

    def test_a_compilation_tagged_album_is_skipped(self):
        """Not a single artist's release, so force-fitting it under whichever
        contributor the folder resolved to writes a wrong owner silently."""
        aid = self._artist("Radiohead")
        alb = self._album(aid, "Kid A", 2000)
        summary = self._run(_FakeStorage(
            {"Radiohead": [("Kid A", {"year": 2000, "is_compilation": True})]}))
        self.assertFalse(self.db.get_album(alb)["owned"])
        self.assertEqual(
            summary["stats"].get("albums_skipped_compilation_tag"), 1)

    def test_genres_and_manifests_are_pushed_for_a_matched_album(self):
        aid = self._artist("Radiohead")
        alb = self._album(aid, "Kid A", 2000)
        self._run(_FakeStorage({"Radiohead": [("Kid A", {
            "year": 2000, "genres": ["Electronic"],
            "files": [("01.flac", 10, 1.0)]})]}))
        self.assertEqual(
            [r["relpath"] for r in self.db.get_album_files(alb)], ["01.flac"])

    def test_they_are_refreshed_for_an_ALREADY_owned_album(self):
        """A re-scan after re-tagging must update them, or the only way to fix
        a bad genre is to un-own the album first."""
        aid = self._artist("Radiohead")
        alb = self._album(aid, "Kid A", 2000)
        self.db.set_owned(alb, True)
        self._run(_FakeStorage({"Radiohead": [("Kid A", {
            "year": 2000, "files": [("01.flac", 10, 1.0)]})]}))
        self.assertEqual(len(self.db.get_album_files(alb)), 1)

    # --- the governing safety property -------------------------------------

    def test_a_scan_never_un_owns(self):
        """Ownership only ever goes one way. That is what makes a partial or
        failed run safe by construction."""
        aid = self._artist("Someone Else")
        alb = self._album(aid, "Not In The Collection", 1999)
        self.db.set_owned(alb, True)
        self._run(_FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}))
        self.assertTrue(self.db.get_album(alb)["owned"])

    def test_an_empty_collection_un_owns_nothing(self):
        aid = self._artist("Radiohead")
        alb = self._album(aid, "Kid A", 2000)
        self.db.set_owned(alb, True)
        self._run(_FakeStorage({}))
        self.assertTrue(self.db.get_album(alb)["owned"])

    # --- failure --------------------------------------------------------

    def test_an_unreachable_backend_aborts_and_records_no_signatures(self):
        """Otherwise the next --incremental run skips folders this one never
        looked at, and the miss is permanent."""
        storage_backend = _FakeStorage({"Radiohead": [("Kid A", {})]})
        storage_backend.raise_on_list = OSError("agent unreachable")
        with self.assertRaises(collectionscan.ScanAborted):
            self._run(storage_backend)
        self.assertEqual(self.db.get_scan_signatures("default"), {})

    def test_one_unreadable_folder_does_not_fail_the_run(self):
        storage_backend = _FakeStorage({"Radiohead": [("Kid A", {})]})
        storage_backend.raise_on_inventory = OSError("permission denied")
        summary = self._run(storage_backend)
        self.assertEqual(summary["stats"].get("artist_dirs_failed"), 1)
        self.assertIn("inventory_failed", summary["degraded"])

    def test_an_unreadable_folder_is_not_cached_so_it_is_retried(self):
        storage_backend = _FakeStorage({"Radiohead": [("Kid A", {})]})
        storage_backend.raise_on_inventory = OSError("permission denied")
        self._run(storage_backend)
        self.assertEqual(self.db.get_scan_signatures("default"), {})

    # --- incremental -------------------------------------------------------

    def test_incremental_skips_an_unchanged_album(self):
        aid = self._artist("Radiohead")
        self._album(aid, "Kid A", 2000)
        tree = {"Radiohead": [("Kid A", {"year": 2000})]}
        self._run(_FakeStorage(tree))
        second = self._run(_FakeStorage(tree), incremental=True)
        self.assertEqual(second["stats"].get("albums_skipped_unchanged"), 1)

    def test_incremental_reprocesses_a_changed_album(self):
        aid = self._artist("Radiohead")
        self._album(aid, "Kid A", 2000)
        self._run(_FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}))
        changed = _FakeStorage({"Radiohead": [
            ("Kid A", {"year": 2000, "signature": (2, 20, 200)})]})
        second = self._run(changed, incremental=True)
        self.assertNotEqual(second["stats"].get("albums_skipped_unchanged"), 1)

    # --- targeted (artist_dirs) --------------------------------------------
    #
    # autotag.sh names the folders beets just imported into, so a post-import
    # scan reads those instead of walking every artist folder.

    def test_a_targeted_run_never_lists_the_collection(self):
        backend = _FakeStorage({"Radiohead": [("Kid A", {})]})
        backend.raise_on_list = AssertionError("listed the collection")
        self._run(backend, artist_dirs=["Radiohead"])
        self.assertEqual(backend.inventory_calls, ["Radiohead"])

    def test_a_targeted_run_visits_only_the_listed_folders_once_each(self):
        backend = _FakeStorage({"A": [("x", {})], "B": [("y", {})],
                                "C": [("z", {})]})
        summary = self._run(backend, artist_dirs=["C", "A", "C"])
        self.assertEqual(sorted(backend.inventory_calls), ["A", "C"])
        self.assertEqual(summary["artist_dirs"], 2)

    def test_a_targeted_run_owns_what_it_finds(self):
        aid = self._artist("Radiohead")
        alb = self._album(aid, "Kid A", 2000)
        self._run(_FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}),
                  artist_dirs=["Radiohead"], incremental=True)
        album = self.db.get_album(alb)
        self.assertTrue(album["owned"])
        self.assertEqual(album["path"], "Radiohead/Kid A")

    def test_a_targeted_run_leaves_other_folders_signatures_alone(self):
        a = self._artist("Radiohead")
        self._album(a, "Kid A", 2000)
        b = self._artist("Portishead", source_id="2")
        self._album(b, "Dummy", 1994)
        tree = {"Radiohead": [("Kid A", {"year": 2000})],
                "Portishead": [("Dummy", {"year": 1994})]}
        self._run(_FakeStorage(tree))
        before = self.db.get_scan_signatures("default")
        self.assertIn("Portishead/Dummy", before)
        changed = {"Radiohead": [("Kid A", {"year": 2000,
                                            "signature": (2, 20, 200)})],
                   "Portishead": tree["Portishead"]}
        self._run(_FakeStorage(changed), incremental=True,
                  artist_dirs=["Radiohead"])
        after = self.db.get_scan_signatures("default")
        self.assertEqual(after["Portishead/Dummy"],
                         before["Portishead/Dummy"])
        self.assertNotEqual(after["Radiohead/Kid A"],
                            before["Radiohead/Kid A"])

    def test_a_targeted_incremental_run_still_skips_unchanged_albums(self):
        """It loads only its folders' signatures; those must still reach the
        backend, or every post-import scan re-parses whole folders."""
        aid = self._artist("Radiohead")
        self._album(aid, "Kid A", 2000)
        tree = {"Radiohead": [("Kid A", {"year": 2000})],
                "Other": [("x", {})]}
        self._run(_FakeStorage(tree))
        backend = _FakeStorage(tree)
        second = self._run(backend, incremental=True,
                           artist_dirs=["Radiohead"])
        self.assertEqual(second["stats"].get("albums_skipped_unchanged"), 1)
        self.assertEqual(backend.known_calls,
                         [("Radiohead", {"Radiohead/Kid A": (1, 10, 100)})])

    def test_a_listed_folder_that_is_gone_fails_and_is_not_cached(self):
        class _Strict(_FakeStorage):
            def inventory(self, artist_reldir, **kw):
                if artist_reldir not in self.tree:
                    self.inventory_calls.append(artist_reldir)
                    raise OSError(f"not an artist directory: {artist_reldir}")
                return super().inventory(artist_reldir, **kw)

        summary = self._run(_Strict({}), artist_dirs=["Gone"])
        self.assertEqual(summary["degraded"]["inventory_failed"], ["Gone"])
        self.assertEqual(self.db.get_scan_signatures("default"), {})

    # --- stubs from the agent ----------------------------------------------
    #
    # An album still at its known signature arrives as a stub: signature and
    # nothing else. Matching one would bind it by title alone, with none of
    # its tag evidence, and cache its signature as if it had been read.

    def test_a_stub_at_the_cached_signature_counts_as_unchanged(self):
        aid = self._artist("Radiohead")
        self._album(aid, "Kid A", 2000)
        self._run(_FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}))
        stubbed = _FakeStorage({"Radiohead": [
            ("Kid A", {"year": 2000, "unchanged": True})]})
        second = self._run(stubbed, incremental=True)
        self.assertEqual(second["stats"].get("albums_skipped_unchanged"), 1)
        self.assertNotIn("albums_skipped_stub_mismatch", second["stats"])

    def test_a_stub_is_never_matched_even_when_the_cache_disagrees(self):
        """Cannot happen today -- the agent stubs only what the server sent
        -- which is exactly why it has to fail loudly rather than quietly if
        a future agent ever does it."""
        aid = self._artist("Radiohead")
        alb = self._album(aid, "Kid A", 2000)
        stubbed = _FakeStorage({"Radiohead": [
            ("Kid A", {"year": 2000, "unchanged": True})]})
        summary = self._run(stubbed)          # a FULL scan: nothing cached
        self.assertFalse(self.db.get_album(alb)["owned"])
        self.assertIsNone(self.db.get_album(alb)["path"])
        self.assertEqual(self.db.get_scan_signatures("default"), {})
        self.assertEqual(
            summary["stats"].get("albums_skipped_stub_mismatch"), 1)
        self.assertNotIn("albums_skipped_unchanged", summary["stats"])

    def test_a_stub_mismatch_warns_once_per_run_not_once_per_album(self):
        self._artist("Radiohead")
        self._artist("Bjork", source_id="2")
        stubbed = _FakeStorage({
            "Radiohead": [("Kid A", {"unchanged": True}),
                          ("Amnesiac", {"unchanged": True})],
            "Bjork": [("Homogenic", {"unchanged": True})],
        })
        with self.assertLogs("seekr.collectionscan", level="WARNING") as cm:
            summary = self._run(stubbed)
        stub_lines = [m for m in cm.output if "stub" in m]
        self.assertEqual(len(stub_lines), 1, cm.output)
        self.assertEqual(
            summary["stats"].get("albums_skipped_stub_mismatch"), 3)

    def _refused_after_a_full_run(self):
        """A full run caches Kid A at (1, 10, 100); then the agent stubs it
        at a signature the server never sent."""
        aid = self._artist("Radiohead")
        self._album(aid, "Kid A", 2000)
        self._run(_FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}))
        self.assertIn("Radiohead/Kid A",
                      self.db.get_scan_signatures("default"))
        return _FakeStorage({"Radiohead": [
            ("Kid A", {"year": 2000, "unchanged": True,
                       "signature": (9, 9, 9)})]})

    def test_a_refused_stub_is_forgotten_so_the_next_run_reads_it(self):
        """Refusing is not enough: with its signature still cached, the next
        run would send the same map, get the same stub and refuse it again,
        for ever. Forgetting it makes the next run ask for a full read."""
        stubbed = self._refused_after_a_full_run()
        self._run(stubbed, incremental=True)
        self.assertNotIn("Radiohead/Kid A",
                         self.db.get_scan_signatures("default"))
        again = _FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]})
        self._run(again, incremental=True)
        self.assertEqual(again.known_calls, [("Radiohead", None)])

    def test_a_dry_run_refuses_a_stub_but_forgets_nothing(self):
        stubbed = self._refused_after_a_full_run()
        self._run(stubbed, incremental=True, dry_run=True)
        self.assertIn("Radiohead/Kid A",
                      self.db.get_scan_signatures("default"))

    def test_a_refused_stub_is_named_by_album_in_the_log_and_the_report(self):
        stubbed = self._refused_after_a_full_run()
        with self.assertLogs("seekr.collectionscan", level="WARNING") as cm:
            summary = self._run(stubbed, incremental=True)
        stub_lines = [m for m in cm.output if "stub" in m]
        self.assertIn("Radiohead/Kid A", stub_lines[0])
        self.assertEqual(summary["degraded"].get("stub_refused"),
                         ["Radiohead/Kid A"])

    def test_a_folder_of_stubs_stops_before_any_resolution(self):
        self._artist("Radiohead")
        stubbed = _FakeStorage({"Radiohead": [
            ("Kid A", {"unchanged": True})]})
        with patch.object(collectionscan, "is_blocked_dir") as blocked, \
                patch.object(collectionscan, "_name_bound_rows") as bound:
            self._run(stubbed)
        blocked.assert_not_called()
        bound.assert_not_called()

    def test_a_stub_beside_a_changed_album_leaves_the_changed_one_matched(self):
        aid = self._artist("Radiohead")
        kid_a = self._album(aid, "Kid A", 2000)
        amnesiac = self._album(aid, "Amnesiac", 2001)
        self._run(_FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}))
        mixed = _FakeStorage({"Radiohead": [
            ("Kid A", {"year": 2000, "unchanged": True}),
            ("Amnesiac", {"year": 2001, "signature": (3, 30, 300)})]})
        second = self._run(mixed, incremental=True)
        self.assertTrue(self.db.get_album(amnesiac)["owned"])
        self.assertTrue(self.db.get_album(kid_a)["owned"])
        self.assertEqual(second["stats"].get("albums_skipped_unchanged"), 1)

    def test_a_no_match_directory_is_never_cached(self):
        """Retry-on-no-match: a folder that matched nothing must be retried,
        or a folder whose artist arrives later is skipped for ever."""
        self._artist("Radiohead")
        self._run(_FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}))
        self.assertEqual(self.db.get_scan_signatures("default"), {})

    def test_a_dry_run_writes_no_signatures(self):
        aid = self._artist("Radiohead")
        self._album(aid, "Kid A", 2000)
        self._run(_FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}),
                  dry_run=True)
        self.assertEqual(self.db.get_scan_signatures("default"), {})

    # --- bucket folders ----------------------------------------------------

    def test_a_blocked_folder_is_held_as_a_local_placeholder(self):
        """It used to be skipped outright, which left its albums nowhere to
        live."""
        summary = self._run(_FakeStorage(
            {"Various Artists": [("Some Compilation", {"year": 1999})]}))
        self.assertEqual(summary["stats"].get("artist_dirs_blocked"), 1)
        rows = self.db.artists_by_normalized_name(
            collectionscan.normalize_title("Various Artists"))
        self.assertTrue(rows)

    def test_a_blocked_folder_is_never_name_bound_to_a_real_row(self):
        """The failure this ordering prevents: a stray "Compilations" artist
        row swallowing every compilation in the library."""
        aid = self._artist("Compilations")
        alb = self._album(aid, "Some Compilation", 1999)
        self._run(_FakeStorage(
            {"Compilations": [("Some Compilation", {"year": 1999})]}))
        self.assertFalse(self.db.get_album(alb)["owned"])

    # --- collaborations ----------------------------------------------------

    def test_an_album_is_owned_under_every_artist_that_lists_it(self):
        """A release credited to several artists lives in each contributor's
        discography. Owning it under only the first leaves the rest showing it
        as wanted."""
        a1 = self._artist("Sleaford Mods", source_id="11")
        a2 = self._artist("Sleaford Mods", source_id="22")
        alb1 = self._album(a1, "Divide And Exit", 2014)
        alb2 = self._album(a2, "Divide And Exit", 2014)
        # Two rows share the name, so the name bind refuses and the folder
        # would go unresolved -- drive the owning step directly, which is the
        # unit this behaviour lives in.
        storage_backend = _FakeStorage(
            {"Sleaford Mods": [("Divide And Exit", {"year": 2014})]})
        inv = storage_backend.inventory("Sleaford Mods")
        collectionscan._own_matched_albums(
            self.db, inv, [a1, a2], dry_run=False, stats={},
            # Named rather than defaulted: this unit drives tiers 1-2 only,
            # and saying so is the point -- a tier that arrives as None by
            # omission is how the album-id rung came to be dead code.
            resolve_album_id=None, xref=None, global_lookup=None)
        self.assertTrue(self.db.get_album(alb1)["owned"])
        self.assertTrue(self.db.get_album(alb2)["owned"])

    def test_a_name_shared_by_two_rows_refuses_to_bind(self):
        """MusicBrainz genuinely holds distinct artists of one name. Picking
        one is how a folder latches onto the wrong artist, and nothing
        downstream can tell that from a correct bind."""
        self._artist("Nirvana", source_id="11")
        self._artist("Nirvana", source_id="22")
        summary = self._run(_FakeStorage({"Nirvana": [("Bleach", {})]}))
        self.assertEqual(summary["stats"].get("artist_dirs_unresolved"), 1)

    # --- progress and the summary -----------------------------------------

    def test_progress_reaches_the_total(self):
        self._artist("Radiohead")
        seen = []
        self._run(_FakeStorage({"Radiohead": [("Kid A", {})], "B": []}),
                  progress=lambda d, t: seen.append((d, t)))
        self.assertTrue(seen)
        self.assertEqual(seen[-1], (2, 2))

    def test_the_summary_reports_the_tier_that_matched(self):
        aid = self._artist("Radiohead")
        self._album(aid, "Kid A", 2000)
        summary = self._run(
            _FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}))
        self.assertEqual(summary["stats"].get("albums_matched_via_title"), 1)

    def test_an_id_tag_reports_the_id_tier_not_the_title_tier(self):
        aid = self._artist("ELO")
        self._album(aid, "No Answer", 1971, mb_release_group_id="rg-1")
        summary = self._run(_FakeStorage({"ELO": [
            ("The Electric Light Orchestra",
             {"year": 1971, "mb_release_group_ids": ["rg-1"]})]}))
        self.assertEqual(summary["stats"].get("albums_matched_via_tag_id"), 1)

    def test_the_unmatched_list_is_capped_and_sorted(self):
        self._artist("Radiohead")
        many = [(f"Album {i:04d}", {}) for i in range(1200)]
        summary = self._run(_FakeStorage({"Radiohead": many}), diagnose=True)
        self.assertEqual(summary["unmatched_total"], 1200)
        self.assertEqual(len(summary["unmatched"]),
                         collectionscan.MAX_RESULT_NAMES)
        self.assertEqual(summary["unmatched"], sorted(summary["unmatched"]))

    def test_workers_above_one_produce_the_same_result(self):
        aid = self._artist("Radiohead")
        alb = self._album(aid, "Kid A", 2000)
        self._run(_FakeStorage({"Radiohead": [("Kid A", {"year": 2000})]}),
                  workers=4)
        self.assertTrue(self.db.get_album(alb)["owned"])


class XrefBridgeTest(unittest.TestCase):
    """Tier 3: translating between id namespaces.

    Exists because a folder's files carry the ids BEETS matched (overwhelmingly
    MusicBrainz) while an album row carries the ids SEEKR'S SYNC used. Half the
    library's rows hold no MB release-group id at all, so the cheap tier -- which
    only compares like namespaces -- cannot bind them.
    """

    def test_it_bridges_a_musicbrainz_rgid_to_a_deezer_album_id(self):
        rows = [{"id": 1, "title": "Quite Different", "deezer_album_id": 555}]
        hit = collectionscan.match_album_via_xref(
            _obs("Folder Title", mb_release_group_ids=[_RG]), rows,
            xref=lambda rg: {"deezer_album_id": 555})
        self.assertEqual(hit[0]["id"], 1)
        self.assertEqual(hit[1], _RG)

    def test_it_returns_the_rgid_to_write_back(self):
        """Writing it back turns this run's upstream lookup into a permanent
        binding, so the next scan hits the cheap tier instead."""
        rows = [{"id": 1, "title": "X", "discogs_release_id": 77}]
        hit = collectionscan.match_album_via_xref(
            _obs("X", mb_release_group_ids=[_RG]), rows,
            xref=lambda rg: {"discogs_release_id": 77})
        self.assertEqual(hit[1], _RG)

    def test_two_rows_that_both_lack_an_id_do_not_match_each_other(self):
        """`is not None` matters: without it the first candidate carrying a
        null binds to a null link and every album lands on it."""
        rows = [{"id": 1, "title": "X", "deezer_album_id": None}]
        self.assertIsNone(collectionscan.match_album_via_xref(
            _obs("X", mb_release_group_ids=[_RG]), rows,
            xref=lambda rg: {"deezer_album_id": None}))

    def test_a_numeric_release_group_value_is_never_looked_up(self):
        """beets writes the Discogs MASTER id -- or the literal "0" -- into its
        MusicBrainz-named field, so a numeric value cannot be an MB id and the
        endpoint could only answer 400. Skip it rather than pay the round trip.
        """
        calls = []
        collectionscan.match_album_via_xref(
            _obs("X", mb_release_group_ids=["12345", "0"]),
            [{"id": 1, "title": "X"}],
            xref=lambda rg: calls.append(rg))
        self.assertEqual(calls, [])

    def test_no_release_group_tag_means_no_lookup(self):
        calls = []
        self.assertIsNone(collectionscan.match_album_via_xref(
            _obs("X"), [{"id": 1, "title": "X"}],
            xref=lambda rg: calls.append(rg)))
        self.assertEqual(calls, [])

    def test_an_empty_candidate_list_means_no_lookup(self):
        calls = []
        self.assertIsNone(collectionscan.match_album_via_xref(
            _obs("X", mb_release_group_ids=[_RG]), [],
            xref=lambda rg: calls.append(rg)))
        self.assertEqual(calls, [])


class GlobalIdTierTest(unittest.TestCase):
    """Tier 4: finding a release anywhere in the library, by id.

    Every tier above searches ONE artist's discography. A release credited to
    several artists is filed under whichever the sync saw it as -- routinely
    not the one the folder is named for -- so a collaboration reads back as
    "not in discography" while an exact id sits in the files' tags.
    """

    def test_a_musicbrainz_id_binds_on_the_id_alone(self):
        """Globally unique, so it needs no title corroboration -- which is the
        whole point: the title is exactly what did not match."""
        rows = collectionscan.match_album_via_global_id(
            _obs("Folder Title", mb_release_group_ids=[_RG]),
            lookup=lambda col, val: [{"id": 1, "title": "Quite Different"}])
        self.assertEqual([r["id"] for r in rows], [1])

    def test_a_numeric_id_must_corroborate_on_title(self):
        """The Discogs and Deezer id spaces overlap heavily, so a numeric hit
        alone is not identity. Refusing is the right tie-break: a missed match
        is visible and self-correcting, a wrong `owned` is silent both ways."""
        rows = collectionscan.match_album_via_global_id(
            _obs("Kid A", tag_album_ids=["4242"]),
            lookup=lambda col, val: [{"id": 1, "title": "Something Unrelated"}])
        self.assertEqual(rows, [])

    def test_a_numeric_id_that_DOES_corroborate_binds(self):
        rows = collectionscan.match_album_via_global_id(
            _obs("Kid A", tag_album_ids=["4242"]),
            lookup=lambda col, val: [{"id": 1, "title": "Kid A"}])
        self.assertEqual([r["id"] for r in rows], [1])

    def test_every_row_carrying_the_id_comes_back(self):
        """The same release is often duplicated across contributor rows;
        owning only one leaves the other unowned and re-wantable."""
        rows = collectionscan.match_album_via_global_id(
            _obs("X", mb_release_group_ids=[_RG]),
            lookup=lambda col, val: [{"id": 1, "title": "X"},
                                     {"id": 2, "title": "X"}])
        self.assertEqual(sorted(r["id"] for r in rows), [1, 2])

    def test_a_row_seen_on_two_probes_is_judged_on_the_STRONGEST_evidence(self):
        """A numeric tag is probed against both integer columns, so one row can
        surface twice. It must be judged on the best evidence any probe
        offered, not rejected on the weakest -- and counted once either way."""
        obs = _obs("Quite Different",
                   mb_release_group_ids=[_RG], tag_album_ids=["4242"])
        rows = collectionscan.match_album_via_global_id(
            obs, lookup=lambda col, val: [{"id": 1, "title": "Quite Different"}])
        self.assertEqual([r["id"] for r in rows], [1])

    def test_the_literal_zero_is_never_probed(self):
        """beets writes "0" when a Discogs release has no master."""
        probes = collectionscan.global_id_probes(
            _obs("X", mb_release_group_ids=["0"], tag_album_ids=["0"]))
        self.assertEqual(probes, [])

    def test_a_numeric_tag_is_probed_against_every_integer_column(self):
        """The lookup IS the namespace disambiguation: whichever column
        answers tells us what the id was. discogs_release_id is among them
        since m025 stores standalone releases under it."""
        columns = {c for c, _v, _t in collectionscan.global_id_probes(
            _obs("X", tag_album_ids=["4242"]))}
        self.assertEqual(columns, {"deezer_album_id", "discogs_master_id",
                                   "discogs_release_id"})

    def test_a_musicbrainz_probe_is_marked_trusted_and_numeric_ones_are_not(self):
        probes = collectionscan.global_id_probes(
            _obs("X", mb_release_group_ids=[_RG], tag_album_ids=["4242"]))
        trust = {c: t for c, _v, t in probes}
        self.assertTrue(trust["mb_release_group_id"])
        self.assertFalse(trust["deezer_album_id"])


class AlbumTagIdResolverTest(unittest.TestCase):
    """Tier 1b: one beets-unified album id -> the key seekr stores.

    Its namespace rule is deliberately the OPPOSITE way round from the artist
    resolver's. An id that resolves in exactly one namespace is taken WITHOUT
    a title check, because binding a release stored under a different title
    from its folder is the entire reason an id tier beats the title tier. The
    title is only a tie-break for an integer valid in both spaces.
    """

    class _Lookups:
        def __init__(self, releases=None, albums=None, discogs=None,
                     fail=()):
            self.releases = releases or {}
            self.albums = albums or {}
            self.discogs = discogs or {}
            self.fail = set(fail)

        def _maybe_fail(self, which):
            if which in self.fail:
                raise collectionscan.LookupFailed("down")

        def mb_release(self, release_id):
            self._maybe_fail("mb")
            return self.releases.get(release_id)

        def deezer_album(self, album_id):
            self._maybe_fail("deezer")
            return self.albums.get(album_id)

        def discogs_release(self, release_id):
            self._maybe_fail("discogs")
            return self.discogs.get(release_id)

    def test_a_musicbrainz_release_resolves_to_its_release_group(self):
        lookups = self._Lookups(releases={_RG_RELEASE: {
            "id": _RG_RELEASE, "title": "No Answer", "release_group_id": _RG}})
        self.assertEqual(
            collectionscan.resolve_album_tag_id(
                lookups, _RG_RELEASE, "The Electric Light Orchestra"),
            {"mb_release_group_id": _RG})

    def test_one_namespace_answering_needs_no_title_agreement(self):
        """A Discogs master's title routinely differs from the folder's
        release title, and refusing on that would defeat the tier."""
        lookups = self._Lookups(
            discogs={77: {"id": 77, "title": "Completely Different",
                          "master_id": 4242}})
        self.assertEqual(
            collectionscan.resolve_album_tag_id(lookups, "77", "Kid A"),
            {"discogs_master_id": 4242})

    def test_a_standalone_discogs_release_resolves_to_its_release_id(self):
        """A release with no master used to resolve to nothing ("seekr stores
        masters"), but since m025 seekr stores discogs_release_id exactly for
        these -- so the id binds on the RELEASE column, never the master one.
        Still counted: it is a real population."""
        stats = {}
        lookups = self._Lookups(
            discogs={77: {"id": 77, "title": "X", "master_id": None}})
        self.assertEqual(collectionscan.resolve_album_tag_id(
            lookups, "77", "X", stats=stats), {"discogs_release_id": 77})
        self.assertEqual(stats.get("album_tag_resolve_discogs_standalone"), 1)

    def test_a_standalone_release_binds_its_row_by_id_despite_the_title(self):
        # The point of an id tier: the row's title differs from the folder's.
        lookups = self._Lookups(
            discogs={77: {"id": 77, "title": "X", "master_id": None}})
        rows = [{"id": 1, "title": "Something Else", "discogs_release_id": 5},
                {"id": 2, "title": "Unrelated Name", "discogs_release_id": 77}]
        got = collectionscan.match_album(
            _obs("Folder Title", tag_album_ids=["77"]), rows,
            resolve_album_id=lambda tag, title: collectionscan.resolve_album_tag_id(
                lookups, tag, title))
        self.assertEqual((got[0]["id"], got[1]), (2, "tag_id"))

    def test_an_integer_valid_in_both_spaces_is_broken_by_the_title(self):
        lookups = self._Lookups(
            albums={77: {"id": 77, "title": "Something Else"}},
            discogs={77: {"id": 77, "title": "Kid A", "master_id": 4242}})
        self.assertEqual(
            collectionscan.resolve_album_tag_id(lookups, "77", "Kid A"),
            {"discogs_master_id": 4242})

    def test_both_spaces_and_neither_title_matches_declines(self):
        stats = {}
        lookups = self._Lookups(
            albums={77: {"id": 77, "title": "Nothing Like It"}},
            discogs={77: {"id": 77, "title": "Nor This", "master_id": 4242}})
        self.assertIsNone(collectionscan.resolve_album_tag_id(
            lookups, "77", "Kid A", stats=stats))
        self.assertEqual(stats.get("album_tag_resolve_title_mismatch"), 1)

    def test_an_outage_is_counted_as_a_failure_not_as_a_mismatch(self):
        """The line the whole SourceLookups contract exists to draw: a folder
        that missed because MusicBrainz was down must not be reported as a
        folder whose tags are wrong."""
        stats = {}
        self.assertIsNone(collectionscan.resolve_album_tag_id(
            self._Lookups(fail=("mb",)), _RG_RELEASE, "X", stats=stats))
        self.assertEqual(stats.get("album_tag_resolve_api_failures"), 1)

    def test_an_unrecognised_id_format_is_counted(self):
        stats = {}
        self.assertIsNone(collectionscan.resolve_album_tag_id(
            self._Lookups(), "not-an-id", "X", stats=stats))
        self.assertEqual(stats.get("album_tag_resolve_unknown_format"), 1)


class MemoTest(unittest.TestCase):
    """One memo per run, negatives cached, failures not."""

    def test_a_repeated_lookup_is_asked_once(self):
        calls = []
        memo = collectionscan._Memo(lambda k: calls.append(k) or {"x": 1},
                                    empty=None)
        memo("a"); memo("a"); memo("a")
        self.assertEqual(calls, ["a"])

    def test_a_NEGATIVE_result_is_cached(self):
        """The common case. Without this, a release group with no external
        links is re-asked once per album folder carrying it -- and those
        lookups are the expensive part of the tier."""
        calls = []
        memo = collectionscan._Memo(lambda k: calls.append(k) or None,
                                    empty=None)
        memo("a"); memo("a")
        self.assertEqual(calls, ["a"])

    def test_a_FAILURE_is_not_cached(self):
        """A 502 is about the request, not the id. Caching it would turn one
        bad minute into a whole scan's worth of missed bindings."""
        calls = []

        def flaky(key):
            calls.append(key)
            if len(calls) == 1:
                raise collectionscan.LookupFailed("transient")
            return {"x": 1}

        memo = collectionscan._Memo(flaky, empty=None)
        self.assertIsNone(memo("a"))
        self.assertEqual(memo("a"), {"x": 1})
        self.assertEqual(len(calls), 2)


class DiagnoseTest(unittest.TestCase):
    """--diagnose attributes each no-match to a CAUSE, not just a name.

    "312 albums matched nothing" is noise. "312 digit-mismatch" is a fix. The
    classifier is what makes the flag worth the run, and it is the half that
    would have been lost with the CLI -- it lived nowhere else.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.db = Database(str(Path(self._tmp.name) / "t.db"))
        self.db.init()

    def _artist(self, name, sid="1"):
        aid, _ = self.db.add_artist(
            source="discogs", source_artist_id=sid, name=name)
        return aid

    def _album(self, aid, title, year=None):
        self.db.upsert_albums(aid, [{
            "title": title, "year": year, "thumb": None,
            "release_type": "Album", "source": "discogs",
            "source_priority": 0, "discogs_master_id": None,
            "mb_release_group_id": None, "deezer_album_id": None}])

    def _run(self, tree, **kw):
        kw.setdefault("add_artists", False)
        kw.setdefault("diagnose", True)
        return collectionscan.run_scan(
            None, self.db, _FakeStorage(tree), **kw)

    def test_an_empty_discography_is_named_as_such(self):
        self._artist("Radiohead")
        summary = self._run({"Radiohead": [("Kid A", {"year": 2000})]})
        self.assertEqual(
            summary["stats"].get("no_match__empty-discography"), 1)

    def test_a_digit_mismatch_is_named_as_such(self):
        """The guard that stops "Volume 7" matching "Volume 8" is doing its
        job; the operator needs to see that it fired rather than guess. Two
        titles at ratio 0.95 that deliberately did not match is exactly the
        case a bare "no match" tells you nothing about."""
        aid = self._artist("Various Bootlegs")
        self._album(aid, "Live Sessions Volume 8")
        summary = self._run(
            {"Various Bootlegs": [("Live Sessions Volume 7", {})]})
        self.assertEqual(summary["stats"].get("no_match__digit-mismatch"), 1)

    def test_an_unmatchable_title_is_named_as_such(self):
        aid = self._artist("Radiohead")
        self._album(aid, "Kid A", 2000)
        summary = self._run({"Radiohead": [("!!!", {})]})
        self.assertEqual(
            summary["stats"].get("no_match__unmatchable-title"), 1)

    def test_the_report_carries_the_cause_and_the_closest_candidate(self):
        aid = self._artist("Radiohead")
        self._album(aid, "Retrospective 1995", 2001)
        summary = self._run(
            {"Radiohead": [("Retrospective 1994", {"year": 2001})]})
        self.assertEqual(len(summary["unmatched"]), 1)
        artist, title, year, reason, closest, ratio = summary["unmatched"][0]
        self.assertEqual(artist, "Radiohead")
        self.assertEqual(title, "Retrospective 1994")
        self.assertEqual(reason, "digit-mismatch")
        self.assertEqual(closest, "Retrospective 1995")
        self.assertGreater(ratio, 0.9)

    def test_candidates_are_POOLED_across_every_bound_artist(self):
        """A near-miss under one collaborator must not be reported as an empty
        discography just because the first artist held nothing."""
        aid = self._artist("Split Folder", sid="1")
        self._album(aid, "Retrospective 1995", 2001)
        summary = self._run(
            {"Split Folder": [("Retrospective 1994", {"year": 2001})]})
        _a, _t, _y, reason, closest, _r = summary["unmatched"][0]
        self.assertNotEqual(reason, "empty-discography")
        self.assertEqual(closest, "Retrospective 1995")

    def test_without_diagnose_no_causes_are_computed(self):
        """The classifier re-walks every candidate by character similarity, so
        it is opt-in."""
        aid = self._artist("Radiohead")
        self._album(aid, "Kid A", 2000)
        summary = self._run({"Radiohead": [("Nope", {})]}, diagnose=False)
        self.assertEqual(summary["unmatched"], [])
        self.assertFalse([k for k in summary["stats"]
                          if k.startswith("no_match__")])

class FallbackReportTest(unittest.TestCase):
    """WHY a folder fell back from its tags, not just that it did.

    The CLI exposed this as `import-collection --fallback-report <path>`, a TSV
    of every album that did not bind to an artist id with the reason. Without
    it a folder that failed to bind reports only as "unresolved", which says
    what happened and not why -- and the five reasons are actionable in
    different directions: va_uuid is correct behaviour, api_failure is
    transient, mb_404 is a dead id, name_mismatch is a collision guard doing
    its job, and unknown_format is a tagging problem.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.db = Database(str(Path(self._tmp.name) / "t.db"))
        self.db.init()

    class _Lookups:
        """Every lookup misses, so every tag id produces a reason.

        The WHOLE protocol, including the three album-level reads this suite
        never exercises: run_scan builds the tag_id tier from whatever it is
        handed, so a fake missing a method fails with an AttributeError the
        moment a fixture grows an album tag rather than reporting a miss.
        """

        def mb_artist(self, mb_id):
            return None

        def deezer_artist(self, deezer_id):
            return None

        def discogs_artist(self, discogs_id):
            return None

        def search_discogs(self, name):
            return None

        def mb_release_group_xref(self, rg_id):
            return None

        def mb_release(self, release_id):
            return None

        def discogs_release(self, release_id):
            return None

        def deezer_album(self, album_id):
            return None

    def _run(self, tree, **kw):
        kw.setdefault("add_artists", False)
        kw.setdefault("diagnose", True)
        kw.setdefault("lookups", self._Lookups())
        return collectionscan.run_scan(
            None, self.db, _FakeStorage(tree), **kw)

    def test_a_dead_musicbrainz_id_is_reported_with_its_reason(self):
        summary = self._run({"Nobody": [
            ("Album", {"artist_ids": [_MBID_404]})]})
        self.assertEqual(summary["fallback_total"], 1)
        name, reasons = summary["fallback"][0]
        self.assertEqual(name, "Nobody")
        self.assertIn(f"{_MBID_404}:mb_404", reasons)

    def test_an_unrecognised_id_format_is_reported(self):
        summary = self._run({"Nobody": [
            ("Album", {"artist_ids": ["not-an-id"]})]})
        _n, reasons = summary["fallback"][0]
        self.assertIn("not-an-id:unknown_format", reasons)

    def test_the_various_artists_uuid_is_reported_as_such(self):
        """Correct behaviour, not a failure -- but the operator should be able
        to tell it apart from a dead id at a glance."""
        summary = self._run({"Nobody": [
            ("Album", {"artist_ids": [_VA_MBID]})]})
        _n, reasons = summary["fallback"][0]
        self.assertIn(f"{_VA_MBID}:va_uuid", reasons)

    def test_a_folder_whose_tags_all_resolved_reports_nothing(self):
        summary = self._run({"Nobody": [("Album", {})]})
        self.assertEqual(summary["fallback_total"], 0)

    def test_reasons_are_only_collected_under_diagnose(self):
        """Same discipline as the no-match classifier: opt-in, so an ordinary
        run pays nothing for a report nobody asked for."""
        summary = self._run(
            {"Nobody": [("Album", {"artist_ids": ["not-an-id"]})]},
            diagnose=False)
        self.assertEqual(summary["fallback_total"], 0)

class ReferenceSetLeadTest(unittest.TestCase):
    """A folder's evidence belongs to whoever LEADS each release.

    This was missing from the first server-side port and nothing caught it:
    _add_resolved handed the whole folder's reference set to every artist the
    folder resolved to, which identifies the guests as the lead. The CLI
    recorded the measured cost -- 11 of 553 applied corrections wrote another
    artist's id, and non-lead reference sets accounted for 69.4% of all
    defended overturns. It surfaced only because an unrelated tool imported the
    rule by name.
    """

    def _resolved(self, **kw):
        kw.setdefault("source", "musicbrainz")
        kw.setdefault("source_artist_id", "lead-id")
        kw.setdefault("name", "Lead")
        return collectionscan.ResolvedArtist(**kw)

    def _set(self, *releases):
        return {"version": 1, "origin": "files", "releases": list(releases)}

    def test_a_release_this_row_leads_is_kept(self):
        rs = self._set({"title": "A", "credited_artist_ids": ["lead-id", "x"]})
        kept = collectionscan._reference_set_for_lead(rs, self._resolved())
        self.assertEqual(len(kept["releases"]), 1)

    def test_a_release_this_row_only_GUESTS_on_is_dropped(self):
        """The rule is POSITION, not participation: the credit names this row,
        but not first, so the release is evidence about someone else."""
        rs = self._set({"title": "A", "credited_artist_ids": ["x", "lead-id"]})
        self.assertIsNone(
            collectionscan._reference_set_for_lead(rs, self._resolved()))

    def test_a_single_name_credit_is_kept_untouched(self):
        """No credited_artist_ids means no lead question to answer."""
        rs = self._set({"title": "A", "artist_id": "lead-id"})
        kept = collectionscan._reference_set_for_lead(rs, self._resolved())
        self.assertEqual(kept, rs)

    def test_the_row_is_matched_on_ANY_id_it_carries(self):
        """A tag MBID can resolve to a Discogs-anchored row, and then the
        credit's id lives in mb_id while the anchor lives elsewhere."""
        rs = self._set({"title": "A", "credited_artist_ids": ["the-mbid", "x"]})
        resolved = self._resolved(source="discogs", source_artist_id="42",
                                  discogs_id=42, mb_id="the-mbid")
        kept = collectionscan._reference_set_for_lead(rs, resolved)
        self.assertEqual(len(kept["releases"]), 1)

    def test_nothing_surviving_returns_None_rather_than_an_empty_set(self):
        """The correct outcome, not a failure: the files say nothing about
        this row's identity, so the gate should refuse rather than prove
        somebody else."""
        rs = self._set({"title": "A", "credited_artist_ids": ["x", "y"]})
        self.assertIsNone(
            collectionscan._reference_set_for_lead(rs, self._resolved()))

    def test_it_NEVER_mutates_its_argument(self):
        """One set is built per folder and handed to every artist in it, so
        filtering in place would let the first artist's verdict decide
        everyone else's."""
        rs = self._set({"title": "A", "credited_artist_ids": ["lead-id", "x"]},
                       {"title": "B", "credited_artist_ids": ["x", "lead-id"]})
        before = len(rs["releases"])
        collectionscan._reference_set_for_lead(rs, self._resolved())
        self.assertEqual(len(rs["releases"]), before)

    def test_two_artists_of_one_folder_get_different_sets(self):
        """The whole point, end to end."""
        rs = self._set({"title": "A", "credited_artist_ids": ["a-id", "b-id"]},
                       {"title": "B", "credited_artist_ids": ["b-id", "a-id"]})
        a = collectionscan._reference_set_for_lead(
            rs, self._resolved(source_artist_id="a-id"))
        b = collectionscan._reference_set_for_lead(
            rs, self._resolved(source_artist_id="b-id"))
        self.assertEqual([r["title"] for r in a["releases"]], ["A"])
        self.assertEqual([r["title"] for r in b["releases"]], ["B"])


class ReferenceSetBuildTest(unittest.TestCase):
    """What the folder's tags say, in the shape the identity gate reads."""

    def _inv(self, *albums):
        return collectioninv.ArtistInventory(
            version=1, reldir="A", name="A", albums=list(albums))

    def test_the_whole_credit_rides_along_when_there_is_more_than_one(self):
        """`artist_id` keeps its meaning -- identity -- while
        credited_artist_ids records that the release names others too. Without
        it the lead rule above has nothing to work with."""
        inv = self._inv(_obs("A", artist_ids=["one", "two"]))
        rs = collectionscan._reference_set_from_inventory(inv)
        self.assertEqual(rs["releases"][0]["credited_artist_ids"],
                         ["one", "two"])
        self.assertEqual(rs["releases"][0]["artist_id"], "one")

    def test_a_single_artist_credit_sends_no_credit_list(self):
        inv = self._inv(_obs("A", artist_ids=["only"]))
        rs = collectionscan._reference_set_from_inventory(inv)
        self.assertNotIn("credited_artist_ids", rs["releases"][0])

    def test_a_musicbrainz_id_sets_the_source_and_a_numeric_one_does_not(self):
        """A numeric id is Deezer OR Discogs and the tag does not say which.
        Unset makes the gate skip the namespaced routes; a wrong guess makes it
        look up nonsense in the wrong namespace."""
        mb = self._inv(_obs("A", artist_ids=[_MBID_404]))
        self.assertEqual(
            collectionscan._reference_set_from_inventory(mb)["releases"][0]["source"],
            "musicbrainz")
        numeric = self._inv(_obs("A", artist_ids=["4242"]))
        self.assertNotIn(
            "source",
            collectionscan._reference_set_from_inventory(numeric)["releases"][0])

    def test_a_compilation_is_excluded(self):
        """A various-artists release resolves to an arbitrary contributor, so
        including one argues for the wrong artist."""
        inv = self._inv(_obs("A", artist_ids=["x"], is_compilation=True))
        self.assertIsNone(collectionscan._reference_set_from_inventory(inv))

    def test_a_release_carrying_only_a_title_is_not_evidence(self):
        """A title is what the name search already gives us."""
        inv = self._inv(_obs("Just A Title"))
        self.assertIsNone(collectionscan._reference_set_from_inventory(inv))

    def test_the_track_signal_rides_along_as_evidence(self):
        inv = self._inv(_obs("A", track_titles=["t1"], track_durations=[100]))
        rs = collectionscan._reference_set_from_inventory(inv)
        self.assertEqual(rs["releases"][0]["track_titles"], ["t1"])


_TAGS = [("01.flac", "Everything", "Radiohead", 1, 1, 251),
         ("02.flac", "Kid A", "Radiohead", 1, 2, 274)]


class TrackIndexTest(RunScanTest):
    """Every scan maintains the track index. There is no flag to forget.

    It used to be `--index-tracks`, off by default, and forgetting it on a
    scan that imported new albums left them unindexed for good: the scan
    cached their signatures, so the next indexing run skipped them. It is
    affordable on every run because an incremental scan hands the agent its
    signature cache and only CHANGED albums are tag-read.
    """

    def _tree(self, **extra):
        album = {"year": 2000, "files": [("01.flac", 1, 1.0),
                                         ("02.flac", 1, 1.0)]}
        album.update(extra)
        return {"Radiohead": [("Kid A", album)]}

    def _setup_album(self):
        aid = self._artist("Radiohead")
        return self._album(aid, "Kid A", 2000)

    def test_there_is_no_option_to_turn_it_off(self):
        import inspect
        self.assertNotIn("index_tracks",
                         inspect.signature(collectionscan.run_scan).parameters)

    def test_it_asks_for_the_tags_but_still_not_the_signal(self):
        """The two flags gate two SEPARATE full parses of every audio file.

        Asking for the signal here would be a second parse whose result
        nothing on this pass reads. The signal's only consumer is
        identity-proof stage 3, reached through _with_track_signal.
        """
        self._setup_album()
        store = _FakeStorage(self._tree(track_tags=_TAGS))
        self._run(store)
        self.assertTrue(store.tag_calls)
        self.assertEqual({tag for _r, tag in store.tag_calls}, {True})
        self.assertEqual({sig for _r, sig in store.signal_calls}, {False})

    def test_it_writes_the_index_for_matched_albums(self):
        alb = self._setup_album()
        self._run(_FakeStorage(self._tree(track_tags=_TAGS)))
        tags = self.db.get_album_track_tags(alb)
        self.assertEqual(set(tags), {"01.flac", "02.flac"})
        self.assertEqual(tags["02.flac"]["duration_s"], 274)

    def test_it_bumps_the_indexed_counter(self):
        self._setup_album()
        report = self._run(_FakeStorage(self._tree(track_tags=_TAGS)))
        self.assertEqual(report["stats"].get("tracks_indexed"), 2)

    def test_an_album_whose_tags_were_not_read_is_not_written_as_empty(self):
        # An empty track_tags means "not read", never "no tags".
        alb = self._setup_album()
        self._run(_FakeStorage(self._tree(track_tags=_TAGS)))
        self._run(_FakeStorage(self._tree(track_tags=[])))
        self.assertEqual(len(self.db.get_album_track_tags(alb)), 2)

    def test_a_dry_run_writes_no_index(self):
        alb = self._setup_album()
        self._run(_FakeStorage(self._tree(track_tags=_TAGS)), dry_run=True)
        self.assertEqual(self.db.get_album_track_tags(alb), {})

    # --- the incremental cache reaches the parse --------------------------

    def test_incremental_hands_each_folder_its_cached_signatures(self):
        """The whole speed-up. The signature filter runs AFTER the
        inventory read, so without this every unchanged album was tag-read
        and the result thrown away -- an incremental indexing scan cost as
        much as a full one."""
        aid = self._artist("Radiohead")
        self._album(aid, "Kid A", 2000)
        other = self._artist("Portishead", source_id="2")
        self._album(other, "Dummy", 1994)
        tree = self._tree(track_tags=_TAGS)
        tree["Portishead"] = [("Dummy", {"year": 1994,
                                         "files": [("01.flac", 1, 1.0)]})]
        self._run(_FakeStorage(tree))                 # fills the cache
        store = _FakeStorage(tree)
        self._run(store, incremental=True)
        known = dict(store.known_calls)
        # Each folder gets ITS albums only, not the whole collection's.
        self.assertEqual(known["Radiohead"], {"Radiohead/Kid A": (1, 10, 100)})
        self.assertEqual(known["Portishead"],
                         {"Portishead/Dummy": (1, 10, 100)})

    def test_a_full_scan_sends_no_cache_and_so_reindexes_everything(self):
        # The operator's "rebuild the index" lever: omit --incremental.
        self._setup_album()
        self._run(_FakeStorage(self._tree(track_tags=_TAGS)))
        store = _FakeStorage(self._tree(track_tags=_TAGS))
        self._run(store)
        self.assertEqual({k for _r, k in store.known_calls}, {None})

    def test_incremental_reindexes_a_changed_album(self):
        alb = self._setup_album()
        self._run(_FakeStorage(self._tree(track_tags=_TAGS)))
        retagged = [("01.flac", "Everything In Its Right Place", "Radiohead",
                     1, 1, 251)]
        self._run(_FakeStorage(self._tree(track_tags=retagged,
                                          signature=(1, 11, 200))),
                  incremental=True)
        tags = self.db.get_album_track_tags(alb)
        self.assertEqual(set(tags), {"01.flac"})
        self.assertEqual(tags["01.flac"]["title"],
                         "Everything In Its Right Place")

    def test_incremental_keeps_an_unchanged_albums_index(self):
        alb = self._setup_album()
        self._run(_FakeStorage(self._tree(track_tags=_TAGS)))
        self._run(_FakeStorage(self._tree(track_tags=_TAGS)),
                  incremental=True)
        self.assertEqual(len(self.db.get_album_track_tags(alb)), 2)

    def test_a_new_album_is_indexed_by_an_incremental_scan(self):
        """What the retired flag got wrong when forgotten: a scan that
        imported an album cached it, unindexed, for good."""
        aid = self._artist("Radiohead")
        self._album(aid, "Kid A", 2000)
        amnesiac = self._album(aid, "Amnesiac", 2001)
        self._run(_FakeStorage(self._tree(track_tags=_TAGS)))
        tree = self._tree(track_tags=_TAGS)
        tree["Radiohead"].append(("Amnesiac", {
            "year": 2001, "files": [("01.flac", 1, 1.0)],
            "signature": (1, 5, 300),
            "track_tags": [("01.flac", "Packt", "Radiohead", 1, 1, 240)]}))
        self._run(_FakeStorage(tree), incremental=True)
        self.assertEqual(set(self.db.get_album_track_tags(amnesiac)),
                         {"01.flac"})

    # --- the artist-add re-read ------------------------------------------
    #
    # Driven directly, for the reason the retry tests above give: this path
    # is reached only from the ADD flow, which needs a source registry and a
    # resolved artist, and building all that to observe one flag would test
    # the add flow rather than the flag.

    def test_the_add_reread_carries_the_tags(self):
        """The re-read REPLACES the main pass's inventory, so without this a
        newly-added artist's albums would be the only unindexed ones."""
        backend = _FakeStorage(self._tree(track_tags=_TAGS))
        ctx = _minimal_ctx(storage_backend=backend)
        lean = backend.inventory("Radiohead", with_track_signal=False)
        backend.signal_calls.clear()
        backend.tag_calls.clear()

        fresh = collectionscan._with_track_signal(
            ctx, collectionscan._ScanReport(), "Radiohead", lean)

        self.assertEqual({sig for _r, sig in backend.signal_calls}, {True})
        self.assertEqual({tag for _r, tag in backend.tag_calls}, {True})
        self.assertEqual(fresh.albums[0].track_tags, _TAGS)

    def test_the_add_reread_sends_the_folders_cached_signatures_too(self):
        backend = _FakeStorage(self._tree(track_tags=_TAGS))
        known = {"Radiohead/Kid A": (1, 10, 100)}
        ctx = _minimal_ctx(storage_backend=backend, incremental=True,
                           cached_by_dir={"Radiohead": known})
        lean = backend.inventory("Radiohead", with_track_signal=False)
        backend.known_calls.clear()

        collectionscan._with_track_signal(
            ctx, collectionscan._ScanReport(), "Radiohead", lean)

        self.assertEqual(backend.known_calls, [("Radiohead", known)])

    def test_the_add_reread_keeps_only_the_changed_albums_not_the_stubs(self):
        """The re-read sends the cache, so its unchanged albums come back as
        stubs. It narrows to the albums the caller held -- the changed ones
        -- so a stub can never reach the add as evidence."""
        backend = _FakeStorage({"Radiohead": [
            ("Kid A", {"unchanged": True}),
            ("Amnesiac", {"signature": (3, 30, 300), "track_tags": _TAGS})]})
        ctx = _minimal_ctx(storage_backend=backend, incremental=True,
                           cached_by_dir={"Radiohead": {
                               "Radiohead/Kid A": (1, 10, 100)}})
        lean = collectioninv.ArtistInventory(
            version=collectioninv.INVENTORY_VERSION, reldir="Radiohead",
            name="Radiohead", albums=[collectioninv.AlbumObservation(
                title="Amnesiac", year=None, reldir="Radiohead/Amnesiac",
                signature=(3, 30, 300))])

        fresh = collectionscan._with_track_signal(
            ctx, collectionscan._ScanReport(), "Radiohead", lean)

        self.assertEqual([a.title for a in fresh.albums], ["Amnesiac"])
        self.assertFalse(fresh.albums[0].unchanged)

    def test_a_wanted_album_stubbed_by_the_reread_keeps_its_lean_read(self):
        """An album that changed back to its cached signature between the
        main read and the re-read comes back as a stub. A stub carries no
        evidence, so the add must keep the lean observation it already had
        rather than reason from nothing."""
        backend = _FakeStorage({"Radiohead": [
            ("Amnesiac", {"unchanged": True, "signature": (1, 10, 100)})]})
        ctx = _minimal_ctx(storage_backend=backend, incremental=True,
                           cached_by_dir={"Radiohead": {
                               "Radiohead/Amnesiac": (1, 10, 100)}})
        lean_album = collectioninv.AlbumObservation(
            title="Amnesiac", year=2001, reldir="Radiohead/Amnesiac",
            signature=(3, 30, 300), artist_ids=["aid"])
        lean = collectioninv.ArtistInventory(
            version=collectioninv.INVENTORY_VERSION, reldir="Radiohead",
            name="Radiohead", albums=[lean_album])
        report = collectionscan._ScanReport()

        fresh = collectionscan._with_track_signal(
            ctx, report, "Radiohead", lean)

        self.assertEqual(fresh.albums, [lean_album])
        self.assertEqual(report.stats.get("track_signal_reread_stubbed"), 1)


class HoldAsLocalTrackIndexTest(unittest.TestCase):
    """hold_as_local is the second place a scan writes a manifest, and it had
    no test coverage at all before the index landed on it.

    It is the path a BLOCKED bucket folder takes: the albums still exist on
    disk and still need somewhere to live, so they are held under a local
    placeholder artist. If the index were written only on the matched-album
    path, every album under a bucket folder would be permanently unindexed
    while appearing perfectly playable.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.db = Database(str(Path(self._tmp.name) / "t.db"))
        self.db.init()
        self.addCleanup(self.db.close)

    def _inv(self, **extra):
        album = dict(
            title="Kid A", year=2000, reldir="Various/Kid A",
            signature=(1, 10, 100),
            files=[("01.flac", 1, 1.0), ("02.flac", 1, 1.0)],
        )
        album.update(extra)
        return collectioninv.ArtistInventory(
            version=collectioninv.INVENTORY_VERSION,
            reldir="Various", name="Various",
            albums=[collectioninv.AlbumObservation(**album)],
        )

    def _album_id(self, artist_id):
        return self.db.get_albums_for_artist(artist_id)[0]["id"]

    def test_it_writes_the_index_when_the_inventory_carries_tags(self):
        artist_id = collectionscan.hold_as_local(
            self.db, self._inv(track_tags=_TAGS))
        tags = self.db.get_album_track_tags(self._album_id(artist_id))
        self.assertEqual(set(tags), {"01.flac", "02.flac"})
        self.assertEqual(tags["01.flac"]["title"], "Everything")

    def test_it_writes_no_index_when_the_tags_were_not_read(self):
        artist_id = collectionscan.hold_as_local(self.db, self._inv())
        self.assertEqual(
            self.db.get_album_track_tags(self._album_id(artist_id)), {})

    def test_a_dry_run_writes_nothing_at_all(self):
        self.assertIsNone(collectionscan.hold_as_local(
            self.db, self._inv(track_tags=_TAGS), dry_run=True))
        with self.db._ro() as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM artists").fetchone()[0], 0)
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM album_track_tags").fetchone()[0], 0)

    def test_re_holding_the_folder_refreshes_the_index(self):
        artist_id = collectionscan.hold_as_local(
            self.db, self._inv(track_tags=_TAGS))
        collectionscan.hold_as_local(self.db, self._inv(
            track_tags=[("02.flac", "Kid A", "Radiohead", 1, 2, 274)]))
        self.assertEqual(
            set(self.db.get_album_track_tags(self._album_id(artist_id))),
            {"02.flac"})


if __name__ == "__main__":
    unittest.main()
