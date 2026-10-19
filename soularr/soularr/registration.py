"""This stack's membership of the fleet. Design D7-D10, D13, D16.

Everything about joining, re-asserting and leaving lives here, so there is one
place to read to answer "why is this stack not claiming".
"""
import logging
import threading
import time
import uuid

import requests

import soularr
from .persistence import _atomic_write
from .status import update_status
from .seekr import _seekr_headers

log = logging.getLogger(__name__)

# Every outbound call here is BOUNDED. requests has no default timeout, and
# these run on the daemon's startup path and then on a timer for the life of
# the process -- an unbounded one would hang a stack on a Seekr that accepts
# the connection and never answers.
#
# 10s is generous for the call itself: MEASURED at 0.0s against a warm Seekr in
# the test environment, 2026-09-03. It is NOT generous during a Seekr COLD
# START -- the same run saw three consecutive read timeouts while Seekr was
# running migrations and warming its cache over a 1.27M-album database, and
# only then a 200.
#
# That is the RIGHT outcome and the reason not to raise this number: a slow
# cold Seekr is exactly the transient case, the retry loop rode it out with a
# countdown in the log, and the stack joined by itself with no restart. Raising
# the timeout to cover a cold start would instead make every genuinely-hung
# Seekr hold a registration thread open for that much longer, and it is the
# BACKOFF that is supposed to absorb slowness, not the timeout.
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
        # The storage box (overflow offload spec section 4), or None. Declared
        # whenever [Offload] names a host, REGARDLESS of `enabled`, so a retired
        # box keeps being drained by PN.
        "overflow": soularr.offload.declaration(),
        # PN does not gather from a stack in mode = rclone. Anything but rclone
        # is sent as pn: Seekr refuses an unknown mode with a 422, which is
        # FATAL here, and a typo in [Offload] mode must not stop the stack.
        "offload_mode": "rclone" if soularr.offload_mode == "rclone" else "pn",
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
        # Offloading is gated on this. An OLD Seekr drops the unknown field and
        # says nothing, which must read as "not registered", never as yes.
        try:
            body = response.json() or {}
        except Exception:                                 # noqa: BLE001
            body = {}
        if not isinstance(body, dict):
            body = {}
        _state["overflow_ack"] = bool(payload["overflow"]) and bool(
            body.get("overflow_registered"))
        # Likewise the mode: '' from an old Seekr, which stores none.
        _state["mode_ack"] = str(body.get("offload_mode") or "")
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

    ONLY BY A STACK THAT ACTUALLY JOINED. Gating on is_configured() alone was
    not enough: a process that never joined -- Seekr unreachable at startup, so
    the D8 gate kept it completely idle -- would still POST this on the way
    out. Seekr's checkout_worker treats a stored instance_id of '' as UNHELD
    (that blank is the adoption sentinel), so the departure landed on a row
    created by an operator PUT or predating m039, retiring a row this process
    had never registered and handing its host to PN's drain path.
    """
    if not is_configured() or not _state["joined"]:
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


# How often a JOINED stack re-asserts. Long enough to be invisible in the log,
# short enough that an address change self-heals within one batch -- and,
# since D16, comfortably inside fleet.WORKER_CHECKIN_EXPIRY_SECONDS (1800),
# which is SIX of these. Changing one without the other departs healthy stacks.
REASSERT_INTERVAL_SECONDS = 300

_BACKOFF_START = 5
_BACKOFF_CAP = 60

_state = {"joined": False, "fatal": None, "overflow_ack": False, "mode_ack": ""}
_stop = threading.Event()
_thread = None


def has_joined():
    """Whether this stack is in the fleet. Read by the D8 gate.

    ONCE TRUE, STAYS TRUE for the life of the process. The gate is on having
    JOINED, not on Seekr being reachable right now: a later blip is the
    ordinary transient case, and claims.py already fences a stack that cannot
    renew its claims (abandoning them after MAX_RENEW_FAILURES). Re-gating on
    a blip would stop a healthy stack for no gain.

    True when this stack does not participate at all -- no advertise_url means
    no gate, or a single-stack deployment would be gated on a feature it does
    not use, which is the back-compat break this design must not cause.
    """
    if not is_configured():
        return True
    return _state["joined"]


def fatal_error():
    """The RegistrationRefused that ended this stack's membership, or None."""
    return _state["fatal"]


def overflow_acknowledged():
    """Whether Seekr stored this stack's overflow box at the last check-in.
    offload.validate() refuses to offload without it."""
    return bool(_state.get("overflow_ack"))


def offload_mode_acknowledged():
    """The [Offload] mode Seekr stored at the last answered check-in ('pn' or
    'rclone'), or '' when it has not said: no check-in answered yet, or an OLD
    Seekr that drops the field and goes on listing this stack as pn. A mode
    changed by a live config reload reads as the OLD one until the next
    check-in carries it."""
    return _state.get("mode_ack") or ""


def wait_until_joined(timeout_seconds):
    """Block until this stack has joined. True = joined (or not participating).

    FOR RUN-ONCE ONLY. The daemon must not call this -- it has in-flight
    downloads to monitor and a sidecar to answer while registration retries,
    which is the whole reason start() does not block. A run-once invocation has
    neither, and without this it runs its entire cycle behind the D8 gate,
    claims nothing, and exits 0: a silent no-op that a scheduler cannot tell
    from a fleet with no work.

    Returns False on a REFUSAL as well as on a timeout, which is how the
    run-once path gets the fatal check the daemon branch does in cli.main.
    """
    if not is_configured():
        return True
    deadline = time.monotonic() + max(float(timeout_seconds or 0), 0.0)
    while True:
        if _state["joined"]:
            return True
        if _state["fatal"] is not None:
            return False
        if time.monotonic() >= deadline:
            return False
        # Short poll rather than an Event the loop would have to set: the loop
        # already owns _state, and one flag with one writer is easier to reason
        # about than a second synchronisation object beside it.
        time.sleep(0.25)


def _loop():
    delay = _BACKOFF_START
    while not _stop.is_set():
        try:
            joined = check_in()
        except RegistrationRefused as exc:
            # FATAL, whether it arrives at boot or hours in. A shared name is
            # not benign: two stacks under one name renew and release each
            # other's claims, so continuing actively damages the other stack.
            log.error(
                "SEEKR REFUSED THIS STACK: %s  This stack will now stop. "
                "Fix the cause in config.ini and start it again.", exc.detail)
            _state["fatal"] = exc
            # NO LONGER A MEMBER, and said so before the shutdown is asked for.
            # has_joined() is the D8 gate; leaving it True meant that between
            # the refusal and the daemon actually winding down, the stack went
            # on claiming under a name another stack holds -- the two-stacks-
            # one-name damage D8 exists to prevent, in the window D8 opened.
            _state["joined"] = False
            _report_registered(False)
            # Ask the daemon to wind down through the paths it already has.
            # run_daemon honours shutdown_event everywhere, and cli.main turns
            # the recorded fatal into a non-zero exit -- which is what takes
            # the CONTAINER down. Setting a flag nobody reads would leave the
            # stack running while refused, which is precisely the state D8
            # exists to prevent.
            soularr.shutdown_event.set()
            return

        if joined:
            if not _state["joined"]:
                log.info("joined the fleet as %s at %s",
                         soularr.worker_name, soularr.advertise_url)
                _report_registered(True)
            _state["joined"] = True
            # Re-assert on the slow timer. This deliberately does NOT clear
            # `joined` if a later attempt fails -- see has_joined's docstring.
            _stop.wait(REASSERT_INTERVAL_SECONDS)
            delay = _BACKOFF_START
            continue

        if not _state["joined"]:
            # NAME THE CONSEQUENCE AND THE DELAY. Without the countdown this is
            # a wall of identical lines an operator cannot read progress from,
            # and without the consequence it does not say why the stack is
            # idle -- which is the question they are actually asking.
            log.error(
                "this stack has not joined the fleet: it will not read or "
                "claim any wanted records until it does. Retrying in %ss.",
                delay)
        _stop.wait(delay)
        delay = min(delay * 2, _BACKOFF_CAP)


def start():
    """Begin registering. Does NOT block startup.

    In-flight downloads still need monitoring and the API sidecar still needs
    to answer while this retries, so it runs on its own thread rather than
    spinning in main(). An unjoined stack is already prevented from doing work
    by the D8 gate, so there is nothing to be gained by blocking here.
    """
    global _thread
    _stop.clear()
    _state["joined"] = False
    _state["fatal"] = None
    if not is_configured():
        log.info("no [Seekr] advertise_url configured; this stack will not "
                 "self-register, and is not gated on having done so")
        return
    # Say so on the panel BEFORE the first attempt. An unjoined stack is idle
    # and healthy-looking; without this the panel shows a stack with no claims
    # and no explanation, which is the question an operator is actually asking.
    # Reported on TRANSITIONS only, like every other alerting decision here --
    # writing it on each retry would refresh the heartbeat and mask a hung
    # daemon behind a stack that is merely unregistered.
    _report_registered(False)
    _thread = threading.Thread(target=_loop, name="fleet-registration",
                               daemon=True)
    _thread.start()


def stop():
    """Stop re-asserting. Safe to call when start() never ran."""
    global _thread
    _stop.set()
    if _thread is not None:
        _thread.join(timeout=5)
        _thread = None


def _report_registered(joined):
    """Publish fleet membership to status.json. Never raises.

    The panel otherwise shows an unjoined stack as healthy and empty, with
    nothing saying why it is idle. update_status is itself a no-op unless the
    daemon enabled reporting, so this is free for run-once and the test suite.
    """
    try:
        update_status(registered=bool(joined))
    except Exception:                                     # noqa: BLE001
        log.debug("could not publish registration status", exc_info=True)
