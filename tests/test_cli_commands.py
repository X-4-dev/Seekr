"""Tests for the `seekr` CLI command handlers.

The CLI is a single executable file loaded via SourceFileLoader (see
test_cli_helpers for the loader rationale). These tests drive the cmd_*
handlers with the api_get/api_post/api_delete/api_put helpers mocked, so
no server is required. stdout is swallowed; assertions are on the HTTP
calls made and on the SystemExit raised by usage errors (error() calls
sys.exit)."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import sys
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_seekr_cli():
    cached = sys.modules.get("_seekr_cli_under_test")
    if cached is not None:
        return cached
    script_path = _REPO_ROOT / "seekr"
    loader = SourceFileLoader("_seekr_cli_under_test", str(script_path))
    spec = importlib.util.spec_from_loader("_seekr_cli_under_test", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_seekr_cli_under_test"] = mod
    loader.exec_module(mod)
    return mod


cli = _load_seekr_cli()


def _silent():
    return contextlib.redirect_stdout(io.StringIO())


class ResolveArtistTest(unittest.TestCase):
    def test_numeric_hits_artist_endpoint(self):
        fake = SimpleNamespace(get=lambda path, **kw: {"id": 5, "name": "X"})
        with patch.object(cli, "client", return_value=fake):
            self.assertEqual(cli.resolve_artist("5")["name"], "X")

    def test_numeric_404_exits(self):
        failed = SimpleNamespace(status_code=404, detail="nope")
        fake = SimpleNamespace(get=lambda path, **kw: failed)
        with patch.object(cli, "client", return_value=fake), \
             patch.object(cli, "request_failed", return_value=True), \
             _silent():
            with self.assertRaises(SystemExit):
                cli.resolve_artist("999")

    def test_name_single_match(self):
        with patch.object(cli, "api_get", return_value=[{"id": 1, "name": "Portishead"}]):
            self.assertEqual(cli.resolve_artist("port")["id"], 1)

    def test_name_no_match_exits(self):
        with patch.object(cli, "api_get", return_value=[]), _silent():
            with self.assertRaises(SystemExit):
                cli.resolve_artist("ghost")

    def test_name_multiple_matches_exits(self):
        rows = [{"id": 1, "name": "A"}, {"id": 2, "name": "AA"}]
        with patch.object(cli, "api_get", return_value=rows), _silent():
            with self.assertRaises(SystemExit):
                cli.resolve_artist("a")


class SearchTest(unittest.TestCase):
    def test_no_args_exits(self):
        with _silent(), self.assertRaises(SystemExit):
            cli.cmd_search([])

    def test_flags_monitored_results(self):
        def fake_get(path, params=None):
            if path == "/artists/search":
                return [{"discogs_id": 1, "name": "A"}, {"discogs_id": 2, "name": "B"}]
            return [{"discogs_id": 1}]  # /artists (monitored)

        buf = io.StringIO()
        with patch.object(cli, "api_get", side_effect=fake_get), \
             contextlib.redirect_stdout(buf):
            cli.cmd_search(["query"])
        out = buf.getvalue()
        self.assertIn("[monitored]", out)
        # Only the monitored one (discogs_id=1) is flagged.
        self.assertEqual(out.count("[monitored]"), 1)


class AddTest(unittest.TestCase):
    def test_numeric_arg_posts(self):
        with patch.object(cli, "api_get",
                          return_value=[{"discogs_id": 5, "name": "Band"}]), \
             patch.object(cli, "api_post", return_value={"albums_synced": 3}) as post, \
             _silent():
            cli.cmd_add(["5"])
        self.assertEqual(post.call_args.args[0], "/artists")
        self.assertEqual(post.call_args.args[1]["discogs_id"], 5)

    def test_numeric_arg_not_in_search_uses_source_lookup(self):
        """An ID absent from search results is resolved to its real name via
        the Discogs source-lookup endpoint — never a placeholder name."""
        with patch.object(cli, "api_get", return_value=[]), \
             patch.object(cli, "fetch_discogs_artist",
                          return_value={"id": 5, "name": "Real Name"}), \
             patch.object(cli, "api_post", return_value={"albums_synced": 0}) as post, \
             _silent():
            cli.cmd_add(["5"])
        self.assertEqual(post.call_args.args[1]["name"], "Real Name")
        self.assertEqual(post.call_args.args[1]["discogs_id"], 5)

    def test_numeric_arg_lookup_404_skips(self):
        with patch.object(cli, "api_get", return_value=[]), \
             patch.object(cli, "fetch_discogs_artist", return_value=None), \
             patch.object(cli, "api_post") as post, _silent():
            cli.cmd_add(["5"])
        post.assert_not_called()

    def test_numeric_arg_lookup_failure_skips(self):
        with patch.object(cli, "api_get", return_value=[]), \
             patch.object(cli, "fetch_discogs_artist",
                          return_value=cli._RequestFailed(status_code=502)), \
             patch.object(cli, "api_post") as post, _silent():
            cli.cmd_add(["5"])
        post.assert_not_called()

    def test_name_not_found(self):
        with patch.object(cli, "api_get", return_value=[]), \
             patch.object(cli, "api_post") as post, _silent():
            cli.cmd_add(["Nobody"])
        post.assert_not_called()

    def test_name_prefers_exact_case_insensitive(self):
        results = [{"discogs_id": 1, "name": "Other"},
                   {"discogs_id": 2, "name": "hybrid"}]
        with patch.object(cli, "api_get", return_value=results), \
             patch.object(cli, "api_post", return_value={}) as post, _silent():
            cli.cmd_add(["Hybrid"])
        self.assertEqual(post.call_args.args[1]["discogs_id"], 2)


class RemoveMonitorTest(unittest.TestCase):
    def test_remove_calls_delete(self):
        with patch.object(cli, "resolve_artist", return_value={"id": 9, "name": "X"}), \
             patch.object(cli, "api_delete") as dele, _silent():
            cli.cmd_remove(["X"])
        dele.assert_called_once_with("/artists/9")

    def test_monitor_mode_invalid_exits(self):
        with _silent(), self.assertRaises(SystemExit):
            cli.cmd_monitor_mode(["X", "bogus"])

    def test_monitor_mode_valid_puts(self):
        with patch.object(cli, "resolve_artist", return_value={"id": 9, "name": "X"}), \
             patch.object(cli, "api_put") as put, _silent():
            cli.cmd_monitor_mode(["X", "none"])
        put.assert_called_once()
        self.assertEqual(put.call_args.args[1], {"monitor_mode": "none"})


class ListingTest(unittest.TestCase):
    def test_artists_empty(self):
        with patch.object(cli, "api_get", return_value=[]), _silent():
            cli.cmd_artists([])  # must not raise

    def test_artists_with_rows(self):
        with patch.object(cli, "api_get",
                          return_value=[{"id": 1, "name": "A"}]), _silent():
            cli.cmd_artists([])

    def test_albums_usage_error(self):
        with _silent(), self.assertRaises(SystemExit):
            cli.cmd_albums([])

    def test_albums_output(self):
        with patch.object(cli, "resolve_artist", return_value={"id": 1, "name": "A"}), \
             patch.object(cli, "api_get", return_value=[
                 {"id": 10, "year": 2000, "release_type": "Album",
                  "owned": 1, "title": "Alb"},
             ]), _silent():
            cli.cmd_albums(["A"])

    def test_missing_output(self):
        with patch.object(cli, "resolve_artist", return_value={"id": 1, "name": "A"}), \
             patch.object(cli, "api_get", return_value=[
                 {"id": 10, "releaseDate": "2000-01-01", "title": "Alb",
                  "media": [{"tracks": [{"title": "t"}]}]},
             ]), _silent():
            cli.cmd_missing(["A"])


class WantUnwantTest(unittest.TestCase):
    def test_want_artist(self):
        with patch.object(cli, "resolve_artist", return_value={"id": 1, "name": "A"}), \
             patch.object(cli, "api_post", return_value={"tracks_fetched": 2}) as post, \
             _silent():
            cli.cmd_want(["artist", "A"])
        post.assert_called_once_with("/artists/1/wanted")

    def test_want_album_numeric(self):
        with patch.object(cli, "api_post", return_value={}) as post, _silent():
            cli.cmd_want(["album", "42"])
        post.assert_called_once_with("/albums/42/wanted")

    def test_want_album_non_numeric_skipped(self):
        with patch.object(cli, "api_post") as post, _silent():
            cli.cmd_want(["album", "abc"])
        post.assert_not_called()

    def test_want_unknown_kind_exits(self):
        with _silent(), self.assertRaises(SystemExit):
            cli.cmd_want(["bogus", "x"])

    def test_unwant_artist(self):
        with patch.object(cli, "resolve_artist", return_value={"id": 1, "name": "A"}), \
             patch.object(cli, "api_delete") as dele, _silent():
            cli.cmd_unwant(["artist", "A"])
        dele.assert_called_once_with("/artists/1/wanted")

    def test_unwant_album(self):
        with patch.object(cli, "api_delete") as dele, _silent():
            cli.cmd_unwant(["album", "42"])
        dele.assert_called_once_with("/albums/42/wanted")


class WantedListTest(unittest.TestCase):
    def test_wanted_artists_subcommand(self):
        with patch.object(cli, "api_get",
                          return_value=[{"id": 1, "wanted_albums": 3, "name": "A"}]), \
             _silent():
            cli.cmd_wanted(["artists"])

    def test_wanted_empty(self):
        with patch.object(cli, "api_get", return_value=[]), _silent():
            cli.cmd_wanted([])

    def test_wanted_groups_by_artist(self):
        rows = [
            {"id": 1, "artistName": "A", "releaseDate": "2000-01-01",
             "title": "Alb", "media": []},
            {"id": 2, "artistName": "A", "releaseDate": None,
             "title": "Alb2", "media": []},
        ]
        with patch.object(cli, "api_get", return_value=rows), _silent():
            cli.cmd_wanted([])


class OwnTest(unittest.TestCase):
    def test_own_numeric(self):
        with patch.object(cli, "api_post", return_value={"status": "ok"}) as post, \
             _silent():
            cli.cmd_own(["100"])
        post.assert_called_once_with("/albums/100/own")

    def test_own_non_numeric_skipped(self):
        with patch.object(cli, "api_post") as post, _silent():
            cli.cmd_own(["abc"])
        post.assert_not_called()

    def test_own_no_args_exits(self):
        with _silent(), self.assertRaises(SystemExit):
            cli.cmd_own([])


class _CliResp:
    def __init__(self, status_code, body=None, *, text="", raise_json=False):
        self.status_code = status_code
        self._body = body if body is not None else {}
        self.text = text
        self._raise_json = raise_json

    def json(self):
        if self._raise_json:
            raise ValueError("not json")
        return self._body


class SeekrClientTest(unittest.TestCase):
    """The never-raises HTTP wrapper: success returns parsed JSON, failures
    return _RequestFailed sentinels carrying status + parsed body."""

    def _client_with(self, resp_or_exc):
        c = cli.SeekrClient("http://test")

        def fake_request(method, url, timeout=None, **kw):
            if isinstance(resp_or_exc, Exception):
                raise resp_or_exc
            return resp_or_exc

        c.session = SimpleNamespace(request=fake_request)
        return c

    def test_get_success(self):
        c = self._client_with(_CliResp(200, {"ok": True}))
        self.assertEqual(c.get("/x"), {"ok": True})

    def test_204_returns_empty_dict(self):
        c = self._client_with(_CliResp(204))
        self.assertEqual(c.delete("/x"), {})

    def test_4xx_returns_failure_with_detail_and_body(self):
        c = self._client_with(_CliResp(409, {"detail": "dup", "artist_id": 7}))
        res = c.post("/artists", {})
        self.assertTrue(cli.request_failed(res))
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.detail, "dup")
        self.assertEqual(res.body["artist_id"], 7)

    def test_network_error_returns_transient_failure(self):
        c = self._client_with(cli.requests.RequestException("down"))
        res = c.get("/x")
        self.assertTrue(cli.request_failed(res))
        self.assertEqual(res.status_code, 0)
        self.assertTrue(res.is_transient)

    def test_non_json_2xx_is_failure(self):
        c = self._client_with(_CliResp(200, raise_json=True, text="<html>"))
        self.assertTrue(cli.request_failed(c.get("/x")))


class MainDispatchTest(unittest.TestCase):
    def test_help_exits_zero(self):
        with patch.object(sys, "argv", ["seekr", "--help"]), _silent():
            with self.assertRaises(SystemExit) as cm:
                cli.main()
        self.assertEqual(cm.exception.code, 0)

    def test_no_args_prints_help(self):
        with patch.object(sys, "argv", ["seekr"]), _silent():
            with self.assertRaises(SystemExit) as cm:
                cli.main()
        self.assertEqual(cm.exception.code, 0)

    def test_known_command_dispatched(self):
        # main() dispatches through the COMMANDS dict, which holds a direct
        # reference to the handler — patch the dict entry, not the attribute.
        from unittest.mock import MagicMock
        handler = MagicMock()
        with patch.object(sys, "argv", ["seekr", "artists"]), \
             patch.dict(cli.COMMANDS, {"artists": handler}):
            cli.main()
        handler.assert_called_once_with([])


class LastfmTagImportTest(unittest.TestCase):
    def test_registered_in_commands(self):
        self.assertIs(cli.COMMANDS["lastfm-tag-import"], cli.cmd_lastfm_tag_import)

    def test_posts_expected_body(self):
        # The command builds its own long-timeout client rather than using the
        # shared api_post helper, so patch SeekrClient to capture the POST.
        captured = {}

        def _record(path, payload):
            captured["path"] = path
            captured["payload"] = payload
            return {"tag": "shoegaze", "requested": 5, "added": 5,
                    "already_existing": 0, "no_mbid": 0, "failed": 0, "errors": []}

        fake = SimpleNamespace(post=_record, close=lambda: None)
        with patch.object(cli, "SeekrClient", return_value=fake), \
             patch.object(cli, "request_failed", return_value=False), _silent():
            cli.cmd_lastfm_tag_import(["shoegaze", "--count", "5",
                                       "--monitor-mode", "all"])
        self.assertEqual(captured["path"], "/import/lastfm-tag")
        self.assertEqual(captured["payload"], {
            "tag": "shoegaze", "count": 5, "monitor_mode": "all",
            "resync_existing": False,
        })

    def test_resync_existing_flag_rides_in_payload(self):
        captured = {}

        def _record(path, payload):
            captured["payload"] = payload
            return {"tag": "x", "requested": 0, "added": 0,
                    "already_existing": 0, "no_mbid": 0, "failed": 0,
                    "errors": []}

        fake = SimpleNamespace(post=_record, close=lambda: None)
        with patch.object(cli, "SeekrClient", return_value=fake), \
             patch.object(cli, "request_failed", return_value=False), _silent():
            cli.cmd_lastfm_tag_import(["x", "--resync-existing"])
        self.assertTrue(captured["payload"]["resync_existing"])

    def test_count_out_of_range_exits(self):
        with _silent(), self.assertRaises(SystemExit):
            cli.cmd_lastfm_tag_import(["shoegaze", "--count", "0"])
        with _silent(), self.assertRaises(SystemExit):
            cli.cmd_lastfm_tag_import(
                ["shoegaze", "--count", str(cli.MAX_IMPORT_COUNT + 1)])

    def test_deep_count_is_accepted_and_sized_a_timeout_to_match(self):
        """A tag can hold six figures of artists, so --count 10000 is a real
        request — and at ~30s of add-and-sync per artist it needs a client
        timeout well past the hour the old cap allowed."""
        captured = {}

        def _record(path, payload):
            captured["payload"] = payload
            return {"tag": "rock", "requested": 10000, "added": 0,
                    "already_existing": 0, "no_mbid": 0, "failed": 0,
                    "errors": []}

        fake = SimpleNamespace(post=_record, close=lambda: None)
        made = {}

        def _client(url, **kw):
            made.update(kw)
            return fake

        with patch.object(cli, "SeekrClient", side_effect=_client), \
             patch.object(cli, "request_failed", return_value=False), _silent():
            cli.cmd_lastfm_tag_import(["rock", "--count", "10000"])
        self.assertEqual(captured["payload"]["count"], 10000)
        # 10,000 * 30s is ~83h, so this saturates the cap — the point is that
        # the cap is now a day rather than the hour it used to be, which a deep
        # import would blow through in its first few percent.
        self.assertEqual(made["timeout"], 86400)
        self.assertGreater(made["timeout"], 3600)

    def test_invalid_monitor_mode_exits(self):
        # argparse rejects an out-of-choices value with SystemExit(2).
        with _silent(), self.assertRaises(SystemExit):
            cli.cmd_lastfm_tag_import(["shoegaze", "--monitor-mode", "bogus"])


class UserCommandTest(unittest.TestCase):
    _USERS = [
        {"id": 1, "username": "admin", "role": "admin", "created_at": "2026-06-11T00:00:00"},
        {"id": 2, "username": "bob", "role": "downloader", "created_at": "2026-06-11T00:00:00"},
    ]

    def test_no_args_exits_with_usage(self):
        with _silent(), self.assertRaises(SystemExit):
            cli.cmd_user([])

    def test_list(self):
        with patch.object(cli, "api_get", return_value=self._USERS), _silent():
            cli.cmd_user(["list"])  # must not raise

    def test_add_default_role_downloader(self):
        with patch.object(cli, "api_post") as post, _silent():
            cli.cmd_user(["add", "carol", "--password", "carolpass1"])
        post.assert_called_once_with(
            "/users",
            {"username": "carol", "password": "carolpass1", "role": "downloader", "name": "carol"},
        )

    def test_add_explicit_role(self):
        with patch.object(cli, "api_post") as post, _silent():
            cli.cmd_user(["add", "dave", "--role", "admin", "--password", "davepass12"])
        self.assertEqual(post.call_args[0][1]["role"], "admin")

    def test_add_user_role(self):
        with patch.object(cli, "api_post") as post, _silent():
            cli.cmd_user(["add", "fran", "--role", "user", "--password", "franpass12"])
        self.assertEqual(post.call_args[0][1]["role"], "user")

    def test_add_bad_role_exits(self):
        with _silent(), self.assertRaises(SystemExit):
            cli.cmd_user(["add", "x", "--role", "wheel", "--password", "longenough1"])

    def test_add_prompts_when_password_missing(self):
        with patch.object(cli, "api_post") as post, \
             patch.object(cli, "_prompt_password", return_value="prompted12"), _silent():
            cli.cmd_user(["add", "erin"])
        self.assertEqual(post.call_args[0][1]["password"], "prompted12")

    def test_role_resolves_and_puts(self):
        with patch.object(cli, "api_get", return_value=self._USERS), \
             patch.object(cli, "api_put") as put, _silent():
            cli.cmd_user(["role", "bob", "admin"])
        put.assert_called_once_with("/users/2/role", {"role": "admin"})

    def test_role_bad_value_exits(self):
        with _silent(), self.assertRaises(SystemExit):
            cli.cmd_user(["role", "bob", "wheel"])

    def test_passwd_resolves_and_puts(self):
        with patch.object(cli, "api_get", return_value=self._USERS), \
             patch.object(cli, "api_put") as put, _silent():
            cli.cmd_user(["passwd", "bob", "--password", "newpass1234"])
        put.assert_called_once_with("/users/2/password", {"password": "newpass1234"})

    def test_remove_resolves_and_deletes(self):
        with patch.object(cli, "api_get", return_value=self._USERS), \
             patch.object(cli, "api_delete") as dele, _silent():
            cli.cmd_user(["remove", "bob"])
        dele.assert_called_once_with("/users/2")

    def test_unknown_user_exits(self):
        with patch.object(cli, "api_get", return_value=self._USERS), _silent():
            with self.assertRaises(SystemExit):
                cli.cmd_user(["remove", "ghost"])

    def test_unknown_action_exits(self):
        with _silent(), self.assertRaises(SystemExit):
            cli.cmd_user(["frobnicate"])


if __name__ == "__main__":
    unittest.main()
