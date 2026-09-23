"""
Matcher v2: title normalisation, duration gate, best-ratio reporting, and
ratio-aware candidate ranking.

The failures pinned here were measured, not imagined: at the shipped threshold
(minimum_filename_match_ratio = 0.75) the v1 matcher rejected the right file for
"Paranoid Android" vs "02 Paranoid Android (Remastered).flac" (0.638), and one
wrong track fails the whole folder -- a remastered rip labels EVERY track that
way. A miss is not free: find_download accounts it toward max_search_failures,
which removes the album from wanted.
"""
import pytest


def _ratio(s, title, filename, album="Some Album", **wanted_extra):
    """album_match's reported ratio for one wanted title against one file, or None."""
    out = {}
    ok = s.album_match([{"title": title, **wanted_extra}], [{"filename": filename}],
                       "user", "flac", album, match_out=out)
    return out["ratio"] if ok else None


class TestTitleNormalisation:
    @pytest.fixture(autouse=True)
    def _threshold(self, s):
        s.minimum_match_ratio = 0.75

    @pytest.mark.parametrize("title, filename", [
        ("Paranoid Android", "02 Paranoid Android (Remastered).flac"),
        ("Dreams", "02 - Dreams (2004 Remaster).flac"),
        ("Here Comes the Sun", "07 - Here Comes The Sun (2019 Mix).flac"),
        ("Here Comes the Sun", "07 - Here Comes The Sun - Remastered 2009.flac"),
        ("Here Comes the Sun", "07 - Here Comes The Sun - 2009 Remaster.flac"),
        ("Crazy in Love (feat. Jay-Z)", "01 - Crazy in Love.flac"),
        ("Crazy in Love", "01 - Crazy in Love (feat. Jay-Z).flac"),
        ("Crazy in Love", "01 - Crazy in Love feat. Jay-Z.flac"),
        ("Starman", "05 - Starman [2012 Remastered Version].flac"),
        ("Help!", "01 - Help! (Mono).flac"),
    ])
    def test_same_recording_with_edition_noise_matches(self, s, title, filename):
        assert _ratio(s, title, filename) is not None

    @pytest.mark.parametrize("title, filename", [
        ("Song", "03 - Song (Live).flac"),
        ("Song", "03 - Song (Demo).flac"),
        ("Wonderwall", "05 - Wonderwall (Live at Knebworth).flac"),
        ("Wonderwall", "05 - Wonderwall - Live.flac"),
        ("One", "01 - One (Remix).flac"),
        ("Heroes", "05 - Heroes (Single Version).flac"),
        ("Song", "03 - Song (Acoustic).flac"),
    ])
    def test_a_different_recording_still_fails(self, s, title, filename):
        # Only edition noise is stripped. Live, demo, remix, single edits and
        # acoustic takes are different recordings and must stay rejected.
        assert _ratio(s, title, filename) is None

    @pytest.mark.parametrize("title, filename", [
        ("Song (Live)", "03 - Song - Live.flac"),
        ("Live Forever", "01 - Live Forever.flac"),
        ("Live Forever", "01 - Live Forever (Remastered).flac"),
    ])
    def test_the_veto_needs_the_label_to_be_unwanted(self, s, title, filename):
        # A live track wanted AS live still matches, and "Live" in the body of a
        # title is the title, not a label.
        assert _ratio(s, title, filename) is not None

    @pytest.mark.parametrize("title, filename", [
        ("Don’t Stop Me Now", "12 - Don't Stop Me Now.flac"),
        ("Jóga", "04 - Joga.flac"),
        ("What’s Going On?", "01 - What's Going On.flac"),
        ("Part I: The Start", "01 - Part I - The Start.flac"),
        ("Part I: The Start", "01 - Part I_ The Start.flac"),
    ])
    def test_typography_and_accents_are_not_evidence(self, s, title, filename):
        assert _ratio(s, title, filename) == pytest.approx(1.0)

    def test_a_title_starting_with_a_number_keeps_it(self, s):
        # Stripping the track number must not also eat a title's own leading digits.
        assert _ratio(s, "99 Problems", "03 - 99 Problems.flac") == pytest.approx(1.0)

    def test_disc_track_prefix_is_stripped(self, s):
        assert _ratio(s, "Money", "1-06 Money.flac") == pytest.approx(1.0)

    def test_artist_and_album_prefix_is_stripped(self, s):
        assert _ratio(s, "Money", "Pink Floyd - The Dark Side of the Moon - 06 - Money.flac") \
            == pytest.approx(1.0)

    def test_non_latin_titles_are_not_folded_to_nothing(self, s):
        # An ASCII fold turns both of these into "" -- and two empty strings
        # compare as a PERFECT match. Different titles must stay different.
        assert _ratio(s, "東京", "01 - 大阪.flac") is None
        assert _ratio(s, "東京", "01 - 東京.flac") == pytest.approx(1.0)

    def test_a_title_that_is_only_noise_is_not_emptied(self, s):
        # Stripping "(Remastered)" from a title that is nothing else would leave an
        # empty key that scores 0 against every file -- the track, and so the whole
        # album, could never match -- or, were empties compared, 1.0 against any
        # other such track.
        assert _ratio(s, "(Remastered)", "01 - (Remastered).flac") == pytest.approx(1.0)
        assert _ratio(s, "(Remastered)", "01 - (Mono).flac") is None


class TestBestRatioIsReported:
    def test_reports_the_best_variant_not_the_first_passing_one(self, s):
        # v1 returned the first variant that cleared the threshold: 0.80 for the
        # untruncated name, although the truncated name is a perfect 1.0. The
        # ranking reads this figure, so it has to be the real one.
        s.minimum_match_ratio = 0.75
        assert _ratio(s, "Money", "06 - Money.flac") == pytest.approx(1.0)


class TestDurationGate:
    """
    Seekr stores each track's duration (m029, tracks.duration_s) and slskd reports
    each file's `length` in seconds. A title can't tell "Home" from "Hope" (0.75 at
    the shipped threshold), a radio edit from the album cut, or a rerecording from
    the original; the clock can. Applied only when BOTH sides know the duration --
    many peers' clients send no length, and older Seekr payloads send none -- so an
    unknown never costs a match.
    """

    @pytest.fixture(autouse=True)
    def _config(self, s):
        s.minimum_match_ratio = 0.75
        s.track_duration_tolerance = 10

    def _match(self, s, title, filename, duration, length):
        file = {"filename": filename}
        if length is not None:
            file["length"] = length
        return s.album_match([{"title": title, "durationSeconds": duration}], [file],
                             "user", "flac", "Album")

    def test_a_similar_title_with_the_wrong_length_is_rejected(self, s):
        assert self._match(s, "Home", "03 - Hope.flac", 200, 321) is False

    def test_the_right_title_with_a_different_length_is_rejected(self, s):
        # Same name, different recording: an edit, a rerecording, a mislabel.
        assert self._match(s, "Song", "03 - Song.flac", 240, 205) is False

    def test_within_tolerance_matches(self, s):
        assert self._match(s, "Song", "03 - Song.flac", 240, 249) is True

    def test_a_file_without_a_length_is_not_penalised(self, s):
        assert self._match(s, "Song", "03 - Song.flac", 240, None) is True

    def test_a_track_without_a_duration_is_not_penalised(self, s):
        assert self._match(s, "Song", "03 - Song.flac", None, 205) is True

    def test_zero_is_unknown_not_a_duration(self, s):
        # slskd reports length 0 for a file it could not read; that is no evidence.
        assert self._match(s, "Song", "03 - Song.flac", 240, 0) is True

    def test_a_payload_without_the_key_is_not_penalised(self, s):
        # The claim-payload contract: a key the matcher reads must never be
        # indexed unconditionally (docs/superpowers/handoffs/
        # 2026-08-31-claim-payload-contract-handoff.md).
        assert s.album_match([{"title": "Song"}], [{"filename": "03 - Song.flac", "length": 5}],
                             "user", "flac", "Album") is True

    def test_tolerance_zero_disables_the_gate(self, s):
        s.track_duration_tolerance = 0
        assert self._match(s, "Song", "03 - Song.flac", 240, 205) is True

    def test_duration_steers_the_assignment(self, s):
        # Two near-identical titles; only the durations say which file is which,
        # and a folder whose lengths fit neither way round must fail.
        wanted = [{"title": "Part 1", "durationSeconds": 100},
                  {"title": "Part 2", "durationSeconds": 300}]
        swapped = [{"filename": "01 - Part 1.flac", "length": 300},
                   {"filename": "02 - Part 2.flac", "length": 300}]
        assert s.album_match(wanted, swapped, "u", "flac", "Album") is False

    def test_folder_listings_keep_the_length(self, s):
        slim = s.slim_directory({"name": "d", "files": [
            {"filename": "a.flac", "size": 1, "length": 241, "code": 1}]})
        assert slim["files"][0]["length"] == 241


class TestDurationToleranceConfig:
    _INI = (
        "[Slskd]\napi_key = k\ndownload_dir = /dl\nhost_url = http://slskd\n"
        "[Seekr]\nhost_url = http://seekr\n"
        "[Search Settings]\n{line}"
    )

    def _load(self, s, monkeypatch, tmp_path, line):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        cfg_file = tmp_path / "config.ini"
        cfg_file.write_text(self._INI.format(line=line))
        s.config_file_path = str(cfg_file)
        monkeypatch.setattr(s, "_config_mtime", 0)
        assert s.maybe_reload_config() is True

    def test_read_from_search_settings(self, s, monkeypatch, tmp_path):
        self._load(s, monkeypatch, tmp_path, "track_duration_tolerance = 4\n")
        assert s.track_duration_tolerance == 4

    def test_defaults_to_ten_when_absent(self, s, monkeypatch, tmp_path):
        s.track_duration_tolerance = 99
        self._load(s, monkeypatch, tmp_path, "")
        assert s.track_duration_tolerance == 10

    def test_negative_is_off_not_a_negative_window(self, s, monkeypatch, tmp_path):
        self._load(s, monkeypatch, tmp_path, "track_duration_tolerance = -5\n")
        assert s.track_duration_tolerance == 0


# --------------------------------------------------------------------------- #
# Ranking: a strong match outranks a lighter-loaded weak one
# --------------------------------------------------------------------------- #
_DIR = {"files": [{"filename": "song.flac"}]}


def _record_enqueues(s, monkeypatch):
    monkeypatch.setattr(s, "download_filter", lambda ft, d: d)
    enqueued = []

    def fake_enqueue(username, files, file_dir, album_id=None):
        enqueued.append(username)
        return [{"filename": "x", "id": str(len(enqueued))}]

    monkeypatch.setattr(s, "slskd_do_enqueue", fake_enqueue)
    return enqueued


def _album(discs=1):
    return {"id": 1, "title": "Album", "artistName": "Artist",
            "media": [{"mediumNumber": n, "tracks": [{"title": f"t{n}"}]}
                      for n in range(1, discs + 1)]}


class TestRankingPrefersStrongMatches:
    """
    v1 ranked candidates by load, free slot and speed alone, so a folder scoring
    0.76 beat one scoring 1.0 whenever its peer was less busy. The ratio is coarse
    -- STRONG (>= STRONG_MATCH_RATIO) or not -- so load balancing still decides
    among equally good folders.
    """

    _RESULTS = {
        "idle": {"hasFreeUploadSlot": True, "uploadSpeed": 100},
        "busy": {"hasFreeUploadSlot": True, "uploadSpeed": 100},
    }

    def _try_enqueue(self, s, monkeypatch, ratios):
        enqueued = _record_enqueues(s, monkeypatch)
        monkeypatch.setattr(s, "_collect_candidates", lambda *a, **k: [
            (user, _DIR, f"dir-{user}", ratio) for user, ratio in ratios.items()])
        s.user_load = {"busy": 5, "idle": 0}
        ok, _ = s.try_enqueue(_album(), [], self._RESULTS, "flac")
        assert ok is True
        return enqueued

    def test_try_enqueue_strong_beats_less_loaded_weak(self, s, monkeypatch):
        assert self._try_enqueue(s, monkeypatch, {"busy": 1.0, "idle": 0.8}) == ["busy"]

    def test_try_enqueue_load_decides_within_the_strong_band(self, s, monkeypatch):
        assert self._try_enqueue(s, monkeypatch, {"busy": 1.0, "idle": 0.96}) == ["idle"]

    def test_try_enqueue_an_unknown_ratio_is_not_strong(self, s, monkeypatch):
        assert self._try_enqueue(s, monkeypatch, {"busy": 1.0, "idle": None}) == ["busy"]

    def test_enqueue_single_strong_beats_less_loaded_weak(self, s, monkeypatch):
        enqueued = _record_enqueues(s, monkeypatch)
        s.user_load = {"busy": 5, "idle": 0}
        candidates = [("idle", _DIR, "dir-idle", 0.8, 100, True),
                      ("busy", _DIR, "dir-busy", 1.0, 100, True)]
        ok, _d, _r = s._enqueue_single(_album(), candidates, "flac", {})
        assert ok is True
        assert enqueued == ["busy"]

    def test_try_multi_enqueue_strong_beats_free_slot_weak(self, s, monkeypatch):
        enqueued = _record_enqueues(s, monkeypatch)
        ratios = {"weak": 0.8, "strong": 1.0}

        def fake_match(tracks, filetype, file_dirs, username, title,
                       prefilter=False, match_out=None):
            match_out["ratio"] = ratios[username]
            return True, _DIR, f"dir-{username}-{tracks[0]['title']}"

        monkeypatch.setattr(s, "check_for_match", fake_match)
        s.user_load = {}
        results = {"weak": {"flac": ["d"], "hasFreeUploadSlot": True, "uploadSpeed": 100},
                   "strong": {"flac": ["d"], "hasFreeUploadSlot": False, "uploadSpeed": 100}}
        ok, _ = s.try_multi_enqueue(_album(discs=2), results, "flac")
        assert ok is True
        assert enqueued == ["strong", "strong"]

    def test_enqueue_multi_strong_beats_free_slot_weak(self, s, monkeypatch):
        enqueued = _record_enqueues(s, monkeypatch)
        s.user_load = {}
        disks = [{"disk_no": n, "disk_count": 2, "tracks": [{"title": f"t{n}"}],
                  "candidates": [("weak", _DIR, f"w{n}", 0.8, 100, True),
                                 ("strong", _DIR, f"s{n}", 1.0, 100, False)]}
                 for n in (1, 2)]
        ok, _d, _r = s._enqueue_multi(_album(discs=2), disks, "flac", {})
        assert ok is True
        assert enqueued == ["strong", "strong"]


class TestBestFolderPerPeer:
    """check_for_match returned a peer's FIRST matching folder. A peer holding the
    album twice -- a mislabelled folder first, the clean rip second -- was
    represented by the worse one."""

    def _setup(self, s, monkeypatch, folders):
        s.minimum_match_ratio = 0.7
        fetched = []

        def fake_fetch(username, file_dir):
            fetched.append(file_dir)
            return "ok", {"files": [{"filename": folders[file_dir]}]}

        monkeypatch.setattr(s, "get_or_fetch_directory", fake_fetch)
        s.broken_user = []
        return fetched

    def test_a_later_strong_folder_beats_an_earlier_weak_one(self, s, monkeypatch):
        folders = {"weak": "01 - Hope.flac", "strong": "01 - Home.flac"}
        self._setup(s, monkeypatch, folders)
        out = {}
        found, _d, file_dir = s.check_for_match(
            [{"title": "Home"}], "flac", ("weak", "strong"), "u", "Album", match_out=out)
        assert found is True
        assert file_dir == "strong"
        assert out["ratio"] == pytest.approx(1.0)

    def test_a_strong_first_folder_stops_the_scan(self, s, monkeypatch):
        # Every further folder is a network browse; a strong match needs no rival.
        folders = {"strong": "01 - Home.flac", "other": "01 - Home.flac"}
        fetched = self._setup(s, monkeypatch, folders)
        found, _d, file_dir = s.check_for_match(
            [{"title": "Home"}], "flac", ("strong", "other"), "u", "Album", match_out={})
        assert (found, file_dir, fetched) == (True, "strong", ["strong"])

    def test_a_weak_folder_is_still_returned_when_it_is_the_only_one(self, s, monkeypatch):
        self._setup(s, monkeypatch, {"weak": "01 - Hope.flac", "junk": "zz.flac"})
        out = {}
        found, _d, file_dir = s.check_for_match(
            [{"title": "Home"}], "flac", ("weak", "junk"), "u", "Album", match_out=out)
        assert (found, file_dir) == (True, "weak")
        assert out["ratio"] == pytest.approx(0.75)
