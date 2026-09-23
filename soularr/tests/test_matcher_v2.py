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
                       prefilter=False, match_out=None, known_lengths=None):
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
    represented by the worse one.

    Two-track albums throughout: a single needs corroboration of its own
    (TestSingleTrackNeedsCorroboration), which would refuse the weak folder here
    for a different reason."""

    _TRACKS = [{"title": "Home"}, {"title": "Shape"}]
    _WEAK = ["01 - Hope.flac", "02 - Shape.flac"]     # (0.75 + 1.0) / 2
    _STRONG = ["01 - Home.flac", "02 - Shape.flac"]

    def _setup(self, s, monkeypatch, folders):
        s.minimum_match_ratio = 0.7
        fetched = []

        def fake_fetch(username, file_dir):
            fetched.append(file_dir)
            return "ok", {"files": [{"filename": f} for f in folders[file_dir]]}

        monkeypatch.setattr(s, "get_or_fetch_directory", fake_fetch)
        s.broken_user = []
        return fetched

    def test_a_later_strong_folder_beats_an_earlier_weak_one(self, s, monkeypatch):
        self._setup(s, monkeypatch, {"weak": self._WEAK, "strong": self._STRONG})
        out = {}
        found, _d, file_dir = s.check_for_match(
            self._TRACKS, "flac", ("weak", "strong"), "u", "Album", match_out=out)
        assert found is True
        assert file_dir == "strong"
        assert out["ratio"] == pytest.approx(1.0)

    def test_a_strong_first_folder_stops_the_scan(self, s, monkeypatch):
        # Every further folder is a network browse; a strong match needs no rival.
        fetched = self._setup(s, monkeypatch, {"strong": self._STRONG, "other": self._STRONG})
        found, _d, file_dir = s.check_for_match(
            self._TRACKS, "flac", ("strong", "other"), "u", "Album", match_out={})
        assert (found, file_dir, fetched) == (True, "strong", ["strong"])

    def test_a_weak_folder_is_still_returned_when_it_is_the_only_one(self, s, monkeypatch):
        self._setup(s, monkeypatch, {"weak": self._WEAK, "junk": ["zz.flac", "yy.flac"]})
        out = {}
        found, _d, file_dir = s.check_for_match(
            self._TRACKS, "flac", ("weak", "junk"), "u", "Album", match_out=out)
        assert (found, file_dir) == (True, "weak")
        assert out["ratio"] == pytest.approx(0.875)


class TestSingleTrackNeedsCorroboration:
    """
    A multi-track album has to match EVERY title against a folder with the exact
    file count, so an accidental fit is improbable. A single has one title, and any
    one-file folder passes the count gate -- so the threshold alone admitted a
    different song containing the title. Reported: Far East Movement "For All"
    downloaded "(#20) House for All" (1:59 for a 3:42 track); v1's word truncation
    scored it 1.0. v2's normalised ratio still admits "My Love Story" for
    "Love Story" (0.87).

    So a one-track release needs corroboration: a STRONG title match, or a
    threshold match whose durations are both known and agree.
    """

    @pytest.fixture(autouse=True)
    def _config(self, s):
        s.minimum_match_ratio = 0.75
        s.track_duration_tolerance = 10

    def _single(self, s, title, filename, duration=None, length=None):
        file = {"filename": filename}
        if length is not None:
            file["length"] = length
        return s.album_match([{"title": title, "durationSeconds": duration}], [file],
                             "u", "flac", title)

    @pytest.mark.parametrize("title, filename", [
        ("For All", "20 - House for All.flac"),
        ("Love Story", "20 - My Love Story.flac"),
        ("Around the World", "03 - Trip Around the World.flac"),
    ])
    def test_a_title_contained_in_another_song_is_refused(self, s, title, filename):
        assert self._single(s, title, filename) is False

    def test_the_reported_case_with_its_real_durations(self, s):
        assert self._single(s, "For All", "20 - House for All.flac", 222, 119) is False

    def test_an_exact_single_still_matches(self, s):
        assert self._single(s, "For All", "01 - Far East Movement - For All.flac") is True

    def test_a_spelling_variant_needs_agreeing_durations(self, s):
        assert self._single(s, "Colour", "01 - Color.flac") is False
        assert self._single(s, "Colour", "01 - Color.flac", 200, 203) is True

    def test_duration_gate_off_means_strong_match_required(self, s):
        s.track_duration_tolerance = 0
        assert self._single(s, "Colour", "01 - Color.flac", 200, 203) is False

    def test_an_album_keeps_the_ordinary_threshold(self, s):
        # Corroboration comes from the other titles; nothing changes for albums.
        wanted = [{"title": "Colour"}, {"title": "Shape"}]
        files = [{"filename": "01 - Color.flac"}, {"filename": "02 - Shape.flac"}]
        assert s.album_match(wanted, files, "u", "flac", "Album") is True


class TestSearchResultLengths:
    """
    MEASURED on the test stack 2026-09-23: peers sent `length` on every
    search-result file (38/38 peers across two queries) but only 5 of 16 folder
    BROWSE listings carried it -- 7 of 8 peers on "Daft Punk Discovery" browsed
    with no audio attributes at all. Soularr matched only the browse listing, so
    the duration gate saw a length on about a third of candidates. The search
    results already hold the lengths; keep them in the index and fill the gaps.
    """

    @pytest.fixture(autouse=True)
    def _config(self, s, monkeypatch):
        s.minimum_match_ratio = 0.75
        s.track_duration_tolerance = 10
        monkeypatch.setattr(s, "allowed_filetypes", ["flac"])

    def _response(self, files):
        return [{"username": "u", "uploadSpeed": 1, "hasFreeUploadSlot": True,
                 "files": files}]

    def test_the_index_keeps_audio_lengths_by_full_path(self, s):
        index = s._index_responses(self._response([
            {"filename": "Music\\Album\\01 - A.flac", "length": 209},
            {"filename": "Music\\Album\\02 - B.flac", "length": 0},
            {"filename": "Music\\Album\\03 - C.flac"},
        ]))
        assert index["u"]["lengths"] == {"Music\\Album\\01 - A.flac": 209}
        assert index["u"]["flac"] == ("Music\\Album",)

    def test_a_peer_with_no_lengths_gets_no_map(self, s):
        index = s._index_responses(self._response([{"filename": "D\\01 - A.flac"}]))
        assert "lengths" not in index["u"]

    def _check(self, s, monkeypatch, title, browse_files, known, duration):
        cached = {"files": [dict(f) for f in browse_files]}
        monkeypatch.setattr(s, "get_or_fetch_directory", lambda u, d: ("cached", cached))
        s.broken_user = []
        found, _dir, _fd = s.check_for_match(
            [{"title": title, "durationSeconds": duration}], "flac", ("D",), "u", title,
            match_out={}, known_lengths=known)
        return found, cached

    def test_a_search_length_rejects_what_the_browse_could_not(self, s, monkeypatch):
        # The reported case: browse has no length, the search result says 1:59.
        found, _ = self._check(s, monkeypatch, "For All", [{"filename": "01 - For All.flac"}],
                               {"D\\01 - For All.flac": 119}, 222)
        assert found is False

    def test_a_search_length_corroborates_a_single(self, s, monkeypatch):
        found, _ = self._check(s, monkeypatch, "Colour", [{"filename": "01 - Color.flac"}],
                               {"D\\01 - Color.flac": 203}, 200)
        assert found is True

    def test_the_browse_length_wins_when_present(self, s, monkeypatch):
        found, _ = self._check(s, monkeypatch, "Song", [{"filename": "01 - Song.flac", "length": 200}],
                               {"D\\01 - Song.flac": 90}, 200)
        assert found is True

    def test_the_cached_listing_is_not_mutated(self, s, monkeypatch):
        _found, cached = self._check(s, monkeypatch, "Song", [{"filename": "01 - Song.flac"}],
                                     {"D\\01 - Song.flac": 200}, 200)
        assert "length" not in cached["files"][0]

    def test_collect_candidates_carries_the_lengths_through(self, s, monkeypatch):
        results = s._index_responses(self._response(
            [{"filename": "D\\01 - For All.flac", "length": 119}]))
        monkeypatch.setattr(s, "get_or_fetch_directory",
                            lambda u, d: ("cached", {"files": [{"filename": "01 - For All.flac"}]}))
        s.broken_user = []
        s.ignored_users = []
        album = {"id": 1, "title": "For All", "artistName": "Far East Movement"}
        tracks = [{"title": "For All", "durationSeconds": 222}]
        assert s._collect_candidates(album, tracks, results, "flac", False) == []


class TestDurationCoverageIsLogged:
    """The match log states how many tracks were checked against a duration, so a
    live run shows whether the gate is actually doing anything (it was idle on
    about two thirds of candidates until 2bd6e37 filled browse gaps)."""

    def test_success_line_reports_duration_coverage(self, s, caplog):
        s.minimum_match_ratio = 0.75
        s.track_duration_tolerance = 10
        wanted = [{"title": "One", "durationSeconds": 200},
                  {"title": "Two", "durationSeconds": 180},
                  {"title": "Three"}]
        files = [{"filename": "01 - One.flac", "length": 201},
                 {"filename": "02 - Two.flac"},
                 {"filename": "03 - Three.flac", "length": 99}]
        with caplog.at_level("INFO", logger="soularr"):
            assert s.album_match(wanted, files, "u", "flac", "Album") is True
        assert "durations checked 1/3" in caplog.text


class TestOnlyAudioOfTheFiletypeCanCoverATrack:
    """
    MEASURED on the test stack 2026-09-23: a Daft Punk "Discovery" folder with a
    `.lrc` beside every `.flac` matched a release whose planted durations (30s)
    no audio file fit. The duration gate rejected every .flac, and each wanted
    track was then assigned its LYRICS file: v2 compares names without the
    extension, so "01 One More Time.lrc" scores 1.0, and a sidecar has no length
    for the gate to object to. The count gate counts audio only, so it never saw
    them. A wanted track can only be covered by a file of the filetype matched.
    """

    @pytest.fixture(autouse=True)
    def _config(self, s):
        s.minimum_match_ratio = 0.75
        s.track_duration_tolerance = 10

    def test_sidecars_cannot_stand_in_for_rejected_audio(self, s):
        wanted = [{"title": "One More Time", "durationSeconds": 30},
                  {"title": "Aerodynamic", "durationSeconds": 30}]
        files = [{"filename": "01 One More Time.flac", "length": 320},
                 {"filename": "01 One More Time.lrc"},
                 {"filename": "02 Aerodynamic.flac", "length": 207},
                 {"filename": "02 Aerodynamic.lrc"}]
        assert s.album_match(wanted, files, "u", "flac 16/44.1", "Discovery") is False

    def test_a_folder_with_sidecars_still_matches_on_its_audio(self, s):
        wanted = [{"title": "One More Time", "durationSeconds": 320},
                  {"title": "Aerodynamic", "durationSeconds": 207}]
        files = [{"filename": "01 One More Time.flac", "length": 320},
                 {"filename": "01 One More Time.lrc"},
                 {"filename": "cover.jpg"},
                 {"filename": "02 Aerodynamic.FLAC", "length": 207}]
        out = {}
        assert s.album_match(wanted, files, "u", "flac", "Discovery", match_out=out) is True
        assert out["ratio"] == pytest.approx(1.0)

    def test_a_short_folder_padded_by_a_sidecar_is_refused(self, s):
        # Without durations: the audio is one track short, and a same-named .cue
        # must not make up the difference.
        wanted = [{"title": "Alpha"}, {"title": "Beta"}]
        files = [{"filename": "01 Alpha.flac"}, {"filename": "02 Beta.cue"}]
        assert s.album_match(wanted, files, "u", "flac", "Album") is False


class TestLiveNamingPatterns:
    """File names seen on real peers during the 2026-09-23 test-stack run that v2
    refused for the right album (OK Computer, 52 good folders)."""

    @pytest.fixture(autouse=True)
    def _threshold(self, s):
        s.minimum_match_ratio = 0.75

    @pytest.mark.parametrize("filename", [
        # Underscore-separated fields. v1 split on "_"; v2 turned "_" into spaces
        # and peeled only " - " segments, so the artist/album prefix stayed on.
        "Radiohead_OK Computer_01_Airbag.flac",
        "Radiohead_OK Computer_01-01_Airbag.flac",
        # A format/bitrate label is edition noise, not part of the title.
        "Radiohead - OK Computer - 01 - 01 - Airbag - (FLAC 991 kbps).flac",
        "01 - Airbag [24-96].flac",
        "01 - Airbag (24bit).flac",
    ])
    def test_matches_airbag(self, s, filename):
        assert _ratio(s, "Airbag", filename, album="OK Computer") == pytest.approx(1.0)

    def test_underscores_peel_only_up_to_the_track_number(self, s):
        # Peeling every "_" field would reduce "Blood_Money" to "Money", the v1
        # false positive; only fields up to the track number go.
        s.minimum_match_ratio = 0.5
        raw = s._match_ratio(s._wanted_keys("Money", "Album"), s._file_matchers("04_Blood_Money.flac"))
        assert raw < 0.95
        assert _ratio(s, "Blood Money", "04_Blood_Money.flac") == pytest.approx(1.0)

    def test_underscored_title_without_a_number_field_keeps_working(self, s):
        # Seen in the same run: "02-the_move.flac" (number glued with "-").
        assert _ratio(s, "The Move", "02-the_move.flac") == pytest.approx(1.0)
