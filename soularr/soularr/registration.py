"""This stack's membership of the fleet. Design D7-D10, D13, D16.

Everything about joining, re-asserting and leaving lives here, so there is one
place to read to answer "why is this stack not claiming".
"""
import logging
import os
import uuid

from .persistence import _atomic_write

log = logging.getLogger(__name__)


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
