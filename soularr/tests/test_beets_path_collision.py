"""Characterization tests: when does beets file two albums into one directory?

These pin BEETS' behaviour, not Soularr's, and they pass today by design. They
exist because three confident, plausible, WRONG premises about beets shaped the
first version of
docs/superpowers/handoffs/2026-08-27-soularr-duplicate-album-path-handoff.md, and
were only demolished by executing beets instead of reasoning about it. The
executable version is the part worth keeping; a conclusion in a markdown file
rots, and the next reader re-derives the same three false premises.

WHAT THEY PIN

`%aunique{}` cannot prevent a same-directory collision, by construction. It keys
on the same raw (albumartist, album) pair as beets' import-time duplicate check
(config_default.yaml `import.duplicate_keys.album` and `aunique.keys`), while the
FILESYSTEM keys on the sanitized pair. So:

  - if two albums are equal on the raw pair, the duplicate check catches the
    second one and it never reaches the pathing stage at all;
  - if they differ on the raw pair but sanitize to the same directory name, both
    checks see two distinct albums and neither says anything.

Every pair in that second set collides silently. That is the defect, and it is
not fixable by beets configuration -- see test_duplicate_action_keep_still_
collides_when_the_disambiguator_is_empty for why the obvious fix does not work.

WHEN THEY FAIL

A beets upgrade changed one of these behaviours. That is the point: beets is the
metadata engine for the whole import path, and requirements.txt pins it so this
suite is what a bump has to answer to. Read the failure as "beets changed", then
decide whether the change is good news (the collision class closed upstream) or
a new silent behaviour change, and update the pin and these tests together.

NOTES ON THE HARNESS

  - Audio is a stdlib-generated WAV: mediafile tags it fine and it needs no
    binary asset in the repo.
  - `beet import -q -A` (ASIS) is deliberate: it does no network lookup, so these
    run offline and fast. Two consequences, both irrelevant here but expensive to
    rediscover: ASIS fires no `import_task_choice` (so soularr_verdict records
    nothing) and writes no tags (so file mtimes are not bumped).
  - `plugins: []` keeps musicbrainz/discogs/deezer out of it entirely.
"""
import os
import subprocess
import sys
import wave

import pytest

beets = pytest.importorskip("beets", reason="needs the interpreter that has beets (py -3.14)")
mediafile = pytest.importorskip("mediafile")

pytestmark = pytest.mark.beets_subprocess

_CONFIG = """directory: {directory}
library: {library}
plugins: []
import:
  move: yes
  write: yes
  quiet: yes
  quiet_fallback: skip
  resume: no
  incremental: no
{extra}
paths: {{default: '$albumartist/$album%aunique{{}}/$track $title'}}
"""


def _write_track(path, albumartist, album, title, albumtype="single"):
    """A one-second silent WAV carrying the tags beets will read."""
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(b"\x00\x00" * 4410)
    f = mediafile.MediaFile(path)
    f.albumartist = f.artist = albumartist
    f.album = album
    f.title = title
    f.track = 1
    f.year = 2021
    f.albumtype = albumtype
    f.save()


class _Beets:
    """One throwaway beets install: its own config, library and directory."""

    def __init__(self, tmp_path, extra=""):
        self.root = tmp_path
        self.beetsdir = tmp_path / "beetsdir"
        self.directory = tmp_path / "processed"
        self.beetsdir.mkdir()
        self.directory.mkdir()
        (self.beetsdir / "config.yaml").write_text(
            _CONFIG.format(
                directory=str(self.directory).replace("\\", "/"),
                library=str(tmp_path / "lib.db").replace("\\", "/"),
                extra=extra,
            ),
            encoding="utf-8",
        )
        self._n = 0

    def stage(self, albumartist, album, title, albumtype="single"):
        self._n += 1
        folder = self.root / "stage" / f"s{self._n}"
        folder.mkdir(parents=True)
        _write_track(str(folder / "track.wav"), albumartist, album, title, albumtype)
        return folder

    def import_(self, *folders):
        env = {**os.environ, "BEETSDIR": str(self.beetsdir), "PYTHONUTF8": "1"}
        # `beet` is not on PATH under a bare system-Python install; -m always is.
        return subprocess.run(
            [sys.executable, "-m", "beets", "import", "-q", "-A",
             "-l", str(self.root / "import.log")] + [str(f) for f in folders],
            env=env, capture_output=True, text=True, timeout=180,
        )

    def dirs(self):
        """Album directories under `directory`, as 'Artist/Album' strings."""
        out = set()
        for dirpath, _dirnames, filenames in os.walk(self.directory):
            if not filenames:
                continue
            rel = os.path.relpath(dirpath, self.directory).replace(os.sep, "/")
            out.add(rel)
        return out

    def files(self):
        return sorted(
            os.path.relpath(os.path.join(dp, n), self.directory).replace(os.sep, "/")
            for dp, _d, ns in os.walk(self.directory) for n in ns
        )

    def library_albums(self):
        """(albumartist, album) per row in beets' own library.

        The point of the collision is that these rows are DISTINCT while their
        directories are not, so the count here is what separates "two albums in
        one folder" from "one album with two files".
        """
        import sqlite3

        conn = sqlite3.connect(str(self.root / "lib.db"))
        try:
            return sorted(conn.execute("SELECT albumartist, album FROM albums"))
        finally:
            conn.close()


ALEX = "Alex M.O.R.P.H."
PHOENIX = "Phoenix Flying"


class TestDuplicateCheckFires:
    def test_an_identical_album_is_duplicate_skipped_not_pathed(self, tmp_path):
        # Equal on the raw (albumartist, album) pair: the SECOND album never
        # reaches the pathing stage, so %aunique{} is never consulted. This is
        # why adding disambiguators to %aunique{} cannot fix the collision --
        # the colliding pairs are by construction the ones this check misses.
        b = _Beets(tmp_path)
        b.import_(b.stage(ALEX, PHOENIX, "Extended Mix"))
        b.import_(b.stage(ALEX, PHOENIX, "Radio Edit"))

        assert b.dirs() == {"Alex M.O.R.P.H_/Phoenix Flying"}
        assert len(b.files()) == 1  # the second import was skipped, not filed
        assert len(b.library_albums()) == 1

    def test_batching_both_into_one_run_does_not_defeat_the_check(self, tmp_path):
        b = _Beets(tmp_path)
        a1 = b.stage(ALEX, PHOENIX, "Extended Mix")
        a2 = b.stage(ALEX, PHOENIX, "Radio Edit")
        b.import_(a1, a2)

        assert len(b.files()) == 1


class TestSanitizeCollision:
    """Distinct in the database, equal on the filesystem: nothing notices."""

    def test_a_trailing_space_collides_silently(self, tmp_path):
        # 'Phoenix Flying' vs 'Phoenix Flying ' -- two library rows, one
        # directory, no warning, exit 0. This is the observed production
        # symptom exactly.
        b = _Beets(tmp_path)
        r1 = b.import_(b.stage(ALEX, PHOENIX, "Extended Mix"))
        r2 = b.import_(b.stage(ALEX, PHOENIX + " ", "Radio Edit"))

        assert b.dirs() == {"Alex M.O.R.P.H_/Phoenix Flying"}
        assert len(b.files()) == 2, "both releases landed in one directory"
        assert r1.returncode == 0 and r2.returncode == 0
        assert "duplicate" not in (r2.stdout + r2.stderr).lower()
        # Two rows in beets' library, one directory on disk: distinct to every
        # check beets makes, identical to the filesystem.
        assert b.library_albums() == [("Alex M.O.R.P.H.", "Phoenix Flying"),
                                      ("Alex M.O.R.P.H.", "Phoenix Flying ")]

    def test_a_sanitized_artist_name_collides_silently(self, tmp_path):
        # The trailing dot in 'Alex M.O.R.P.H.' is replaced by '_' (beets'
        # default replace rule), so it sanitizes onto the literal 'Alex
        # M.O.R.P.H_' -- the artist in the actual incident.
        b = _Beets(tmp_path)
        b.import_(b.stage(ALEX, PHOENIX, "Extended Mix"))
        b.import_(b.stage("Alex M.O.R.P.H_", PHOENIX, "Radio Edit"))

        assert b.dirs() == {"Alex M.O.R.P.H_/Phoenix Flying"}
        assert len(b.files()) == 2
        assert len(b.library_albums()) == 2

    def test_the_colliding_file_is_uniquified_not_overwritten(self, tmp_path):
        # Same collision, same track title: beets renames the FILE rather than
        # clobbering it. There is no silent data loss at the file level -- what
        # you get is one directory holding two releases, which matters because
        # the pipeline's destination is a beets inbox and beets reads one
        # directory as one album.
        b = _Beets(tmp_path)
        b.import_(b.stage(ALEX, PHOENIX, "Same Title"))
        b.import_(b.stage(ALEX, PHOENIX + " ", "Same Title"))

        files = b.files()
        assert len(files) == 2
        assert len(set(files)) == 2


class TestDuplicateActionKeep:
    """Why `duplicate_action: keep` is not the fix."""

    def test_keep_disambiguates_when_a_disambiguator_differs(self, tmp_path):
        b = _Beets(tmp_path, extra="  duplicate_action: keep")
        b.import_(b.stage(ALEX, PHOENIX, "Extended Mix"))
        b.import_(b.stage(ALEX, PHOENIX, "Radio Edit"))

        # Both albums are kept, and %aunique{} separates them -- here it falls
        # back to the album id because every configured disambiguator is equal.
        assert len(b.dirs()) == 2
        assert len(b.files()) == 2

    def test_keep_still_collides_when_the_disambiguator_is_empty(self, tmp_path):
        # THE TRAP IN THE OBVIOUS FIX. _tmpl_unique breaks on the first
        # disambiguator whose value-set size equals the album count, then
        # returns '' when THAT album's value is empty. So `keep` lets through
        # pairs the duplicate check used to intercept, and then fails to
        # disambiguate them: it makes this collision MORE common, not less.
        b = _Beets(tmp_path, extra="  duplicate_action: keep")
        b.import_(b.stage(ALEX, PHOENIX, "Extended Mix", albumtype="single"))
        b.import_(b.stage(ALEX, PHOENIX, "Radio Edit", albumtype=""))

        assert b.dirs() == {"Alex M.O.R.P.H_/Phoenix Flying"}
        assert len(b.files()) == 2
        assert len(b.library_albums()) == 2


class TestStagedPublishSeparatesThem:
    """The fix, end to end, against real beets.

    TestSanitizeCollision above proves that two releases whose names sanitize
    together merge into ONE directory when beets files them straight into the
    destination -- silently, exit 0. This is the same input through the staging
    path: each album is filed under a wrapper directory named for its beets album
    id, so they cannot meet while in staging, and Soularr's sweep publishes them
    as two directories.

    The pair of tests is the evidence. Same albums, same beets, same run; the only
    difference is the wrapper, and the outcome changes from one merged directory
    to two separate ones.
    """

    def test_two_colliding_albums_in_one_run_publish_separately(self, s, tmp_path):
        staging = tmp_path / "staging"
        staging.mkdir()
        b = _Beets(tmp_path, extra="")
        dest = b.directory  # the destination _Beets made; beets is redirected below
        # What the overlay does in production: stage under a per-album wrapper.
        (b.beetsdir / "config.yaml").write_text(
            _CONFIG.format(
                directory=str(staging).replace("\\", "/"),
                library=str(tmp_path / "lib.db").replace("\\", "/"),
                extra="",
            ).replace(
                "paths: {default: '$albumartist/$album%aunique{}/$track $title'}",
                "paths: {default: '$album_id/$albumartist/$album%aunique{}/$track $title'}",
            ),
            encoding="utf-8",
        )
        # ONE beets run, both albums -- the within-batch case the group-commit
        # batching makes possible.
        b.import_(b.stage(ALEX, PHOENIX, "Extended Mix"),
                  b.stage(ALEX, PHOENIX + " ", "Radio Edit"))

        wrappers = sorted(os.listdir(staging))
        assert len(wrappers) == 2, f"expected one wrapper per album, got {wrappers}"

        assert s.publish_staged_albums(str(staging), str(dest)) == 2
        published = sorted(
            os.path.relpath(os.path.join(dp, n), dest).replace(os.sep, "/")
            for dp, _d, ns in os.walk(dest) for n in ns
        )
        assert len(published) == 2, published
        # Two directories, one release each -- not one directory holding both.
        assert len({os.path.dirname(p) for p in published}) == 2, published
        assert os.listdir(staging) == []
