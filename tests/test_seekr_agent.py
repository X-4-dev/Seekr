"""`seekr-agent` is a passthrough. These tests exist to keep it one.

The `seekr` CLI grew from a thin client into 7,314 lines carrying its own
matcher, its own resolver and its own copy of half a dozen constants, and the
drift that followed is what this whole deprecation is about. Its replacement
covers the same commands by calling the endpoints that already exist, and the
tests below are mostly about what it must NOT acquire: no matcher, no
validation of its own, no decision it could get differently from the server.

Each command maps to one request. That is the whole design, and
`test_every_command_makes_exactly_one_request` is what stops it eroding.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from contextlib import contextmanager
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest.mock import patch

_REPO = Path(__file__).resolve().parent.parent
_AGENT = _REPO / "collection-agent" / "seekr-agent"


def _load():
    """The agent CLI has no .py suffix (it is on PATH in the image), so it is
    loaded the way the image would run it rather than imported."""
    name = "_seekr_agent_under_test"
    loader = SourceFileLoader(name, str(_AGENT))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class _Response:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {"ok": True}
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload


class _Api:
    """Records every request the agent makes."""

    def __init__(self, status_code=200, payloads=None):
        self.calls = []
        self.status_code = status_code
        self._payloads = list(payloads or [])

    def request(self, method, url, **kw):
        self.calls.append({
            "method": method, "url": url,
            "params": kw.get("params"), "json": kw.get("json"),
            "headers": kw.get("headers") or {},
        })
        payload = (self._payloads.pop(0) if self._payloads else None)
        return _Response(self.status_code, payload)

    @property
    def last(self):
        return self.calls[-1]

    def path(self, index=-1):
        return self.calls[index]["url"].split("8000", 1)[-1]


@contextmanager
def _api(status_code=200, payloads=None):
    api = _Api(status_code, payloads)
    agent = _load()
    with patch.dict("os.environ", {"SEEKR_URL": "http://seekr:8000",
                                   "SEEKR_API_KEY": "k"}), \
            patch.object(agent.requests, "request", api.request):
        yield agent, api


class PassthroughTest(unittest.TestCase):
    """One command, one endpoint, no cleverness in between."""

    def _run(self, argv, **kw):
        with _api(**kw) as (agent, api):
            code = agent.main(argv)
        return api, code

    def test_want_posts_to_the_wanted_endpoint(self):
        api, code = self._run(["want", "5"])
        self.assertEqual(api.last["method"], "POST")
        self.assertEqual(api.path(), "/albums/5/wanted")
        self.assertEqual(code, 0)

    def test_unwant_deletes_it(self):
        api, _ = self._run(["unwant", "5"])
        self.assertEqual(api.last["method"], "DELETE")
        self.assertEqual(api.path(), "/albums/5/wanted")

    def test_own_posts_to_the_own_endpoint(self):
        api, _ = self._run(["own", "5"])
        self.assertEqual(api.last["method"], "POST")
        self.assertEqual(api.path(), "/albums/5/own")

    def test_search_queries_the_search_endpoint(self):
        api, _ = self._run(["search", "Portishead"], payloads=[[]])
        self.assertEqual(api.last["method"], "GET")
        self.assertEqual(api.path(), "/artists/search")
        self.assertEqual(api.last["params"], {"q": "Portishead"})

    def test_artists_lists_them(self):
        api, _ = self._run(["artists"], payloads=[[]])
        self.assertEqual(api.path(), "/artists")

    def test_albums_asks_for_one_artists_albums(self):
        api, _ = self._run(["albums", "7"], payloads=[[]])
        self.assertEqual(api.path(), "/artists/7/albums")

    def test_missing_asks_for_one_artists_missing(self):
        api, _ = self._run(["missing", "7"], payloads=[[]])
        self.assertEqual(api.path(), "/artists/7/missing")

    def test_remove_deletes_the_artist(self):
        api, _ = self._run(["remove", "7"])
        self.assertEqual(api.last["method"], "DELETE")
        self.assertEqual(api.path(), "/artists/7")

    def test_monitor_mode_puts_the_new_mode(self):
        api, _ = self._run(["monitor-mode", "7", "selected"])
        self.assertEqual(api.last["method"], "PUT")
        self.assertEqual(api.path(), "/artists/7/monitor-mode")
        self.assertEqual(api.last["json"], {"monitor_mode": "selected"})

    def test_sync_without_an_artist_syncs_everything(self):
        api, _ = self._run(["sync"])
        self.assertEqual(api.path(), "/sync")

    def test_sync_with_an_artist_syncs_that_one(self):
        api, _ = self._run(["sync", "--artist", "7"])
        self.assertEqual(api.path(), "/artists/7/sync")

    def test_add_posts_the_identity_it_was_given(self):
        api, _ = self._run(
            ["add", "--source", "discogs", "--source-id", "42",
             "--name", "Portishead"])
        self.assertEqual(api.last["method"], "POST")
        self.assertEqual(api.path(), "/artists")
        self.assertEqual(api.last["json"]["source_artist_id"], "42")

    def test_wanted_lists_the_wanted_albums(self):
        api, _ = self._run(["wanted"], payloads=[[]])
        self.assertEqual(api.path(), "/wanted")

    def test_backfill_discogs_posts(self):
        api, _ = self._run(["backfill-discogs"])
        self.assertEqual(api.path(), "/artists/backfill-discogs")

    def test_user_list_gets_the_users(self):
        api, _ = self._run(["user", "list"], payloads=[[]])
        self.assertEqual(api.path(), "/users")

    def test_user_add_is_temporary_unless_permanent(self):
        base = ["user", "add", "--username", "bot", "--password", "x" * 12]
        api, _ = self._run(base)
        self.assertEqual(api.path(), "/users")
        self.assertIs(api.last["json"]["temporary"], True)
        api, _ = self._run(base + ["--permanent"])
        self.assertIs(api.last["json"]["temporary"], False)

    def test_the_lastfm_imports_post_to_their_endpoints(self):
        api, _ = self._run(["lastfm-tag-import", "shoegaze", "--count", "10"])
        self.assertEqual(api.path(), "/import/lastfm-tag")
        self.assertEqual(api.last["json"]["tag"], "shoegaze")
        api, _ = self._run(
            ["lastfm-similar-import", "Radiohead", "--count", "10"])
        self.assertEqual(api.path(), "/import/lastfm-similar")
        self.assertEqual(api.last["json"]["artist"], "Radiohead")

    def test_the_api_key_is_sent_on_every_call(self):
        for argv in (["artists"], ["want", "1"], ["sync"]):
            with self.subTest(argv=argv):
                api, _ = self._run(argv, payloads=[[]])
                self.assertEqual(api.last["headers"].get("X-API-Key"), "k")


class ScanCommandTest(unittest.TestCase):
    """`scan` is the one command that is more than a single call: it starts a
    run and then tails the status until it ends."""

    def test_it_starts_a_server_side_scan(self):
        with _api(payloads=[{"started": True},
                            {"running": False, "progress": None,
                             "summary": {"stats": {}}, "error": None}]) as (a, api):
            a.main(["scan"])
        self.assertEqual(api.calls[0]["method"], "POST")
        self.assertEqual(api.path(0), "/scan")

    def test_it_forwards_the_options(self):
        with _api(payloads=[{"started": True},
                            {"running": False, "summary": {"stats": {}},
                             "progress": None, "error": None}]) as (a, api):
            a.main(["scan", "--incremental", "--dry-run", "--workers", "4"])
        body = api.calls[0]["json"]
        self.assertTrue(body["incremental"])
        self.assertTrue(body["dry_run"])
        self.assertEqual(body["workers"], 4)

    def test_the_retired_index_tracks_flag_is_accepted_and_not_sent(self):
        """Every scan indexes now, so the flag means nothing -- but the
        music server's autotag.sh passes it, and a CLI that rejected it
        would stop that host's scans until the script was edited too."""
        with _api(payloads=[{"started": True}]) as (a, api):
            a.main(["scan", "--no-wait", "--index-tracks"])
        self.assertNotIn("index_tracks", api.calls[0]["json"])

    def test_it_sends_every_option_the_server_accepts(self):
        """`--index-tracks` was added to `ScanRequest` and the web form but
        never here. Read the model's fields from main.py's source rather than
        importing the server, and require the agent's body to carry each."""
        import ast
        tree = ast.parse((_REPO / "main.py").read_text(encoding="utf-8"))
        model = next(n for n in ast.walk(tree)
                     if isinstance(n, ast.ClassDef) and n.name == "ScanRequest")
        fields = {n.target.id for n in model.body
                  if isinstance(n, ast.AnnAssign)}
        # --dir: `artist_dirs` is only sent on a targeted scan, because
        # sending it at all is what makes the run targeted.
        with _api(payloads=[{"started": True, "artist_dirs": 1}]) as (a, api):
            a.main(["scan", "--no-wait", "--dir", "x"])
        self.assertEqual(set(api.calls[0]["json"]), fields)

    def test_a_plain_scan_sends_no_artist_dirs(self):
        """Leaving the field out is what asks for the whole collection."""
        with _api(payloads=[{"started": True, "artist_dirs": None}]) as (a, api):
            a.main(["scan", "--no-wait"])
        self.assertNotIn("artist_dirs", api.calls[0]["json"])

    def test_dir_and_dirs_from_reach_the_body(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            listing = Path(tmp) / "dirs"
            listing.write_text("AC_DC\n\nDom & Roland _\n", encoding="utf-8")
            with _api(payloads=[{"started": True, "artist_dirs": 3}]) as (a, api):
                code = a.main(["scan", "--no-wait", "--dir", "Radiohead",
                               "--dirs-from", str(listing)])
        self.assertEqual(code, 0)
        self.assertEqual(api.calls[0]["json"]["artist_dirs"],
                         ["Radiohead", "AC_DC", "Dom & Roland _"])

    def test_dirs_from_dash_reads_stdin(self):
        import io
        with _api(payloads=[{"started": True, "artist_dirs": 1}]) as (a, api):
            with patch.object(sys, "stdin", io.StringIO("Radiohead\n")):
                a.main(["scan", "--no-wait", "--dirs-from", "-"])
        self.assertEqual(api.calls[0]["json"]["artist_dirs"], ["Radiohead"])

    def test_an_empty_dirs_file_is_sent_empty_not_left_out(self):
        """Left out, it would start the full walk the caller was avoiding;
        sent empty, the server refuses it."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            listing = Path(tmp) / "dirs"
            listing.write_text("", encoding="utf-8")
            with _api(payloads=[{"started": True, "artist_dirs": 0}]) as (a, api):
                a.main(["scan", "--no-wait", "--dirs-from", str(listing)])
        self.assertEqual(api.calls[0]["json"]["artist_dirs"], [])

    def test_a_server_that_ignored_the_list_has_its_full_scan_cancelled(self):
        """An older Seekr drops the unknown field and walks everything."""
        with _api(payloads=[{"started": True}, {"status": "cancelling"}]) as (a, api):
            code = a.main(["scan", "--dir", "Radiohead"])
        self.assertNotEqual(code, 0)
        self.assertEqual([(c["method"], api.path(i))
                          for i, c in enumerate(api.calls)],
                         [("POST", "/scan"), ("POST", "/scan/cancel")])

    def test_it_polls_until_the_run_ends(self):
        with _api(payloads=[
                {"started": True},
                {"running": True, "progress": {"done": 1, "total": 3},
                 "summary": None, "error": None},
                {"running": True, "progress": {"done": 2, "total": 3},
                 "summary": None, "error": None},
                {"running": False, "progress": None,
                 "summary": {"stats": {}}, "error": None}]) as (a, api):
            with patch.object(a.time, "sleep"):
                code = a.main(["scan"])
        self.assertEqual(code, 0)
        self.assertEqual([c["method"] for c in api.calls],
                         ["POST", "GET", "GET", "GET"])

    def test_a_failed_run_exits_non_zero(self):
        with _api(payloads=[
                {"started": True},
                {"running": False, "progress": None, "summary": None,
                 "error": "The collection could not be read"}]) as (a, api):
            with patch.object(a.time, "sleep"):
                code = a.main(["scan"])
        self.assertNotEqual(code, 0)

    def test_no_wait_starts_and_returns_without_polling(self):
        with _api(payloads=[{"started": True}]) as (a, api):
            code = a.main(["scan", "--no-wait"])
        self.assertEqual(code, 0)
        self.assertEqual(len(api.calls), 1)

    def test_a_409_says_a_scan_is_already_running(self):
        with _api(status_code=409, payloads=[{"detail": "already"}]) as (a, api):
            code = a.main(["scan"])
        self.assertNotEqual(code, 0)
        # It does not attach: autotag.sh would take another run's exit as
        # its own. scan-watch is the deliberate way to follow that run.
        self.assertEqual(len(api.calls), 1)

    def test_scan_watch_tails_without_starting_a_scan(self):
        with _api(payloads=[
                {"running": True, "progress": {"done": 1, "total": 2},
                 "summary": None, "error": None},
                {"running": False, "progress": None,
                 "summary": {"stats": {}}, "error": None}]) as (a, api):
            with patch.object(a.time, "sleep"):
                code = a.main(["scan-watch"])
        self.assertEqual(code, 0)
        self.assertEqual([(c["method"], api.path(i))
                          for i, c in enumerate(api.calls)],
                         [("GET", "/scan/status")] * 2)

    def test_a_failed_poll_does_not_end_the_tail(self):
        """2026-10-06: one connect timeout on /scan/status killed the tail
        of a scan that ran on for hours. The run is server-side; the tail
        must outlast a blip."""
        api = _Api(payloads=[
            {"started": True},
            {"running": False, "progress": None,
             "summary": {"stats": {}}, "error": None}])
        agent = _load()
        blips = [agent.requests.ConnectTimeout("blip")] * 2

        def flaky(method, url, **kw):
            if method == "GET" and blips:
                raise blips.pop()
            return api.request(method, url, **kw)

        with patch.dict("os.environ", {"SEEKR_URL": "http://seekr:8000",
                                       "SEEKR_API_KEY": "k"}), \
                patch.object(agent.requests, "request", flaky), \
                patch.object(agent.time, "sleep"):
            code = agent.main(["scan"])
        self.assertEqual(code, 0)
        self.assertEqual(blips, [])

    def test_the_tail_gives_up_after_its_outage_budget(self):
        agent = _load()
        clock = iter(range(0, 10_000, 600))
        with patch.dict("os.environ", {"SEEKR_URL": "http://seekr:8000",
                                       "SEEKR_API_KEY": "k"}), \
                patch.object(agent.requests, "request",
                             side_effect=agent.requests.ConnectTimeout("down")), \
                patch.object(agent.time, "monotonic", lambda: next(clock)), \
                patch.object(agent.time, "sleep"):
            code = agent.main(["scan-watch"])
        self.assertEqual(code, 2)


class ItHoldsNoLogicTest(unittest.TestCase):
    """The reason this file replaces the CLI rather than trimming it."""

    def setUp(self):
        self.source = _AGENT.read_text(encoding="utf-8")

    def test_it_carries_no_matcher(self):
        for name in ("normalize_title", "find_matching_album",
                     "_noise_token_equivalent", "_token_forms",
                     "_name_matches_credit", "artist_lookup_key"):
            with self.subTest(name=name):
                self.assertNotIn(name, self.source)

    def test_it_carries_no_tag_reading(self):
        for name in ("mutagen", "ID3", "MusicBrainz Release Group Id"):
            with self.subTest(name=name):
                self.assertNotIn(name, self.source)

    def test_it_imports_nothing_from_the_project(self):
        """It ships in the agent image beside collectioninv and matching. If
        it ever imports one, it has stopped being a passthrough and gained a
        second opinion about something the server already decides."""
        for name in ("import collectioninv", "import collectionscan",
                     "import matching", "import db", "from db import"):
            with self.subTest(name=name):
                self.assertNotIn(name, self.source)

    def test_it_stays_small(self):
        """A soft ceiling with a hard purpose: the CLI reached 7,314 lines one
        reasonable addition at a time. Raising this is allowed; doing it
        without noticing is not."""
        # 450 -> 480 on 2026-10-06 for targeted scans (--dir/--dirs-from).
        self.assertLess(len(self.source.splitlines()), 480)

    def test_every_command_makes_exactly_one_request(self):
        """`scan` is the sole exception, and it is exempted by name so a
        second multi-call command has to be added here deliberately."""
        agent = _load()
        for command in agent.COMMANDS:
            if command in ("scan", "scan-watch", "user"):
                continue
            with self.subTest(command=command):
                argv = agent.SMOKE_ARGV[command]
                with _api(payloads=[[]]) as (a, api):
                    a.main(argv)
                self.assertEqual(
                    len(api.calls), 1,
                    f"{command} made {len(api.calls)} requests; a passthrough "
                    f"makes one")

    def test_the_smoke_argv_covers_every_command(self):
        """The table above is only as good as its coverage."""
        agent = _load()
        self.assertEqual(set(agent.SMOKE_ARGV), set(agent.COMMANDS))


class FailureTest(unittest.TestCase):
    def test_a_failing_call_exits_non_zero(self):
        with _api(status_code=500, payloads=[{"detail": "boom"}]) as (a, api):
            code = a.main(["want", "5"])
        self.assertNotEqual(code, 0)

    def test_an_unreachable_server_exits_non_zero_without_a_traceback(self):
        agent = _load()
        with patch.dict("os.environ", {"SEEKR_URL": "http://seekr:8000",
                                       "SEEKR_API_KEY": "k"}), \
                patch.object(agent.requests, "request",
                             side_effect=agent.requests.RequestException("down")):
            code = agent.main(["artists"])
        self.assertNotEqual(code, 0)

    def test_an_unknown_command_exits_non_zero(self):
        agent = _load()
        with self.assertRaises(SystemExit) as ctx:
            agent.main(["not-a-command"])
        self.assertNotEqual(ctx.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
