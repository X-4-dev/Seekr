"""
Daemon control file (Seekr integration Phase 2).

The long-running daemon exposes pause / resume / run-now / force-import over a small
``control.json`` command file, written by the API server (a separate
process — see Phase 3) and read by the daemon at the top of each cycle and each
windowed poll. This is the cross-process IPC channel: the API server cannot touch
the daemon's in-memory ``pause_event`` / ``wake_event`` directly, so it drops a
command file (and, for low-latency "run now", also sends ``SIGUSR1``).

The writer mirrors ``status.write_status``'s tmp-file + ``os.replace`` scheme so a
reader never sees a half-written file, and the reader tolerates a missing or
corrupt file (returns ``None``) — both best-effort, like the rest of the package.

Commands carry a ``nonce`` and are *edge-triggered* on it: ``apply_control`` acts
only when it sees a nonce it has not applied before. Without this a "run" command
left in the file would re-collapse the idle sleep on every poll. ``pause`` /
``resume`` set / clear the level-held ``pause_event`` so their effect persists
after the nonce is consumed. ``stop`` is a pause that also sets ``stop_event``,
owing a cancel pass over everything in flight (see backlog.stop_all); left in the
file, it is replayed on restart like a pause, and the pass then finds nothing but
imports to keep.
"""
import os
import json
import logging
import threading
import itertools

import soularr

logger = logging.getLogger("soularr")

# Uniquifies concurrent control writes from the SAME process: the API server
# handles requests on a thread pool, so two simultaneous control POSTs would
# otherwise share one `{path}.{pid}.tmp` and truncate each other mid-write.
# Mirrors persistence._atomic_write's tmp-naming scheme.
_tmp_seq = itertools.count()

# The only commands the daemon acts on. Anything else is consumed (its nonce is
# recorded so it isn't re-evaluated) but otherwise ignored.
_VALID_COMMANDS = ("run", "pause", "resume", "import", "stop")


def write_control(path, command, nonce=None):
    """
    Best-effort atomic write of a ``{"command", "nonce"}`` control file to `path`.
    Never raises (a control write failure must not crash the caller); returns True
    on success, False otherwise. A falsy `path` is a no-op returning False.

    `nonce` defaults to a wall-clock nanosecond stamp, which is effectively unique
    per write — that is all the edge-trigger in apply_control needs (it compares
    for inequality, never ordering, so a backwards clock step is harmless).
    """
    if not path:
        return False
    payload = {
        "command": command,
        "nonce": nonce if nonce is not None else soularr.time.time_ns(),
    }
    tmp_path = f"{path}.{os.getpid()}.{threading.get_ident()}.{next(_tmp_seq)}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
        return True
    except Exception:
        logger.debug("Failed to write control file", exc_info=True)
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        return False


def read_control(path):
    """
    Read the control file at `path`, returning the parsed dict or None. Tolerates a
    missing, unreadable, or half-written/corrupt file (returns None) like
    api.get_status, so a reader never crashes on a torn write. A payload that
    isn't a dict carrying a "command" — or that lacks a non-null "nonce" — is
    rejected (None).

    The nonce is mandatory because apply_control is edge-triggered on it: a command
    with no nonce has no edge to trigger on, and the only coherent treatments are
    "apply every poll" (which would re-collapse every idle sleep for "run") or "drop
    silently". write_control always stamps a nonce, so a nonce-less payload is a
    malformed external write; reject it here so apply_control's nonce==_last compare
    can never hit the ambiguous None==None case on a fresh daemon (which would apply
    or drop a command depending only on whether anything ran before it).
    """
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or "command" not in data:
        return None
    if data.get("nonce") is None:
        return None
    return data


def apply_control(path=None):
    """
    Read the control file and apply a not-yet-seen command to the daemon's control
    events, returning the command applied ("run"/"pause"/"resume"/"import") or None.

    Edge-triggered on the command's nonce (soularr._last_control_nonce): a command
    already applied — or no/corrupt file — is a no-op. An unrecognised command
    consumes its nonce (so it isn't re-checked forever) but takes no action.

      run    -> wake_event.set()    (collapse the idle sleep / start a cycle now)
      import -> tasks.request_force_import()  (queue a force import, wake now)
      pause  -> pause_event.set()   (suspend admission of new albums)
      stop   -> pause_event.set() + stop_event.set()  (pause, and cancel what is
                in flight: in-progress downloads and their claims)
      resume -> pause_event.clear() + stop_event.clear() (re-enable admission)
    """
    if path is None:
        path = soularr.control_file_path
    data = soularr.read_control(path)
    if not data:
        return None
    # read_control guarantees a non-null nonce here, so this compare is unambiguous:
    # a fresh daemon's _last_control_nonce is None, which no real nonce equals, so the
    # first command always applies; thereafter only a changed nonce is a new edge.
    nonce = data.get("nonce")
    if nonce == soularr._last_control_nonce:
        # Already applied this command: nothing to do (edge-triggered dedup).
        return None
    soularr._last_control_nonce = nonce
    command = data.get("command")
    if command not in _VALID_COMMANDS:
        logger.warning("Ignoring unrecognised control command: %r", command)
        return None
    if command == "pause":
        soularr.pause_event.set()
        soularr.tasks.note_operator_pause()
        logger.info("Control command: pause — admission of new albums suspended.")
    elif command == "stop":
        soularr.pause_event.set()
        soularr.stop_event.set()
        soularr.tasks.note_operator_pause()
        logger.info("Control command: stop — admission suspended; cancelling "
                    "in-progress downloads and releasing their claims.")
    elif command == "resume":
        soularr.pause_event.clear()
        # A stop still catching late admits is abandoned: resuming means the
        # operator wants this stack working again.
        soularr.stop_event.clear()
        logger.info("Control command: resume — admission of new albums re-enabled.")
    elif command == "run":
        soularr.wake_event.set()
        logger.info("Control command: run — waking the daemon to start a cycle now.")
    elif command == "import":
        # Edge-triggered WORK, unlike pause/resume's level-held state: queue a
        # force import and wake the daemon so a discrete-mode idle sleep does not
        # sit on the request for a whole poll interval. request_force_import
        # refuses a replayed command whose pass already completed.
        if soularr.tasks.request_force_import(nonce):
            soularr.wake_event.set()
            logger.info("Control command: import — force import queued.")
    return command
