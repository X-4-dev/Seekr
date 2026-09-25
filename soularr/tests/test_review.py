"""
Tests for the on-demand needs-review importer (soularr/review.py).

The real `beet` CLI is never invoked: run_review takes an injectable `import_fn`
whose fake simulates beets' effect on a folder (emptying its audio on an "import",
leaving it on a "skip"). The pure log-parsing / path-translation helpers are tested
directly.
"""
import json
import os
import sys
import pytest
from types import SimpleNamespace
from unittest.mock import MagicMock

from soularr import review
from soularr import force_import


class TestParseReviewLog:
    def test_extracts_tag_and_path_preserving_spaces(self):
        text = "skip /downloads/Artist Name - The Album (2020)\n"
        assert review.parse_review_log(text) == [
            ("skip", "/downloads/Artist Name - The Album (2020)")
        ]

    def test_multiple_tags_and_order(self):
        text = (
            "skip /downloads/A - One (2020)\n"
            "duplicate /downloads/B - Two (2020)\n"
        )
        assert review.parse_review_log(text) == [
            ("skip", "/downloads/A - One (2020)"),
            ("duplicate", "/downloads/B - Two (2020)"),
        ]

    def test_dedupes_by_basename_first_wins(self):
        # Same album logged twice (e.g. an import retry) collapses to one, first tag.
        text = (
            "skip /downloads/A - One (2020)\n"
            "duplicate /downloads/A - One (2020)\n"
        )
        assert review.parse_review_log(text) == [("skip", "/downloads/A - One (2020)")]

    def test_ignores_blank_and_pathless_lines(self):
        text = "\n   \nskip\nskip /downloads/A - One (2020)\n"
        assert review.parse_review_log(text) == [("skip", "/downloads/A - One (2020)")]

    def test_ignores_session_header_lines(self):
        # beets may write a non-path session banner; a line whose remainder isn't an
        # absolute (/-rooted) path is dropped so it can't become a phantom entry.
        text = (
            "import started Sat Jul 11 11:43:38 2026\n"
            "skip /downloads/A - One (2020)\n"
        )
        assert review.parse_review_log(text) == [("skip", "/downloads/A - One (2020)")]


class TestResolveCandidates:
    def test_translates_staging_path_to_review_dir_by_basename(self, tmp_path):
        review_dir = tmp_path / "to_review"
        review_dir.mkdir()
        (review_dir / "A - One (2020)").mkdir()  # present
        entries = [
            ("skip", "/downloads/A - One (2020)"),      # exists in review_dir
            ("duplicate", "/downloads/B - Gone (2019)"),  # does not
        ]
        resolved = review.resolve_candidates(entries, str(review_dir))
        assert resolved[0]["path"] == str(review_dir / "A - One (2020)")
        assert resolved[0]["exists"] is True
        assert resolved[0]["tag"] == "skip"
        assert resolved[1]["exists"] is False

    def test_surfaces_collision_suffixed_siblings(self, tmp_path):
        # When two albums sanitize to one folder name the second is parked as
        # "<name> (2)" rather than replacing the first. Resolving strictly by the
        # logged basename would leave that one sitting in the review queue forever,
        # never offered for manual import.
        review_dir = tmp_path / "to_review"
        review_dir.mkdir()
        (review_dir / "A - One (2020)").mkdir()
        (review_dir / "A - One (2020) (2)").mkdir()
        resolved = review.resolve_candidates(
            [("skip", "/downloads/A - One (2020)")], str(review_dir))
        paths = [r["path"] for r in resolved if r["exists"]]
        assert str(review_dir / "A - One (2020)") in paths
        assert str(review_dir / "A - One (2020) (2)") in paths

    def test_does_not_confuse_a_genuinely_different_album(self, tmp_path):
        # "(2)" only counts as a collision suffix on the logged name itself -- an
        # unrelated album that merely starts with it must not be swept in.
        review_dir = tmp_path / "to_review"
        review_dir.mkdir()
        (review_dir / "A - One (2020)").mkdir()
        (review_dir / "A - One (2020) Live").mkdir()
        resolved = review.resolve_candidates(
            [("skip", "/downloads/A - One (2020)")], str(review_dir))
        paths = [r["path"] for r in resolved]
        assert str(review_dir / "A - One (2020) Live") not in paths


def _fake_importer(behavior):
    """Fake import_fn: for each folder, `behavior[basename]` is "import" (delete its
    audio, as beets move:yes would) or "skip" (leave it). Records calls on `.calls`."""
    calls = []

    def imp(folder, beets_config_dir):
        calls.append((folder, beets_config_dir))
        if behavior.get(os.path.basename(folder)) == "import":
            for root, _dirs, names in os.walk(folder):
                for n in names:
                    if n.endswith(".flac"):
                        os.remove(os.path.join(root, n))
        return SimpleNamespace(returncode=0)

    imp.calls = calls
    return imp


def _album(review_dir, name):
    folder = review_dir / name
    folder.mkdir()
    (folder / "01 Song.flac").write_text("audio-bytes")
    return folder


class TestRunReview:
    def test_imports_present_and_skips_vanished(self, s, tmp_path):
        review_dir = tmp_path / "to_review"
        review_dir.mkdir()
        a = _album(review_dir, "A - One (2020)")
        b = _album(review_dir, "B - Two (2020)")
        log = tmp_path / "needs_review.log"
        log.write_text(
            "skip /downloads/A - One (2020)\n"
            "skip /downloads/B - Two (2020)\n"
            "skip /downloads/C - Gone (2019)\n"  # never parked / already handled
        )
        imp = _fake_importer({"A - One (2020)": "import", "B - Two (2020)": "skip"})
        rc = review.run_review(
            str(review_dir), str(tmp_path / "beets"), str(log), import_fn=imp
        )
        assert rc == 0
        # Only the two folders actually present are handed to beets; the gone one isn't.
        assert sorted(os.path.basename(c[0]) for c in imp.calls) == \
            ["A - One (2020)", "B - Two (2020)"]
        # A was imported (audio gone); B was skipped (audio remains for manual cleanup).
        assert not (a / "01 Song.flac").exists()
        assert (b / "01 Song.flac").exists()

    def test_duplicate_tagged_albums_are_not_reviewed(self, s, tmp_path):
        # beets parks two kinds of album: a weak/no MusicBrainz match ("skip") and one
        # that is already in the library ("duplicate-keep"/"duplicate-replace"). Only the
        # skip is worth a manual review; re-importing a duplicate just makes the operator
        # confirm a skip. So duplicate-tagged folders must NOT be handed to beets.
        review_dir = tmp_path / "to_review"
        review_dir.mkdir()
        s_ = _album(review_dir, "A - Skip Me (2020)")
        d = _album(review_dir, "B - Dupe (2019)")
        log = tmp_path / "needs_review.log"
        log.write_text(
            "skip /downloads/A - Skip Me (2020)\n"
            "duplicate-keep /downloads/B - Dupe (2019)\n"
        )
        imp = _fake_importer({"A - Skip Me (2020)": "import"})
        rc = review.run_review(
            str(review_dir), str(tmp_path / "beets"), str(log), import_fn=imp
        )
        assert rc == 0
        # Only the skip-tagged album reaches beets; the duplicate never does.
        assert [os.path.basename(c[0]) for c in imp.calls] == ["A - Skip Me (2020)"]
        assert not (s_ / "01 Song.flac").exists()   # skip album imported
        assert (d / "01 Song.flac").exists()          # duplicate left untouched

    def test_all_duplicates_means_empty_queue(self, s, tmp_path):
        # A log with nothing but duplicates has no reviewable work; beets is never run.
        review_dir = tmp_path / "to_review"
        review_dir.mkdir()
        _album(review_dir, "B - Dupe (2019)")
        log = tmp_path / "needs_review.log"
        log.write_text("duplicate-replace /downloads/B - Dupe (2019)\n")
        imp = _fake_importer({})
        rc = review.run_review(str(review_dir), str(tmp_path / "beets"), str(log), import_fn=imp)
        assert rc == 0
        assert imp.calls == []

    def test_missing_log_returns_zero(self, s, tmp_path):
        review_dir = tmp_path / "to_review"
        review_dir.mkdir()
        rc = review.run_review(
            str(review_dir), str(tmp_path / "beets"), str(tmp_path / "absent.log"),
            import_fn=_fake_importer({}),
        )
        assert rc == 0

    def test_unconfigured_needs_review_dir_returns_one(self, s, tmp_path):
        rc = review.run_review(
            None, str(tmp_path / "beets"), str(tmp_path / "x.log"),
            import_fn=_fake_importer({}),
        )
        assert rc == 1

    def test_empty_queue_when_all_vanished(self, s, tmp_path):
        review_dir = tmp_path / "to_review"
        review_dir.mkdir()
        log = tmp_path / "needs_review.log"
        log.write_text("skip /downloads/Gone - Album (2000)\n")
        imp = _fake_importer({})
        rc = review.run_review(str(review_dir), str(tmp_path / "beets"), str(log), import_fn=imp)
        assert rc == 0
        assert imp.calls == []  # nothing present, beets never invoked

    def test_audioless_leftover_folder_is_not_reimported(self, s, tmp_path):
        # A folder beets already imported can survive with non-audio clutter left
        # behind (cover art, .nfo). It must be treated as handled, not re-imported.
        review_dir = tmp_path / "to_review"
        review_dir.mkdir()
        leftover = review_dir / "A - One (2020)"
        leftover.mkdir()
        (leftover / "cover.jpg").write_text("image-bytes")  # no audio remaining
        log = tmp_path / "needs_review.log"
        log.write_text("skip /downloads/A - One (2020)\n")
        imp = _fake_importer({})
        rc = review.run_review(str(review_dir), str(tmp_path / "beets"), str(log), import_fn=imp)
        assert rc == 0
        assert imp.calls == []  # audioless leftover is skipped, beets never invoked


def _parked(review_dir, name, audio="01 Song.flac"):
    folder = review_dir / name
    folder.mkdir(parents=True)
    (folder / audio).write_text("audio-bytes")
    return folder


class TestDivertDuplicates:
    """The one-shot that empties an EXISTING review queue of albums the library
    already has. Everything after it lands there via the import path instead."""

    def _dirs(self, tmp_path):
        review = tmp_path / "to_review"
        review.mkdir()
        return review, tmp_path / "dupes", tmp_path / "needs_review.log"

    def test_dry_run_by_default_moves_nothing(self, s, tmp_path, capsys):
        review_dir, dupes, log = self._dirs(tmp_path)
        _parked(review_dir, "A - One (2020)")
        log.write_text("duplicate-keep /downloads/.staging/1/A - One (2020)\n")
        rc = review.run_divert_duplicates(str(log), str(review_dir), str(dupes))
        assert rc == 0
        assert (review_dir / "A - One (2020)").is_dir()
        assert not dupes.exists()
        out = capsys.readouterr().out
        assert "A - One (2020)" in out
        assert "--apply" in out

    def test_apply_moves_only_the_duplicates(self, s, tmp_path):
        review_dir, dupes, log = self._dirs(tmp_path)
        _parked(review_dir, "A - One (2020)")
        _parked(review_dir, "B - Two (2020)")
        log.write_text(
            "duplicate-keep /downloads/.staging/1/A - One (2020)\n"
            "skip /downloads/.staging/2/B - Two (2020)\n"
        )
        rc = review.run_divert_duplicates(
            str(log), str(review_dir), str(dupes), apply=True)
        assert rc == 0
        assert (dupes / "A - One (2020)" / "01 Song.flac").exists()
        assert not (review_dir / "A - One (2020)").exists()
        # The real queue is untouched.
        assert (review_dir / "B - Two (2020)" / "01 Song.flac").exists()

    def test_a_folder_absent_from_the_log_is_left_alone(self, s, tmp_path):
        # Manually-placed folders, or ones parked before the log was rotated, have
        # no tag. Unknown is not duplicate.
        review_dir, dupes, log = self._dirs(tmp_path)
        _parked(review_dir, "Mystery - Album (2020)")
        log.write_text("duplicate-keep /downloads/.staging/1/Other - Album (2020)\n")
        review.run_divert_duplicates(str(log), str(review_dir), str(dupes), apply=True)
        assert (review_dir / "Mystery - Album (2020)").is_dir()

    def test_unconfigured_duplicates_dir_returns_one_and_moves_nothing(
            self, s, tmp_path, capsys):
        review_dir, _dupes, log = self._dirs(tmp_path)
        _parked(review_dir, "A - One (2020)")
        log.write_text("duplicate-keep /downloads/.staging/1/A - One (2020)\n")
        rc = review.run_divert_duplicates(str(log), str(review_dir), None, apply=True)
        assert rc == 1
        assert (review_dir / "A - One (2020)").is_dir()
        assert "duplicates_dir" in capsys.readouterr().out

    def test_a_failed_move_is_not_counted_as_diverted(self, s, tmp_path, capsys,
                                                      monkeypatch):
        # _relocate_album_folder reports a failure as None, and `None != source`,
        # so a naive "did the path change?" test counts a move that never happened.
        # The operator reads that count to decide the queue is clear.
        review_dir, dupes, log = self._dirs(tmp_path)
        _parked(review_dir, "A - One (2020)")
        log.write_text("duplicate-keep /downloads/.staging/1/A - One (2020)\n")
        monkeypatch.setattr(s.shutil, "move",
                            MagicMock(side_effect=OSError("no space")))
        review.run_divert_duplicates(str(log), str(review_dir), str(dupes),
                                     apply=True)
        assert "Moved 0 of 1" in capsys.readouterr().out
        # And the album is still in the queue, where it can be retried.
        assert (review_dir / "A - One (2020)").is_dir()

    def test_a_disambiguated_sibling_is_diverted_too(self, s, tmp_path):
        # Two albums whose folder names collide are parked as "<name>" and
        # "<name> (2)" (see _relocate_album_folder); both were logged under the one
        # basename, so the suffixed one must not be stranded.
        review_dir, dupes, log = self._dirs(tmp_path)
        _parked(review_dir, "A - One (2020)")
        _parked(review_dir, "A - One (2020) (2)")
        log.write_text("duplicate-keep /downloads/.staging/1/A - One (2020)\n")
        review.run_divert_duplicates(str(log), str(review_dir), str(dupes), apply=True)
        assert (dupes / "A - One (2020)").is_dir()
        assert (dupes / "A - One (2020) (2)").is_dir()

    def test_an_empty_queue_reports_nothing_to_do(self, s, tmp_path, capsys):
        review_dir, dupes, log = self._dirs(tmp_path)
        log.write_text("skip /downloads/.staging/1/A - One (2020)\n")
        rc = review.run_divert_duplicates(str(log), str(review_dir), str(dupes))
        assert rc == 0
        assert "No duplicates" in capsys.readouterr().out


class TestDefaultImporter:
    def test_run_beet_import_forces_interactive(self, s, monkeypatch, tmp_path):
        calls = []

        def fake_run(cmd, **kwargs):
            # Capture the -c overlay's contents while the temp file still exists;
            # _run_beet_import deletes it once run() returns.
            overlay = cmd[cmd.index("-c") + 1]
            with open(overlay) as f:
                calls.append((cmd, kwargs, f.read()))
            return SimpleNamespace(returncode=0)

        monkeypatch.setattr(s.subprocess, "run", fake_run)
        folder = str(tmp_path / "A - One (2020)")
        review._run_beet_import(folder, "/data/beets")
        cmd, kwargs, overlay_text = calls[0]
        # A highest-priority `-c <overlay>` forces interactive mode; folder is the
        # target and there is no -q. (A CLI -q could only turn quiet ON, never off,
        # so the overlay — not a flag — is what defeats the config's quiet: yes.)
        assert cmd[0] == "beet"
        assert cmd[-2:] == ["import", folder]
        assert "-q" not in cmd
        assert kwargs["env"]["BEETSDIR"] == "/data/beets"
        # The overlay turns quiet back off so the operator actually gets prompted.
        assert "quiet: no" in overlay_text
        # And it is cleaned up after the run — no temp files leaked in the container.
        overlay_path = cmd[cmd.index("-c") + 1]
        assert not os.path.exists(overlay_path)


class TestManualImportAlsoStages:
    """The manual review path must not bypass the atomic publish.

    `import-missing` runs its own `beet import` with its own `-c` overlay (to turn
    the interactive prompt back on). That overlay carried no `directory`, so a
    manually re-imported album was written STRAIGHT into processed_dir: visible to
    a reader while it was still filling up, and with no per-album wrapper, so two
    releases whose names sanitize together merged silently -- the original bug,
    reachable by hand long after the automated path was fixed.

    The review run stages into its OWN root, deliberately NOT inside the daemon's.
    The daemon sweeps every top-level entry of its staging root, so a review
    directory nested there would look like an album wrapper and could be published
    mid-write by the other process.
    """

    def _overlay_from(self, s, monkeypatch, tmp_path):
        captured = {}

        def fake_run(cmd, **kwargs):
            overlay = cmd[cmd.index("-c") + 1]
            with open(overlay, encoding="utf-8") as f:
                captured["text"] = f.read()
            captured["cmd"] = cmd
            return SimpleNamespace(returncode=0)

        monkeypatch.setattr(s.subprocess, "run", fake_run)
        review._run_beet_import(str(tmp_path / "A - One (2020)"), "/data/beets")
        return captured["text"]

    def test_the_overlay_stages_when_staging_is_configured(self, s, monkeypatch, tmp_path):
        s.beets_staging_dir = "/media/beets_staging"
        text = self._overlay_from(s, monkeypatch, tmp_path)
        assert "quiet: no" in text                     # still interactive
        # Forward slashes: the overlay is YAML consumed by beets, and a Windows
        # separator would be an escape sequence there.
        assert review.review_staging_dir().replace("\\", "/") in text
        assert "$album_id" in text                     # with per-album wrappers

    def test_the_overlay_routes_at_the_private_mirror(self, s, monkeypatch, tmp_path):
        # The whole point: a hand import must look albums up on the mirror's
        # forwarder, not musicbrainz.org. The routing used to live only in the
        # daemon's overlay writer, so this path kept hitting the public API at its
        # hard-pinned 1 req/s -- for exactly the albums the automated pass failed on.
        s.beets_staging_dir = None
        s.musicbrainz_host = "100.64.10.3:5001"
        s.musicbrainz_ratelimit = 4
        text = self._overlay_from(s, monkeypatch, tmp_path)
        assert "musicbrainz:" in text
        assert "100.64.10.3:5001" in text
        assert "https: no" in text                     # the forwarder is plain HTTP
        assert "ratelimit: 4" in text                  # live only once host != musicbrainz.org
        assert "quiet: no" in text                     # and still interactive

    def test_the_overlay_stays_valid_yaml_with_every_block_present(
            self, s, monkeypatch, tmp_path):
        # Three blocks are concatenated by hand into one file; `import:` is a
        # nested mapping, so a mis-indented `musicbrainz:` after it would either
        # parse as a member of `import` or not parse at all -- and beets would
        # route at musicbrainz.org while everything still looked configured.
        yaml = __import__("yaml")
        s.beets_staging_dir = "/media/beets_staging"
        s.musicbrainz_host = "100.64.10.3:5001"
        parsed = yaml.safe_load(self._overlay_from(s, monkeypatch, tmp_path))
        assert parsed["import"] == {"quiet": False, "quiet_fallback": "ask"}
        assert parsed["musicbrainz"]["host"] == "100.64.10.3:5001"
        assert parsed["musicbrainz"]["https"] is False
        assert parsed["directory"] == review.review_staging_dir().replace("\\", "/")

    def test_no_musicbrainz_block_when_no_host_is_configured(
            self, s, monkeypatch, tmp_path):
        # Unset must stay byte-for-byte the old behaviour: no block at all, so the
        # seeded config.yaml's host decides, exactly as before the key existed.
        s.beets_staging_dir = None
        s.musicbrainz_host = ""
        text = self._overlay_from(s, monkeypatch, tmp_path)
        assert "musicbrainz:" not in text

    def test_the_review_root_is_not_inside_the_daemons(self, s):
        s.beets_staging_dir = "/media/beets_staging"
        root = review.review_staging_dir()
        assert root
        assert not root.startswith("/media/beets_staging" + os.sep)
        assert root != "/media/beets_staging"

    def test_nothing_changes_when_staging_is_off(self, s, monkeypatch, tmp_path):
        s.beets_staging_dir = None
        text = self._overlay_from(s, monkeypatch, tmp_path)
        assert "quiet: no" in text
        assert "directory:" not in text
        assert review.review_staging_dir() is None

    def test_each_album_is_published_after_its_import(self, s, tmp_path, capsys):
        # End of the chain: what beets wrote into the review staging root has to
        # reach processed_dir, or a manual import leaves the album nowhere.
        review_dir = tmp_path / "to_review"
        parked = review_dir / "A - One (2020)"
        parked.mkdir(parents=True)
        (parked / "01 Song.flac").write_text("audio")
        log = tmp_path / "needs_review.log"
        # Logged the way beets writes it (POSIX, from the container); candidates
        # are resolved by basename into needs_review_dir.
        log.write_text("skip /downloads/.staging/1/A - One (2020)\n", encoding="utf-8")

        s.beets_staging_dir = str(tmp_path / "staging")
        s.processed_dir = str(tmp_path / "completed")
        os.makedirs(s.processed_dir, exist_ok=True)
        s.beets_config_dir = str(tmp_path / "beetsdir")
        os.makedirs(s.beets_config_dir, exist_ok=True)

        def fake_import(folder, config_dir):
            # What real beets does under the overlay: consume the parked folder and
            # write the album under a wrapper in the REVIEW staging root.
            for name in os.listdir(folder):
                os.remove(os.path.join(folder, name))
            album = os.path.join(review.review_staging_dir(), "42", "Artist", "Album")
            os.makedirs(album, exist_ok=True)
            with open(os.path.join(album, "01 Song.flac"), "w") as fh:
                fh.write("audio")
            return SimpleNamespace(returncode=0)

        rc = review.run_review(str(review_dir), s.beets_config_dir, str(log),
                               import_fn=fake_import)
        assert rc == 0
        assert (tmp_path / "completed" / "Artist" / "Album" / "01 Song.flac").exists()
        assert os.listdir(review.review_staging_dir()) == []


def _verdict(folder="A - One (2020)", action="skip", n_candidates=1,
             missing=0, unmatched=0, distance=0.31, data_source="MusicBrainz",
             ts="2026-07-26T10:00:00", read_album="One"):
    candidates = []
    if n_candidates:
        candidates = [{
            "data_source": data_source, "album_id": "id-1",
            "artist": "A", "album": "One", "distance": distance,
            "penalties": [["missing_tracks", 0.29]] if missing else [["track_title", 0.2]],
            "missing_tracks": missing, "unmatched_tracks": unmatched,
        }]
    return {
        "ts": ts, "path": f"/downloads/.staging/1/{folder}", "album_id": "1",
        "folder": folder, "action": action, "rec": "medium",
        "read_artist": "A", "read_album": read_album,
        "n_items": 10, "n_candidates": n_candidates, "candidates": candidates,
    }


def _write_verdicts(path, records):
    with open(path, "w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")


class TestLoadVerdicts:
    def test_missing_file_is_an_empty_result(self, tmp_path):
        assert review.load_verdicts(str(tmp_path / "nope.jsonl")) == {}

    def test_keys_by_folder(self, tmp_path):
        path = tmp_path / "v.jsonl"
        _write_verdicts(path, [_verdict(folder="A - One (2020)"),
                               _verdict(folder="B - Two (2019)")])
        assert set(review.load_verdicts(str(path))) == {
            "A - One (2020)", "B - Two (2019)"}

    def test_last_record_wins_for_a_repeated_folder(self, tmp_path):
        # An interrupted import is re-driven on the next start and re-records.
        path = tmp_path / "v.jsonl"
        _write_verdicts(path, [
            _verdict(action="skip", ts="2026-07-26T10:00:00"),
            _verdict(action="apply", ts="2026-07-26T11:00:00"),
        ])
        assert review.load_verdicts(str(path))["A - One (2020)"]["action"] == "apply"

    def test_reads_the_rotated_generation_first(self, tmp_path):
        path = tmp_path / "v.jsonl"
        _write_verdicts(path.with_suffix(".jsonl.1"),
                        [_verdict(folder="Old - Rotated (2001)")])
        _write_verdicts(path, [_verdict(folder="A - One (2020)")])
        loaded = review.load_verdicts(str(path))
        assert set(loaded) == {"Old - Rotated (2001)", "A - One (2020)"}

    def test_live_file_wins_over_the_rotated_one(self, tmp_path):
        path = tmp_path / "v.jsonl"
        _write_verdicts(path.with_suffix(".jsonl.1"), [_verdict(action="skip")])
        _write_verdicts(path, [_verdict(action="apply")])
        assert review.load_verdicts(str(path))["A - One (2020)"]["action"] == "apply"

    def test_skips_malformed_lines(self, tmp_path):
        # A container killed mid-append leaves a truncated final line.
        path = tmp_path / "v.jsonl"
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(_verdict()) + "\n")
            fh.write('{"folder": "B - Trunc')
        assert set(review.load_verdicts(str(path))) == {"A - One (2020)"}

    def test_skips_records_without_a_folder(self, tmp_path):
        path = tmp_path / "v.jsonl"
        _write_verdicts(path, [{"action": "skip"}, _verdict()])
        assert set(review.load_verdicts(str(path))) == {"A - One (2020)"}

    def test_skips_a_line_truncated_mid_multibyte_character(self, tmp_path):
        # A container killed mid-append can truncate inside a multi-byte UTF-8
        # character in a non-ASCII artist/album name (e.g. "Café"), not just at an
        # ASCII byte boundary. That must not blow up decoding of the WHOLE file —
        # only the truncated line should be lost.
        path = tmp_path / "v.jsonl"
        with open(path, "wb") as fh:
            fh.write((json.dumps(_verdict()) + "\n").encode("utf-8"))
            # "Café" ends with U+00E9, a 2-byte UTF-8 sequence (0xC3 0xA9). The
            # partial line must END on that sequence so dropping its last byte
            # leaves a dangling lead byte (0xC3) at end-of-file.
            partial = '{"folder": "Café'.encode("utf-8")
            fh.write(partial[:-1])
        assert set(review.load_verdicts(str(path))) == {"A - One (2020)"}


class TestClassifyVerdict:
    def test_no_candidates(self):
        assert review.classify_verdict(_verdict(n_candidates=0), None) == "no_candidates"

    def test_track_count_on_missing_tracks(self):
        assert review.classify_verdict(_verdict(missing=1), None) == "track_count"

    def test_track_count_on_unmatched_tracks(self):
        assert review.classify_verdict(_verdict(unmatched=2), None) == "track_count"

    def test_distance_when_the_counts_agree(self):
        assert review.classify_verdict(_verdict(), None) == "distance"

    def test_duplicate_tag_wins_over_the_verdict(self):
        # The duplicate decision happens downstream of import_task_choice, so it
        # is only visible in needs_review.log's tag.
        assert review.classify_verdict(_verdict(), "duplicate-asis") == "duplicate"

    def test_a_nonzero_count_with_no_recorded_candidates_is_no_candidates(self):
        # `n_candidates` is the UNTRUNCATED count and `candidates` is capped at
        # 3, so the two can legitimately disagree — but a record that names a
        # count and carries no candidate to inspect tells us nothing more than
        # "nothing to look at", and indexing [0] on it would raise.
        record = _verdict(n_candidates=1)
        record["candidates"] = []
        assert review.classify_verdict(record, None) == "no_candidates"


class TestSummarizeVerdicts:
    def test_counts_the_auto_import_rate(self, tmp_path):
        verdicts = {
            "a": _verdict(folder="a", action="apply"),
            "b": _verdict(folder="b", action="apply"),
            "c": _verdict(folder="c", action="skip"),
            "d": _verdict(folder="d", action="skip"),
        }
        summary = review.summarize_verdicts(verdicts, {})
        assert summary["total"] == 4
        assert summary["applied"] == 2
        assert summary["rate"] == 0.5

    def test_partitions_the_parked_albums(self, tmp_path):
        verdicts = {
            "a": _verdict(folder="a", action="apply"),
            "b": _verdict(folder="b", action="skip", n_candidates=0),
            "c": _verdict(folder="c", action="skip", missing=1),
            "d": _verdict(folder="d", action="skip"),
            "e": _verdict(folder="e", action="skip"),
        }
        summary = review.summarize_verdicts(verdicts, {"e": "duplicate-asis"})
        assert summary["classes"] == {
            "no_candidates": 1, "track_count": 1, "distance": 1, "duplicate": 1}

    def test_a_duplicate_is_parked_not_imported(self):
        # beets resolves duplicates AFTER the import_task_choice event the plugin
        # records, and only logs "duplicate-keep" when the choice WAS apply — so a
        # duplicate always arrives here as action="apply". In quiet mode that album
        # is skipped, not imported (beets asks, gets no answer, and takes "s"), so
        # counting it as an auto-import both inflates the rate and hides the class.
        verdicts = {
            "a": _verdict(folder="a", action="apply"),
            "b": _verdict(folder="b", action="apply"),
        }
        summary = review.summarize_verdicts(verdicts, {"b": "duplicate-keep"})
        assert summary["applied"] == 1
        assert summary["rate"] == 0.5
        assert summary["classes"] == {"duplicate": 1}

    def test_a_skip_tagged_album_that_recorded_apply_is_still_parked(self):
        # Same ordering hazard without the duplicate: whatever the verdict claims,
        # an album beets wrote to the needs-review log did not get imported.
        summary = review.summarize_verdicts(
            {"a": _verdict(folder="a", action="apply")}, {"a": "skip"})
        assert summary["applied"] == 0
        assert summary["classes"] == {"distance": 1}

    def test_tallies_best_candidate_data_sources(self):
        verdicts = {
            "a": _verdict(folder="a", action="skip", data_source="MusicBrainz"),
            "b": _verdict(folder="b", action="skip", data_source="Deezer"),
            "c": _verdict(folder="c", action="skip", data_source="Deezer"),
            "d": _verdict(folder="d", action="skip", n_candidates=0),
        }
        assert review.summarize_verdicts(verdicts, {})["sources"] == {
            "Deezer": 2, "MusicBrainz": 1}

    def test_duplicates_are_left_out_of_the_data_source_tally(self):
        # The tally answers "which source is producing the candidates we keep
        # rejecting" — a question about metadata quality. A duplicate was matched
        # perfectly and rejected for an unrelated reason, so counting it there
        # describes nothing, and duplicates outnumber real parks 3:1 in practice.
        verdicts = {
            "a": _verdict(folder="a", action="skip", data_source="MusicBrainz"),
            "b": _verdict(folder="b", action="apply", data_source="Deezer"),
        }
        summary = review.summarize_verdicts(verdicts, {"b": "duplicate-keep"})
        assert summary["classes"]["duplicate"] == 1
        assert summary["sources"] == {"MusicBrainz": 1}

    def test_empty_input_reports_a_zero_rate_without_dividing(self):
        summary = review.summarize_verdicts({}, {})
        assert summary["total"] == 0
        assert summary["rate"] == 0.0
        assert summary["albums"] == []

    def test_albums_carry_their_class_and_best_candidate(self):
        verdicts = {"c": _verdict(folder="c", action="skip", missing=1,
                                  distance=0.31, data_source="MusicBrainz")}
        album = review.summarize_verdicts(verdicts, {})["albums"][0]
        assert album["folder"] == "c"
        assert album["klass"] == "track_count"
        assert album["distance"] == 0.31
        assert album["data_source"] == "MusicBrainz"
        assert album["penalties"][0][0] == "missing_tracks"


class TestRunSummary:
    def test_absent_verdicts_file_reports_nothing_and_exits_zero(self, tmp_path, capsys):
        rc = review.run_summary(
            verdicts_path=str(tmp_path / "v.jsonl"),
            log_path=str(tmp_path / "needs_review.log"),
        )
        assert rc == 0
        assert "No verdicts recorded" in capsys.readouterr().out

    def test_prints_the_auto_import_rate(self, tmp_path, capsys):
        v = tmp_path / "v.jsonl"
        _write_verdicts(v, [
            _verdict(folder="a", action="apply"),
            _verdict(folder="b", action="apply"),
            _verdict(folder="c", action="skip"),
            _verdict(folder="d", action="skip"),
        ])
        review.run_summary(str(v), str(tmp_path / "needs_review.log"))
        out = capsys.readouterr().out
        assert "2 of 4" in out
        assert "50.0%" in out

    def test_prints_each_class_present(self, tmp_path, capsys):
        v = tmp_path / "v.jsonl"
        _write_verdicts(v, [
            _verdict(folder="b", action="skip", n_candidates=0),
            _verdict(folder="c", action="skip", missing=1),
        ])
        review.run_summary(str(v), str(tmp_path / "needs_review.log"))
        out = capsys.readouterr().out
        assert "no_candidates" in out
        assert "track_count" in out

    def test_duplicate_tag_from_the_needs_review_log_is_applied(self, tmp_path, capsys):
        v = tmp_path / "v.jsonl"
        log = tmp_path / "needs_review.log"
        _write_verdicts(v, [_verdict(folder="A - One (2020)", action="skip")])
        log.write_text("duplicate-asis /downloads/.staging/1/A - One (2020)\n",
                       encoding="utf-8")
        review.run_summary(str(v), str(log))
        assert "duplicate" in capsys.readouterr().out

    def test_the_last_tag_for_a_folder_wins(self, tmp_path, capsys):
        # load_verdicts is last-wins (a re-driven import describes where the album
        # actually ended up), so the tag map must agree or the two disagree about
        # the same album. parse_review_log is first-wins for run_review's ordering.
        v = tmp_path / "v.jsonl"
        log = tmp_path / "needs_review.log"
        _write_verdicts(v, [_verdict(folder="A - One (2020)", action="apply")])
        log.write_text(
            "skip /downloads/.staging/1/A - One (2020)\n"
            "duplicate-keep /downloads/.staging/1/A - One (2020)\n",
            encoding="utf-8",
        )
        review.run_summary(str(v), str(log))
        assert "duplicate" in capsys.readouterr().out

    def test_reports_duplicates_separately_from_the_real_queue(self, tmp_path, capsys):
        v = tmp_path / "v.jsonl"
        log = tmp_path / "needs_review.log"
        _write_verdicts(v, [
            _verdict(folder="A - One (2020)", action="apply"),
            _verdict(folder="B - Two (2020)", action="apply"),
            _verdict(folder="C - Three (2020)", action="skip"),
        ])
        log.write_text(
            "duplicate-keep /downloads/.staging/1/B - Two (2020)\n"
            "skip /downloads/.staging/1/C - Three (2020)\n",
            encoding="utf-8",
        )
        review.run_summary(str(v), str(log))
        out = capsys.readouterr().out
        assert "1 of 3" in out
        # The operator's actual to-do list is the queue MINUS the duplicates.
        assert "1 album(s) needing metadata review" in out

    def test_lists_each_parked_album_with_its_class(self, tmp_path, capsys):
        v = tmp_path / "v.jsonl"
        _write_verdicts(v, [_verdict(folder="A - One (2020)", action="skip", missing=1)])
        review.run_summary(str(v), str(tmp_path / "needs_review.log"))
        out = capsys.readouterr().out
        assert "A - One (2020)" in out
        assert "missing_tracks" in out

    def test_missing_needs_review_log_is_not_fatal(self, tmp_path, capsys):
        v = tmp_path / "v.jsonl"
        _write_verdicts(v, [_verdict(action="skip")])
        assert review.run_summary(str(v), str(tmp_path / "absent.log")) == 0


class TestSummaryFlagRouting:
    def test_summary_does_not_run_the_interactive_import(self, tmp_path, monkeypatch, capsys):
        # --summary must never hand an album to beets, even with a full queue.
        v = tmp_path / "v.jsonl"
        log = tmp_path / "needs_review.log"
        _write_verdicts(v, [_verdict(folder="A - One (2020)", action="skip")])
        log.write_text("skip /downloads/.staging/1/A - One (2020)\n", encoding="utf-8")
        called = []
        monkeypatch.setattr(review, "_run_beet_import",
                            lambda *a, **k: called.append(a))
        review.run_summary(str(v), str(log))
        assert called == []
        assert "A - One (2020)" in capsys.readouterr().out


class TestUnreadableStateIsNotAnEmptyQueue:
    """A log or directory that EXISTS but cannot be read is not the same answer as
    one that is absent. Returning the empty answer for it told the operator the
    review queue was clear about a queue nobody managed to look at."""

    def _unreadable(self, monkeypatch, target):
        real_open = open

        def boom(path, *a, **k):
            if str(path) == target:
                raise PermissionError(13, "Permission denied", target)
            return real_open(path, *a, **k)

        monkeypatch.setattr("builtins.open", boom)

    def test_read_log_tags_missing_log_is_no_tags(self, tmp_path):
        assert review.read_log_tags(str(tmp_path / "absent.log")) == {}

    def test_read_log_tags_unreadable_log_raises(self, tmp_path, monkeypatch):
        path = tmp_path / "needs_review.log"
        path.write_text("skip /downloads/A - One (2020)\n")
        self._unreadable(monkeypatch, str(path))
        try:
            review.read_log_tags(str(path))
        except RuntimeError as ex:
            assert "Could not read the needs-review log" in str(ex)
        else:
            raise AssertionError("expected RuntimeError")

    def test_duplicate_folders_missing_dir_is_empty(self, tmp_path):
        assert review._duplicate_folders(str(tmp_path / "log"),
                                        str(tmp_path / "absent")) == []

    def test_divert_reports_an_unlistable_dir_instead_of_no_duplicates(
            self, tmp_path, monkeypatch, capsys):
        review_dir = tmp_path / "needs_review"
        review_dir.mkdir()
        log = tmp_path / "needs_review.log"
        log.write_text(f"duplicate-keep {review_dir}/A - One (2020)\n")

        def boom(path):
            raise PermissionError(13, "Permission denied", str(path))

        monkeypatch.setattr(os, "listdir", boom)
        rc = review.run_divert_duplicates(str(log), str(review_dir),
                                          str(tmp_path / "dupes"), apply=True)
        out = capsys.readouterr().out
        assert rc == 1
        assert "No duplicates parked" not in out
        assert "Could not list the needs-review directory" in out

    def test_run_review_reports_an_unreadable_log_instead_of_an_empty_queue(
            self, tmp_path, monkeypatch, capsys):
        log = tmp_path / "needs_review.log"
        log.write_text("skip /downloads/A - One (2020)\n")
        self._unreadable(monkeypatch, str(log))
        rc = review.run_review(str(tmp_path / "needs_review"), str(tmp_path),
                               str(log), import_fn=lambda *a, **k: None)
        out = capsys.readouterr().out
        assert rc == 1
        assert "nothing has been parked" not in out
        assert "Could not read the review log" in out


class TestReviewResume:
    """`--resume` picks up where the last session stopped.

    The queue is rebuilt from the log ∩ filesystem on every run and SHRINKS as albums
    import (move: yes empties their audio, so they fall into `gone`). A positional
    counter would therefore drift onto the wrong albums and silently skip the ones
    between; progress is recorded by folder name for that reason. These tests pin the
    name-keyed behaviour, not an index.
    """

    @staticmethod
    def _progress(beets_dir, names):
        beets_dir.mkdir(exist_ok=True)
        p = beets_dir / "needs_review.progress.json"
        p.write_text(json.dumps({"reviewed": list(names)}))
        return p

    def test_resume_skips_albums_already_reviewed(self, s, tmp_path):
        review_dir = tmp_path / "to_review"
        review_dir.mkdir()
        _album(review_dir, "A - One (2020)")
        _album(review_dir, "B - Two (2020)")
        log = tmp_path / "needs_review.log"
        log.write_text(
            "skip /downloads/A - One (2020)\n"
            "skip /downloads/B - Two (2020)\n"
        )
        beets_dir = tmp_path / "beets"
        self._progress(beets_dir, ["A - One (2020)"])
        imp = _fake_importer({})
        rc = review.run_review(
            str(review_dir), str(beets_dir), str(log), import_fn=imp, resume=True
        )
        assert rc == 0
        assert [os.path.basename(c[0]) for c in imp.calls] == ["B - Two (2020)"]

    def test_default_run_ignores_progress_but_still_records_it(self, s, tmp_path):
        # Recording is unconditional: --resume must have something to resume from
        # even when the previous session did not pass the flag.
        review_dir = tmp_path / "to_review"
        review_dir.mkdir()
        _album(review_dir, "A - One (2020)")
        _album(review_dir, "B - Two (2020)")
        log = tmp_path / "needs_review.log"
        log.write_text(
            "skip /downloads/A - One (2020)\n"
            "skip /downloads/B - Two (2020)\n"
        )
        beets_dir = tmp_path / "beets"
        progress = self._progress(beets_dir, ["A - One (2020)"])
        imp = _fake_importer({})
        rc = review.run_review(str(review_dir), str(beets_dir), str(log), import_fn=imp)
        assert rc == 0
        assert [os.path.basename(c[0]) for c in imp.calls] == \
            ["A - One (2020)", "B - Two (2020)"]
        assert set(json.loads(progress.read_text())["reviewed"]) == \
            {"A - One (2020)", "B - Two (2020)"}

    def test_progress_is_recorded_before_the_next_album_runs(self, s, tmp_path):
        # The operator restarts mid-queue; a session killed on album 2 must not
        # forget album 1. So the file is rewritten per album, not once at the end.
        review_dir = tmp_path / "to_review"
        review_dir.mkdir()
        _album(review_dir, "A - One (2020)")
        _album(review_dir, "B - Two (2020)")
        log = tmp_path / "needs_review.log"
        log.write_text(
            "skip /downloads/A - One (2020)\n"
            "skip /downloads/B - Two (2020)\n"
        )
        beets_dir = tmp_path / "beets"
        beets_dir.mkdir()
        seen = []

        def imp(folder, beets_config_dir):
            seen.append(folder)
            if len(seen) == 2:
                raise RuntimeError("beets blew up")
            return SimpleNamespace(returncode=0)

        with pytest.raises(RuntimeError):
            review.run_review(str(review_dir), str(beets_dir), str(log), import_fn=imp)
        progress = beets_dir / "needs_review.progress.json"
        assert json.loads(progress.read_text())["reviewed"] == ["A - One (2020)"]

    def test_unreadable_progress_reviews_the_whole_queue_and_says_so(self, s, tmp_path, capsys):
        # A corrupt file must never present an empty or truncated queue: the operator
        # would read that as "nothing left" and walk away from unreviewed albums.
        review_dir = tmp_path / "to_review"
        review_dir.mkdir()
        _album(review_dir, "A - One (2020)")
        _album(review_dir, "B - Two (2020)")
        log = tmp_path / "needs_review.log"
        log.write_text(
            "skip /downloads/A - One (2020)\n"
            "skip /downloads/B - Two (2020)\n"
        )
        beets_dir = tmp_path / "beets"
        beets_dir.mkdir()
        progress = beets_dir / "needs_review.progress.json"
        progress.write_text("{not json at all")
        imp = _fake_importer({})
        rc = review.run_review(
            str(review_dir), str(beets_dir), str(log), import_fn=imp, resume=True
        )
        assert rc == 0
        assert [os.path.basename(c[0]) for c in imp.calls] == \
            ["A - One (2020)", "B - Two (2020)"]
        assert str(progress) in capsys.readouterr().out

    def test_everything_reviewed_names_the_file_to_delete(self, s, tmp_path, capsys):
        # Distinct from the empty-queue message: there IS work parked, it has just all
        # been seen. The operator needs to be told how to start over.
        review_dir = tmp_path / "to_review"
        review_dir.mkdir()
        _album(review_dir, "A - One (2020)")
        log = tmp_path / "needs_review.log"
        log.write_text("skip /downloads/A - One (2020)\n")
        beets_dir = tmp_path / "beets"
        progress = self._progress(beets_dir, ["A - One (2020)"])
        imp = _fake_importer({})
        rc = review.run_review(
            str(review_dir), str(beets_dir), str(log), import_fn=imp, resume=True
        )
        assert rc == 0
        assert imp.calls == []
        assert str(progress) in capsys.readouterr().out

    def test_main_passes_resume_through_to_run_review(self, s, monkeypatch):
        # Guards the wiring gap this repo keeps producing: a flag that parses but that
        # nothing downstream reads.
        captured = {}
        monkeypatch.setattr(s, "parse_args", lambda: SimpleNamespace(
            config_dir="/c", var_dir="/v", resume=True,
            summary=False, divert_duplicates=False, apply=False,
        ))
        monkeypatch.setattr(s, "setup_file_paths", lambda args: None)
        monkeypatch.setattr(s, "load_and_validate_config", lambda: None)
        monkeypatch.setattr(s, "load_settings", lambda cfg: None)
        monkeypatch.setattr(
            review, "run_review", lambda **kw: (captured.update(kw), 0)[1]
        )
        assert review.main() == 0
        assert captured["resume"] is True

    def test_interrupted_session_resumes_on_the_album_it_died_on(self, s, tmp_path):
        # The whole feature, end to end: four parked albums, the session is killed
        # after the second, and --resume offers exactly the two it never reached --
        # including the ones that IMPORTED and so left the queue, which is where a
        # positional counter would drift.
        review_dir = tmp_path / "to_review"
        review_dir.mkdir()
        for name in ["A - One (2020)", "B - Two (2020)", "C - Three (2020)",
                     "D - Four (2020)"]:
            _album(review_dir, name)
        log = tmp_path / "needs_review.log"
        log.write_text("".join(
            f"skip /downloads/{n}\n" for n in
            ["A - One (2020)", "B - Two (2020)", "C - Three (2020)", "D - Four (2020)"]
        ))
        beets_dir = tmp_path / "beets"
        beets_dir.mkdir()
        first = []

        def killed_after_two(folder, beets_config_dir):
            first.append(os.path.basename(folder))
            if len(first) == 3:
                raise KeyboardInterrupt
            # A imports (audio removed, so it leaves the queue); B is left parked.
            if os.path.basename(folder) == "A - One (2020)":
                for root, _dirs, names in os.walk(folder):
                    for n in names:
                        if n.endswith(".flac"):
                            os.remove(os.path.join(root, n))
            return SimpleNamespace(returncode=0)

        with pytest.raises(KeyboardInterrupt):
            review.run_review(str(review_dir), str(beets_dir), str(log),
                              import_fn=killed_after_two)
        assert first == ["A - One (2020)", "B - Two (2020)", "C - Three (2020)"]

        second = _fake_importer({})
        rc = review.run_review(str(review_dir), str(beets_dir), str(log),
                               import_fn=second, resume=True)
        assert rc == 0
        # A left the queue by importing; B was recorded. C died mid-import and was
        # never recorded, so it is correctly offered again alongside D.
        assert [os.path.basename(c[0]) for c in second.calls] == \
            ["C - Three (2020)", "D - Four (2020)"]

    def _corrupt_queue(self, tmp_path):
        review_dir = tmp_path / "to_review"
        review_dir.mkdir()
        _album(review_dir, "A - One (2020)")
        log = tmp_path / "needs_review.log"
        log.write_text("skip /downloads/A - One (2020)\n")
        beets_dir = tmp_path / "beets"
        beets_dir.mkdir()
        progress = beets_dir / "needs_review.progress.json"
        progress.write_text("{not json at all")
        return review_dir, beets_dir, log, progress

    def test_unreadable_progress_on_a_default_run_says_it_is_being_replaced(
            self, s, tmp_path, capsys):
        # Without --resume, "reviewing the whole queue" is trivially true and hides
        # what actually happened: the earlier session's record is gone and this run
        # is about to overwrite it. The consequence is what the operator needs.
        review_dir, beets_dir, log, progress = self._corrupt_queue(tmp_path)
        review.run_review(str(review_dir), str(beets_dir), str(log),
                          import_fn=_fake_importer({}))
        out = capsys.readouterr().out
        assert str(progress) in out
        assert "replaced" in out

    def test_unreadable_progress_under_resume_says_the_queue_is_not_filtered(
            self, s, tmp_path, capsys):
        review_dir, beets_dir, log, progress = self._corrupt_queue(tmp_path)
        review.run_review(str(review_dir), str(beets_dir), str(log),
                          import_fn=_fake_importer({}), resume=True)
        out = capsys.readouterr().out
        assert str(progress) in out
        assert "whole queue" in out

    def test_the_progress_warning_follows_the_queue_header(self, s, tmp_path, capsys):
        # It explains why nothing was filtered out of the queue, so it belongs under
        # the queue line rather than above it, where it reads as a startup error.
        review_dir, beets_dir, log, progress = self._corrupt_queue(tmp_path)
        review.run_review(str(review_dir), str(beets_dir), str(log),
                          import_fn=_fake_importer({}), resume=True)
        out = capsys.readouterr().out
        assert out.index("Needs-review queue:") < out.index(str(progress))

    def test_a_stale_temp_progress_file_is_swept_when_nothing_is_reviewed(
            self, s, tmp_path):
        # os.replace is atomic, but a session killed between the write and the rename
        # leaves the temp sibling behind, and only an OSError path ever removed it.
        # A later session that records ANY album absorbs it for free -- same path,
        # truncated and then renamed away -- so the leak is the session that records
        # nothing: here a queue holding only duplicates, which returns before the
        # loop. Left alone the file sits in beets_config_dir indefinitely.
        review_dir = tmp_path / "to_review"
        review_dir.mkdir()
        _album(review_dir, "B - Dupe (2019)")
        log = tmp_path / "needs_review.log"
        log.write_text("duplicate-keep /downloads/B - Dupe (2019)\n")
        beets_dir = tmp_path / "beets"
        beets_dir.mkdir()
        stale = beets_dir / "needs_review.progress.json.tmp"
        stale.write_text('{"reviewed": ["half-writ')
        imp = _fake_importer({})
        review.run_review(str(review_dir), str(beets_dir), str(log), import_fn=imp)
        assert imp.calls == []          # nothing reviewed, so nothing recorded
        assert not stale.exists()


class TestStagingOverlayIsShared:
    """One implementation of the staging block, used by both `beet -c` writers.

    The daemon's writer and the manual reviewer's are separate files written by
    separate processes. `library:` and `musicbrainz:` were extracted into shared
    helpers after the manual path spent its whole life talking to musicbrainz.org;
    the staging block directly below them stayed hand-copied in both -- and the two
    copies had DIVERGED, each doing half of _yaml_quote and the opposite half
    (review escaped quotes in templates but not separators; beets_import did both).
    """

    def test_the_review_overlay_uses_the_shared_staging_block(self, s, monkeypatch, tmp_path):
        # The quote is what separates the two old copies: the reviewer wrote the
        # directory WITHOUT escaping it, so this assertion fails against a
        # re-inlined half-quoting copy and not merely against a missing helper.
        s.beets_staging_dir = '/media/beets_staging_q"x'
        captured = {}

        def fake_run(cmd, **kwargs):
            with open(cmd[cmd.index("-c") + 1], encoding="utf-8") as f:
                captured["text"] = f.read()
            return SimpleNamespace(returncode=0)

        monkeypatch.setattr(s.subprocess, "run", fake_run)
        review._run_beet_import(str(tmp_path / "A - One (2020)"), "/data/beets")
        block = s.beets_import.staging_overlay_yaml(
            "/data/beets", review.review_staging_dir())
        assert block
        assert block in captured["text"]

    def test_the_daemon_overlay_uses_the_shared_staging_block(self, s, tmp_path):
        config_dir = str(tmp_path / "beets")
        path = s.beets_import._write_beets_overlay(config_dir, "/media/beets_staging")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        block = s.beets_import.staging_overlay_yaml(config_dir, "/media/beets_staging")
        assert block
        assert block in text

    def test_the_shared_block_quotes_both_the_directory_and_the_templates(self, s, tmp_path):
        # _yaml_quote does two things -- separators to forward slashes AND quote
        # escaping -- and each old copy applied only one of them, to only one of the
        # two values. Both must get both.
        block = s.beets_import.staging_overlay_yaml(
            str(tmp_path), 'C:\\stage\\a"b')
        assert 'C:/stage/a\\"b' in block

    def test_no_staging_block_when_staging_is_off(self, s, tmp_path):
        assert s.beets_import.staging_overlay_yaml(str(tmp_path), None) == ""
        assert s.beets_import.staging_overlay_yaml(str(tmp_path), "") == ""


class TestExecdToolsAdoptTheDaemonsDirs:
    """The two `docker exec` entry points, wired to TestDaemonArgv's helper.

    Both had the same hole and it fails differently in each: the reviewer loads the
    wrong config.ini and hunts for albums under the wrong needs_review_dir, while
    force-import writes control.json where the daemon is not looking and prints
    "Force import queued." anyway.
    """

    def test_review_main_loads_the_daemons_config_dir(self, s, tmp_path, monkeypatch):
        monkeypatch.setattr(s, "is_docker", lambda: False)
        p = tmp_path / "soularr.argv"
        p.write_bytes(b"-c\x00/config\x00-v\x00/var\x00")
        monkeypatch.setattr(s, "DAEMON_ARGV_PATH", str(p))
        monkeypatch.setattr(sys, "argv", ["review"])
        seen = {}
        monkeypatch.setattr(s, "setup_file_paths", lambda args: seen.update(
            config_dir=args.config_dir, var_dir=args.var_dir))
        monkeypatch.setattr(s, "load_and_validate_config", lambda: None)
        monkeypatch.setattr(s, "load_settings", lambda cfg: None)
        monkeypatch.setattr(review, "run_review", lambda **kw: 0)
        assert review.main() == 0
        assert seen == {"config_dir": "/config", "var_dir": "/var"}

    def test_force_import_triggers_in_the_daemons_var_dir(self, s, tmp_path, monkeypatch):
        # The failure this prevents is a FALSE SUCCESS: the control file lands in
        # /data, the daemon reads /var, and the operator is told it is queued.
        monkeypatch.setattr(s, "is_docker", lambda: False)
        var = tmp_path / "var"
        var.mkdir()
        p = tmp_path / "soularr.argv"
        p.write_bytes(("-v\x00%s\x00" % var).encode("utf-8"))
        monkeypatch.setattr(s, "DAEMON_ARGV_PATH", str(p))
        monkeypatch.setattr(sys, "argv", ["force-import"])
        assert force_import.main([]) == 0
        assert (var / "control.json").exists()
        assert not (tmp_path / "control.json").exists()


class TestCountDiscards:
    def test_counts_by_class(self, tmp_path):
        log = tmp_path / "discarded.log"
        log.write_text(
            "distance /s/A\ntrack_count /s/B\ndistance /s/C\n", encoding="utf-8")
        out = review.count_discards(str(log))
        assert out["discarded"] == 3
        assert out["by_class"] == {"distance": 2, "track_count": 1}

    def test_dry_run_lines_counted_separately(self, tmp_path):
        log = tmp_path / "discarded.log"
        log.write_text(
            "distance /s/A\nwould-distance /s/B\n", encoding="utf-8")
        out = review.count_discards(str(log))
        assert out["discarded"] == 1
        assert out["would_discard"] == 1

    def test_rotated_generation_is_included(self, tmp_path):
        log = tmp_path / "discarded.log"
        log.write_text("distance /s/A\n", encoding="utf-8")
        (tmp_path / "discarded.log.1").write_text(
            "track_count /s/B\n", encoding="utf-8")
        assert review.count_discards(str(log))["discarded"] == 2

    def test_missing_log_is_zero(self, tmp_path):
        out = review.count_discards(str(tmp_path / "nope.log"))
        assert out == {"discarded": 0, "would_discard": 0, "by_class": {},
                       "would_by_class": {}, "spared": 0, "would_spare": 0}

    def test_path_mismatch_is_a_discard_class(self, tmp_path):
        log = tmp_path / "discarded.log"
        log.write_text("path_mismatch /s/A\nwould-path_mismatch /s/B\n",
                       encoding="utf-8")
        out = review.count_discards(str(log))
        assert out["by_class"] == {"path_mismatch": 1}
        assert out["would_by_class"] == {"path_mismatch": 1}

    def test_spares_are_not_discards(self, tmp_path):
        """A spare is an album the path check KEPT. Counting `would-spare` as
        a would-discard would inflate the very number the dry run is read by."""
        log = tmp_path / "discarded.log"
        log.write_text("spare /s/A\nwould-spare /s/B\n", encoding="utf-8")
        out = review.count_discards(str(log))
        assert out["discarded"] == 0 and out["would_discard"] == 0
        assert out["spared"] == 1 and out["would_spare"] == 1

    def test_malformed_lines_are_skipped(self, tmp_path):
        log = tmp_path / "discarded.log"
        log.write_text("\n\ndistance\ngarbage\ndistance /s/A\n", encoding="utf-8")
        assert review.count_discards(str(log))["discarded"] == 1

    def test_the_same_folder_twice_is_two_disposals(self, tmp_path):
        # Unlike load_verdicts, which keeps the last record per folder: each
        # line here is one disposal event, not one album.
        log = tmp_path / "discarded.log"
        log.write_text("distance /s/A\ndistance /s/A\n", encoding="utf-8")
        assert review.count_discards(str(log))["discarded"] == 2


class TestSummaryReportsDiscards:
    def _verdicts(self, tmp_path):
        v = tmp_path / "verdicts.jsonl"
        v.write_text(json.dumps({
            "folder": "A - One", "action": "skip", "n_candidates": 1,
            "candidates": [{"distance": 0.9, "data_source": "MusicBrainz"}],
        }) + "\n", encoding="utf-8")
        return v

    def test_discards_are_printed(self, tmp_path, capsys):
        log = tmp_path / "needs_review.log"
        log.write_text("skip /s/A - One\n", encoding="utf-8")
        discarded = tmp_path / "discarded.log"
        discarded.write_text("distance /s/B - Two\n", encoding="utf-8")
        review.run_summary(str(self._verdicts(tmp_path)), str(log),
                           discard_log_path=str(discarded))
        out = capsys.readouterr().out
        assert "Discarded" in out and "distance 1" in out

    def test_dry_run_counts_are_labelled_as_such(self, tmp_path, capsys):
        log = tmp_path / "needs_review.log"
        log.write_text("skip /s/A - One\n", encoding="utf-8")
        discarded = tmp_path / "discarded.log"
        discarded.write_text("would-distance /s/B - Two\n", encoding="utf-8")
        review.run_summary(str(self._verdicts(tmp_path)), str(log),
                           discard_log_path=str(discarded))
        out = capsys.readouterr().out
        assert "Would discard" in out
        assert "dry_run" in out

    def test_path_check_lines_are_reported(self, tmp_path, capsys):
        log = tmp_path / "needs_review.log"
        log.write_text("skip /s/A - One\n", encoding="utf-8")
        discarded = tmp_path / "discarded.log"
        discarded.write_text(
            "would-path_mismatch /s/B - Two\nwould-spare /s/C - Three\n"
            "spare /s/D - Four\n", encoding="utf-8")
        review.run_summary(str(self._verdicts(tmp_path)), str(log),
                           discard_log_path=str(discarded))
        out = capsys.readouterr().out
        assert "Would discard" in out and "path_mismatch 1" in out
        assert "Spared" in out
        assert "Would spare" in out

    def test_would_spare_does_not_claim_the_albums_were_discarded(
            self, tmp_path, capsys):
        """Two dry runs write `would-spare` with opposite outcomes. Under the
        master discard_dry_run nothing was disposed of, so a line saying these
        WERE discarded misleads the very step the dry run exists for."""
        log = tmp_path / "needs_review.log"
        log.write_text("skip /s/A - One\n", encoding="utf-8")
        discarded = tmp_path / "discarded.log"
        discarded.write_text("would-spare /s/C - Three\n", encoding="utf-8")
        review.run_summary(str(self._verdicts(tmp_path)), str(log),
                           discard_log_path=str(discarded))
        out = capsys.readouterr().out
        assert "WERE discarded" not in out
        assert "discard_path_check_dry_run" in out and "discard_dry_run" in out

    def test_no_discard_log_prints_nothing_extra(self, tmp_path, capsys):
        log = tmp_path / "needs_review.log"
        log.write_text("skip /s/A - One\n", encoding="utf-8")
        review.run_summary(str(self._verdicts(tmp_path)), str(log),
                           discard_log_path=str(tmp_path / "nope.log"))
        assert "Discarded" not in capsys.readouterr().out
