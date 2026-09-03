"""This stack's membership of the fleet. Design D7-D10, D13, D16.

Everything about joining, re-asserting and leaving lives here, so there is one
place to read to answer "why is this stack not claiming".
"""
import logging
import uuid

import requests

import soularr
from .persistence import _atomic_write
from .seekr import _seekr_headers

log = logging.getLogger(__name__)

# Every outbound call here is BOUNDED. requests has no default timeout, and
# these run on the daemon's startup path and then on a timer for the life of
# the process -- an unbounded one would hang a stack on a Seekr that accepts
# the connection and never answers.
_TIMEOUT_SECONDS = 10


def instance_id(path):
    """This installation's stable id, created on first start. Design D9.

    Seekr needs to tell "the same stack coming back" (idempotent -- accept the
    new address, so a tailnet address change self-heals) from "a different
    stack taking the name" (refuse, and this stack exits). Name alone cannot
    carry that, and base_url alone cannot either, because a legitimate address
    change looks exactly like a squatter.

    A DISCRIMINATOR, NOT A SECRET, and it must never be documented as one.
    Under D7's accepted risk it need not be unforgeable; the moment it is
    treated as a credential it becomes the enrolment story D7 rejected.

    A BLANK OR UNREADABLE FILE IS REGENERATED. An empty value would be sent as
    '', which is the ADOPTABLE sentinel in Seekr's column -- so a truncated
    write would let this stack adopt any row it named, which is the collision
    rule exactly inverted. Regenerating is the safe direction: a new id makes
    Seekr refuse this stack loudly (409, and it exits with the fix named),
    whereas '' would make it silently steal a row.

    Written with persistence._atomic_write, the same helper the grab list and
    every other var_dir file uses, because a half-written id read by the next
    start is the same failure in slower motion.
    """
    try:
        with open(path, "r", encoding="utf-8") as handle:
            existing = handle.read().strip()
        if existing:
            return existing
        log.warning("%s was empty; generating a new fleet instance id", path)
    except FileNotFoundError:
        pass
    except OSError:
        log.exception("could not read %s; generating a new fleet instance id",
                      path)

    value = str(uuid.uuid4())
    _atomic_write(path, lambda handle: handle.write(value))
    log.info("generated this stack's fleet instance id: %s", value)
    return value


class RegistrationRefused(Exception):
    """Seekr refused this stack. Permanent, operator-fixable, FATAL.

    Distinguished from an unreachable Seekr because the two demand OPPOSITE
    responses, and getting it backwards is dangerous in both directions:
    exiting on unreachability crash-loops the whole fleet on one routine Seekr
    restart, while continuing after a refusal means running under a name
    another stack holds -- and two stacks under one name renew and release each
    other's claims, so each keeps losing albums it is still downloading.
    """

    def __init__(self, status, detail):
        super().__init__(
            f"Seekr refused this stack's registration ({status}): {detail}")
        self.status = status
        self.detail = detail


def is_configured():
    """Whether this stack participates in the fleet at all.

    BACK-COMPAT IS A HARD REQUIREMENT. No advertise_url means no check-in, no
    gate, and behaviour identical to before this feature -- a single-stack
    SOULARR_URL deployment must never start failing because of something it
    does not use.

    The host key is deliberately NOT required here. A fleet with no PN
    pipeline is a legitimate deployment, and if one is needed, Seekr's 422 is
    where that is said -- loudly, in this stack's startup log, naming the fix.
    Declining to register would say it silently, which is the failure shape
    this whole design exists to remove.
    """
    return bool((soularr.advertise_url or "").strip())


def _post(path, payload):
    url = soularr.seekr_host_url.rstrip("/") + path
    return requests.post(url, json=payload, timeout=_TIMEOUT_SECONDS,
                         headers=_seekr_headers())


def check_in():
    """Register this stack. True = joined. False = try again later.

    Raises RegistrationRefused on any 4xx -- see that class for why the
    distinction is not cosmetic.

    NOTE THE TWO KEYS. Seekr's key goes in the HEADER (via _seekr_headers);
    this stack's OWN key goes in the BODY, because Seekr calls back with it on
    the fan-out's queue and command paths. Swapping them registers cleanly and
    then 403s every control command, which reads as a network fault.
    """
    payload = {
        "instance_id": instance_id(soularr.instance_id_path),
        "base_url": soularr.advertise_url,
        "api_key": soularr.fanout_api_key or "",
        "host_key": soularr.ssh_host_key_fingerprint or "",
    }
    try:
        response = _post(
            f"/downloader/workers/{soularr.worker_name}/checkin", payload)
    except Exception as exc:                              # noqa: BLE001
        # TRANSIENT BY CONSTRUCTION: a request that did not complete
        # established nothing, so there is nothing here an operator could fix.
        log.error("could not reach Seekr to register this stack: %s", exc)
        return False

    if response.status_code < 300:
        return True

    if 400 <= response.status_code < 500:
        detail = ""
        try:
            detail = response.json().get("detail", "")
        except Exception:                                 # noqa: BLE001
            detail = (response.text or "").strip()[:500]
        raise RegistrationRefused(response.status_code, detail)

    log.error("Seekr returned %s registering this stack",
              response.status_code)
    return False


def check_out():
    """Announce this stack's departure. Design D13. NEVER raises.

    ONE attempt, bounded timeout, every failure logged and swallowed. This is
    the exact INVERSE of registration's posture, and deliberately so: a refused
    registration is fatal because continuing damages another stack, while a
    failed check-out costs nothing that is not already covered -- D16's expiry
    sweep and stale_workers both catch a stack that went quiet, whatever the
    reason. Blocking a shutdown on a courtesy message would be a NEW way for
    Seekr to break the stacks.

    SENT LAST by its caller -- after claims are released and in-flight imports
    have drained -- so "departed" also means "done writing to /completed".
    Sent first, it would be a lie PN acts on: PN could enumerate the directory
    in that window, find it empty, and retire a stack that was still importing.
    """
    if not is_configured():
        return
    try:
        response = _post(
            f"/downloader/workers/{soularr.worker_name}/checkout",
            {"instance_id": instance_id(soularr.instance_id_path)})
        if response.status_code >= 300:
            log.warning("check-out returned %s; shutting down anyway",
                        response.status_code)
        else:
            log.info("checked out of the fleet")
    except Exception as exc:                              # noqa: BLE001
        log.warning("could not check out of the fleet (%s); "
                    "shutting down anyway", exc)
