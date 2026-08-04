"""The gate: add_and_sync_artist attaches only what A5 proved.

Patches sync.prove_identity (A5's verdict is exercised in its own suites) and
captures what reaches db.add_artist, which is the only thing that matters
here -- an id that never reaches it can never contaminate a discography.

Verdicts are keyed by TARGET SOURCE rather than by call order. The plan's
draft used an iterator, which silently drifts as stages land: task 6 makes two
calls, task 6c adds a third ahead of them, and an off-by-one there returns a
Deezer verdict for a Discogs lookup while every assertion still passes.
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

import artistresolve
import identityproof
import sync
from sources import SourceUnavailable

MB = "056e4f3e-d505-4dad-8ec1-d04f521cbb56"


def _proved(source, artist_id, stage="stage1"):
    return identityproof.Verdict(
        status=identityproof.PROVED, source=source, artist_id=artist_id,
        stage=stage, key="isrc:A", evidence=["isrc:A", "isrc:B"])


def _provisional(source, artist_id):
    return identityproof.Verdict(
        status=identityproof.PROVISIONAL, source=source, artist_id=artist_id,
        stage="stage1", key="isrc:A", evidence=["isrc:A"])


def _refused():
    return identityproof.refuse("nothing corroborated")


def _by_target(**verdicts):
    """A prove_identity stand-in dispatching on the target source argument.

    prove_identity(sources, reference_set, target_source, ...) -- the target
    is positional arg 3.
    """
    calls = []

    def _fake(sources, reference_set, target_source, **kw):
        calls.append((target_source, kw.get("proved_mb_id")))
        return verdicts.get(target_source, _refused())

    _fake.calls = calls
    return _fake


_REF_SET = {"version": 1, "origin": "files", "releases": [{"isrc": "A"}]}


class _CapturingDb:
    """Records what add_artist was asked to persist."""

    def __init__(self):
        self.added = None
        self.adds = []
        self.removed = []
        self.quarantined = []

    def find_artist_by_any_cross_ref(self, **kw):
        return None

    def add_artist(self, **kw):
        self.added = kw
        self.adds.append(kw)
        return len(self.adds), True

    def remove_artist(self, artist_id):
        self.removed.append(artist_id)

    def artist_has_owned_albums(self, artist_id):
        return False

    def quarantine_provenance(self, source, source_artist_id):
        self.quarantined.append((source, source_artist_id))
        return 12


class _Report:
    def __init__(self, albums=0, errors=()):
        self.albums_synced, self.errors = albums, list(errors)
        self.tracks_fetched = 0


class _Sources:
    """Enough of a SourceRegistry for the paths under test. The gate-off
    branch reaches sources.deezer/.discogs directly; the gate-on branch goes
    through prove_identity, which is patched."""
    musicbrainz = deezer = discogs = None


def _gate(on=True):
    """Patch the gate setting. sync reads it through settings.resolve_typed,
    which needs the db handle -- there is no settings.get_bool."""
    return patch.object(sync.settings, "resolve_typed",
                        side_effect=lambda db, name: (
                            on if name == "SEEKR_PROVE_IDENTITY" else True))


class IdentityGateTest(unittest.TestCase):
    """R1 at the cross-reference door. With the gate on, an id is attached
    only when a reference set proves it."""

    def _add(self, fake_prove, *, gate=True, report=None, **kw):
        db = _CapturingDb()
        with patch.object(sync, "prove_identity", side_effect=fake_prove), \
             patch.object(sync, "sync_artist",
                          return_value=report or _Report(albums=3)), \
             _gate(gate):
            result = sync.add_and_sync_artist(
                _Sources(), db, source="musicbrainz", source_artist_id=MB,
                name="Videoclub", mb_id=MB, reference_set=_REF_SET, **kw)
        return db, result

    def test_an_unproved_cross_ref_is_not_attached(self):
        """The inversion: today _resolve_distinct accepts the top name hit
        unless an existing row provably contradicts it -- silence means yes.
        Here silence means no."""
        db, _ = self._add(_by_target())
        self.assertIsNone(db.added["deezer_id"])
        self.assertIsNone(db.added["discogs_id"])

    def test_a_proved_cross_ref_is_attached_with_origin_proved(self):
        db, _ = self._add(_by_target(deezer=_proved("deezer", "27")))
        self.assertEqual(db.added["deezer_id"], 27)
        self.assertEqual(db.added["origins"]["deezer_id"],
                         artistresolve.ORIGIN_PROVED)

    def test_a_provisional_id_IS_attached(self):
        """D4: provisional catalogues are QUARANTINED, not discarded. Not
        attaching the id means never fetching its catalogue, which is
        discarding it -- and P0.2 measured that only 77% of artists can
        satisfy the strict two-release form, so refusing here would silently
        stop fetching a source for roughly a quarter of the library. Section
        0.3 is explicit that safety which works by fetching less is not free.

        What marks it provisional is the origin, not the absence of the id."""
        db, _ = self._add(_by_target(deezer=_provisional("deezer", "27")))
        self.assertEqual(db.added["deezer_id"], 27)
        self.assertEqual(db.added["origins"]["deezer_id"],
                         artistresolve.ORIGIN_PROVISIONAL)

    def test_a_provisional_id_is_never_stamped_proved(self):
        """The origin column is the only place a later reader can tell a
        verified id from a hypothesis that happened to be worth fetching."""
        db, _ = self._add(_by_target(deezer=_provisional("deezer", "27"),
                                     discogs=_proved("discogs", "5")))
        self.assertNotEqual(db.added["origins"]["deezer_id"],
                            artistresolve.ORIGIN_PROVED)
        self.assertEqual(db.added["origins"]["discogs_id"],
                         artistresolve.ORIGIN_PROVED)

    def test_both_sources_are_asked_independently(self):
        fake = _by_target(deezer=_proved("deezer", "27"),
                          discogs=_proved("discogs", "5"))
        db, _ = self._add(fake)
        self.assertEqual(db.added["deezer_id"], 27)
        self.assertEqual(db.added["discogs_id"], 5)
        self.assertEqual([c[0] for c in fake.calls], ["deezer", "discogs"])

    def test_the_anchor_source_is_never_re_proved_as_a_cross_ref(self):
        """The row is anchored on MusicBrainz and holds the caller's MBID.
        Spending a proof on the id we were handed buys nothing."""
        fake = _by_target()
        self._add(fake)
        self.assertNotIn("musicbrainz", [c[0] for c in fake.calls])

    def test_the_gate_off_preserves_todays_behaviour(self):
        """SEEKR_PROVE_IDENTITY defaults off, so the change lands dark and
        B2's diff can be taken with it both ways."""
        db = _CapturingDb()
        with patch.object(sync, "prove_identity") as proved, \
             patch.object(sync, "sync_artist", return_value=_Report(3)), \
             _gate(False), \
             patch.object(sync, "_resolve_distinct", return_value=None):
            sync.add_and_sync_artist(
                _Sources(), db, source="musicbrainz", source_artist_id=MB,
                name="Videoclub", mb_id=MB)
        proved.assert_not_called()

    def test_the_gate_off_still_uses_the_name_resolvers(self):
        """"Dark" must mean today's path runs, not that nothing runs."""
        db = _CapturingDb()
        with patch.object(sync, "sync_artist", return_value=_Report(3)), \
             _gate(False), \
             patch.object(sync, "_resolve_distinct",
                          return_value=99) as resolve:
            sync.add_and_sync_artist(
                _Sources(), db, source="musicbrainz", source_artist_id=MB,
                name="Videoclub", mb_id=MB)
        self.assertTrue(resolve.called)
        self.assertEqual(db.added["deezer_id"], 99)
        self.assertEqual(db.added["origins"]["deezer_id"],
                         artistresolve.ORIGIN_NAME)

    def test_a_supplied_mbid_keeps_its_authority(self):
        """The 2026-08-01 ruling: demoting a caller's MBID switches the
        distinctness guard off and invites fusion. A5 governs what gets
        ATTACHED, not what a caller hands in."""
        db, _ = self._add(_by_target())
        self.assertEqual(db.added["mb_id"], MB)
        self.assertEqual(db.added["origins"]["mb_id"],
                         artistresolve.ORIGIN_SUPPLIED)

    def test_a_supplied_cross_ref_is_not_re_proved(self):
        """A5 governs attachment. An id the caller handed us is already
        attached, and re-proving it could only take it away."""
        fake = _by_target()
        db, _ = self._add(fake, deezer_id=27)
        self.assertEqual(db.added["deezer_id"], 27)
        self.assertNotIn("deezer", [c[0] for c in fake.calls])

    def test_a_proved_mbid_is_passed_to_the_sibling_lookups(self):
        """Stage 1b follows a PROVED MBID, and it is most of Deezer's reach.
        The caller's MBID is the proved one here."""
        fake = _by_target()
        self._add(fake)
        self.assertEqual(dict(fake.calls).get("deezer"), MB)

    def test_an_mbid_proved_here_is_what_reaches_the_siblings(self):
        """Anchored elsewhere with no MBID supplied: A5 proves one, and only
        a PROVED one may be followed to its siblings."""
        db = _CapturingDb()
        fake = _by_target(musicbrainz=_proved("musicbrainz", MB))
        with patch.object(sync, "prove_identity", side_effect=fake), \
             patch.object(sync, "sync_artist", return_value=_Report(3)), \
             _gate(True):
            sync.add_and_sync_artist(
                _Sources(), db, source="discogs", source_artist_id="12345",
                name="Videoclub", reference_set=_REF_SET)
        self.assertEqual(db.added["mb_id"], MB)
        self.assertEqual(db.added["origins"]["mb_id"],
                         artistresolve.ORIGIN_PROVED)
        self.assertEqual(dict(fake.calls).get("deezer"), MB)

    def test_a_provisional_mbid_is_NOT_followed_to_its_siblings(self):
        """Following an unproved MBID to its editor links would launder one
        hypothesis into three -- the exact fusion this design removes."""
        db = _CapturingDb()
        fake = _by_target(musicbrainz=_provisional("musicbrainz", MB))
        with patch.object(sync, "prove_identity", side_effect=fake), \
             patch.object(sync, "sync_artist", return_value=_Report(3)), \
             _gate(True):
            sync.add_and_sync_artist(
                _Sources(), db, source="discogs", source_artist_id="12345",
                name="Videoclub", reference_set=_REF_SET)
        self.assertEqual(db.added["mb_id"], MB)
        self.assertIsNone(dict(fake.calls).get("deezer"))

    def test_musicbrainz_is_proved_before_the_siblings(self):
        """Order is load-bearing, not stylistic: resolving MusicBrainz last
        would leave proved_mb_id None for the two sources that need it, and
        stage 1b would never fire for anyone."""
        db = _CapturingDb()
        fake = _by_target(musicbrainz=_proved("musicbrainz", MB))
        with patch.object(sync, "prove_identity", side_effect=fake), \
             patch.object(sync, "sync_artist", return_value=_Report(3)), \
             _gate(True):
            sync.add_and_sync_artist(
                _Sources(), db, source="discogs", source_artist_id="12345",
                name="Videoclub", reference_set=_REF_SET)
        self.assertEqual([c[0] for c in fake.calls],
                         ["musicbrainz", "deezer"])

    def test_a_refusal_lets_drop_if_empty_remove_the_row(self):
        """Nothing proved, no ids attached, sync legitimately returns zero
        albums -- section 5.10's drop rule with no new machinery."""
        db, result = self._add(_by_target(), report=_Report(albums=0),
                               drop_if_empty=True)
        self.assertEqual(result["status"], "empty")

    def test_an_outage_keeps_the_row(self):
        """A source failure reaches report.errors, so drop_if_empty does NOT
        fire. Swallowing a transport failure into 'unproved' converts a
        transient 503 into a deleted artist."""
        db, result = self._add(_by_target(),
                               report=_Report(albums=0, errors=["deezer: 503"]),
                               drop_if_empty=True)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(db.removed, [])

    def test_an_outage_during_proof_is_not_a_refusal(self):
        """prove_identity raises rather than returning REFUSED; the add path
        must not convert that into 'nothing proved'."""
        db = _CapturingDb()
        with patch.object(sync, "prove_identity",
                          side_effect=SourceUnavailable("deezer down")), \
             patch.object(sync, "sync_artist", return_value=_Report(3)), \
             _gate(True):
            with self.assertRaises(SourceUnavailable):
                sync.add_and_sync_artist(
                    _Sources(), db, source="musicbrainz", source_artist_id=MB,
                    name="Videoclub", mb_id=MB, reference_set=_REF_SET)

    def test_an_outage_during_proof_adds_no_row_at_all(self):
        """Half-proving an artist and adding it anyway would persist an
        identity nobody finished checking."""
        db = _CapturingDb()
        with patch.object(sync, "prove_identity",
                          side_effect=SourceUnavailable("deezer down")), \
             patch.object(sync, "sync_artist", return_value=_Report(3)), \
             _gate(True):
            with self.assertRaises(SourceUnavailable):
                sync.add_and_sync_artist(
                    _Sources(), db, source="musicbrainz", source_artist_id=MB,
                    name="Videoclub", mb_id=MB, reference_set=_REF_SET)
        self.assertIsNone(db.added)

    def test_no_reference_set_still_adds_the_artist_with_no_cross_refs(self):
        """6.6% of owned artists carry no release key at all, and POST
        /artists may be handed only a name. The gate withholds ids; it does
        not refuse the artist."""
        db = _CapturingDb()
        fake = _by_target()
        with patch.object(sync, "prove_identity", side_effect=fake), \
             patch.object(sync, "sync_artist", return_value=_Report(3)), \
             _gate(True):
            result = sync.add_and_sync_artist(
                _Sources(), db, source="musicbrainz", source_artist_id=MB,
                name="Videoclub", mb_id=MB)
        self.assertEqual(result["status"], "ok")
        self.assertIsNone(db.added["deezer_id"])

    def test_resolve_cross_refs_false_disables_the_gate_too(self):
        """The flag means "do not go looking for other sources' ids". Under
        the gate that must still mean no lookups, not proved ones."""
        db = _CapturingDb()
        fake = _by_target(deezer=_proved("deezer", "27"))
        with patch.object(sync, "prove_identity", side_effect=fake), \
             patch.object(sync, "sync_artist", return_value=_Report(3)), \
             _gate(True):
            sync.add_and_sync_artist(
                _Sources(), db, source="musicbrainz", source_artist_id=MB,
                name="Videoclub", mb_id=MB, reference_set=_REF_SET,
                resolve_cross_refs=False)
        self.assertEqual(fake.calls, [])
        self.assertIsNone(db.added["deezer_id"])


class QuarantineProvisionalTest(unittest.TestCase):
    """Without this, PROVISIONAL is functionally identical to REFUSED: the id
    is not attached, so the catalogue is never fetched, so nothing is
    quarantined -- it is discarded."""

    def _add(self, fake_prove, *, report=None, **kw):
        db = _CapturingDb()
        with patch.object(sync, "prove_identity", side_effect=fake_prove), \
             patch.object(sync, "sync_artist",
                          return_value=report or _Report(albums=12)), \
             _gate(True):
            sync.add_and_sync_artist(
                _Sources(), db, source="musicbrainz", source_artist_id=MB,
                name="Videoclub", mb_id=MB, reference_set=_REF_SET, **kw)
        return db

    def test_a_provisional_catalogue_is_fetched_then_quarantined(self):
        """D4: visible and wantable, contributing no evidence. Fetching it is
        the point -- this project exists to download catalogue."""
        db = self._add(_by_target(deezer=_provisional("deezer", "27")))
        self.assertEqual(db.quarantined, [("deezer", "27")])

    def test_a_proved_catalogue_is_not_quarantined(self):
        db = self._add(_by_target(deezer=_proved("deezer", "27")))
        self.assertEqual(db.quarantined, [])

    def test_every_provisional_source_is_quarantined(self):
        db = self._add(_by_target(deezer=_provisional("deezer", "27"),
                                  discogs=_provisional("discogs", "5")))
        self.assertEqual(sorted(db.quarantined),
                         [("deezer", "27"), ("discogs", "5")])

    def test_a_provisional_mbid_is_quarantined_too(self):
        """The MusicBrainz branch attaches on one release like the others, so
        leaving it out would let the largest source in unflagged."""
        db = _CapturingDb()
        fake = _by_target(musicbrainz=_provisional("musicbrainz", MB))
        with patch.object(sync, "prove_identity", side_effect=fake), \
             patch.object(sync, "sync_artist", return_value=_Report(albums=12)), \
             _gate(True):
            sync.add_and_sync_artist(
                _Sources(), db, source="discogs", source_artist_id="12345",
                name="Videoclub", reference_set=_REF_SET)
        self.assertIn(("musicbrainz", MB), db.quarantined)

    def test_it_runs_after_the_sync_not_before(self):
        """upsert_albums is what creates the provenance rows, so quarantining
        before the sync would flag an empty set and silently do nothing."""
        order = []
        db = _CapturingDb()

        def _quarantine(source, source_artist_id):
            order.append("quarantine")
            return 12

        db.quarantine_provenance = _quarantine

        def _sync(*a, **kw):
            order.append("sync")
            return _Report(albums=12)

        with patch.object(sync, "prove_identity",
                          side_effect=_by_target(
                              deezer=_provisional("deezer", "27"))), \
             patch.object(sync, "sync_artist", side_effect=_sync), \
             _gate(True):
            sync.add_and_sync_artist(
                _Sources(), db, source="musicbrainz", source_artist_id=MB,
                name="Videoclub", mb_id=MB, reference_set=_REF_SET)
        self.assertEqual(order, ["sync", "quarantine"])

    def test_a_dropped_row_is_not_quarantined(self):
        """drop_if_empty removed the row and its provenance cascaded away.
        Flagging by (source, artist_id) afterwards would reach rows belonging
        to whatever else shares that id."""
        db = self._add(_by_target(deezer=_provisional("deezer", "27")),
                       report=_Report(albums=0), drop_if_empty=True)
        self.assertEqual(db.quarantined, [])


class OwnedArtistIsNeverDroppedTest(unittest.TestCase):
    """Deleting a row backed by audio on disk is the single thing this design
    must never do. import-collection does not pass drop_if_empty today, so
    this asserts the OUTCOME rather than trusting that convention to survive
    a future caller."""

    class _OwningDb(_CapturingDb):
        def artist_has_owned_albums(self, artist_id):
            return True

    def test_an_owned_artist_survives_an_empty_sync(self):
        db = self._OwningDb()
        with patch.object(sync, "sync_artist", return_value=_Report(albums=0)), \
             _gate(False):
            result = sync.add_and_sync_artist(
                _Sources(), db, source="musicbrainz", source_artist_id=MB,
                name="Videoclub", mb_id=MB, drop_if_empty=True,
                resolve_cross_refs=False)
        self.assertEqual(db.removed, [])
        self.assertNotEqual(result["status"], "empty")

    def test_an_unowned_artist_is_still_dropped(self):
        """The guard must be narrow: it exempts owned rows, not every row."""
        db = _CapturingDb()
        with patch.object(sync, "sync_artist", return_value=_Report(albums=0)), \
             _gate(False):
            result = sync.add_and_sync_artist(
                _Sources(), db, source="musicbrainz", source_artist_id=MB,
                name="Videoclub", mb_id=MB, drop_if_empty=True,
                resolve_cross_refs=False)
        self.assertEqual(result["status"], "empty")
        self.assertEqual(db.removed, [1])

    def test_the_guard_holds_with_the_gate_on_too(self):
        """A5 is what gives something new the power to return "nothing
        proved", so the guard must not depend on which branch ran."""
        db = self._OwningDb()
        with patch.object(sync, "prove_identity", side_effect=_by_target()), \
             patch.object(sync, "sync_artist", return_value=_Report(albums=0)), \
             _gate(True):
            result = sync.add_and_sync_artist(
                _Sources(), db, source="musicbrainz", source_artist_id=MB,
                name="Videoclub", mb_id=MB, drop_if_empty=True,
                reference_set=_REF_SET)
        self.assertEqual(db.removed, [])
        self.assertNotEqual(result["status"], "empty")

    def test_ownership_is_not_consulted_when_the_sync_found_albums(self):
        """The guard sits inside the empty-sync branch. Asking on every add
        would spend a query per artist to answer a question nobody asked."""
        asked = []
        db = _CapturingDb()
        db.artist_has_owned_albums = lambda aid: asked.append(aid) or False
        with patch.object(sync, "sync_artist", return_value=_Report(albums=3)), \
             _gate(False):
            sync.add_and_sync_artist(
                _Sources(), db, source="musicbrainz", source_artist_id=MB,
                name="Videoclub", mb_id=MB, drop_if_empty=True,
                resolve_cross_refs=False)
        self.assertEqual(asked, [])
