"""forwarder/app.py - WSGI dispatch and the server entry point.

Routes by request SHAPE (see forwarder/router.py):

  lookup / browse  -> the local mirror
  search           -> the mirror's own Solr, for MBF_LOCAL_SEARCH entities;
                      then cache, then the metered upstream leg
  anything else    -> the mirror, and counted

Control endpoints (/metrics, /health) live outside /ws/2/ so they can never
collide with a proxied request.

Every search is answered within MBF_REQUEST_TIMEOUT, with a 504 if the upstream
work behind it has not finished. beets waits on the socket for as long as the
forwarder keeps it open, so a stall there used to stall the whole import.
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from forwarder.cache import SearchCache, count_hits
from forwarder.config import Config
from forwarder.lookup_cache import LookupCache, lookup_key
from forwarder.metrics import Metrics
from forwarder.router import Shape, cache_key, classify, entity
from forwarder.upstream import Upstream

log = logging.getLogger("forwarder")

MIRROR_CONNECT_TIMEOUT = 5
MIRROR_READ_TIMEOUT = 30

_REASON = {
    200: "OK",
    400: "Bad Request",
    404: "Not Found",
    429: "Too Many Requests",
    502: "Bad Gateway",
    503: "Service Unavailable",
    504: "Gateway Timeout",
}


class Forwarder:
    def __init__(self, cfg, cache, upstream, metrics, mirror_session=None) -> None:
        self._cfg = cfg
        self._cache = cache
        self._upstream = upstream
        self._metrics = metrics
        self._mirror = mirror_session or self._build_mirror_session()
        # No retries: a failed local search goes upstream, and a retry would
        # spend the deadline that fallback needs.
        self._local = mirror_session or self._build_session(None)
        self._lookups = LookupCache(cfg.lookup_cache_mb * 2 ** 20, cfg.lookup_cache_ttl)

    def _build_mirror_session(self) -> requests.Session:
        # Local hop, so a bigger pool and a SMALL retry budget -- not the lane
        # policy. Two quick retries absorb a mirror container restart; without
        # them a momentary blip sends every lookup upstream, and a mirror outage
        # multiplies upstream traffic ~11x (see _mirror_get). Cheap insurance
        # against the loudest failure mode this service has.
        return self._build_session(Retry(
            total=2, connect=2, read=1, backoff_factor=0.2,
            status_forcelist=(502, 503, 504),
            allowed_methods=frozenset(["GET"]), raise_on_status=False,
        ))

    def _build_session(self, retry) -> requests.Session:
        s = requests.Session()
        s.headers["User-Agent"] = self._cfg.user_agent
        s.mount("http://", HTTPAdapter(
            pool_maxsize=16, max_retries=retry if retry is not None else 0,
        ))
        return s

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "")
        query_string = environ.get("QUERY_STRING", "")
        client = (
            f'{environ.get("REMOTE_ADDR", "?")}|'
            f'{environ.get("HTTP_USER_AGENT", "?")}'
        )
        started = time.monotonic()

        if path == "/metrics":
            return self._respond(
                start_response, 200, self._metrics.render().encode(),
                "text/plain; version=0.0.4",
            )
        if path == "/health":
            return self._respond(
                start_response, 200, b'{"status":"ok"}', "application/json"
            )

        # The mirror and upstream URLs are built as f"{base}{path}". A request
        # target that does not start with "/" -- `GET @10.0.0.5:8080/x`, or
        # `%40...`, which PATH_INFO arrives unquoted -- turned the configured
        # base into userinfo and fetched from a host the CLIENT chose, returning
        # its body: a full-read SSRF for anything on the tailnet. With a leading
        # "/", base + path can only ever extend the path.
        if not path.startswith("/"):
            self._metrics.incr("requests", shape="rejected", route="bad_path")
            return self._respond(
                start_response, 400, b'{"error":"bad request path"}',
                "application/json",
            )

        params = parse_qs(query_string, keep_blank_values=True)
        shape = classify(path, params)
        if shape is Shape.SEARCH:
            status, body, route = self._dispatch_by_deadline(
                shape, path, query_string, params,
                self._budget_for(environ.get("HTTP_USER_AGENT", "")),
            )
        else:
            # NOT deadlined. Mirror requests are a local hop, already bounded
            # by MIRROR_*_TIMEOUT, and Seekr's sync sends paginated browses
            # here that can legitimately take longer than beets' 10s. Their
            # upstream fallback is bounded inside Upstream.
            status, body, route = self._dispatch(shape, path, query_string, params)

        self._metrics.incr("requests", shape=shape.value, route=route)
        log.info(
            "client=%s shape=%s route=%s status=%s ms=%d path=%s%s",
            client, shape.value, route, status,
            int((time.monotonic() - started) * 1000), path,
            # An unrecognised shape is only diagnosable with its parameters.
            f" qs={query_string[:200]}" if shape is Shape.UNKNOWN else "",
        )
        return self._respond(start_response, status, body, "application/json")

    def _budget_for(self, user_agent: str) -> dict:
        """The upstream budget for this client, as kwargs for Upstream.search.

        Empty (the configured default) unless the client is known to wait
        indefinitely -- see Config.patient_clients.
        """
        ua = user_agent.lower()
        if any(ua.startswith(p) for p in self._cfg.patient_clients):
            return {
                "timeout": self._cfg.patient_timeout,
                "read_timeout": self._cfg.patient_read_timeout,
            }
        return {}

    def _dispatch_by_deadline(self, shape, path, query_string, params, budget):
        """_dispatch, but the caller gets an answer by the deadline no matter what.

        The work runs on its own thread, and this thread stops waiting for it at
        the deadline. The waits inside are bounded too (see forwarder/upstream.py)
        so an abandoned worker does finish. But the client's reply does not
        depend on every one of them being right.

        An abandoned search that later succeeds is still cached, so beets'
        retry of it is served locally.
        """
        result = {}

        def work():
            try:
                result["r"] = self._dispatch(shape, path, query_string, params, budget)
            except Exception:
                log.exception("dispatch failed shape=%s path=%s", shape.value, path)
                result["r"] = (502, b'{"error":"forwarder error"}', "error")

        worker = threading.Thread(target=work, name="mbf-dispatch", daemon=True)
        worker.start()
        worker.join(budget.get("timeout", self._cfg.request_timeout))
        if worker.is_alive():
            self._metrics.incr("request_timeout", shape=shape.value)
            return 504, b'{"error":"upstream timed out"}', "timeout"
        return result["r"]

    def _dispatch(self, shape, path, query_string, params, budget=None):
        if shape is Shape.SEARCH:
            return self._search(path, query_string, params, budget or {})
        # LOOKUP, BROWSE and UNKNOWN all go to the mirror. Sending an
        # unrecognised shape there makes a wrong guess visible as an error
        # rather than silently generating upstream traffic.
        if shape is Shape.UNKNOWN:
            return self._mirror_get(path, query_string)
        # Lookups and browses are cached in memory; see forwarder/lookup_cache.py.
        key = lookup_key(path, query_string)
        body = self._lookups.get(key)
        if body is not None:
            return 200, body, "lookup_cache"
        status, body, route = self._mirror_get(path, query_string)
        if status == 200:
            self._lookups.put(key, body)
        return status, body, route

    def _search(self, path, query_string, params, budget):
        fallback = ""
        if entity(path) in self._cfg.local_search_entities:
            outcome, body = self._local_search(path, query_string)
            self._metrics.incr("local_search", outcome=outcome)
            if outcome == "hit":
                return 200, body, "local"
            if outcome == "empty" and not self._cfg.local_search_empty_upstream:
                return 200, body, "local_empty"
            # The route says WHY this search left the mirror. A deployment that
            # quietly sends most of its searches upstream must be visible.
            fallback = f"_after_local_{outcome}"

        status, body, route = self._search_upstream(path, query_string, params, budget)
        return status, body, route + fallback

    def _local_search(self, path, query_string):
        """Ask the mirror, whose Solr holds a few-days-old copy of the indexes.

        Returns (outcome, body): "hit", "empty" (zero results -- possibly
        added since the indexes were built) or "error". Only a JSON body with an
        integer count above zero is a hit. Local answers are never cached: they
        are free, and every index refresh would make a cached one stale.
        """
        try:
            resp = self._local.get(
                f"{self._cfg.mirror_url}{path}", params=query_string,
                timeout=(MIRROR_CONNECT_TIMEOUT, self._cfg.local_search_timeout),
            )
        except requests.RequestException:
            return "error", None
        if resp.status_code != 200:
            return "error", None
        try:
            count = json.loads(resp.content).get("count")
        except Exception:
            return "error", None
        if type(count) is not int:
            return "error", None
        return ("hit" if count > 0 else "empty"), resp.content

    def _search_upstream(self, path, query_string, params, budget):
        key = cache_key(path, params)
        try:
            cached = self._cache.get(key)
        except Exception:
            self._metrics.incr("cache_error")
            cached = None
        if cached is not None:
            return 200, cached, "cache"

        status, body = self._upstream.search(path, query_string, **budget)
        # ONLY 200s are cached. musicbrainz.org's "server busy" body is valid
        # JSON with no `count` field, so count_hits scores it 1 and it would be
        # stored as a POSITIVE entry for seven days if this check were relaxed.
        if status == 200:
            try:
                self._cache.put(key, body, count_hits(body))
            except Exception:
                self._metrics.incr("cache_error")
        return status, body, "upstream"

    def _mirror_get(self, path, query_string):
        """Serve from the mirror, or fall back upstream. Returns the route too.

        The route MUST distinguish the fallback. Reporting "mirror" for a request
        that actually went upstream is the exact invisible degradation this
        service exists to make visible: the deployment could run for months on
        the fallback path with every log line claiming the mirror served it.
        """
        url = f"{self._cfg.mirror_url}{path}"
        try:
            resp = self._mirror.get(
                url, params=query_string,
                timeout=(MIRROR_CONNECT_TIMEOUT, MIRROR_READ_TIMEOUT),
            )
            return resp.status_code, resp.content, "mirror"
        except requests.RequestException:
            # Mirror down: fall back upstream. A mirror outage turns ~10 free
            # lookups per album into upstream requests, so this MUST go through
            # the metered path, never straight out.
            self._metrics.incr("mirror_unreachable")
            status, body = self._upstream.search(path, query_string)
            return status, body, "mirror_fallback"

    @staticmethod
    def _respond(start_response, status, body, content_type):
        start_response(f"{status} {_REASON.get(status, 'OK')}", [
            ("Content-Type", content_type),
            ("Content-Length", str(len(body))),
        ])
        return [body]


class _ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True
    # socketserver's default listen backlog is 5; a burst past that has its SYN
    # dropped and the client waits out a 1s+ retransmit.
    request_queue_size = 128

    def handle_error(self, request, client_address):
        # A client that went quiet past client_socket_timeout is routine, not
        # a traceback.
        if isinstance(sys.exc_info()[1], TimeoutError):
            log.info("client=%s idle past socket timeout; closed", client_address[0])
            return
        super().handle_error(request, client_address)


def build_server(cfg: Config, app) -> _ThreadingWSGIServer:
    class _Handler(WSGIRequestHandler):
        # StreamRequestHandler applies this to the accepted socket, so a client
        # that connects and then says nothing, or stops reading, cannot hold a
        # server thread forever.
        timeout = cfg.client_socket_timeout

        def log_message(self, *args):
            # Forwarder.__call__ already logs every request, with shape, route
            # and timing. This line duplicated each one: ~900k extra lines per
            # fortnight on the mirror box.
            pass

    return make_server(
        cfg.listen_host, cfg.listen_port, app,
        server_class=_ThreadingWSGIServer, handler_class=_Handler,
    )


PRUNE_INTERVAL = 3600


def start_pruner(cache, interval: float = PRUNE_INTERVAL, stop=None) -> threading.Thread:
    """Prune the search cache now, then every `interval` seconds.

    SearchCache.prune() existed but nothing called it: on the mirror box on
    2026-09-18 the cache held 27,853 rows / 393 MB, 44% of them expired and
    never removed. Freed pages are reused by later inserts, so the file stops
    growing without needing a VACUUM.
    """
    def prune():
        log.info("cache prune removed=%d", cache.prune())

    return _every(interval, prune, "mbf-prune", stop)


STUCK_CHECK_INTERVAL = 15


def start_stuck_watch(upstream, interval: float = STUCK_CHECK_INTERVAL,
                      stop=None) -> threading.Thread:
    """Log the stack of any upstream fetch stuck in flight (Upstream.check_stuck)."""
    return _every(interval, upstream.check_stuck, "mbf-stuck-watch", stop)


def _every(interval, fn, name, stop=None) -> threading.Thread:
    """Run fn now, then every `interval` seconds, on a daemon thread. A failure
    is logged and the loop carries on."""
    stop = stop or threading.Event()

    def loop():
        while True:
            try:
                fn()
            except Exception:
                log.exception("%s failed", name)
            if stop.wait(interval):
                return

    t = threading.Thread(target=loop, name=name, daemon=True)
    t.start()
    return t


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    cfg = Config.from_env()
    metrics = Metrics()
    cache = SearchCache(cfg.cache_path, cfg.cache_ttl_positive, cfg.cache_ttl_negative)
    upstream = Upstream(cfg, metrics)
    app = Forwarder(cfg, cache, upstream, metrics)
    start_pruner(cache)
    start_stuck_watch(upstream)
    log.info(
        "forwarder listening on %s:%s mirror=%s lanes=%d rate=%.2f/s "
        "request_timeout=%.1fs",
        cfg.listen_host, cfg.listen_port, cfg.mirror_url,
        cfg.lane_count, cfg.global_rate, cfg.request_timeout,
    )
    with build_server(cfg, app) as httpd:
        httpd.serve_forever()


if __name__ == "__main__":
    main()
