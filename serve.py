"""Container entry point: run seekr on the private port, plus the public one.

`uvicorn main:app` can only listen on one port. When SEEKR_PUBLIC_PORT is set,
this binds a second socket and hands both to the SAME uvicorn server: one
process, one lifespan, one in-process write lock (the single-worker model the
Dockerfile documents). main.py tells the two apart by the local port a
connection was accepted on (webauth.is_public_listener) and lets only
webauth.PUBLIC_LISTENER_ROLES sessions through on the public one.

  8000               private listener: the tailnet, Soularr, collection agents.
                     Full surface, API key honoured -- keep it off the internet.
  SEEKR_PUBLIC_PORT  public listener: point the internet-facing proxy (Caddy)
                     here and ONLY here.

With SEEKR_PUBLIC_PORT unset this serves what `uvicorn main:app --host 0.0.0.0
--port 8000 --workers 1 --access-log --log-level info` did, with one difference:
the uvicorn CLI also read UVICORN_* environment variables (UVICORN_HOST,
UVICORN_TIMEOUT_KEEP_ALIVE, ...) and this does not, so any that are set are
named in a startup warning rather than silently dropped.
"""

from __future__ import annotations

import logging
import os
import sys

import uvicorn
from uvicorn.config import STARTUP_FAILURE

from webauth import PUBLIC_LISTENER_ROLES, public_port_from_env

HOST = "0.0.0.0"
PRIVATE_PORT = 8000


def main() -> None:
    try:
        public_port = public_port_from_env()
    except ValueError as exc:
        sys.exit(f"REFUSING TO START: {exc}")
    if public_port == PRIVATE_PORT:
        sys.exit(
            f"REFUSING TO START: SEEKR_PUBLIC_PORT must differ from the "
            f"private port {PRIVATE_PORT} -- one port can't be both.")

    config = uvicorn.Config(
        "main:app", host=HOST, port=PRIVATE_PORT, workers=1,
        access_log=True, log_level="info",
    )
    log = logging.getLogger("uvicorn.error")
    ignored = sorted(k for k in os.environ if k.startswith("UVICORN_"))
    if ignored:
        log.warning("ignoring %s: serve.py configures uvicorn itself",
                    ", ".join(ignored))
    server = uvicorn.Server(config)
    sockets = [config.bind_socket()]
    if public_port is not None:
        # A Config only to bind the second socket. log_config=None: building
        # one otherwise re-runs uvicorn's logging dictConfig over the first's.
        sockets.append(uvicorn.Config(
            "main:app", host=HOST, port=public_port,
            log_config=None).bind_socket())
        log.info(
            "public listener on port %d: sessions for %s only, no API key",
            public_port, ", ".join(sorted(PUBLIC_LISTENER_ROLES)))
    try:
        server.run(sockets=sockets)
    except KeyboardInterrupt:
        pass
    # What uvicorn.run() does after the server returns: a server that never
    # finished starting (failed lifespan, on uvicorn versions where startup
    # returns rather than exiting) must not exit 0.
    if not server.started:
        sys.exit(STARTUP_FAILURE)


if __name__ == "__main__":
    main()
