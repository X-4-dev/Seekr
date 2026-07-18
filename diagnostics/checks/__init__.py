"""
Check framework for the seekr-diag sweeps (db / files / doctor).

A check is a named function taking a context mapping and returning a
CheckResult — build one with the ok / warn / fail / skip helpers. Checks
register into a Registry with role tags; Registry.run filters by role,
converts an exception inside any check into a FAIL (one broken probe never
aborts the sweep), and preserves registration order. exit_code is non-zero
iff any FAIL — WARN stays 0 so a cron wrapper only pages on real trouble.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Callable, Iterable, Mapping, Optional, Sequence

ROLES = ("server", "agent")

OK = "OK"
WARN = "WARN"
FAIL = "FAIL"
SKIP = "SKIP"


@dataclass
class CheckResult:
    name: str
    status: str
    summary: str
    details: list[str] = field(default_factory=list)


def ok(summary: str, details: Optional[Iterable[str]] = None) -> CheckResult:
    return CheckResult("", OK, summary, list(details or []))


def warn(summary: str, details: Optional[Iterable[str]] = None) -> CheckResult:
    return CheckResult("", WARN, summary, list(details or []))


def fail(summary: str, details: Optional[Iterable[str]] = None) -> CheckResult:
    return CheckResult("", FAIL, summary, list(details or []))


def skip(summary: str, details: Optional[Iterable[str]] = None) -> CheckResult:
    return CheckResult("", SKIP, summary, list(details or []))


@dataclass
class _Check:
    name: str
    roles: tuple[str, ...]
    fn: Callable[[Mapping], CheckResult]


class Registry:
    """Ordered collection of checks for one sweep."""

    def __init__(self) -> None:
        self._checks: list[_Check] = []

    def check(self, name: str, roles: Sequence[str] = ROLES):
        """Decorator: register `fn` as a check named `name` for `roles`."""

        def decorator(fn: Callable[[Mapping], CheckResult]):
            self._checks.append(_Check(name, tuple(roles), fn))
            return fn

        return decorator

    def run(self, role: Optional[str], ctx: Mapping) -> list[CheckResult]:
        """Run every check applicable to `role` (None = all), in order."""
        results: list[CheckResult] = []
        for check in self._checks:
            if role is not None and role not in check.roles:
                continue
            try:
                result = check.fn(ctx)
            except Exception as exc:  # one broken probe must not end the sweep
                result = fail(f"{type(exc).__name__}: {exc}")
            result.name = check.name
            results.append(result)
        return results


def exit_code(results: Iterable[CheckResult]) -> int:
    return 1 if any(r.status == FAIL for r in results) else 0


def render_json(results: Iterable[CheckResult]) -> str:
    return json.dumps(
        [{"name": r.name, "status": r.status, "summary": r.summary,
          "details": r.details}
         for r in results],
        indent=2,
    )


def render_text(results: Iterable[CheckResult]) -> str:
    lines = []
    for r in results:
        lines.append(f"[{r.status:>4}] {r.name}: {r.summary}")
        for detail in r.details:
            lines.append(f"       - {detail}")
    return "\n".join(lines)


def sweep_main(registry: Registry, argv: Optional[list[str]], prog: str,
               description: str,
               ctx_factory: Optional[Callable[[], Mapping]] = None) -> int:
    """Shared argparse main for a sweep module: --json output, role from
    SEEKR_DIAG_ROLE, exit 1 iff any FAIL."""
    import argparse
    import os

    ap = argparse.ArgumentParser(prog=prog, description=description)
    ap.add_argument("--json", action="store_true",
                    help="machine-readable JSON output")
    args = ap.parse_args(argv)

    role = os.environ.get("SEEKR_DIAG_ROLE") or None
    ctx = ctx_factory() if ctx_factory else {}
    try:
        results = registry.run(role=role, ctx=ctx)
    finally:
        close_ctx(ctx)
    print(render_json(results) if args.json else render_text(results))
    return exit_code(results)


def close_ctx(ctx: Mapping) -> None:
    """Release any closeable resource a ctx_factory opened (today: the db
    sweep's read-only connection — leaving it open keeps the file locked
    on Windows)."""
    conn = ctx.get("conn") if hasattr(ctx, "get") else None
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
