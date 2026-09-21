"""The verdict-distribution probe's reference-set builder.

The probe measures A5's verdicts over a real population by synthesising
reference sets from `beets.db` instead of reading every file. That is only
legitimate if the synthesised set carries the SAME evidence the CLI would have
read off the files — so the builder is pinned against ground truth: the
reference set `_scan_reference_set` actually produced for 10,000 Maniacs on
2026-08-06, which then proved both cross-refs (C78).

`year` is deliberately excluded from the comparison. beets stores the matched
release's year (1987/2011 for these two) while the file's date frame carries
1986/1992; neither is an evidence key and `release_key` never consults it.
"""

from __future__ import annotations

import importlib.util
import shutil
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path

import identityproof

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_probe():
    cached = sys.modules.get("_verdict_probe_under_test")
    if cached is not None:
        return cached
    path = _REPO_ROOT / "tools" / "probe_verdict_distribution.py"
    loader = SourceFileLoader("_verdict_probe_under_test", str(path))
    spec = importlib.util.spec_from_loader("_verdict_probe_under_test", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_verdict_probe_under_test"] = mod
    loader.exec_module(mod)
    return mod


probe = _load_probe()

MB_ARTIST = "b9a06530-1241-4162-836f-7b8e79deaa58"

# Exactly what the CLI read off the files (see the C78 run).
FILE_DERIVED = [
    {"title": "In My Tribe", "source": "musicbrainz", "artist_id": MB_ARTIST,
     "release_id": "01135bef-968e-4045-bf23-653a36394f03",
     "release_group_id": "94d44c63-7dee-3921-aa6e-b28b27753cfa",
     "isrc": "USEE19901213", "barcode": "075596073813",
     "catalognum": "60738-1", "label": "Elektra"},
    {"title": "Our Time in Eden", "source": "musicbrainz",
     "artist_id": MB_ARTIST,
     "release_id": "8595968e-9c66-4102-84dd-950852898333",
     "release_group_id": "fdbd976c-8783-3686-a3b5-902357b96cba",
     "isrc": "USEE10900603", "barcode": "780014151010",
     "catalognum": "AFZTL 1510", "label": "Audio Fidelity"},
]

# The same two albums as beets holds them.
BEETS_ROWS = [
    {"album": "In My Tribe", "year": 1987,
     "mb_albumartistid": MB_ARTIST,
     "mb_albumid": "01135bef-968e-4045-bf23-653a36394f03",
     "mb_releasegroupid": "94d44c63-7dee-3921-aa6e-b28b27753cfa",
     "barcode": "075596073813", "catalognum": "60738-1",
     "label": "Elektra", "isrc": "USEE19901213"},
    {"album": "Our Time in Eden", "year": 2011,
     "mb_albumartistid": MB_ARTIST,
     "mb_albumid": "8595968e-9c66-4102-84dd-950852898333",
     "mb_releasegroupid": "fdbd976c-8783-3686-a3b5-902357b96cba",
     "barcode": "780014151010", "catalognum": "AFZTL 1510",
     "label": "Audio Fidelity", "isrc": "USEE10900603"},
]

EVIDENCE = ("title", "source", "artist_id", "release_id", "release_group_id",
            "isrc", "barcode", "catalognum", "label")


def _evidence_only(releases):
    return [{k: r[k] for k in EVIDENCE if r.get(k)} for r in releases]


class ReferenceSetBuilderTest(unittest.TestCase):
    def test_it_reproduces_the_file_derived_reference_set(self):
        """The whole probe rests on this. If beets and the files disagree
        about the evidence, every verdict the probe reports is about a
        reference set that never existed."""
        built = probe.reference_set_for_albums(BEETS_ROWS)
        self.assertEqual(_evidence_only(built["releases"]),
                         _evidence_only(FILE_DERIVED))

    def test_the_envelope_matches_the_wire_shape(self):
        built = probe.reference_set_for_albums(BEETS_ROWS)
        self.assertEqual(built["version"], 1)
        self.assertEqual(built["origin"], "files")

    def test_source_is_unset_when_there_is_no_artist_id(self):
        rows = [dict(BEETS_ROWS[0], mb_albumartistid="")]
        built = probe.reference_set_for_albums(rows)
        self.assertNotIn("source", built["releases"][0])
        self.assertNotIn("artist_id", built["releases"][0])

    def test_a_NUMERIC_artist_id_does_not_claim_the_musicbrainz_namespace(self):
        """beets puts a Discogs/Deezer artist id in `mb_albumartistid` for
        albums it imported from those sources. A3 leaves `source` unset for a
        numeric id -- numeric means Deezer OR Discogs and the tag does not say
        which -- while still carrying the id itself (seekr:3681).

        Claiming musicbrainz here is not merely wrong, it is expensive: the
        pilot run sent numeric ids into MusicBrainz url-rel lookups and got
        SourceUnavailable, which would have been tallied as a source outage."""
        rows = [dict(BEETS_ROWS[0], mb_albumartistid="8058039")]
        built = probe.reference_set_for_albums(rows)
        self.assertNotIn("source", built["releases"][0])
        self.assertEqual(built["releases"][0]["artist_id"], "8058039")

    def test_the_mb_id_offered_to_stage1b_is_only_ever_a_real_MBID(self):
        """stage1b follows a PROVED MBID. Handing it a numeric id asks
        MusicBrainz about something that is not one of its identifiers."""
        mbid = probe.mb_artist_id(probe.reference_set_for_albums(BEETS_ROWS))
        self.assertEqual(mbid, MB_ARTIST)
        numeric = probe.reference_set_for_albums(
            [dict(BEETS_ROWS[0], mb_albumartistid="8058039")])
        self.assertIsNone(probe.mb_artist_id(numeric))

    def test_a_catalognum_without_a_label_is_dropped(self):
        """referenceset.normalize drops it: a catalogue number is a key only
        inside the namespace that issued its spelling."""
        rows = [dict(BEETS_ROWS[0], label="")]
        built = probe.reference_set_for_albums(rows)
        self.assertNotIn("catalognum", built["releases"][0])

    def test_the_no_label_placeholder_is_not_a_label(self):
        """beets writes the literal '[no label]' for releases with none.
        The probe does not special-case it -- referenceset.normalize scrubs it
        via _SENTINEL_LABELS and then drops the orphaned catalognum. Pinned
        here because the probe RELIES on that and would otherwise count a
        catno as evidence."""
        rows = [dict(BEETS_ROWS[0], label="[no label]")]
        built = probe.reference_set_for_albums(rows)
        self.assertNotIn("label", built["releases"][0])
        self.assertNotIn("catalognum", built["releases"][0])

    def test_empty_and_whitespace_values_are_dropped_not_sent(self):
        """Absent beats wrong: a sentinel laundered into a real value is the
        kind of agreement that is not agreement."""
        rows = [dict(BEETS_ROWS[0], barcode="   ", isrc="")]
        built = probe.reference_set_for_albums(rows)
        self.assertNotIn("barcode", built["releases"][0])
        self.assertNotIn("isrc", built["releases"][0])

    def test_a_release_with_no_evidence_at_all_is_still_emitted(self):
        """It carries the title, which is what makes it a release the
        corroboration counter can see as distinct."""
        rows = [{"album": "Bare", "year": 2000}]
        built = probe.reference_set_for_albums(rows)
        self.assertEqual(len(built["releases"]), 1)


class TallyTest(unittest.TestCase):
    def test_it_counts_each_verdict_status(self):
        rows = [{"deezer": "proved", "discogs": "provisional"},
                {"deezer": "refused", "discogs": "provisional"},
                {"deezer": "refused", "discogs": "proved"}]
        t = probe.tally(rows, "deezer")
        self.assertEqual(t["proved"], 1)
        self.assertEqual(t["refused"], 2)
        self.assertEqual(t["provisional"], 0)

    def test_shares_are_over_the_artists_actually_asked(self):
        rows = [{"deezer": "proved"}, {"deezer": "refused"}]
        self.assertAlmostEqual(probe.shares(probe.tally(rows, "deezer"))["proved"], 50.0)

    def test_an_empty_sample_yields_no_shares_rather_than_dividing_by_zero(self):
        self.assertEqual(probe.shares(probe.tally([], "deezer")), {})




class RefusalClassifierTest(unittest.TestCase):
    """A refusal is four different findings wearing one status.

    The reason strings are generated by `identityproof.corroborate` itself
    rather than restated here: a classifier pinned against a hand-copied
    string keeps passing after the wording it classifies has moved on, which
    is the drift `matching.py` is this project's standing example of.
    """

    def _candidate(self, artist_id, keys):
        c = identityproof.Candidate(source="deezer", artist_id=artist_id,
                                    stage="stage1")
        for k in keys:
            c.add(k)
        return c

    def test_no_candidate_answered_is_its_own_class(self):
        v = identityproof.corroborate([])
        self.assertEqual(probe.classify_refusal(v.reason).kind, "no_answer")

    def test_a_tie_is_classified_and_both_ids_recovered(self):
        v = identityproof.corroborate([
            self._candidate("111", ["isrc:A"]),
            self._candidate("222", ["isrc:B"]),
        ])
        self.assertEqual(v.status, identityproof.REFUSED)
        got = probe.classify_refusal(v.reason)
        self.assertEqual(got.kind, "tie")
        self.assertEqual(sorted(got.rival_ids), ["111", "222"])

    def test_a_collision_is_classified_and_both_ids_recovered(self):
        v = identityproof.corroborate([
            self._candidate("111", ["isrc:A", "isrc:B"]),
            self._candidate("222", ["isrc:C", "isrc:D"]),
        ])
        self.assertEqual(v.status, identityproof.REFUSED)
        got = probe.classify_refusal(v.reason)
        self.assertEqual(got.kind, "collision")
        self.assertEqual(sorted(got.rival_ids), ["111", "222"])

    def test_the_empty_reference_set_refusal_is_classified(self):
        v = identityproof.refuse("no reference set")
        self.assertEqual(probe.classify_refusal(v.reason).kind,
                         "no_reference_set")

    def test_an_unrecognised_reason_is_surfaced_not_bucketed(self):
        """The one thing a classifier must never do is quietly absorb a
        reason it has never seen. A new refusal path would otherwise be
        counted as an existing one and never noticed."""
        got = probe.classify_refusal("some reason nobody has written yet")
        self.assertEqual(got.kind, "unknown")
        self.assertEqual(got.rival_ids, [])

    def test_a_verdict_that_is_not_a_refusal_has_no_class(self):
        self.assertIsNone(probe.classify_refusal("").kind)


class ResumeTest(unittest.TestCase):
    """A 2.3-hour run that cannot resume is a 2.3-hour run you get one
    attempt at."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = Path(self.dir) / "out.jsonl"

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_it_appends_one_line_per_artist(self):
        probe.append_row(self.path, {"artist": "A"})
        probe.append_row(self.path, {"artist": "B"})
        self.assertEqual(len(self.path.read_text(encoding="utf-8")
                             .strip().splitlines()), 2)

    def test_completed_artists_are_recovered_from_the_file(self):
        probe.append_row(self.path, {"artist": "A"})
        probe.append_row(self.path, {"artist": "Björk"})
        self.assertEqual(probe.already_done(self.path), {"A", "Björk"})

    def test_a_truncated_last_line_does_not_lose_the_whole_file(self):
        """A run killed mid-write leaves a half-written line. Reading it must
        drop that ONE artist, not raise and discard 12,000 good ones."""
        probe.append_row(self.path, {"artist": "A"})
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write('{"artist": "B"')
        self.assertEqual(probe.already_done(self.path), {"A"})

    def test_no_file_yet_is_an_empty_set_not_an_error(self):
        self.assertEqual(probe.already_done(self.path), set())


class ParallelGuardTest(unittest.TestCase):
    """Threads without the proxy are not speed, they are a ban.

    Each lane is throttled at the per-IP floor, so N lanes are only N IPs
    when a connection-bound sticky proxy is actually in front of them. With
    no proxy every lane leaves from the same address and the floor is
    breached N-fold.
    """

    def test_many_workers_without_a_proxy_is_refused(self):
        with self.assertRaises(SystemExit):
            probe.check_parallel_config(workers=15, proxy_url="")

    def test_many_workers_with_a_proxy_is_allowed(self):
        probe.check_parallel_config(workers=15,
                                    proxy_url="http://100.64.10.14:3128")

    def test_a_single_worker_needs_no_proxy(self):
        probe.check_parallel_config(workers=1, proxy_url="")


if __name__ == "__main__":
    unittest.main()
