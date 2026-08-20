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

    def blocked_artist_keys(self):
        """add_and_sync_artist reads the blocklist before it resolves
        anything. Empty here: these tests are about identity, and a name on
        the list never reaches the resolution path at all."""
        return (frozenset(), frozenset())

    def get_artist(self, artist_id):
        # None means "nothing to re-prove", which is what these fakes want:
        # A8's re-proof is exercised against a REAL database in
        # ReproveExistingArtistTest, where the origins it branches on exist.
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
        # musicbrainz first is the anchor check (door two), not a cross-ref.
        self.assertEqual([c[0] for c in fake.calls],
                         ["musicbrainz", "deezer", "discogs"])

    def test_the_anchor_source_is_asked_ONCE_as_an_anchor_not_as_a_cross_ref(
            self):
        """Rewritten when door two landed. The row is anchored on
        MusicBrainz and holds the caller's MBID, so there is no MB
        cross-reference left to prove -- but the ANCHOR itself is now
        validated, which is a different question about the same source.

        Once, not twice: proving it as a cross-ref afterwards would spend a
        second round of lookups to re-answer what door two just answered."""
        fake = _by_target()
        self._add(fake)
        self.assertEqual([c[0] for c in fake.calls].count("musicbrainz"), 1)

    def test_the_gate_off_preserves_todays_behaviour(self):
        """Turning SEEKR_PROVE_IDENTITY off restores the pre-A5 add path.

        It shipped off and is on by default since v2, so this is no longer
        "the change lands dark" — it is the escape hatch, and the thing an
        operator falls back to has to keep working.
        """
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
        # discogs first is the anchor check (door two); the cross-ref order
        # that matters is musicbrainz before deezer.
        self.assertEqual([c[0] for c in fake.calls],
                         ["discogs", "musicbrainz", "deezer"])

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

    def test_resolve_cross_refs_false_attaches_no_cross_reference(self):
        """The flag means "do not go looking for other sources' ids". Under
        the gate that must still mean no cross-ref lookups, not proved ones.

        Rewritten when door two landed: the ANCHOR is still validated. The
        flag governs cross-references, and the anchor is not one -- it is the
        id the row is created under, and R1 covers all three doors or none.
        No production caller passes this flag today."""
        db = _CapturingDb()
        fake = _by_target(deezer=_proved("deezer", "27"))
        with patch.object(sync, "prove_identity", side_effect=fake), \
             patch.object(sync, "sync_artist", return_value=_Report(3)), \
             _gate(True):
            sync.add_and_sync_artist(
                _Sources(), db, source="musicbrainz", source_artist_id=MB,
                name="Videoclub", mb_id=MB, reference_set=_REF_SET,
                resolve_cross_refs=False)
        self.assertEqual([c[0] for c in fake.calls], ["musicbrainz"])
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


class AnchorDoorTest(unittest.TestCase):
    """Door two. A5 must not close the cross-reference door and leave the
    door the collection importer actually walks through wide open."""

    class _RecordingDb(_CapturingDb):
        def __init__(self):
            super().__init__()
            self.disputes = []

        def record_anchor_dispute(self, **kw):
            self.disputes.append(kw)

    def _add(self, anchor_verdict, *, db=None, **kw):
        db = db if db is not None else self._RecordingDb()
        fake = _by_target(discogs=anchor_verdict)
        with patch.object(sync, "prove_identity", side_effect=fake), \
             patch.object(sync, "sync_artist", return_value=_Report(3)), \
             _gate(True):
            result = sync.add_and_sync_artist(
                _Sources(), db, source="discogs", source_artist_id="12345",
                name="Justice", reference_set=_REF_SET, **kw)
        return db, result

    def test_an_anchor_the_reference_set_contradicts_refuses_an_import(self):
        """The importer's guessed anchor is section 1.2's defect: a bare
        Discogs name search whose top hit becomes the artist's identity."""
        db, result = self._add(_proved("discogs", "99999"),
                               drop_if_empty=True)
        self.assertEqual(result["status"], "anchor_refused")
        self.assertIsNone(db.added)

    def test_the_refused_import_is_recorded_with_both_ids(self):
        db, _ = self._add(_proved("discogs", "99999"), drop_if_empty=True)
        self.assertEqual(len(db.disputes), 1)
        self.assertEqual(db.disputes[0]["declared"], "12345")
        self.assertEqual(db.disputes[0]["proved"], "99999")

    def test_an_owned_artist_keeps_its_row_and_records_the_dispute(self):
        """Never drop a row backed by audio on disk. Record instead."""
        db, result = self._add(_proved("discogs", "99999"))
        self.assertEqual(result["status"], "ok")
        self.assertIsNotNone(db.added)
        self.assertEqual(len(db.disputes), 1)

    def test_an_anchor_the_reference_set_agrees_with_is_untouched(self):
        db, result = self._add(_proved("discogs", "12345"),
                               drop_if_empty=True)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(db.disputes, [])

    def test_the_anchor_id_is_compared_as_a_string(self):
        """Discogs ids arrive as ints from some callers and strings from
        others. A type mismatch here would make every anchor look disputed
        and refuse every import."""
        db = self._RecordingDb()
        fake = _by_target(discogs=_proved("discogs", "12345"))
        with patch.object(sync, "prove_identity", side_effect=fake), \
             patch.object(sync, "sync_artist", return_value=_Report(3)), \
             _gate(True):
            result = sync.add_and_sync_artist(
                _Sources(), db, source="discogs", source_artist_id=12345,
                name="Justice", reference_set=_REF_SET, drop_if_empty=True)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(db.disputes, [])

    def test_an_unprovable_anchor_is_left_alone(self):
        """Silence is not a contradiction. Refusing every anchor A5 cannot
        prove would refuse most adds -- 6.6% of owned artists have no release
        key at all, and an import may have only a name."""
        db, result = self._add(_refused(), drop_if_empty=True)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(db.disputes, [])

    def test_a_PROVISIONAL_anchor_is_not_a_contradiction_either(self):
        """One reference release disagreeing is a hypothesis, and refusing an
        import on a hypothesis is the guessing this design removes."""
        db, result = self._add(_provisional("discogs", "99999"),
                               drop_if_empty=True)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(db.disputes, [])

    def test_the_gate_off_never_checks_the_anchor(self):
        db = self._RecordingDb()
        with patch.object(sync, "prove_identity") as proved, \
             patch.object(sync, "sync_artist", return_value=_Report(3)), \
             _gate(False), \
             patch.object(sync, "_resolve_distinct", return_value=None), \
             patch.object(sync, "_resolve_mb_guarded",
                          return_value=(None, None)):
            result = sync.add_and_sync_artist(
                _Sources(), db, source="discogs", source_artist_id="12345",
                name="Justice", reference_set=_REF_SET, drop_if_empty=True)
        proved.assert_not_called()
        self.assertEqual(result["status"], "ok")


class CollisionIsRecordedNotMergedTest(unittest.TestCase):
    """A proved id already held by another row. Recorded, never merged."""

    class _CollidingDb(_CapturingDb):
        """add_artist does NOT raise on a cross-ref collision -- verified
        against real sqlite. It catches the UNIQUE violation and returns the
        conflicting row with created=False, so the new artist is silently
        bound to the existing one and the caller is told "already known"."""

        def __init__(self):
            super().__init__()
            self.collisions = []

        def add_artist(self, **kw):
            self.added = kw
            return 7, False

        def record_proved_collision(self, **kw):
            self.collisions.append(kw)

    def _add(self, fake_prove, **kw):
        db = self._CollidingDb()
        with patch.object(sync, "prove_identity", side_effect=fake_prove), \
             patch.object(sync, "sync_artist", return_value=_Report(3)), \
             patch.object(sync, "_backfill_cross_refs", return_value={}), \
             _gate(True):
            result = sync.add_and_sync_artist(
                _Sources(), db, source="musicbrainz", source_artist_id=MB,
                name="Culture Shock", mb_id=MB, reference_set=_REF_SET, **kw)
        return db, result

    def test_a_proved_id_already_on_another_row_is_recorded(self):
        db, result = self._add(_by_target(deezer=_proved("deezer", "410770")))
        self.assertEqual(result["status"], "exists")
        self.assertEqual(len(db.collisions), 1)
        self.assertEqual(db.collisions[0]["column"], "deezer_id")
        self.assertEqual(db.collisions[0]["value"], "410770")
        self.assertEqual(db.collisions[0]["held_by_artist_id"], 7)

    def test_nothing_is_merged(self):
        """R20 says merge and A9 says report; they contradict for exactly
        this population. Task 8 counts it so the rule comes from data."""
        db, _ = self._add(_by_target(deezer=_proved("deezer", "410770")))
        self.assertEqual(db.removed, [])

    def test_an_unproved_collision_records_nothing(self):
        """Section 5.8: where either id is unproved nothing is merged and the
        unproved id is simply not attached -- so there is no collision, and
        recording one would inflate the population the rule is chosen from."""
        db, _ = self._add(_by_target())
        self.assertEqual(db.collisions, [])

    def test_a_provisional_collision_records_nothing(self):
        """A provisional id is a hypothesis that was worth fetching. Counting
        its collisions would fill the table with the weakest evidence, which
        is the opposite of what it is for."""
        db, _ = self._add(_by_target(deezer=_provisional("deezer", "410770")))
        self.assertEqual(db.collisions, [])

    def test_a_supplied_id_collision_records_nothing(self):
        """The pre-existing dedup path. A5 changed nothing about it, and it
        is not evidence of anything A5 proved."""
        db, _ = self._add(_by_target(), deezer_id=410770)
        self.assertEqual(db.collisions, [])

    def test_every_proved_column_that_collided_is_recorded(self):
        db, _ = self._add(_by_target(deezer=_proved("deezer", "410770"),
                                     discogs=_proved("discogs", "5")))
        self.assertEqual(sorted(c["column"] for c in db.collisions),
                         ["deezer_id", "discogs_id"])


class R15TwoArtistsOneNameTest(unittest.TestCase):
    """The fusion case: two genuinely different artists sharing a name.
    Today the second is never added at all and the loss is reported as
    success (section 1.3).

    Against a REAL database on purpose. Section 4's claim is that the
    cross-ref UNIQUE indexes are what unify a genuine duplicate and what let
    two distinct artists coexist -- so a fake db that hand-waves those
    indexes would be testing the fake's opinion, not the schema's.
    """

    def setUp(self):
        import tempfile
        from pathlib import Path
        from db import Database
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self.tmp.name) / "t.db"))
        self.db.init()

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def _add(self, source_artist_id, verdicts, *, name="Justice"):
        with patch.object(sync, "prove_identity",
                          side_effect=_by_target(**verdicts)), \
             patch.object(sync, "sync_artist", return_value=_Report(albums=3)), \
             _gate(True):
            return sync.add_and_sync_artist(
                _Sources(), self.db, source="musicbrainz",
                source_artist_id=source_artist_id, name=name,
                reference_set=_REF_SET)

    def _rows(self):
        with self.db._ro() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT id, source_artist_id, name, deezer_id FROM artists "
                "ORDER BY id")]

    def test_distinct_reference_sets_prove_distinct_ids(self):
        """Both rows are created because nothing collapses them: each proved
        its own id, and the pre-check only fires on a SUPPLIED id."""
        self._add("mb-A", {"deezer": _proved("deezer", "27")})
        self._add("mb-B", {"deezer": _proved("deezer", "99")})
        rows = self._rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual([r["deezer_id"] for r in rows], [27, 99])

    def test_the_second_artist_is_not_reported_as_exists(self):
        """The specific defect: a status of 'exists' is how the loss is
        reported as a success."""
        self._add("mb-A", {"deezer": _proved("deezer", "27")})
        result = self._add("mb-B", {"deezer": _proved("deezer", "99")})
        self.assertEqual(result["status"], "ok")

    def test_an_artist_that_genuinely_shares_an_id_still_collapses(self):
        """R15 must not become 'never dedupe'. One act reached through two
        namespaces is ONE artist (R6), and the cross-ref indexes are what
        unify it -- no component pass anywhere."""
        self._add("mb-A", {"deezer": _proved("deezer", "27")})
        result = self._add("mb-B", {"deezer": _proved("deezer", "27")})
        self.assertEqual(len(self._rows()), 1)
        self.assertEqual(result["status"], "exists")

    def test_two_refused_artists_of_one_name_are_still_two_rows(self):
        """The commonest shape once the gate is on: nothing proved for
        either. With no ids to collide on, the UNIQUE indexes cannot fuse
        them -- which is R15 satisfied by the refusal itself."""
        self._add("mb-A", {})
        self._add("mb-B", {})
        self.assertEqual(len(self._rows()), 2)

    def test_the_collapse_is_recorded_as_a_proved_collision(self):
        """R6's collapse and R20's population are the same event seen from
        two sides, so the one that fuses two rows must leave a record."""
        self._add("mb-A", {"deezer": _proved("deezer", "27")})
        self._add("mb-B", {"deezer": _proved("deezer", "27")})
        rows = self.db.proved_collision_summary()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["column"], "deezer_id")
        self.assertEqual(rows[0]["value"], "27")


def _prov_album(title):
    """A Deezer-sourced album record, for the quarantine-clearing test."""
    return {"title": title, "year": 2000, "thumb": None,
            "release_type": "Album", "source": "deezer",
            "source_priority": 1, "discogs_master_id": None,
            "mb_release_group_id": None, "deezer_album_id": 1}


class ReproveExistingArtistTest(unittest.TestCase):
    """R11 / spec 5.11 step 5: "when a download completes and the scan runs,
    the artist gains an owned record and section 5 re-runs with a proof-grade
    reference set".

    It did not re-run. add_and_sync_artist returns "exists" from its cross-ref
    pre-check and "exact" from the not-created branch, BOTH before
    prove_identity is ever called -- so a re-POST carrying a newly proof-grade
    reference set for an artist we already hold was discarded, and a refusal
    was permanent in practice while being recoverable in the design.

    Only PROVED ids are attached here. A provisional id may only be attached
    where the sync that fetches its catalogue is followed by the quarantine
    that flags it (the add path); attaching one here would leave a hypothesis'
    catalogue unflagged at the next sync.
    """

    def setUp(self):
        import tempfile
        from pathlib import Path
        from db import Database
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self.tmp.name) / "t.db"))
        self.db.init()
        self.artist_id, _ = self.db.add_artist(
            source="musicbrainz", source_artist_id=MB, name="Videoclub",
            mb_id=MB, origins={"mb_id": artistresolve.ORIGIN_SUPPLIED})

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def _row(self):
        return self.db.get_artist(self.artist_id)

    def _readd(self, verdicts, **kw):
        """Re-POST the artist we already hold, with a reference set."""
        with patch.object(sync, "prove_identity",
                          side_effect=_by_target(**verdicts)), \
             patch.object(sync, "sync_artist", return_value=_Report(albums=3)), \
             _gate(True):
            return sync.add_and_sync_artist(
                _Sources(), self.db, source="musicbrainz",
                source_artist_id=MB, name="Videoclub", mb_id=MB,
                reference_set=_REF_SET, **kw)

    def test_a_missing_id_is_filled_when_the_reference_set_now_proves_it(self):
        """The recovery R11 exists for: an id unprovable at add time becomes
        provable once the artist owns a release."""
        self.assertIsNone(self._row()["deezer_id"])
        result = self._readd({"deezer": _proved("deezer", "27")})
        self.assertEqual(result["status"], "exists")
        self.assertEqual(self._row()["deezer_id"], 27)
        self.assertEqual(self._row()["deezer_id_origin"],
                         artistresolve.ORIGIN_PROVED)

    def test_a_still_unprovable_id_stays_absent(self):
        self._readd({})
        self.assertIsNone(self._row()["deezer_id"])

    def test_a_provisional_verdict_does_NOT_attach_here(self):
        """Attaching one would leave its catalogue unflagged: the quarantine
        runs after the sync on the ADD path, and there is no sync here."""
        self._readd({"deezer": _provisional("deezer", "27")})
        self.assertIsNone(self._row()["deezer_id"])

    def test_a_supplied_id_is_never_re_proved(self):
        """A5 governs attachment, not what a caller handed us -- the
        2026-08-01 ruling, which does not stop applying on a second visit."""
        fake = _by_target()
        with patch.object(sync, "prove_identity", side_effect=fake), \
             patch.object(sync, "sync_artist", return_value=_Report(albums=3)), \
             _gate(True):
            sync.add_and_sync_artist(
                _Sources(), self.db, source="musicbrainz",
                source_artist_id=MB, name="Videoclub", mb_id=MB,
                reference_set=_REF_SET)
        self.assertNotIn("musicbrainz", [c[0] for c in fake.calls
                                         if c[0] == "musicbrainz"][1:])
        self.assertEqual(self._row()["mb_id"], MB)
        self.assertEqual(self._row()["mb_id_origin"],
                         artistresolve.ORIGIN_SUPPLIED)

    def test_a_provisional_id_is_promoted_when_re_proof_agrees(self):
        """5.11 step 5's "promoting": the same id, now with grown evidence."""
        self.db.set_artist_cross_refs(
            self.artist_id, deezer_id=27,
            origins={"deezer_id": artistresolve.ORIGIN_PROVISIONAL})
        self._readd({"deezer": _proved("deezer", "27")})
        self.assertEqual(self._row()["deezer_id_origin"],
                         artistresolve.ORIGIN_PROVED)

    def test_promotion_clears_the_quarantine_on_its_catalogue(self):
        """The catalogue was flagged because the id was a hypothesis. It is
        not one any more, and a flag nothing clears is a permanent one."""
        self.db.set_artist_cross_refs(
            self.artist_id, deezer_id=27,
            origins={"deezer_id": artistresolve.ORIGIN_PROVISIONAL})
        self.db.upsert_albums(
            self.artist_id, [_prov_album("A")],
            source_artist_id="27", origin="sync")
        self.db.quarantine_provenance("deezer", "27")
        self._readd({"deezer": _proved("deezer", "27")})
        album_id = self.db.get_albums_for_artist(self.artist_id)[0]["id"]
        flags = {(r["source"], r["source_artist_id"]): r["quarantined"]
                 for r in self.db.get_album_provenance(album_id)}
        self.assertEqual(flags[("deezer", "27")], 0)

    def test_a_contradicted_provisional_id_is_reported_and_NOT_overwritten(
            self):
        """Re-proof naming a DIFFERENT id than the provisional one held is a
        refutation, and acting on it means retracting a catalogue (A1's
        machinery, D8). Doing that silently on a re-POST is exactly the
        cleverness section 0.5 forbids, so it is reported and left."""
        self.db.set_artist_cross_refs(
            self.artist_id, deezer_id=27,
            origins={"deezer_id": artistresolve.ORIGIN_PROVISIONAL})
        result = self._readd({"deezer": _proved("deezer", "999")})
        self.assertEqual(self._row()["deezer_id"], 27)
        self.assertEqual(result["reproved"]["contradicted"],
                         [{"column": "deezer_id", "held": "27",
                           "proved": "999"}])

    def test_a_name_origin_id_is_left_alone(self):
        """An id the OLD path guessed. Replacing it means retracting whatever
        arrived under it, which is B-phase work -- and leaving it is what the
        gate already does for every row created before it existed."""
        self.db.set_artist_cross_refs(
            self.artist_id, deezer_id=27,
            origins={"deezer_id": artistresolve.ORIGIN_NAME})
        self._readd({"deezer": _proved("deezer", "999")})
        self.assertEqual(self._row()["deezer_id"], 27)
        self.assertEqual(self._row()["deezer_id_origin"],
                         artistresolve.ORIGIN_NAME)

    # -- B2' report mode: the name-origin population, which is the
    # contaminated one and which nothing has ever re-examined ------------

    def _reprove(self, verdicts, **kw):
        """Call the function directly. B2's report driver does too -- it is
        not an add, and there is no re-POST to hang it off."""
        fake = _by_target(**verdicts)
        with patch.object(sync, "prove_identity", side_effect=fake):
            result = sync.reprove_existing_artist(
                _Sources(), self.db, self._row(), _REF_SET,
                name="Videoclub", **kw)
        return result, fake

    def _name_origin_deezer(self, held=27):
        self.db.set_artist_cross_refs(
            self.artist_id, deezer_id=held,
            origins={"deezer_id": artistresolve.ORIGIN_NAME})

    def test_report_mode_is_OFF_by_default_and_spends_no_request(self):
        """The add path must not silently take on a full prove_identity per
        source for the majority of the library. Report mode is a caller's
        decision, so the default costs exactly what it did before."""
        self._name_origin_deezer()
        _, fake = self._reprove({"deezer": _proved("deezer", "999")})
        self.assertNotIn("deezer", [c[0] for c in fake.calls])

    def test_a_name_origin_overturn_is_REPORTED_and_never_written(self):
        """C81: where A5's evidence names a DIFFERENT id from the one the
        name search attached, the held id is wrong 64% (Deezer) / 80%
        (Discogs) of the time against a 4.2% / 10.3% base rate. That is
        B2's highest-precision input. It is still only a report: acting on
        it retracts a catalogue, which is B-phase work (D8)."""
        self._name_origin_deezer()
        result, _ = self._reprove({"deezer": _proved("deezer", "999")},
                                  report_name_origin=True)
        self.assertEqual(result["name_origin"],
                         [{"column": "deezer_id", "held": "27",
                           "proved": "999", "agrees": False,
                           "origin": artistresolve.ORIGIN_NAME}])
        self.assertEqual(self._row()["deezer_id"], 27)
        self.assertEqual(self._row()["deezer_id_origin"],
                         artistresolve.ORIGIN_NAME)

    def test_a_name_origin_re_proof_that_AGREES_is_reported_separately(self):
        """The confirmations are the denominator. Reporting only the
        overturns would make a 64% precision figure unreadable, because the
        rate needs the cases where the old guess was right."""
        self._name_origin_deezer()
        result, _ = self._reprove({"deezer": _proved("deezer", "27")},
                                  report_name_origin=True)
        self.assertEqual(result["name_origin"],
                         [{"column": "deezer_id", "held": "27",
                           "proved": "27", "agrees": True,
                           "origin": artistresolve.ORIGIN_NAME}])
        self.assertEqual(self._row()["deezer_id_origin"],
                         artistresolve.ORIGIN_NAME,
                         "agreement is not promotion: the id is still a "
                         "guess that happens to be right")

    def test_a_name_origin_report_is_NOT_mixed_into_contradicted(self):
        """Two different populations with two different downstream
        handlings: `contradicted` is a provisional id we ATTACHED being
        refuted, `name_origin` is the old path's guess. Merging them loses
        which population a row came from."""
        self._name_origin_deezer()
        result, _ = self._reprove({"deezer": _proved("deezer", "999")},
                                  report_name_origin=True)
        self.assertEqual(result["contradicted"], [])
        self.assertEqual(result["filled"], [])
        self.assertEqual(result["promoted"], [])

    def _null_origin_deezer(self, held=27):
        """A held id with NO origin recorded -- 99.7% of the library, and
        what every id attached before migration 023 looks like.
        set_artist_cross_refs writes the id and leaves the origin column
        NULL when `origins` is omitted, which is exactly how those rows
        were made."""
        self.db.set_artist_cross_refs(self.artist_id, deezer_id=held)
        self.assertIsNone(self._row()["deezer_id_origin"],
                          "fixture must reproduce a NULL origin, not a 'name'")

    def test_a_NULL_origin_id_IS_reported(self):
        """C121. Only 4 columns in the whole production library carry
        'name', all minted by the 2026-08-05 gate-on scan; the ~52,800 the
        old path guessed carry NULL because they predate the column. A
        filter that tests for 'name' alone examines 4 of them and comes back
        empty -- and empty is indistinguishable from "no contamination
        found" unless you already know the filter matched nothing."""
        self._null_origin_deezer()
        result, _ = self._reprove({"deezer": _proved("deezer", "999")},
                                  report_name_origin=True)
        self.assertEqual(
            result["name_origin"],
            [{"column": "deezer_id", "held": "27", "proved": "999",
              "agrees": False, "origin": None}])

    def test_a_report_record_says_which_origin_it_came_from(self):
        """NULL and 'name' are not the same claim -- one is the old path's
        recorded guess, the other is no record at all -- and the run's
        cross-tab has to be able to tell them apart. They are reported
        together and counted separately."""
        self.db.set_artist_cross_refs(
            self.artist_id, discogs_id=48433,
            origins={"discogs_id": artistresolve.ORIGIN_NAME})
        self._null_origin_deezer()
        result, _ = self._reprove(
            {"deezer": _proved("deezer", "999"),
             "discogs": _proved("discogs", "463597")},
            report_name_origin=True)
        by_column = {r["column"]: r["origin"] for r in result["name_origin"]}
        self.assertEqual(by_column,
                         {"deezer_id": None,
                          "discogs_id": artistresolve.ORIGIN_NAME})

    def test_a_NULL_origin_id_is_still_left_alone_with_the_report_OFF(self):
        """Widening the report must not widen the WRITE path. With the
        report off a NULL-origin id is a column we have no record of, and
        A8's rule for it is unchanged: not ours to re-decide."""
        self._null_origin_deezer()
        _, fake = self._reprove({"deezer": _proved("deezer", "999")})
        self.assertNotIn("deezer", [c[0] for c in fake.calls])
        self.assertEqual(self._row()["deezer_id"], 27)
        self.assertIsNone(self._row()["deezer_id_origin"])

    def test_the_gate_table_over_every_origin(self):
        """Trap 6.3: test the gate by stubbing what is BEHIND it. Recording
        whether prove_identity was reached turns "does the filter open?"
        into a two-line answer with no network and no fixtures pretending to
        be sources -- and it is how C121 was found, by executing rather than
        by reading."""
        reported = {
            None: 1,
            artistresolve.ORIGIN_NAME: 1,
            # A8's normal path: reached, but it lands in promoted/
            # contradicted, not in the report bucket.
            artistresolve.ORIGIN_PROVISIONAL: 0,
            artistresolve.ORIGIN_SUPPLIED: 0,
            artistresolve.ORIGIN_OVERLAP: 0,
            artistresolve.ORIGIN_PROVED: 0,
        }
        for origin, expected in reported.items():
            with self.subTest(origin=origin):
                self.db.set_artist_cross_refs(self.artist_id, deezer_id=27)
                if origin is not None:
                    self.db.set_cross_ref_origin(
                        self.artist_id, "deezer_id", origin)
                result, _ = self._reprove(
                    {"deezer": _proved("deezer", "999")},
                    report_name_origin=True)
                self.assertEqual(len(result["name_origin"]), expected)
                # Reset for the next subTest: the id survives, the origin
                # is restated.
                self.db.set_cross_ref_origin(
                    self.artist_id, "deezer_id", artistresolve.ORIGIN_NAME)

    def test_report_mode_does_not_change_what_gets_ATTACHED(self):
        """The property that makes it safe to run over the whole library.

        A name-origin mb_id re-proved here is NOT attached, so it must not
        seed stage 1b for the sources below it either -- otherwise turning
        report mode on would change deezer's verdict, and a "report" that
        moves writes is not a report."""
        # set_artist_cross_refs does not rewrite an id that is already the
        # value being set, so it would leave the origin at `supplied` and
        # this test would pass for the wrong reason -- mb_id skipped as a
        # fact rather than reported. Change the origin in place.
        self.db.set_cross_ref_origin(
            self.artist_id, "mb_id", artistresolve.ORIGIN_NAME)
        _, fake = self._reprove(
            {"musicbrainz": _proved("musicbrainz", "NEW-MBID")},
            report_name_origin=True)
        seeds = {src: seed for src, seed in fake.calls}
        self.assertIsNone(seeds["deezer"])
        self.assertIsNone(seeds["discogs"])
        self.assertEqual(self._row()["mb_id"], MB)

    def test_a_refused_re_proof_reports_nothing_for_that_column(self):
        """A refusal is not an overturn. Counting one as evidence against
        the held id is how a 20% refusal rate would masquerade as a 20%
        contamination rate."""
        self._name_origin_deezer()
        result, _ = self._reprove({}, report_name_origin=True)
        self.assertEqual(result["name_origin"], [])

    # -- report_only: the mode B2′'s driver runs the whole library in ------

    def test_report_only_never_touches_the_database(self):
        """The property that makes a 30,178-column run safe, asserted
        rather than promised. Every attribute access on this stub raises,
        so a write branch becoming reachable is a test failure and not a
        silent mutation of the very columns the run is measuring."""
        class _NoDatabase:
            def __getattr__(self, name):
                raise AssertionError(
                    f"report-only reprove touched the database: db.{name}")

        row = dict(self._row())
        row["deezer_id"], row["deezer_id_origin"] = 27, None
        row["discogs_id"] = 48433
        row["discogs_id_origin"] = artistresolve.ORIGIN_PROVISIONAL
        with patch.object(sync, "prove_identity",
                          side_effect=_by_target(
                              deezer=_proved("deezer", "999"),
                              discogs=_proved("discogs", "463597"))):
            result = sync.reprove_existing_artist(
                _Sources(), _NoDatabase(), row, _REF_SET, name="Videoclub",
                report_name_origin=True, report_only=True)
        self.assertEqual([r["column"] for r in result["name_origin"]],
                         ["deezer_id"])

    def test_report_only_skips_the_columns_A8_would_WRITE(self):
        """A provisional id is A8's normal business -- it fills, promotes and
        contradicts. Report-only is not a quieter A8; it examines the guess
        population and nothing else, so those branches are unreachable rather
        than merely unused."""
        self.db.set_artist_cross_refs(
            self.artist_id, deezer_id=27,
            origins={"deezer_id": artistresolve.ORIGIN_PROVISIONAL})
        result, fake = self._reprove({"deezer": _proved("deezer", "27")},
                                     report_name_origin=True,
                                     report_only=True)
        self.assertNotIn("deezer", [c[0] for c in fake.calls])
        self.assertEqual(result["promoted"], [])
        self.assertEqual(self._row()["deezer_id_origin"],
                         artistresolve.ORIGIN_PROVISIONAL)

    def test_examined_names_the_columns_that_cost_a_proof(self):
        """A refusal reports nothing, correctly -- a refusal is not an
        overturn. But then `name_origin` alone cannot distinguish "examined
        and everything agreed" from "examined nothing", which is trap 6.1.
        `examined` is the denominator that tells them apart."""
        self._null_origin_deezer()
        self.db.set_artist_cross_refs(self.artist_id, discogs_id=48433)
        result, _ = self._reprove({"deezer": _proved("deezer", "999")},
                                  report_name_origin=True, report_only=True)
        self.assertEqual(result["examined"], ["deezer_id", "discogs_id"])
        self.assertEqual([r["column"] for r in result["name_origin"]],
                         ["deezer_id"])

    def test_report_only_without_the_report_flag_is_refused(self):
        """It would examine nothing and return a clean-looking empty report.
        That combination has no honest meaning, so it raises instead of
        producing the one output shape this whole document exists to warn
        about."""
        with self.assertRaises(ValueError):
            sync.reprove_existing_artist(
                _Sources(), self.db, self._row(), _REF_SET,
                name="Videoclub", report_only=True)

    def test_nothing_happens_with_the_gate_off(self):
        db_before = dict(self._row())
        with patch.object(sync, "prove_identity") as proved, \
             patch.object(sync, "sync_artist", return_value=_Report(albums=3)), \
             _gate(False), \
             patch.object(sync, "_resolve_distinct", return_value=None):
            sync.add_and_sync_artist(
                _Sources(), self.db, source="musicbrainz",
                source_artist_id=MB, name="Videoclub", mb_id=MB,
                reference_set=_REF_SET)
        proved.assert_not_called()
        self.assertEqual(dict(self._row())["deezer_id"],
                         db_before["deezer_id"])

    def test_nothing_happens_without_a_reference_set(self):
        """No new evidence, nothing to re-run. R11 is about a reference set
        that GREW, and spending lookups without one is the name search this
        design removed."""
        with patch.object(sync, "prove_identity") as proved, \
             patch.object(sync, "sync_artist", return_value=_Report(albums=3)), \
             _gate(True):
            sync.add_and_sync_artist(
                _Sources(), self.db, source="musicbrainz",
                source_artist_id=MB, name="Videoclub", mb_id=MB)
        proved.assert_not_called()

    def test_an_outage_propagates_rather_than_silently_skipping(self):
        """Same rule as the add path: an outage is not a refusal. Here it
        cannot delete a row, but swallowing it would report "still
        unprovable" for an artist nobody actually asked about."""
        with patch.object(sync, "prove_identity",
                          side_effect=SourceUnavailable("deezer down")), \
             patch.object(sync, "sync_artist", return_value=_Report(albums=3)), \
             _gate(True):
            with self.assertRaises(SourceUnavailable):
                sync.add_and_sync_artist(
                    _Sources(), self.db, source="musicbrainz",
                    source_artist_id=MB, name="Videoclub", mb_id=MB,
                    reference_set=_REF_SET)

    def test_the_result_reports_what_it_changed(self):
        result = self._readd({"deezer": _proved("deezer", "27")})
        self.assertEqual(result["reproved"]["filled"], ["deezer_id"])


def _overlap(source, artist_id):
    """What stage 2b returns: PROVED status, `overlap` stage."""
    return identityproof.Verdict(
        status=identityproof.PROVED, source=source, artist_id=artist_id,
        stage=identityproof.STAGE_OVERLAP, key=f"overlap:{artist_id}",
        evidence=["overlap=2", "rival:999=overlap 0"])


class OverlapWinIsAttachedButNotProvedTest(unittest.TestCase):
    """Stage 2b attaches an id the gate would otherwise have dropped — and it
    must not be mistaken for a proved one anywhere downstream.

    Three things depend on that distinction and all three are load-bearing:
    the `origin` column (the only place a reader can tell what kind of
    evidence attached an id), `proved_collisions` (whose whole purpose is to
    size the A5-PROVED population so R20-vs-A9 can be settled from data), and
    the quarantine (which must not fire on a verified id).
    """

    def _add(self, fake_prove, **kw):
        db = _CapturingDb()
        kw.setdefault("mb_id", MB)
        with patch.object(sync, "prove_identity", side_effect=fake_prove), \
             patch.object(sync, "sync_artist", return_value=_Report(3)), \
             patch.object(sync, "_backfill_cross_refs", return_value={}), \
             _gate(True):
            result = sync.add_and_sync_artist(
                _Sources(), db, source="musicbrainz", source_artist_id=MB,
                name="Culture Shock", reference_set=_REF_SET, **kw)
        return db, result

    def test_the_id_is_attached(self):
        db, _ = self._add(_by_target(deezer=_overlap("deezer", "410770")))
        self.assertEqual(db.added.get("deezer_id"), 410770)

    def test_the_origin_is_overlap_not_proved(self):
        db, _ = self._add(_by_target(deezer=_overlap("deezer", "410770")))
        self.assertEqual(db.added["origins"]["deezer_id"],
                         artistresolve.ORIGIN_OVERLAP)

    def test_it_is_not_recorded_as_a_proved_collision(self):
        """`proved_collisions` exists to make the A5-proved population
        countable. Filling it with a different kind of evidence corrupts the
        one number R20-vs-A9 is to be decided from."""
        db = _CapturingDb()
        db.collisions = []
        db.record_proved_collision = lambda **kw: db.collisions.append(kw)
        db.add_artist = lambda **kw: (setattr(db, "added", kw), (7, False))[1]
        with patch.object(sync, "prove_identity",
                          side_effect=_by_target(
                              deezer=_overlap("deezer", "410770"))), \
             patch.object(sync, "sync_artist", return_value=_Report(3)), \
             patch.object(sync, "_backfill_cross_refs", return_value={}), \
             _gate(True):
            sync.add_and_sync_artist(
                _Sources(), db, source="musicbrainz", source_artist_id=MB,
                name="Culture Shock", mb_id=MB, reference_set=_REF_SET)
        self.assertEqual(db.collisions, [])

    def test_its_catalogue_is_NOT_quarantined(self):
        """The quarantine marks a hypothesis worth fetching. An overlap win is
        evidence — `ORIGIN_OVERLAP` sits in VERIFIED_ORIGINS — so quarantining
        it would flag verified catalogue as unusable for later decisions."""
        db, _ = self._add(_by_target(deezer=_overlap("deezer", "410770")))
        self.assertEqual(getattr(db, "quarantined", []), [])

    def test_an_overlap_won_MB_id_does_not_seed_stage_1b(self):
        """`_stage1b` follows a PROVED MBID by rule, because following an
        unproved one launders one guess into three. This build does not
        loosen that: an overlap-won MBID is attached, and the other two
        sources still get `proved_mb_id=None`."""
        # A DEEZER-sourced add: the MB cross-ref branch is guarded by
        # `source != "musicbrainz"`, so a musicbrainz-anchored add never
        # reaches it and a test written that way exercises nothing.
        db = _CapturingDb()
        fake = _by_target(musicbrainz=_overlap("musicbrainz", MB))
        with patch.object(sync, "prove_identity", side_effect=fake),              patch.object(sync, "sync_artist", return_value=_Report(3)),              patch.object(sync, "_backfill_cross_refs", return_value={}),              _gate(True):
            sync.add_and_sync_artist(
                _Sources(), db, source="deezer", source_artist_id="27",
                name="Culture Shock", reference_set=_REF_SET)
        seeds = {target: seed for target, seed in fake.calls}
        self.assertEqual(db.added["origins"]["mb_id"],
                         artistresolve.ORIGIN_OVERLAP)
        self.assertIsNone(seeds.get("discogs"))

    def test_a_genuinely_proved_id_still_records_a_collision(self):
        """The guard must be about OVERLAP, not about turning the recording
        off. This is the mutation that would otherwise pass silently."""
        db = _CapturingDb()
        db.collisions = []
        db.record_proved_collision = lambda **kw: db.collisions.append(kw)
        db.add_artist = lambda **kw: (setattr(db, "added", kw), (7, False))[1]
        with patch.object(sync, "prove_identity",
                          side_effect=_by_target(
                              deezer=_proved("deezer", "410770"))), \
             patch.object(sync, "sync_artist", return_value=_Report(3)), \
             patch.object(sync, "_backfill_cross_refs", return_value={}), \
             _gate(True):
            sync.add_and_sync_artist(
                _Sources(), db, source="musicbrainz", source_artist_id=MB,
                name="Culture Shock", mb_id=MB, reference_set=_REF_SET)
        self.assertEqual(len(db.collisions), 1)
