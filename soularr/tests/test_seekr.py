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

    def test_truncates_to_max(self, s, monkeypatch):
        s.seekr_host_url = "http://seekr:8001"
        s.max_albums_per_run = 2
        records = [{"id": i} for i in range(5)]
        monkeypatch.setattr(s.requests, "get", MagicMock(return_value=self._resp(records)))
        result = s.get_records()
        assert len(result) == 2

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
