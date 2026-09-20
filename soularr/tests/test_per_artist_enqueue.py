"""
End-to-end per-artist (hybrid) mode tests that exercise the REAL
search -> match -> enqueue pipeline (find_download / try_enqueue /
check_for_match), mocking only the slskd network boundary.

The other per-artist tests in test_search.py stub find_download, so they verify
routing but not that the broad shared result set actually drives a download.
These tests close that gap.
"""
import configparser


def _make_config(minimum_peer_upload_speed="0"):
    cp = configparser.ConfigParser()
    cp.read_dict({"Search Settings": {
        "minimum_peer_upload_speed": minimum_peer_upload_speed,
        "search_timeout": "5000",
        "maximum_peer_queue": "50",
        "album_prepend_artist": "False",
    }})
    return cp


def _setup(s, mock_slskd, *, search_workers=1, upload_speed=500,
           minimum_peer_upload_speed="0"):
    s.config = _make_config(minimum_peer_upload_speed)
    s.allowed_filetypes = ["flac"]
    s.download_filtering = False
    s.use_extension_whitelist = False
    # 0.8, not the old 0.5. At 0.5 album T2 matched folder "Artist - T1" at ratio
    # 0.52 -- the common "Artist - T" prefix carries most of it -- so the pipeline
    # happily enqueued T2 out of T1's folder and this test still passed, because
    # it only counted enqueues. That is the H4 collision itself, and the
    # cross-album folder guard now refuses it. Requiring a real match makes the
    # fixture test what its name claims: each album finding ITS OWN folder.
    s.minimum_match_ratio = 0.8
    s.ignored_users = []
    s.broken_user = []
    s.user_load = {}
    s.folder_cache = {}
    s.failed_folders = set()
    s.inflight_fetches = {}
    s.slskd_version_supported = True
    s.per_artist_search = True
    s.search_workers = search_workers
    s.delete_searches = True
    s.enable_search_denylist = False
    s.remove_wanted_on_failure = False
    s.search_blacklist = []
    s.title_blacklist = []
    s.artist_search_min_albums = 3
    s.artist_search_response_limit = 250
    s.artist_search_file_limit = 50000
    s.artist_search_timeout = 60000
    s.artist_search_min_response_file_count = 1
    s.broad_search_concurrency = 2

    m = mock_slskd
    m.searches.search_text.return_value = {"id": "sid"}
    m.searches.state.return_value = {"state": "Completed, Succeeded"}
    # Each album's folder holds a track only THAT album has. Previously every
    # folder held an identical "01 trk.flac" and every album wanted a track called
    # "trk", so all three albums matched folder "Artist - T1" equally well -- and
    # the cross-album folder guard (H4) correctly refused to put three different
    # albums into one download folder. The fixture was wrong, not the guard:
    # three albums that cannot be told apart is not what this test is about.
    response = {"username": "alice", "hasFreeUploadSlot": True, "files": [
        {"filename": r"music\Artist - T1\01 Alpha.flac", "size": 1000},
        {"filename": r"music\Artist - T2\01 Bravo.flac", "size": 1000},
        {"filename": r"music\Artist - T3\01 Charlie.flac", "size": 1000},
    ]}
    if upload_speed is not None:
        response["uploadSpeed"] = upload_speed
    m.searches.search_responses.return_value = [response]

    def fake_directory(username, directory):
        # slskd users.directory returns BARE filenames; try_enqueue prepends
        # file_dir (see tests/test_slskd_interactions.py).
        # Mirrors the per-folder track above: folder "Artist - Tn" holds "01 trkn".
        title = {"1": "Alpha", "2": "Bravo", "3": "Charlie"}[directory.rsplit("T", 1)[-1]]
        return [{"name": directory, "files": [
            {"filename": f"01 {title}.flac", "size": 1000, "bitRate": 1000},
        ]}]
    m.users.directory.side_effect = fake_directory

    enq = []

    def spy_enqueue(username, files):
        enq.append([f["filename"] for f in files])
        return True
    m.transfers.enqueue.side_effect = spy_enqueue

    def fake_get_downloads(username):
        last = enq[-1]
        d = last[0].rsplit("\\", 1)[0]
        return {"directories": [{"directory": d, "files": [
            {"filename": x, "id": "i%d" % i, "size": 1000}
            for i, x in enumerate(last)
        ]}]}
    m.transfers.get_downloads.side_effect = fake_get_downloads
    return enq


def _album(aid):
    return {"id": aid, "title": "T%d" % aid, "artistName": "Artist",
            "releaseDate": "2020-01-01",
            "media": [{"mediumNumber": 1, "tracks": [{"title": {1: "Alpha", 2: "Bravo", 3: "Charlie"}[aid]}]}]}


def test_per_artist_broad_match_enqueues_sequential(s, mock_slskd):
    enq = _setup(s, mock_slskd, search_workers=1)
    grab, fs, fg = s.search_and_queue([_album(1), _album(2), _album(3)])
    assert sorted(grab.keys()) == [1, 2, 3]
    assert fs == [] and fg == []
    assert len(enq) == 3


def test_per_artist_broad_match_enqueues_parallel(s, mock_slskd):
    enq = _setup(s, mock_slskd, search_workers=4)
    grab, fs, fg = s.search_and_queue([_album(1), _album(2), _album(3)])
    assert sorted(grab.keys()) == [1, 2, 3]
    assert fs == [] and fg == []
    assert len(enq) == 3


def test_missing_upload_speed_not_pruned_with_threshold(s, mock_slskd):
    # Regression: a response that omits uploadSpeed must not be coerced to 0 and
    # silently dropped when minimum_peer_upload_speed is non-zero — that emptied
    # the whole result set (broad + per-album fallback) in per-artist mode.
    enq = _setup(s, mock_slskd, search_workers=1, upload_speed=None,
                 minimum_peer_upload_speed="100")
    grab, fs, fg = s.search_and_queue([_album(1), _album(2), _album(3)])
    assert sorted(grab.keys()) == [1, 2, 3]
    assert len(enq) == 3
