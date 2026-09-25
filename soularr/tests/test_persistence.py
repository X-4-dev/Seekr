"""Tests for the on-disk persistence helpers: denylist, rejected users, folder cache, grab list."""
import json
import time
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest


def _ts(hours_ago=0):
    """An ISO rejection timestamp `hours_ago` hours in the past."""
    return (datetime.now() - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%S")


# --------------------------------------------------------------------------- #
# search denylist (load/save/is/update)
# --------------------------------------------------------------------------- #
class TestSearchDenylist:
    def test_load_missing_returns_empty(self, s, tmp_path):
        assert s.load_search_denylist(str(tmp_path / "nope.json")) == {}

    def test_save_then_load_roundtrip(self, s, tmp_path):
        path = str(tmp_path / "dl.json")
        data = {"1": {"failures": 2, "last_attempt": "t", "album_id": 1}}
        s.save_search_denylist(path, data)
        assert s.load_search_denylist(path) == data

    def test_load_corrupt_returns_empty(self, s, tmp_path):
        path = tmp_path / "dl.json"
        path.write_text("{not valid json")
        assert s.load_search_denylist(str(path)) == {}

    def test_is_denylisted_true_at_threshold(self, s):
        denylist = {"5": {"failures": 3, "album_id": 5}}
        assert s.is_search_denylisted(denylist, 5, 3) is True

    def test_is_denylisted_false_below_threshold(self, s):
        denylist = {"5": {"failures": 2, "album_id": 5}}
        assert s.is_search_denylisted(denylist, 5, 3) is False

    def test_is_denylisted_absent(self, s):
        assert s.is_search_denylisted({}, 5, 3) is False

    def test_update_adds_new_failure(self, s):
        denylist = {}
        s.update_search_denylist(denylist, 7, success=False)
        assert denylist["7"]["failures"] == 1
        assert denylist["7"]["album_id"] == 7

    def test_update_increments_existing(self, s):
        denylist = {"7": {"failures": 1, "last_attempt": "old", "album_id": 7}}
        s.update_search_denylist(denylist, 7, success=False)
        assert denylist["7"]["failures"] == 2

    def test_update_success_removes_entry(self, s):
        denylist = {"7": {"failures": 2, "last_attempt": "old", "album_id": 7}}
        s.update_search_denylist(denylist, 7, success=True)
        assert "7" not in denylist

    def test_update_success_noop_when_absent(self, s):
        denylist = {}
        s.update_search_denylist(denylist, 7, success=True)
        assert denylist == {}

    # --- time-based decay -------------------------------------------------- #
    def test_prune_disabled_keeps_everything(self, s):
        denylist = {"1": {"failures": 3, "last_attempt": _ts(hours_ago=10_000), "album_id": 1}}
        assert s.prune_expired_denylist(denylist, 0) == denylist
        assert s.prune_expired_denylist(denylist, -5) == denylist

    def test_prune_drops_entries_past_window(self, s):
        denylist = {
            "1": {"failures": 3, "last_attempt": _ts(hours_ago=200), "album_id": 1},  # stale
            "2": {"failures": 3, "last_attempt": _ts(hours_ago=10), "album_id": 2},   # fresh
        }
        kept = s.prune_expired_denylist(denylist, 100)
        assert "1" not in kept
        assert "2" in kept

    def test_prune_keeps_entry_with_bad_or_missing_timestamp(self, s):
        denylist = {
            "1": {"failures": 3, "album_id": 1},                              # no last_attempt
            "2": {"failures": 3, "last_attempt": "garbage", "album_id": 2},   # unparseable
        }
        assert s.prune_expired_denylist(denylist, 100) == denylist

    def test_load_applies_decay_and_resave_persists_it(self, s, tmp_path):
        path = str(tmp_path / "dl.json")
        s.save_search_denylist(path, {
            "1": {"failures": 3, "last_attempt": _ts(hours_ago=800), "album_id": 1},
            "2": {"failures": 3, "last_attempt": _ts(hours_ago=1), "album_id": 2},
        })
        loaded = s.load_search_denylist(path, decay_hours=720)
        assert set(loaded) == {"2"}
        # The aged-out entry stays gone once the decayed view is written back.
        s.save_search_denylist(path, loaded)
        assert set(s.load_search_denylist(path, decay_hours=0)) == {"2"}

    def test_load_default_decay_is_disabled(self, s, tmp_path):
        path = str(tmp_path / "dl.json")
        s.save_search_denylist(path, {
            "1": {"failures": 3, "last_attempt": _ts(hours_ago=10_000), "album_id": 1},
        })
        # No decay_hours arg => decay off => ancient entry retained.
        assert set(s.load_search_denylist(path)) == {"1"}


# --------------------------------------------------------------------------- #
# download blocklist (album+peer temporary blocks)
# --------------------------------------------------------------------------- #
class TestDownloadBlocklist:
    def test_block_adds_entry(self, s):
        bl = {}
        s.block_album_user(bl, 42, "peer1")
        assert s.is_album_user_blocked(bl, 42, "peer1") is True
        assert bl["42|peer1"]["album_id"] == 42
        assert bl["42|peer1"]["username"] == "peer1"
        assert "blocked_at" in bl["42|peer1"]

    def test_block_is_scoped_to_album_and_user(self, s):
        bl = {}
        s.block_album_user(bl, 42, "peer1")
        assert s.is_album_user_blocked(bl, 42, "peer2") is False  # other peer
        assert s.is_album_user_blocked(bl, 99, "peer1") is False  # other album

    def test_block_refreshes_timestamp(self, s):
        bl = {"42|peer1": {"album_id": 42, "username": "peer1", "blocked_at": _ts(hours_ago=100)}}
        old = bl["42|peer1"]["blocked_at"]
        s.block_album_user(bl, 42, "peer1")
        assert bl["42|peer1"]["blocked_at"] != old
        assert len(bl) == 1  # refreshed, not duplicated

    def test_roundtrip_save_load(self, s, tmp_path):
        path = str(tmp_path / "bl.json")
        bl = {"42|peer1": {"album_id": 42, "username": "peer1", "blocked_at": _ts(hours_ago=1)}}
        s.save_download_blocklist(path, bl)
        assert s.load_download_blocklist(path) == bl

    def test_load_missing_returns_empty(self, s, tmp_path):
        assert s.load_download_blocklist(str(tmp_path / "nope.json")) == {}

    def test_load_corrupt_returns_empty(self, s, tmp_path):
        path = tmp_path / "bl.json"
        path.write_text("{not json")
        assert s.load_download_blocklist(str(path)) == {}

    def test_prune_disabled_keeps_everything(self, s):
        bl = {"1|u": {"album_id": 1, "username": "u", "blocked_at": _ts(hours_ago=10_000)}}
        assert s.prune_expired_download_blocks(bl, 0) == bl

    def test_prune_drops_entries_past_window(self, s):
        bl = {
            "1|u": {"album_id": 1, "username": "u", "blocked_at": _ts(hours_ago=800)},  # stale
            "2|u": {"album_id": 2, "username": "u", "blocked_at": _ts(hours_ago=1)},    # fresh
        }
        kept = s.prune_expired_download_blocks(bl, 720)
        assert set(kept) == {"2|u"}

    def test_prune_keeps_bad_timestamp(self, s):
        bl = {"1|u": {"album_id": 1, "username": "u", "blocked_at": "garbage"}}
        assert s.prune_expired_download_blocks(bl, 720) == bl

    def test_load_applies_decay(self, s, tmp_path):
        path = str(tmp_path / "bl.json")
        s.save_download_blocklist(path, {
            "1|u": {"album_id": 1, "username": "u", "blocked_at": _ts(hours_ago=800)},
            "2|u": {"album_id": 2, "username": "u", "blocked_at": _ts(hours_ago=1)},
        })
        assert set(s.load_download_blocklist(path, decay_hours=720)) == {"2|u"}

    def test_save_ioerror_swallowed(self, s, monkeypatch):
        monkeypatch.setattr("builtins.open", MagicMock(side_effect=IOError("no disk")))
        s.save_download_blocklist("/whatever", {})  # must not raise

    def test_count_blocked_peers(self, s):
        bl = {
            "1|a": {"album_id": 1, "username": "a", "blocked_at": "x"},
            "1|b": {"album_id": 1, "username": "b", "blocked_at": "x"},
            "2|a": {"album_id": 2, "username": "a", "blocked_at": "x"},
        }
        assert s.count_blocked_peers(bl, 1) == 2
        assert s.count_blocked_peers(bl, 2) == 1
        assert s.count_blocked_peers(bl, 3) == 0

    def test_count_blocked_peers_survives_save_load(self, s, tmp_path):
        # album_id stays an int across the JSON round-trip, so the count still matches.
        path = str(tmp_path / "bl.json")
        bl = {}
        s.block_album_user(bl, 1, "a")
        s.block_album_user(bl, 1, "b")
        s.save_download_blocklist(path, bl)
        loaded = s.load_download_blocklist(path)
        assert s.count_blocked_peers(loaded, 1) == 2

    # --- per-peer failure threshold -------------------------------------- #
    def test_failures_increment_on_repeat(self, s):
        bl = {}
        s.block_album_user(bl, 1, "u")
        assert bl["1|u"]["failures"] == 1
        s.block_album_user(bl, 1, "u")
        s.block_album_user(bl, 1, "u")
        assert bl["1|u"]["failures"] == 3
        assert len(bl) == 1  # same entry, not duplicated

    def test_not_blocked_below_threshold(self, s):
        bl = {}
        s.block_album_user(bl, 1, "u", threshold=3)
        # 1 of 3 failures -> still eligible for retry
        assert s.is_album_user_blocked(bl, 1, "u", threshold=3) is False
        s.block_album_user(bl, 1, "u", threshold=3)
        assert s.is_album_user_blocked(bl, 1, "u", threshold=3) is False  # 2 of 3
        s.block_album_user(bl, 1, "u", threshold=3)
        assert s.is_album_user_blocked(bl, 1, "u", threshold=3) is True   # 3 of 3

    def test_count_blocked_peers_respects_threshold(self, s):
        bl = {}
        # peer a reaches 2 failures, peer b only 1
        s.block_album_user(bl, 1, "a")
        s.block_album_user(bl, 1, "a")
        s.block_album_user(bl, 1, "b")
        assert s.count_blocked_peers(bl, 1, threshold=2) == 1  # only "a" is blocked
        assert s.count_blocked_peers(bl, 1, threshold=1) == 2  # both have failed

    def test_legacy_entry_without_failures_count(self, s):
        # Entries written before per-peer counting have no "failures" key: treated as
        # a single failure, so they relax under threshold > 1 (fresh chance on upgrade)
        # but still block under threshold 1.
        bl = {"1|u": {"album_id": 1, "username": "u", "blocked_at": "x"}}
        assert s.is_album_user_blocked(bl, 1, "u", threshold=3) is False
        assert s.is_album_user_blocked(bl, 1, "u", threshold=1) is True
        assert s.count_blocked_peers(bl, 1, threshold=3) == 0
        assert s.count_blocked_peers(bl, 1, threshold=1) == 1


# --------------------------------------------------------------------------- #
# atomic writes: an interrupted save must not corrupt the existing file
# --------------------------------------------------------------------------- #
class TestAtomicWrite:
    def test_interrupted_save_preserves_existing_file(self, s, tmp_path, monkeypatch):
        path = str(tmp_path / "grab.json")
        # An existing, complete file from a previous run.
        s.save_grab_list(path, {1: {"title": "Old"}})
        assert s.load_grab_list(path) == {1: {"title": "Old"}}
        # Simulate the process dying mid-write: json.dump raises after the temp
        # file is opened but before os.replace runs.
        monkeypatch.setattr(json, "dump", MagicMock(side_effect=IOError("crash")))
        s.save_grab_list(path, {2: {"title": "New"}})  # swallowed, not raised
        # The original file must be intact (never truncated), and no leftover
        # temp file should remain in the directory.
        assert s.load_grab_list(path) == {1: {"title": "Old"}}
        assert list(tmp_path.glob("*.tmp")) == []

    def test_save_replaces_atomically(self, s, tmp_path):
        # No temp file should survive a normal successful save either.
        path = str(tmp_path / "grab.json")
        s.save_grab_list(path, {1: {"title": "A"}})
        s.save_grab_list(path, {2: {"title": "B"}})
        assert s.load_grab_list(path) == {2: {"title": "B"}}
        assert list(tmp_path.glob("*.tmp")) == []


# --------------------------------------------------------------------------- #
# rejected users
# --------------------------------------------------------------------------- #
class TestRejectedUsers:
    def test_load_missing_returns_empty(self, s, tmp_path):
        assert s.load_rejected_users(str(tmp_path / "none.txt")) == {}

    def test_roundtrip(self, s, tmp_path):
        # A bare list is accepted and stamped, so a caller that only knows who to
        # ban stays simple; it reloads as a {username: banned_at} mapping.
        path = str(tmp_path / "ru.txt")
        s.save_rejected_users(path, ["alice", "bob"])
        loaded = s.load_rejected_users(path)
        assert sorted(loaded) == ["alice", "bob"]
        assert all(ts for ts in loaded.values())

    def test_roundtrip_preserves_ban_timestamps(self, s, tmp_path):
        # Compute the timestamp ONCE. Calling _ts() on both sides re-reads the
        # clock, so the two differ whenever the test straddles a second boundary —
        # a flake that fires roughly once every few hundred runs.
        path = str(tmp_path / "ru.txt")
        banned_at = _ts(hours_ago=3)
        s.save_rejected_users(path, {"alice": banned_at})
        assert s.load_rejected_users(path)["alice"] == banned_at

    def test_load_skips_blank_lines(self, s, tmp_path):
        path = tmp_path / "ru.txt"
        path.write_text("alice\n\n  \nbob\n")
        assert sorted(s.load_rejected_users(str(path))) == ["alice", "bob"]

    def test_expired_ban_dropped(self, s, tmp_path):
        # A ban older than the decay window releases the peer.
        path = str(tmp_path / "ru.txt")
        s.save_rejected_users(path, {"alice": _ts(hours_ago=800),
                                     "bob": _ts(hours_ago=10)})
        assert sorted(s.load_rejected_users(path, decay_hours=720)) == ["bob"]

    def test_zero_decay_keeps_bans_forever(self, s, tmp_path):
        path = str(tmp_path / "ru.txt")
        s.save_rejected_users(path, {"alice": _ts(hours_ago=100000)})
        assert sorted(s.load_rejected_users(path, decay_hours=0)) == ["alice"]

    def test_unparseable_timestamp_kept(self, s, tmp_path):
        # Can't prove it's stale, so keep the ban rather than silently release.
        path = tmp_path / "ru.txt"
        path.write_text("alice\tnot-a-timestamp\n")
        assert sorted(s.load_rejected_users(str(path), decay_hours=1)) == ["alice"]

    def test_legacy_bare_username_stamped_and_persisted(self, s, tmp_path):
        # Bans written before they carried a timestamp have no start time. They
        # must be stamped AND the file rewritten — otherwise every load re-stamps
        # "now" and the ban never decays.
        path = tmp_path / "ru.txt"
        path.write_text("alice\n")
        loaded = s.load_rejected_users(str(path), decay_hours=720)
        assert sorted(loaded) == ["alice"]
        assert "\t" in path.read_text(), "legacy entry must be rewritten with a stamp"
        assert s.load_rejected_users(str(path))["alice"] == loaded["alice"]

    def test_legacy_stamp_is_a_real_start_time(self, s, tmp_path):
        # The migrated stamp must be a genuine start time that decay acts on, not
        # a placeholder that keeps the ban alive forever. (Asserted by parsing the
        # stamp rather than by expiring a just-written ban, which would race the
        # one-second resolution of the timestamp format.)
        from datetime import datetime
        path = tmp_path / "ru.txt"
        path.write_text("alice\n")
        stamped = s.load_rejected_users(str(path), decay_hours=720)["alice"]
        age = (datetime.now()
               - datetime.strptime(stamped, s.REJECTED_USER_TS_FORMAT)).total_seconds()
        assert 0 <= age < 60, "legacy ban must be stamped with the current time"
        # And the same entry is dropped by that window once the stamp is old.
        assert s.prune_expired_bans({"alice": _ts(hours_ago=800)}, 720) == {}


# --------------------------------------------------------------------------- #
# prune_old_rejections (decay window)
# --------------------------------------------------------------------------- #
class TestPruneOldRejections:
    def test_keeps_recent_drops_old(self, s):
        stamps = [_ts(hours_ago=1), _ts(hours_ago=200)]
        kept = s.prune_old_rejections(stamps, decay_hours=168)
        assert len(kept) == 1

    def test_decay_disabled_keeps_all(self, s):
        stamps = [_ts(hours_ago=1), _ts(hours_ago=10000)]
        assert len(s.prune_old_rejections(stamps, decay_hours=0)) == 2

    def test_none_decay_keeps_all(self, s):
        stamps = [_ts(hours_ago=10000)]
        assert s.prune_old_rejections(stamps, decay_hours=None) == stamps

    def test_malformed_timestamps_dropped(self, s):
        stamps = [_ts(hours_ago=1), "not-a-timestamp", 12345]
        kept = s.prune_old_rejections(stamps, decay_hours=168)
        assert len(kept) == 1

    def test_empty(self, s):
        assert s.prune_old_rejections([], decay_hours=168) == []


# --------------------------------------------------------------------------- #
# rejections (persisted across runs, with decay)
# --------------------------------------------------------------------------- #
class TestRejections:
    def test_load_missing_returns_empty(self, s, tmp_path):
        assert s.load_rejections(str(tmp_path / "none.json"), 168) == {}

    def test_roundtrip(self, s, tmp_path):
        path = str(tmp_path / "rj.json")
        data = {"alice": [_ts(1), _ts(2)], "bob": [_ts(1)]}
        s.save_rejections(path, data)
        assert s.load_rejections(path, 168) == data

    def test_load_corrupt_returns_empty(self, s, tmp_path):
        path = tmp_path / "rj.json"
        path.write_text("not json")
        assert s.load_rejections(str(path), 168) == {}

    def test_non_dict_payload_returns_empty(self, s, tmp_path):
        path = tmp_path / "rj.json"
        path.write_text(json.dumps([1, 2, 3]))
        assert s.load_rejections(str(path), 168) == {}

    def test_old_entries_pruned_on_load(self, s, tmp_path):
        path = tmp_path / "rj.json"
        path.write_text(json.dumps({
            "fresh": [_ts(hours_ago=1)],
            "stale": [_ts(hours_ago=500), _ts(hours_ago=600)],
        }))
        loaded = s.load_rejections(str(path), 168)
        assert "fresh" in loaded
        # All of stale's timestamps aged out -> user dropped entirely.
        assert "stale" not in loaded

    def test_partial_prune_keeps_recent(self, s, tmp_path):
        path = tmp_path / "rj.json"
        path.write_text(json.dumps({"u": [_ts(hours_ago=1), _ts(hours_ago=500)]}))
        loaded = s.load_rejections(str(path), 168)
        assert len(loaded["u"]) == 1

    def test_decay_disabled_keeps_old(self, s, tmp_path):
        path = tmp_path / "rj.json"
        stamp = _ts(hours_ago=10000)
        path.write_text(json.dumps({"u": [stamp]}))
        loaded = s.load_rejections(str(path), 0)
        assert loaded == {"u": [stamp]}

    def test_malformed_entry_dropped(self, s, tmp_path):
        path = tmp_path / "rj.json"
        path.write_text(json.dumps({"u": "notalist", "v": [_ts(1)]}))
        loaded = s.load_rejections(str(path), 168)
        assert "u" not in loaded
        assert "v" in loaded

    def test_backward_compat_int_count(self, s, tmp_path):
        # Older count-only format: int is treated as that many recent rejections.
        path = tmp_path / "rj.json"
        path.write_text(json.dumps({"u": 2}))
        loaded = s.load_rejections(str(path), 168)
        assert len(loaded["u"]) == 2

    def test_save_ioerror_swallowed(self, s, monkeypatch):
        from unittest.mock import MagicMock
        monkeypatch.setattr("builtins.open", MagicMock(side_effect=IOError("no disk")))
        s.save_rejections("/whatever", {"a": [_ts(1)]})


# --------------------------------------------------------------------------- #
# folder cache (TTL aware)
# --------------------------------------------------------------------------- #
class TestFolderCache:
    def test_load_missing_returns_empty(self, s, tmp_path):
        assert s.load_folder_cache(str(tmp_path / "fc.json")) == {}

    def test_load_corrupt_returns_empty(self, s, tmp_path):
        path = tmp_path / "fc.json"
        path.write_text("garbage")
        assert s.load_folder_cache(str(path)) == {}

    def test_save_injects_cached_at(self, s, tmp_path):
        path = tmp_path / "fc.json"
        cache = {"user": {"dir": {"files": []}}}
        s.save_folder_cache(str(path), cache)
        saved = json.loads(path.read_text())
        assert "cached_at" in saved["user"]["dir"]
        # Stamping must not mutate the caller's (live) cache entry.
        assert "cached_at" not in cache["user"]["dir"]

    def test_save_returns_success(self, s, tmp_path, monkeypatch):
        # The maintenance flush uses the return value to keep the cache marked
        # dirty after a failed write (so it is retried next wake).
        path = tmp_path / "fc.json"
        assert s.save_folder_cache(str(path), {"u": {"d": {"files": []}}}) is True

        def boom(*a, **k):
            raise OSError("disk full")
        monkeypatch.setattr(s.persistence, "_atomic_write", boom)
        assert s.save_folder_cache(str(path), {"u": {"d": {"files": []}}}) is False

    def test_save_is_compact_and_round_trips(self, s, tmp_path):
        # The cache file is machine-read only; indent=2 added ~60% size and ~30%
        # serialization CPU at large caps, so it is written compact.
        path = tmp_path / "fc.json"
        cache = {"user": {"dir": {"files": [{"filename": "a.flac", "size": 1}],
                                  "cached_at": time.time()}}}
        s.save_folder_cache(str(path), cache)
        text = path.read_text()
        assert "\n" not in text.strip()
        loaded = s.load_folder_cache(str(path), ttl_hours=24)
        assert loaded["user"]["dir"]["files"] == [{"filename": "a.flac", "size": 1}]

    # --- prune_folder_cache (Phase 4.5) ---
    def test_prune_drops_expired_keeps_fresh(self, s):
        now = time.time()
        cache = {"u": {
            "old": {"files": [], "cached_at": now - 48 * 3600},
            "new": {"files": [], "cached_at": now},
        }}
        pruned = s.prune_folder_cache(cache, 24)
        assert "new" in pruned["u"]
        assert "old" not in pruned["u"]

    def test_prune_drops_user_with_only_expired(self, s):
        now = time.time()
        cache = {"u": {"old": {"files": [], "cached_at": now - 48 * 3600}}}
        assert s.prune_folder_cache(cache, 24) == {}

    def test_prune_drops_undated_entries(self, s):
        # Bulk maintenance treats an undated entry as stale (matches load-time
        # behaviour); diverges deliberately from the read-time check which keeps it.
        cache = {"u": {"undated": {"files": []}}}
        assert s.prune_folder_cache(cache, 24) == {}

    def test_prune_ttl_zero_keeps_everything(self, s):
        cache = {"u": {"undated": {"files": []},
                       "old": {"files": [], "cached_at": time.time() - 99 * 3600}}}
        assert s.prune_folder_cache(cache, 0) is cache

    def test_load_ttl_zero_keeps_everything(self, s, tmp_path):
        # ttl_hours <= 0 disables expiry at load too (keep forever).
        path = tmp_path / "fc.json"
        old = time.time() - 99 * 3600
        path.write_text(json.dumps({"u": {"d": {"files": [], "cached_at": old}}}))
        loaded = s.load_folder_cache(str(path), ttl_hours=0)
        assert "d" in loaded["u"]

    def test_fresh_entries_survive_load(self, s, tmp_path):
        path = tmp_path / "fc.json"
        cache = {"user": {"dir": {"files": [{"filename": "a.flac"}]}}}
        s.save_folder_cache(str(path), cache)
        loaded = s.load_folder_cache(str(path), ttl_hours=24)
        assert "user" in loaded
        assert loaded["user"]["dir"]["files"] == [{"filename": "a.flac"}]

    def test_resave_preserves_original_cached_at(self, s, tmp_path):
        # Regression: save_folder_cache used to re-stamp every entry with the
        # current time on every save. Since the cache is saved at the end of
        # each run, a regularly-scheduled instance refreshed all timestamps
        # each run and the TTL never expired anything.
        path = tmp_path / "fc.json"
        old = time.time() - (48 * 3600)
        cache = {"user": {"dir": {"files": [], "cached_at": old}}}
        s.save_folder_cache(str(path), cache)
        saved = json.loads(path.read_text())
        assert saved["user"]["dir"]["cached_at"] == old
        # And the stale entry is dropped on the next load.
        assert s.load_folder_cache(str(path), ttl_hours=24) == {}

    def test_expired_entries_dropped(self, s, tmp_path):
        path = tmp_path / "fc.json"
        old = time.time() - (48 * 3600)
        raw = {"user": {"dir": {"files": [], "cached_at": old}}}
        path.write_text(json.dumps(raw))
        loaded = s.load_folder_cache(str(path), ttl_hours=24)
        assert loaded == {}

    def test_partial_expiry_keeps_fresh_folder(self, s, tmp_path):
        path = tmp_path / "fc.json"
        old = time.time() - (48 * 3600)
        fresh = time.time()
        raw = {"user": {
            "olddir": {"files": [], "cached_at": old},
            "newdir": {"files": [], "cached_at": fresh},
        }}
        path.write_text(json.dumps(raw))
        loaded = s.load_folder_cache(str(path), ttl_hours=24)
        assert "newdir" in loaded["user"]
        assert "olddir" not in loaded["user"]

    def test_cap_evicts_oldest_first(self, s):
        now = time.time()
        cache = {
            "u1": {
                "oldest": {"files": [], "cached_at": now - 300},
                "newest": {"files": [], "cached_at": now},
            },
            "u2": {"middle": {"files": [], "cached_at": now - 100}},
        }
        s.cap_folder_cache(cache, 2)
        assert "oldest" not in cache.get("u1", {})
        assert "newest" in cache["u1"]
        assert "middle" in cache["u2"]

    def test_cap_removes_emptied_user(self, s):
        now = time.time()
        cache = {
            "u1": {"old": {"files": [], "cached_at": now - 300}},
            "u2": {"new": {"files": [], "cached_at": now}},
        }
        s.cap_folder_cache(cache, 1)
        assert "u1" not in cache
        assert "new" in cache["u2"]

    def test_cap_zero_is_unlimited(self, s):
        now = time.time()
        cache = {"u": {f"d{i}": {"files": [], "cached_at": now} for i in range(10)}}
        s.cap_folder_cache(cache, 0)
        assert len(cache["u"]) == 10

    def test_save_applies_cap(self, s, tmp_path):
        path = tmp_path / "fc.json"
        now = time.time()
        cache = {"u": {
            "old": {"files": [], "cached_at": now - 300},
            "new": {"files": [], "cached_at": now},
        }}
        s.save_folder_cache(str(path), cache, max_folders=1)
        saved = json.loads(path.read_text())
        assert "old" not in saved.get("u", {})
        assert "new" in saved["u"]

    def test_load_applies_cap(self, s, tmp_path):
        path = tmp_path / "fc.json"
        now = time.time()
        raw = {"u": {
            "old": {"files": [], "cached_at": now - 300},
            "new": {"files": [], "cached_at": now},
        }}
        path.write_text(json.dumps(raw))
        loaded = s.load_folder_cache(str(path), ttl_hours=24, max_folders=1)
        assert "old" not in loaded.get("u", {})
        assert "new" in loaded["u"]

    def test_save_cap_keeps_unstamped_entries_as_newest(self, s, tmp_path):
        # Entries added this run have no cached_at until save stamps them with
        # "now" — capping must evict previously-persisted older entries first.
        path = tmp_path / "fc.json"
        cache = {"u": {
            "persisted": {"files": [], "cached_at": time.time() - 300},
            "fresh": {"files": []},
        }}
        s.save_folder_cache(str(path), cache, max_folders=1)
        saved = json.loads(path.read_text())
        assert "fresh" in saved["u"]
        assert "persisted" not in saved.get("u", {})


# --------------------------------------------------------------------------- #
# grab list
# --------------------------------------------------------------------------- #
class TestGrabList:
    def test_load_missing_returns_empty(self, s, tmp_path):
        assert s.load_grab_list(str(tmp_path / "gl.json")) == {}

    def test_roundtrip_coerces_keys_to_int(self, s, tmp_path):
        path = str(tmp_path / "gl.json")
        grab = {123: {"title": "T", "artist": "A", "files": []}}
        s.save_grab_list(path, grab)
        loaded = s.load_grab_list(path)
        assert list(loaded.keys()) == [123]
        assert isinstance(list(loaded.keys())[0], int)

    # A journal that EXISTS but cannot be read is not "nothing was in flight".
    # reconcile_in_flight short-circuits on an empty list before it ever queries
    # slskd, so returning {} here resumed nothing while slskd was still holding
    # the transfers — orphaning them and re-downloading the same albums on top.
    def test_load_corrupt_raises(self, s, tmp_path):
        path = tmp_path / "gl.json"
        path.write_text("nope")
        with pytest.raises(RuntimeError, match="Could not read the in-flight grab list"):
            s.load_grab_list(str(path))

    def test_load_noninteger_keys_raises(self, s, tmp_path):
        # One unparseable album id used to discard every other in-flight album.
        path = tmp_path / "gl.json"
        path.write_text(json.dumps({"notanint": {}, "7": {"title": "Real"}}))
        with pytest.raises(RuntimeError, match="non-numeric album id"):
            s.load_grab_list(str(path))

    def test_load_wrong_toplevel_type_raises(self, s, tmp_path):
        path = tmp_path / "gl.json"
        path.write_text(json.dumps([1, 2, 3]))
        with pytest.raises(RuntimeError, match="not an object of album ids"):
            s.load_grab_list(str(path))

    def test_load_unreadable_raises(self, s, tmp_path, monkeypatch):
        # An I/O error on /data must not read as an empty journal either.
        path = tmp_path / "gl.json"
        path.write_text(json.dumps({"1": {"title": "T"}}))

        def boom(*a, **k):
            raise OSError("EIO")

        monkeypatch.setattr("builtins.open", boom)
        with pytest.raises(RuntimeError, match="Could not read the in-flight grab list"):
            s.load_grab_list(str(path))

    def test_load_deleted_between_exists_and_open_is_empty(self, s, tmp_path, monkeypatch):
        # A genuine "no journal" that merely raced with a delete stays an empty
        # result — only an actual failure to read one is an error.
        path = tmp_path / "gl.json"
        path.write_text(json.dumps({"1": {"title": "T"}}))

        def gone(*a, **k):
            raise FileNotFoundError(path)

        monkeypatch.setattr("builtins.open", gone)
        assert s.load_grab_list(str(path)) == {}


class TestGrabListSnapshotRace:
    """save_grab_list_locked takes its snapshot under grab_list_lock, but the lock
    only excludes the admit INSERT. The poll loop edits entries in place without
    it (all_succeeded_at, vanished_polls, retry counters...), so a snapshot taken
    on any other thread -- the admit worker, an import thread, force import --
    could meet an entry changing size mid-copy. On 2026-09-24 that raised
    "dictionary changed size during iteration" out of enqueue_plan AFTER the album
    was enqueued, the admit was read as a worker crash, and Young Dolph -
    Bulletproof was un-wanted while it downloaded (downloader3, 11:19:38).

    Reproduced with the real race rather than a patched deepcopy: a switch
    interval of 1us makes the interleaving that took a day in production happen
    within a few hundred saves."""

    def test_a_snapshot_survives_the_poll_editing_an_entry(self, s, monkeypatch):
        import sys
        import threading
        snapshots = []
        monkeypatch.setattr(s, "save_grab_list",
                            lambda path, snapshot: snapshots.append(snapshot))
        grab_list = {
            aid: {"title": f"T{aid}", "artist": "A", "vanished_polls": 0,
                  "files": [{"filename": f"f{i}", "state": "InProgress"}
                            for i in range(12)]}
            for aid in range(20)}
        entry = grab_list[7]
        stop = threading.Event()

        def poll_thread():
            # The settle-wait bookkeeping: all_succeeded_at is set in one poll
            # and popped in a LATER one, so the entry's size really differs across
            # thread switches. (Setting and popping in one iteration never races:
            # CPython only switches at the loop's back-edge, by which point the
            # size is restored -- that version of this test passed on the bug.)
            while not stop.is_set():
                if "all_succeeded_at" in entry:
                    del entry["all_succeeded_at"]
                    entry["files"].pop()
                else:
                    entry["all_succeeded_at"] = 1.0
                    entry["files"].append({"filename": "late", "state": "Queued"})

        old = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)
        poller = threading.Thread(target=poll_thread, daemon=True)
        poller.start()
        try:
            for _ in range(500):
                s.save_grab_list_locked("unused", grab_list)
        finally:
            stop.set()
            poller.join(5)
            sys.setswitchinterval(old)
        assert len(snapshots) == 500
        # Still a real, independent copy: nothing the poll does reaches it.
        entry["title"] = "changed after the snapshot"
        assert all(snap[7]["title"] == "T7" for snap in snapshots)
        assert all(len(snap[7]["files"]) in (12, 13) for snap in snapshots)


class TestGrabListEncoding:
    def test_undecodable_journal_raises_with_the_actionable_message(self, s, tmp_path,
                                                                   monkeypatch):
        # A journal holding a byte that is invalid in the process's locale encoding
        # (UTF-8 in the container) raises UnicodeDecodeError, which is a ValueError
        # and NOT an OSError — catching only (JSONDecodeError, OSError) would let it
        # escape without the "fix it or delete it" guidance. Raised directly rather
        # than written as bytes, because which bytes are undecodable depends on the
        # platform's locale encoding (cp1252 on the Windows dev box decodes anything).
        path = tmp_path / "gl.json"
        path.write_text(json.dumps({"1": {"title": "T"}}))

        def undecodable(*a, **k):
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

        monkeypatch.setattr("builtins.open", undecodable)
        with pytest.raises(RuntimeError, match="Could not read the in-flight grab list"):
            s.load_grab_list(str(path))


# --------------------------------------------------------------------------- #
# "Don't overwrite what you failed to load"
#
# Each of these files accumulates state over weeks (search-failure tallies, peer
# blocks, auto-bans, rejection history). Their loaders return an empty structure
# on failure and their savers later write the current state back over the file —
# so a momentary read error used to become permanent loss: load {} -> run with
# nothing -> save {} over months of tallies.
# --------------------------------------------------------------------------- #
class TestUnreadableFilesAreNotOverwritten:
    def _deny_reads_of(self, monkeypatch, target):
        real_open = open

        def denied(path, *a, **k):
            if str(path) == str(target):
                raise PermissionError(13, "Permission denied", str(target))
            return real_open(path, *a, **k)

        monkeypatch.setattr("builtins.open", denied)

    def test_denylist_save_refused_after_an_unreadable_load(self, s, tmp_path, monkeypatch):
        path = tmp_path / "dl.json"
        real = {"1": {"failures": 3, "last_attempt": _ts(), "album_id": 1}}
        s.save_search_denylist(str(path), real)
        self._deny_reads_of(monkeypatch, path)
        assert s.load_search_denylist(str(path)) == {}      # empty guess
        s.save_search_denylist(str(path), {})               # must be refused
        monkeypatch.undo()
        assert s.load_search_denylist(str(path)) == real    # still on disk

    def test_blocklist_save_refused_after_an_unreadable_load(self, s, tmp_path, monkeypatch):
        path = tmp_path / "bl.json"
        real = {"1|u": {"album_id": 1, "username": "u", "blocked_at": _ts()}}
        s.save_download_blocklist(str(path), real)
        self._deny_reads_of(monkeypatch, path)
        assert s.load_download_blocklist(str(path)) == {}
        s.save_download_blocklist(str(path), {})
        monkeypatch.undo()
        assert s.load_download_blocklist(str(path)) == real

    def test_bans_save_refused_after_an_unreadable_load(self, s, tmp_path, monkeypatch):
        path = tmp_path / "ru.txt"
        banned_at = _ts()
        s.save_rejected_users(str(path), {"alice": banned_at})
        self._deny_reads_of(monkeypatch, path)
        assert s.load_rejected_users(str(path)) == {}
        s.save_rejected_users(str(path), {})
        monkeypatch.undo()
        assert s.load_rejected_users(str(path)) == {"alice": banned_at}

    def test_rejections_save_refused_after_an_unreadable_load(self, s, tmp_path, monkeypatch):
        path = tmp_path / "rj.json"
        real = {"alice": [_ts()]}
        s.save_rejections(str(path), real)
        self._deny_reads_of(monkeypatch, path)
        assert s.load_rejections(str(path), 0) == {}
        s.save_rejections(str(path), {})
        monkeypatch.undo()
        assert s.load_rejections(str(path), 0) == real

    def test_a_corrupt_file_is_still_overwritable(self, s, tmp_path):
        # Unparseable is NOT unreadable: the bytes were read and are unusable, so
        # the tallies really are gone and a fresh save must go through. Refusing
        # here would wedge the file permanently.
        path = tmp_path / "dl.json"
        path.write_text("{not json")
        assert s.load_search_denylist(str(path)) == {}
        fresh = {"9": {"failures": 1, "last_attempt": _ts(), "album_id": 9}}
        s.save_search_denylist(str(path), fresh)
        assert s.load_search_denylist(str(path)) == fresh

    def test_an_absent_file_is_still_writable(self, s, tmp_path):
        path = tmp_path / "dl.json"
        assert s.load_search_denylist(str(path)) == {}
        fresh = {"9": {"failures": 1, "last_attempt": _ts(), "album_id": 9}}
        s.save_search_denylist(str(path), fresh)
        assert s.load_search_denylist(str(path)) == fresh

    def test_a_later_successful_load_lifts_the_refusal(self, s, tmp_path, monkeypatch):
        # The guard must not be permanent: refresh_ignored_users re-loads the bans
        # every cycle, so fixing the permissions self-heals without a restart.
        path = tmp_path / "ru.txt"
        s.save_rejected_users(str(path), {"alice": _ts()})
        self._deny_reads_of(monkeypatch, path)
        s.load_rejected_users(str(path))
        monkeypatch.undo()
        s.load_rejected_users(str(path))                      # succeeds -> lifts
        s.save_rejected_users(str(path), {"bob": _ts()})
        assert list(s.load_rejected_users(str(path))) == ["bob"]


# --------------------------------------------------------------------------- #
# Reading a persisted file: the three failures told apart
# --------------------------------------------------------------------------- #
class TestReadFileClassification:
    def test_absent(self, s, tmp_path):
        assert s.read_json_file(str(tmp_path / "nope.json"))[0] == s.persistence.ABSENT
        assert s.read_text_file(str(tmp_path / "nope.txt"))[0] == s.persistence.ABSENT

    def test_ok(self, s, tmp_path):
        path = tmp_path / "f.json"
        path.write_text(json.dumps({"a": 1}), encoding="utf-8")
        state, value, error = s.read_json_file(str(path))
        assert (state, value, error) == (s.persistence.OK, {"a": 1}, None)

    def test_bad_json_is_corrupt_not_unreadable(self, s, tmp_path):
        path = tmp_path / "f.json"
        path.write_text("{not json", encoding="utf-8")
        assert s.read_json_file(str(path))[0] == s.persistence.CORRUPT

    def test_undecodable_bytes_are_corrupt_not_unreadable(self, s, tmp_path):
        # The trap this helper exists to remove: UnicodeDecodeError is a
        # ValueError and NOT an OSError, so hand-written handlers that catch
        # OSError miss it and ones that catch ValueError may call it unreadable.
        # It means the bytes WERE read and are unusable — corrupt, not unreadable.
        path = tmp_path / "f.txt"
        path.write_bytes(b"\xff\xfe\x00 not utf-8")
        assert s.read_text_file(str(path))[0] == s.persistence.CORRUPT
        assert s.read_json_file(str(path))[0] == s.persistence.CORRUPT

    def test_oserror_is_unreadable(self, s, tmp_path, monkeypatch):
        path = tmp_path / "f.json"
        path.write_text(json.dumps({"a": 1}), encoding="utf-8")

        def denied(*a, **k):
            raise PermissionError(13, "Permission denied", str(path))

        monkeypatch.setattr("builtins.open", denied)
        state, value, error = s.read_json_file(str(path))
        assert state == s.persistence.UNREADABLE
        assert isinstance(error, OSError)

    def test_delete_race_reads_as_absent(self, s, tmp_path, monkeypatch):
        # exists() then open() is a race the callers used to have to remember.
        path = tmp_path / "f.json"
        path.write_text("{}", encoding="utf-8")

        def gone(*a, **k):
            raise FileNotFoundError(str(path))

        monkeypatch.setattr("builtins.open", gone)
        assert s.read_json_file(str(path))[0] == s.persistence.ABSENT


class TestPersistedFilesAreUtf8:
    """The persisted files are written with an explicit encoding rather than
    whatever the locale happens to resolve to. The JSON ones are ASCII on disk
    anyway (json.dump defaults to ensure_ascii=True), but rejected_users.txt and
    failure_list.txt write Soulseek usernames and artist/album names RAW, and
    those are routinely non-ASCII."""

    def test_a_non_ascii_ban_roundtrips_as_utf8(self, s, tmp_path):
        path = tmp_path / "ru.txt"
        user = "Sigur Rós"
        banned_at = _ts()
        s.save_rejected_users(str(path), {user: banned_at})
        raw = path.read_bytes()
        # Byte-level: "o-acute" is \xc3\xb3 in UTF-8 but \xf3 in cp1252/latin-1, so
        # this fails on any platform whose locale encoding is not UTF-8 if the
        # explicit encoding is ever dropped. Newlines are normalised because
        # Windows text mode translates \n to \r\n — a line-ending concern, not
        # an encoding one.
        assert "ó".encode("utf-8") in raw
        assert raw.decode("utf-8").replace("\r\n", "\n") == f"{user}\t{banned_at}\n"
        assert s.load_rejected_users(str(path)) == {user: banned_at}

    def test_a_non_ascii_failure_line_is_written_as_utf8(self, s, tmp_path, monkeypatch):
        path = tmp_path / "failures.txt"
        monkeypatch.setattr(s, "failure_file_path", str(path))
        monkeypatch.setattr(s, "delete_from_wanted", lambda _id, reason=None: True)
        s.reset_failure_list()
        s.purge_failed_from_wanted(
            [{"id": 1, "artistName": "Sigur Rós", "title": "Ágætis byrjun"}]
        )
        raw = path.read_bytes()
        assert "ó".encode("utf-8") in raw and "Á".encode("utf-8") in raw
        assert raw.decode("utf-8").replace("\r\n", "\n") == "Sigur Rós - Ágætis byrjun\n"
