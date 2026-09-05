"""Smoke tests for inline helpers in the `seekr` CLI script.

The CLI is a single executable file (no .py extension), so we load
it via importlib.util.spec_from_loader with an explicit SourceFileLoader.
Once loaded, the helpers are plain Python and testable like any module."""

from __future__ import annotations

import importlib.util
import logging
import os
import sys
import tempfile
import threading
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_seekr_cli():
    """Load the `seekr` script as a module and return it.

    Cached on the module-level singleton so the file is parsed once
    per test process.
    """
    cached = sys.modules.get("_seekr_cli_under_test")
    if cached is not None:
        return cached

    script_path = _REPO_ROOT / "seekr"
    loader = SourceFileLoader("_seekr_cli_under_test", str(script_path))
    spec = importlib.util.spec_from_loader("_seekr_cli_under_test", loader)
    mod = importlib.util.module_from_spec(spec)
    # Register BEFORE exec so @dataclass(slots=True) can resolve the
    # module by name (it looks up sys.modules[cls.__module__]).
    sys.modules["_seekr_cli_under_test"] = mod
    loader.exec_module(mod)
    return mod


cli = _load_seekr_cli()


class ClassifyIdTest(unittest.TestCase):
    def test_uuid_is_musicbrainz(self):
        self.assertEqual(
            cli._classify_id("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
            "musicbrainz",
        )

    def test_uppercase_uuid_accepted(self):
        self.assertEqual(
            cli._classify_id("AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA"),
            "musicbrainz",
        )

    def test_numeric(self):
        self.assertEqual(cli._classify_id("12345"), "numeric")

    def test_unknown(self):
        self.assertEqual(cli._classify_id("not-an-id"), "unknown")

    def test_empty(self):
        self.assertEqual(cli._classify_id(""), "unknown")


class ScanCacheRoundTripTest(unittest.TestCase):
    """The import-collection scan cache must round-trip every AlbumMeta field
    the importer's decisions depend on. is_compilation regressed once: it was
    read from tags on a fresh scan but never persisted, so cached runs lost
    the TCMP skip and force-fit compilations under a single contributor."""

    def test_round_trip_preserves_is_compilation(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"XDG_CACHE_HOME": tmp}):
                music_root = Path(tmp) / "music"
                collection = {
                    "Various Composers": {
                        "Movie Themes": cli.AlbumMeta(
                            title="Movie Themes", year=1999,
                            path=str(music_root / "Various Composers"
                                     / "Movie Themes (1999)"),
                            genres=["Soundtrack"],
                            is_compilation=True,
                        ),
                        "Solo Album": cli.AlbumMeta(
                            title="Solo Album", year=2001,
                            path=str(music_root / "Various Composers"
                                     / "Solo Album (2001)"),
                        ),
                    },
                }
                cli._save_scan_cache(music_root, collection)
                loaded = cli._load_scan_cache(music_root)

        self.assertIsNotNone(loaded)
        albums = loaded["Various Composers"]
        self.assertTrue(albums["Movie Themes"].is_compilation)
        self.assertFalse(albums["Solo Album"].is_compilation)
        self.assertEqual(albums["Movie Themes"].genres, ["Soundtrack"])
        self.assertEqual(albums["Solo Album"].year, 2001)


class ScanCacheSignatureTest(unittest.TestCase):
    """The import cache must notice a retag, and must not re-read what did not
    change.

    `_load_scan_cache` validated exactly two things -- the cache version and
    the music root -- and nothing per directory. So a cached
    `import-collection` served the tags read on the walk that built the cache,
    and **retagging a folder had no effect until someone passed
    `--rebuild-cache`**, which re-walks the whole library (~98 min at this
    collection's size). `scan --incremental` has always compared
    `_album_signature` per album dir; the import path simply never used it.

    What is cached is the expensive half: `_album_meta_from_dir` opens every
    album's files with mutagen and `_fill_track_signals` opens them again.
    Revalidating costs a stat per audio file, which is far cheaper than
    parsing one, so an unchanged library still skips the work that matters.

    **The version is deliberately NOT bumped.** A cache written before this
    carries no signatures and cannot be verified -- it is used exactly as it
    was, rather than being discarded, so a walk already paid for is not
    thrown away. Signatures appear the next time the cache is written.
    """

    def _collection(self, music_root, *, signature=None):
        meta = cli.AlbumMeta(
            title="Moon Safari", year=1998,
            path=str(music_root / "Air" / "Moon Safari (1998)"),
        )
        if signature is not None:
            meta.signature = signature
        return {"Air": {"Moon Safari": meta}}

    def test_the_signature_round_trips(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"XDG_CACHE_HOME": tmp}):
                root = Path(tmp) / "music"
                cli._save_scan_cache(root, self._collection(root,
                                                            signature=(3, 99, 12345)))
                loaded = cli._load_scan_cache(root)
        self.assertEqual(loaded["Air"]["Moon Safari"].signature, (3, 99, 12345))

    def test_a_cache_without_signatures_still_loads(self):
        """The in-flight cache case. Unverifiable is not the same as
        unusable, and discarding it would throw away a walk already paid
        for."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"XDG_CACHE_HOME": tmp}):
                root = Path(tmp) / "music"
                cli._save_scan_cache(root, self._collection(root))
                loaded = cli._load_scan_cache(root)
        self.assertIsNotNone(loaded)
        self.assertIsNone(loaded["Air"]["Moon Safari"].signature)
        self.assertFalse(cli._cache_is_verifiable(loaded))

    def test_a_cache_with_signatures_is_verifiable(self):
        root = Path("/music")
        self.assertTrue(
            cli._cache_is_verifiable(self._collection(root,
                                                      signature=(1, 2, 3))))

    def test_an_empty_cache_is_not_verifiable(self):
        """Nothing to check is not the same as everything checked, and
        treating it as verifiable would mean a walk that found nothing looked
        like a confirmed empty library."""
        self.assertFalse(cli._cache_is_verifiable({}))


class ParseCollectionCacheTest(unittest.TestCase):
    """`_parse_collection` reuses a cached album whose signature still
    matches, and re-reads one whose does not.

    Kept inside `_parse_collection` rather than written as a second walk
    beside it: the artist keying, the same-title year preference and the
    three "skipping %r" warnings are all decisions this function makes, and a
    parallel implementation of the walk is the drift this project has been
    bitten by repeatedly.
    """

    def _library(self, tmp):
        root = Path(tmp) / "music"
        album = root / "Air" / "Moon Safari (1998)"
        album.mkdir(parents=True)
        (album / "01 La Femme d'argent.mp3").write_bytes(b"\x00" * 64)
        return root, album

    def _parse(self, root, cache=None):
        return cli._parse_collection(root, None, None, None, cache=cache)

    def test_an_unchanged_album_is_served_from_the_cache(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root, album = self._library(tmp)
            first = self._parse(root)
            cached = {str(album): first["Air"]["Moon Safari"]}
            # A value that could only have come from the cache.
            cached[str(album)].artist_ids = ["from-the-cache"]
            again = self._parse(root, cache=cached)
        self.assertEqual(again["Air"]["Moon Safari"].artist_ids,
                         ["from-the-cache"])

    def test_a_RETAGGED_album_is_re_read(self):
        """The whole point. Rewriting the file moves its size and mtime, so
        the signature no longer matches and the cached tags are discarded."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root, album = self._library(tmp)
            first = self._parse(root)
            cached = {str(album): first["Air"]["Moon Safari"]}
            cached[str(album)].artist_ids = ["stale"]
            # Retag: the file changes size, which _album_signature counts.
            (album / "01 La Femme d'argent.mp3").write_bytes(b"\x00" * 128)
            again = self._parse(root, cache=cached)
        self.assertEqual(again["Air"]["Moon Safari"].artist_ids, [])

    def test_a_NEW_album_is_parsed(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root, album = self._library(tmp)
            first = self._parse(root)
            cached = {str(album): first["Air"]["Moon Safari"]}
            new = root / "Air" / "Talkie Walkie (2004)"
            new.mkdir(parents=True)
            (new / "01 Venus.mp3").write_bytes(b"\x00" * 64)
            again = self._parse(root, cache=cached)
        self.assertEqual(sorted(again["Air"]), ["Moon Safari", "Talkie Walkie"])

    def test_a_VANISHED_album_is_dropped(self):
        """The cache is keyed by path, so a folder that is gone simply never
        comes up in the walk. Pinned because a merge-style rebuild would have
        carried it forward forever."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root, album = self._library(tmp)
            first = self._parse(root)
            cached = {
                str(album): first["Air"]["Moon Safari"],
                str(root / "Air" / "Deleted (2011)"): cli.AlbumMeta(
                    title="Deleted", year=2011,
                    path=str(root / "Air" / "Deleted (2011)")),
            }
            again = self._parse(root, cache=cached)
        self.assertEqual(list(again["Air"]), ["Moon Safari"])

    def test_the_signature_is_recorded_on_a_fresh_parse(self):
        """Without this the next run has nothing to compare against, and the
        cache silently degrades to the unverifiable kind forever."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root, _ = self._library(tmp)
            parsed = self._parse(root)
        self.assertIsNotNone(parsed["Air"]["Moon Safari"].signature)


class ParallelWalkTest(unittest.TestCase):
    """`_parse_collection` fans its per-directory reads over a thread pool.

    The walk is ~93% I/O wait (it opens every audio FILE, not one per album),
    so one thread left almost all of the wall clock on the table. What these
    pin is that going wide changed nothing observable: same collection, same
    ordering, same warnings.
    """

    def _library(self, tmp, artists=16, albums=3):
        root = Path(tmp) / "music"
        for a in range(artists):
            for b in range(albums):
                d = root / f"Artist {a:02d}" / f"Album {b} ({2000 + b})"
                d.mkdir(parents=True)
                (d / "01 track.mp3").write_bytes(b"\x00" * (64 + b))
        return root

    def _parse(self, root, workers):
        return cli._parse_collection(root, None, None, None, workers=workers)

    def test_workers_do_not_change_the_result(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = self._library(tmp)
            serial = self._parse(root, workers=1)
            wide = self._parse(root, workers=8)
        self.assertEqual(serial, wide)

    def test_the_merge_keeps_submission_order(self):
        """Consuming futures as they COMPLETE would make artist ordering a
        function of thread scheduling. The same-title year preference is
        order-dependent, so that ordering is load-bearing, not cosmetic."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = self._library(tmp, artists=24)
            wide = self._parse(root, workers=8)
        self.assertEqual(list(wide), sorted(wide))

    def test_an_empty_artist_directory_still_warns_and_is_dropped(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = self._library(tmp, artists=2)
            (root / "Empty Artist").mkdir()
            with self.assertLogs(cli.log, level="WARNING") as caught:
                wide = self._parse(root, workers=4)
        self.assertNotIn("Empty Artist", wide)
        self.assertTrue(any("no album subdirectories" in m
                            for m in caught.output))

    def test_a_failing_worker_aborts_the_walk_and_cancels_the_rest(self):
        """The serial walk stopped at the failure. The pool's __exit__ joins
        every submitted future, so without an explicit cancel a Ctrl-C on a
        22-hour walk would still grind through every queued directory."""
        import tempfile
        real = cli._parse_artist_dir
        seen = []

        def boom(artist_dir, *a, **kw):
            seen.append(artist_dir)
            if len(seen) == 2:
                raise RuntimeError("worker exploded")
            return real(artist_dir, *a, **kw)

        with tempfile.TemporaryDirectory() as tmp:
            root = self._library(tmp, artists=40)
            with patch.object(cli, "_parse_artist_dir", boom):
                with self.assertRaises(RuntimeError):
                    cli._parse_collection(root, None, None, None, workers=2)
        # Cancelled rather than run to completion. A couple may already be
        # in flight when the failure lands, which is why this is not == 2.
        self.assertLess(len(seen), 40)

    def test_the_walk_reports_progress(self):
        """The walk used to emit nothing between "scanning: /music" and the
        final album count -- 22 hours of silence on the production run, with
        no way to distinguish working from hung."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = self._library(tmp, artists=4)
            with self.assertLogs(cli.log, level="INFO") as caught:
                self._parse(root, workers=2)
        progress = [m for m in caught.output if "artist directories" in m]
        self.assertTrue(progress)
        # The last line always lands, whatever the interval: a walk shorter
        # than one reporting period must still say it finished.
        self.assertIn("4/4", progress[-1])
        self.assertIn("100.0%", progress[-1])

    def test_progress_counts_albums_not_just_directories(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = self._library(tmp, artists=3, albums=5)
            with self.assertLogs(cli.log, level="INFO") as caught:
                self._parse(root, workers=2)
        final = [m for m in caught.output if "artist directories" in m][-1]
        self.assertIn("15 albums", final)

    def test_the_duration_format_stays_short(self):
        self.assertEqual(cli._format_duration(45), "45s")
        self.assertEqual(cli._format_duration(750), "12m30s")
        self.assertEqual(cli._format_duration(15120), "4h12m")
        self.assertEqual(cli._format_duration(-5), "0s")

    def test_a_worker_reads_files_but_decides_nothing(self):
        """`_parse_artist_dir` returns its albums rather than writing them --
        that separation is what keeps every shared-state decision on the
        single-threaded merge."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = self._library(tmp, artists=1)
            res = cli._parse_artist_dir(root / "Artist 00", None, None, None)
        self.assertEqual(res.artist_name, "Artist 00")
        self.assertEqual(sorted(res.albums), ["Album 0", "Album 1", "Album 2"])
        self.assertEqual(res.album_dir_count, 3)
        self.assertFalse(res.unreadable)


class BatchedFileTagsTest(unittest.TestCase):
    """`_read_file_tags` answers from ONE open of the file.

    `_album_meta_from_dir` used to call five readers that each opened the
    same sample independently -- ~338k ID3 parses per production walk where
    ~68k would do. What has to hold is that batching them changed no answer,
    so these compare against the five original readers rather than against
    hand-written expectations.
    """

    class _FakeID3(dict):
        """Enough of mutagen's ID3 for the readers: getall() over frames."""

        def __init__(self, frames):
            super().__init__()
            self._frames = frames

        def getall(self, key):
            return self._frames.get(key, [])

    def _frame(self, desc="", text=(), genres=None):
        f = SimpleNamespace(desc=desc, text=list(text))
        if genres is not None:
            f.genres = genres
        return f

    def _id3_for(self, frames):
        fake = self._FakeID3(frames)
        return lambda _path: fake

    def _all_five(self, path, ID3, MutagenFile=None):
        """The pre-batching answers, read the long way."""
        rg, album = cli._read_album_ids_from_file(path, ID3, Exception,
                                                  MutagenFile)
        return {
            "artist_ids": cli._read_artist_ids_from_file(
                path, ID3, Exception, MutagenFile),
            "mb_release_group_ids": rg,
            "tag_album_ids": album,
            "genres": cli._read_genres_from_file(
                path, ID3, Exception, MutagenFile),
            "is_compilation": cli._read_is_compilation(
                path, ID3, Exception, MutagenFile),
            "release_keys": cli._read_release_keys_from_file(
                path, ID3, Exception, MutagenFile),
        }

    def _batched(self, path, ID3, MutagenFile=None):
        t = cli._read_file_tags(path, ID3, Exception, MutagenFile)
        return {
            "artist_ids": t.artist_ids,
            "mb_release_group_ids": t.mb_release_group_ids,
            "tag_album_ids": t.tag_album_ids,
            "genres": t.genres,
            "is_compilation": t.is_compilation,
            "release_keys": t.release_keys,
        }

    def _rich_frames(self):
        return {
            "TXXX": [
                self._frame("musicbrainz album artist id", ["mb-artist"]),
                self._frame("musicbrainz release group id", ["mb-rg"]),
                self._frame("musicbrainz album id", ["mb-album"]),
                self._frame("barcode", ["042282539229"]),
                self._frame("catalognumber", ["CAT-1"]),
            ],
            "TCON": [self._frame(text=["Post-Rock"], genres=["Post-Rock"])],
            "TCMP": [self._frame(text=["1"])],
            "TSRC": [self._frame(text=["GBAAA0000001"])],
            "TPUB": [self._frame(text=["Fat Cat"])],
        }

    def test_it_agrees_with_the_five_readers_on_a_rich_file(self):
        ID3 = self._id3_for(self._rich_frames())
        path = Path("/music/A/B/01.mp3")
        self.assertEqual(self._batched(path, ID3), self._all_five(path, ID3))

    def test_it_agrees_on_a_file_with_no_frames_at_all(self):
        ID3 = self._id3_for({})
        path = Path("/music/A/B/01.mp3")
        self.assertEqual(self._batched(path, ID3), self._all_five(path, ID3))

    def test_it_agrees_when_the_file_is_not_ID3_at_all(self):
        """The Vorbis branch. Both sides must take it and reach the same
        answers, which is the half that would break silently on a FLAC."""
        flat = {
            "musicbrainz_albumartistid": "mb-artist",
            "musicbrainz_releasegroupid": "mb-rg",
            "musicbrainz_albumid": "mb-album",
            "genre": "Dance, Électronique",
            "compilation": "1",
            "isrc": "GBAAA0000001",
            "barcode": "042282539229",
        }
        path = Path("/music/A/B/01.flac")
        with patch.object(cli, "_flatten_vorbis_tags", return_value=flat):
            self.assertEqual(self._batched(path, None),
                             self._all_five(path, None))

    def test_the_release_key_VORBIS_FALLBACK_survives_batching(self):
        """The quirk worth losing sleep over: an MP3 whose ID3 block carries
        no release keys still gets a Vorbis look. Batching must not drop it,
        or reference sets silently thin out."""
        ID3 = self._id3_for({"TXXX": [
            self._frame("musicbrainz album artist id", ["mb-artist"])]})
        path = Path("/music/A/B/01.mp3")
        with patch.object(cli, "_flatten_vorbis_tags",
                          return_value={"isrc": "GBAAA0000001"}):
            batched = self._batched(path, ID3)
        self.assertEqual(batched["release_keys"].get("isrc"), "GBAAA0000001")

    def test_it_opens_the_file_once(self):
        """The whole point. One ID3 construction, not five."""
        opens = []
        frames = self._rich_frames()

        def counting_ID3(p):
            opens.append(p)
            return self._FakeID3(frames)

        cli._read_file_tags(Path("/music/A/B/01.mp3"), counting_ID3,
                            Exception, None)
        self.assertEqual(len(opens), 1)

    def test_a_file_without_release_keys_opens_vorbis_at_most_once(self):
        """The lazy fallback is memoised: the miss costs one extra open, not
        one per extractor."""
        flattens = []

        def counting_flatten(path, MutagenFile):
            flattens.append(path)
            return {}

        with patch.object(cli, "_flatten_vorbis_tags", counting_flatten):
            cli._read_file_tags(Path("/music/A/B/01.mp3"),
                                self._id3_for({}), Exception, None)
        self.assertLessEqual(len(flattens), 1)


class ScanJournalTest(unittest.TestCase):
    """The walk records each artist as it lands, so an interrupted run
    resumes instead of starting over.

    `_save_scan_cache` runs once, after the whole walk returns. Before the
    journal there was a ~22h window on the production collection in which a
    kill lost everything, because the result lived only in the heap.
    """

    def _library(self, tmp, artists=4):
        root = Path(tmp) / "music"
        for a in range(artists):
            d = root / f"Artist {a}" / "Album (2001)"
            d.mkdir(parents=True)
            (d / "01 track.mp3").write_bytes(b"\x00" * 64)
        return root

    def test_the_walk_journals_every_artist_and_replays_them(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"XDG_CACHE_HOME": tmp}):
                root = self._library(tmp)
                walked = cli._parse_collection(
                    root, None, None, None, workers=4, journal=True)
                replayed = cli._load_scan_journal(root)
        self.assertEqual(walked, replayed)

    def test_a_truncated_tail_keeps_everything_before_it(self):
        """The expected shape of a kill: the last line is half-written. It
        must cost that one artist, not the whole journal."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"XDG_CACHE_HOME": tmp}):
                root = self._library(tmp, artists=4)
                cli._parse_collection(root, None, None, None, journal=True)
                path = cli._scan_journal_path(root)
                text = path.read_text(encoding="utf-8")
                path.write_text(text[:-12], encoding="utf-8")
                replayed = cli._load_scan_journal(root)
        self.assertIsNotNone(replayed)
        self.assertEqual(len(replayed), 3)

    def test_a_stale_version_is_refused_rather_than_misread(self):
        import tempfile
        import json
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"XDG_CACHE_HOME": tmp}):
                root = self._library(tmp)
                cli._parse_collection(root, None, None, None, journal=True)
                path = cli._scan_journal_path(root)
                lines = path.read_text(encoding="utf-8").splitlines()
                lines[0] = json.dumps({"version": cli._SCAN_CACHE_VERSION - 1,
                                       "music_root": str(root)})
                path.write_text("\n".join(lines) + "\n", encoding="utf-8")
                self.assertIsNone(cli._load_scan_journal(root))

    def test_resuming_appends_rather_than_truncating(self):
        """A resumed run re-emits what it walks, but if IT is killed early,
        truncating would have discarded the entries it had not reached."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"XDG_CACHE_HOME": tmp}):
                root = self._library(tmp, artists=3)
                cli._parse_collection(root, None, None, None, journal=True)
                before = cli._scan_journal_path(root).read_text(
                    encoding="utf-8").count("\n")
                cli._parse_collection(root, None, None, None, journal=True)
                after = cli._scan_journal_path(root).read_text(
                    encoding="utf-8").count("\n")
                # One header + 3 artists, then 3 more appended behind it.
                self.assertEqual(before, 4)
                self.assertEqual(after, 7)
                # Replay still resolves to the same three artists.
                self.assertEqual(len(cli._load_scan_journal(root)), 3)

    def test_a_resume_behind_a_HALF_WRITTEN_line_keeps_its_own_work(self):
        """The second interruption, which is where this used to fall over.

        Run 1 is killed mid-write, leaving a line with no newline. Appending
        straight onto that fuses run 2's first entry into the corpse, and a
        replay that stopped at the first unparseable line would then discard
        EVERYTHING run 2 wrote -- the journal failing at its only job."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"XDG_CACHE_HOME": tmp}):
                root = self._library(tmp, artists=4)
                cli._parse_collection(root, None, None, None, journal=True)
                path = cli._scan_journal_path(root)
                # A kill mid-write: last line half-there, no newline.
                path.write_text(
                    path.read_text(encoding="utf-8")[:-12], encoding="utf-8")
                # Run 2 resumes and re-emits all four artists.
                cli._parse_collection(root, None, None, None, journal=True)
                replayed = cli._load_scan_journal(root)
        self.assertIsNotNone(replayed)
        self.assertEqual(len(replayed), 4)

    def test_no_journal_is_not_an_error(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"XDG_CACHE_HOME": tmp}):
                self.assertIsNone(
                    cli._load_scan_journal(Path(tmp) / "never-walked"))

    def test_journalling_is_off_unless_asked(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"XDG_CACHE_HOME": tmp}):
                root = self._library(tmp)
                cli._parse_collection(root, None, None, None)
                self.assertFalse(cli._scan_journal_path(root).exists())


class MetaJsonRoundTripTest(unittest.TestCase):
    """The journal and the completed cache share one encoder.

    `_SCAN_CACHE_VERSION`'s history is a list of fields that were added to
    AlbumMeta and then silently missing from what got persisted. With two
    writers the odds of that doubled, so there is exactly one encoder and this
    asserts it covers the dataclass rather than trusting it to.
    """

    def _full_meta(self):
        return cli.AlbumMeta(
            title="( )", year=2002, path="/music/Sigur Ros/( ) (2002)",
            signature=(10, 173931300, 1234567890),
            artist_ids=["mb-artist"], mb_release_group_ids=["mb-rg"],
            tag_album_ids=["12345"], genres=["Post-Rock"],
            is_compilation=True, barcode="0123456789", catalognum="CAT-1",
            label="Fat Cat", isrc="ISRC1",
            track_titles=["Untitled #1"], track_durations=[297],
        )

    def test_every_field_survives_the_round_trip(self):
        meta = self._full_meta()
        self.assertEqual(cli._meta_from_json(cli._meta_to_json(meta)), meta)

    def test_the_encoder_covers_every_field_on_AlbumMeta(self):
        """Fails the moment a field is added to AlbumMeta without being
        persisted -- which is the exact defect each version bump documents."""
        import dataclasses
        names = {f.name for f in dataclasses.fields(cli.AlbumMeta)}
        self.assertEqual(set(cli._meta_to_json(self._full_meta())), names)

    def test_the_signature_comes_back_a_tuple(self):
        """A list would never compare equal to `_album_signature`'s tuple, so
        every album would read as retagged and the cache would buy nothing."""
        meta = self._full_meta()
        back = cli._meta_from_json(cli._meta_to_json(meta))
        self.assertIsInstance(back.signature, tuple)


class ImportCollectionCacheFlowTest(unittest.TestCase):
    """How `import-collection` chooses between the cache and the disk.

    The parts are tested above; this pins the wiring, which is where getting
    it wrong actually costs the operator a walk or, worse, silently serves
    stale tags.
    """

    class _Stop(Exception):
        """Raised in place of building a client, so a test can prove the code
        reached that point without running the import."""

    def _meta(self, path, signature=None):
        m = cli.AlbumMeta(title="Moon Safari", year=1998, path=path)
        m.signature = signature
        return m

    def _run(self, *, cached, parse_returns=None, parse_raises=None,
             rebuild=False, journal=None, save_ok=True):
        parse = MagicMock(return_value=parse_returns
                          if parse_returns is not None else {})
        if parse_raises is not None:
            parse.side_effect = parse_raises
        # Journal lookups are patched rather than left live: unpatched they
        # would read whatever this host happens to have under XDG_CACHE_HOME.
        # `load_artist_blocks` is patched for a sharper reason: it is the one
        # step of the wiring that talks to the network. It swallows its own
        # failures, so left live it does not fail the test -- it just spends
        # ~40s per test on connect retries to SEEKR_URL whenever `cli._client`
        # is already warm from an earlier test file. That is invisible when
        # this file runs alone and was half the suite's runtime in order.
        with patch.object(cli, "_require_collection_deps",
                          return_value=(None, None, None, None)), \
             patch.object(cli, "load_artist_blocks",
                          return_value="blocklist: stubbed"), \
             patch.object(cli, "_load_scan_cache", return_value=cached) as load, \
             patch.object(cli, "_load_scan_journal",
                          return_value=journal) as load_journal, \
             patch.object(cli, "_parse_collection", parse), \
             patch.object(cli, "_save_scan_cache",
                          return_value=save_ok) as save, \
             patch.object(cli, "_discard_scan_journal") as discard, \
             patch.object(cli, "SeekrClient",
                          side_effect=self._Stop("reached the client")):
            try:
                rc = cli._run_import_collection(
                    Path("/music"), dry_run=True, workers=1,
                    monitor_mode="all", rebuild_cache=rebuild)
            except self._Stop:
                rc = "reached-client"
        return rc, parse, load, SimpleNamespace(
            load_journal=load_journal, discard=discard, save=save)

    def test_a_verifiable_cache_is_REVALIDATED_not_trusted(self):
        """The whole point: the walk still runs, but it is handed the cache
        so only changed folders are re-read."""
        meta = self._meta("/music/Air/Moon Safari (1998)", (1, 2, 3))
        rc, parse, _, _ = self._run(cached={"Air": {"Moon Safari": meta}})
        parse.assert_called_once()
        self.assertEqual(parse.call_args.kwargs["cache"],
                         {"/music/Air/Moon Safari (1998)": meta})

    def test_an_unverifiable_cache_is_USED_not_discarded(self):
        """The in-flight case. A cache written before signatures existed is
        still good data; discarding it would charge a full walk for an
        upgrade that changed nothing about what was cached."""
        meta = self._meta("/music/Air/Moon Safari (1998)")   # no signature
        rc, parse, _, _ = self._run(
            cached={"Air": {"Moon Safari": meta}},
            parse_raises=AssertionError("must not re-walk"))
        parse.assert_not_called()
        self.assertEqual(rc, "reached-client")

    def test_rebuild_cache_does_not_even_read_the_cache(self):
        rc, parse, load, j = self._run(cached=None, rebuild=True)
        load.assert_not_called()
        j.load_journal.assert_not_called()
        parse.assert_called_once()
        self.assertIsNone(parse.call_args.kwargs["cache"])

    def test_no_cache_at_all_is_a_plain_walk(self):
        rc, parse, _, _ = self._run(cached=None)
        parse.assert_called_once()
        self.assertIsNone(parse.call_args.kwargs["cache"])

    def test_an_interrupted_walk_is_RESUMED_from_its_journal(self):
        """No completed cache, but a journal from a run that was killed. Its
        entries are revalidated by signature exactly like a cache's, so the
        resumed walk re-reads only what actually changed."""
        meta = self._meta("/music/Air/Moon Safari (1998)", (1, 2, 3))
        rc, parse, _, j = self._run(
            cached=None, journal={"Air": {"Moon Safari": meta}})
        j.load_journal.assert_called_once()
        parse.assert_called_once()
        self.assertEqual(parse.call_args.kwargs["cache"],
                         {"/music/Air/Moon Safari (1998)": meta})

    def test_an_UNVERIFIABLE_journal_is_dropped_not_promoted(self):
        """The trap this guards. The unverifiable branch SKIPS the walk, on
        the reasoning that the cache is complete and merely uncheckable. A
        journal is complete only if its run finished, so promoting a partial
        one would import a fraction of the library and say nothing about it."""
        meta = self._meta("/music/Air/Moon Safari (1998)")   # no signature
        rc, parse, _, j = self._run(
            cached=None, journal={"Air": {"Moon Safari": meta}})
        parse.assert_called_once()
        self.assertIsNone(parse.call_args.kwargs["cache"])

    def test_a_completed_cache_wins_over_a_journal(self):
        """The journal is the fallback, not a second source. Reading it when
        a real cache exists would let a stale interrupted run override it."""
        meta = self._meta("/music/Air/Moon Safari (1998)", (1, 2, 3))
        rc, parse, _, j = self._run(cached={"Air": {"Moon Safari": meta}},
                                    journal={"Stale": {}})
        j.load_journal.assert_not_called()

    def test_the_journal_is_dropped_only_once_the_cache_lands(self):
        meta = self._meta("/music/Air/Moon Safari (1998)", (1, 2, 3))
        rc, parse, _, j = self._run(
            cached=None, parse_returns={"Air": {"Moon Safari": meta}})
        j.discard.assert_called_once()

    def test_a_walk_that_found_nothing_keeps_the_journal(self):
        """An empty result does not reach `_save_scan_cache`, so there is no
        cache to supersede the journal and it must survive."""
        rc, parse, _, j = self._run(cached=None, parse_returns={})
        j.discard.assert_not_called()

    def test_a_cache_that_FAILED_to_write_keeps_the_journal(self):
        """`_save_scan_cache` swallows its OSError -- a full disk is the
        obvious way to hit it, and a ~40MB cache written beside the journal
        is exactly when that happens. Discarding on "we called it" rather
        than "it landed" would leave a 22-hour walk with nothing on disk at
        all, which is the failure the journal was added to prevent."""
        meta = self._meta("/music/Air/Moon Safari (1998)", (1, 2, 3))
        rc, parse, _, j = self._run(
            cached=None, parse_returns={"Air": {"Moon Safari": meta}},
            save_ok=False)
        j.save.assert_called_once()
        j.discard.assert_not_called()

    def test_rebuild_cache_DROPS_the_journal_before_walking(self):
        """`_open_scan_journal` appends behind a header it agrees with, so a
        journal left in place would hand an interrupted rebuild's successor
        the very entries the operator asked to throw away."""
        rc, parse, _, j = self._run(cached=None, rebuild=True)
        j.discard.assert_called()


class SplitMultiValueTest(unittest.TestCase):
    def test_semicolon_preferred(self):
        self.assertEqual(
            cli._split_multi_value("a; b; c"),
            ["a", "b", "c"],
        )

    def test_slash_fallback_for_non_uuid(self):
        self.assertEqual(
            cli._split_multi_value("a/b/c"),
            ["a", "b", "c"],
        )

    def test_uuid_not_slash_split(self):
        # A UUID looks like it has slashes-friendly punctuation but
        # actually has none — explicitly verify a UUID stays whole.
        uuid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        self.assertEqual(cli._split_multi_value(uuid), [uuid])

    def test_empty_string(self):
        self.assertEqual(cli._split_multi_value(""), [])

    def test_strips_whitespace(self):
        self.assertEqual(
            cli._split_multi_value(" foo ;  bar "),
            ["foo", "bar"],
        )


class _FakeTConFrame:
    """Stand-in for a mutagen TCON frame. `genres` mirrors mutagen's decoded
    property; set it to None to force the raw-`text` fallback."""
    def __init__(self, text=None, genres=None):
        self.text = text or []
        self.genres = genres


class _FakeID3Tags:
    def __init__(self, frames):
        self._frames = frames

    def getall(self, key):
        return self._frames if key == "TCON" else []


def _fake_id3(frames):
    """Return an ID3-like callable that yields a tags object exposing
    `frames` for getall('TCON')."""
    return lambda path: _FakeID3Tags(frames)


class ReadGenresTest(unittest.TestCase):
    """`_read_genres_from_file` parses the ID3 genre frame (TCON) into a
    clean, deduped genre list, without needing mutagen or a real MP3."""

    def test_missing_mutagen_returns_empty(self):
        self.assertEqual(cli._read_genres_from_file("x.mp3", None, None), [])

    def test_reads_text_frame(self):
        id3 = _fake_id3([_FakeTConFrame(text=["Trip-Hop"])])
        self.assertEqual(
            cli._read_genres_from_file("x.mp3", id3, Exception), ["Trip-Hop"]
        )

    def test_prefers_decoded_genres_property(self):
        # mutagen decodes legacy numeric refs via .genres; prefer it.
        id3 = _fake_id3([_FakeTConFrame(text=["(17)"], genres=["Rock"])])
        self.assertEqual(
            cli._read_genres_from_file("x.mp3", id3, Exception), ["Rock"]
        )

    def test_multi_value_split(self):
        id3 = _fake_id3([_FakeTConFrame(text=["Rock;Pop"])])
        self.assertEqual(
            cli._read_genres_from_file("x.mp3", id3, Exception), ["Rock", "Pop"]
        )

    def test_dedup_case_insensitive_preserving_order(self):
        id3 = _fake_id3([_FakeTConFrame(text=["Rock", "rock", "Jazz"])])
        self.assertEqual(
            cli._read_genres_from_file("x.mp3", id3, Exception), ["Rock", "Jazz"]
        )

    def test_unreadable_file_returns_empty(self):
        def boom(path):
            raise ValueError("bad header")
        self.assertEqual(
            cli._read_genres_from_file("x.mp3", boom, Exception), []
        )

    def test_no_tcon_frame_returns_empty(self):
        self.assertEqual(
            cli._read_genres_from_file("x.mp3", _fake_id3([]), Exception), []
        )


class ResolveTrackScopeTest(unittest.TestCase):
    """`seekr sync` maps the three mutually-exclusive track-scope flags
    onto the API's `tracks` value, defaulting to 'missing' (the historic
    behaviour where owned-album tracks are skipped)."""

    def test_default_is_missing(self):
        args, scope = cli._resolve_track_scope(["--all"])
        self.assertEqual(scope, "missing")
        self.assertEqual(args, ["--all"])

    def test_missing_flag(self):
        args, scope = cli._resolve_track_scope(["X", "--missing-tracks"])
        self.assertEqual(scope, "missing")
        self.assertEqual(args, ["X"])

    def test_owned_flag(self):
        args, scope = cli._resolve_track_scope(["--owned-tracks", "X"])
        self.assertEqual(scope, "owned")
        self.assertEqual(args, ["X"])

    def test_all_flag(self):
        args, scope = cli._resolve_track_scope(["X", "--all-tracks", "Y"])
        self.assertEqual(scope, "all")
        self.assertEqual(args, ["X", "Y"])

    def test_mutually_exclusive_rejected(self):
        # error() exits the process; assert that rather than a return value.
        with self.assertRaises(SystemExit):
            cli._resolve_track_scope(["--owned-tracks", "--all-tracks"])

    def test_extract_bool_flag_absent(self):
        args, present = cli._extract_bool_flag(["a", "b"], "--flag")
        self.assertFalse(present)
        self.assertEqual(args, ["a", "b"])

    def test_extract_bool_flag_present_removes_all(self):
        args, present = cli._extract_bool_flag(["a", "--flag", "b", "--flag"], "--flag")
        self.assertTrue(present)
        self.assertEqual(args, ["a", "b"])


class CliNormalizeTitleTest(unittest.TestCase):
    """The CLI ships its own copy of normalize_title (intentional, so
    the CLI is a single self-contained file). Verify it produces the
    same canonical form as matching.normalize_title for representative
    inputs — drift between the two would silently break ownership
    matching for `seekr scan`."""

    def test_parity_with_server_module(self):
        from matching import normalize_title as server_normalize
        for s in (
            "Mötley Crüe",
            "Ágætis byrjun",
            "4:00 AM",
            "4_00 AM",
            "Hello, World!",
            "foo   bar",
            "PORTISHEAD",
            "Café Tacuba",
        ):
            with self.subTest(s=s):
                self.assertEqual(cli.normalize_title(s), server_normalize(s))


class RenderImportSummaryTest(unittest.TestCase):
    def setUp(self):
        self.body = cli._render_import_summary(
            music_root=Path("/music"),
            dry_run=False, workers=4, monitor_mode="all",
            rebuild_cache=False,
            total_artists=12, total_albums=87,
            stats={
                "albums_marked_owned": 50,
                "albums_matched_via_tag_id": 70,
                "albums_matched_via_title": 10,
            },
            unmatched=[
                ("Some Artist", "Lost Album", 1999),
                ("Other", "Other Title", None),
            ],
        )

    def test_header_lines_present(self):
        self.assertIn("IMPORT SUMMARY", self.body)
        self.assertIn("Music root:", self.body)
        self.assertIn("Workers:       4", self.body)
        self.assertIn("Monitor mode:  all", self.body)
        self.assertIn("Scanned:       12 artist(s), 87 album(s)", self.body)

    def test_stats_rendered(self):
        self.assertIn("Albums Marked Owned", self.body)
        self.assertIn("50", self.body)

    def test_unmatched_section_present(self):
        self.assertIn("UNMATCHED ALBUMS", self.body)
        self.assertIn("Some Artist", self.body)
        self.assertIn("Lost Album", self.body)
        self.assertIn("(1999)", self.body)

    def test_no_unmatched_section_when_empty(self):
        body = cli._render_import_summary(
            music_root=Path("/m"),
            dry_run=True, workers=1, monitor_mode="none",
            rebuild_cache=False,
            total_artists=0, total_albums=0,
            stats={"albums_marked_owned": 0},
            unmatched=[],
        )
        self.assertNotIn("UNMATCHED ALBUMS", body)


class RefusedGuessesInSummaryTest(unittest.TestCase):
    """A refused name-search guess leaves the folder unresolved, so it is
    absent from albums_resolved_via_name_search. The P0.4 fallback rate is
    read against thresholds fixed in advance (>5% / >20%), and a rate that
    fell because guesses were refused is not the same result as a rate that
    fell because tags started binding. Say so where the rate is printed."""

    @staticmethod
    def _body(**stats):
        return cli._render_import_summary(
            music_root=Path("/music"), dry_run=True, workers=1,
            monitor_mode="all", rebuild_cache=False,
            total_artists=1, total_albums=1, stats=stats, unmatched=[])

    def test_refusals_are_called_out_beside_the_fallback_rate(self):
        body = self._body(albums_resolved_via_tags=90,
                          albums_tag_ids_unresolvable=10,
                          albums_resolved_via_name_search=5,
                          name_search_name_mismatch=14)
        self.assertIn("14", body)
        self.assertIn("refused", body.lower())

    def test_silent_when_nothing_was_refused(self):
        body = self._body(albums_resolved_via_tags=90,
                          albums_tag_ids_unresolvable=10,
                          albums_resolved_via_name_search=5,
                          name_search_name_mismatch=0)
        self.assertNotIn("refused", body.lower())


class NameSearchRefusalIsNotDegradedTest(unittest.TestCase):
    """A refused guess is the scan working, not a scan whose results are
    incomplete. _DEGRADED_COUNTERS exists to flag transport failures that
    make a run non-authoritative; firing the banner on a correct refusal
    would dilute the one signal that says "re-run before believing this"."""

    def test_refusal_counter_does_not_fire_the_degraded_banner(self):
        keys = {k for k, _, _ in cli._DEGRADED_COUNTERS}
        self.assertNotIn("name_search_name_mismatch", keys)


class DefaultSummaryPathTest(unittest.TestCase):
    def test_returns_existing_directory(self):
        path = cli._default_summary_path()
        self.assertTrue(path.parent.exists())
        self.assertTrue(path.name.startswith("import-collection-"))
        self.assertTrue(path.name.endswith(".txt"))

    def test_xdg_cache_home_honoured(self, monkeypatched=os.environ.copy()):
        # Point XDG_CACHE_HOME at the temp dir; the default path should
        # land beneath it. Restore env in tearDown via a fresh copy.
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            os.environ["XDG_CACHE_HOME"] = tmp
            try:
                path = cli._default_summary_path()
                self.assertTrue(
                    str(path).startswith(tmp),
                    f"{path} did not start with {tmp}",
                )
            finally:
                os.environ.clear()
                os.environ.update(monkeypatched)


class DefaultImportWorkersTest(unittest.TestCase):
    """import-collection's --workers default tracks the proxy pool the same
    way sync.py:_default_parallel_artists does for /sync: MAX_WORKERS, then
    PROXY_IP_COUNT, then the conservative constant floor."""

    def _resolve(self, **env):
        # Empty string reads as unset to the resolver (it .strip()s and
        # checks truthiness), so default both keys to "" unless overridden.
        full = {"MAX_WORKERS": "", "PROXY_IP_COUNT": ""}
        full.update(env)
        with patch.dict(os.environ, full, clear=False):
            return cli._default_import_workers()

    def test_falls_back_to_constant_when_unset(self):
        self.assertEqual(self._resolve(), cli.DEFAULT_IMPORT_WORKERS)

    def test_tracks_proxy_ip_count(self):
        self.assertEqual(self._resolve(PROXY_IP_COUNT="6"), 6)

    def test_max_workers_takes_precedence(self):
        self.assertEqual(self._resolve(MAX_WORKERS="10", PROXY_IP_COUNT="6"), 10)

    def test_clamped_to_max(self):
        self.assertEqual(
            self._resolve(PROXY_IP_COUNT="999"), cli.MAX_IMPORT_WORKERS,
        )

    def test_clamped_to_floor_of_one(self):
        self.assertEqual(self._resolve(MAX_WORKERS="0"), 1)

    def test_invalid_max_workers_falls_through_to_ip_count(self):
        self.assertEqual(
            self._resolve(MAX_WORKERS="abc", PROXY_IP_COUNT="6"), 6,
        )

    def test_invalid_values_fall_back_to_constant(self):
        self.assertEqual(
            self._resolve(MAX_WORKERS="abc", PROXY_IP_COUNT="xyz"),
            cli.DEFAULT_IMPORT_WORKERS,
        )


class ResolveFromNameSkipTest(unittest.TestCase):
    """Compilation / various-artists bucket folders skip the Discogs
    name-search fallback (the by-name analog of the _VA_MB_UUIDS tag skip),
    so an untagged bucket folder doesn't burn a rate-limited search per album."""

    @staticmethod
    def _ctx():
        return SimpleNamespace(stats={}, stats_lock=threading.Lock(), client=None)

    def test_skips_known_bucket_names(self):
        # Spans the configured set plus case/whitespace variants to prove
        # the artist_lookup_key normalization is doing the matching.
        for name in ("Compilations", "compilations", "  Various Artists ",
                     "VA", "Various", "Compilation"):
            with self.subTest(name=name):
                ctx = self._ctx()
                with patch.object(cli, "search_artist") as m:
                    self.assertIsNone(cli._resolve_from_name(ctx, name))
                m.assert_not_called()
                self.assertEqual(
                    ctx.stats.get("albums_skipped_compilation_name"), 1,
                )

    def test_real_artist_reaches_search(self):
        ctx = self._ctx()
        with patch.object(
            cli, "search_artist",
            return_value={"discogs_id": 1, "name": "Radiohead", "thumb": None},
        ) as m:
            result = cli._resolve_from_name(ctx, "Radiohead")
        m.assert_called_once()
        self.assertEqual(result.discogs_id, 1)
        self.assertEqual(ctx.stats.get("albums_skipped_compilation_name"), None)


class ResolveFromNameGuessCheckTest(unittest.TestCase):
    """The name-search fallback took Discogs' top hit unconditionally.

    Every other resolver in the CLI arrives holding a fact off the files'
    own tags and must clear an exact name check; this one arrives holding a
    guess and cleared nothing. The two paths were inverted relative to their
    evidence, so a correct tag id rejected for a name variation lost to a
    fabricated match: `Captain Hook, Freedom Fighters, Captain Hook, Freedom
    Fighters` was handed to Discogs whole, and its nearest release-text hit
    -- "Sound Era" -- was bound to the album.
    """

    @staticmethod
    def _ctx():
        return SimpleNamespace(stats={}, stats_lock=threading.Lock(), client=None)

    def test_guess_unrelated_to_the_folder_is_refused(self):
        ctx = self._ctx()
        with patch.object(
            cli, "search_artist",
            return_value={"discogs_id": 7608501, "name": "Sound Era",
                          "thumb": None},
        ):
            result = cli._resolve_from_name(
                ctx,
                "Captain Hook, Freedom Fighters, Captain Hook, Freedom Fighters")
        self.assertIsNone(result)
        self.assertEqual(ctx.stats.get("name_search_name_mismatch"), 1)

    def test_guess_matching_a_credit_component_is_kept(self):
        # The check is the same one the tag path applies, so everything the
        # credit ladder already tolerates still binds: a component of a
        # collaboration folder, an inverted article, beets' path sanitisation.
        for dirname, name in (
            ("$uicideboy$, Germ", "Germ"),
            ("Beach Boys, The", "The Beach Boys"),
            ("Alice in Chains", "Alice In Chains"),
            ("R.E.M_", "R.E.M."),
            ("Alice Cooper", "Alice Cooper (2)"),
        ):
            with self.subTest(dirname):
                ctx = self._ctx()
                with patch.object(
                    cli, "search_artist",
                    return_value={"discogs_id": 42, "name": name,
                                  "thumb": None},
                ):
                    result = cli._resolve_from_name(ctx, dirname)
                self.assertIsNotNone(result)
                self.assertEqual(result.discogs_id, 42)
                self.assertIsNone(ctx.stats.get("name_search_name_mismatch"))

    def test_the_gate_is_not_stricter_than_search_artist_itself(self):
        """`search_artist` returns two different things through one return
        type: a hit it CERTIFIED exact against the query (normalize_title --
        NFKD, combining marks stripped, "&" -> "and", punctuation dropped),
        and, when nothing was exact, a bare `results[0]` guess.

        The caller cannot tell them apart, so gating on the much stricter
        `artist_lookup_key` alone threw away hits the layer above had
        positively validated -- every folder in an `asciify_paths` collection,
        and every folder spelling "and" out. A gate must not be stricter than
        the test that already passed upstream.
        """
        for dirname, name in (
            ("Motorhead", "Motörhead"),
            ("Simon and Garfunkel", "Simon & Garfunkel"),
            ("Beyonce", "Beyoncé"),
        ):
            with self.subTest(dirname):
                ctx = self._ctx()
                with patch.object(
                    cli, "search_artist",
                    return_value={"discogs_id": 42, "name": name,
                                  "thumb": None},
                ):
                    result = cli._resolve_from_name(ctx, dirname)
                self.assertIsNotNone(result)
                self.assertIsNone(ctx.stats.get("name_search_name_mismatch"))

    def test_contamination_fails_both_halves_of_the_gate(self):
        """The looser second arm must not re-open the hole. Every hit the
        2026-08-09 dry run bound wrongly fails `normalize_title` too."""
        for dirname, name in (
            ("Captain Hook, Freedom Fighters, Captain Hook, Freedom Fighters",
             "Sound Era"),
            ("Ray Charles & Milt Jackson", "Skeeter Best"),
            ("Ferr By Ferry Corsten", "Ferry Maat"),
        ):
            with self.subTest(name):
                ctx = self._ctx()
                with patch.object(
                    cli, "search_artist",
                    return_value={"discogs_id": 42, "name": name,
                                  "thumb": None},
                ):
                    result = cli._resolve_from_name(ctx, dirname)
                self.assertIsNone(result)
                self.assertEqual(
                    ctx.stats.get("name_search_name_mismatch"), 1)

    def test_search_exactness_is_not_wired_into_the_credit_matcher(self):
        """Scoped to this gate ON PURPOSE. `normalize_title` drops
        punctuation and underscores wholesale, which is right for "did this
        answer my query" and wrong for `_name_matches_credit`, whose job at
        `_cache_hit_for_tag_id` is to keep a numeric id from binding to the
        other namespace's artist -- there the folder name is the only thing
        separating two artists, and "_" is load-bearing."""
        self.assertTrue(cli._search_exactness_holds("AC/DC", "ACDC"))
        self.assertFalse(cli._name_matches_credit("AC/DC", "ACDC"))
        self.assertTrue(cli._search_exactness_holds("R.E.M.", "REM"))
        self.assertFalse(cli._name_matches_credit("R.E.M.", "REM"))
        # And the looser arm is still not a "_"-wildcard: normalize_title
        # DELETES "_" rather than folding it to a space, so the strings beets
        # could not have produced fail both halves of the gate.
        self.assertFalse(cli._search_exactness_holds("Dev Null", "Dev_Null"))
        self.assertFalse(cli._name_matches_credit("Dev Null", "Dev_Null"))
        self.assertFalse(cli._search_exactness_holds("AC", "AC_DC"))


class NameMatchesTest(unittest.TestCase):
    def test_exact_case_insensitive(self):
        self.assertTrue(cli._name_matches("$uicideboy$", "$UICIDEBOY$"))

    def test_unicode_nfc_normalised(self):
        # NFC-composed vs decomposed "é" must compare equal.
        self.assertTrue(cli._name_matches("Beyoncé", "Beyoncé"))

    def test_empty_is_false(self):
        self.assertFalse(cli._name_matches("", "x"))
        self.assertFalse(cli._name_matches("x", ""))

    def test_distinct_names(self):
        self.assertFalse(cli._name_matches("$uicideboy$", "$uicideboy$, Germ"))


class DisambiguationSuffixTagTest(unittest.TestCase):
    """A correct Discogs id whose artist is disambiguated was being thrown away.

    Discogs distinguishes same-named artists with a numeric suffix -- `Alice
    Cooper` the person is `Alice Cooper (2)`. A collection folder carries no
    such suffix. `search_artist` has always known this and strips the suffix
    on BOTH sides, with a docstring explaining that it is what makes a
    disambiguated artist findable at all.

    **`_name_matches` did not, and that is the path a TAG takes.** So:

        folder "Alice Cooper", tag 463597 (a correct Discogs artist id)
          -> discogs says "Alice Cooper (2)"
          -> _name_matches_credit(...) is False  -> tag_resolve_name_mismatch
          -> falls through to _resolve_from_name
          -> Discogs search "Alice Cooper" -> 2 same-named -> AMBIGUOUS
          -> refuses to guess -> the album binds to NOTHING

    The two guards are individually right and compose into silent data loss:
    the name search refuses *because* there are two Alice Coopers, which is
    precisely the question the discarded tag had already answered.

    **Measured over the albums that resolved to nothing: 66 of 74 distinct
    (folder, tag) pairs (89%), 83 albums.** Examples confirmed against
    Discogs: `Alice Cooper (2)`, `Alison Wonderland (3)`, `Anime (3)`,
    `Anyma (5)`, `BTS (4)`, `69 (17)`.
    """

    def test_the_measured_case(self):
        self.assertTrue(
            cli._name_matches_credit("Alice Cooper (2)", "Alice Cooper"))

    def test_every_confirmed_example(self):
        for api, folder in (
            ("Alison Wonderland (3)", "Alison Wonderland"),
            ("Anime (3)", "Anime"),
            ("Annix (2)", "Annix"),
            ("Anyma (5)", "Anyma"),
            ("Alignment (2)", "Alignment"),
            ("Ascended Master (2)", "Ascended Master"),
            ("B2 (14)", "B2"),
            ("BTS (4)", "BTS"),
            ("69 (17)", "69"),
        ):
            with self.subTest(api=api):
                self.assertTrue(cli._name_matches_credit(api, folder))

    def test_the_suffix_is_stripped_on_the_FOLDER_side_too(self):
        """`search_artist` strips both sides, so this must as well -- a
        folder named for a disambiguated artist is a real shape."""
        self.assertTrue(
            cli._name_matches_credit("Alice Cooper", "Alice Cooper (2)"))

    def test_it_does_not_match_a_DIFFERENT_artist(self):
        self.assertFalse(
            cli._name_matches_credit("Alice Cooper (2)", "Bob Cooper"))
        self.assertFalse(cli._name_matches_credit("Anime (3)", "Anima"))

    def test_it_composes_with_the_collaboration_split(self):
        """A disambiguated artist inside a multi-artist folder name."""
        self.assertTrue(cli._name_matches_credit(
            "Alice Cooper (2)", "Alice Cooper, Rob Zombie"))
        self.assertTrue(cli._name_matches_credit(
            "Annix (2)", "Annix & Turno"))

    def test_it_composes_with_the_inverted_article(self):
        """Both rules apply to the folder name, so a disambiguated artist in
        an inverted folder must still bind."""
        self.assertTrue(
            cli._name_matches_credit("The Beach Boys (2)", "Beach Boys, The"))

    def test_parentheses_that_are_part_of_the_NAME_survive(self):
        """Only a trailing parenthesised integer is a disambiguator. A real
        name keeping its parentheses must not be shortened into a match."""
        self.assertTrue(cli._name_matches_credit(
            "Godspeed You! Black Emperor", "Godspeed You! Black Emperor"))
        self.assertFalse(cli._name_matches_credit(
            "Sunn O))) (2)", "Sunn"))

    def test_the_ALBUM_title_path_is_deliberately_unchanged(self):
        """`_name_matches` is also what compares album titles, where a
        trailing "(2)" is not a Discogs disambiguator. The primitive stays
        exact; only the artist-credit path learns the rule."""
        self.assertFalse(
            cli._name_matches("Alice Cooper (2)", "Alice Cooper"))


class InvertedArticleFolderTest(unittest.TestCase):
    """`Beach Boys, The` is one artist written back-to-front, not a credit.

    Library-catalogue folder naming moves a leading article to the end. The
    numeric artist-id branch disambiguates a Deezer/Discogs id by matching the
    API's artist name against the DIRECTORY name, so `The Beach Boys` never
    matched `Beach Boys, The` -- the correct, explicit id was rejected as
    `tag_resolve_name_mismatch`, the folder fell through to a Discogs name
    search, and that search then found the same artist by guessing.

    **A correct id thrown away in favour of a guess that happened to land** is
    the exact failure this design exists to remove, and here it was doing it
    to itself.

    **9 of the 70 artists in B0's priority bucket are this**, recovered from
    the P0.4 run log: Beach Boys, Beatles, Charlatans, Cure, Isley Brothers,
    Killers, Smashing Pumpkins and two more. Every one of them uses `The`;
    the only other trailing-comma names in that population are genuine
    collaborations, which is why the article set below is small and English.
    """

    def test_the_beach_boys(self):
        """The measured case."""
        self.assertTrue(
            cli._name_matches_credit("The Beach Boys", "Beach Boys, The"))

    def test_every_measured_artist(self):
        for api, dirname in (
            ("The Beatles", "Beatles, The"),
            ("The Charlatans", "Charlatans, The"),
            ("The Cure", "Cure, The"),
            ("The Isley Brothers", "Isley Brothers, The"),
            ("The Killers", "Killers, The"),
            ("The Smashing Pumpkins", "Smashing Pumpkins, The"),
        ):
            with self.subTest(dirname=dirname):
                self.assertTrue(cli._name_matches_credit(api, dirname))

    def test_indefinite_articles_too(self):
        """Same convention, and it costs nothing to cover. Not present in the
        measured population, so this is the rule rather than a fix for an
        observed row."""
        self.assertTrue(cli._name_matches_credit(
            "A Tribe Called Quest", "Tribe Called Quest, A"))
        self.assertTrue(cli._name_matches_credit(
            "An Pierlé", "Pierlé, An"))

    def test_case_and_spacing_tolerant(self):
        self.assertTrue(cli._name_matches_credit("The Cure", "cure,the"))
        self.assertTrue(cli._name_matches_credit("The Cure", "Cure ,  The"))

    def test_it_does_not_match_a_DIFFERENT_artist(self):
        """The whole risk of un-inverting is inventing a match. It can only
        fire when the API name IS the un-inverted folder name."""
        self.assertFalse(
            cli._name_matches_credit("The Beatles", "Beach Boys, The"))
        self.assertFalse(cli._name_matches_credit("The Cure", "Cure, A"))

    def test_a_bare_article_folder_is_not_un_inverted(self):
        """`, The` with nothing in front of it is not an inversion."""
        self.assertFalse(cli._name_matches_credit("The", ", The"))

    def test_a_real_collaboration_ending_in_a_name_is_unaffected(self):
        """Only an ARTICLE after the comma is an inversion. The same shape
        with a real artist after it is a credit, and must keep splitting."""
        self.assertTrue(
            cli._name_matches_credit("Sunchase", "Sunchase, X.S.I."))
        self.assertTrue(
            cli._name_matches_credit("X.S.I.", "Sunchase, X.S.I."))
        self.assertFalse(
            cli._name_matches_credit("X.S.I. Sunchase", "Sunchase, X.S.I."))

    def test_a_comma_credit_that_is_not_an_inversion_still_splits(self):
        """Earth, Wind & Fire must not be read as an inverted `Fire`."""
        self.assertTrue(cli._name_matches_credit(
            "Earth, Wind & Fire", "Earth, Wind & Fire"))

    def test_the_ALBUM_title_path_is_deliberately_unchanged(self):
        """`_name_matches` is also what compares album titles, where the same
        convention exists ("Hard Day's Night, A"). That is a different
        population and a different counter (album_tag_resolve_title_mismatch,
        170), measured by nothing here -- so the primitive stays exact and
        only the artist-credit path learns the rule."""
        self.assertFalse(cli._name_matches("The Beach Boys", "Beach Boys, The"))


class NameMatchesCreditTest(unittest.TestCase):
    """Regression guard for the collaboration-folder resolution bug: a
    numeric (Deezer/Discogs) artist-id tag identifies one contributor, but
    the directory is named for the whole credit, so exact-matching the
    resolved name against the full folder name wrongly rejected a correct
    id (tag_resolve_name_mismatch) — sending the album to a name-search
    fallback that found the wrong artist or none."""

    def test_comma_collaboration_component_matches(self):
        # The reported case: $uicideboy$ × Germ EP.
        self.assertTrue(
            cli._name_matches_credit("$uicideboy$", "$uicideboy$, Germ")
        )
        self.assertTrue(
            cli._name_matches_credit("Germ", "$uicideboy$, Germ")
        )

    def test_ampersand_and_feat_separators(self):
        self.assertTrue(
            cli._name_matches_credit("Jay-Z", "Jay-Z & Kanye West")
        )
        self.assertTrue(
            cli._name_matches_credit("Drake", "Future feat. Drake")
        )
        self.assertTrue(
            cli._name_matches_credit("Future", "Future ft. Drake")
        )

    def test_full_name_still_matches(self):
        # Falls through to the plain exact match when there's no split.
        self.assertTrue(cli._name_matches_credit("Portishead", "Portishead"))

    def test_slash_not_split(self):
        # '/' is intentionally NOT a separator: "AC/DC" is one artist, so a
        # resolved "AC" must NOT satisfy a folder named "AC/DC".
        self.assertFalse(cli._name_matches_credit("AC", "AC/DC"))

    def test_non_component_name_rejected(self):
        # A name that's neither the whole credit nor a component stays a miss.
        self.assertFalse(
            cli._name_matches_credit("Some Other Artist", "$uicideboy$, Germ")
        )

    def test_spaced_symbol_separators(self):
        # beets rewrites a "/" credit to "_" on disk, and taggers use "+".
        # Spaced, these join two artists.
        for api, dirname in (
            ("Ben Sims", "Ben Sims _ Mark Broom"),
            ("Mark Broom", "Ben Sims _ Mark Broom"),
            ("Aphex Twin", "Aphex Twin / Gavin Bryars"),
            ("Clarky", "Clarky + Dillinja"),
            ("Burn in Noise", "Burn In Noise • Altruism"),
            ("Lethal One", "Chris Liberator & Sterling Moss w_ Lethal One"),
        ):
            with self.subTest(dirname):
                self.assertTrue(cli._name_matches_credit(api, dirname))

    def test_unspaced_symbol_is_part_of_the_name(self):
        # The whitespace is what distinguishes a credit separator from a
        # character inside one artist's name. "AC/DC" reaches the filesystem as
        # "AC_DC", and "Dev_Null" is one artist either way.
        self.assertFalse(cli._name_matches_credit("AC", "AC_DC"))
        self.assertFalse(cli._name_matches_credit("DC", "AC_DC"))
        self.assertFalse(cli._name_matches_credit("Dev", "Dev_Null"))

    def test_word_separators(self):
        for api, dirname in (
            ("Augustus Pablo", "Augustus Pablo And Rockers All Stars"),
            ("Kölsch", "Kölsch And Michael Mayer"),
            ("Darren Styles", "Darren Styles x Stonebank"),
            ("Dosem", "Dosem X Gouryella"),
            ("Africa Express", "Africa Express Presents... Terry Riley"),
            ("Altern 8", "Altern 8 V's Evelyn King"),
            ("Massive Attack", "Massive Attack V Mad Professor"),
            ("MC Tunes", "MC Tunes Versus 808 State"),
            ("The Skatalites", "The Skatalites Meet King Tubby"),
            ("Caroline Roxy",
             "Hannah Laing x Marlon Hoffstadt with Caroline Roxy"),
        ):
            with self.subTest(dirname):
                self.assertTrue(cli._name_matches_credit(api, dirname))

    def test_separator_word_inside_a_name_is_not_a_split(self):
        # The words only separate when they stand alone between credits.
        self.assertFalse(
            cli._name_matches_credit("Max", "Maxwell"))
        self.assertFalse(
            cli._name_matches_credit("Something", "Something Corporate"))

    def test_name_containing_a_separator_word_survives_a_punctuation_split(self):
        # A real artist is called "1 X 1 X". Splitting the credit on punctuation
        # isolates it exactly; splitting the same string on " x " shreds it. Try
        # the tight punctuation split first and stop as soon as it matches, so
        # the aggressive pass can never take a name the cautious one recovered.
        self.assertTrue(cli._name_matches_credit(
            "1 X 1 X", "1 X 1 X, Aert, Amour Noir, Vendex"))
        # The aggressive pass still runs when punctuation alone finds nothing.
        self.assertTrue(cli._name_matches_credit(
            "Augustus Pablo", "Augustus Pablo And Rockers All Stars"))

    def test_ampersand_inside_a_name_survives_a_comma_split(self):
        # An artist's own name very often contains "&" ("Chase & Status",
        # "Dom & Roland"), and "," is what actually separates the credits.
        # Splitting on both at once shreds the primary artist, so a correct
        # id resolving to it was rejected as a name mismatch — the whole
        # folder then fell through to a Discogs search for the entire credit
        # string, which finds nothing. Every one of these is a real folder
        # from the 2026-07-29 scan.
        for api, dirname in (
            ("Chase & Status", "Chase & Status, Stefflon Don"),
            ("Chase & Status", "Chase & Status, BLADE BROWN"),
            ("Camo & Krooked", "Camo & Krooked, James Hersey"),
            ("Camo & Krooked", "Camo & Krooked, Metrik, Justin Hawkes"),
            ("Dom & Roland", "Dom & Roland, Adred"),
            ("Dimitri Vegas & Like Mike", "Dimitri Vegas & Like Mike, Dido"),
            ("Drumsound & Bassline Smith",
             "Drumsound & Bassline Smith, Conor Maynard"),
            ("Roland & Albert", "Roland & Albert, The Orb"),
            ("Nur Jaber & Amstra", "Nur Jaber & Amstra, Nur Jaber, Amstra"),
        ):
            with self.subTest(dirname):
                self.assertTrue(cli._name_matches_credit(api, dirname))

    def test_secondary_credit_still_matches_alongside_it(self):
        # The tighter pass must not cost the finer one: the other contributors
        # of the same folders still have to resolve.
        for api, dirname in (
            ("Stefflon Don", "Chase & Status, Stefflon Don"),
            ("James Hersey", "Camo & Krooked, James Hersey"),
            ("The Orb", "Roland & Albert, The Orb"),
            ("Jay-Z", "Jay-Z & Kanye West"),
        ):
            with self.subTest(dirname):
                self.assertTrue(cli._name_matches_credit(api, dirname))

    def test_comma_pass_does_not_accept_a_bare_fragment(self):
        # The tighter pass keeps "&"-joined credits whole, so half of a
        # genuine two-artist "&" credit must not satisfy the folder on the
        # strength of the comma pass alone.
        self.assertFalse(
            cli._name_matches_credit("Nur Jaber & Stefflon Don",
                                     "Chase & Status, Stefflon Don"))

    def test_album_matcher_copy_agrees_with_matching_py(self):
        # The CLI hand-copies find_matching_album because it ships standalone
        # on the host and cannot import matching.py. The two have drifted
        # before; a drift makes the scan bind differently from the server's
        # dedup for the same pair of titles. This is the adversarial corpus
        # from the tier-4/5 probe: every case where the two tiers decide
        # something non-obvious.
        from matching import find_matching_album as server_match
        cli = _load_seekr_cli()
        for local, remote in (
            # tier 4: roman/word folding
            ("Step I", "Step 1"),
            ("Anjunabeats Volume One", "Anjunabeats Volume 1"),
            ("Volume 3", "Volume 1"),
            ("X", "10"),
            # tier 4: noise-token drop, and the substitutions it must refuse
            ("Sunshine Part 3", "Sunshine 3"),
            ("Sunshine Part 3", "Sunshine 4"),
            ("Live EP", "Live LP"),
            ("Songs Vol", "Songs Side"),
            ("Live EP Bonus", "Live LP"),
            ("The Archive Chapter 3", "The Archive Part 3"),
            # tier 4: unit-word abbreviations, and the unspecific-token guard
            ("Vol. 2", "Volume Two"),
            ("Vol. 2", "Volume 3"),
            ("Motor, Pt. 1", "Motor EP, Part I"),
            ("A", "Side A"),
            ("A", "A EP"),
            ("Marquee", "Marquee EP"),
            # tier 5: space fold, including the one real collision in the
            # library — "Mrscruff" folds onto both "Mr. Scruff" and "Mrs Cruff"
            ("Balboa Fun Zone", "Balboa FunZone"),
            ("Fun Zone Extra", "Funzone"),
            ("Volume 12", "Volume 1 2"),
            ("Mrscruff", "Mr. Scruff"),
            ("Mrscruff", "Mrs Cruff"),
            # tiers 1-3 and 6, and normalization: not what the tier-4/5 probe
            # was about, but the copies drifted on exactly these once before
            # (the CLI froze at 3 tiers while matching.py had grown to 5), and
            # nothing else compares them.
            ("Café Tacuba", "Cafe Tacuba"),
            ("Ágætis byrjun", "Agaetis byrjun"),
            ("Alpha & Omega", "Alpha and Omega"),
            ("4_00 AM", "4:00 AM"),
            ("C.M.B.", "C.M.B. (Expanded Edition)"),
            ("Now", "All We Know Is Falling"),
            ("A Song For Jeffrey", "A"),
            ("Plumpy Chunks_Electric Disco", "Plumpy Chunks / Electric Disco"),
            ("÷", "÷"),
            ("+", "÷"),
            ("Farewell Andromedia", "Farewell Andromeda"),
            ("Fear", "Year"),
            ("Sampler 05", "Sampler 5"),
            ("Test Series Volume 00", "Test Series Volume 10"),
            ("2007 Xmas Mix", "Justice XMAS Mix"),
        ):
            with self.subTest(f"{local!r} vs {remote!r}"):
                cands = [{"title": remote, "year": 2000}]
                self.assertEqual(
                    server_match(local, None, list(cands)) is None,
                    cli.find_matching_album(local, None, list(cands)) is None,
                )

    def test_title_normalization_copy_agrees_with_matching_py(self):
        # normalize_title is the input to every tier, so a drift here moves
        # every decision at once and the matcher corpus above would not
        # necessarily show it.
        from matching import normalize_title as server_norm
        cli = _load_seekr_cli()
        for raw in (
            "Café Tacuba", "Ágætis byrjun", "Mötley Crüe", "Alpha & Omega",
            "4_00 AM", "R.E.M.", "Plumpy Chunks_Electric Disco", "Ooh-La-La",
            "Zig-Zague", "1980–1983", "Voulez‐vous", "Съёмки", "( )", "÷",
            "ß und Œ", "Đorđe", "Þór", "ıstanbul",
        ):
            with self.subTest(raw):
                self.assertEqual(server_norm(raw), cli.normalize_title(raw))

    def test_diagnostic_copy_agrees_with_the_cli(self):
        # diagnose_resolution.py hand-copies this matcher to reproduce the
        # scan's binding offline; a drift there makes the diagnostic lie.
        from diagnostics import diagnose_resolution as dr
        for api, dirname in (
            ("Ben Sims", "Ben Sims _ Mark Broom"),
            ("AC", "AC_DC"),
            ("AC", "AC/DC"),
            ("Augustus Pablo", "Augustus Pablo And Rockers All Stars"),
            ("Dosem", "Dosem X Gouryella"),
            ("Portishead", "Portishead"),
            ("Some Other Artist", "$uicideboy$, Germ"),
            ("Max", "Maxwell"),
            # beets' path sanitisation: the folder is the written form, so
            # the diagnostic has to sanitise the API name the same way or it
            # reports a mismatch where the scan now binds.
            ("R.E.M.", "R.E.M_"),
            ("AC/DC", "AC_DC"),
            ("Nu:Logic", "Nu_Logic"),
            ('Diego "El Cigala"', "Diego _El Cigala_"),
            ("Dev Null", "Dev_Null"),
        ):
            with self.subTest(dirname):
                self.assertEqual(
                    dr._name_matches_credit(api, dirname),
                    cli._name_matches_credit(api, dirname))


class PunctuationVariantTest(unittest.TestCase):
    """Spelling variants that are not different artists.

    These surfaced as the measured COST of making the name-search fallback
    check its own guess: refusing a hit that does not string-equal the folder
    also refuses correct answers spelled differently. Every rung here lifts
    the tag path by exactly the same amount it lifts the guess path, so the
    right order was to close them before deploying the refusal.
    """

    def test_apostrophe_is_not_a_distinction(self):
        # Discogs writes "Stereo MC's"; the folder is "Stereo MCs".
        self.assertTrue(cli._name_matches_credit("Stereo MC's", "Stereo MCs"))
        self.assertTrue(cli._name_matches_credit("Stereo MCs", "Stereo MC's"))

    def test_unicode_apostrophe_matches_the_ascii_one(self):
        self.assertTrue(
            cli._name_matches_credit("Stereo MC’s", "Stereo MC's"))

    def test_unicode_dash_matches_ascii_hyphen(self):
        # The folder carries U+2010 HYPHEN, Discogs an ASCII "-". Combined
        # with the apostrophe rung this is the real "The B-52's" folder.
        self.assertTrue(
            cli._name_matches_credit("The B-52's", "The B‐52s"))

    def test_there_is_no_leading_article_rung(self):
        """The rung that dropped a leading "The" from BOTH sides is WITHDRAWN.

        It was added for the real case where Discogs files "Notorious B.I.G."
        against a folder written "The Notorious B.I.G.". But nothing in a
        folder name separates "the source omitted the article" from "these
        are two different artists", and `X` / `The X` is a populated
        collision class -- every pair below is two SEPARATE Discogs artists.

        That is disqualifying because this function is not a name nicety: it
        is the cross-namespace collision guard for numeric tag ids, and
        `_cache_hit_for_tag_id` binds on it with no API call at all. The rung
        turned a numeric-id collision on a `The X` folder into a silent bind
        under the wrong artist, and widened clean single-source resolves in
        `_resolve_tag_id` into the `prefer Discogs` coin flip.

        Restoring it needs a signal the folder does not carry. Recovering
        "Notorious B.I.G." this way costs more than it buys.
        """
        for api, folder in (
            ("Prodigy", "The Prodigy"),
            ("Verve", "The Verve"),
            ("Band", "The Band"),
            ("Who", "The Who"),
            ("Doors", "The Doors"),
            ("Notorious B.I.G.", "The Notorious B.I.G_"),
            ("The Beatles", "Beatles"),
        ):
            with self.subTest(f"{api} / {folder}"):
                self.assertFalse(cli._name_matches_credit(api, folder))

    def test_the_inverted_article_rung_is_untouched(self):
        """Withdrawing the article rung must not cost the INVERSION rung --
        a different thing, and the one with measured yield (9 of the 70
        artists in B0's priority bucket). "Beach Boys, The" is one artist
        written back-to-front by a library cataloguer, not a credit, and the
        folder still carries the article either way."""
        self.assertTrue(
            cli._name_matches_credit("The Beach Boys", "Beach Boys, The"))

    def test_a_and_an_are_never_stripped(self):
        # The guard. "A Cure" is not "The Cure", and a folder filed as
        # "Cure, A" un-inverts to exactly that. Only "The" is droppable;
        # stripping every article collapses two different artists.
        self.assertFalse(cli._name_matches_credit("The Cure", "Cure, A"))
        self.assertFalse(cli._name_matches_credit("A Cure", "The Cure"))

    def test_the_is_not_dropped_from_a_credit_component(self):
        # The article rung is about how a whole artist name is written, not
        # about the pieces of a collaboration. Applying it inside the credit
        # split would let "The Cure" be satisfied by the "Cure" in "Cure, A".
        self.assertFalse(
            cli._name_matches_credit("The Cure", "Cure, Aphex Twin"))

    def test_still_rejects_genuinely_different_names(self):
        self.assertFalse(cli._name_matches_credit("Anime", "Anima"))
        self.assertFalse(cli._name_matches_credit("Stereo MCs", "Stereo MDs"))


class ApiNameIsItselfACreditTest(unittest.TestCase):
    """The credit splitter split the DIRECTORY name only, and compared each
    part against the API name whole. That cannot work when the source's own
    artist name is itself a multi-credit string -- which Deezer mints
    routinely as a collaboration pseudo-artist.

    Real case from the 2026-08-09 dry run: the files carried Deezer artist
    1467795, whose name is literally "Captain Hook, Freedom Fighters". The
    folder is that credit written twice. No single directory component can
    ever equal a comma-joined API name, so a correct, explicit tag id was
    rejected as tag_resolve_name_mismatch and the folder fell through to a
    Discogs name search that bound the album to an unrelated "Sound Era".
    """

    def test_multi_credit_api_name_matches_a_doubled_folder(self):
        self.assertTrue(cli._name_matches_credit(
            "Captain Hook, Freedom Fighters",
            "Captain Hook, Freedom Fighters, Captain Hook, Freedom Fighters"))
        self.assertTrue(cli._name_matches_credit(
            "Egyptian Empire, Tim Taylor (Missile Records)",
            "Egyptian Empire, Tim Taylor (Missile Records), "
            "Egyptian Empire, Tim Taylor (Missile Records)"))

    def test_multi_credit_api_name_matches_a_reordered_folder(self):
        # The folder need not be a doubling; it need only credit the same
        # people. Splitting both sides makes the compare order-insensitive.
        self.assertTrue(cli._name_matches_credit(
            "Captain Hook, Freedom Fighters",
            "Freedom Fighters, Captain Hook"))

    def test_single_credit_folder_never_splits_the_api_name(self):
        # The guard that keeps this rung tight. "Earth, Wind & Fire" is ONE
        # artist whose name contains a comma; a folder named for a single
        # credit must not be satisfied by one fragment of it, or every
        # comma-bearing artist name becomes a wildcard.
        self.assertFalse(
            cli._name_matches_credit("Earth, Wind & Fire", "Earth"))
        self.assertFalse(
            cli._name_matches_credit("Earth, Wind & Fire", "Wind & Fire"))

    def test_a_shared_fragment_is_not_enough(self):
        """The rung is a SUBSET test, not an overlap test.

        "both sides must split" reads like a guard and is not one: "Earth,
        Wind & Fire" contains a comma, so it splits too. With an any() over
        the cross product, one shared fragment was enough -- and every
        artist whose own name carries a comma became a wildcard against
        every comma-bearing folder. Because this same function is the gate
        on the name-search guess in `_resolve_from_name`, that re-opened the
        exact hole the gate was added to close: a Discogs top hit named
        "X, Y" was accepted for any folder crediting X or Y.

        EVERY credit the source names must be present in the folder.
        """
        for api, folder in (
            ("Earth, Wind & Fire", "Earth, Roots & Water"),
            ("Tyler, The Creator", "Frank Ocean, Tyler"),
            ("Tyler, The Creator", "Tyler, Somebody Else"),
            ("Crosby, Stills & Nash", "Crosby, Somebody"),
        ):
            with self.subTest(f"{api} / {folder}"):
                self.assertFalse(cli._name_matches_credit(api, folder))

    def test_subset_still_admits_the_measured_case(self):
        # The guard above must not cost the case the rung exists for: both
        # of Deezer 1467795's credits ARE present in the folder.
        self.assertTrue(cli._name_matches_credit(
            "Captain Hook, Freedom Fighters",
            "Captain Hook, Freedom Fighters, Captain Hook, Freedom Fighters"))
        # A folder crediting MORE people than the source names is still a
        # match -- that is the collaboration-folder case in the first place.
        self.assertTrue(cli._name_matches_credit(
            "Captain Hook, Freedom Fighters",
            "Captain Hook, Freedom Fighters, Astrix"))

    def test_api_name_is_not_split_on_ampersand(self):
        # Only the list rung (", ;") splits the API side. "&" sits inside an
        # artist's own name far more often than it joins two, so splitting
        # the API name there would let "Chase & Status" satisfy a folder
        # that merely credits "Chase" -- the regression the dir-side ladder
        # already exists to prevent.
        self.assertFalse(
            cli._name_matches_credit("Chase & Status", "Chase, Sub Focus"))
        self.assertFalse(
            cli._name_matches_credit("Camo & Krooked", "Camo, Metrik"))


class BeetsPathSanitisedFolderTest(unittest.TestCase):
    """The folder name is the SANITISED form; the API's is the real one.

    beets rewrites characters a filesystem will not take before it writes a
    directory: `[<>:?*|]`, `"`, `\\`, `/` and a trailing `.` all become `_`
    (its default `replace` map, config_default.yaml). `_name_matches` is an
    exact casefolded compare, so `R.E.M.` can never equal the `R.E.M_` on
    disk -- and the numeric branch disambiguates a Deezer/Discogs tag id by
    comparing the API's artist name against the DIRECTORY name. A correct,
    explicit id was therefore rejected as `tag_resolve_name_mismatch`.

    The 2026-08-09 dry run proves it against itself: the fallback report's
    `bound_name` column shows the SUBSEQUENT Discogs name search finding the
    same artist under the unsanitised name -- `Special D_`->`Special D.`,
    `Åre_gone`->`Åre:gone`, `Roni Size _ Reprazent`->`Roni Size / Reprazent`.
    A fact discarded and then recovered as a guess, which is the exact
    failure this design exists to remove.

    **53 albums over 23 folders** carry the `_` marker -- the largest single
    pattern left in `tag_ids_unresolvable` (68). `R.E.M_` alone is 14 and
    `A.P_` is 7. That is the POPULATION, not the yield: replaying the run's
    fallback report through the fix confirms **15 albums over 8 folders**,
    the subset where the report recorded a source name to compare against.
    The rest turns on the name behind each discarded tag id, which the
    report does not carry and only a live re-run can answer.

    The match runs in ONE direction -- sanitise the API name and compare it
    to the folder. The reverse (treating `_` as a wildcard) would let `AC`
    satisfy `AC_DC`, and `Dev Null` satisfy `Dev_Null`, neither of which
    beets could ever have produced.
    """

    def test_the_largest_measured_case(self):
        self.assertTrue(cli._name_matches_credit("R.E.M.", "R.E.M_"))

    def test_every_trailing_period_folder_from_the_run(self):
        for api, folder in (
            ("A.P.", "A.P_"),
            ("BUNT.", "BUNT_"),
            ("F.U.S.E.", "F.U.S.E_"),
            ("MackJunt.", "MackJunt_"),
            ("N.R.G.", "N.R.G_"),
            ("Special D.", "Special D_"),
            ("T.S.O.L.", "T.S.O.L_"),
            ("x club.", "x club_"),
            # Only the LAST period goes -- beets' rule is anchored.
            ("Fred again..", "Fred again._"),
            ("The Notorious B.I.G.", "The Notorious B.I.G_"),
        ):
            with self.subTest(folder):
                self.assertTrue(cli._name_matches_credit(api, folder))

    def test_every_other_replaced_character_from_the_run(self):
        for api, folder in (
            # ':' and '*' -> '_'
            ("Åre:gone", "Åre_gone"),
            ("Nu:Logic", "Nu_Logic"),
            ("Biga*Ranx", "Biga_Ranx"),
            ("Cast of High School Musical: The Musical: The Series",
             "Cast of High School Musical_ The Musical_ The Series"),
            # '/' -> '_'
            ("Dev/Null", "Dev_Null"),
            ("AC/DC", "AC_DC"),
            ("Roni Size / Reprazent", "Roni Size _ Reprazent"),
            ("50 Cent F/ Mobb Deep", "50 Cent F_ Mobb Deep"),
            # '"' -> '_'
            ('Drumsound & Simon "Bassline" Smith',
             "Drumsound & Simon _Bassline_ Smith"),
            ('Diego "El Cigala"', "Diego _El Cigala_"),
        ):
            with self.subTest(folder):
                self.assertTrue(cli._name_matches_credit(api, folder))

    def test_it_composes_with_the_disambiguation_suffix(self):
        """Both rules apply at once: Discogs names the artist `Special D. (2)`
        and the folder is `Special D_`."""
        self.assertTrue(cli._name_matches_credit("Special D. (2)", "Special D_"))

    def test_it_composes_with_the_collaboration_split(self):
        """A sanitised name as one component of a multi-artist folder."""
        self.assertTrue(cli._name_matches_credit(
            'Lee "Scratch" Perry', "Lee _Scratch_ Perry, Mouse on Mars"))

    def test_an_underscore_is_not_a_wildcard(self):
        """Sanitising runs API->folder only. Nothing beets could not have
        written may match, so the existing negatives stand."""
        self.assertFalse(cli._name_matches_credit("AC", "AC_DC"))
        self.assertFalse(cli._name_matches_credit("DC", "AC_DC"))
        self.assertFalse(cli._name_matches_credit("Dev", "Dev_Null"))
        # A space is not in the replace map, so this is a different artist.
        self.assertFalse(cli._name_matches_credit("Dev Null", "Dev_Null"))
        # Interior periods survive; only a trailing one is replaced.
        self.assertFalse(cli._name_matches_credit("R.E.M.", "R_E_M_"))

    def test_the_spaced_underscore_separator_still_splits(self):
        """The credit splitter reads a SPACED `_` as two artists. Sanitising
        is tried first and only ever adds a whole-name match, so it must not
        cost the split."""
        self.assertTrue(cli._name_matches_credit("Ben Sims", "Ben Sims _ Mark Broom"))
        self.assertTrue(cli._name_matches_credit("Mark Broom", "Ben Sims _ Mark Broom"))

    def test_the_ALBUM_title_path_does_not_get_the_PATH_rung(self):
        """`_name_matches` also compares album titles, a different population
        with its own counter (album_tag_resolve_title_mismatch). The beets
        path map is NOT applied there; only the artist-credit path gets it."""
        self.assertFalse(cli._name_matches("R.E.M.", "R.E.M_"))
        self.assertFalse(cli._name_matches("AC/DC", "AC_DC"))

    def test_but_the_SPELLING_fold_does_reach_album_titles(self):
        """The honest half of the statement above. `_name_matches` is no
        longer a byte-exact compare -- it folds apostrophes and Unicode
        dashes -- and it is the shared primitive, so the album-title
        tie-break in `_resolve_album_tag_id` folds too.

        Intended: it turns "neither title matches, decline" into "one
        matches, pick it" far more often than into "both match, coin flip".
        Pinned here rather than left implied, because the comment that used
        to say "the primitive stays exact" was no longer true of it.
        """
        self.assertTrue(cli._name_matches("Rockin' Chair", "Rockin Chair"))
        self.assertTrue(cli._name_matches("Sgt. Pepper‐s", "Sgt. Pepper-s"))
        # Still not a free-for-all: a letter difference is still a mismatch,
        # and a title that folds to nothing must not equal another.
        self.assertFalse(cli._name_matches("Rockin' Chair", "Rockin Chairs"))
        self.assertFalse(cli._name_matches("'", "’’"))

    def test_the_beets_map_keeps_beets_own_ORDER(self):
        """The table's whole value is being byte-identical to beets, and
        order is part of that: beets applies `^-` LAST, after `\\s+$` and
        `^\\s+`, so a name that begins with whitespace-then-hyphen has the
        space stripped first and the hyphen replaced second. Applying `^-`
        early leaves "-Foo", which is not a directory beets ever wrote."""
        self.assertEqual(cli._beets_pathsafe(" -Foo"), "_Foo")
        self.assertEqual(cli._beets_pathsafe("-Foo"), "_Foo")
        # The rest of the map, unchanged.
        self.assertEqual(cli._beets_pathsafe("R.E.M."), "R.E.M_")
        self.assertEqual(cli._beets_pathsafe(".hidden"), "_hidden")
        self.assertEqual(cli._beets_pathsafe("Nu:Logic"), "Nu_Logic")
        self.assertEqual(cli._beets_pathsafe('Diego "El Cigala"'),
                         "Diego _El Cigala_")
        self.assertEqual(cli._beets_pathsafe("Roni Size / Reprazent"),
                         "Roni Size _ Reprazent")


def _ctx():
    """Minimal _CollectionCtx stand-in for the resolver helpers: they only
    touch .client (patched away) and the stats counter via _bump."""
    return SimpleNamespace(client=None, stats={}, stats_lock=threading.Lock())


class ResolveTagIdTest(unittest.TestCase):
    """The both-APIs disambiguation for numeric artist-id tags.

    beets writes a non-MB source's id into TXXX:MusicBrainz Album Artist Id,
    and a bare integer is ambiguous: it could be a Deezer artist id OR a
    Discogs artist id (the same integer can be valid on both). _resolve_tag_id
    must probe BOTH and disambiguate by name; if neither matches it must
    decline rather than guess. This matrix was previously untested."""

    def _resolve(self, tag_id, dir_name, *, deezer=None, discogs=None):
        ctx = _ctx()
        with patch.object(cli, "fetch_deezer_artist", return_value=deezer), \
             patch.object(cli, "fetch_discogs_artist", return_value=discogs):
            result = cli._resolve_tag_id(ctx, tag_id, dir_name)
        return result, ctx

    def test_deezer_only(self):
        r, _ = self._resolve(
            "10159994", "$uicideboy$",
            deezer={"name": "$uicideboy$"}, discogs=None,
        )
        self.assertEqual(r.source, "deezer")
        self.assertEqual(r.deezer_id, 10159994)
        self.assertIsNone(r.discogs_id)

    def test_discogs_only(self):
        r, _ = self._resolve(
            "555", "Some Band",
            deezer=None, discogs={"name": "Some Band"},
        )
        self.assertEqual(r.source, "discogs")
        self.assertEqual(r.discogs_id, 555)
        self.assertIsNone(r.deezer_id)

    def test_both_match_prefers_discogs(self):
        # Same integer is a valid artist on both services and both names
        # match — prefer Discogs, but keep the Deezer id as a cross-ref.
        r, _ = self._resolve(
            "777", "Collision",
            deezer={"name": "Collision"}, discogs={"name": "Collision"},
        )
        self.assertEqual(r.source, "discogs")
        self.assertEqual(r.discogs_id, 777)
        self.assertEqual(r.deezer_id, 777)

    def test_neither_name_matches_declines(self):
        r, ctx = self._resolve(
            "888", "Wanted Name",
            deezer={"name": "Wrong A"}, discogs={"name": "Wrong B"},
        )
        self.assertIsNone(r)
        self.assertEqual(ctx.stats.get("tag_resolve_name_mismatch"), 1)

    def test_both_not_found_declines(self):
        r, _ = self._resolve("999", "Nobody", deezer=None, discogs=None)
        self.assertIsNone(r)

    def test_collaboration_folder_resolves_via_component(self):
        # Integration of the _name_matches_credit fix: the Deezer name is one
        # contributor of a multi-artist folder. Must resolve, not decline.
        r, _ = self._resolve(
            "10159994", "$uicideboy$, Germ",
            deezer={"name": "$uicideboy$"}, discogs=None,
        )
        self.assertEqual(r.source, "deezer")
        self.assertEqual(r.deezer_id, 10159994)

    def test_uuid_takes_mb_path_without_probing_numeric_apis(self):
        uuid = "ef326b3d-61f0-4379-aca0-21237d696d63"
        ctx = _ctx()
        with patch.object(cli, "fetch_mb_artist",
                          return_value={"name": "$uicideboy$"}) as mb, \
             patch.object(cli, "fetch_deezer_artist") as dz, \
             patch.object(cli, "fetch_discogs_artist") as dg:
            r = cli._resolve_tag_id(ctx, uuid, "$uicideboy$")
        self.assertEqual(r.source, "musicbrainz")
        self.assertEqual(r.mb_id, uuid)
        mb.assert_called_once()
        dz.assert_not_called()
        dg.assert_not_called()


class ResolveAlbumTagIdTest(unittest.TestCase):
    """Same both-APIs disambiguation for numeric album-id tags, keyed on the
    album title instead of the artist name. Discogs releases resolve to their
    master; a standalone Discogs release (no master) declines because seekr
    only stores masters."""

    def _resolve(self, tag_id, album_title, *, deezer=None, discogs=None):
        ctx = _ctx()
        with patch.object(cli, "fetch_deezer_album", return_value=deezer), \
             patch.object(cli, "fetch_discogs_release", return_value=discogs):
            result = cli._resolve_album_tag_id(ctx, tag_id, album_title)
        return result, ctx

    def test_deezer_album(self):
        r, _ = self._resolve(
            "381580037", "DIRTIESTNASTIEST$UICIDE",
            deezer={"id": 381580037, "title": "DIRTIESTNASTIEST$UICIDE"},
            discogs=None,
        )
        self.assertEqual(r, {"deezer_album_id": 381580037})

    def test_discogs_release_resolves_to_master(self):
        r, _ = self._resolve(
            "12345", "The Record",
            deezer=None,
            discogs={"id": 12345, "title": "The Record", "master_id": 555},
        )
        self.assertEqual(r, {"discogs_master_id": 555})

    def test_discogs_standalone_declines(self):
        r, ctx = self._resolve(
            "12345", "The Record",
            deezer=None,
            discogs={"id": 12345, "title": "The Record", "master_id": None},
        )
        self.assertIsNone(r)
        self.assertEqual(ctx.stats.get("album_tag_resolve_discogs_standalone"), 1)

    def test_single_namespace_resolves_despite_title_mismatch(self):
        # The id resolves only on Deezer (discogs 404) — unambiguous, so it's
        # accepted even though the source title differs from the folder title.
        # This is what lets variant-title releases match by id.
        r, _ = self._resolve(
            "12345", "Wanted Title",
            deezer={"id": 12345, "title": "Different (Deluxe)"},
            discogs=None,
        )
        self.assertEqual(r, {"deezer_album_id": 12345})

    def test_both_namespaces_title_breaks_tie(self):
        # The integer is valid in both spaces; the matching title picks Discogs.
        r, _ = self._resolve(
            "12345", "The Record",
            deezer={"id": 12345, "title": "Something Else"},
            discogs={"id": 12345, "title": "The Record", "master_id": 555},
        )
        self.assertEqual(r, {"discogs_master_id": 555})

    def test_both_namespaces_neither_title_matches_declines(self):
        # Valid in both spaces, neither title matches → genuinely ambiguous.
        r, ctx = self._resolve(
            "12345", "Wanted Title",
            deezer={"id": 12345, "title": "Deezer Title"},
            discogs={"id": 12345, "title": "Discogs Title", "master_id": 555},
        )
        self.assertIsNone(r)
        self.assertEqual(ctx.stats.get("album_tag_resolve_title_mismatch"), 1)


class _FakeResp:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body
        self.text = str(body)

    def json(self):
        return self._body


class RequestTolerateLogLevelTest(unittest.TestCase):
    """A `tolerate`d status code (e.g. 404 on a source-probe lookup that
    legitimately misses on the wrong service) must still return a
    _RequestFailed but log at DEBUG, so the dual-API disambiguation probes
    don't flood the reimport log with ERROR lines that aren't failures."""

    def _client_returning(self, status_code, body):
        c = cli.SeekrClient("http://test")
        c.session = SimpleNamespace(
            request=lambda *a, **k: _FakeResp(status_code, body),
        )
        return c

    def _levels_for(self, records, needle):
        return {r.levelno for r in records if needle in r.getMessage()}

    def test_tolerated_404_logs_debug_not_error(self):
        c = self._client_returning(404, {"detail": "Artist not found on source"})
        with self.assertLogs(cli.log, level="DEBUG") as cm:
            res = c.get("/sources/discogs/artists/10159994", tolerate=(404,))
        self.assertTrue(cli.request_failed(res))
        self.assertEqual(res.status_code, 404)
        levels = self._levels_for(cm.records, "discogs/artists")
        self.assertIn(logging.DEBUG, levels)
        self.assertNotIn(logging.ERROR, levels)

    def test_untolerated_404_still_logs_error(self):
        c = self._client_returning(404, {"detail": "nope"})
        with self.assertLogs(cli.log, level="DEBUG") as cm:
            res = c.get("/artists/999")
        self.assertEqual(res.status_code, 404)
        self.assertIn(logging.ERROR, self._levels_for(cm.records, "/artists/999"))

    def test_tolerate_does_not_cover_other_statuses(self):
        # A 500 stays an ERROR even when 404 is tolerated.
        c = self._client_returning(500, {"detail": "boom"})
        with self.assertLogs(cli.log, level="DEBUG") as cm:
            res = c.get("/sources/discogs/artists/1", tolerate=(404,))
        self.assertEqual(res.status_code, 500)
        self.assertIn(logging.ERROR, self._levels_for(cm.records, "discogs/artists/1"))


# A real, syncable MP3: MPEG-1 Layer III, 128 kbps, 44.1 kHz, no padding
# gives 417-byte frames, and mutagen needs several CONSECUTIVE valid frames
# before it will report a duration. A lone header followed by zeros raises
# HeaderNotFoundError -- and since duration is read from the decoded audio
# header rather than a tag, a fixture that cannot be decoded silently tests
# nothing.
_MP3_FRAME = b"\xff\xfb\x90\x00" + b"\x00" * 413
_SILENT_MP3 = _MP3_FRAME * 40      # ~1.04 s


class ReleaseKeyReadingTest(unittest.TestCase):
    """Frame names verified against beets' own MediaFile, not assumed.

    isrc -> TSRC, barcode -> TXXX:BARCODE, catalognum -> TXXX:CATALOGNUMBER
    *or* TXXX:CATALOGID *or* TXXX:DISCOGS_CATALOG, label -> TPUB and
    TXXX:label. Duration is not a tag at all -- TLEN is absent everywhere --
    so it comes from the decoded audio header.
    """

    @staticmethod
    def _tagged(directory, **frames):
        """Write a minimal MP3 carrying the requested frames."""
        from mutagen.id3 import ID3, TPUB, TSRC, TXXX
        path = Path(directory) / "01 Track.mp3"
        path.write_bytes(_SILENT_MP3)
        tags = ID3()
        if "isrc" in frames:
            tags.add(TSRC(encoding=3, text=[frames["isrc"]]))
        if "label_tpub" in frames:
            tags.add(TPUB(encoding=3, text=[frames["label_tpub"]]))
        for desc in ("BARCODE", "CATALOGNUMBER", "CATALOGID",
                     "DISCOGS_CATALOG", "label"):
            if desc in frames:
                tags.add(TXXX(encoding=3, desc=desc, text=[frames[desc]]))
        tags.save(str(path))
        return path

    def _keys(self, path):
        from mutagen.id3 import ID3, ID3NoHeaderError
        return cli._read_release_keys_from_file(path, ID3, ID3NoHeaderError)

    def test_reads_isrc_from_tsrc(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._tagged(tmp, isrc="GBDUW0000059")
            self.assertEqual(self._keys(p).get("isrc"), "GBDUW0000059")

    def test_reads_barcode_and_catalognumber_from_txxx(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._tagged(tmp, BARCODE="724384960629",
                             CATALOGNUMBER="7243 8496062 9", label="Virgin")
            keys = self._keys(p)
            self.assertEqual(keys.get("barcode"), "724384960629")
            self.assertEqual(keys.get("catalognum"), "7243 8496062 9")
            self.assertEqual(keys.get("label"), "Virgin")

    def test_reads_the_discogs_catalogue_spellings(self):
        """P0.7: beets writes CATALOGID and DISCOGS_CATALOG too. A reader
        matching only CATALOGNUMBER silently misses the Discogs-sourced
        releases -- the population the catno route is weakest for anyway."""
        for desc in ("CATALOGID", "DISCOGS_CATALOG"):
            with tempfile.TemporaryDirectory() as tmp:
                p = self._tagged(tmp, **{desc: "WAP 300"}, label="Warp")
                self.assertEqual(
                    self._keys(p).get("catalognum"), "WAP 300",
                    f"{desc} must be read as a catalogue number")

    def test_label_falls_back_to_tpub(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._tagged(tmp, label_tpub="Warp")
            self.assertEqual(self._keys(p).get("label"), "Warp")

    def test_no_label_sentinel_is_not_a_label(self):
        """Measured in the wild: TPUB carries the literal '[no label]'."""
        with tempfile.TemporaryDirectory() as tmp:
            p = self._tagged(tmp, label_tpub="[no label]")
            self.assertIsNone(self._keys(p).get("label"))

    def test_multi_valued_isrc_is_reduced_to_one(self):
        """beets joins multi-values with ';' and a track legitimately carries
        several ISRCs. A joined string is not an identifier -- /ws/2/isrc/
        and /track/isrc: each resolve ONE and would 404 on the pair."""
        with tempfile.TemporaryDirectory() as tmp:
            p = self._tagged(tmp, isrc="GBAHT1305744;GBDUW0000053")
            self.assertEqual(self._keys(p).get("isrc"), "GBAHT1305744")

    def test_catno_without_a_label_is_dropped(self):
        """'001' is thousands of releases across labels; the pair is the key."""
        with tempfile.TemporaryDirectory() as tmp:
            p = self._tagged(tmp, CATALOGNUMBER="001")
            self.assertIsNone(self._keys(p).get("catalognum"))

    def test_missing_frames_return_an_empty_dict_not_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._tagged(tmp)
            self.assertEqual(self._keys(p), {})

    def test_unreadable_file_degrades_to_empty(self):
        """mutagen is a hard dep of import-collection but only best-effort
        for scan; the reference set must degrade to absent, never crash."""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "not-audio.mp3"
            p.write_bytes(b"definitely not an mp3")
            self.assertEqual(self._keys(p), {})

    def test_absent_id3_module_degrades_to_empty(self):
        """scan() passes ID3=None when mutagen is missing."""
        self.assertEqual(
            cli._read_release_keys_from_file(Path("/nope"), None, None), {})


class TrackSignalTest(unittest.TestCase):
    def _album(self, directory, count=2):
        from mutagen.id3 import ID3, TIT2
        for i in range(1, count + 1):
            path = Path(directory) / f"{i:02d} Track.mp3"
            path.write_bytes(_SILENT_MP3)
            tags = ID3()
            tags.add(TIT2(encoding=3, text=[f"Song {i}"]))
            tags.save(str(path))
        return Path(directory)

    def test_reads_titles_and_durations_for_every_file(self):
        from mutagen import File as MutagenFile
        with tempfile.TemporaryDirectory() as tmp:
            album = self._album(tmp, count=3)
            titles, durations = cli._read_track_signal(album, MutagenFile)
        self.assertEqual(titles, ["Song 1", "Song 2", "Song 3"])
        self.assertEqual(len(durations), 3)
        self.assertTrue(all(d > 0 for d in durations),
                        "duration comes from the audio header, not a tag")

    def test_returns_paired_lists_or_nothing(self):
        """The bridge matches title and duration together, so a partial read
        must not return lists that do not line up."""
        from mutagen import File as MutagenFile
        with tempfile.TemporaryDirectory() as tmp:
            album = self._album(tmp, count=2)
            (Path(tmp) / "junk.mp3").write_bytes(b"not audio at all")
            titles, durations = cli._read_track_signal(album, MutagenFile)
        self.assertEqual(len(titles), len(durations))

    def test_missing_mutagen_degrades_to_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(cli._read_track_signal(Path(tmp), None), ([], []))

    def test_unreadable_directory_degrades_to_empty(self):
        from mutagen import File as MutagenFile
        self.assertEqual(
            cli._read_track_signal(Path("/definitely/not/here"), MutagenFile),
            ([], []))


class FillTrackSignalsTest(unittest.TestCase):
    """Stage 3's evidence has to exist before stage 3 can be built.

    `_fill_track_signals` used to read a tracklist only for an album carrying
    NO global identifier -- correct for stage 1, which is what it was written
    for, and exactly wrong for stage 3: **a tie needs stage-1 answers and
    stage-1 answers need a global key**, so the two conditions are
    complements. Measured over the artists whose ties catalogue overlap leaves
    undecided: 357 artists, 454 releases, and ZERO carried no global key. The
    reference set therefore held no tracklist for a single member of the
    population stage 3 exists to serve (C96).
    """

    def _album(self, directory, name, count=3):
        from mutagen.id3 import ID3, TIT2
        album = Path(directory) / name
        album.mkdir()
        for i in range(1, count + 1):
            path = album / f"{i:02d} Track.mp3"
            path.write_bytes(_SILENT_MP3)
            tags = ID3()
            tags.add(TIT2(encoding=3, text=[f"Song {i}"]))
            tags.save(str(path))
        return album

    def test_an_album_carrying_a_global_key_STILL_gets_a_tracklist(self):
        """The change. Before it, this album was skipped precisely because it
        was the kind that produces ties."""
        from mutagen import File as MutagenFile
        with tempfile.TemporaryDirectory() as tmp:
            album = self._album(tmp, "Record")
            meta = cli.AlbumMeta(title="Record", year=None, path=str(album),
                                 isrc="USEE19901213", barcode="067003120753",
                                 mb_release_group_ids=["rg-1"])
            cli._fill_track_signals([meta], MutagenFile)
        self.assertEqual(meta.track_titles, ["Song 1", "Song 2", "Song 3"])
        self.assertEqual(len(meta.track_durations), 3)

    def test_an_album_with_no_key_still_gets_one(self):
        """The old behaviour must not regress: these are the albums stage 1
        cannot route and the track bridge exists for."""
        from mutagen import File as MutagenFile
        with tempfile.TemporaryDirectory() as tmp:
            album = self._album(tmp, "Record")
            meta = cli.AlbumMeta(title="Record", year=None, path=str(album))
            cli._fill_track_signals([meta], MutagenFile)
        self.assertEqual(len(meta.track_titles), 3)

    def test_the_read_is_capped_per_album(self):
        """A 200-track box set must not dominate a collection parse. Reading
        the first N is safe for the comparison that uses this: containment is
        measured over OUR comparable tracks, so a truncated anchor tests a
        smaller set rather than a wrong one -- the opposite of the candidate
        side, where truncation is a floor and abstains (5.7.3.2)."""
        from mutagen import File as MutagenFile
        with tempfile.TemporaryDirectory() as tmp:
            album = self._album(tmp, "Box", count=cli._TRACK_SIGNAL_FILE_CAP + 6)
            meta = cli.AlbumMeta(title="Box", year=None, path=str(album))
            cli._fill_track_signals([meta], MutagenFile)
        self.assertEqual(len(meta.track_titles), cli._TRACK_SIGNAL_FILE_CAP)
        self.assertEqual(len(meta.track_durations),
                         cli._TRACK_SIGNAL_FILE_CAP)

    def test_the_cap_still_clears_the_stage_3_floor(self):
        """A cap below MIN_TRACKS_TO_COMPARE would make the whole read
        pointless, so the two constants are pinned against each other."""
        import identityproof
        self.assertGreaterEqual(cli._TRACK_SIGNAL_FILE_CAP,
                                identityproof.MIN_TRACKS_TO_COMPARE)

    def test_missing_mutagen_leaves_the_metas_alone(self):
        meta = cli.AlbumMeta(title="R", year=None, path="/nope")
        cli._fill_track_signals([meta], None)
        self.assertEqual(meta.track_titles, [])

    def test_the_scan_cache_version_moved_with_the_shape(self):
        """A cached parse from before this change holds no track signals for
        keyed albums, and `_load_scan_cache` rejects on version alone -- so
        the version MUST move or every cached collection silently keeps the
        old, stage-3-blind reference sets."""
        self.assertGreaterEqual(cli._SCAN_CACHE_VERSION, 7)


if __name__ == "__main__":
    unittest.main()


#: A 42-byte FLAC: the "fLaC" marker plus a last-block STREAMINFO. It decodes
#: to no audio, which is fine -- these tests are about the tag block, and
#: mutagen will happily attach and re-read a real VorbisComment on it. Using a
#: real file rather than a fake MutagenFile is deliberate: the fakes in this
#: repo have twice verified an assumption instead of the code, and "how does a
#: Vorbis comment come back" is exactly the kind of question a fake answers
#: with whatever the author believed.
def _minimal_flac_bytes():
    import struct
    si = bytearray(34)
    struct.pack_into(">HH", si, 0, 4096, 4096)      # min/max blocksize
    rate, channels, bps, total_samples = 44100, 2, 16, 0
    packed = ((rate << 44) | ((channels - 1) << 41)
              | ((bps - 1) << 36) | total_samples)
    si[10:18] = packed.to_bytes(8, "big")
    return b"fLaC" + bytes([0x80]) + (34).to_bytes(3, "big") + bytes(si)


class VorbisTagReadersTest(unittest.TestCase):
    """The CLI's tag readers, on FLAC.

    They were ID3-only. Production is 99.97% MP3 (C16) so that cost nothing
    today, but the download pipeline emits whatever format the peer had -- in
    the test environment 90% FLAC -- so the collection's mix drifts and
    `import-collection` degrades toward 100% name-search resolution, which is
    §1.2's defect arriving by attrition rather than by a bug.

    Field names were read off a real beets-tagged FLAC from the download
    pipeline, not assumed. Two findings from doing that are asserted below:
    beets writes the FULL field set, so absent values arrive as empty strings
    rather than missing keys; and `genre` is comma-separated.
    """

    def _flac(self, directory, **tags):
        from mutagen.flac import FLAC
        path = Path(directory) / "01 Track.flac"
        path.write_bytes(_minimal_flac_bytes())
        handle = FLAC(str(path))
        for key, value in tags.items():
            handle[key] = value if isinstance(value, list) else [value]
        handle.save()
        return path

    @staticmethod
    def _mutagen_file():
        from mutagen import File as MutagenFile
        return MutagenFile

    # -- artist ids ----------------------------------------------------

    def test_reads_the_album_artist_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._flac(tmp, musicbrainz_albumartistid="mb-album-artist")
            self.assertEqual(
                cli._read_artist_ids_from_file(p, None, None,
                                               self._mutagen_file()),
                ["mb-album-artist"])

    def test_album_artist_id_is_preferred_over_the_track_artist_id(self):
        """Same precedence as the ID3 reader: a featured guest on one track
        must not become the folder's artist."""
        with tempfile.TemporaryDirectory() as tmp:
            p = self._flac(tmp, musicbrainz_albumartistid="album-artist",
                           musicbrainz_artistid="track-artist")
            self.assertEqual(
                cli._read_artist_ids_from_file(p, None, None,
                                               self._mutagen_file()),
                ["album-artist"])

    def test_falls_back_to_the_track_artist_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._flac(tmp, musicbrainz_artistid="track-artist")
            self.assertEqual(
                cli._read_artist_ids_from_file(p, None, None,
                                               self._mutagen_file()),
                ["track-artist"])

    def test_an_empty_artist_id_is_not_an_id(self):
        """beets writes the whole field set, so a FLAC it tagged carries
        musicbrainz_albumartistid='' when it knows none. Measured on a real
        file -- a reader keeping those hands empty strings to the resolver."""
        with tempfile.TemporaryDirectory() as tmp:
            p = self._flac(tmp, musicbrainz_albumartistid="",
                           musicbrainz_artistid="")
            self.assertEqual(
                cli._read_artist_ids_from_file(p, None, None,
                                               self._mutagen_file()), [])

    # -- album ids -----------------------------------------------------

    def test_reads_the_release_group_and_album_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._flac(tmp, musicbrainz_releasegroupid="rg-1",
                           musicbrainz_albumid="alb-1")
            self.assertEqual(
                cli._read_album_ids_from_file(p, None, None,
                                              self._mutagen_file()),
                (["rg-1"], ["alb-1"]))

    def test_missing_album_ids_are_two_empty_lists(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._flac(tmp, title="x")
            self.assertEqual(
                cli._read_album_ids_from_file(p, None, None,
                                              self._mutagen_file()),
                ([], []))

    # -- compilation ---------------------------------------------------

    def test_the_compilation_flag_is_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._flac(tmp, compilation="1")
            self.assertTrue(cli._read_is_compilation(
                p, None, None, self._mutagen_file()))

    def test_compilation_zero_is_NOT_a_compilation(self):
        """beets writes compilation=0 rather than omitting it. A truthiness
        check would mark every beets-tagged FLAC a compilation and make scan
        skip the whole album -- measured on a real file."""
        with tempfile.TemporaryDirectory() as tmp:
            p = self._flac(tmp, compilation="0")
            self.assertFalse(cli._read_is_compilation(
                p, None, None, self._mutagen_file()))

    # -- genres --------------------------------------------------------

    def test_reads_a_single_genre(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._flac(tmp, genre="Trip-Hop")
            self.assertEqual(
                cli._read_genres_from_file(p, None, None,
                                           self._mutagen_file()), ["Trip-Hop"])

    def test_a_comma_separated_genre_is_split(self):
        """Measured on a real beets-tagged FLAC: genre='Dance, Électronique'.
        _split_multi_value knows ';' and '/', so without the comma split the
        pair arrives as one invented genre that matches nothing."""
        with tempfile.TemporaryDirectory() as tmp:
            p = self._flac(tmp, genre="Dance, Electronique")
            self.assertEqual(
                cli._read_genres_from_file(p, None, None,
                                           self._mutagen_file()),
                ["Dance", "Electronique"])

    def test_genres_are_deduplicated_case_insensitively(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._flac(tmp, genre="Rock, rock, Pop")
            self.assertEqual(
                cli._read_genres_from_file(p, None, None,
                                           self._mutagen_file()),
                ["Rock", "Pop"])

    def test_an_empty_genre_is_no_genre(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self._flac(tmp, genre="")
            self.assertEqual(
                cli._read_genres_from_file(p, None, None,
                                           self._mutagen_file()), [])

    # -- degradation ---------------------------------------------------

    def test_release_keys_still_work_on_the_same_file(self):
        """A3 built this one; it must keep working through the refactor that
        gave the other four the same fallback."""
        with tempfile.TemporaryDirectory() as tmp:
            p = self._flac(tmp, isrc="GBDUW0000059", barcode="724384960629",
                           catalognumber="7243 8496062 9", label="Virgin")
            keys = cli._read_release_keys_from_file(
                p, None, None, self._mutagen_file())
            self.assertEqual(keys.get("isrc"), "GBDUW0000059")
            self.assertEqual(keys.get("barcode"), "724384960629")
            self.assertEqual(keys.get("label"), "Virgin")

    def test_no_mutagen_degrades_to_empty_for_every_reader(self):
        """scan runs with only `requests` installed and must not crash."""
        nowhere = Path("/definitely/not/here.flac")
        self.assertEqual(
            cli._read_artist_ids_from_file(nowhere, None, None, None), [])
        self.assertEqual(
            cli._read_album_ids_from_file(nowhere, None, None, None), ([], []))
        self.assertFalse(
            cli._read_is_compilation(nowhere, None, None, None))
        self.assertEqual(
            cli._read_genres_from_file(nowhere, None, None, None), [])

    def test_an_unreadable_file_degrades_to_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "not-audio.flac"
            p.write_bytes(b"definitely not a flac")
            self.assertEqual(
                cli._read_artist_ids_from_file(p, None, None,
                                               self._mutagen_file()), [])

    def test_an_mp3_still_goes_down_the_id3_path(self):
        """The fallback must not shadow ID3. The collection is 99.97% MP3 and
        that is still where these readers earn their keep."""
        from mutagen.id3 import ID3, ID3NoHeaderError, TXXX
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "01 Track.mp3"
            path.write_bytes(_SILENT_MP3)
            tags = ID3()
            tags.add(TXXX(encoding=3, desc="MusicBrainz Album Artist Id",
                          text=["from-id3"]))
            tags.save(str(path))
            self.assertEqual(
                cli._read_artist_ids_from_file(
                    path, ID3, ID3NoHeaderError, self._mutagen_file()),
                ["from-id3"])


class ResolveTagIdReasonsTest(unittest.TestCase):
    """B0: the reason sink. _resolve_tag_id rejects for five distinct
    reasons and the caller could not previously tell them apart."""

    def test_unknown_format_reason(self):
        ctx = _ctx()
        reasons: list[str] = []
        r = cli._resolve_tag_id(ctx, "not-an-id", "Some Artist", reasons=reasons)
        self.assertIsNone(r)
        self.assertEqual(reasons, ["not-an-id:unknown_format"])

    def test_various_artists_uuid_reason(self):
        ctx = _ctx()
        va = next(iter(cli._VA_MB_UUIDS))
        reasons: list[str] = []
        r = cli._resolve_tag_id(ctx, va, "Various Artists", reasons=reasons)
        self.assertIsNone(r)
        self.assertEqual(reasons, [f"{va}:va_uuid"])

    def test_mb_404_reason(self):
        ctx = _ctx()
        uuid = "11111111-2222-3333-4444-555555555555"
        reasons: list[str] = []
        with patch.object(cli, "fetch_mb_artist", return_value=None):
            r = cli._resolve_tag_id(ctx, uuid, "Nobody", reasons=reasons)
        self.assertIsNone(r)
        self.assertEqual(reasons, [f"{uuid}:mb_404"])

    def test_numeric_name_mismatch_reason(self):
        ctx = _ctx()
        reasons: list[str] = []
        with patch.object(cli, "fetch_deezer_artist",
                          return_value={"name": "Totally Different"}), \
             patch.object(cli, "fetch_discogs_artist",
                          return_value={"name": "Also Different"}):
            r = cli._resolve_tag_id(ctx, "12345", "Real Artist", reasons=reasons)
        self.assertIsNone(r)
        self.assertEqual(reasons, ["12345:name_mismatch"])

    def test_no_reason_appended_on_success(self):
        ctx = _ctx()
        uuid = "11111111-2222-3333-4444-555555555555"
        reasons: list[str] = []
        with patch.object(cli, "fetch_mb_artist", return_value={"name": "X"}):
            r = cli._resolve_tag_id(ctx, uuid, "X", reasons=reasons)
        self.assertIsNotNone(r)
        self.assertEqual(reasons, [])

    def test_sink_is_optional_and_defaults_to_none(self):
        """The three existing production call sites pass no sink."""
        ctx = _ctx()
        self.assertIsNone(cli._resolve_tag_id(ctx, "not-an-id", "A"))
        self.assertEqual(ctx.stats.get("tag_resolve_unknown_format"), 1)


class ResolveFromTagsReasonsTest(unittest.TestCase):
    def test_collects_one_reason_per_rejected_id(self):
        ctx = _ctx()
        ctx.monitored_by_mb = {}
        ctx.monitored_by_discogs = {}
        ctx.monitored_by_deezer = {}
        reasons: list[str] = []
        out = cli._resolve_from_tags(
            ctx, ["bad-one", "bad-two"], "Some Artist", reasons=reasons)
        self.assertEqual(out, [])
        self.assertEqual(
            reasons, ["bad-one:unknown_format", "bad-two:unknown_format"])


class RecordFallbackTest(unittest.TestCase):
    @staticmethod
    def _ctx():
        return SimpleNamespace(fallback=[], fallback_lock=threading.Lock())

    def test_appends_record(self):
        ctx = self._ctx()
        rec = cli._FallbackRecord(
            artist_dir="A", album_title="T", year=1999, path="A/T",
            reason="no_tag_ids", outcome="unresolved",
            tag_ids=[], tag_failures=[],
            bound_source=None, bound_id=None, bound_name=None,
        )
        cli._record_fallback(ctx, rec)
        self.assertEqual(len(ctx.fallback), 1)
        self.assertIs(ctx.fallback[0], rec)

    def test_thread_safe_under_concurrent_appends(self):
        ctx = self._ctx()

        def worker(n):
            for i in range(50):
                cli._record_fallback(ctx, cli._FallbackRecord(
                    artist_dir=f"A{n}", album_title=str(i), year=None,
                    path=f"A{n}/{i}", reason="no_tag_ids",
                    outcome="unresolved", tag_ids=[], tag_failures=[],
                    bound_source=None, bound_id=None, bound_name=None,
                ))

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(ctx.fallback), 400)


class ResolveOrAddFallbackRecordingTest(unittest.TestCase):
    """B0: the record is written at the two sites where a folder stops
    being tag-bound -- no tag ids at all, and tag ids that will not bind."""

    def _ctx(self):
        return SimpleNamespace(
            client=None, stats={}, stats_lock=threading.Lock(),
            fallback=[], fallback_lock=threading.Lock(),
            unmatched=[], unmatched_lock=threading.Lock(),
            monitored_by_mb={}, monitored_by_discogs={},
            monitored_by_deezer={}, monitored_by_name={},
            monitored_by_name_all={}, monitored_by_path_fold={},
            monitored_lock=threading.Lock(),
            dry_run=True, monitor_mode="all", music_root=None,
        )

    def _album(self, **kw):
        base = dict(title="An Album", year=2001, path="/music/A/An Album")
        base.update(kw)
        return cli.AlbumMeta(**base)

    def test_no_tag_ids_records_reason_and_outcome(self):
        ctx = self._ctx()
        album = self._album(artist_ids=[])
        with patch.object(cli, "_resolve_from_name", return_value=None):
            cli._resolve_or_add_for_album(
                ctx, "An Artist", album, collect_fallback=True)
        self.assertEqual(len(ctx.fallback), 1)
        rec = ctx.fallback[0]
        self.assertEqual(rec.reason, "no_tag_ids")
        self.assertEqual(rec.outcome, "unresolved")
        self.assertEqual(rec.path, "/music/A/An Album")
        self.assertEqual(rec.tag_ids, [])

    def test_unresolvable_tag_ids_carry_per_id_failures(self):
        ctx = self._ctx()
        album = self._album(artist_ids=["bad-one"])
        with patch.object(cli, "_resolve_from_name", return_value=None):
            cli._resolve_or_add_for_album(
                ctx, "An Artist", album, collect_fallback=True)
        rec = ctx.fallback[0]
        self.assertEqual(rec.reason, "tag_ids_unresolvable")
        self.assertEqual(rec.tag_ids, ["bad-one"])
        self.assertEqual(rec.tag_failures, ["bad-one:unknown_format"])

    def test_name_search_success_records_the_guess_it_bound_to(self):
        """The whole point of B0: these are invisible today."""
        ctx = self._ctx()
        album = self._album(artist_ids=[])
        guess = cli.ResolvedArtist(
            source="discogs", source_artist_id="999",
            name="Guessed Artist", discogs_id=999,
            origins={"discogs_id": "name"},
        )
        with patch.object(cli, "_resolve_from_name", return_value=guess):
            cli._resolve_or_add_for_album(
                ctx, "An Artist", album, collect_fallback=True)
        rec = ctx.fallback[0]
        self.assertEqual(rec.outcome, "name_search")
        self.assertEqual(rec.bound_source, "discogs")
        self.assertEqual(rec.bound_id, "999")
        self.assertEqual(rec.bound_name, "Guessed Artist")

    def test_records_nothing_when_tags_resolve(self):
        ctx = self._ctx()
        album = self._album(artist_ids=["11111111-2222-3333-4444-555555555555"])
        ok = cli.ResolvedArtist(
            source="musicbrainz",
            source_artist_id="11111111-2222-3333-4444-555555555555",
            name="Real", mb_id="11111111-2222-3333-4444-555555555555",
        )
        with patch.object(cli, "_resolve_from_tags", return_value=[ok]):
            cli._resolve_or_add_for_album(
                ctx, "Real", album, collect_fallback=True)
        self.assertEqual(ctx.fallback, [])

    def test_disabled_by_default(self):
        ctx = self._ctx()
        album = self._album(artist_ids=[])
        with patch.object(cli, "_resolve_from_name", return_value=None):
            cli._resolve_or_add_for_album(ctx, "An Artist", album)
        self.assertEqual(ctx.fallback, [])


class BucketSkipFallbackRecordingTest(unittest.TestCase):
    def test_skipped_bucket_folder_records_every_album(self):
        # The bucket folder is also HELD as a local placeholder now, so the
        # double needs the two fields that path reads: music_root (album paths
        # are reported relative to it) and a client to post to. The posted
        # payload is asserted in tests/test_seekr_scan.py; here it only has to
        # not get in the way of the fallback records.
        posts = []
        ctx = SimpleNamespace(
            client=SimpleNamespace(
                post=lambda path, payload=None, **kw: posts.append(path)
                or {"status": "ok", "artist_id": 1, "albums": []}),
            dry_run=False, music_root=Path("/music"),
            stats={}, stats_lock=threading.Lock(),
            fallback=[], fallback_lock=threading.Lock(),
        )
        albums = {
            "V1": cli.AlbumMeta(title="V1", year=2000, path="/music/VA/V1"),
            "V2": cli.AlbumMeta(title="V2", year=2001, path="/music/VA/V2"),
        }
        cli._process_collection_artist(
            ctx, "Various Artists", albums, collect_fallback=True)
        self.assertEqual(posts, ["/artists/local"])
        self.assertEqual(len(ctx.fallback), 2)
        self.assertTrue(
            all(r.reason == "skipped_bucket" and r.outcome == "skipped"
                for r in ctx.fallback))
        self.assertEqual(
            sorted(r.path for r in ctx.fallback),
            ["/music/VA/V1", "/music/VA/V2"])


class RenderFallbackReportTest(unittest.TestCase):
    def _rec(self, **kw):
        base = dict(
            artist_dir="A", album_title="T", year=1999, path="/m/A/T",
            reason="no_tag_ids", outcome="unresolved",
            tag_ids=[], tag_failures=[],
            bound_source=None, bound_id=None, bound_name=None,
        )
        base.update(kw)
        return cli._FallbackRecord(**base)

    def test_header_and_column_order(self):
        body = cli._render_fallback_report(
            [self._rec()], music_root=Path("/m"), total_albums=100)
        header = [ln for ln in body.splitlines() if not ln.startswith("#")][0]
        self.assertEqual(header.split("\t"), [
            "reason", "outcome", "artist_dir", "album_title", "year",
            "path", "tag_ids", "tag_failures", "bound_source",
            "bound_id", "bound_name",
        ])

    def test_row_values(self):
        body = cli._render_fallback_report(
            [self._rec(reason="tag_ids_unresolvable", outcome="name_search",
                       tag_ids=["1", "2"], tag_failures=["1:mb_404"],
                       bound_source="discogs", bound_id="999",
                       bound_name="Guess")],
            music_root=Path("/m"), total_albums=100)
        row = [ln for ln in body.splitlines() if not ln.startswith("#")][1]
        self.assertEqual(row.split("\t"), [
            "tag_ids_unresolvable", "name_search", "A", "T", "1999",
            "/m/A/T", "1|2", "1:mb_404", "discogs", "999", "Guess",
        ])

    def test_none_year_renders_empty(self):
        body = cli._render_fallback_report(
            [self._rec(year=None)], music_root=Path("/m"), total_albums=1)
        row = [ln for ln in body.splitlines() if not ln.startswith("#")][1]
        self.assertEqual(row.split("\t")[4], "")

    def test_rows_sorted_deterministically(self):
        body = cli._render_fallback_report(
            [self._rec(reason="skipped_bucket", artist_dir="Z"),
             self._rec(reason="no_tag_ids", artist_dir="M"),
             self._rec(reason="no_tag_ids", artist_dir="B")],
            music_root=Path("/m"), total_albums=3)
        rows = [ln for ln in body.splitlines() if not ln.startswith("#")][1:]
        self.assertEqual([r.split("\t")[2] for r in rows], ["B", "M", "Z"])

    def test_embedded_tabs_and_newlines_are_neutralised(self):
        """A tab in a folder name would silently shift every later column."""
        body = cli._render_fallback_report(
            [self._rec(artist_dir="bad\tname", album_title="two\nlines")],
            music_root=Path("/m"), total_albums=1)
        rows = [ln for ln in body.splitlines() if not ln.startswith("#")][1:]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].split("\t")[2], "bad name")
        self.assertEqual(rows[0].split("\t")[3], "two lines")

    def test_counts_by_reason_in_the_comment_header(self):
        body = cli._render_fallback_report(
            [self._rec(reason="no_tag_ids"),
             self._rec(reason="no_tag_ids"),
             self._rec(reason="skipped_bucket")],
            music_root=Path("/m"), total_albums=1000)
        self.assertIn("3 of 1000 albums", body)
        self.assertIn("no_tag_ids=2", body)
        self.assertIn("skipped_bucket=1", body)

    def test_empty_records_still_renders_a_header(self):
        body = cli._render_fallback_report(
            [], music_root=Path("/m"), total_albums=10)
        self.assertIn("reason\toutcome", body)
        self.assertIn("0 of 10 albums", body)


class FallbackReportWiringTest(unittest.TestCase):
    def test_writer_round_trips_through_write_summary_file(self):
        """The report reuses the atomic writer, so a half-written file
        cannot be read back as a complete work list."""
        rec = cli._FallbackRecord(
            artist_dir="A", album_title="T", year=1999, path="/m/A/T",
            reason="no_tag_ids", outcome="unresolved",
        )
        body = cli._render_fallback_report(
            [rec], music_root=Path("/m"), total_albums=1)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "nested" / "fallback.tsv"
            written = cli._write_summary_file(target, body)
            self.assertEqual(written, target)
            self.assertEqual(target.read_text(encoding="utf-8"), body)
            self.assertIn("no_tag_ids", target.read_text(encoding="utf-8"))

    def test_run_import_collection_accepts_fallback_report(self):
        import inspect
        sig = inspect.signature(cli._run_import_collection)
        self.assertIn("fallback_report", sig.parameters)
        self.assertIsNone(sig.parameters["fallback_report"].default)

    def test_process_collection_artist_forwards_the_flag(self):
        import inspect
        sig = inspect.signature(cli._process_collection_artist)
        self.assertIn("collect_fallback", sig.parameters)
        self.assertIs(sig.parameters["collect_fallback"].default, False)


class HttpTimeoutTest(unittest.TestCase):
    """`POST /artists` makes the server add AND initial-sync an artist inline
    (50-200 requests, more once A5 proves ids), and POST is deliberately
    excluded from the retry allowlist because re-sending it double-adds. So a
    client read timeout is unrecoverable: the row is written, the CLI is told
    nothing, and the folder goes unowned. Production hit exactly that -- one
    add ran 771s against the 300s default.

    The timeout was hardcoded with no way to raise it, which is the whole
    point of these tests: a collection host with no .env can now pass
    SEEKR_HTTP_TIMEOUT through `docker exec -e` or compose `environment:`.
    """

    def _resolve(self, value):
        env = {} if value is None else {"SEEKR_HTTP_TIMEOUT": value}
        with patch.dict(os.environ, env, clear=False):
            if value is None:
                os.environ.pop("SEEKR_HTTP_TIMEOUT", None)
            return cli._default_http_timeout()

    def test_absent_keeps_todays_default(self):
        self.assertEqual(self._resolve(None), cli.SeekrClient.DEFAULT_TIMEOUT)

    def test_env_raises_it(self):
        self.assertEqual(self._resolve("900"), 900)

    def test_invalid_is_warned_and_ignored(self):
        with self.assertLogs(cli.log, level="WARNING") as caught:
            self.assertEqual(self._resolve("fifteen minutes"),
                             cli.SeekrClient.DEFAULT_TIMEOUT)
        self.assertIn("SEEKR_HTTP_TIMEOUT", "".join(caught.output))

    def test_nonsense_low_value_is_refused(self):
        """A timeout below the floor is a foot-gun, not a preference: it makes
        every add fail while looking like a setting."""
        with self.assertLogs(cli.log, level="WARNING"):
            self.assertEqual(self._resolve("0"), cli.SeekrClient.DEFAULT_TIMEOUT)

    def test_the_shared_client_uses_it(self):
        with patch.dict(os.environ, {"SEEKR_HTTP_TIMEOUT": "1200"}), \
             patch.object(cli, "_client", None):
            self.assertEqual(cli.client().timeout, 1200)
