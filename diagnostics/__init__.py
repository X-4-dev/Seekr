"""
Diagnostics for seekr — shipped in both Docker images behind the `seekr-diag`
umbrella command (``docker exec seekr seekr-diag <subcommand>``), and equally
runnable from a host checkout (``python -m diagnostics.cli <subcommand>``).

  - diagnose_albums.py     — why a multi-source album merge failed (needs the DB)
  - diagnose_resolution.py — collection folders the scan resolves to the wrong
                             artist / can't match (needs the DB or, on the
                             collection agent, the server HTTP API + library)
  - diagnose_proxy.py      — raw proxy stickiness / rotation / idle behaviour
  - diagnose_sync.py       — reproduce a real sync's HTTP through the proxy
  - checks/                — the check framework plus the `db`, `files`, and
                             `doctor` sweeps

cli.py is the dispatcher: it forwards argv to each script's own argparse main,
filters the visible commands by SEEKR_DIAG_ROLE (server / agent / unset =
everything), and exits 2 with a pointer when a command can't run in this role.

One-shot operational tools (dedupe_albums, backfill_similar,
import_listenbrainz) live in tools/, not here — they change state rather than
diagnose. `seekr-diag dedupe` dispatches into tools.dedupe_albums because that
one needs the DB file and therefore ships in the server image.

Each diagnose_* script remains directly runnable (``python
diagnostics/diagnose_*.py``); the ones that import seekr's own modules add the
repo root to sys.path themselves so they resolve from any working directory.
"""
