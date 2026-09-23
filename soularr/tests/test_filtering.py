"""Tests for filename sanitization, resource-fork detection and download/blacklist filtering."""
import pytest


# --------------------------------------------------------------------------- #
# sanitize_folder_name
# --------------------------------------------------------------------------- #
class TestSanitizeFolderName:
    @pytest.mark.parametrize("raw,expected", [
        ("Artist - Album", "Artist - Album"),
        ('Album: The "Best"', "Album The Best"),
        ("A/B\\C", "ABC"),
        ("name<>:?*|", "name"),
        ("  padded  ", "padded"),
    ])
    def test_sanitize(self, s, raw, expected):
        assert s.sanitize_folder_name(raw) == expected

    # ----------------------------------------------------------------- #
    # Dots. `.` is legal mid-name on every filesystem in play; only the
    # ENDS are special (leading hides the directory on Unix, trailing is
    # rejected by Windows and dropped by SMB). Stripping it everywhere
    # cost the folder-name hint beets matches on for no gain.
    # ----------------------------------------------------------------- #
    @pytest.mark.parametrize("raw,expected", [
        ("Vol. 2", "Vol. 2"),
        ("Mr. Blue Sky", "Mr. Blue Sky"),
        ("Artist - Album (feat. Someone)", "Artist - Album (feat. Someone)"),
        (".hidden", "hidden"),        # would be an invisible directory
        ("trailing.", "trailing"),    # rejected by Windows, dropped by SMB
        ("...Album...", "Album"),
        (". spaced .", "spaced"),
    ])
    def test_dots_are_kept_except_at_the_ends(self, s, raw, expected):
        assert s.sanitize_folder_name(raw) == expected

    @pytest.mark.parametrize("raw", ["CON", "nul", "Com1", "LPT9", "aux.txt"])
    def test_windows_reserved_names_are_escaped(self, s, raw):
        """Unusable as a whole component on Windows and on a mounted share,
        with or without an extension. Irrelevant on ext4 — which is why the
        collection has never hit one — and free to not lose an album over."""
        out = s.sanitize_folder_name(raw)
        # Reserved by STEM, so the stem is what must come out clean — appending
        # to the whole name leaves "aux.txt_", still refused by Windows.
        assert out.split(".")[0].upper() not in s.matching._RESERVED_NAMES
        assert out.startswith(raw.split(".")[0]), "must stay recognisable"

    def test_a_name_that_sanitizes_away_gets_a_fallback(self, s):
        """The empty string would make os.path.join collapse to the album's
        scope directory, staging the album's files directly into it — and the
        next album doing the same would mix its tracks into them."""
        assert s.sanitize_folder_name('<>:"/\\|?*') == "_"
        assert s.sanitize_folder_name("...") == "_"
        assert s.sanitize_folder_name("   ") == "_"

    def test_truncation_cannot_leave_a_trailing_dot(self, s):
        """The cap can cut anywhere, including immediately after a dot."""
        raw = "é" * 127 + "." + "x" * 50
        out = s.sanitize_folder_name(raw)
        assert not out.endswith(".")

    # ----------------------------------------------------------------- #
    # Byte-length cap.
    #
    # ext4/XFS/APFS cap one path COMPONENT at 255 *bytes*, not characters, so
    # a name far under 255 characters is still refused when it is mostly
    # multi-byte. Album 9961234 stranded a production import for two days
    # (2026-08-31 -> 2026-09-02): `Artist - Title (Year) [Type]` came to 270
    # UTF-8 bytes, os.makedirs raised ENAMETOOLONG out of
    # process_completed_album, and recover_pending_imports caught it and
    # re-journaled the album "importing" on every single start.
    # ----------------------------------------------------------------- #
    LONG_ARTIST = "⣎⡇ꉺლ༽இ•̛)ྀ◞ ༎ຶ ༽ৣৢ؞ৢ؞ؖ ꉺლ"
    LONG_TITLE = ("̸ ̡ ҉ ҉.·๑ඕั ҉ " * 7).strip()

    @classmethod
    def _real_folder_name(cls):
        return f"{cls.LONG_ARTIST} - {cls.LONG_TITLE} (2018) [Single]"

    def test_regression_fixture_is_genuinely_over_the_limit(self):
        """Pin the fixture itself.

        These literals are combining-mark soup; an editor, a copy-paste or a
        re-encode that quietly shortens them would leave the regression below
        passing while testing nothing. Assert the byte count that made the
        production failure, so the fixture fails loudly instead of silently.
        """
        assert len(self._real_folder_name().encode("utf-8")) == 270

    def test_caps_over_long_name_at_255_bytes(self, s):
        out = s.sanitize_folder_name(self._real_folder_name())
        assert len(out.encode("utf-8")) <= 255

    def test_truncation_never_splits_a_codepoint(self, s):
        """A cut mid-sequence writes bytes no filesystem can decode back."""
        out = s.sanitize_folder_name(self._real_folder_name())
        # Round-trips strictly: no replacement chars, no partial sequences.
        assert out.encode("utf-8").decode("utf-8") == out
        assert "�" not in out

    @pytest.mark.parametrize("raw,expect_truncated", [
        ("a" * 255, False),   # exactly at the limit
        ("a" * 256, True),    # one byte over
        ("é" * 127, False),   # 254 bytes, 127 chars — multi-byte, just under
        ("é" * 128, True),    # 256 bytes, 128 chars — under 255 CHARS, still cut
    ])
    def test_boundary_is_bytes_not_characters(self, s, raw, expect_truncated):
        out = s.sanitize_folder_name(raw)
        assert len(out.encode("utf-8")) <= 255
        assert (out != raw) is expect_truncated

    def test_truncated_name_keeps_the_artist(self, s):
        """Truncation takes the tail, so beets still gets the leading artist."""
        out = s.sanitize_folder_name(self._real_folder_name())
        assert out.startswith(self.LONG_ARTIST)

    def test_no_trailing_whitespace_after_truncation(self, s):
        """A cut can land on a space; a trailing blank breaks SMB and Windows.

        The input is built so the cut lands EXACTLY on the space: "é" * 127 is
        254 bytes, so byte 255 is the space itself. An earlier version of this
        test used "é" * 100 + " " + "x" * 200, where the cut landed among the
        trailing x's — it passed with the final .strip() removed, i.e. it
        proved nothing. Verified red against that implementation.
        """
        raw = "é" * 127 + " " + "x" * 50
        out = s.sanitize_folder_name(raw)
        assert out == out.strip()
        assert out == "é" * 127


# --------------------------------------------------------------------------- #
# is_resource_fork
# --------------------------------------------------------------------------- #
class TestIsResourceFork:
    @pytest.mark.parametrize("name", [
        "path\\._hidden.flac",
        "path\\@eaDir",
        "path\\@SynoResource",
        "._song.flac",
    ])
    def test_detects_forks(self, s, name):
        assert s.is_resource_fork(name) is True

    @pytest.mark.parametrize("name", [
        "path\\song.flac",
        "normal.mp3",
        "album\\01 - track.flac",
    ])
    def test_allows_normal_files(self, s, name):
        assert s.is_resource_fork(name) is False


# --------------------------------------------------------------------------- #
# download_filter
# --------------------------------------------------------------------------- #
class TestDownloadFilter:
    def test_strips_resource_forks_even_when_filtering_off(self, s):
        s.download_filtering = False
        directory = {"files": [
            {"filename": "song.flac"},
            {"filename": "._song.flac"},
        ]}
        result = s.download_filter("flac", directory)
        names = [f["filename"] for f in result["files"]]
        assert "._song.flac" not in names
        assert "song.flac" in names

    def test_filtering_off_keeps_other_files(self, s):
        s.download_filtering = False
        directory = {"files": [{"filename": "song.flac"}, {"filename": "cover.jpg"}]}
        result = s.download_filter("flac", directory)
        assert len(result["files"]) == 2

    def test_filtering_on_removes_non_audio(self, s):
        s.download_filtering = True
        s.use_extension_whitelist = False
        directory = {"files": [
            {"filename": "song.flac"},
            {"filename": "cover.jpg"},
            {"filename": "playlist.m3u"},
        ]}
        result = s.download_filter("flac", directory)
        names = [f["filename"] for f in result["files"]]
        assert names == ["song.flac"]

    def test_filtering_on_with_whitelist_keeps_extra_extensions(self, s):
        s.download_filtering = True
        s.use_extension_whitelist = True
        s.extensions_whitelist = ["txt", "jpg"]
        directory = {"files": [
            {"filename": "song.flac"},
            {"filename": "cover.jpg"},
            {"filename": "notes.txt"},
            {"filename": "playlist.m3u"},
        ]}
        result = s.download_filter("flac", directory)
        names = sorted(f["filename"] for f in result["files"])
        assert names == ["cover.jpg", "notes.txt", "song.flac"]

    def test_filetype_attribute_token_split(self, s):
        s.download_filtering = True
        directory = {"files": [{"filename": "song.flac"}, {"filename": "x.mp3"}]}
        result = s.download_filter("flac 24/192", directory)
        assert [f["filename"] for f in result["files"]] == ["song.flac"]

    def test_case_insensitive_extension(self, s):
        s.download_filtering = True
        directory = {"files": [{"filename": "song.FLAC"}]}
        result = s.download_filter("flac", directory)
        assert len(result["files"]) == 1

    def test_no_unwanted_returns_directory_unchanged(self, s):
        s.download_filtering = True
        directory = {"files": [{"filename": "a.flac"}, {"filename": "b.flac"}]}
        result = s.download_filter("flac", directory)
        assert len(result["files"]) == 2

    def test_input_directory_not_mutated(self, s):
        # The input may be the folder_cache's own directory object; filtering
        # must return a copy rather than mutate it.
        s.download_filtering = True
        s.use_extension_whitelist = False
        directory = {"files": [{"filename": "song.flac"}, {"filename": "cover.jpg"}]}
        original_files = list(directory["files"])
        result = s.download_filter("flac", directory)
        assert directory["files"] == original_files
        assert [f["filename"] for f in result["files"]] == ["song.flac"]


# --------------------------------------------------------------------------- #
# slim_directory
# --------------------------------------------------------------------------- #
class TestSlimDirectory:
    def test_drops_unused_fields(self, s):
        directory = {
            "name": "remote\\dir",
            "fileCount": 2,
            "locked": False,
            "files": [{
                "filename": "song.flac",
                "size": 1234,
                "bitRate": 1411,
                "sampleRate": 44100,
                "bitDepth": 16,
                "code": 1,
                "extension": ".flac",
                "isLocked": False,
                "length": 240,
            }],
        }
        slimmed = s.slim_directory(directory)
        assert set(slimmed.keys()) == {"name", "files"}
        assert slimmed["files"] == [{
            "filename": "song.flac",
            "size": 1234,
            "bitRate": 1411,
            "sampleRate": 44100,
            "bitDepth": 16,
            # Kept since matcher v2: the duration gate reads it.
            "length": 240,
        }]

    def test_missing_optional_fields_skipped(self, s):
        directory = {"files": [{"filename": "a.flac", "size": 1}]}
        slimmed = s.slim_directory(directory)
        assert slimmed["name"] == ""
        assert slimmed["files"] == [{"filename": "a.flac", "size": 1}]

    def test_input_not_mutated(self, s):
        directory = {"name": "d", "files": [{"filename": "a.flac", "junk": 1}]}
        s.slim_directory(directory)
        assert directory["files"][0]["junk"] == 1


# --------------------------------------------------------------------------- #
# is_blacklisted
# --------------------------------------------------------------------------- #
class TestIsBlacklisted:
    def test_match(self, s):
        s.title_blacklist = ["live", "remix"]
        assert s.is_blacklisted("Greatest Hits Live") is True

    def test_case_insensitive(self, s):
        s.title_blacklist = ["live"]
        assert s.is_blacklisted("GREATEST LIVE SET") is True

    def test_no_match(self, s):
        s.title_blacklist = ["live"]
        assert s.is_blacklisted("Studio Album") is False

    def test_empty_blacklist(self, s):
        s.title_blacklist = []
        assert s.is_blacklisted("Anything") is False


# --------------------------------------------------------------------------- #
# filter_list
# --------------------------------------------------------------------------- #
class TestFilterList:
    def _album(self, aid, title="Title", artist="Artist"):
        return {"id": aid, "title": title, "artistName": artist}

    def test_returns_all_when_nothing_filtered(self, s):
        s.enable_search_denylist = False
        s.title_blacklist = []
        albums = [self._album(1), self._album(2)]
        result = s.filter_list(albums)
        assert len(result) == 2

    def test_removes_blacklisted_titles(self, s):
        s.enable_search_denylist = False
        s.title_blacklist = ["live"]
        albums = [self._album(1, "Studio"), self._album(2, "Live At Wembley")]
        result = s.filter_list(albums)
        assert [a["id"] for a in result] == [1]

    def test_returns_none_when_all_filtered(self, s):
        s.enable_search_denylist = False
        s.title_blacklist = ["live"]
        albums = [self._album(1, "Live One"), self._album(2, "Live Two")]
        assert s.filter_list(albums) is None

    def test_denylist_skips_exhausted_albums(self, s, tmp_path):
        s.enable_search_denylist = True
        s.max_search_failures = 3
        # Album 1 has hit max failures -> denylisted; album 2 hasn't.
        denylist = {"1": {"failures": 3, "last_attempt": "x", "album_id": 1}}
        s.save_search_denylist(s.denylist_file_path, denylist)
        albums = [self._album(1), self._album(2)]
        result = s.filter_list(albums)
        assert [a["id"] for a in result] == [2]

    def test_decayed_denylist_entry_is_searched_again(self, s):
        from datetime import datetime, timedelta
        s.enable_search_denylist = True
        s.max_search_failures = 3
        s.denylist_decay_hours = 720
        stale = (datetime.now() - timedelta(hours=800)).strftime("%Y-%m-%dT%H:%M:%S")
        # Exhausted but last attempted well outside the decay window -> eligible.
        s.save_search_denylist(s.denylist_file_path,
                               {"1": {"failures": 3, "last_attempt": stale, "album_id": 1}})
        result = s.filter_list([self._album(1)])
        assert [a["id"] for a in result] == [1]

    def test_does_not_mutate_input(self, s):
        s.enable_search_denylist = False
        s.title_blacklist = []
        albums = [self._album(1)]
        s.filter_list(albums)
        # filter_list deep-copies; original list intact
        assert albums == [self._album(1)]
