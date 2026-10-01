"""Tests for collectioninv — the observation half of the collection scan.

Everything here is filesystem-level: no HTTP, no database, no matching. The
tag-parsing tests live alongside in TagReadTest and the parity test that keeps
the local and agent paths honest is InventoryParityTest.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import collectioninv


class _TreeTest(unittest.TestCase):
    """Builds a throwaway album directory. No audio content is needed for the
    filesystem primitives — only the extension and the stat() results matter."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def _write(self, rel: str, data: bytes = b"x") -> Path:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p


class AlbumSignatureTest(_TreeTest):
    def test_a_directory_with_no_audio_has_no_signature(self):
        self._write("Album/cover.jpg")
        self.assertIsNone(collectioninv.album_signature(self.root / "Album"))

    def test_the_signature_counts_audio_and_sums_size(self):
        self._write("Album/01.flac", b"abcd")
        self._write("Album/02.flac", b"ef")
        self._write("Album/cover.jpg", b"ignored-but-large")
        count, total, _mtime = collectioninv.album_signature(self.root / "Album")
        self.assertEqual(count, 2)
        self.assertEqual(total, 6)

    def test_the_signature_recurses_into_disc_subdirectories(self):
        self._write("Album/CD1/01.flac", b"abcd")
        self._write("Album/CD2/01.flac", b"ef")
        count, total, _ = collectioninv.album_signature(self.root / "Album")
        self.assertEqual(count, 2)
        self.assertEqual(total, 6)

    def test_retagging_changes_the_signature(self):
        p = self._write("Album/01.flac", b"abcd")
        before = collectioninv.album_signature(self.root / "Album")
        os.utime(p, (1_600_000_000, 1_600_000_000))
        after = collectioninv.album_signature(self.root / "Album")
        self.assertNotEqual(before, after)


class FirstAudioFileTest(_TreeTest):
    def test_the_first_audio_file_is_the_sorted_first(self):
        self._write("Album/02.flac")
        self._write("Album/01.flac")
        self.assertEqual(
            collectioninv.first_audio_file(self.root / "Album").name, "01.flac")

    def test_non_audio_is_never_the_sample(self):
        self._write("Album/00-cover.jpg")
        self._write("Album/01.flac")
        self.assertEqual(
            collectioninv.first_audio_file(self.root / "Album").name, "01.flac")

    def test_a_directory_with_no_audio_has_no_sample(self):
        self._write("Album/notes.txt")
        self.assertIsNone(collectioninv.first_audio_file(self.root / "Album"))


class ReadAlbumFilesTest(_TreeTest):
    def test_every_file_rides_along_not_only_audio(self):
        self._write("Album/01.flac", b"abcd")
        self._write("Album/cover.jpg", b"jpg")
        rels = [r for r, _s, _m in
                collectioninv.read_album_files(self.root / "Album")]
        self.assertEqual(rels, ["01.flac", "cover.jpg"])

    def test_relpaths_are_posix_and_dir_relative(self):
        self._write("Album/CD1/01.flac", b"abcd")
        rels = [r for r, _s, _m in
                collectioninv.read_album_files(self.root / "Album")]
        self.assertEqual(rels, ["CD1/01.flac"])

    def test_symlinks_are_skipped_so_outside_files_cannot_be_smuggled_in(self):
        outside = self._write("outside.flac", b"secret")
        (self.root / "Album").mkdir()
        try:
            (self.root / "Album" / "link.flac").symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable on this platform")
        rels = [r for r, _s, _m in
                collectioninv.read_album_files(self.root / "Album")]
        self.assertEqual(rels, [])


class ContainsAudioFilesTest(_TreeTest):
    def test_audio_in_a_subdirectory_still_counts(self):
        self._write("Album/CD1/01.flac")
        self.assertTrue(
            collectioninv.contains_audio_files(self.root / "Album"))

    def test_a_folder_of_artwork_holds_no_audio(self):
        self._write("Album/cover.jpg")
        self.assertFalse(
            collectioninv.contains_audio_files(self.root / "Album"))


class WalkAlbumTest(_TreeTest):
    """walk_album is the three primitives above, from ONE traversal.

    The oracle is the three originals themselves, kept for exactly this.
    Equality has to be exact, quirks included: the signature is the key of
    the production incremental cache, so a formula that drifts by one file
    makes the next incremental run re-read the whole collection.
    """

    def _assert_same_as_the_three(self, album: Path) -> None:
        expected = collectioninv.AlbumWalk(
            signature=collectioninv.album_signature(album),
            sample=collectioninv.first_audio_file(album),
            files=collectioninv.read_album_files(album),
        )
        self.assertEqual(collectioninv.walk_album(album), expected)

    def _symlink(self, link: Path, target: Path, *, is_dir=False) -> None:
        try:
            link.symlink_to(target, target_is_directory=is_dir)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable on this platform")

    def test_a_flat_album_with_artwork_and_notes(self):
        for name in ("01.flac", "02.flac", "03.flac"):
            self._write(f"Album/{name}", b"audio" * 10)
        self._write("Album/cover.jpg", b"img")
        self._write("Album/info.nfo", b"nfo")
        self._assert_same_as_the_three(self.root / "Album")

    def test_a_multi_disc_rip_has_no_top_level_sample(self):
        self._write("Album/CD1/01.flac")
        self._write("Album/CD2/01.flac", b"xy")
        walk = collectioninv.walk_album(self.root / "Album")
        self.assertIsNone(walk.sample)
        self.assertEqual(walk.signature[0], 2)
        self._assert_same_as_the_three(self.root / "Album")

    def test_mixed_case_extensions_and_non_audio_sorting_first(self):
        self._write("Album/00.txt")
        self._write("Album/01.FLAC")
        self._write("Album/02.mp3")
        self._assert_same_as_the_three(self.root / "Album")

    def test_no_audio_means_no_signature_and_no_sample(self):
        self._write("Album/cover.jpg")
        walk = collectioninv.walk_album(self.root / "Album")
        self.assertIsNone(walk.signature)
        self.assertIsNone(walk.sample)
        self._assert_same_as_the_three(self.root / "Album")

    def test_dotfiles_are_seen_exactly_as_the_originals_see_them(self):
        self._write("Album/.hidden.flac")
        self._write("Album/01.flac")
        self._write("Album/.meta/notes.txt")
        self._assert_same_as_the_three(self.root / "Album")

    def test_a_missing_directory_is_empty_not_a_crash(self):
        self._assert_same_as_the_three(self.root / "Nope")

    def test_a_symlinked_audio_file_counts_but_is_not_in_the_manifest(self):
        outside = self._write("outside.flac", b"secret!")
        self._write("Album/02.flac")
        (self.root / "Album" / "01.flac").parent.mkdir(exist_ok=True)
        self._symlink(self.root / "Album" / "01.flac", outside)
        walk = collectioninv.walk_album(self.root / "Album")
        self.assertEqual(walk.signature[0], 2)
        self.assertEqual([r for r, _s, _m in walk.files], ["02.flac"])
        self._assert_same_as_the_three(self.root / "Album")

    def test_a_symlinked_directory_is_treated_as_the_originals_treat_it(self):
        self._write("elsewhere/01.flac")
        self._write("Album/02.flac")
        self._symlink(self.root / "Album" / "CD9", self.root / "elsewhere",
                      is_dir=True)
        self._assert_same_as_the_three(self.root / "Album")

    def test_deep_nesting_does_not_exhaust_the_stack(self):
        """The oracles walk with an explicit stack; so must this. A
        RecursionError is not an OSError, so it would escape every handler
        and fail the whole artist folder on every scan."""
        import inspect
        import sys
        depth = 60   # shallow enough for Windows MAX_PATH
        self._write("Album/" + "d/" * depth + "01.flac")
        limit = sys.getrecursionlimit()
        sys.setrecursionlimit(len(inspect.stack()) + depth // 2)
        try:
            walk = collectioninv.walk_album(self.root / "Album")
        finally:
            sys.setrecursionlimit(limit)
        self.assertEqual(walk.signature[0], 1)
        self._assert_same_as_the_three(self.root / "Album")

    def test_a_dangling_symlink_is_skipped(self):
        self._write("Album/01.flac")
        self._symlink(self.root / "Album" / "02.flac",
                      self.root / "gone.flac")
        self._assert_same_as_the_three(self.root / "Album")



# ---------------------------------------------------------------------------
# Audio fixtures.
#
# Both were validated in tests/test_cli_helpers.py against the real readers and
# are carried here rather than imported, because that file is deleted when the
# CLI goes. Real files, not fakes: the fakes in this repo have twice verified an
# assumption instead of the code, and "how does a Vorbis comment come back" is
# exactly the kind of question a fake answers with whatever the author believed.
# ---------------------------------------------------------------------------

#: A real, syncable MP3: MPEG-1 Layer III, 128 kbps, 44.1 kHz, no padding gives
#: 417-byte frames, and mutagen needs several CONSECUTIVE valid frames before it
#: will report a duration. A lone header followed by zeros raises
#: HeaderNotFoundError -- and since duration is read from the decoded audio
#: header rather than a tag, a fixture that cannot be decoded silently tests
#: nothing.
_MP3_FRAME = b"\xff\xfb\x90\x00" + b"\x00" * 413
_SILENT_MP3 = _MP3_FRAME * 40      # ~1.04 s


def _minimal_flac_bytes() -> bytes:
    """A 42-byte FLAC: the "fLaC" marker plus a last-block STREAMINFO.

    It decodes to NO audio, so `info.length` is 0. That is fine for tag tests
    and fatal for track-signal tests, which require a real duration — those use
    the MP3 above."""
    import struct
    si = bytearray(34)
    struct.pack_into(">HH", si, 0, 4096, 4096)      # min/max blocksize
    rate, channels, bps, total_samples = 44100, 2, 16, 0
    packed = ((rate << 44) | ((channels - 1) << 41)
              | ((bps - 1) << 36) | total_samples)
    si[10:18] = packed.to_bytes(8, "big")
    return b"fLaC" + bytes([0x80]) + (34).to_bytes(3, "big") + bytes(si)


class TagReadTest(_TreeTest):
    """read_file_tags, on both tag layers it has to serve."""

    def setUp(self):
        super().setUp()
        self.ID3, self.NoHeader, _tqdm, self.MutagenFile = \
            collectioninv.require_deps()

    def _flac(self, rel: str, **tags) -> Path:
        from mutagen.flac import FLAC
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(_minimal_flac_bytes())
        handle = FLAC(str(p))
        for k, v in tags.items():
            handle[k] = v
        handle.save()
        return p

    def _mp3(self, rel: str, title: str = "") -> Path:
        from mutagen.id3 import ID3, TIT2
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(_SILENT_MP3)
        if title:
            tags = ID3()
            tags.add(TIT2(encoding=3, text=[title]))
            tags.save(str(p))
        return p

    def _tags(self, path):
        return collectioninv.read_file_tags(
            path, self.ID3, self.NoHeader, self.MutagenFile)

    def test_release_keys_come_from_vorbis_when_there_is_no_id3(self):
        """The deliberately-preserved quirk: release keys (and only release
        keys) get a second look at the Vorbis comments when the ID3 frames
        carry none. Dropping it would be a silent regression in the reference
        sets rather than a speed-up."""
        p = self._flac("a.flac", barcode=["0123456789012"])
        self.assertEqual(self._tags(p).release_keys.get("barcode"),
                         "0123456789012")

    def test_a_compilation_flag_is_read(self):
        p = self._flac("a.flac", compilation=["1"])
        self.assertTrue(self._tags(p).is_compilation)

    def test_beets_writes_compilation_zero_and_that_is_not_a_compilation(self):
        """A truthiness check here would mark every beets-tagged FLAC a
        compilation and skip the entire album."""
        p = self._flac("a.flac", compilation=["0"])
        self.assertFalse(self._tags(p).is_compilation)

    def test_genres_split_on_the_comma_vorbis_uses(self):
        """Measured on a real beets-tagged FLAC: genre=['Dance, Électronique'].
        Without the comma split the pair arrives as one invented genre that
        matches nothing."""
        p = self._flac("a.flac", genre=["Dance, Électronique"])
        self.assertEqual(self._tags(p).genres, ["Dance", "Électronique"])

    def test_beets_empty_strings_are_not_read_as_keys(self):
        """beets writes the full field set on every file, so a FLAC it tagged
        carries barcode=[''] whether or not it knows one."""
        p = self._flac("a.flac", barcode=[""], isrc=[""])
        keys = self._tags(p).release_keys
        self.assertIsNone(keys.get("barcode"))
        self.assertIsNone(keys.get("isrc"))

    def test_the_release_group_id_is_read_from_vorbis(self):
        p = self._flac("a.flac",
                       musicbrainz_releasegroupid=["11111111-2222-3333-4444-555555555555"])
        self.assertEqual(self._tags(p).mb_release_group_ids,
                         ["11111111-2222-3333-4444-555555555555"])

    def test_a_file_with_no_tags_at_all_yields_empty_answers(self):
        p = self._flac("a.flac")
        tags = self._tags(p)
        self.assertEqual(tags.genres, [])
        self.assertEqual(tags.artist_ids, [])
        self.assertFalse(tags.is_compilation)


class TrackSignalTest(_TreeTest):
    """read_track_signal. Uses the MP3 fixture because duration comes from the
    decoded audio header, and the minimal FLAC decodes to no audio at all."""

    def setUp(self):
        super().setUp()
        _i, _n, _t, self.MutagenFile = collectioninv.require_deps()

    def _mp3(self, rel: str, title: str = "") -> Path:
        from mutagen.id3 import ID3, TIT2
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(_SILENT_MP3)
        if title:
            tags = ID3()
            tags.add(TIT2(encoding=3, text=[title]))
            tags.save(str(p))
        return p

    def test_titles_and_durations_come_back_paired(self):
        self._mp3("Album/01.mp3", "One")
        self._mp3("Album/02.mp3", "Two")
        titles, durations = collectioninv.read_track_signal(
            self.root / "Album", self.MutagenFile)
        self.assertEqual(titles, ["One", "Two"])
        self.assertEqual(len(durations), 2)
        self.assertTrue(all(d > 0 for d in durations))

    def test_a_track_with_no_title_contributes_no_pair(self):
        """Returned as a pair or not at all: the bridge matches them together,
        and a list that does not line up is worse than no list."""
        self._mp3("Album/01.mp3", "One")
        self._mp3("Album/02.mp3")
        titles, durations = collectioninv.read_track_signal(
            self.root / "Album", self.MutagenFile)
        self.assertEqual(titles, ["One"])
        self.assertEqual(len(titles), len(durations))

    def test_the_read_is_capped(self):
        for i in range(30):
            self._mp3(f"Album/{i:02d}.mp3", f"T{i}")
        titles, _ = collectioninv.read_track_signal(
            self.root / "Album", self.MutagenFile,
            max_files=collectioninv.TRACK_SIGNAL_FILE_CAP)
        self.assertEqual(len(titles), collectioninv.TRACK_SIGNAL_FILE_CAP)

    def test_no_mutagen_degrades_to_empty_rather_than_raising(self):
        self._mp3("Album/01.mp3", "One")
        self.assertEqual(
            collectioninv.read_track_signal(self.root / "Album", None),
            ([], []))

class InventoryTest(_TreeTest):
    def test_a_year_in_the_folder_name_is_split_out(self):
        self._write("Artist/Album (1997)/01.flac")
        inv = collectioninv.inventory_for_artist_dir(self.root, "Artist")
        self.assertEqual(inv.albums[0].title, "Album")
        self.assertEqual(inv.albums[0].year, 1997)

    def test_a_folder_without_a_year_keeps_its_whole_name(self):
        self._write("Artist/Album/01.flac")
        inv = collectioninv.inventory_for_artist_dir(self.root, "Artist")
        self.assertEqual(inv.albums[0].title, "Album")
        self.assertIsNone(inv.albums[0].year)

    def test_a_folder_with_no_audio_is_not_an_album(self):
        self._write("Artist/Scans/cover.jpg")
        inv = collectioninv.inventory_for_artist_dir(self.root, "Artist")
        self.assertEqual(inv.albums, [])

    def test_a_multi_disc_rip_is_one_album(self):
        self._write("Artist/Album/CD1/01.flac")
        self._write("Artist/Album/CD2/01.flac")
        inv = collectioninv.inventory_for_artist_dir(self.root, "Artist")
        self.assertEqual(len(inv.albums), 1)
        self.assertEqual(inv.albums[0].signature[0], 2)

    def test_reldir_is_collection_relative_and_posix(self):
        self._write("Artist/Album/01.flac")
        inv = collectioninv.inventory_for_artist_dir(self.root, "Artist")
        self.assertEqual(inv.albums[0].reldir, "Artist/Album")

    def test_the_files_manifest_rides_along(self):
        self._write("Artist/Album/01.flac", b"abcd")
        self._write("Artist/Album/cover.jpg", b"jpg")
        inv = collectioninv.inventory_for_artist_dir(self.root, "Artist")
        self.assertEqual([f[0] for f in inv.albums[0].files],
                         ["01.flac", "cover.jpg"])

    def test_a_missing_artist_dir_is_an_empty_inventory_not_a_crash(self):
        """The backend decides whether "missing" is an error; this is the
        observer, and it reports what it can see."""
        inv = collectioninv.inventory_for_artist_dir(self.root, "Nobody")
        self.assertEqual(inv.albums, [])

    def test_artist_dirs_skips_dotfiles_and_files(self):
        self._write("Artist/Album/01.flac")
        self._write("loose.flac")
        (self.root / ".hidden").mkdir()
        self.assertEqual(collectioninv.list_artist_dirs(self.root), ["Artist"])

    def test_artist_dirs_of_a_missing_root_is_empty(self):
        self.assertEqual(
            collectioninv.list_artist_dirs(self.root / "nope"), [])

    def test_json_round_trips_without_loss(self):
        import json
        self._write("Artist/Album (1997)/01.flac")
        inv = collectioninv.inventory_for_artist_dir(self.root, "Artist")
        back = collectioninv.inventory_from_json(
            json.loads(json.dumps(collectioninv.inventory_to_json(inv))))
        self.assertEqual(back, inv)

    def test_the_signature_survives_json_as_a_tuple_not_a_list(self):
        """A list-vs-tuple mismatch here would compare unequal against the
        cached signature on every remote scan, so --incremental would silently
        never skip anything."""
        import json
        self._write("Artist/Album/01.flac")
        inv = collectioninv.inventory_for_artist_dir(self.root, "Artist")
        back = collectioninv.inventory_from_json(
            json.loads(json.dumps(collectioninv.inventory_to_json(inv))))
        self.assertIsInstance(back.albums[0].signature, tuple)

    def test_manifest_entries_survive_json_as_tuples(self):
        """storage._walk hands Member tuples around; a list here would work
        until something unpacked it positionally in a comprehension."""
        import json
        self._write("Artist/Album/01.flac", b"abcd")
        inv = collectioninv.inventory_for_artist_dir(self.root, "Artist")
        back = collectioninv.inventory_from_json(
            json.loads(json.dumps(collectioninv.inventory_to_json(inv))))
        self.assertIsInstance(back.albums[0].files[0], tuple)

    def test_the_payload_carries_the_version(self):
        self._write("Artist/Album/01.flac")
        inv = collectioninv.inventory_for_artist_dir(self.root, "Artist")
        self.assertEqual(collectioninv.inventory_to_json(inv)["version"],
                         collectioninv.INVENTORY_VERSION)


class YearDirRegexTest(unittest.TestCase):
    """collectioninv duplicates matching.YEAR_DIR_RE and must not drift from it.

    The duplication is deliberate: this module is copied into the
    collection-agent image, which has no reason to carry the server's matcher.
    But the two sides split the SAME folder names into title and year, and a
    divergence would mean the agent reported a title the server would never
    have parsed -- which reads downstream as an album that simply does not
    match anything, with no error anywhere.

    This is the one place the deprecation reintroduces a copy, so it is the one
    place that needs a guard pointing at it.
    """

    def test_the_pattern_is_identical_to_the_servers(self):
        import matching
        self.assertEqual(collectioninv.YEAR_DIR_RE.pattern,
                         matching.YEAR_DIR_RE.pattern)

    def test_both_split_the_same_folder_names_the_same_way(self):
        import matching
        for name in (
            "Album (1997)",
            "Album",
            "Album (1997) ",
            "Kid A (2000)",
            "Album (Deluxe Edition) (2011)",
            "1999 (1982)",
            "Album (19970)",       # five digits: not a year
            "Album (97)",          # two digits: not a year
            "(2001)",              # year only, empty title
        ):
            with self.subTest(name=name):
                mine = collectioninv.YEAR_DIR_RE.match(name)
                theirs = matching.YEAR_DIR_RE.match(name)
                self.assertEqual(mine is None, theirs is None)
                if mine is not None:
                    self.assertEqual(mine.groups(), theirs.groups())


class TrackSignalFlagTest(unittest.TestCase):
    """`with_track_signal=False` is the scan's main-pass setting, and it is 87%
    of the cost of reading a folder (measured 2026-09-10 on the production
    collection: 78.5s of 91.4s). What it must NOT do is change anything else
    the inventory reports.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        album = self.root / "Aphex Twin" / "Drukqs (2001)"
        album.mkdir(parents=True)
        for n in range(3):
            (album / f"{n + 1:02d}.mp3").write_bytes(
                b"\xff\xfb\x90\x00" + b"\x00" * 500)

    def test_off_yields_no_titles_or_durations(self):
        inv = collectioninv.inventory_for_artist_dir(
            self.root, "Aphex Twin", with_track_signal=False)
        self.assertEqual(inv.albums[0].track_titles, [])
        self.assertEqual(inv.albums[0].track_durations, [])

    def test_off_does_not_open_the_tracks(self):
        """The point of the flag. Asserting the absence of the RESULT would
        also pass if the files were read and the answer discarded, which is
        exactly the bug it exists to avoid."""
        opened = []
        real = collectioninv.read_track_signal

        def _spy(*a, **kw):
            opened.append(a[0])
            return real(*a, **kw)

        with patch.object(collectioninv, "read_track_signal", _spy):
            collectioninv.inventory_for_artist_dir(
                self.root, "Aphex Twin", with_track_signal=False)
            self.assertEqual(opened, [])
            collectioninv.inventory_for_artist_dir(
                self.root, "Aphex Twin", with_track_signal=True)
            self.assertEqual(len(opened), 1)

    def test_everything_else_is_identical_either_way(self):
        """Signature, tags, title, year and the file manifest all come from
        different reads; suppressing one must not perturb them."""
        with_signal = collectioninv.inventory_for_artist_dir(
            self.root, "Aphex Twin", with_track_signal=True)
        without = collectioninv.inventory_for_artist_dir(
            self.root, "Aphex Twin", with_track_signal=False)
        for a, b in zip(with_signal.albums, without.albums):
            self.assertEqual(a.title, b.title)
            self.assertEqual(a.year, b.year)
            self.assertEqual(a.reldir, b.reldir)
            self.assertEqual(a.signature, b.signature)
            self.assertEqual(a.files, b.files)
            self.assertEqual(a.artist_ids, b.artist_ids)

    def test_on_is_the_default_so_an_unaware_caller_loses_nothing(self):
        default = collectioninv.inventory_for_artist_dir(
            self.root, "Aphex Twin")
        explicit = collectioninv.inventory_for_artist_dir(
            self.root, "Aphex Twin", with_track_signal=True)
        self.assertEqual(default.albums[0].track_titles,
                         explicit.albums[0].track_titles)


class _StubMutagen:
    """Stands in for mutagen's format-sniffing loader.

    The real one needs genuine audio bytes; these tests are about the walk,
    the field extraction and the failure handling, none of which care what
    decoded the file.
    """

    def __init__(self, tags=("default",), length=240.0, raise_on=None):
        if tags == ("default",):
            tags = {"title": ["T"], "artist": ["A"]}
        self._tags = tags
        self._length = length
        self._raise_on = raise_on

    def __call__(self, path):
        if self._raise_on and str(path).endswith(self._raise_on):
            raise OSError("unreadable")
        return SimpleNamespace(
            tags=self._tags,
            info=SimpleNamespace(length=self._length),
        )


class ReadTrackTagsTest(_TreeTest):
    """read_track_tags — the index parser.

    Distinct from read_track_signal, which cannot be reused: it returns two
    parallel lists (nothing can be keyed back to a file), drops any file
    without both a title and a duration, does not recurse into disc
    subfolders, and is called with TRACK_SIGNAL_FILE_CAP=24.
    """

    def test_the_relpaths_match_read_album_files_exactly(self):
        # THE join key. album_track_tags rows are useless if this drifts.
        self._write("Album/01.flac")
        self._write("Album/CD2/02.flac")
        self._write("Album/cover.jpg")
        album = self.root / "Album"
        tags = collectioninv.read_track_tags(album, _StubMutagen())
        files = collectioninv.read_album_files(album)
        audio = {r for r, _s, _m in files
                 if r.rsplit(".", 1)[-1].lower() in ("flac", "mp3")}
        self.assertEqual({t[0] for t in tags}, audio)

    def test_it_recurses_into_disc_subdirectories(self):
        self._write("Album/CD1/01.flac")
        self._write("Album/CD2/01.flac")
        tags = collectioninv.read_track_tags(self.root / "Album",
                                             _StubMutagen())
        self.assertEqual([t[0] for t in tags], ["CD1/01.flac", "CD2/01.flac"])

    def test_it_is_sorted_by_relpath(self):
        self._write("Album/10.flac")
        self._write("Album/02.flac")
        tags = collectioninv.read_track_tags(self.root / "Album",
                                             _StubMutagen())
        self.assertEqual([t[0] for t in tags], ["02.flac", "10.flac"])

    def test_non_audio_is_not_indexed(self):
        self._write("Album/01.flac")
        self._write("Album/cover.jpg")
        self._write("Album/rip.log")
        tags = collectioninv.read_track_tags(self.root / "Album",
                                             _StubMutagen())
        self.assertEqual([t[0] for t in tags], ["01.flac"])

    def test_a_file_with_no_tags_is_kept_with_nulls(self):
        # read_track_signal drops these; an index must not, or the file
        # becomes unplayable from the player's queue.
        self._write("Album/01.flac")
        tags = collectioninv.read_track_tags(
            self.root / "Album", _StubMutagen(tags=None, length=0))
        self.assertEqual(len(tags), 1)
        rel, title, artist, disc, no, dur = tags[0]
        self.assertEqual(rel, "01.flac")
        self.assertIsNone(title)
        self.assertIsNone(artist)
        self.assertIsNone(dur)

    def test_a_zero_length_header_reads_as_none_not_zero(self):
        self._write("Album/01.flac")
        tags = collectioninv.read_track_tags(
            self.root / "Album", _StubMutagen(length=0))
        self.assertIsNone(tags[0][5])

    def test_it_reads_title_artist_disc_and_track_number(self):
        self._write("Album/01.flac")
        tags = collectioninv.read_track_tags(
            self.root / "Album",
            _StubMutagen(tags={"title": ["Creep"], "artist": ["Radiohead"],
                               "discnumber": ["1"], "tracknumber": ["3/12"]},
                         length=238.6))
        rel, title, artist, disc, no, dur = tags[0]
        self.assertEqual(title, "Creep")
        self.assertEqual(artist, "Radiohead")
        self.assertEqual(disc, 1)
        self.assertEqual(no, 3)        # "3/12" -> 3
        self.assertEqual(dur, 239)     # rounded from the decoded header

    def test_it_is_uncapped_by_default(self):
        # TRACK_SIGNAL_FILE_CAP is 24 and read_track_signal is called with it.
        # Inheriting that here would silently lose every track past the 24th.
        for i in range(1, 31):
            self._write(f"Album/{i:02d}.flac")
        tags = collectioninv.read_track_tags(self.root / "Album",
                                             _StubMutagen())
        self.assertEqual(len(tags), 30)

    def test_max_files_caps_when_a_caller_asks(self):
        for i in range(1, 11):
            self._write(f"Album/{i:02d}.flac")
        tags = collectioninv.read_track_tags(self.root / "Album",
                                             _StubMutagen(), max_files=4)
        self.assertEqual(len(tags), 4)

    def test_an_unreadable_file_is_skipped_not_fatal(self):
        self._write("Album/01.flac")
        self._write("Album/02.flac")
        tags = collectioninv.read_track_tags(
            self.root / "Album", _StubMutagen(raise_on="02.flac"))
        self.assertEqual([t[0] for t in tags], ["01.flac"])

    def test_no_mutagen_means_no_index_rather_than_a_crash(self):
        self._write("Album/01.flac")
        self.assertEqual(
            collectioninv.read_track_tags(self.root / "Album", None), [])


class InventoryTrackTagsTest(_TreeTest):
    def test_the_tags_have_their_own_flag_not_the_signals(self):
        """Both reads open and decode every audio file, so one shared flag
        meant an indexing read parsed each file TWICE — and made the
        artist-add path, which always wants the signal, pay for an index
        nobody asked it for."""
        self._write("Radiohead/Kid A/01.flac")
        with patch.object(collectioninv, "require_deps",
                          return_value=(None, None, None, _StubMutagen())):
            signal_only = collectioninv.inventory_for_artist_dir(
                self.root, "Radiohead",
                with_track_signal=True, with_track_tags=False)
            tags_only = collectioninv.inventory_for_artist_dir(
                self.root, "Radiohead",
                with_track_signal=False, with_track_tags=True)
        self.assertEqual(signal_only.albums[0].track_tags, [])
        self.assertTrue(signal_only.albums[0].track_titles)
        self.assertEqual(len(tags_only.albums[0].track_tags), 1)
        self.assertEqual(tags_only.albums[0].track_tags[0][0], "01.flac")
        self.assertEqual(tags_only.albums[0].track_titles, [])

    def test_tags_default_to_off_so_no_caller_pays_for_them_by_accident(self):
        self._write("Radiohead/Kid A/01.flac")
        with patch.object(collectioninv, "require_deps",
                          return_value=(None, None, None, _StubMutagen())):
            inv = collectioninv.inventory_for_artist_dir(
                self.root, "Radiohead", with_track_signal=True)
        self.assertEqual(inv.albums[0].track_tags, [])

    def test_the_tags_are_uncapped_while_the_signal_stays_capped(self):
        # inventory_for_artist_dir passes TRACK_SIGNAL_FILE_CAP to
        # read_track_signal. The index must not inherit it.
        for i in range(1, 31):
            self._write(f"Radiohead/Kid A/{i:02d}.flac")
        with patch.object(collectioninv, "require_deps",
                          return_value=(None, None, None, _StubMutagen())):
            inv = collectioninv.inventory_for_artist_dir(
                self.root, "Radiohead",
                with_track_signal=True, with_track_tags=True)
        self.assertEqual(len(inv.albums[0].track_tags), 30)
        self.assertEqual(len(inv.albums[0].track_titles),
                         collectioninv.TRACK_SIGNAL_FILE_CAP)

    def test_an_album_at_its_known_signature_is_not_tag_read(self):
        """The whole cost of an incremental indexing scan. The signature
        filter used to run AFTER this read, so every unchanged album in the
        collection was parsed file by file and its tags thrown away."""
        self._write("Radiohead/Kid A/01.flac")
        self._write("Radiohead/Amnesiac/01.flac")
        kid_a = collectioninv.album_signature(self.root / "Radiohead/Kid A")
        with patch.object(collectioninv, "require_deps",
                          return_value=(None, None, None, _StubMutagen())):
            inv = collectioninv.inventory_for_artist_dir(
                self.root, "Radiohead", with_track_signal=False,
                with_track_tags=True,
                known_signatures={"Radiohead/Kid A": kid_a})
        by_title = {a.title: a for a in inv.albums}
        self.assertEqual(by_title["Kid A"].track_tags, [])
        self.assertEqual(len(by_title["Amnesiac"].track_tags), 1)
        # The known album is a STUB now: its signature, which is what the
        # scan's own filter reads, and nothing else. It used to carry its
        # manifest too, shipped for nothing -- the scan drops the album
        # before reading any field (see UnchangedStubTest).
        self.assertEqual(by_title["Kid A"].signature, kid_a)
        self.assertTrue(by_title["Kid A"].unchanged)
        self.assertEqual(by_title["Kid A"].files, [])

    def test_an_album_whose_signature_moved_is_tag_read(self):
        self._write("Radiohead/Kid A/01.flac")
        with patch.object(collectioninv, "require_deps",
                          return_value=(None, None, None, _StubMutagen())):
            inv = collectioninv.inventory_for_artist_dir(
                self.root, "Radiohead", with_track_signal=False,
                with_track_tags=True,
                known_signatures={"Radiohead/Kid A": (1, 999, 0)})
        self.assertEqual(len(inv.albums[0].track_tags), 1)

    def test_a_known_signature_as_a_json_list_still_matches(self):
        """Over the agent's wire a signature is a JSON array, not a tuple.
        A tuple-vs-list mismatch would silently re-read everything."""
        self._write("Radiohead/Kid A/01.flac")
        sig = collectioninv.album_signature(self.root / "Radiohead/Kid A")
        with patch.object(collectioninv, "require_deps",
                          return_value=(None, None, None, _StubMutagen())):
            inv = collectioninv.inventory_for_artist_dir(
                self.root, "Radiohead", with_track_signal=False,
                with_track_tags=True,
                known_signatures={"Radiohead/Kid A": list(sig)})
        self.assertEqual(inv.albums[0].track_tags, [])

    def test_the_tags_survive_the_agent_json_round_trip(self):
        self._write("Radiohead/Kid A/01.flac")
        with patch.object(collectioninv, "require_deps",
                          return_value=(None, None, None, _StubMutagen())):
            inv = collectioninv.inventory_for_artist_dir(
                self.root, "Radiohead", with_track_tags=True)
        back = collectioninv.inventory_from_json(
            collectioninv.inventory_to_json(inv))
        self.assertEqual(back.albums[0].track_tags, inv.albums[0].track_tags)

    def test_each_tag_row_returns_as_a_tuple_not_a_list(self):
        # Same rule the manifest entries follow: callers unpack positionally
        # and a list would still unpack, but the two halves must agree so a
        # remote inventory is indistinguishable from a local one.
        self._write("Radiohead/Kid A/01.flac")
        with patch.object(collectioninv, "require_deps",
                          return_value=(None, None, None, _StubMutagen())):
            inv = collectioninv.inventory_for_artist_dir(
                self.root, "Radiohead", with_track_tags=True)
        back = collectioninv.inventory_from_json(
            collectioninv.inventory_to_json(inv))
        self.assertIsInstance(back.albums[0].track_tags[0], tuple)

    def test_an_old_payload_without_track_tags_reads_as_empty(self):
        back = collectioninv.inventory_from_json({
            "version": 1, "reldir": "A", "name": "A",
            "albums": [{"title": "X", "year": None, "reldir": "A/X"}],
        })
        self.assertEqual(back.albums[0].track_tags, [])

    def test_the_inventory_version_was_bumped(self):
        # Still 2 after the unchanged-album stub, deliberately: the server
        # refuses ANY version mismatch, so a bump would force both images
        # to deploy in lock step, and the stub needs none -- see
        # UnchangedStubTest.test_a_stub_carries_every_key_an_older_server_requires.
        self.assertEqual(collectioninv.INVENTORY_VERSION, 2)


class UnchangedStubTest(_TreeTest):
    """An album at its known signature comes back as a stub.

    The server drops such an album before reading any field of it, so
    everything but the signature was work thrown away: the sample-file tag
    read (57ms of the ~68ms per album measured 2026-09-10) and the manifest,
    which was most of the payload.
    """

    def _fake_tags(self):
        calls: list = []

        def fake(path, *_args, **_kw):
            calls.append(Path(path).parent.name)
            return collectioninv.FileTags(
                artist_ids=["aid"], mb_release_group_ids=["rg"],
                tag_album_ids=["alb"], genres=["Rock"], is_compilation=True,
                release_keys={"barcode": "1", "catalognum": "C",
                              "label": "L", "isrc": "I"})
        return calls, fake

    def _inventory(self, known, calls_fake=None):
        calls, fake = calls_fake or self._fake_tags()
        with patch.object(collectioninv, "require_deps",
                          return_value=(None, None, None, _StubMutagen())), \
                patch.object(collectioninv, "read_file_tags", fake):
            inv = collectioninv.inventory_for_artist_dir(
                self.root, "Radiohead", with_track_signal=False,
                with_track_tags=True, known_signatures=known)
        return {a.title: a for a in inv.albums}, calls, inv

    def _two_albums(self):
        self._write("Radiohead/Kid A (2000)/01.flac")
        self._write("Radiohead/Kid A (2000)/cover.jpg")
        self._write("Radiohead/Amnesiac (2001)/01.flac")
        return collectioninv.album_signature(
            self.root / "Radiohead/Kid A (2000)")

    def test_a_known_album_is_a_stub_with_identity_and_nothing_else(self):
        sig = self._two_albums()
        albums, _calls, _inv = self._inventory(
            {"Radiohead/Kid A (2000)": sig})
        stub = albums["Kid A"]
        self.assertTrue(stub.unchanged)
        self.assertEqual((stub.title, stub.year, stub.reldir, stub.signature),
                         ("Kid A", 2000, "Radiohead/Kid A (2000)", sig))
        for empty in ("files", "artist_ids", "genres", "mb_release_group_ids",
                      "tag_album_ids", "track_tags", "track_titles",
                      "track_durations"):
            self.assertEqual(getattr(stub, empty), [], empty)
        for none in ("barcode", "catalognum", "label", "isrc"):
            self.assertIsNone(getattr(stub, none), none)
        self.assertFalse(stub.is_compilation)

    def test_the_sample_file_is_not_read_for_a_known_album(self):
        sig = self._two_albums()
        _albums, calls, _inv = self._inventory(
            {"Radiohead/Kid A (2000)": sig})
        self.assertEqual(calls, ["Amnesiac (2001)"])

    def test_a_changed_sibling_is_fully_observed(self):
        sig = self._two_albums()
        albums, _calls, _inv = self._inventory(
            {"Radiohead/Kid A (2000)": sig})
        full = albums["Amnesiac"]
        self.assertFalse(full.unchanged)
        self.assertTrue(full.files)
        self.assertEqual(full.artist_ids, ["aid"])
        self.assertEqual(full.barcode, "1")
        self.assertEqual(len(full.track_tags), 1)

    def test_a_moved_signature_is_not_a_stub(self):
        self._two_albums()
        albums, calls, _inv = self._inventory(
            {"Radiohead/Kid A (2000)": (1, 999, 0)})
        self.assertFalse(albums["Kid A"].unchanged)
        self.assertIn("Kid A (2000)", calls)

    def test_a_known_signature_as_a_json_list_still_makes_a_stub(self):
        sig = self._two_albums()
        albums, _calls, _inv = self._inventory(
            {"Radiohead/Kid A (2000)": list(sig)})
        self.assertTrue(albums["Kid A"].unchanged)

    def test_a_full_scan_sends_no_cache_and_gets_no_stubs(self):
        self._two_albums()
        albums, calls, _inv = self._inventory(None)
        self.assertFalse(any(a.unchanged for a in albums.values()))
        self.assertEqual(len(calls), 2)

    def test_the_flag_survives_the_agent_json_round_trip(self):
        sig = self._two_albums()
        _albums, _calls, inv = self._inventory(
            {"Radiohead/Kid A (2000)": sig})
        back = {a.title: a for a in collectioninv.inventory_from_json(
            collectioninv.inventory_to_json(inv)).albums}
        self.assertTrue(back["Kid A"].unchanged)
        self.assertFalse(back["Amnesiac"].unchanged)
        self.assertIsInstance(back["Kid A"].signature, tuple)
        self.assertEqual(back["Kid A"].signature, sig)

    def test_a_stub_ships_only_its_identity(self):
        """Every empty key a stub carried cost ~400 bytes per album on the
        wire for nothing. The deserialiser .get()s all of them -- an older
        server's too -- so a stub ships only what it has."""
        sig = self._two_albums()
        _albums, _calls, inv = self._inventory(
            {"Radiohead/Kid A (2000)": sig})
        payload = collectioninv.inventory_to_json(inv)
        stub = next(a for a in payload["albums"] if a.get("unchanged"))
        self.assertEqual(set(stub),
                         {"title", "year", "reldir", "signature", "unchanged"})
        back = collectioninv.inventory_from_json(payload)
        restored = next(a for a in back.albums if a.unchanged)
        expected = next(a for a in inv.albums if a.unchanged)
        self.assertEqual(restored, expected)

    def test_an_old_payload_without_the_flag_is_not_a_stub(self):
        back = collectioninv.inventory_from_json({
            "version": 2, "reldir": "A", "name": "A",
            "albums": [{"title": "X", "year": None, "reldir": "A/X",
                        "signature": [1, 2, 3]}],
        })
        self.assertFalse(back.albums[0].unchanged)

    def test_a_stub_carries_every_key_an_older_server_requires(self):
        """An older server -- one without this change -- must survive a new
        agent: inventory_from_json indexes `title` and `reldir` with [] and
        .get()s the rest, and the version must still match exactly."""
        sig = self._two_albums()
        _albums, _calls, inv = self._inventory(
            {"Radiohead/Kid A (2000)": sig})
        payload = collectioninv.inventory_to_json(inv)
        self.assertEqual(payload["version"], 2)
        stub = next(a for a in payload["albums"] if a["unchanged"])
        self.assertEqual(stub["title"], "Kid A")
        self.assertEqual(stub["reldir"], "Radiohead/Kid A (2000)")
        self.assertEqual(stub["signature"], list(sig))


if __name__ == "__main__":
    unittest.main()
