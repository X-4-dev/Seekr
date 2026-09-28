"""
A stack must not keep claiming albums its own filter_list drops.

MEASURED on the test stacks 2026-09-28 (config drive F-11): with
title_blacklist = remix and 84 "remix" albums at the front of Seekr's
deterministic queue, each stack claimed its whole limit of them, filtered them,
released them, and claimed the same ones again ~5s later. Three wanted Radiohead
albums further down stayed unclaimed for minutes while both stacks sat idle, and
the "Skipping blacklisted" lines (one per album per claim) rotated the log in
about an hour.

Fix: remember what filter_list dropped and send it as `exclude`; back off when a
claim added nothing and taught nothing; forget once per refresh (after the
config reload); announce each skip once per album while it stays filtered.
"""
import logging

import pytest

from soularr import claims, matching, registration


@pytest.fixture(autouse=True)
def _clean(monkeypatch, s):
    claims.reset()
    monkeypatch.setattr(registration, "has_joined", lambda: True)
    monkeypatch.setattr(claims, "release_if_held", lambda ids: None)
    monkeypatch.setattr(s, "title_blacklist", ["remix"])
    s.reset_claim_backoff()
    getattr(matching, "_skip_announced", set()).clear()
    yield
    claims.reset()
    s.reset_claim_backoff()
    getattr(matching, "_skip_announced", set()).clear()


def _album(i, title=None):
    return {"id": i, "title": title or f"T{i}", "artistName": "A",
            "media": [{"mediumNumber": 1, "tracks": []}]}


QUEUE = [_album(i, f"Song {i} (Remix)") for i in range(1, 5)] + [_album(i) for i in (10, 11, 12)]


def _seekr(s, monkeypatch, honour_exclude=True, limit=4):
    """A Seekr that hands out QUEUE in order, never leasing anything for good."""
    calls = []

    def claim_records(n, exclude=None):
        ex = set(exclude or ()) if honour_exclude else set()
        calls.append(set(exclude or ()))
        return [a for a in QUEUE if a["id"] not in ex][:n]

    monkeypatch.setattr(s, "claim_records", claim_records)
    monkeypatch.setattr(s, "_claim_limit", lambda: limit)
    return calls


class TestFilteredAlbumsAreExcluded:
    def test_real_work_is_reached_within_two_claims(self, s, monkeypatch):
        _seekr(s, monkeypatch)
        backlog = s.Backlog([])
        assert s.claim_on_demand(backlog, {}, set(), []) == 0   # the four remixes
        assert s.claim_on_demand(backlog, {}, set(), []) == 3   # the real work
        assert backlog.snapshot_ids() == {10, 11, 12}

    def test_the_filtered_ids_are_sent_as_exclude(self, s, monkeypatch):
        calls = _seekr(s, monkeypatch)
        s.claim_on_demand(s.Backlog([]), {}, set(), [])
        s.claim_on_demand(s.Backlog([]), {}, set(), [])
        assert calls[1] == {1, 2, 3, 4}

    def test_a_claim_that_adds_and_teaches_nothing_backs_off(self, s, monkeypatch):
        # A Seekr ignoring exclude hands the same remixes back every time.
        calls = _seekr(s, monkeypatch, honour_exclude=False)
        s.claim_on_demand(s.Backlog([]), {}, set(), [])   # learns 4 filtered ids
        s.claim_on_demand(s.Backlog([]), {}, set(), [])   # learns nothing -> back off
        s.claim_on_demand(s.Backlog([]), {}, set(), [])
        assert len(calls) == 2, "the third ask must wait out the backoff"

    def test_forgetting_makes_them_claimable_again(self, s, monkeypatch):
        calls = _seekr(s, monkeypatch)
        s.claim_on_demand(s.Backlog([]), {}, set(), [])
        s.forget_filtered()
        s.claim_on_demand(s.Backlog([]), {}, set(), [])
        assert calls[1] == set()


class TestRefresherClaimExcludesFiltered:
    def test_the_refresh_claim_skips_what_the_claim_loop_filtered(self, s, monkeypatch):
        """The refresher's own claim used to omit `exclude`, so it was filled by
        the same blacklisted albums, added nothing, and the forget after it
        threw away what it had learned."""
        calls = _seekr(s, monkeypatch)
        s.claim_on_demand(s.Backlog([]), {}, set(), [])      # learns {1, 2, 3, 4}
        monkeypatch.setattr(s, "get_records", lambda raise_on_error=False: QUEUE)
        added, removed = s._refresh_backlog_once(s.Backlog([]), {}, set(), [])
        assert calls[-1] == {1, 2, 3, 4}
        assert (added, removed) == (3, 0)


class TestRefresherForgetsAfterTheReload:
    def test_order(self, s, monkeypatch):
        order = []
        event = __import__("threading").Event()
        monkeypatch.setattr(s, "_interruptible_sleep", lambda i, e: None)
        monkeypatch.setattr(s, "_refresh_backlog_once", lambda *a: order.append("refresh"))
        monkeypatch.setattr(s, "_maintain_folder_cache", lambda: None)
        monkeypatch.setattr(s, "maybe_reload_config", lambda: order.append("reload"))
        monkeypatch.setattr(s, "forget_filtered", lambda: order.append("forget"))
        monkeypatch.setattr(s, "refresh_ignored_users", lambda: event.set())
        monkeypatch.setattr(s, "stats_prune", lambda: None)
        s._backlog_refresher(s.Backlog([]), {}, set(), [], event, 1)
        assert order == ["refresh", "reload", "forget"]


class TestSkipIsAnnouncedOnce:
    def test_blacklisted(self, s, caplog):
        caplog.set_level(logging.DEBUG, logger="soularr")
        album = _album(1, "Song (Remix)")
        s.filter_list([album])
        s.filter_list([album])
        info = [r for r in caplog.records
                if r.levelno == logging.INFO and "Skipping blacklisted" in r.getMessage()]
        debug = [r for r in caplog.records
                 if r.levelno == logging.DEBUG and "Skipping blacklisted" in r.getMessage()]
        assert (len(info), len(debug)) == (1, 1)

    def test_denylisted(self, s, monkeypatch, caplog):
        caplog.set_level(logging.INFO, logger="soularr")
        monkeypatch.setattr(s, "enable_search_denylist", True)
        monkeypatch.setattr(s, "load_search_denylist", lambda *a: {})
        monkeypatch.setattr(s, "is_search_denylisted", lambda *a: True)
        s.filter_list([_album(10)])
        s.filter_list([_album(10)])
        info = [r for r in caplog.records
                if r.levelno == logging.INFO and "Skipping denylisted" in r.getMessage()]
        assert len(info) == 1

    def test_filtered_again_after_passing_is_announced_again(self, s, monkeypatch, caplog):
        """Once per CONTINUOUS filtering, not once per process: an album that was
        fine and is now skipped again must say so at INFO."""
        caplog.set_level(logging.INFO, logger="soularr")
        verdict = {"deny": True}
        monkeypatch.setattr(s, "enable_search_denylist", True)
        monkeypatch.setattr(s, "load_search_denylist", lambda *a: {})
        monkeypatch.setattr(s, "is_search_denylisted", lambda *a: verdict["deny"])
        s.filter_list([_album(10)])
        verdict["deny"] = False
        s.filter_list([_album(10)])
        verdict["deny"] = True
        s.filter_list([_album(10)])
        info = [r for r in caplog.records
                if r.levelno == logging.INFO and "Skipping denylisted" in r.getMessage()]
        assert len(info) == 2
