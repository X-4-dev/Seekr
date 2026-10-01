"""Tests for the discard_weak beets plugin (tools/beets-plugs/discard_weak.py).

The plugin runs inside the `beet` process, so it lives outside the soularr
package and imports nothing from it. Tests reach it by putting its pluginpath
directory on sys.path and importing it as a top-level module, exactly as beets
does. No real import session is constructed: the decision functions take
task-shaped objects, so SimpleNamespace fakes exercise them fully.
"""
import os
import sys
import time
from types import SimpleNamespace

_PLUGINPATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "..", "tools", "beets-plugs",
)
sys.path.insert(0, _PLUGINPATH)

import discard_weak  # noqa: E402


class _Distance:
    """Stands in for beets' Distance: a float-able object."""

    def __init__(self, value):
        self._value = value

    def __float__(self):
        return self._value


def _match(distance=0.02, missing=0, unmatched=0):
    return SimpleNamespace(
        info=SimpleNamespace(
            data_source="MusicBrainz", album_id="mb-1",
            artist="Boards of Canada", album="Geogaddi",
        ),
        distance=_Distance(distance),
        extra_tracks=[object()] * missing,
        extra_items=[object()] * unmatched,
    )


def _task(candidates=None, paths=(b"/downloads/.staging/8412/Artist - Album",),
          action="SKIP", items=3):
    return SimpleNamespace(
        is_album=True,
        items=[object()] * items,
        paths=list(paths),
        candidates=list(candidates or []),
        choice_flag=SimpleNamespace(name=action),
    )


_POLICY = {"no_candidates": "park", "track_count": "discard", "max_distance": 0.85}


class TestClassify:
    def test_no_candidates_at_all(self):
        assert discard_weak.classify(_task(candidates=[])) == "no_candidates"

    def test_missing_tracks_is_track_count(self):
        task = _task(candidates=[_match(distance=0.05, missing=1)])
        assert discard_weak.classify(task) == "track_count"

    def test_unmatched_tracks_is_track_count(self):
        task = _task(candidates=[_match(distance=0.05, unmatched=2)])
        assert discard_weak.classify(task) == "track_count"

    def test_otherwise_distance(self):
        assert discard_weak.classify(_task(candidates=[_match(0.9)])) == "distance"


class TestShouldDiscard:
    def test_no_candidates_parks_under_default_policy(self):
        assert discard_weak.should_discard(_task(candidates=[]), _POLICY) is False

    def test_no_candidates_discards_when_policy_says_so(self):
        policy = dict(_POLICY, no_candidates="discard")
        assert discard_weak.should_discard(_task(candidates=[]), policy) is True

    def test_track_count_discards_regardless_of_distance(self):
        task = _task(candidates=[_match(distance=0.01, missing=1)])
        assert discard_weak.should_discard(task, _POLICY) is True

    def test_track_count_parks_when_policy_says_so(self):
        policy = dict(_POLICY, track_count="park")
        task = _task(candidates=[_match(distance=0.01, missing=1)])
        assert discard_weak.should_discard(task, policy) is False

    def test_distance_worse_than_threshold_discards(self):
        task = _task(candidates=[_match(distance=0.86)])
        assert discard_weak.should_discard(task, _POLICY) is True

    def test_distance_at_threshold_parks(self):
        # Strictly greater than. A candidate exactly at the threshold is kept:
        # the boundary belongs to the safe side.
        task = _task(candidates=[_match(distance=0.85)])
        assert discard_weak.should_discard(task, _POLICY) is False

    def test_typical_parked_album_is_never_touched(self):
        # strong_rec_thresh is 0.18, so everything that parks scores at least
        # that. A real album with imperfect tags must survive the default.
        task = _task(candidates=[_match(distance=0.25)])
        assert discard_weak.should_discard(task, _POLICY) is False

    def test_unreadable_distance_parks(self):
        bad = SimpleNamespace(distance=object(), extra_tracks=[], extra_items=[])
        assert discard_weak.should_discard(_task(candidates=[bad]), _POLICY) is False


def _named(artist="Boards of Canada", album="Geogaddi", distance=0.4,
           missing=0, **info):
    """A candidate carrying the names the path check reads."""
    match = _match(distance=distance, missing=missing)
    match.info.artist = artist
    match.info.album = album
    for key, value in info.items():
        setattr(match.info, key, value)
    return match


class TestPathText:
    """The path check reads only what sits BELOW the source root: the root's
    own name is the operator's, not the album's, and `/mnt/data/uploaded_music`
    would otherwise make an artist called "Music" agree with every album."""

    def test_the_part_below_the_source(self, tmp_path):
        src = tmp_path / "uploaded_music"
        album = src / "Artist" / "Album"
        album.mkdir(parents=True)
        assert discard_weak.path_text(str(album), [str(src)]) == os.path.join(
            "Artist", "Album")

    def test_outside_every_source_is_unknown(self, tmp_path):
        (tmp_path / "src").mkdir()
        (tmp_path / "other").mkdir()
        assert discard_weak.path_text(
            str(tmp_path / "other"), [str(tmp_path / "src")]) is None

    def test_the_source_itself_is_unknown(self, tmp_path):
        assert discard_weak.path_text(str(tmp_path), [str(tmp_path)]) is None

    def test_a_name_that_may_have_been_cut_short_is_unknown(self):
        """sanitize_folder_name caps names at 255 BYTES and keeps the head, so
        a long credit loses the title's tail. A cut title scores low and would
        read as a disagreement -- deleting the right album. Pure path
        arithmetic, so no directory is created: Windows could not hold it."""
        src = os.path.join(os.sep, "downloads")
        name = "Herbert von Karajan - " + "Symphony No. 9 " * 16
        assert len(name.encode("utf-8")) >= 240
        album = os.path.join(src, ".staging", "8412", name[:250])
        assert discard_weak.path_text(album, [src]) is None

    def test_the_cut_off_counts_bytes_not_characters(self):
        # 130 characters, 260 bytes: over the limit only in bytes.
        src = os.path.join(os.sep, "downloads")
        album = os.path.join(src, "é" * 130)
        assert discard_weak.path_text(album, [src]) is None

    def test_a_name_under_the_cut_off_is_read(self):
        src = os.path.join(os.sep, "downloads")
        album = os.path.join(src, "8412", "A" * 200)
        assert discard_weak.path_text(album, [src]) == os.path.join(
            "8412", "A" * 200)


class TestArtistInPath:
    def _text(self, folder):
        return discard_weak.fold(folder)

    def test_case_insensitive_substring(self):
        info = _named(artist="Boards of Canada").info
        assert discard_weak.artist_in_path(
            info, self._text("BOARDS OF CANADA - Geogaddi (2002)")) is True

    def test_absent_artist(self):
        info = _named(artist="Aphex Twin").info
        assert discard_weak.artist_in_path(
            info, self._text("Boards of Canada - Geogaddi")) is False

    def test_the_artist_may_be_a_parent_folder(self):
        info = _named(artist="Boards of Canada").info
        text = self._text(os.path.join("Boards of Canada", "2002 - Geogaddi"))
        assert discard_weak.artist_in_path(info, text) is True

    def test_characters_soularr_strips_from_folder_names(self):
        # sanitize_folder_name removes <>:"/\|?* outright: AC/DC -> ACDC.
        info = _named(artist="AC/DC").info
        assert discard_weak.artist_in_path(
            info, self._text("ACDC - Back in Black (1980)")) is True

    def test_other_spellings_of_the_same_punctuation(self):
        info = _named(artist="AC/DC").info
        assert discard_weak.artist_in_path(
            info, self._text("AC-DC - Back in Black")) is True

    def test_accents(self):
        info = _named(artist="Sigur Rós").info
        assert discard_weak.artist_in_path(
            info, self._text("Sigur Ros - Takk")) is True

    def test_ampersand_and_and(self):
        info = _named(artist="Simon & Garfunkel").info
        assert discard_weak.artist_in_path(
            info, self._text("Simon and Garfunkel - Bookends")) is True

    def test_a_leading_the(self):
        info = _named(artist="The Beatles").info
        assert discard_weak.artist_in_path(
            info, self._text("Beatles - Abbey Road")) is True

    def test_one_artist_of_a_joint_credit(self):
        info = _named(artist="Prince and The Revolution",
                      artists=["Prince", "The Revolution"]).info
        assert discard_weak.artist_in_path(
            info, self._text("Prince - Purple Rain")) is True

    def test_the_sort_name(self):
        info = _named(artist="坂本龍一", artist_sort="Sakamoto, Ryuichi",
                      artists_credit=["Ryuichi Sakamoto"]).info
        assert discard_weak.artist_in_path(
            info, self._text("Ryuichi Sakamoto - async")) is True

    def test_various_artists_is_no_basis_for_disagreement(self):
        """"Various Artists" names nobody, and uploaders write it as "VA" or
        leave it out. The album title carries a compilation."""
        info = _named(artist="Various Artists").info
        assert discard_weak.artist_in_path(
            info, self._text("Now That's What I Call Music 42")) is True

    # Fuzzy: Seekr's spelling of an artist and every MusicBrainz spelling can
    # differ by a character, and an exact test reads that as a definite
    # disagreement -- which deletes the right album, however well the title
    # matches.
    def test_a_symbol_standing_in_for_a_letter(self):
        info = _named(artist="P!nk").info
        assert discard_weak.artist_in_path(
            info, self._text("Pink - Funhouse (2008)")) is True

    def test_a_dollar_for_an_s(self):
        info = _named(artist="Ke$ha").info
        assert discard_weak.artist_in_path(
            info, self._text("Kesha - Animal (2010)")) is True

    def test_a_digit_for_a_letter(self):
        info = _named(artist="deadmau5").info
        assert discard_weak.artist_in_path(
            info, self._text("Deadmaus - For Lack of a Better Name")) is True

    def test_an_abbreviated_word(self):
        info = _named(artist="Guns N' Roses").info
        assert discard_weak.artist_in_path(
            info, self._text("Guns and Roses - Appetite for Destruction")) is True

    def test_fuzziness_follows_the_similarity_setting(self):
        # At 1.0 only an exact (folded) substring agrees.
        info = _named(artist="P!nk").info
        assert discard_weak.artist_in_path(
            info, self._text("Pink - Funhouse (2008)"), 1.0) is False

    def test_an_unrelated_artist_still_disagrees(self):
        for artist in ("Aphex Twin", "Autechre", "Squarepusher", "Radiohead"):
            info = _named(artist=artist).info
            assert discard_weak.artist_in_path(
                info, self._text("Boards of Canada - Geogaddi (2002)")) is False, artist

    def test_a_short_name_does_not_match_a_shorter_stretch(self):
        """Letting the window shrink below a three- or four-letter name makes
        it agree with nearly anything: "Blur" with "Kind of BLUe", "Sia" with
        "variouSArtists". A false agreement only keeps an album, but enough of
        them make the mismatch class inert for short names."""
        cases = (("Blur", "Miles Davis - Kind of Blue (1959)"),
                 ("Sia", "Various Artists - Now 42"))
        for artist, folder in cases:
            info = _named(artist=artist).info
            assert discard_weak.artist_in_path(
                info, self._text(folder)) is False, artist

    def test_a_name_that_folds_to_nothing_is_unknown(self):
        info = _named(artist="!!!").info
        assert discard_weak.artist_in_path(info, self._text("Chk Chk Chk")) is None


class TestAlbumSimilarity:
    def _sim(self, title, folder):
        return discard_weak.album_similarity(title, discard_weak.fold(folder))

    def test_the_title_inside_a_longer_folder_name(self):
        assert self._sim("OK Computer",
                         "Radiohead - OK Computer (1997) [FLAC]") == 1.0

    def test_small_differences_score_high(self):
        assert self._sim("Geogaddi", "Boards of Canada - Geogadi") > 0.8

    def test_an_unrelated_title_scores_low(self):
        assert self._sim("Music Has the Right to Children",
                         "Boards of Canada - Geogaddi (2002)") < 0.6

    def test_edition_suffixes_are_optional(self):
        assert self._sim("Abbey Road (Super Deluxe Edition)",
                         "The Beatles - Abbey Road (2019)") == 1.0

    def test_volume_and_part_abbreviations(self):
        assert self._sim("Part 1", "X - Pt. 1") == 1.0
        assert self._sim("Greatest Hits, Vol. 2",
                         "ABBA - Greatest Hits Volume 2") == 1.0

    def test_a_long_title_is_not_scored_as_junk(self):
        """From 200 characters on, difflib's autojunk heuristic treats every
        character that recurs often as junk, and a near-identical pair can
        score 0.0 -- a false disagreement, which deletes. Contrived text, but
        it is the mechanism; natural titles are hit less predictably."""
        title = "ab" * 60 + "cdefghijklmnopqrstuvwxyz" * 4
        assert len(title) >= 200
        assert discard_weak.album_similarity(title, "x" + title[1:]) > 0.99

    def test_a_long_title_inside_a_longer_folder_is_not_junk(self):
        title = "ab" * 60 + "cdefghijklmnopqrstuvwxyz" * 4
        folder = "artist" + "x" + title[1:] + "2001"
        assert discard_weak.album_similarity(title, folder) > 0.99

    def test_an_empty_title_is_unknown(self):
        assert self._sim("", "Anything") is None
        assert self._sim(None, "Anything") is None


class TestPathAgreement:
    def _agreement(self, *candidates):
        text = "8412/Boards of Canada - Geogaddi (2002)"
        return discard_weak.path_agreement(
            _task(candidates=list(candidates)), text, 0.8)

    def test_best_candidate_agrees(self):
        assert self._agreement(_named()) == "agrees"

    def test_wrong_artist_disagrees(self):
        assert self._agreement(_named(artist="Aphex Twin")) == "disagrees"

    def test_wrong_album_disagrees(self):
        assert self._agreement(_named(album="Tomorrow's Harvest")) == "disagrees"

    def test_any_candidate_agreeing_is_enough(self):
        """A reviewer can pick a lower-ranked candidate, so one that matches
        the folder is a reason to keep the album for review."""
        assert self._agreement(
            _named(artist="Aphex Twin"), _named()) == "agrees"

    def test_no_candidates_is_unknown(self):
        assert self._agreement() == "unknown"

    def test_an_unjudgeable_candidate_blocks_disagreement(self):
        # Nothing may be discarded on a name we could not read.
        assert self._agreement(
            _named(artist="Aphex Twin"), _named(album="")) == "unknown"

    def test_a_near_spelling_of_the_artist_agrees(self):
        text = "8412/Pink - Funhouse (2008)"
        task = _task(candidates=[_named(artist="P!nk", album="Funhouse")])
        assert discard_weak.path_agreement(task, text, 0.8) == "agrees"

    def test_a_self_titled_candidate_does_not_agree_on_the_artist_alone(self):
        """The artist part of the folder is not evidence for the title. Both
        were parked on the live queue 2026-09-29 instead of being discarded."""
        cases = (("8412/Webb Pierce - Webb! (1959)", "Webb Pierce", "Webb Pierce"),
                 ("8412/Desert Rose Band - Running (1988)",
                  "The Desert Rose Band", "The Desert Rose Band"))
        for folder, artist, album in cases:
            task = _task(candidates=[_named(artist=artist, album=album)])
            assert discard_weak.path_agreement(
                task, folder, 0.8) == "disagrees", folder

    def test_the_self_titled_album_itself_still_agrees(self):
        text = "8412/Webb Pierce - Webb Pierce (1955)"
        task = _task(candidates=[_named(artist="Webb Pierce", album="Webb Pierce")])
        assert discard_weak.path_agreement(task, text, 0.8) == "agrees"

    def test_an_artist_name_inside_the_title_is_not_cut_from_it(self):
        # "air" recurs in "safari"; only the credit's copy may be removed.
        text = "8412/Air - Moon Safari (1998)"
        task = _task(candidates=[_named(artist="Air", album="Moon Safari")])
        assert discard_weak.path_agreement(task, text, 0.8) == "agrees"

    def test_self_titled_agrees_when_artist_and_title_parts_both_match(self):
        task = _task(candidates=[_named(artist="Weezer", album="Weezer")])
        for folder in ("Weezer/Weezer (1994)", "8412/Weezer - Weezer (1994)",
                       "Weezer/Weezer", "Weezer - Weezer"):
            assert discard_weak.path_agreement(task, folder, 0.8) == "agrees", folder

    def test_self_titled_disagrees_when_the_title_part_is_another_album(self):
        task = _task(candidates=[_named(artist="Weezer", album="Weezer")])
        for folder in ("Weezer/Pinkerton (1996)", "8412/Weezer - Pinkerton (1996)"):
            assert discard_weak.path_agreement(
                task, folder, 0.8) == "disagrees", folder

    def test_an_artist_named_only_inside_the_title_is_not_cut_from_it(self):
        """Uploaded folders need not credit the artist separately; cutting the
        name out of the title made the right album a disagreement."""
        cases = (("Weezer (Blue Album)", "Weezer", "Weezer"),
                 ("Beatles for Sale", "The Beatles", "Beatles for Sale"))
        for folder, artist, album in cases:
            task = _task(candidates=[_named(artist=artist, album=album)])
            assert discard_weak.path_agreement(
                task, folder, 0.8) == "agrees", folder

    def test_a_dash_inside_a_name_divides_nothing(self):
        task = _task(candidates=[_named(artist="Jay-Z", album="The Blueprint")])
        assert discard_weak.path_agreement(
            task, "Jay-Z - The Blueprint (2001)", 0.8) == "agrees"

    def test_path_parts(self):
        assert discard_weak.path_parts("Weezer/Weezer - Weezer (1994)") == [
            "weezer", "weezer", "weezer1994"]
        assert discard_weak.path_parts("a\\b – c") == ["a", "b", "c"]
        assert discard_weak.path_parts(None) == []

    def test_a_folder_naming_only_the_artist_cannot_judge_a_self_titled_album(self):
        # Nothing is left to score the title against: no opinion, not a no.
        text = "Webb Pierce"
        task = _task(candidates=[_named(artist="Webb Pierce", album="Webb Pierce")])
        assert discard_weak.path_agreement(task, text, 0.8) == "unknown"

    def test_only_incomplete_matches_is_agrees_incomplete(self):
        """Relay 2026-09-29, Entrance - Wandering Stranger: 7 of 9 files
        unreadable; the only candidate naming the album was missing 7 tracks,
        and the best one was a Lionel Richie single at 0.587."""
        text = "17777371/Entrance - Wandering Stranger (2004)"
        task = _task(candidates=[
            _named(artist="Lionel Richie", distance=0.5873,
                   album="All Night Long (All Night) / Wandering Stranger"),
            _named(artist="Entrance", album="Wandering Stranger",
                   distance=0.993, missing=7)])
        assert discard_weak.path_agreement(task, text, 0.8) == "agrees_incomplete"
        verdict = discard_weak.path_verdict(task, dict(_POLICY, max_distance=0.71),
                                            "agrees_incomplete")
        assert verdict == "incomplete_match"

    def test_one_complete_match_is_enough_to_agree(self):
        assert self._agreement(_named(missing=2), _named()) == "agrees"

    def test_unmatched_files_are_not_missing_tracks(self):
        # Billy's Band: the right release with one file it could not place.
        match = _named()
        match.extra_items = [object()]
        assert self._agreement(match) == "agrees"

    def test_an_unreadable_candidate_may_be_the_complete_one(self):
        assert self._agreement(_named(missing=2), _named(album="")) == "agrees"

    def test_a_definite_mismatch_outweighs_an_unreadable_other_field(self):
        assert self._agreement(_named(artist="Aphex Twin", album="")) == "disagrees"

    def test_no_path_text_is_unknown(self):
        assert discard_weak.path_agreement(
            _task(candidates=[_named()]), "", 0.8) == "unknown"
        assert discard_weak.path_agreement(
            _task(candidates=[_named()]), None, 0.8) == "unknown"


class TestPathVerdict:
    """What the path check changes about the existing policy's answer, and
    nothing else: PATH_MISMATCH adds a discard, SPARE removes one, None leaves
    the existing decision exactly as it was."""

    def _verdict(self, agreement, *candidates, policy=_POLICY):
        return discard_weak.path_verdict(
            _task(candidates=list(candidates)), policy, agreement)

    def test_a_mismatch_the_policy_would_park_is_discarded(self):
        assert self._verdict("disagrees", _named(distance=0.4)) == "path_mismatch"

    def test_a_mismatch_parked_on_track_count_is_discarded(self):
        policy = dict(_POLICY, track_count="park")
        assert self._verdict("disagrees", _named(distance=0.1, missing=1),
                             policy=policy) == "path_mismatch"

    def test_a_mismatch_the_policy_already_discards_keeps_its_class(self):
        # The existing class names the disposal, so turning the path check on
        # does not relabel what was already being discarded.
        assert self._verdict("disagrees", _named(distance=0.9)) is None

    def test_agreement_spares_a_distance_discard(self):
        assert self._verdict("agrees", _named(distance=0.9)) == "spare"

    def test_agreement_does_not_spare_a_track_count_discard(self):
        """An incomplete download of the RIGHT album is what track_count
        discards on purpose, so it gets downloaded again."""
        assert self._verdict("agrees", _named(distance=0.1, missing=1)) is None

    def test_an_incomplete_match_the_policy_would_park_is_discarded(self):
        assert self._verdict("agrees_incomplete",
                             _named(distance=0.4)) == "incomplete_match"

    def test_an_incomplete_match_parks_under_track_count_park(self):
        policy = dict(_POLICY, track_count="park")
        assert self._verdict("agrees_incomplete", _named(distance=0.4),
                             policy=policy) is None

    def test_an_incomplete_match_is_not_spared_under_track_count_park(self):
        """The best candidate is complete but wrong, the right release is
        missing tracks: parking it would only park the album for nothing."""
        policy = dict(_POLICY, track_count="park")
        assert self._verdict("agrees_incomplete", _named(distance=0.9),
                             policy=policy) is None

    def test_an_incomplete_match_is_never_spared(self):
        # The distance class discards it anyway, under its own class.
        assert self._verdict("agrees_incomplete", _named(distance=0.9)) is None

    def test_unknown_changes_nothing(self):
        assert self._verdict("unknown", _named(distance=0.9)) is None
        assert self._verdict("unknown", _named(distance=0.4)) is None

    def test_agreement_on_an_album_that_parks_anyway_changes_nothing(self):
        assert self._verdict("agrees", _named(distance=0.4)) is None


class TestDecide:
    """(tag, dry) entries for dispose_pending. The path check's own dry run
    must leave the existing classes acting exactly as they do without it."""

    def _decide(self, candidate, verdict, path_dry=False):
        return discard_weak.decide(
            _task(candidates=[candidate]), _POLICY, verdict, path_dry)

    def test_nothing_to_do(self):
        assert self._decide(_named(distance=0.4), None) == []

    def test_the_existing_policy_alone(self):
        assert self._decide(_named(distance=0.9), None) == [("distance", False)]

    def test_a_live_mismatch_is_disposed_of(self):
        assert self._decide(_named(distance=0.4), "path_mismatch") == [
            ("path_mismatch", False)]

    def test_a_dry_mismatch_is_only_previewed(self):
        assert self._decide(_named(distance=0.4), "path_mismatch", True) == [
            ("path_mismatch", True)]

    def test_an_incomplete_match_is_disposed_of_or_previewed(self):
        assert self._decide(_named(distance=0.4), "incomplete_match") == [
            ("incomplete_match", False)]
        assert self._decide(_named(distance=0.4), "incomplete_match", True) == [
            ("incomplete_match", True)]

    def test_a_live_spare_parks_the_album(self):
        assert self._decide(_named(distance=0.9), "spare") == [("spare", False)]

    def test_a_dry_spare_still_lets_the_existing_class_discard(self):
        assert self._decide(_named(distance=0.9), "spare", True) == [
            ("spare", True), ("distance", False)]


class TestIsSkipped:
    """beets resolves duplicates AFTER import_task_choice, so an album it is
    about to skip as a duplicate still carries APPLY here. Considering only
    already-skipped tasks is what excludes duplicates structurally."""

    def test_skip_is_ours(self):
        assert discard_weak.is_skipped(_task(action="SKIP")) is True

    def test_apply_is_not_ours(self):
        assert discard_weak.is_skipped(_task(action="APPLY")) is False

    def test_asis_is_not_ours(self):
        assert discard_weak.is_skipped(_task(action="ASIS")) is False

    def test_missing_choice_flag_is_not_ours(self):
        assert discard_weak.is_skipped(SimpleNamespace()) is False


class TestIsAlbumTask:
    def test_album_task(self):
        assert discard_weak._is_album_task(_task()) is True

    def test_singleton_task(self):
        task = _task()
        task.is_album = False
        assert discard_weak._is_album_task(task) is False

    def test_sentinel_task_carries_no_items(self):
        task = _task(items=0)
        assert discard_weak._is_album_task(task) is False


class TestRails:
    def test_path_inside_a_source_is_eligible(self, tmp_path):
        src = tmp_path / "staging"
        album = src / "8412" / "Artist - Album"
        album.mkdir(parents=True)
        lib = tmp_path / "library"
        lib.mkdir()
        assert discard_weak.path_is_eligible(str(album), str(lib), [str(src)]) is True

    def test_path_inside_the_library_is_refused(self, tmp_path):
        # Rail 1. This is what stops a re-import of an already-tagged library
        # deleting the library.
        lib = tmp_path / "library"
        album = lib / "Artist" / "Album"
        album.mkdir(parents=True)
        assert discard_weak.path_is_eligible(
            str(album), str(lib), [str(lib)]) is False

    def test_path_outside_every_source_is_refused(self, tmp_path):
        src = tmp_path / "staging"
        src.mkdir()
        other = tmp_path / "elsewhere"
        other.mkdir()
        lib = tmp_path / "library"
        lib.mkdir()
        assert discard_weak.path_is_eligible(
            str(other), str(lib), [str(src)]) is False

    def test_empty_sources_makes_nothing_eligible(self, tmp_path):
        album = tmp_path / "album"
        album.mkdir()
        assert discard_weak.path_is_eligible(str(album), "", []) is False

    def test_symlink_out_of_a_source_is_refused(self, tmp_path):
        # The rails claim realpath semantics; prove it. A symlink sitting in an
        # allowed source but pointing into the library must not be eligible.
        lib = tmp_path / "library"
        real = lib / "Artist" / "Album"
        real.mkdir(parents=True)
        src = tmp_path / "staging"
        src.mkdir()
        link = src / "Artist - Album"
        try:
            link.symlink_to(real, target_is_directory=True)
        except (OSError, NotImplementedError):
            import pytest
            pytest.skip("symlinks unavailable (Windows without privilege)")
        assert discard_weak.path_is_eligible(
            str(link), str(lib), [str(src)]) is False

    def test_tilde_library_dir_still_blocks(self, tmp_path, monkeypatch):
        """Rail 1 against a config that writes `directory: ~/Music`.

        beets stores the literal "~/Music", and os.path.realpath does not expand
        it — so a rail that forgot expanduser would compare against
        "<cwd>/~/Music", match nothing, and pass a path that IS in the library.
        """
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))   # Windows
        album = tmp_path / "Music" / "Artist" / "Album"
        album.mkdir(parents=True)
        assert discard_weak.path_is_eligible(
            str(album), "~/Music", [str(tmp_path)]) is False

    def test_tilde_source_still_matches(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        album = tmp_path / "dl" / ".staging" / "8412" / "A"
        album.mkdir(parents=True)
        assert discard_weak.path_is_eligible(
            str(album), str(tmp_path / "library"), ["~/dl"]) is True

    def test_sibling_prefix_is_not_containment(self, tmp_path):
        # "/x/staging-old" must not count as inside "/x/staging". A string
        # prefix check would get this wrong.
        src = tmp_path / "staging"
        src.mkdir()
        sibling = tmp_path / "staging-old"
        sibling.mkdir()
        assert discard_weak.path_is_eligible(str(sibling), "", [str(src)]) is False

    def test_the_source_root_itself_is_refused(self, tmp_path):
        """beets makes a task out of any folder with audio directly in it,
        including the one it was handed. On the music server that is the
        whole inbox: loose tracks at its top level parked on track count and
        took every other parked album in the inbox with them, and the next
        autotag.sh run died on a missing inbox. Measured 2026-09-24."""
        src = tmp_path / "inbox"
        src.mkdir()
        assert discard_weak.path_is_eligible(str(src), "", [str(src)]) is False

    def test_the_source_root_is_refused_in_any_spelling(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        src = tmp_path / "inbox"
        src.mkdir()
        assert discard_weak.path_is_eligible(
            str(src) + os.sep, "", ["~/inbox"]) is False


class TestHoldsOtherAlbums:
    """A folder may be disposed of only when nothing below it could be another
    album: beets makes a separate task of every audio-bearing subfolder, and
    moving the parent would take those along unlogged."""

    def _album(self, tmp_path):
        album = tmp_path / "Artist - Album"
        album.mkdir()
        (album / "01.flac").write_text("audio", encoding="utf-8")
        return album

    def test_a_flat_album(self, tmp_path):
        assert discard_weak.holds_other_albums(str(self._album(tmp_path))) is False

    def test_artwork_and_scans_subfolders_do_not_count(self, tmp_path):
        album = self._album(tmp_path)
        for rel in ("Artwork/front.JPG", "Artwork/back.png", "Scans/booklet.pdf",
                    "Scans/Thumbs.db", "Scans/.DS_Store", "Info/rip.log",
                    "Info/rip.cue", "Info/album.nfo"):
            (album / rel).parent.mkdir(exist_ok=True)
            (album / rel).write_text("x", encoding="utf-8")
        assert discard_weak.holds_other_albums(str(album)) is False

    def test_an_empty_subfolder_does_not_count(self, tmp_path):
        """What an imported album leaves behind: beets moves the files out and
        leaves the folder."""
        album = self._album(tmp_path)
        (album / "Imported Album").mkdir()
        assert discard_weak.holds_other_albums(str(album)) is False

    def test_a_subfolder_with_audio(self, tmp_path):
        album = self._album(tmp_path)
        (album / "Parked Album").mkdir()
        (album / "Parked Album" / "01.mp3").write_text("audio", encoding="utf-8")
        assert discard_weak.holds_other_albums(str(album)) is True

    def test_audio_several_levels_down(self, tmp_path):
        album = self._album(tmp_path)
        deep = album / "a" / "b" / "c"
        deep.mkdir(parents=True)
        (deep / "01.flac").write_text("audio", encoding="utf-8")
        assert discard_weak.holds_other_albums(str(album)) is True

    def test_an_unrecognised_file_counts_as_audio(self, tmp_path):
        """mutagen sniffs content, not extensions, so beets can import a file
        whatever it is called. Only files known NOT to be audio are passed."""
        album = self._album(tmp_path)
        (album / "Other").mkdir()
        (album / "Other" / "01.xyz").write_text("audio?", encoding="utf-8")
        assert discard_weak.holds_other_albums(str(album)) is True

    def test_a_folder_that_cannot_be_read_counts(self, tmp_path):
        assert discard_weak.holds_other_albums(str(tmp_path / "missing")) is True

    def test_loose_files_in_the_folder_itself_do_not_count(self, tmp_path):
        """Those ARE the task being disposed of."""
        album = self._album(tmp_path)
        (album / "02.xyz").write_text("x", encoding="utf-8")
        assert discard_weak.holds_other_albums(str(album)) is False


class TestSentinel:
    def test_folder_without_sentinel(self, tmp_path):
        assert discard_weak.has_sentinel(str(tmp_path)) is False

    def test_folder_with_sentinel(self, tmp_path):
        (tmp_path / discard_weak.SENTINEL).write_text("x", encoding="utf-8")
        assert discard_weak.has_sentinel(str(tmp_path)) is True


class TestDispose:
    def test_move_to_dest(self, tmp_path):
        album = tmp_path / "src" / "Artist - Album"
        album.mkdir(parents=True)
        (album / "01.flac").write_text("audio", encoding="utf-8")
        dest = tmp_path / "discarded"
        landed = discard_weak.dispose(str(album), str(dest))
        assert landed == str(dest / "Artist - Album")
        assert (dest / "Artist - Album" / "01.flac").exists()
        assert not album.exists()

    def test_move_creates_dest(self, tmp_path):
        album = tmp_path / "src" / "A"
        album.mkdir(parents=True)
        dest = tmp_path / "not" / "there" / "yet"
        assert discard_weak.dispose(str(album), str(dest)) is not None
        assert (dest / "A").is_dir()

    def test_name_collision_does_not_overwrite(self, tmp_path):
        dest = tmp_path / "discarded"
        (dest / "Artist - Album").mkdir(parents=True)
        (dest / "Artist - Album" / "first.flac").write_text("1", encoding="utf-8")
        album = tmp_path / "src" / "Artist - Album"
        album.mkdir(parents=True)
        (album / "second.flac").write_text("2", encoding="utf-8")
        landed = discard_weak.dispose(str(album), str(dest))
        assert landed != str(dest / "Artist - Album")
        assert (dest / "Artist - Album" / "first.flac").exists()
        assert os.path.exists(os.path.join(landed, "second.flac"))

    def test_empty_dest_deletes(self, tmp_path):
        album = tmp_path / "src" / "Artist - Album"
        album.mkdir(parents=True)
        (album / "01.flac").write_text("audio", encoding="utf-8")
        assert discard_weak.dispose(str(album), "") == ""
        assert not album.exists()

    def test_failure_returns_none(self, tmp_path):
        assert discard_weak.dispose(str(tmp_path / "gone"), "") is None

    def test_disposal_is_stamped_with_now(self, tmp_path):
        """The reaper ages a discarded album by the newest mtime in its tree and
        shutil.move preserves the old ones, so without a fresh file the
        retention window measures time-since-download, not time-since-disposal.
        """
        album = tmp_path / "src" / "Artist - Album"
        album.mkdir(parents=True)
        track = album / "01.flac"
        track.write_text("audio", encoding="utf-8")
        long_ago = time.time() - (400 * 86400)
        os.utime(track, (long_ago, long_ago))
        os.utime(album, (long_ago, long_ago))

        landed = discard_weak.dispose(str(album), str(tmp_path / "discarded"))

        marker = os.path.join(landed, discard_weak.DISPOSED_MARKER)
        assert os.path.exists(marker)
        assert os.path.getmtime(marker) > time.time() - 120
        # The evidence the window exists to preserve is untouched.
        assert abs(os.path.getmtime(
            os.path.join(landed, "01.flac")) - long_ago) < 2

    def test_unstampable_disposal_still_succeeds(self, tmp_path, monkeypatch):
        """The move has already happened by the time the stamp is written, so a
        stamp that fails must not read as a failed disposal -- that would
        account a vanished album as parked."""
        album = tmp_path / "src" / "A"
        album.mkdir(parents=True)
        monkeypatch.setattr(discard_weak, "mark_disposed", lambda folder: False)
        landed = discard_weak.dispose(str(album), str(tmp_path / "d"))
        assert landed == str(tmp_path / "d" / "A")
        assert os.path.isdir(landed)

    def test_mark_disposed_swallows_an_unwritable_folder(self, tmp_path):
        assert discard_weak.mark_disposed(str(tmp_path / "nope")) is False

    def test_deletion_needs_no_stamp(self, tmp_path):
        album = tmp_path / "src" / "A"
        album.mkdir(parents=True)
        assert discard_weak.dispose(str(album), "") == ""


class TestAppendLog:
    def test_writes_tag_and_path(self, tmp_path):
        log = tmp_path / "logs" / "discarded.log"
        discard_weak.append_log(str(log), "distance", "/staging/8412/A")
        assert log.read_text(encoding="utf-8") == "distance /staging/8412/A\n"

    def test_appends(self, tmp_path):
        log = tmp_path / "discarded.log"
        discard_weak.append_log(str(log), "distance", "/a")
        discard_weak.append_log(str(log), "track_count", "/b")
        assert log.read_text(encoding="utf-8").splitlines() == [
            "distance /a", "track_count /b",
        ]


class TestDisposePending:
    """The cli_exit half, driven directly. A plugin instance is not constructed
    (that needs a beets config); `_Plug` supplies the three config values
    dispose_pending reads and the logger it writes through."""

    class _Plug:
        """Everything dispose_pending touches on `self`, and nothing else.

        `_cfg` lives here rather than being monkeypatched onto the real class:
        the method is looked up on the stand-in, which is not a subclass of
        DiscardWeakPlugin, so patching the class would never take effect. That
        is also the point of factoring the three config reads into `_cfg` — the
        disposal loop is drivable without a beets config.
        """

        def __init__(self, tmp_path, dest, dry_run=False):
            self._pending = []
            self._log = SimpleNamespace(
                info=lambda *a, **kw: None,
                warning=lambda *a, **kw: None,
                debug=lambda *a, **kw: None,
            )
            self.log_path = str(tmp_path / "discarded.log")
            self.dest = dest
            self.dry_run = dry_run
            self.relabelled = []

        def _cfg(self):
            return (self.log_path, self.dest, self.dry_run)

        def _relabel(self, disposed):
            self.relabelled.append(list(disposed))

    def _run(self, plug):
        # Bind the real, unmodified method to the stand-in.
        discard_weak.DiscardWeakPlugin.dispose_pending.__get__(plug)()

    def test_dry_run_logs_and_disposes_nothing(self, tmp_path):
        album = tmp_path / "src" / "A"
        album.mkdir(parents=True)
        (album / "01.flac").write_text("audio", encoding="utf-8")
        plug = self._Plug(tmp_path, dest="", dry_run=True)
        plug._pending = [("distance", str(album), False)]
        self._run(plug)
        assert album.exists()                       # nothing disposed
        assert (tmp_path / "discarded.log").read_text(
            encoding="utf-8") == "would-distance %s\n" % album

    def test_failed_disposal_writes_no_log_line(self, tmp_path):
        """A log line means the album is GONE. Writing one for a failed move
        would drop a still-staged album out of Soularr's accounting."""
        plug = self._Plug(tmp_path, dest="", dry_run=False)
        plug._pending = [("distance", str(tmp_path / "does-not-exist"), False)]
        self._run(plug)
        assert not (tmp_path / "discarded.log").exists()

    def test_disposal_writes_the_log_line(self, tmp_path):
        album = tmp_path / "src" / "A"
        album.mkdir(parents=True)
        (album / "01.flac").write_text("audio", encoding="utf-8")
        plug = self._Plug(tmp_path, dest="", dry_run=False)
        plug._pending = [("track_count", str(album), False)]
        self._run(plug)
        assert not album.exists()
        assert (tmp_path / "discarded.log").read_text(
            encoding="utf-8") == "track_count %s\n" % album

    def _artist_with_parked_album(self, tmp_path):
        artist = tmp_path / "inbox" / "Artist"
        (artist / "Parked Album").mkdir(parents=True)
        (artist / "01.flac").write_text("audio", encoding="utf-8")
        (artist / "Parked Album" / "01.flac").write_text("audio", encoding="utf-8")
        return artist

    def test_a_folder_holding_another_album_is_not_disposed_of(self, tmp_path):
        artist = self._artist_with_parked_album(tmp_path)
        plug = self._Plug(tmp_path, dest=str(tmp_path / "discarded"))
        plug._pending = [("track_count", str(artist), False)]
        self._run(plug)
        assert (artist / "01.flac").exists()
        assert (artist / "Parked Album" / "01.flac").exists()
        assert not (tmp_path / "discarded").exists()
        assert not (tmp_path / "discarded.log").exists()

    def test_the_dry_run_refuses_it_too(self, tmp_path):
        """The dry run exists to preview what a live run would do."""
        artist = self._artist_with_parked_album(tmp_path)
        plug = self._Plug(tmp_path, dest="", dry_run=True)
        plug._pending = [("track_count", str(artist), False)]
        self._run(plug)
        assert not (tmp_path / "discarded.log").exists()

    def test_the_refusal_does_not_stop_the_others(self, tmp_path):
        artist = self._artist_with_parked_album(tmp_path)
        album = tmp_path / "inbox" / "Other - Album"
        album.mkdir()
        (album / "01.flac").write_text("audio", encoding="utf-8")
        plug = self._Plug(tmp_path, dest="")
        plug._pending = [("track_count", str(artist), False),
                         ("distance", str(album), False)]
        self._run(plug)
        assert artist.exists()
        assert not album.exists()
        assert (tmp_path / "discarded.log").read_text(
            encoding="utf-8") == "distance %s\n" % album

    def test_pending_is_cleared(self, tmp_path):
        plug = self._Plug(tmp_path, dest="", dry_run=True)
        plug._pending = [("distance", str(tmp_path / "x"), False)]
        self._run(plug)
        assert plug._pending == []

    def _album(self, tmp_path, name):
        album = tmp_path / "src" / name
        album.mkdir(parents=True)
        (album / "01.flac").write_text("audio", encoding="utf-8")
        return album

    def test_a_path_dry_run_entry_is_previewed_beside_a_live_one(self, tmp_path):
        """The path check's own dry run: its entry is logged `would-` and left
        alone, in the same run as an existing-class entry that is disposed of."""
        mismatch = self._album(tmp_path, "Mismatch")
        weak = self._album(tmp_path, "Weak")
        plug = self._Plug(tmp_path, dest="")
        plug._pending = [("path_mismatch", str(mismatch), True),
                         ("distance", str(weak), False)]
        self._run(plug)
        assert mismatch.exists()
        assert not weak.exists()
        assert (tmp_path / "discarded.log").read_text(
            encoding="utf-8").splitlines() == [
                "would-path_mismatch %s" % mismatch, "distance %s" % weak]

    def test_a_spare_is_logged_and_never_disposed_of(self, tmp_path):
        album = self._album(tmp_path, "Spared")
        plug = self._Plug(tmp_path, dest="")
        plug._pending = [("spare", str(album), False)]
        self._run(plug)
        assert album.exists()
        assert (tmp_path / "discarded.log").read_text(
            encoding="utf-8") == "spare %s\n" % album

    def test_a_spare_under_either_dry_run_is_would_spare(self, tmp_path):
        album = self._album(tmp_path, "Spared")
        for master, own in ((True, False), (False, True)):
            log = tmp_path / "discarded.log"
            if log.exists():
                log.unlink()
            plug = self._Plug(tmp_path, dest="", dry_run=master)
            plug._pending = [("spare", str(album), own)]
            self._run(plug)
            assert log.read_text(encoding="utf-8") == "would-spare %s\n" % album

    def test_the_master_dry_run_covers_live_path_entries(self, tmp_path):
        album = self._album(tmp_path, "Mismatch")
        plug = self._Plug(tmp_path, dest="", dry_run=True)
        plug._pending = [("path_mismatch", str(album), False)]
        self._run(plug)
        assert album.exists()
        assert (tmp_path / "discarded.log").read_text(
            encoding="utf-8") == "would-path_mismatch %s\n" % album

    def test_a_dry_path_entry_still_refuses_a_folder_holding_albums(self, tmp_path):
        """A preview must show what a live run would do, refusals included."""
        artist = self._artist_with_parked_album(tmp_path)
        plug = self._Plug(tmp_path, dest="")
        plug._pending = [("path_mismatch", str(artist), True)]
        self._run(plug)
        assert not (tmp_path / "discarded.log").exists()

    def test_only_real_disposals_are_handed_to_the_relabel(self, tmp_path):
        """A dry run, a spare and a refusal all leave the album in the inbox,
        where beets' own `skip` line about it is still true."""
        gone = self._album(tmp_path, "Gone")
        dry = self._album(tmp_path, "Dry")
        spared = self._album(tmp_path, "Spared")
        artist = self._artist_with_parked_album(tmp_path)
        plug = self._Plug(tmp_path, dest="")
        plug._pending = [("distance", str(gone), False),
                         ("path_mismatch", str(dry), True),
                         ("spare", str(spared), False),
                         ("track_count", str(artist), False)]
        self._run(plug)
        assert plug.relabelled == [[("distance", str(gone))]]


class TestRelabelImportLog:
    """beets writes `skip <path>` into its `-l` log BEFORE the plugin sees the
    album (choose_match logs, then import_task_choice fires), so an album the
    plugin disposes of is still listed there as a skip. A script that works
    through that log then chases a folder that is gone."""

    def _log(self, tmp_path, text):
        log = tmp_path / "skipped.log"
        log.write_bytes(text.encode("utf-8"))
        return str(log)

    def test_the_skip_line_of_a_disposed_album_is_relabelled(self, tmp_path):
        log = self._log(tmp_path, "skip /in/A\nskip /in/B\n")
        n = discard_weak.relabel_import_log(log, 0, [("distance", "/in/A")])
        assert n == 1
        assert (tmp_path / "skipped.log").read_text(encoding="utf-8") == \
            "discarded-distance /in/A\nskip /in/B\n"

    def test_the_new_label_does_not_contain_skip(self, tmp_path):
        """A script that greps for `skip` anywhere in the line must not match."""
        log = self._log(tmp_path, "skip /in/A\n")
        discard_weak.relabel_import_log(log, 0, [("track_count", "/in/A")])
        assert "skip" not in (tmp_path / "skipped.log").read_text(encoding="utf-8")

    def test_lines_before_this_runs_offset_are_left_alone(self, tmp_path):
        """An append-only log can hold the same path from an earlier run."""
        earlier = "skip /in/A\n"
        log = self._log(tmp_path, earlier + "skip /in/A\n")
        discard_weak.relabel_import_log(
            log, len(earlier.encode("utf-8")), [("distance", "/in/A")])
        assert (tmp_path / "skipped.log").read_text(encoding="utf-8") == \
            "skip /in/A\ndiscarded-distance /in/A\n"

    def test_other_tags_for_the_same_path_are_left_alone(self, tmp_path):
        log = self._log(tmp_path, "duplicate-skip /in/A\nasis /in/A\n")
        assert discard_weak.relabel_import_log(
            log, 0, [("distance", "/in/A")]) == 0
        assert (tmp_path / "skipped.log").read_text(encoding="utf-8") == \
            "duplicate-skip /in/A\nasis /in/A\n"

    def test_a_path_that_only_starts_the_same_is_left_alone(self, tmp_path):
        log = self._log(tmp_path, "skip /in/A B\n")
        assert discard_weak.relabel_import_log(
            log, 0, [("distance", "/in/A")]) == 0

    def test_non_utf8_bytes_survive(self, tmp_path):
        log = tmp_path / "skipped.log"
        log.write_bytes(b"skip /in/\xff\nskip /in/A\n")
        discard_weak.relabel_import_log(str(log), 0, [("distance", "/in/A")])
        assert log.read_bytes() == b"skip /in/\xff\ndiscarded-distance /in/A\n"

    def test_crlf_lines_are_matched_and_kept(self, tmp_path):
        log = tmp_path / "skipped.log"
        log.write_bytes(b"skip /in/A\r\n")
        discard_weak.relabel_import_log(str(log), 0, [("distance", "/in/A")])
        assert log.read_bytes() == b"discarded-distance /in/A\r\n"

    def test_unknown_offset_changes_nothing(self, tmp_path):
        log = self._log(tmp_path, "skip /in/A\n")
        assert discard_weak.relabel_import_log(
            log, None, [("distance", "/in/A")]) == 0
        assert (tmp_path / "skipped.log").read_text(encoding="utf-8") == "skip /in/A\n"

    def test_the_file_is_rewritten_in_place(self, tmp_path):
        """Same inode: beets' FileHandler still holds it open in append mode, and
        autotag.sh creates it with the music user's ownership."""
        log = self._log(tmp_path, "skip /in/A\n")
        before = os.stat(log).st_ino
        discard_weak.relabel_import_log(log, 0, [("distance", "/in/A")])
        assert os.stat(log).st_ino == before

    def test_a_missing_log_changes_nothing(self, tmp_path):
        assert discard_weak.relabel_import_log(
            str(tmp_path / "nope.log"), 0, [("distance", "/in/A")]) == 0
