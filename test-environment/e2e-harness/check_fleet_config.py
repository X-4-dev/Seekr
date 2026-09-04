#!/usr/bin/env python3
"""Static check: no two download stacks share anything they must not.

Every constraint here is one this codebase can only otherwise discover by
watching two stacks fight over a resource in production. Two stacks sharing a
Soulseek account do not run slowly, they FLAP -- Soulseek permits one live
session per username, so each login disconnects the other. Two stacks sharing a
download directory import each other's half-finished albums. Two stacks sharing
a worker_name renew and release each other's claims, so each keeps losing
albums it is still downloading.

Static, host-side, no containers: it must be runnable BEFORE bringing a new
stack up, because every failure it catches is cheap now and expensive later.

Run:  ./.venv/Scripts/python.exe test-environment/e2e-harness/check_fleet_config.py
"""
from __future__ import annotations

import configparser
import sys
from contextlib import contextmanager
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent.parent          # test-environment/

# One entry per stack. Adding stack 3 is a line here and nothing else -- the
# spec is explicit that N will rise and that nothing may hardcode 2.
STACKS = [
    {"name": "soularr",  "slskd": "slskd",  "soularr_dir": "soularr",
     "slskd_dir": "slskd",  "media": "media"},
    {"name": "soularr2", "slskd": "slskd2", "soularr_dir": "soularr2",
     "slskd_dir": "slskd2", "media": "media2"},
]

failures: list[str] = []


def fail(msg: str) -> None:
    failures.append(msg)
    print(f"FAIL  {msg}")


def ok(msg: str) -> None:
    print(f"ok    {msg}")


@contextmanager
def checking(msg: str):
    """Print `msg` as an `ok` line only if nothing failed inside the block.

    An unconditional `ok` after a loop that just failed prints a line
    contradicting the failure two lines above it -- "FAIL slskd ... is driven
    by soularr, soularr2" followed by "ok each stack drives its own slskd". A
    reader skimming for `ok` takes the wrong answer away, which is the very
    failure mode this file exists to prevent.
    """
    before = len(failures)
    yield
    if len(failures) == before:
        ok(msg)


def read_ini(path: Path) -> configparser.RawConfigParser:
    # RAW, not ConfigParser: the slskd api_key in soularr/config.ini contains a
    # '%', which the default interpolating parser reads as a substitution and
    # raises on. Soularr's own config_loader has the same requirement.
    cfg = configparser.RawConfigParser()
    cfg.read(path, encoding="utf-8")
    return cfg


def read_yaml(path: Path) -> dict:
    with path.open(encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def check_configs() -> None:
    inis = {st["name"]: read_ini(HERE / f"{st['soularr_dir']}/config.ini")
            for st in STACKS}
    ymls = {st["name"]: read_yaml(HERE / f"{st['slskd_dir']}/slskd.yml")
            for st in STACKS}

    # --- worker_name: set explicitly, and distinct ----------------------
    with checking("each stack has its own explicit worker_name"):
        names: dict[str, list[str]] = {}
        for st in STACKS:
            got = inis[st["name"]].get("Seekr", "worker_name", fallback="").strip()
            if not got:
                fail(f"{st['soularr_dir']}/config.ini has no [Seekr] worker_name. It "
                     f"would fall back to the container hostname, so the fleet "
                     f"identity would depend on a compose field.")
            elif got != st["name"]:
                fail(f"{st['soularr_dir']}/config.ini worker_name is {got!r}, expected "
                     f"{st['name']!r}")
            names.setdefault(got, []).append(st["soularr_dir"])
        for name, where in names.items():
            if name and len(where) > 1:
                fail(f"worker_name {name!r} is shared by {', '.join(where)}: two "
                     f"stacks under one name renew and release each other's claims")

    # --- advertise_url: distinct, or the fan-out collapses --------------
    with checking("each stack advertises its own address"):
        urls: dict[str, list[str]] = {}
        for st in STACKS:
            got = inis[st["name"]].get(
                "Seekr", "advertise_url", fallback="").strip()
            if got:
                urls.setdefault(got, []).append(st["soularr_dir"])
        for url, where in urls.items():
            if len(where) > 1:
                fail(f"advertise_url {url!r} is shared by {', '.join(where)}: "
                     f"Seekr would reach ONE of these stacks twice and the "
                     f"other never, whatever their worker_names say")

    # --- instance_id: THE CLONED var_dir GUARD --------------------------
    #
    # This is the ONLY control for a cloned var_dir, and it has to be static
    # because the runtime rule CANNOT catch it. D9 refuses a check-in that
    # names a row held by a DIFFERENT instance id -- but two stacks sharing an
    # instance id present the SAME one, which from Seekr's side is
    # indistinguishable from the legitimate address change that rule exists to
    # permit. So the row's base_url simply flaps between them on every
    # re-assert, no error is ever raised, and the fan-out reaches whichever
    # stack checked in last.
    #
    # Copying a stack's /data wholesale to seed a new one is exactly how this
    # happens, and it is a natural thing for an operator to do.
    with checking("no two stacks share a fleet instance_id"):
        ids: dict[str, list[str]] = {}
        for st in STACKS:
            path = HERE / st["soularr_dir"] / "instance_id"
            try:
                value = path.read_text(encoding="utf-8").strip()
            except FileNotFoundError:
                # Not yet started, or self-registration is off. Both fine:
                # the id is created on first run.
                continue
            except OSError as exc:
                fail(f"{st['soularr_dir']}/instance_id could not be read: {exc}")
                continue
            if value:
                ids.setdefault(value, []).append(st["soularr_dir"])
        for value, where in ids.items():
            if len(where) > 1:
                fail(f"instance_id {value!r} is shared by {', '.join(where)} -- "
                     f"almost certainly a COPIED var_dir. Seekr reads these as "
                     f"ONE stack that keeps moving, so its base_url flaps "
                     f"between them and D9's collision rule never fires. "
                     f"Delete the duplicate {where[-1]}/instance_id and "
                     f"restart that stack; it will generate its own.")

    # --- Soulseek account: never shared --------------------------------
    # A username set in slskd.yml is a REAL shared-account risk. A username
    # taken from the environment cannot be checked here, so absence is
    # reported as unchecked rather than passing silently.
    users: dict[str, list[str]] = {}
    for st in STACKS:
        u = ((ymls[st["name"]].get("soulseek") or {}).get("username") or "").strip()
        if u:
            users.setdefault(u, []).append(st["slskd_dir"])
        else:
            ok(f"{st['slskd_dir']}/slskd.yml sets no soulseek.username "
               f"(supplied from .env; verify the login in the slskd log)")
    with checking("no Soulseek account is configured on two stacks"):
        for user, where in users.items():
            if len(where) > 1:
                fail(f"Soulseek account {user!r} is configured on "
                     f"{', '.join(where)}: Soulseek allows ONE live session per "
                     f"username, so the two stacks would disconnect each other "
                     f"in a loop")
        if not users:
            # Nothing to compare. Say so rather than claiming a pass.
            fail("no stack declares a Soulseek username in its config; this check "
                 "verified nothing (every account is supplied from .env)")

    # --- media paths: separate on the HOST side ------------------------
    # Container paths are deliberately identical across stacks (/media/...);
    # what must differ is the host tree each is mounted from, which is the
    # compose file's business (check_compose). Here: assert the config points
    # at the container paths the compose file supplies.
    with checking("every stack uses the same container media paths"):
        for st in STACKS:
            ini = inis[st["name"]]
            for sect, key, want in (
                ("Slskd", "download_dir", "/media/slskd_downloads"),
                ("Slskd", "processed_dir", "/media/completed"),
                ("Import", "needs_review_dir", "/media/to_review"),
                ("Import", "duplicates_dir", "/media/duplicates"),
            ):
                got = ini.get(sect, key, fallback="").strip()
                if got != want:
                    fail(f"{st['soularr_dir']}/config.ini [{sect}] {key} is {got!r}, "
                         f"expected {want!r} (the container path is the same on every "
                         f"stack; the HOST tree behind it is what differs)")

    # --- each stack talks to its OWN slskd -----------------------------
    with checking("each stack drives its own slskd"):
        hosts: dict[str, list[str]] = {}
        for st in STACKS:
            got = inis[st["name"]].get("Slskd", "host_url", fallback="").strip()
            want = f"http://{st['slskd']}:5030"
            if got != want:
                fail(f"{st['soularr_dir']}/config.ini [Slskd] host_url is {got!r}, "
                     f"expected {want!r}")
            hosts.setdefault(got, []).append(st["soularr_dir"])
        for host, where in hosts.items():
            if len(where) > 1:
                fail(f"slskd {host} is driven by {', '.join(where)}: two Soularrs on "
                     f"one slskd share an account and a download directory")

    # --- each stack has its OWN slskd API key --------------------------
    # Not a correctness requirement, a DIAGNOSTIC one: with distinct keys a
    # Soularr pointed at the wrong slskd fails loudly with 401 instead of
    # quietly driving its neighbour's downloads.
    with checking("each stack has its own slskd API key"):
        api_keys: dict[str, list[str]] = {}
        for st in STACKS:
            k = inis[st["name"]].get("Slskd", "api_key", fallback="").strip()
            api_keys.setdefault(k, []).append(st["soularr_dir"])
        for key, where in api_keys.items():
            if len(where) > 1:
                fail(f"one slskd API key is used by {', '.join(where)}: a Soularr "
                     f"pointed at the wrong slskd would be accepted rather than 401d")

    # --- every stack talks to the SAME seekr ---------------------------
    with checking("every stack claims from one Seekr"):
        seekrs = {inis[st["name"]].get("Seekr", "host_url", fallback="").strip()
                  for st in STACKS}
        keys = {inis[st["name"]].get("Seekr", "api_key", fallback="").strip()
                for st in STACKS}
        if len(seekrs) != 1:
            fail(f"stacks point at different Seekr instances: {sorted(seekrs)}. There "
                 f"is one broker; a stack pointed elsewhere is not in this fleet.")
        elif len(keys) != 1:
            fail("stacks present different Seekr API keys; there is one shared key (D6)")


def check_compose() -> None:
    compose = read_yaml(HERE / "docker-compose.yml")
    services = compose.get("services") or {}

    missing = [svc for st in STACKS for svc in (st["name"], st["slskd"])
               if svc not in services]
    for svc in missing:
        fail(f"docker-compose.yml has no service {svc!r}")
    if missing:
        return

    # Host-side media trees must be distinct. This is the check a copy-pasted
    # stack most often fails, and its symptom is two Soularrs importing each
    # other's half-finished albums.
    with checking("each stack has its own host media tree"):
        media_mounts: dict[str, list[str]] = {}
        for st in STACKS:
            binds = [str(v) for v in (services[st["name"]].get("volumes") or [])]
            media = [b for b in binds if b.endswith(":/media")]
            if len(media) != 1:
                fail(f"service {st['name']} must mount exactly one host tree at "
                     f"/media, found {media}")
                continue
            media_mounts.setdefault(media[0].split(":")[0], []).append(st["name"])
        for host, where in media_mounts.items():
            if len(where) > 1:
                fail(f"host tree {host} is mounted at /media by {', '.join(where)}: "
                     f"two stacks sharing a media tree import each other's albums")

    # A stack's slskd must write into THAT stack's media tree, not another's.
    with checking("each slskd downloads into its own stack's media tree"):
        for st in STACKS:
            binds = [str(v) for v in (services[st["slskd"]].get("volumes") or [])]
            dl = [b for b in binds if b.endswith(":/app/downloads")]
            want = f"./{st['media']}/slskd_downloads"
            if dl != [f"{want}:/app/downloads"]:
                fail(f"service {st['slskd']} downloads mount is {dl}, expected "
                     f"['{want}:/app/downloads']")

    # hostname drives config_loader's worker_name fallback, and the container
    # name is how every docker command in the README addresses a stack.
    with checking("each Soularr's hostname matches its worker_name"):
        for st in STACKS:
            if services[st["name"]].get("hostname") != st["name"]:
                fail(f"service {st['name']} hostname is "
                     f"{services[st['name']].get('hostname')!r}, expected "
                     f"{st['name']!r}")

    # Each Soularr must depend on ITS slskd. Depending on the wrong one starts
    # a stack against a daemon that is not there yet, and the failure is a
    # connection error minutes into the first cycle.
    with checking("each Soularr depends on its own slskd"):
        for st in STACKS:
            deps = services[st["name"]].get("depends_on") or []
            deps = list(deps.keys()) if isinstance(deps, dict) else list(deps)
            if st["slskd"] not in deps:
                fail(f"service {st['name']} does not depend on {st['slskd']}")


def main() -> int:
    for st in STACKS:
        for rel in (f"{st['soularr_dir']}/config.ini", f"{st['slskd_dir']}/slskd.yml"):
            if not (HERE / rel).is_file():
                fail(f"{rel} is missing")
    if failures:
        print()
        print(f"{len(failures)} CHECK(S) FAILED")
        return 1

    check_configs()
    check_compose()

    print()
    if failures:
        print(f"{len(failures)} CHECK(S) FAILED")
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
