"""Tests for the Seekr wanted-list HTTP helpers."""
from unittest.mock import MagicMock

import pytest
import requests


class TestDeleteFromWanted:
    def test_success(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001/"
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        delete = MagicMock(return_value=resp)
        monkeypatch.setattr(s.requests, "delete", delete)
        assert s.delete_from_wanted(5) is True
        url = delete.call_args.args[0]
        assert url == "http://seekr:8001/albums/5/wanted"

    def test_request_exception_returns_false(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        monkeypatch.setattr(s.requests, "delete",
                            MagicMock(side_effect=requests.exceptions.ConnectionError("down")))
        assert s.delete_from_wanted(5) is False

    def test_transient_failure_is_retried_then_succeeds(self, s, monkeypatch):
        # A missed DELETE leaves the album wanted (and re-downloadable mid-stream),
        # so transient failures are retried before giving up.
        s.seekr_host_url = "http://seekr:8001"
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        delete = MagicMock(side_effect=[requests.exceptions.Timeout("slow"), resp])
        monkeypatch.setattr(s.requests, "delete", delete)
        assert s.delete_from_wanted(5) is True
        assert delete.call_count == 2

    def test_persistent_failure_gives_up_after_retries(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        delete = MagicMock(side_effect=requests.exceptions.ConnectionError("down"))
        monkeypatch.setattr(s.requests, "delete", delete)
        assert s.delete_from_wanted(5) is False
        assert delete.call_count == 3

    def test_definitive_4xx_is_not_retried(self, s, monkeypatch):
        # A 4xx is a definitive answer (bad key / unknown album) — retrying the
        # same request can't change it.
        s.seekr_host_url = "http://seekr:8001"
        resp = MagicMock()
        resp.status_code = 403
        err = requests.exceptions.HTTPError("403 Forbidden")
        err.response = resp
        resp.raise_for_status.side_effect = err
        delete = MagicMock(return_value=resp)
        monkeypatch.setattr(s.requests, "delete", delete)
        assert s.delete_from_wanted(5) is False
        assert delete.call_count == 1

    def _http_error(self, status):
        resp = MagicMock()
        resp.status_code = status
        err = requests.exceptions.HTTPError(f"{status}")
        err.response = resp
        resp.raise_for_status.side_effect = err
        return resp

    def test_404_counts_as_removed(self, s, monkeypatch):
        # Seekr answers 404 when the album ROW does not exist (main.py's
        # unmark_album_wanted raises "Album not found"), and an album that does
        # not exist cannot be wanted -- the postcondition the caller wants
        # already holds. Reporting failure there is what makes a dedupe merge
        # (which deletes the victim row) look like a permanent error and leaves
        # the caller re-downloading an album nothing will ever accept.
        s.seekr_host_url = "http://seekr:8001"
        delete = MagicMock(return_value=self._http_error(404))
        monkeypatch.setattr(s.requests, "delete", delete)
        assert s.delete_from_wanted(5) is True
        assert delete.call_count == 1

    def test_404_says_so_in_the_log(self, s, monkeypatch, caplog):
        # Treating 404 as success hides one real fault: a misconfigured host or
        # base path 404s EVERY request and would read as universal success. It
        # has to be loud enough that a flood of these is visible.
        s.seekr_host_url = "http://seekr:8001"
        monkeypatch.setattr(s.requests, "delete", MagicMock(return_value=self._http_error(404)))
        with caplog.at_level("WARNING"):
            s.delete_from_wanted(5)
        assert "404" in caplog.text or "not found" in caplog.text.lower()

    def test_other_4xx_is_still_a_failure(self, s, monkeypatch):
        # 403 is the API-key case: the album may well still be wanted.
        s.seekr_host_url = "http://seekr:8001"
        monkeypatch.setattr(s.requests, "delete", MagicMock(return_value=self._http_error(403)))
        assert s.delete_from_wanted(5) is False

    def test_sends_api_key_header_when_set(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        s.seekr_api_key = "secret"
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        delete = MagicMock(return_value=resp)
        monkeypatch.setattr(s.requests, "delete", delete)
        s.delete_from_wanted(5)
        assert delete.call_args.kwargs["headers"] == {"X-API-Key": "secret"}

    def test_omits_api_key_header_when_unset(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        s.seekr_api_key = None
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        delete = MagicMock(return_value=resp)
        monkeypatch.setattr(s.requests, "delete", delete)
        s.delete_from_wanted(5)
        assert delete.call_args.kwargs["headers"] == {}

    def test_403_handled_like_any_request_exception(self, s, monkeypatch):
        # A Seekr that enforces the key 403s a keyless call; it must be swallowed
        # like any other RequestException (return False, never raise).
        s.seekr_host_url = "http://seekr:8001"
        resp = MagicMock()
        resp.raise_for_status.side_effect = requests.exceptions.HTTPError("403 Forbidden")
        monkeypatch.setattr(s.requests, "delete", MagicMock(return_value=resp))
        assert s.delete_from_wanted(5) is False

    def test_http_error_returns_false(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        resp = MagicMock()
        resp.raise_for_status.side_effect = requests.exceptions.HTTPError("404")
        monkeypatch.setattr(s.requests, "delete", MagicMock(return_value=resp))
        assert s.delete_from_wanted(5) is False


class TestGetRecords:
    def _resp(self, payload):
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = payload
        return resp

    def test_returns_records(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        s.max_albums_per_run = 0
        records = [{"id": 1}, {"id": 2}]
        monkeypatch.setattr(s.requests, "get", MagicMock(return_value=self._resp(records)))
        assert s.get_records() == records

    def test_is_never_truncated_by_max_albums_per_run(self, s, monkeypatch):
        """F-14 (config drive 2026-09-28): the refresher evicts every pending
        album missing from this list, so truncating it to the first N evicted
        this stack's own work. The cap applies to claims (cli._claim_limit)."""
        s.seekr_host_url = "http://seekr:8001"
        s.max_albums_per_run = 2
        records = [{"id": i} for i in range(5)]
        monkeypatch.setattr(s.requests, "get", MagicMock(return_value=self._resp(records)))
        result = s.get_records(raise_on_error=True)
        assert len(result) == 5

    def test_request_error_returns_empty(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        monkeypatch.setattr(s.requests, "get",
                            MagicMock(side_effect=requests.exceptions.Timeout("slow")))
        assert s.get_records() == []

    def test_invalid_json_returns_empty(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.side_effect = ValueError("bad json")
        monkeypatch.setattr(s.requests, "get", MagicMock(return_value=resp))
        assert s.get_records() == []

    def test_non_list_payload_returns_empty(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        s.max_albums_per_run = 0
        monkeypatch.setattr(s.requests, "get",
                            MagicMock(return_value=self._resp({"not": "a list"})))
        assert s.get_records() == []

    def test_sends_api_key_header_when_set(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        s.max_albums_per_run = 0
        s.seekr_api_key = "secret"
        get = MagicMock(return_value=self._resp([]))
        monkeypatch.setattr(s.requests, "get", get)
        assert s.get_records() == []
        assert get.call_args.kwargs["headers"] == {"X-API-Key": "secret"}

    def test_omits_api_key_header_when_unset(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        s.max_albums_per_run = 0
        s.seekr_api_key = None
        get = MagicMock(return_value=self._resp([]))
        monkeypatch.setattr(s.requests, "get", get)
        assert s.get_records() == []
        assert get.call_args.kwargs["headers"] == {}

    def test_403_returns_empty_without_key(self, s, monkeypatch):
        # Seekr enforcing SEEKR_API_KEY 403s a keyless pull; get_records must log
        # and return [] like any other RequestException (no raise).
        s.seekr_host_url = "http://seekr:8001"
        resp = MagicMock()
        resp.raise_for_status.side_effect = requests.exceptions.HTTPError("403 Forbidden")
        monkeypatch.setattr(s.requests, "get", MagicMock(return_value=resp))
        assert s.get_records() == []


class TestDeleteFromWantedCallSites:
    """No caller may discard the answer.

    delete_from_wanted never raises: it reports failure by returning False. A
    caller that evaluates it as a bare statement therefore cannot tell a removed
    album from one still sitting in Seekr's wanted list, and the album is
    re-searched, re-downloaded and (with the beets backend) duplicate-skipped on
    every subsequent cycle -- paid for and thrown away, silently.

    Four of the five call sites did exactly that for months. This is the shape
    memory `soularr-defect-pattern` says to hunt: an error path whose value is
    indistinguishable from a legitimate success. Fixing the four instances does
    not stop a fifth being written, so the shape itself is what fails the build.
    """

    def _bare_calls(self, name):
        """Call sites where `name(...)` is evaluated and the result dropped."""
        import ast
        import os

        pkg = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "soularr")
        found = []
        for filename in sorted(os.listdir(pkg)):
            if not filename.endswith(".py"):
                continue
            path = os.path.join(pkg, filename)
            with open(path, encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=path)
            for node in ast.walk(tree):
                # ast.Expr is a statement whose value is thrown away.
                if not isinstance(node, ast.Expr) or not isinstance(node.value, ast.Call):
                    continue
                func = node.value.func
                called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if called == name:
                    found.append(f"{filename}:{node.lineno}")
        return found

    def test_the_scan_can_see_a_bare_call(self, s, tmp_path, monkeypatch):
        # Guards the guard: a walk that matched nothing would pass forever.
        import ast

        tree = ast.parse("soularr.delete_from_wanted(1)\nx = soularr.delete_from_wanted(2)\n")
        bare = [n for n in ast.walk(tree)
                if isinstance(n, ast.Expr) and isinstance(n.value, ast.Call)]
        assert len(bare) == 1  # only the discarded one

    def test_no_call_site_discards_the_result(self, s):
        bare = self._bare_calls("delete_from_wanted")
        assert not bare, (
            "delete_from_wanted's return value is discarded at: "
            + ", ".join(bare)
            + " -- a failed DELETE leaves the album wanted and it is downloaded again."
        )


class TestPendingWantedDeletes:
    """A failed DELETE is retried, in memory, at the start of the next cycle.

    In memory rather than persisted on purpose: the failure this closes is a
    transient Seekr blip in a long-running daemon, and Soularr's persistent state
    files have a history of surviving into situations they were never meant to
    (control.json re-triggering a run on restart). A restart loses the pending
    set, and the cost of that is one re-download -- the same cost as not having
    the retry at all, so the worst case is no worse than the status quo.
    """

    @pytest.fixture(autouse=True)
    def _clear(self, s):
        s.clear_pending_wanted_deletes()
        yield
        s.clear_pending_wanted_deletes()

    def test_a_failed_delete_is_retried_and_then_forgotten(self, s, monkeypatch):
        s.record_failed_wanted_delete(7)
        tried = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: tried.append(aid) or True)
        s.retry_pending_wanted_deletes()
        assert tried == [7]
        # It succeeded, so a second cycle must not ask again.
        s.retry_pending_wanted_deletes()
        assert tried == [7]

    def test_a_still_failing_delete_is_kept_for_the_next_cycle(self, s, monkeypatch):
        s.record_failed_wanted_delete(7)
        tried = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: tried.append(aid) and False)
        s.retry_pending_wanted_deletes()
        s.retry_pending_wanted_deletes()
        assert tried == [7, 7]

    def test_it_gives_up_rather_than_retrying_forever(self, s, monkeypatch, caplog):
        # A permanent condition (a wrong API key, an album Seekr will never
        # accept a DELETE for) must not accumulate a retry that runs every cycle
        # for the life of the process.
        s.record_failed_wanted_delete(7)
        tried = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: tried.append(aid) and False)
        with caplog.at_level("WARNING"):
            for _ in range(10):
                s.retry_pending_wanted_deletes()
        assert len(tried) == s.seekr._MAX_WANTED_DELETE_RETRIES
        assert "giving up" in caplog.text.lower()

    def test_the_pending_set_is_bounded(self, s):
        # A total Seekr outage fails every album in the run; the set must not
        # grow without bound behind it.
        for album_id in range(s.seekr._MAX_PENDING_WANTED_DELETES + 50):
            s.record_failed_wanted_delete(album_id)
        assert s.pending_wanted_delete_count() <= s.seekr._MAX_PENDING_WANTED_DELETES

    def test_the_retry_runs_before_the_wanted_list_is_fetched(self, s, monkeypatch):
        # THE property that makes this worth anything. If the retry ran after the
        # fetch, the album would already be in this cycle's wanted list and be
        # re-downloaded anyway -- the retry would only stop the SECOND redundant
        # download, not the first.
        order = []
        s.record_failed_wanted_delete(7)
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: order.append("delete") or True)
        monkeypatch.setattr(s, "claim_records", lambda *a, **k: order.append("fetch") or [])
        s.collect_wanted_records()
        assert order == ["delete", "fetch"]

    def test_a_clean_cycle_makes_no_extra_calls(self, s, monkeypatch):
        order = []
        monkeypatch.setattr(s, "delete_from_wanted", lambda aid, reason=None: order.append("delete") or True)
        monkeypatch.setattr(s, "claim_records", lambda *a, **k: order.append("fetch") or [])
        s.collect_wanted_records()
        assert order == ["fetch"]
