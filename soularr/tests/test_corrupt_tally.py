"""The global corrupt-file tally and its cool-off ban, which mirror the
rejection tally (handle_rejected) key for key. Spec D4 / section 4.8."""
import configparser
import logging
import sys
import threading

from test_persistence import _ts


class TestRecordCorruptPeers:
    def test_below_threshold_records_a_strike_but_no_ban(self, s):
        s.max_user_corruptions = 3
        s.record_corrupt_peers(["peer"], album_label="A - B")
        assert len(s.user_corruptions["peer"]) == 1
        assert "peer" not in s.ignored_users
        assert s.load_corruptions(s.corruptions_path, 168) == s.user_corruptions

    def test_threshold_bans_globally_and_persists(self, s):
        s.max_user_corruptions = 2
        s.record_corrupt_peers(["peer"])
        s.record_corrupt_peers(["peer"])
        assert "peer" in s.ignored_users
        assert "peer" in s.load_corrupt_users(s.corrupt_users_path, 720)

    def test_strikes_outside_the_window_do_not_count(self, s):
        s.max_user_corruptions = 2
        s.corruption_decay_hours = 168
        s.user_corruptions = {"peer": [_ts(hours_ago=200)]}
        s.record_corrupt_peers(["peer"])
        assert len(s.user_corruptions["peer"]) == 1
        assert "peer" not in s.ignored_users

    def test_already_ignored_peer_is_not_appended_twice(self, s):
        s.max_user_corruptions = 1
        s.ignored_users = ["peer"]
        s.record_corrupt_peers(["peer"])
        assert s.ignored_users == ["peer"]

    def test_duplicate_and_empty_usernames_count_once(self, s):
        # Two corrupt files from one peer in one album are one strike.
        s.record_corrupt_peers(["peer", "peer", None, ""])
        assert list(s.user_corruptions) == ["peer"]
        assert len(s.user_corruptions["peer"]) == 1

    def test_empty_is_a_noop(self, s):
        s.record_corrupt_peers([])
        assert s.user_corruptions == {}

    def test_concurrent_strikes_are_not_lost(self, s):
        # Unlike rejections this runs on import threads, several at once.
        s.max_user_corruptions = 10_000
        old = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)
        try:
            threads = [threading.Thread(target=s.record_corrupt_peers, args=(["peer"],))
                       for _ in range(16)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        finally:
            sys.setswitchinterval(old)
        assert len(s.user_corruptions["peer"]) == 16
        assert len(s.load_corruptions(s.corruptions_path, 168)["peer"]) == 16


class TestBanFiles:
    def test_unreadable_corrupt_users_file_is_not_overwritten(self, s, monkeypatch):
        s.save_corrupt_users(s.corrupt_users_path, {"old": _ts(hours_ago=1)})
        real = s.persistence.read_text_file

        def unreadable(path):
            if path == s.corrupt_users_path:
                return s.persistence.UNREADABLE, None, OSError(5, "EIO")
            return real(path)

        monkeypatch.setattr(s.persistence, "read_text_file", unreadable)
        assert s.load_corrupt_users(s.corrupt_users_path, 720) == {}
        s.save_corrupt_users(s.corrupt_users_path, {"new": _ts()})
        monkeypatch.setattr(s.persistence, "read_text_file", real)
        assert "old" in s.load_corrupt_users(s.corrupt_users_path, 720)

    def test_rejection_labels_unchanged(self, s, caplog):
        caplog.set_level(logging.INFO, logger="soularr")
        s.save_rejected_users(s.rejected_users_path, {"gone": _ts(hours_ago=800)})
        s.load_rejected_users(s.rejected_users_path, 720)
        assert any(r.message.startswith("Rejected users:") for r in caplog.records)

    def test_corrupt_ban_expiry_is_labelled(self, s, caplog):
        caplog.set_level(logging.INFO, logger="soularr")
        s.save_corrupt_users(s.corrupt_users_path, {"gone": _ts(hours_ago=800)})
        assert s.load_corrupt_users(s.corrupt_users_path, 720) == {}
        assert any(r.message.startswith("Corrupt users:") for r in caplog.records)


class TestIgnoredUsersMerge:
    def _config(self, ignored=""):
        cfg = configparser.ConfigParser()
        cfg["Search Settings"] = {"ignored_users": ignored}
        return cfg

    def test_refresh_merges_all_three_sources(self, s):
        s.config = self._config(ignored="manual")
        s.save_rejected_users(s.rejected_users_path, {"rejector": _ts(hours_ago=1)})
        s.save_corrupt_users(s.corrupt_users_path, {"corrupter": _ts(hours_ago=1)})
        s.refresh_ignored_users()
        assert set(s.ignored_users) == {"manual", "rejector", "corrupter"}

    def test_each_ban_file_uses_its_own_decay(self, s):
        s.config = self._config()
        s.rejection_ban_decay_hours = 1000
        s.corruption_ban_decay_hours = 100
        s.save_rejected_users(s.rejected_users_path, {"rejector": _ts(hours_ago=500)})
        s.save_corrupt_users(s.corrupt_users_path, {"corrupter": _ts(hours_ago=500)})
        s.refresh_ignored_users()
        assert "rejector" in s.ignored_users
        assert "corrupter" not in s.ignored_users


class TestSettings:
    def _cfg(self, **search):
        from test_startup import TestLoadSettings
        cfg = TestLoadSettings()._full_config()
        for k, v in search.items():
            cfg["Search Settings"][k] = str(v)
        return cfg

    def test_defaults(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        s.load_settings(self._cfg())
        assert (s.max_user_corruptions, s.corruption_decay_hours,
                s.corruption_ban_decay_hours) == (3, 168, 720)

    def test_threshold_floor_is_one(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        s.load_settings(self._cfg(max_user_corruptions=0))
        assert s.max_user_corruptions == 1

    def test_startup_loads_corrupt_bans_into_ignored_users(self, s, monkeypatch):
        monkeypatch.setattr(s, "load_rejected_users", lambda p, decay_hours=0: {})
        s.save_corrupt_users(s.corrupt_users_path, {"corrupter": _ts(hours_ago=1)})
        s.load_settings(self._cfg())
        assert "corrupter" in s.ignored_users

    def test_runtime_state_loads_the_tally(self, s):
        s.save_corruptions(s.corruptions_path, {"peer": [_ts(hours_ago=1)]})
        s.corruption_decay_hours = 168
        s.initialize_runtime_state(configparser.ConfigParser())
        assert "peer" in s.user_corruptions
