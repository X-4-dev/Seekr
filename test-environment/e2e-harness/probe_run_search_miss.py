#!/usr/bin/env python3
"""Call the DEPLOYED _run_search repeatedly and see how often it reports a miss.

probe_search_response_race showed slskd reporting responseCount=100 while
search_responses() still returns 0, for about a second after the search goes
terminal. _run_search has a settle loop meant to cover exactly that. This asks
whether it actually does, on a query whose answer is not in doubt.

`expected` (the responseCount the settle loop is driven by) is captured by
wrapping the state call, because that is the value which decides whether the
settle loop runs at all.

Run INSIDE a soularr container:
    docker compose exec -T -e PYTHONPATH=/app:/tmp soularr \
        python /tmp/probe_miss.py "Daft Punk Homework" 5
"""
import configparser
import sys
import time

import soularr


def main(argv):
    query = argv[1] if len(argv) > 1 else "Daft Punk Homework"
    runs = int(argv[2]) if len(argv) > 2 else 5

    cfg = configparser.RawConfigParser()
    cfg.read("/data/config.ini", encoding="utf-8")
    soularr.config = cfg
    soularr.slskd_host_url = cfg.get("Slskd", "host_url")
    soularr.slskd_api_key = cfg.get("Slskd", "api_key")
    soularr.slskd_url_base = cfg.get("Slskd", "url_base", fallback="/")
    soularr.slskd.configure(
        host=soularr.slskd_host_url, api_key=soularr.slskd_api_key,
        url_base=soularr.slskd_url_base, timeout=30)
    soularr.delete_searches = True
    timeout = cfg.getint("Search Settings", "search_timeout", fallback=15000)

    # Capture the LAST state payload each run: its responseCount is `expected`,
    # and `expected` is what decides whether the settle loop runs at all.
    real_state = soularr.slskd.searches.state
    seen = {}

    def spy_state(sid, include_responses=False):
        st = real_state(sid, include_responses)
        if isinstance(st, dict):
            seen["last"] = st
        return st

    misses = 0
    for i in range(1, runs + 1):
        seen.clear()
        started = time.time()
        try:
            soularr.slskd.searches.state = spy_state
            results = soularr._run_search(query, search_timeout=timeout)
        except Exception as ex:
            print(f"run {i}: DISRUPTED ({type(ex).__name__}: {ex})")
            continue
        finally:
            soularr.slskd.searches.state = real_state
        st = seen.get("last", {})
        n = 0 if results is None else len(results)
        verdict = "MISS -> album would be UN-WANTED" if not n else f"{n} responses"
        if not n:
            misses += 1
        print(f"run {i}: {verdict:<38} "
              f"state={st.get('state','?'):<32} "
              f"responseCount(expected)={st.get('responseCount','?'):>4} "
              f"({time.time()-started:.1f}s)")
        time.sleep(3)

    print(f"\n{misses}/{runs} runs reported a confirmed miss for a query whose "
          f"answer is not in doubt.")
    print("Every miss with responseCount > 0 is slskd saying peers answered while")
    print("Soularr recorded 'nobody has this' and removed the album from wanted.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
