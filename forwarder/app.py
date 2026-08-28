"""forwarder/app.py - WSGI dispatch and the server entry point.

Routes by request SHAPE (see forwarder/router.py):

  lookup / browse  -> the local mirror
  search           -> cache, then the metered upstream leg
  anything else    -> the mirror, and counted

Control endpoints (/metrics, /health) live outside /ws/2/ so they can never
collide with a proxied request.
"""

from __future__ import annotations

import logging
import time
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs
from wsgiref.simple_server import WSGIServer, make_server

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from forwarder.cache import SearchCache, count_hits
from forwarder.config import Config
from forwarder.metrics import Metrics
from forwarder.router import Shape, cache_key, classify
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
}


class Forwarder:
    def __init__(self, cfg, cache, upstream, metrics, mirror_session=None) -> None:
        self._cfg = cfg
        self._cache = cache
        self._upstream = upstream
        self._metrics = metrics
        self._mirror = mirror_session or self._build_mirror_session()

    def _build_mirror_session(self) -> requests.Session:
        # Local hop, so a bigger pool and a SMALL retry budget -- not the lane
        # policy. Two quick retries absorb a mirror container restart; without
        # them a momentary blip sends every lookup upstream, and a mirror outage
        # multiplies upstream traffic ~11x (see _mirror_get). Cheap insurance
        # against the loudest failure mode this service has.
        s = requests.Session()
        s.headers["User-Agent"] = self._cfg.user_agent
        retry = Retry(
            total=2, connect=2, read=1, backoff_factor=0.2,
            status_forcelist=(502, 503, 504),
            allowed_methods=frozenset(["GET"]), raise_on_status=False,
        )
        s.mount("http://", HTTPAdapter(pool_maxsize=16, max_retries=retry))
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

        params = parse_qs(query_string, keep_blank_values=True)
        shape = classify(path, params)
        status, body, route = self._dispatch(shape, path, query_string, params)

        self._metrics.incr("requests", shape=shape.value, route=route)
        log.info(
            "client=%s shape=%s route=%s status=%s ms=%d path=%s",
            client, shape.value, route, status,
            int((time.monotonic() - started) * 1000), path,
        )
        return self._respond(start_response, status, body, "application/json")

    def _dispatch(self, shape, path, query_string, params):
        if shape is Shape.SEARCH:
            return self._search(path, query_string, params)
        # LOOKUP, BROWSE and UNKNOWN all go to the mirror. Sending an
        # unrecognised shape there makes a wrong guess visible as an error
        # rather than silently generating upstream traffic.
        return self._mirror_get(path, query_string)

    def _search(self, path, query_string, params):
        key = cache_key(path, params)
        try:
            cached = self._cache.get(key)
        except Exception:
            self._metrics.incr("cache_error")
            cached = None
        if cached is not None:
            return 200, cached, "cache"

        status, body = self._upstream.search(path, query_string)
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


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    cfg = Config.from_env()
    metrics = Metrics()
    cache = SearchCache(cfg.cache_path, cfg.cache_ttl_positive, cfg.cache_ttl_negative)
    upstream = Upstream(cfg, metrics)
    app = Forwarder(cfg, cache, upstream, metrics)
    log.info(
        "forwarder listening on %s:%s mirror=%s lanes=%d rate=%.2f/s",
        cfg.listen_host, cfg.listen_port, cfg.mirror_url,
        cfg.lane_count, cfg.global_rate,
    )
    with make_server(
        cfg.listen_host, cfg.listen_port, app, server_class=_ThreadingWSGIServer
    ) as httpd:
        httpd.serve_forever()


if __name__ == "__main__":
    main()
