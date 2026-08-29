"""
Ask the running daemon to force an import (`docker exec -it soularr force-import`).

This is a TRIGGER, not a doer — the deliberate difference from soularr.review,
which runs `beet import` in its own process. Every beets invocation serialises on
beets_import._beets_lock, which is a threading.Lock and therefore in-process
only: a second process running beets alongside the daemon races it on the single
SQLite library and fails with "database is locked". So this writes the same
control command the API's POST /api/import writes, and the daemon does the work.
"""
import os
import sys
import time
import json
import argparse

import soularr

VAR_DIR_DEFAULT = "/data"


def trigger(var_dir):
    """Write the `import` control command. True on success, False otherwise."""
    return soularr.write_control(os.path.join(var_dir, "control.json"), "import")


def read_state(var_dir):
    """The daemon's force_import status block, or None if it has not reported."""
    try:
        with open(os.path.join(var_dir, "status.json"), encoding="utf-8") as f:
            return json.load(f).get("force_import")
    except (OSError, ValueError):
        return None


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Ask the Soularr daemon to force an import now.")
    parser.add_argument("--var-dir", default=VAR_DIR_DEFAULT,
                        help="Soularr's var directory (default /data)")
    parser.add_argument("--wait", action="store_true",
                        help="poll status.json until the pass finishes")
    args = parser.parse_args(argv)
    # Without this the control command lands in /data while a daemon launched with
    # `--var-dir /config` reads /config -- and the operator is told it was queued.
    adopted = soularr.adopt_daemon_dirs(
        args, argv=sys.argv[1:] if argv is None else argv)
    if adopted:
        print("Following the daemon's var dir, recorded at container start: "
              + adopted[0][2])
    if not trigger(args.var_dir):
        print(f"Could not write the control command to {args.var_dir}.",
              file=sys.stderr)
        return 1
    print("Force import queued. The daemon stops admitting new albums, waits "
          "for in-flight transfers to finish, then imports.")
    if not args.wait:
        return 0
    while True:
        state = read_state(args.var_dir)
        if state is None:
            print("No daemon status yet; is it running in daemon mode?")
            return 1
        if state.get("state") == "idle" and state.get("last_result"):
            r = state["last_result"]
            print(f"Done: {r.get('imported', 0)} imported, "
                  f"{r.get('parked', 0)} parked, "
                  f"{r.get('duplicates', 0)} already in the library, "
                  f"{r.get('failed', 0)} failed.")
            return 0
        print(f"  {state.get('state')}: "
              f"{state.get('sweep_done', 0)}/{state.get('sweep_total', 0)} folders")
        time.sleep(5)


if __name__ == "__main__":
    sys.exit(main())
