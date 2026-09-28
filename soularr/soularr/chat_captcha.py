"""
Auto-answer the chat captchas some Soulseek hosts require before they will upload.

Hosts running the ProveIt anti-leecher plugin (and its many rewordings) deny
the upload and send a private message asking for a codeword to be typed back.
Soularr never read private messages, so those downloads stayed denied - and
because the denial looks like an ordinary peer rejection, our own tally banned
the very hosts asking us to verify.

Detection is FUZZY on purpose, and nothing below names a host's template. The
plugin is a few dozen lines of Nicotine+ Python that anyone can reword, and
hosts do: "say > open the gate for me <", "respond to this message with
the following case-sensitive phrase: Ab-So-Lutely". Matching known wordings
leaves us one edit behind every host forever. Instead two independent
judgements must BOTH hold:

- The message READS like a challenge: its vocabulary hits at least
  _MIN_SIGNALS distinct groups in _SIGNALS (proof, human-vs-bot, automation,
  access, exactness, this-chat, AI/slop). A group counts once however often
  it appears.
- It CONTAINS an answer: a short phrase set off by quotes, brackets, `> <` or
  a colon, introduced a few words earlier in the same sentence by an
  instruction ("type", "say", "reply") or an answer noun ("word", "phrase").

The operator's ruling (2026-09-24) sets the trade-off. Captchas are by far the
most common private message, and a person who says "thanks" and gets a cryptic
one-line reply loses nothing - so a LIKELY captcha is answered, not only a
known one. The answer requirement is still the part never to drop: measured on
eight real unread messages, three read like challenges ("...would like to
download from me again") and are refused only because they contain no
introduced phrase. Vocabulary alone would have replied to all three.
"""
import re
import time
import threading
import unicodedata
import logging

import soularr

logger = logging.getLogger("soularr")

# How a challenge talks. Stems and short phrases rather than sentences, so that
# a host rewording its template still lands in the same groups: whatever it
# says, it has to ask us to prove something, mention bots, humans or AI, a
# whitelist, an exact phrase, or this chat. Each group counts once, so one
# wordy sentence about whitelists cannot pass the gate by itself.
#
# Each entry of the [Chat] chat_extra_cues setting that appears in a message
# counts as one more group ("operator"), for a host whose wording lands in
# only one of these.
_SIGNALS = (
    ("proof", re.compile(r"\bprov(?:e|es|ing)\b|\bproof\b", re.I)),
    ("human", re.compile(
        r"\bhumans?\b|\brobots?\b|\bbots?\b|\bconscious|\bsentient\b", re.I)),
    ("automated", re.compile(
        r"\bautomat(?:ed|ic|ically)\b|\bcaptcha|\banti[- ]?leech", re.I)),
    ("access", re.compile(
        r"\b(?:white|allow)[- ]?list|\bverif(?:y|ied|ication)\b|\bunlock\b"
        r"|\bto download from me\b|\bretry your download", re.I)),
    ("exact", re.compile(
        r"\bcase[- ]?sensitive\b|\bexact(?:ly)?\b|\bthe following\b", re.I)),
    ("chat", re.compile(
        r"\b(?:in|into|to) (?:this|the|my) (?:chat|message|pm)\b"
        r"|\bin chat\b|\bthis message\b", re.I)),
    # Operator ruling 2026-09-24: "AI" and "slop" are near-certain captcha
    # words, so this group is worth _MIN_SIGNALS by itself (_SIGNAL_WEIGHTS):
    # "No AI slop. Type "x"" is answered. The answer is still required - the
    # words alone send nothing. Its own group rather than part of "human",
    # so "no AI bots" counts both. Case-insensitive although "ai" is also
    # Italian ("to the"): an Italian message still needs a second group AND an
    # English introducer before a set-apart phrase. "sloppy" is ordinary
    # English ("sloppy tagging") and is not matched.
    ("ai", re.compile(r"\bA\.?I\b|\bslop(?:s|pers?)?\b", re.I)),
)
_MIN_SIGNALS = 2
# Groups worth more than one. Every other group, and "operator", is worth 1.
_SIGNAL_WEIGHTS = {"ai": 2}

# A word that introduces the answer: an instruction to send something, or a
# noun naming the thing to send. "typed" and "saying" are deliberately not
# here - "the word you typed" is a person talking about a captcha, not one.
_INTRODUCER = re.compile(
    r"\b(?:type|say|write|enter|send|reply|respond|answer|repeat|copy|paste"
    r"|input|word|phrase|code|codeword|password|passphrase|passcode|keyword"
    r"|secret)s?\b", re.I)

# How far an answer may sit after its introducer: "type the following phrase
# into this chat: X" is five words. Past this the phrase is just something
# else the host happened to quote.
_MAX_INTRODUCER_GAP_WORDS = 6

# A sentence ends between the introducer and the phrase: "...added to my
# whitelist. <Please reshare what you download>" is a request, not the answer.
_SENTENCE_END = re.compile(r"[.!?;]+(?=\s|$)")

# A quoted phrase. The closing quote must belong to the same family as the
# opening one: an apostrophe in "don't stop" once closed the capture and we
# sent 'don'. A single-quoted capture also refuses to close on a quote that
# runs straight into a letter: 'don't' is ambiguous, and no answer is better
# than a wrong one. Nor may one OPEN straight after a letter - that quote is an
# apostrophe, and since phrases are found anywhere in the message rather than
# only after "type", 'don't' would otherwise yield the 't'.
_QUOTED = (r'(?:["“”]([^"“”]{1,40})["“”]'
           r'|(?<![A-Za-z])[\'‘’]([^\'‘’]{1,40})[\'‘’](?![A-Za-z]))')

# Every way a host has been seen - or could plausibly choose - to set a phrase
# apart. Brackets are symmetric here even where no host uses them yet: which
# delimiter a reworded plugin picks is exactly the kind of detail that varies.
_DELIMITED = tuple(re.compile(p) for p in (
    _QUOTED,
    r"<\s*([^<>]{1,40}?)\s*>",
    r">\s*([^<>]{1,40}?)\s*<",
    r"\[\s*([^\[\]]{1,40}?)\s*\]",
    r"\(\s*([^()]{1,40}?)\s*\)",
    r"\{\s*([^{}]{1,40}?)\s*\}",
    r"«\s*([^«»]{1,40}?)\s*»",
    r"`\s*([^`]{1,40}?)\s*`",
    r"\*+\s*([^*]{1,40}?)\s*\*+",
))

# "...the word: sparrow." A colon introduces whatever follows. A URL's "://"
# needs no special case: "//host/..." never passes is_safe_codeword.
_COLON = re.compile(r":\s*")

# Unquoted, nothing marks where a colon's answer ends, and hosts run on past
# it: "the code: 7734 exactly", "the word: sparrow to get whitelisted", "the
# phrase: Ab-So-Lutely (case sensitive)". The answer stops at the end of the
# sentence, an aside, or a clause word; trailing filler is then dropped. A
# codeword phrase that itself contains "to" or "and" gets cut short - a host
# using one has every reason to quote it, and most do.
_COLON_ANSWER_END = re.compile(
    r"[.!?;,]+(?=\s|$)|\s[-–—(\[<{«]"
    r"|\s(?:to|and|then|in|into|if|so|or|when|before|after|as|for|within)\s",
    re.I)
_TRAILING_FILLER = re.compile(
    r"(?:\s+(?:exactly|please|pls|thanks|thank you|thx|only|now|here))+$", re.I)

# The extracted codeword is a stranger's text that our account is about to
# send, so it must be a short run of plain alphanumeric-ish words. Hosts do set
# phrases ("i am robot"), which a single-token guard refused as unsafe, so up to
# _MAX_CODEWORD_WORDS words are allowed. The reply only ever goes back to the
# peer that asked; what the guard exists to stop is a link, or a long blob.
_WORD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+'-]{0,31}$")
_MAX_CODEWORD_WORDS = 6
_MAX_CODEWORD_LENGTH = 40


def normalize_message(text):
    """NFC-normalise, then collapse all runs of whitespace to single spaces."""
    if text is None:
        return ""
    return " ".join(unicodedata.normalize("NFC", str(text)).split())


def is_safe_codeword(word):
    """True when `word` is safe to send verbatim from the operator's account."""
    if not word or not isinstance(word, str):
        return False
    if len(word) > _MAX_CODEWORD_LENGTH:
        return False
    lowered = word.lower()
    if "http" in lowered or "www." in lowered:
        return False
    # split(" "), not split(): a tab, a newline or a double space is not a
    # separator the host could have meant, so it fails the per-word match.
    words = word.split(" ")
    if len(words) > _MAX_CODEWORD_WORDS:
        return False
    return all(_WORD_RE.match(w) for w in words)


def captcha_signals(text, extra_cues=()):
    """The names of the _SIGNALS groups (plus "operator") that `text` hits."""
    normalized = normalize_message(text)
    hits = [name for name, pattern in _SIGNALS if pattern.search(normalized)]
    lowered = normalized.lower()
    if any(cue.lower() in lowered for cue in extra_cues if cue):
        hits.append("operator")
    return hits


def _clean(phrase):
    return phrase.strip().strip(".,!?;:").strip()


def _candidates(normalized):
    """
    Every phrase the message sets apart, as (start, phrase, kind) - where
    `start` is where the phrase's delimiter begins, which is what the
    introducer's distance is measured to.
    """
    found = []
    for pattern in _DELIMITED:
        for match in pattern.finditer(normalized):
            # _QUOTED has one group per quote family; exactly one took part.
            phrase = next(g for g in match.groups() if g is not None)
            found.append((match.start(), _clean(phrase), "delimited"))
    for match in _COLON.finditer(normalized):
        rest = normalized[match.end():]
        if not rest or rest[0] in "\"“”'‘’<>[({«`*":
            continue  # a delimited phrase after the colon is already a candidate
        end = _COLON_ANSWER_END.search(rest)
        phrase = _clean(rest[:end.start()] if end else rest)
        trimmed = _TRAILING_FILLER.sub("", phrase)
        if trimmed:
            phrase = _clean(trimmed)
        # Still too long to be a codeword: its first word is the one reading
        # that holds for the common single-word case.
        if len(phrase.split(" ")) > _MAX_CODEWORD_WORDS:
            phrase = _clean(phrase.split(" ")[0])
        found.append((match.start(), phrase, "colon"))
    return found


def _introducer_for(normalized, start):
    """
    The introducer nearest before `start` and the number of words between,
    or (None, None) when there is none close enough in the same sentence.
    """
    nearest = None
    for match in _INTRODUCER.finditer(normalized, 0, start):
        nearest = match
    if nearest is None:
        return None, None
    gap = normalized[nearest.end():start]
    if _SENTENCE_END.search(gap):
        return None, None
    words = len(gap.split())
    if words > _MAX_INTRODUCER_GAP_WORDS:
        return None, None
    return nearest.group(0).lower(), words


def extract_codeword(text, extra_cues=()):
    """
    Pull the codeword out of a message that looks like a challenge.

    Returns (word, reason). `word` is None whenever we must not reply; `reason`
    is a short tag for the log. Requires the message to read like a challenge
    AND to contain an introduced phrase AND that phrase to be safe to send -
    any one missing refuses.

    When several phrases qualify, the one closest to its introducer wins:
    `type "Spain2026WC" ... <Please reshare what you download>` answers with
    the codeword, not the request.
    """
    normalized = normalize_message(text)
    if not normalized:
        return None, "empty"

    introduced = []
    for start, phrase, kind in _candidates(normalized):
        introducer, gap = _introducer_for(normalized, start)
        if introducer is not None:
            introduced.append((gap, start, phrase, kind, introducer))
    introduced.sort(key=lambda c: (c[0], c[1]))
    safe = [c for c in introduced if is_safe_codeword(c[2])]

    signals = captcha_signals(normalized, extra_cues)
    if sum(_SIGNAL_WEIGHTS.get(s, 1) for s in signals) < _MIN_SIGNALS:
        # Say whether an answer WAS there. That is the one refusal worth the
        # operator's attention - probably a host whose wording lands in too
        # few groups - and a plain "no cue" is every ordinary chat message.
        if safe:
            return None, "pattern without cue"
        return None, "no cue"
    if not introduced:
        return None, "no pattern"
    if not safe:
        return None, f"unsafe word: {introduced[0][2]!r}"
    _, _, word, kind, introducer = safe[0]
    return word, f"{kind} after {introducer!r}; {'+'.join(signals)}"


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
        # Copy-on-write, NOT an in-place delete. This runs on the responder
        # thread while monitor.py's rejection path is the other writer, and that
        # path hands the live dict straight to json.dump (monitor.py:453).
        # Deleting a key mid-dump raises RuntimeError("dictionary changed size
        # during iteration") - which save_rejections does not catch, since it
        # handles OSError only, so it would escape into the monitor loop. The
        # same trap persistence.py:350 documents for the download blocklist.
        #
        # Rebinding instead means we never mutate a dict another thread may be
        # iterating, and we only ever dump a dict nobody else holds. The residual
        # race is a lost update - a rejection recorded between the snapshot and
        # the rebind - which is benign and self-heals on the peer's next refusal.
        if username in soularr.user_rejections:
            remaining = {u: v for u, v in soularr.user_rejections.items()
                         if u != username}
            soularr.user_rejections = remaining
            soularr.save_rejections(soularr.rejections_path, remaining)
            changed.append("rejections")
    except Exception:
        logger.warning(f"Could not clear the rejection tally for {username}", exc_info=True)

    try:
        # Operate on the LIVE in-memory blocklist, not a fresh copy loaded from
        # disk. search.py:438, failures.py:266 and backlog.py:261 all consult
        # soularr.download_blocklist, never the file - so editing a disk copy
        # would leave the running daemon still skipping this peer until a
        # restart, and the write would clobber blocks recorded since the read.
        #
        # Mutating in place is safe here (unlike the rejection tally above)
        # because every writer AND save_download_blocklist itself take
        # download_blocklist_lock. The save is called outside the lock: never
        # hold a lock across a disk write.
        with soularr.download_blocklist_lock:
            # Match on the stored username rather than splitting the key: the
            # key is "{album_id}|{username}" and a '|' inside a username would
            # break a split.
            doomed = [k for k, v in soularr.download_blocklist.items()
                      if isinstance(v, dict) and v.get("username") == username]
            for key in doomed:
                soularr.download_blocklist.pop(key, None)
        if doomed:
            soularr.save_download_blocklist(
                soularr.download_blocklist_path, soularr.download_blocklist)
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


# (username, message_id) pairs whose refusal has already been reported at
# WARNING this run. Process-local and capped: it exists to stop a log flood, so
# losing it on restart (one more line per message) is harmless, and it must not
# grow without bound on a daemon that runs for weeks.
_reported_refusals = set()
_MAX_REPORTED_REFUSALS = 500


def _log_refusal_once(username, message_id, reason, text):
    """WARN about a message we recognised but refused - once per message."""
    key = (username, message_id)
    if key in _reported_refusals:
        logger.debug(f"Still not answering {username} ({reason}).")
        return
    if len(_reported_refusals) >= _MAX_REPORTED_REFUSALS:
        _reported_refusals.clear()
    _reported_refusals.add(key)
    logger.warning(
        f"Not answering {username} ({reason}). Full message: "
        f"{normalize_message(text)!r}")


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
            #
            # ONCE each, though. We never acknowledge a message we did not
            # answer, so slskd hands it back on every poll - and the operator's
            # own slskd already holds three such bot messages, which at a 60s
            # interval is ~4,300 duplicate WARNING lines a day drowning exactly
            # the signal this logging exists to surface.
            if reason in ("no pattern", "pattern without cue") \
                    or reason.startswith("unsafe word"):
                _log_refusal_once(username, message.get("id"), reason,
                                  message.get("message"))
            continue
        if not should_reply(state, username, word, soularr.chat_reply_cooldown_hours):
            logger.debug(f"Already answered {username} with {word!r}; skipping.")
            continue

        # slskd_api does not raise on an HTTP error: send() returns
        # response.ok. slskd answers 500 when it is not logged in to the
        # Soulseek server (a reconnect, say). Treating that as sent recorded the
        # word and acknowledged the prompt, so the host got nothing and every
        # re-prompt with the same word was suppressed for the whole cooldown.
        # Leave everything untouched instead: the prompt stays unacknowledged
        # and the next poll tries again.
        if not soularr.slskd.conversations.send(username, word):
            logger.warning(
                f"slskd refused to send {username} the captcha answer {word!r}; "
                f"will retry next poll.")
            return False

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

            # Acknowledge ONLY the challenge we answered, never the whole
            # conversation: acknowledging is visible in the operator's slskd UI,
            # and acknowledge_all would also mark read a personal note sent
            # alongside the challenge - which they would then never see.
            try:
                soularr.slskd.conversations.acknowledge(username, message.get("id"))
            except Exception:
                logger.debug(
                    f"Could not acknowledge message from {username}", exc_info=True)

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
    enabled = bool(soularr.enable_chat_captcha)
    logger.info(
        f"Chat captcha responder started (polling every {soularr.chat_poll_interval}s"
        + ("" if enabled else "; idle until [Chat] enable_chat_captcha is True") + ")")
    while not soularr.shutdown_event.is_set():
        now_enabled = bool(soularr.enable_chat_captcha)
        if now_enabled != enabled:
            enabled = now_enabled
            logger.info("Chat captcha responder "
                        + ("enabled" if enabled else "disabled") + " by config reload.")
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
    """Start the responder. Returns the thread.

    ALWAYS started, enabled or not: poll_conversations_once does nothing while
    [Chat] enable_chat_captcha is False, and this is the only place the thread
    is created. Started only when enabled, a False -> True hot reload did
    nothing at all until a restart (config drive 2026-09-28, F-13).
    """
    thread = threading.Thread(
        target=chat_captcha_worker, name="chat-captcha", daemon=True)
    thread.start()
    return thread
