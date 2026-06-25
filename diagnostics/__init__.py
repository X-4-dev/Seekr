"""
Standalone diagnostics for seekr — dev/ops tools, not part of the runtime
image (the Dockerfile deliberately does not copy this package).

  - diagnose_albums.py     — why a multi-source album merge failed (needs the DB)
  - diagnose_resolution.py — collection folders the scan resolves to the wrong
                             artist / can't match (needs the DB + library)
  - diagnose_proxy.py      — raw proxy stickiness / rotation / idle behaviour
  - diagnose_sync.py       — reproduce a real sync's HTTP through the proxy

Each script is runnable directly (``python diagnostics/diagnose_*.py``); the
two that import seekr's own modules add the repo root to sys.path themselves
so they resolve when launched from any working directory.
"""
