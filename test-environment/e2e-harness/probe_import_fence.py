#!/usr/bin/env python3
"""Drive the REAL import seam, in the real container, against the real Seekr.

The seam is `claims.may_import(album_id)`, called at the top of
`importer.process_completed_album` -- the irreversible act. This asks it the
three questions a restarting stack actually faces, over the network, with no
mocks: the module state is reset first, which is exactly what a restart does.

Why this rather than waiting for a natural mid-import moment: imports complete
in seconds once a download lands, so catching one in flight is luck. The
scenario is constructed instead, the same way the expiry probe backdates a
lease -- but every component below is the deployed one.

Run INSIDE the soularr container:
    docker compose cp e2e-harness/probe_import_fence.py soularr:/tmp/
    docker compose exec -T -e PYTHONPATH=/app:/tmp soularr \
        python /tmp/probe_import_fence.py <held_by_other> <free_wanted> <unwanted>
"""
import sys

import soularr
from soularr import claims


def main(argv):
    held_by_other, free_wanted, unwanted = (int(x) for x in argv[1:4])
    # The three settings the seam needs, read from the DEPLOYED config.ini --
    # the same file the daemon in this container is running on. Not
    # load_settings(), which also wants the var-dir paths the argv parser
    # normally supplies and would make this script re-implement startup.
    #
    # RawConfigParser: the slskd api_key contains a '%', which the interpolating
    # parser reads as a substitution and raises on.
    import configparser
    cfg = configparser.RawConfigParser()
    cfg.read("/data/config.ini", encoding="utf-8")
    soularr.seekr_host_url = cfg.get("Seekr", "host_url")
    soularr.seekr_api_key = cfg.get("Seekr", "api_key")
    soularr.worker_name = (cfg.get("Seekr", "worker_name", fallback="").strip()
                           or __import__("socket").gethostname())

    fails = []

    def check(what, got, want):
        if got == want:
            print(f"  ok    {what} -> {got}")
        else:
            print(f"  FAIL  {what} -> {got}, expected {want}")
            fails.append(what)

    print(f"worker_name={soularr.worker_name}  seekr={soularr.seekr_host_url}")

    # A RESTART, exactly: reset() clears _held AND _abandoned, so nothing is
    # held and nothing is marked abandoned. This is the state in which the old
    # fence (`not is_abandoned`) said yes to everything.
    claims.reset()

    print("\n1. an album ANOTHER stack holds")
    check(f"may_import({held_by_other})", claims.may_import(held_by_other), False)
    check("  and it was not taken into _held", held_by_other in claims.held(), False)

    print("\n2. an album that is wanted and unclaimed")
    check(f"may_import({free_wanted})", claims.may_import(free_wanted), True)
    check("  and it is now held, so the heartbeat renews it",
          free_wanted in claims.held(), True)

    print("\n3. an album that has left the wanted list")
    # Another stack already delivered it; importing our copy files a duplicate.
    check(f"may_import({unwanted})", claims.may_import(unwanted), False)

    print("\n4. an album this worker already holds needs no network call")
    claims.reset()
    claims.track([free_wanted])
    original = soularr.resume_claims_remote

    def _explode(ids):
        raise AssertionError("asked Seekr about an album it already holds")

    soularr.resume_claims_remote = _explode
    try:
        check(f"may_import({free_wanted}) while held",
              claims.may_import(free_wanted), True)
    finally:
        soularr.resume_claims_remote = original

    print("\n5. an album a renew already reported lost is refused without asking")
    claims.reset()
    claims._abandon([free_wanted])
    soularr.resume_claims_remote = _explode
    try:
        check(f"may_import({free_wanted}) while abandoned",
              claims.may_import(free_wanted), False)
    finally:
        soularr.resume_claims_remote = original

    # Leave nothing leased behind.
    claims.reset()
    try:
        soularr.release_claims_remote([free_wanted])
    except Exception:
        pass

    print()
    if fails:
        print(f"{len(fails)} CHECK(S) FAILED")
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
