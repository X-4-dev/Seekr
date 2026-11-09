"""Sending one e-mail to one person.

Seekr had no e-mail until password reset needed it. Modelled on notify.py:
tiny, and ignorant of what it sends. Nothing here knows what a reset token is;
the callers decide WHAT to say and WHETHER, and this only gets it out over SMTP.

Standard library only (smtplib + EmailMessage). Every setting is env-only --
never DB-backed or editable -- so a smuggled settings row cannot redirect
reset mail or read the SMTP password back.
"""

from __future__ import annotations

import logging
import smtplib
import ssl
import threading
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Callable, Optional

import settings

log = logging.getLogger("seekr.mailer")

# A hung relay must not hold a request thread (or a background thread) open.
_TIMEOUT_SECONDS = 15
_SECURITY_MODES = ("starttls", "ssl", "none")
_DEFAULT_PORT = 587
_DEFAULT_SSL_PORT = 465
_DEFAULT_TEMP_DAYS = 7


@dataclass(frozen=True)
class MailConfig:
    host: str
    port: int
    security: str          # "starttls" | "ssl" | "none"
    username: str
    password: str
    sender: str
    base_url: str          # public-listener address, no trailing slash

    def __repr__(self) -> str:                       # never leak the password
        return (f"MailConfig(host={self.host!r}, port={self.port}, "
                f"security={self.security!r}, sender={self.sender!r})")


def _get(db, key: str) -> str:
    return (settings.resolve_effective(db, key) or "").strip()


def load_config(db) -> Optional[MailConfig]:
    """The mail configuration, or None when mail is not set up (no host,
    sender or base URL). Callers treat None as "reset by e-mail unavailable"."""
    host = _get(db, "SEEKR_SMTP_HOST")
    sender = _get(db, "SEEKR_SMTP_FROM")
    base_url = _get(db, "SEEKR_BASE_URL").rstrip("/")
    if not (host and sender and base_url):
        return None

    security = (_get(db, "SEEKR_SMTP_SECURITY") or "starttls").lower()
    if security not in _SECURITY_MODES:
        log.warning("SEEKR_SMTP_SECURITY %r is not one of %s; using starttls",
                    security, "/".join(_SECURITY_MODES))
        security = "starttls"

    # Implicit TLS has its own well-known port: an unset port with ssl must
    # not dial 587, where the server speaks plaintext first.
    default_port = _DEFAULT_SSL_PORT if security == "ssl" else _DEFAULT_PORT
    raw_port = _get(db, "SEEKR_SMTP_PORT")
    port = default_port
    if raw_port:
        try:
            port = int(raw_port)
            if not 0 < port < 65536:
                raise ValueError(raw_port)
        except ValueError:
            log.warning("SEEKR_SMTP_PORT %r is not a valid port; using %d",
                        raw_port, default_port)
            port = default_port

    return MailConfig(
        host=host, port=port, security=security,
        username=_get(db, "SEEKR_SMTP_USERNAME"),
        password=_get(db, "SEEKR_SMTP_PASSWORD"),
        sender=sender, base_url=base_url,
    )


def temp_password_days(db) -> int:
    """How long an admin-issued temporary password stays usable."""
    raw = _get(db, "SEEKR_TEMP_PASSWORD_DAYS")
    if not raw:
        return _DEFAULT_TEMP_DAYS
    try:
        days = int(raw)
        if days < 1:
            raise ValueError(raw)
        return days
    except ValueError:
        log.warning("SEEKR_TEMP_PASSWORD_DAYS %r is not a positive whole "
                    "number; using %d", raw, _DEFAULT_TEMP_DAYS)
        return _DEFAULT_TEMP_DAYS


def send(cfg: MailConfig, to: str, subject: str, body: str, *,
         smtp_factory: Optional[Callable] = None) -> None:
    """Send one plain-text message. Errors propagate to the caller.

    EmailMessage refuses a CR/LF in any header value, which is what stops a
    crafted subject or address injecting a Bcc."""
    msg = EmailMessage()
    msg["From"] = cfg.sender
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)

    factory = smtp_factory
    if factory is None:
        factory = smtplib.SMTP_SSL if cfg.security == "ssl" else smtplib.SMTP
    # smtplib's own default context verifies nothing; pass a verifying one so
    # a network attacker cannot read the SMTP password or the reset links.
    ctx = ssl.create_default_context()
    kwargs = {"timeout": _TIMEOUT_SECONDS}
    if cfg.security == "ssl":
        kwargs["context"] = ctx
    with factory(cfg.host, cfg.port, **kwargs) as smtp:
        if cfg.security == "starttls":
            smtp.starttls(context=ctx)
        if cfg.username:
            smtp.login(cfg.username, cfg.password)
        smtp.send_message(msg)


def send_in_background(cfg: MailConfig, to: str, subject: str,
                       body: str) -> threading.Thread:
    """Fire and forget: `send` on a daemon thread, so a slow or dead relay
    cannot make a request wait (or reveal, by timing, whether an address
    exists). The caller ignores the returned thread; tests join it.

    A failure is logged with the recipient and the error text only -- never
    the config, which carries the SMTP password."""
    def run() -> None:
        try:
            send(cfg, to, subject, body)
        except Exception as exc:                          # noqa: BLE001
            log.warning("mail to %r failed: %s", to, exc)

    t = threading.Thread(target=run, name="seekr-mailer", daemon=True)
    t.start()
    return t


def reset_message(username: str, link: str, minutes: int = 60) -> tuple[str, str]:
    return (
        "Reset your Seekr password",
        f"Hello {username},\n\n"
        f"Someone asked to reset the password for the Seekr account "
        f"'{username}'. To choose a new one, open this link:\n\n"
        f"{link}\n\n"
        f"The link works once and expires in {minutes} minutes. If you did not "
        f"ask for this, ignore this message; your password has not changed.\n",
    )


def password_changed_message(username: str) -> tuple[str, str]:
    return (
        "Your Seekr password was changed",
        f"Hello {username},\n\n"
        f"The password for the Seekr account '{username}' was just changed. "
        f"If this was you, there is nothing to do. If it was not, contact "
        f"your Seekr administrator straight away.\n",
    )


def email_changed_message(username: str, new_email: Optional[str]) -> tuple[str, str]:
    if new_email:
        what = f"The e-mail address on the Seekr account '{username}' was changed to {new_email}."
    else:
        what = f"The e-mail address on the Seekr account '{username}' was removed."
    return (
        "Your Seekr e-mail address was changed",
        f"Hello {username},\n\n{what} If this was you, there is nothing to "
        f"do. If it was not, contact your Seekr administrator straight away.\n",
    )
