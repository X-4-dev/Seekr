#!/usr/bin/env python3
"""Does slskd report responses that Soularr's harvest then fails to fetch?

Observed live 2026-09-02 on this stack:

    Search returned 0 results (final state: 'Completed, ResponseLimitReached',
    waited 6.0s): Nirvana Nevermind
    Removed album 888034 from Seekr wanted list

'ResponseLimitReached' with ZERO results is self-contradictory -- the limit
cannot be reached by nothing -- and Nevermind is among the most widely shared
albums on Soulseek. This asks slskd directly, with Soularr's own parameters,
whether responseCount is non-zero while search_responses() is still empty, and
for how long.

Run INSIDE a soularr container:
    docker compose cp e2e-harness/probe_search_response_race.py soularr2:/tmp/
    docker compose exec -T -e PYTHONPATH=/app:/tmp soularr2 \
        python /tmp/probe_search_response_race.py "Nirvana Nevermind"
"""
import configparser
import sys
import time

import soularr


def main(argv):
    query = argv[1] if len(argv) > 1 else "Nirvana Nevermind"

    cfg = configparser.RawConfigParser()
    cfg.read("/data/config.ini", encoding="utf-8")
    soularr.config = cfg
    soularr.slskd_host_url = cfg.get("Slskd", "host_url")
    soularr.slskd_api_key = cfg.get("Slskd", "api_key")
    soularr.slskd_url_base = cfg.get("Slskd", "url_base", fallback="/")
    # soularr.slskd is a thread-aware proxy configured once at startup, not a
    # constructor. A per-call timeout would be discarded by the adapter, so the
    # constructor is the only place it can be set.
    soularr.slskd.configure(
        host=soularr.slskd_host_url, api_key=soularr.slskd_api_key,
        url_base=soularr.slskd_url_base, timeout=30,
    )

    timeout = cfg.getint("Search Settings", "search_timeout", fallback=15000)
    min_speed = cfg.getint("Search Settings", "minimum_peer_upload_speed", fallback=0)
    max_queue = cfg.getint("Search Settings", "maximum_peer_queue", fallback=50)
    print(f"query={query!r} searchTimeout={timeout} "
          f"minimumPeerUploadSpeed={min_speed} maximumPeerQueueLength={max_queue}")

    search = soularr.slskd.searches.search_text(
        searchText=query, searchTimeout=timeout, fileLimit=10000,
        filterResponses=True, maximumPeerQueueLength=max_queue,
        minimumPeerUploadSpeed=min_speed, minimumResponseFileCount=1,
        responseLimit=100,
    )
    sid = search["id"]
    started = time.time()
    print(f"\n{'t':>6}  {'state':<34} {'responseCount':>13}  {'fetched':>7}")
    terminal_at = None
    try:
        # Poll well past the point Soularr would have concluded, so the gap
        # between "slskd says N" and "the endpoint yields N" is visible.
        while time.time() - started < 45:
            try:
                st = soularr.slskd.searches.state(sid, False)
                state, count = st.get("state", "?"), st.get("responseCount", 0)
            except Exception as ex:
                state, count = f"state-read-failed: {ex}", -1
            try:
                fetched = len(soularr.slskd.searches.search_responses(sid))
            except Exception:
                fetched = -1
            t = time.time() - started
            print(f"{t:6.1f}  {state:<34} {count:>13}  {fetched:>7}")
            if "Completed" in str(state):
                if terminal_at is None:
                    terminal_at = t
                    print(f"        ^ terminal. Soularr harvests HERE, then gives the "
                          f"payload one 1s poll before concluding.")
                # Keep watching for another 12s past terminal.
                if t - terminal_at > 12:
                    break
            time.sleep(1)
    finally:
        try:
            soularr.slskd.searches.delete(sid)
        except Exception:
            pass

    print("\nRead the table: any row where responseCount > 0 and fetched == 0 is a")
    print("moment Soularr would record a CONFIRMED MISS and un-want the album.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
