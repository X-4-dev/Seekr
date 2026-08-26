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
import threading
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


# Hard floor between two replies to the SAME peer, whatever the codeword.
#
# A changed word is normally answered at once, because hosts do rotate their
# codeword. That rule on its own is farmable: a peer which rotates the word on
# every poll gets one message per poll out of us forever - measured at 20 sends
# over 20 polls before this floor existed - which turns the account into a relay
# aimed at whoever is doing it, and looks exactly like spam to the network.
#
# Not configurable on purpose: it is a safety floor, not a preference, and no
# legitimate host re-issues a different codeword within a quarter of an hour.
MIN_REPLY_INTERVAL_SECONDS = 15 * 60


def should_reply(state, username, word, cooldown_hours, now=None):
    """
    True when this peer's challenge deserves an answer.

    A word we have not sent this peer before is answered - hosts rotate their
    codeword, and a changed word is a genuinely new challenge - but never sooner
    than MIN_REPLY_INTERVAL_SECONDS after the last thing we sent this peer. A
    repeat of the same word is suppressed for cooldown_hours, which is what keeps
    a replayed or unacknowledged prompt from being answered on a loop.
    """
    now = time.time() if now is None else now
    previous = state.get("answered", {}).get(username)
    if not previous:
        return True
    age = now - float(previous.get("at", 0) or 0)
    if previous.get("word") != word:
        return age >= MIN_REPLY_INTERVAL_SECONDS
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


# Our own Soulseek username, resolved once. Cached because it never changes for
# the life of the process and the lookup is an HTTP call.
_own_username = None


def own_username():
    """
    Our own Soulseek username, or None if slskd will not tell us.

    Needed because a private message addressed to ourselves comes back from the
    server as an ordinary incoming message - so without this the responder can
    end up answering itself.

    NOTE: the options payload also contains the Soulseek password. Read only the
    username from it and never log the whole thing.
    """
    global _own_username
    if _own_username is None:
        try:
            _own_username = soularr.slskd.options.get()["soulseek"]["username"]
        except Exception:
            logger.warning(
                "Could not read our own Soulseek username from slskd; the captcha "
                "responder will skip this poll rather than risk answering itself.",
                exc_info=True)
            return None
    return _own_username


def _handle_peer(username, state):
    """
    Answer at most one challenge from `username`. Returns True if we replied.
    """
    messages = soularr.slskd.conversations.get_messages(
        username, unAcknowledgedOnly=True)
    for message in reversed(messages or []):
        # Our own replies appear in this same listing as "Out". Answering one
        # would be the responder talking to itself.
        if (message.get("direction") or "").lower() != "in":
            continue
        word, reason = extract_codeword(
            message.get("message"), extra_cues=soularr.chat_extra_cues)
        if not word:
            # Log the two "suspicious but unanswered" cases loudly enough that
            # new host wording can be collected the way the current corpus was:
            # a cue with no pattern is probably a template we do not know yet,
            # and a pattern whose word failed the guard is a possible attempt to
            # make the account send something it should not.
            if reason == "no pattern" or reason.startswith("unsafe word"):
                logger.warning(
                    f"Not answering {username} ({reason}). Full message: "
                    f"{normalize_message(message.get('message'))!r}")
            continue
        if not should_reply(state, username, word, soularr.chat_reply_cooldown_hours):
            logger.debug(f"Already answered {username} with {word!r}; skipping.")
            continue

        soularr.slskd.conversations.send(username, word)

        # The message is out. Everything from here is best-effort, because an
        # unrecorded send is a send we repeat on the next poll - the exact reply
        # loop this feature exists to avoid. Record and persist FIRST, then let
        # anything else fail noisily without costing us the record.
        try:
            # The save is in a finally so the record survives even a failure
            # part-way through recording it. Persisting unchanged state costs
            # nothing; losing a record we already acted on costs a repeat.
            try:
                record_reply(state, username, word, message.get("id"))
            finally:
                soularr.save_chat_captcha_state(soularr.chat_captcha_path, state)
            logger.info(
                f"Answered {username}'s chat captcha with {word!r} ({reason})")

            # Only now: acknowledging is visible in the operator's slskd UI, so
            # a message we did not answer stays unread for them to see.
            try:
                soularr.slskd.conversations.acknowledge_all(username)
            except Exception:
                logger.debug(
                    f"Could not acknowledge messages from {username}", exc_info=True)

            if soularr.chat_clear_bans_on_verify:
                clear_peer_bans(username)
        except Exception:
            logger.exception(
                f"Replied to {username} but the follow-up failed. The reply was "
                f"sent; if it was not recorded it may be repeated next poll.")
        return True
    return False


def poll_conversations_once():
    """
    One pass over slskd's unacknowledged conversations. Returns how many
    challenges were answered.

    Three guards stand between this and a reply loop: the direction filter, the
    self-username skip, and the persisted state.
    """
    if not soularr.enable_chat_captcha:
        return 0
    me = own_username()
    if me is None:
        return 0

    state = soularr.load_chat_captcha_state(soularr.chat_captcha_path)
    replied = 0
    conversations = soularr.slskd.conversations.get_all(unAcknowledgedOnly=True) or []
    for conversation in conversations:
        username = conversation.get("username")
        if not username or username == me:
            continue
        try:
            if _handle_peer(username, state):
                replied += 1
        except Exception:
            logger.warning(
                f"Chat captcha check failed for {username}", exc_info=True)

    # State is persisted by _handle_peer the moment a reply goes out, rather
    # than here: a crash between the send and the end of the pass would
    # otherwise lose the record and repeat the message on the next start.
    return replied


def chat_captcha_worker():
    """
    Poll for captcha challenges until shutdown.

    This is a thread rather than a per-cycle hook for a specific reason:
    continuous mode enters one long-lived windowed cycle and blocks there until
    shutdown (see daemon._run_continuous), so anything hung off discrete-cycle
    work would never run in that configuration - which is the configuration the
    operator actually runs.

    The wait blocks on shutdown_event, so a stop is honoured immediately rather
    than at the end of a poll interval.
    """
    logger.info(
        f"Chat captcha responder started (polling every {soularr.chat_poll_interval}s)")
    while not soularr.shutdown_event.is_set():
        try:
            poll_conversations_once()
        except Exception:
            # Never let one bad pass end the thread - a transient slskd outage
            # must not silently disable the responder for the rest of the run.
            logger.exception("Chat captcha poll failed; will retry next interval.")
        if soularr.shutdown_event.wait(timeout=max(0, soularr.chat_poll_interval)):
            break
    logger.info("Chat captcha responder stopped.")


def start_chat_captcha_thread():
    """Start the responder if it is enabled. Returns the thread, or None."""
    if not soularr.enable_chat_captcha:
        return None
    thread = threading.Thread(
        target=chat_captcha_worker, name="chat-captcha", daemon=True)
    thread.start()
    return thread
