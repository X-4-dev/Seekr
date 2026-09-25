"""Sending one line to a human.

Seekr had no way to tell anybody anything: no ntfy, no webhook, no e-mail. It
renders problems on pages, which works only for a problem somebody is already
looking at -- and a download stack that stops taking work is precisely the
problem nobody is looking at, because every page still reads healthy.

Deliberately tiny, and deliberately ignorant of what it is sending. Nothing
here knows what a worker is; fleet.alert_sweep decides WHAT to say and WHETHER
it is worth saying, and this decides only how to get it out. Keeping the two
apart is what lets the decision be tested without a network and the transport
be tested without a fleet.

ntfy because the PN pipeline already uses it, so the operator has a channel and
an app; a plain HTTP POST with no client library is the whole protocol.
"""

from __future__ import annotations

import logging

import requests

from settings import redact_url

log = logging.getLogger("seekr.notify")

# Short. This runs on a background thread and a hung notification would hold
# the sweep open; the alert is not worth waiting on.
_TIMEOUT_SECONDS = 10


def _url(db, settings_catalog) -> str:
    return (settings_catalog.resolve_effective(db, "SEEKR_NTFY_URL") or "").strip()


def configured(db, settings_catalog) -> bool:
    """True when there is somewhere to send to. Callers check this to skip
    building a message nobody will receive."""
    return bool(_url(db, settings_catalog))


def send(db, settings_catalog, title: str, message: str, *,
         priority: str = "default", tags: str = "") -> bool:
    """Post one notification. Returns True when it believes it was delivered.

    NEVER RAISES. Alerting must not be able to break the thing it is watching:
    this is called from a background sweep, and an exception here would kill
    that thread and silence every future alert -- the exact failure the alert
    exists to prevent, caused by the alert.
    """
    url = _url(db, settings_catalog)
    if not url:
        return False

    headers = {
        # Title travels as an HTTP HEADER, which is latin-1 at best in
        # requests and mangled by some servers. Folded to ASCII here; the
        # BODY is UTF-8 and keeps everything, so nothing is actually lost.
        "Title": title.encode("ascii", "replace").decode("ascii"),
        "Priority": priority,
    }
    if tags:
        headers["Tags"] = tags

    # A PRIVATE topic, when the operator wants one. Default is unprotected,
    # which is ntfy's own default and fine for an unguessable topic name --
    # but a public topic is readable AND writable by anyone who learns it, so
    # the option has to exist.
    #
    # Omitted entirely when unset rather than sent empty: an empty
    # Authorization header is not the same as no header, and some servers
    # reject it outright rather than ignoring it.
    token = (settings_catalog.resolve_effective(db, "SEEKR_NTFY_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    # An ntfy URL may carry user:password; the log line must not. The
    # exception text is redacted too -- requests echoes the URL into it.
    shown = redact_url(url)
    try:
        resp = requests.post(url, data=message.encode("utf-8"),
                             headers=headers, timeout=_TIMEOUT_SECONDS)
    except Exception as exc:                              # noqa: BLE001
        log.warning("notification to %s failed: %s", shown,
                    redact_url(str(exc)))
        return False

    if resp.status_code >= 400:
        log.warning("notification to %s returned HTTP %s", shown,
                    resp.status_code)
        return False
    return True
