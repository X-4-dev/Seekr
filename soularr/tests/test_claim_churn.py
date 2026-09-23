"""
A stack must not keep claiming albums it has already refused this cycle.

MEASURED on the test stack 2026-09-23: with all five wanted albums refused
this cycle (no_match / failed grab), claim_on_demand claimed the same five every
poll. _merge_claimed skipped them (accounted) and _release_orphaned_claims kept
them (accounted counts as covered), so the leases sat idle until the heartbeat
dropped them ~3 minutes later -- and the next poll claimed them straight back.
Meanwhile they were hidden from every other stack, and they sat at the front of
Seekr's queue ahead of work this stack could have done.

Fix: tell Seekr to exclude them (POST /wanted/claim "exclude"), and -- for a
Seekr too old to honour that -- release any that come back anyway at once and
back off, as an empty claim does.
"""
import pytest
import requests

from soularr import claims, registration


@pytest.fixture(autouse=True)
def _clean(monkeypatch, s):
    claims.reset()
    monkeypatch.setattr(registration, "has_joined", lambda: True)
    s.reset_claim_backoff()
    yield
    claims.reset()
    s.reset_claim_backoff()


def _album(i):
    return {"id": i, "title": f"T{i}", "artistName": "A",
            "media": [{"mediumNumber": 1, "tracks": []}]}


class TestClaimOnDemandExcludesRefusedAlbums:
    def _setup(self, s, monkeypatch, respond):
        calls = []

        def claim_records(limit, exclude=None):
            calls.append((limit, set(exclude or ())))
            return respond(exclude or ())

        monkeypatch.setattr(s, "claim_records", claim_records)
        monkeypatch.setattr(s, "filter_list", lambda a: list(a))
        monkeypatch.setattr(s, "_claim_limit", lambda: 10)
        released = []
        monkeypatch.setattr(claims, "release_if_held", lambda ids: released.extend(ids))
        return calls, released

    def test_refused_albums_are_sent_as_exclude(self, s, monkeypatch):
        calls, _ = self._setup(s, monkeypatch, lambda ex: [_album(9)])
        backlog = s.Backlog([])
        s.claim_on_demand(backlog, {}, {1, 2}, [_album(3)])
        assert calls == [(10, {1, 2, 3})]
        assert backlog.snapshot_ids() == {9}

    def test_nothing_refused_sends_no_exclude(self, s, monkeypatch):
        seen = []
        monkeypatch.setattr(s, "claim_records", lambda limit: seen.append(limit) or [_album(4)])
        monkeypatch.setattr(s, "filter_list", lambda a: list(a))
        monkeypatch.setattr(s, "_claim_limit", lambda: 10)
        assert s.claim_on_demand(s.Backlog([]), {}, set(), []) == 1
        assert seen == [10]

    def test_an_old_seekr_returning_them_anyway_gets_them_back_at_once(self, s, monkeypatch):
        # Seekr ignores exclude and hands back the refused albums.
        _, released = self._setup(s, monkeypatch, lambda ex: [_album(1), _album(2)])
        backlog = s.Backlog([])
        assert s.claim_on_demand(backlog, {}, {1, 2}, []) == 0
        assert sorted(released) == [1, 2]
        assert backlog.snapshot_ids() == set()

    def test_a_claim_of_only_refused_albums_backs_off(self, s, monkeypatch):
        calls, _ = self._setup(s, monkeypatch, lambda ex: [_album(1)])
        s.claim_on_demand(s.Backlog([]), {}, {1}, [])
        s.claim_on_demand(s.Backlog([]), {}, {1}, [])
        assert len(calls) == 1, "the second ask must wait out the empty-claim backoff"


class TestClaimRecordsSendsExclude:
    def _post(self, s, monkeypatch):
        sent = []

        class _Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"albums": []}

        def post(url, headers=None, json=None, timeout=None):
            sent.append(json)
            return _Resp()

        monkeypatch.setattr(requests, "post", post)
        monkeypatch.setattr(s, "seekr_host_url", "http://seekr")
        return sent

    def test_exclude_is_sent_sorted(self, s, monkeypatch):
        sent = self._post(s, monkeypatch)
        s.claim_records(3, exclude={5, 2})
        assert sent[0]["exclude"] == [2, 5]

    def test_no_exclude_sends_the_old_payload(self, s, monkeypatch):
        sent = self._post(s, monkeypatch)
        s.claim_records(3)
        assert "exclude" not in sent[0]

    def test_exclude_is_capped_at_seekrs_bound(self, s, monkeypatch):
        sent = self._post(s, monkeypatch)
        s.claim_records(3, exclude=set(range(6000)))
        assert len(sent[0]["exclude"]) == 5000
