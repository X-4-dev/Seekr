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
import sys
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
