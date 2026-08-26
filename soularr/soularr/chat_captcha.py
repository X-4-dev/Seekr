"""
Auto-answer the chat captchas some Soulseek hosts require before they will upload.

Hosts running the ProveIt anti-leecher plugin (and at least one work-alike) deny
the upload and send a private message asking for a codeword to be typed back.
Soularr never read private messages, so those downloads stayed denied - and
because the denial looks like an ordinary peer rejection, our own tally banned
the very hosts asking us to verify.

The detection deliberately requires TWO independent signals: a pattern that
yields a word, AND a corroborating cue phrase. Both are needed, for different
reasons, and the asymmetry is worth knowing before anyone "simplifies" this:

- The PATTERN is the strong signal. Measured against eight real unread messages
  captured from a live slskd, three of them match a cue ("...would like to
  download from me again") and are refused only because no pattern yields a
  word. A cue-only gate would have sent three wrong replies to real people.
- The CUE is corroboration, and it is what refuses a bare fragment like
  `type "download"` arriving with none of the surrounding challenge language.

So neither is redundant, but they are not equals: never drop the pattern.
"""
import re
import time
import unicodedata
import logging

import soularr

logger = logging.getLogger("soularr")

# At least one of these must appear for a message to be considered a challenge.
# Extendable at runtime via the [Chat] chat_extra_cues setting.
CAPTCHA_CUES = (
    "whitelist",
    "in this chat",
    "prove you are a human",
    "to download from me",
    "retry your download",
    "verify",
)

# P1 is the ProveIt/ProveIt family: the word is always inside quotes, which is
# what lets the free-form prose around it (a GitHub URL, "Remember to share...",
# "<Please reshare...>") vary without breaking extraction.
# P2 is the "reply to this message with the word: sparrow." family: no quotes,
# so it terminates on whitespace or punctuation.
_PATTERNS = (
    ("P1", re.compile(r'\btype\s+["“‘\']([^"”’\']{1,40})["”’\']', re.I)),
    ("P2", re.compile(r'\bthe word[:\s]\s*["“\']?([^\s"”\'.,!?]{1,40})', re.I)),
)

# The extracted word is a stranger's text that our account is about to send, so
# it must be a single short alphanumeric-ish token. This is what stops a hostile
# host coercing the account into sending a phrase or a link.
_WORD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,31}$")


def normalize_message(text):
    """NFC-normalise, then collapse all runs of whitespace to single spaces."""
    if text is None:
        return ""
    return " ".join(unicodedata.normalize("NFC", str(text)).split())


def is_safe_codeword(word):
    """True when `word` is safe to send verbatim from the operator's account."""
    if not word or not isinstance(word, str):
        return False
    if "http" in word.lower():
        return False
    return bool(_WORD_RE.match(word))


def extract_codeword(text, extra_cues=()):
    """
    Pull the codeword out of a challenge message.

    Returns (word, reason). `word` is None whenever we must not reply; `reason`
    is a short tag for the log. Requires a cue AND a pattern AND a safe word -
    any one missing refuses.
    """
    normalized = normalize_message(text)
    if not normalized:
        return None, "empty"
    lowered = normalized.lower()
    cues = tuple(CAPTCHA_CUES) + tuple(c.lower() for c in extra_cues if c)
    if not any(cue in lowered for cue in cues):
        return None, "no cue"
    for label, pattern in _PATTERNS:
        match = pattern.search(normalized)
        if not match:
            continue
        word = match.group(1).strip().strip(".,!?;:")
        if not is_safe_codeword(word):
            return None, f"unsafe word: {word!r}"
        return word, label
    return None, "no pattern"


def should_reply(state, username, word, cooldown_hours, now=None):
    """
    True when this peer's challenge deserves an answer.

    A word we have not sent this peer before is always answered - hosts rotate
    their codeword, and a changed word is a genuinely new challenge. A repeat of
    the same word is suppressed until cooldown_hours has passed, which is what
    keeps a replayed or unacknowledged prompt from being answered on a loop.
    """
    now = time.time() if now is None else now
    previous = state.get("answered", {}).get(username)
    if not previous:
        return True
    if previous.get("word") != word:
        return True
    age = now - float(previous.get("at", 0) or 0)
    return age >= cooldown_hours * 3600


def record_reply(state, username, word, message_id, now=None):
    """Remember that we answered `username` with `word`. Mutates state."""
    now = time.time() if now is None else now
    state.setdefault("answered", {})[username] = {
        "word": word,
        "at": now,
        "message_id": message_id,
    }


def clear_peer_bans(username):
    """
    Release a peer that has just proved itself, so Soularr will search and
    download from it again. Returns the names of the stores actually changed.

    A ProveIt host denies the upload while we are unverified, which is
    indistinguishable from an ordinary rejecting peer - so by the time the
    captcha is answered our own accounting has usually banned it. Without this
    the reply is cosmetic.

    Each store is cleared independently and defensively: one failing must not
    prevent the others, because a partial release still helps and the peer is
    retried on the next cycle either way.

    Deliberately NOT touched: a username listed by hand in config.ini's
    ignored_users. refresh_ignored_users re-adds those on every rebuild, and a
    captcha reply must not override a deliberate operator block.
    """
    changed = []

    try:
        bans = soularr.load_rejected_users(
            soularr.rejected_users_path, soularr.rejection_ban_decay_hours)
        if username in bans:
            del bans[username]
            soularr.save_rejected_users(soularr.rejected_users_path, bans)
            changed.append("rejected_users")
    except Exception:
        logger.warning(f"Could not clear the auto-ban for {username}", exc_info=True)

    try:
        if username in soularr.user_rejections:
            del soularr.user_rejections[username]
            soularr.save_rejections(soularr.rejections_path, soularr.user_rejections)
            changed.append("rejections")
    except Exception:
        logger.warning(f"Could not clear the rejection tally for {username}", exc_info=True)

    try:
        blocklist = soularr.load_download_blocklist(
            soularr.download_blocklist_path, soularr.download_block_decay_hours)
        # Match on the stored username rather than splitting the key: the key is
        # "{album_id}|{username}" and a '|' inside a username would break a split.
        doomed = [k for k, v in blocklist.items()
                  if isinstance(v, dict) and v.get("username") == username]
        if doomed:
            with soularr.download_blocklist_lock:
                for key in doomed:
                    blocklist.pop(key, None)
            soularr.save_download_blocklist(soularr.download_blocklist_path, blocklist)
            changed.append("download_blocklist")
    except Exception:
        logger.warning(f"Could not clear download blocks for {username}", exc_info=True)

    # Rebuild the in-memory list last - this is what makes the release visible
    # to the running daemon without a restart.
    try:
        soularr.refresh_ignored_users()
    except Exception:
        logger.debug("Could not refresh ignored users", exc_info=True)

    if changed:
        logger.info(f"Captcha verified with {username}; cleared {', '.join(changed)}")
    return changed
