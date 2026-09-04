"""
Tests for the album name registry.

The point of the registry is operational: nearly all of this codebase's state is
keyed by album id, so the log lines written from that state used to name nothing
but the id ("Removed album 59247 from Seekr wanted list"). An id cannot be
checked against the Soulseek network by hand, and cannot be grepped for. Every
album-fate log line must now carry BOTH the name and the id, so these tests
assert on the rendered log lines, not just on the helper.
"""
import logging

import pytest


class TestAlbumLabel:
    def test_names_a_wanted_record_from_its_own_fields(self, s):
        album = {"id": 36950, "title": "Nevermind", "artistName": "Nirvana"}
        assert s.album_label(album) == "Nirvana - Nevermind (ID: 36950)"

    def test_names_a_grab_list_entry(self, s):
        # The journal uses "artist", not "artistName"; both shapes reach log sites.
        entry = {"title": "Loveless", "artist": "My Bloody Valentine"}
        assert s.album_label(entry, 59260) == (
            "My Bloody Valentine - Loveless (ID: 59260)")

    def test_a_bare_id_is_resolved_from_the_registry(self, s):
        s.remember_albums([{"id": 62415, "title": "Doolittle", "artistName": "Pixies"}])
        assert s.album_label(62415) == "Pixies - Doolittle (ID: 62415)"

    def test_a_string_id_finds_the_same_entry(self, s):
        # The denylist and blocklist key by str(album_id); they must resolve too.
        s.remember_albums([{"id": 62415, "title": "Doolittle", "artistName": "Pixies"}])
        assert s.album_label("62415") == "Pixies - Doolittle (ID: 62415)"

    def test_unknown_id_falls_back_to_the_bare_id(self, s):
        assert s.album_label(1234) == "ID: 1234"

    def test_a_partial_album_dict_does_not_raise(self, s):
        # A log line must never be the thing that raises inside failure accounting.
        assert s.album_label({"id": 7}) == "ID: 7"

    def test_title_only_is_better_than_nothing(self, s):
        assert s.album_label({"id": 7, "title": "Untitled"}) == "Untitled (ID: 7)"

    def test_remember_grab_list_takes_the_id_from_the_key(self, s):
        s.remember_grab_list({88: {"title": "Kid A", "artist": "Radiohead"}})
        assert s.album_label(88) == "Radiohead - Kid A (ID: 88)"

    def test_registry_is_capped(self, s, monkeypatch):
        monkeypatch.setattr(s.albumnames, "_MAX_REMEMBERED", 100)
        for i in range(1, 501):
            s.remember_album({"id": i, "title": f"T{i}", "artistName": "A"})
        assert len(s.albumnames._names) <= 100
        # The most recent album is always still known -- eviction is oldest-first,
        # and the albums being logged about are the ones most recently seen.
        assert s.album_label(500) == "A - T500 (ID: 500)"


class TestLogLinesCarryBothNameAndId:
    def _seed(self, s):
        s.remember_albums([
            {"id": 59247, "title": "Nevermind", "artistName": "Nirvana"},
        ])

    def test_wanted_removal_names_the_album(self, s, monkeypatch, caplog):
        self._seed(s)
        monkeypatch.setattr(
            s.seekr.requests, "delete",
            lambda *a, **k: type("R", (), {"raise_for_status": lambda self: None})())
        with caplog.at_level(logging.INFO, logger="soularr"):
            assert s.delete_from_wanted(59247, "already in the beets library") is True
        line = "\n".join(r.getMessage() for r in caplog.records)
        assert "Nirvana - Nevermind" in line
        assert "59247" in line
        assert "already in the beets library" in line

    def test_denylist_addition_names_the_album(self, s, caplog):
        self._seed(s)
        with caplog.at_level(logging.INFO, logger="soularr"):
            s.update_search_denylist({}, 59247, False)
        line = "\n".join(r.getMessage() for r in caplog.records)
        assert "Adding album to denylist: Nirvana - Nevermind (ID: 59247)" in line

    def test_search_failure_retry_line_names_the_album(self, s, monkeypatch, caplog):
        s.enable_search_denylist = False
        s.remove_wanted_on_failure = True
        s.max_search_failures = 3
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: True)
        album = {"id": 36950, "title": "Nevermind", "artistName": "Nirvana"}
        with caplog.at_level(logging.INFO, logger="soularr"):
            s.handle_search_failure(album)
        line = "\n".join(r.getMessage() for r in caplog.records)
        assert "Search failed for album Nirvana - Nevermind (ID: 36950) (1/3)" in line

    def test_a_removal_after_a_restart_is_still_named(self, s, tmp_path, monkeypatch,
                                                      caplog):
        """The journal, not Seekr, is what names an in-flight album on a restart.

        Nothing has been fetched from Seekr yet when recovery imports (and their
        wanted-list removals) run, so without load_grab_list seeding the registry
        exactly the albums an operator most wants to follow would log as bare ids.
        """
        path = tmp_path / "grab_list.json"
        path.write_text('{"59260": {"title": "Loveless", "artist": "My Bloody Valentine"}}')
        s.load_grab_list(str(path))
        monkeypatch.setattr(
            s.seekr.requests, "delete",
            lambda *a, **k: type("R", (), {"raise_for_status": lambda self: None})())
        with caplog.at_level(logging.INFO, logger="soularr"):
            assert s.delete_from_wanted(59260, "imported") is True
        assert "My Bloody Valentine - Loveless (ID: 59260)" in "\n".join(
            r.getMessage() for r in caplog.records)


class TestRegistryIsPopulatedAtTheDoors:
    def test_get_records_remembers_every_record(self, s, monkeypatch):
        records = [{"id": 1, "title": "T", "artistName": "A"}]
        monkeypatch.setattr(
            s.seekr.requests, "get",
            lambda *a, **k: type("R", (), {
                "raise_for_status": lambda self: None,
                "json": lambda self: records,
            })())
        assert s.get_records() == records
        assert s.album_label(1) == "A - T (ID: 1)"

    def test_claim_records_remembers_every_grant(self, s, monkeypatch):
        body = {"albums": [{"id": 2, "title": "T2", "artistName": "A2"}]}
        monkeypatch.setattr(
            s.seekr.requests, "post",
            lambda *a, **k: type("R", (), {
                "raise_for_status": lambda self: None,
                "json": lambda self: body,
            })())
        assert s.claim_records(5) == body["albums"]
        assert s.album_label(2) == "A2 - T2 (ID: 2)"
