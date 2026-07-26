"""
Tests for the on-demand needs-review importer (soularr/review.py).

The real `beet` CLI is never invoked: run_review takes an injectable `import_fn`
whose fake simulates beets' effect on a folder (emptying its audio on an "import",
leaving it on a "skip"). The pure log-parsing / path-translation helpers are tested
directly.
"""
import json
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

    def test_tallies_best_candidate_data_sources(self):
        verdicts = {
            "a": _verdict(folder="a", action="skip", data_source="MusicBrainz"),
            "b": _verdict(folder="b", action="skip", data_source="Deezer"),
            "c": _verdict(folder="c", action="skip", data_source="Deezer"),
            "d": _verdict(folder="d", action="skip", n_candidates=0),
        }
        assert review.summarize_verdicts(verdicts, {})["sources"] == {
            "Deezer": 2, "MusicBrainz": 1}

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
