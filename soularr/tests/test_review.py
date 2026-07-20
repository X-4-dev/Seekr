"""
Tests for the on-demand needs-review importer (soularr/review.py).

The real `beet` CLI is never invoked: run_review takes an injectable `import_fn`
whose fake simulates beets' effect on a folder (emptying its audio on an "import",
leaving it on a "skip"). The pure log-parsing / path-translation helpers are tested
directly.
"""
import os
from types import SimpleNamespace

from soularr import review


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
