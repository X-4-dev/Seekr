"""
Chat captcha auto-responder.

The corpus in tests/fixtures/chat_captcha_corpus.json is REAL traffic:
16 challenge prompts the operator received, and 8 messages captured from a live
slskd 0.25.1.0 on 2026-08-26 (none of which are captchas). Peer usernames are
pseudonymised; only the message text is evidence. Do not "clean up" these
strings - their exact punctuation is the thing under test.
"""
import json
import os

import pytest

import soularr
from soularr import chat_captcha

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "chat_captcha_corpus.json")


def _corpus():
    with open(FIXTURE, encoding="utf-8") as fh:
        return json.load(fh)


# The words the 16 real challenges are known to carry, in file order.
EXPECTED_WORDS = [
    "sparrow", "download", "IAmHuman", "rockstar", "download", "whitecrow",
    "paperclip", "Spain2026WC", "waffles", "overdrive", "felicity", "download",
    "download", "i am robot", "open the gate for me", "Ab-So-Lutely",
]


def test_extracts_every_real_challenge():
    challenges = _corpus()["challenges"]
    assert len(challenges) == 16, "fixture lost messages"
    got = [chat_captcha.extract_codeword(m)[0] for m in challenges]
    assert got == EXPECTED_WORDS


def test_no_false_positive_on_real_live_traffic():
    """
    The 8 messages actually sitting unread in the test account. None are
    captchas.

    Three of them (peer03, peer06, peer08) use challenge vocabulary - they all
    say "...would like to download from me again" - and are refused because
    they set no phrase apart to answer with. Measured: a vocabulary-only gate
    would have sent three wrong replies to real people. That is what this test
    is guarding.
    """
    for msg in _corpus()["live_negatives"]:
        word, reason = chat_captcha.extract_codeword(msg["message"])
        assert word is None, f"false positive on {msg['peer']}: {word!r} ({reason})"


def test_case_and_digits_are_preserved():
    text = 'ProveIt: please type "Spain2026WC" in this chat to be added to my whitelist.'
    assert chat_captcha.extract_codeword(text)[0] == "Spain2026WC"


def test_cue_without_pattern_is_refused():
    word, reason = chat_captcha.extract_codeword(
        "Please consider sharing more files if you would like to download from "
        "me again. This is an automated message."
    )
    assert word is None
    assert reason == "no pattern"


def test_pattern_without_cue_is_refused():
    word, reason = chat_captcha.extract_codeword('please type "download"')
    assert word is None
    assert reason == "pattern without cue"


def test_ordinary_chat_is_refused_as_no_cue():
    assert chat_captcha.extract_codeword("thanks for the files!") == (None, "no cue")


@pytest.mark.parametrize("hostile", [
    'please type "one two three four five six seven" in this chat to be added to my whitelist',
    'please type "go to www.evil.example" in this chat to be added to my whitelist',
    'please type "http://evil.example/pwn" in this chat to be added to my whitelist',
    'please type "' + "A" * 60 + '" in this chat to be added to my whitelist',
    'please type "" in this chat to be added to my whitelist',
    'please type "-startswithdash" in this chat to be added to my whitelist',
])
def test_hostile_words_are_never_returned(hostile):
    assert chat_captcha.extract_codeword(hostile)[0] is None


def test_extra_cues_extend_the_gate():
    text = 'Bot: please type "banana" to be let in'
    assert chat_captcha.extract_codeword(text)[0] is None
    assert chat_captcha.extract_codeword(text, extra_cues=("to be let in",))[0] == "banana"


@pytest.mark.parametrize("word,ok", [
    ("download", True), ("Spain2026WC", True), ("a", True), ("A" * 32, True),
    ("A" * 33, False), ("", False), (None, False), ("two words", True),
    ("i am robot", True), ("don't stop", True), ("a b c d e f", True),
    ("a b c d e f g", False), ("two  spaces", False), ("tab	word", False),
    ("x " + "A" * 39, False), ("go www.evil.example", False),
    ("-lead", False), ("http://x", False), ("semi;colon", False),
])
def test_word_guard(word, ok):
    assert chat_captcha.is_safe_codeword(word) is ok


def test_normalize_collapses_whitespace_and_nfc():
    assert chat_captcha.normalize_message("  a\t\n b  ") == "a b"
    assert chat_captcha.normalize_message(None) == ""


def test_chat_config_defaults_are_conservative(s):
    """
    Off by default in code: an instance that pulls this image without opting in
    must never send a message.
    """
    assert s.enable_chat_captcha is False
    assert s.chat_poll_interval == 60
    assert s.chat_reply_cooldown_hours == 24
    assert s.chat_clear_bans_on_verify is True
    assert tuple(s.chat_extra_cues) == ()


def test_chat_section_is_read_from_config(tmp_path, monkeypatch, s):
    import configparser
    from soularr import config_loader

    cfg = configparser.ConfigParser()
    cfg.read_dict({"Chat": {
        "enable_chat_captcha": "True",
        "chat_poll_interval": "30",
        "chat_reply_cooldown_hours": "6",
        "chat_clear_bans_on_verify": "False",
        "chat_extra_cues": "to be let in, say the magic word",
    }})
    config_loader.load_chat_settings(cfg)

    assert s.enable_chat_captcha is True
    assert s.chat_poll_interval == 30
    assert s.chat_reply_cooldown_hours == 6
    assert s.chat_clear_bans_on_verify is False
    assert tuple(s.chat_extra_cues) == ("to be let in", "say the magic word")


def test_chat_section_absent_keeps_defaults(s):
    import configparser
    from soularr import config_loader

    config_loader.load_chat_settings(configparser.ConfigParser())
    assert s.enable_chat_captcha is False
    assert s.chat_poll_interval == 60


def test_state_round_trips(s):
    state = {"answered": {"bob": {"word": "waffles", "at": 1756200000.0, "message_id": 7}}}
    s.save_chat_captcha_state(s.chat_captcha_path, state)
    assert s.load_chat_captcha_state(s.chat_captcha_path) == state


def test_state_missing_file_is_empty(s):
    assert s.load_chat_captcha_state(s.chat_captcha_path) == {"answered": {}}


def test_state_corrupt_file_is_empty(s):
    with open(s.chat_captcha_path, "w", encoding="utf-8") as fh:
        fh.write("{not json")
    assert s.load_chat_captcha_state(s.chat_captcha_path) == {"answered": {}}


def test_should_reply_first_time():
    assert chat_captcha.should_reply({"answered": {}}, "bob", "waffles", 24) is True


def test_same_word_inside_cooldown_is_suppressed():
    state = {"answered": {}}
    chat_captcha.record_reply(state, "bob", "waffles", 7, now=1000.0)
    assert chat_captcha.should_reply(state, "bob", "waffles", 24, now=1000.0 + 3600) is False


def test_same_word_after_cooldown_replies_again():
    state = {"answered": {}}
    chat_captcha.record_reply(state, "bob", "waffles", 7, now=1000.0)
    later = 1000.0 + (25 * 3600)
    assert chat_captcha.should_reply(state, "bob", "waffles", 24, now=later) is True


def test_new_word_from_same_peer_is_answered_but_not_instantly():
    """
    Hosts rotate their codeword, so a changed word is a fresh challenge and is
    answered well inside the same-word cooldown - but not within
    MIN_REPLY_INTERVAL_SECONDS of the last thing we sent this peer, or a peer
    rotating the word every poll could farm us for a message per poll.
    """
    state = {"answered": {}}
    chat_captcha.record_reply(state, "bob", "waffles", 7, now=1000.0)
    assert chat_captcha.should_reply(state, "bob", "overdrive", 24, now=1001.0) is False
    after_floor = 1000.0 + chat_captcha.MIN_REPLY_INTERVAL_SECONDS + 1
    assert chat_captcha.should_reply(state, "bob", "overdrive", 24, now=after_floor) is True


def test_replayed_prompt_after_restart_is_not_reanswered(s):
    """
    slskd sets wasReplayed on messages it re-presents from its own database
    after a restart. Without persisted state we would re-answer every
    historical prompt on every restart.
    """
    state = {"answered": {}}
    chat_captcha.record_reply(state, "bob", "waffles", 7, now=1000.0)
    s.save_chat_captcha_state(s.chat_captcha_path, state)
    reloaded = s.load_chat_captcha_state(s.chat_captcha_path)
    assert chat_captcha.should_reply(reloaded, "bob", "waffles", 24, now=1100.0) is False


def test_clear_peer_bans_removes_from_all_three_stores(s, monkeypatch):
    s.save_rejected_users(s.rejected_users_path, {"bob": "2026-08-01 00:00:00", "eve": "2026-08-01 00:00:00"})
    s.user_rejections = {"bob": ["2026-08-01 00:00:00"], "eve": ["2026-08-01 00:00:00"]}
    s.save_rejections(s.rejections_path, s.user_rejections)
    # Seed the LIVE blocklist, not just the file: that is what the running
    # daemon consults, and clearing it is the whole point.
    s.download_blocklist = {
        "10|bob": {"album_id": 10, "username": "bob", "failures": 3, "blocked_at": "2026-08-01 00:00:00"},
        "11|bob": {"album_id": 11, "username": "bob", "failures": 1, "blocked_at": "2026-08-01 00:00:00"},
        "10|eve": {"album_id": 10, "username": "eve", "failures": 2, "blocked_at": "2026-08-01 00:00:00"},
    }
    s.save_download_blocklist(s.download_blocklist_path, s.download_blocklist)

    changed = chat_captcha.clear_peer_bans("bob")

    assert "bob" not in s.load_rejected_users(s.rejected_users_path, 0)
    assert "eve" in s.load_rejected_users(s.rejected_users_path, 0)
    assert "bob" not in s.user_rejections
    assert "eve" in s.user_rejections
    assert set(s.download_blocklist) == {"10|eve"}
    remaining = s.load_download_blocklist(s.download_blocklist_path, 0)
    assert set(remaining) == {"10|eve"}
    assert set(changed) == {"rejected_users", "rejections", "download_blocklist"}


def test_clear_peer_bans_is_a_noop_for_an_unbanned_peer(s):
    assert chat_captcha.clear_peer_bans("nobody") == []


def test_clear_peer_bans_releases_the_live_ignored_list(s, monkeypatch):
    import configparser
    cfg = configparser.ConfigParser()
    cfg.read_dict({"Search Settings": {"ignored_users": "some_username"}})
    monkeypatch.setattr(s, "config", cfg)
    s.save_rejected_users(s.rejected_users_path, {"bob": "2026-08-01 00:00:00"})
    s.refresh_ignored_users()
    assert "bob" in s.ignored_users

    chat_captcha.clear_peer_bans("bob")

    assert "bob" not in s.ignored_users


def test_clear_peer_bans_never_releases_a_manual_config_block(s, monkeypatch):
    """
    A username the operator put in config.ini's ignored_users is a deliberate,
    permanent block. refresh_ignored_users re-adds it on every rebuild, and a
    captcha reply must not silently override the operator's decision.
    """
    import configparser
    cfg = configparser.ConfigParser()
    cfg.read_dict({"Search Settings": {"ignored_users": "some_username"}})
    monkeypatch.setattr(s, "config", cfg)

    chat_captcha.clear_peer_bans("some_username")
    s.refresh_ignored_users()

    assert "some_username" in s.ignored_users


def test_clear_peer_bans_survives_a_broken_store(s, monkeypatch):
    """A failure in one store must not stop the others being cleared."""
    def boom(*_a, **_kw):
        raise OSError("disk on fire")
    monkeypatch.setattr(s, "load_rejected_users", boom)
    s.user_rejections = {"bob": ["2026-08-01 00:00:00"]}

    changed = chat_captcha.clear_peer_bans("bob")

    assert "bob" not in s.user_rejections
    assert "rejections" in changed


CHALLENGE = ('ProveIt: To prove you are a human downloading these files, please '
             'type "waffles" in this chat to be added to my whitelist.')


def _msg(username, message, direction="In", mid=1):
    return {"timestamp": "2026-08-19T14:58:06Z", "id": mid, "username": username,
            "direction": direction, "message": message,
            "isAcknowledged": False, "wasReplayed": False}


@pytest.fixture
def wired(s, mock_slskd, monkeypatch):
    """slskd mock with one challenging peer, and the responder enabled."""
    monkeypatch.setattr(s, "enable_chat_captcha", True)
    monkeypatch.setattr(chat_captcha, "_own_username", "me")
    mock_slskd.options.get.return_value = {"soulseek": {"username": "me"}}
    mock_slskd.conversations.get_all.return_value = [
        {"username": "bob", "isActive": True, "unAcknowledgedMessageCount": 1,
         "hasUnAcknowledgedMessages": True}]
    mock_slskd.conversations.get_messages.return_value = [_msg("bob", CHALLENGE)]
    return mock_slskd


def test_replies_with_the_bare_codeword(wired):
    assert chat_captcha.poll_conversations_once() == 1
    wired.conversations.send.assert_called_once_with("bob", "waffles")


def test_acknowledges_only_after_a_successful_send(wired):
    chat_captcha.poll_conversations_once()
    wired.conversations.acknowledge.assert_called_once_with("bob", 1)


def test_does_not_acknowledge_when_the_send_fails(wired):
    wired.conversations.send.side_effect = RuntimeError("network down")
    assert chat_captcha.poll_conversations_once() == 0
    wired.conversations.acknowledge.assert_not_called()
    wired.conversations.acknowledge_all.assert_not_called()


def test_does_not_acknowledge_a_message_we_chose_not_to_answer(wired):
    """Unanswered messages stay unread so the operator still sees them."""
    wired.conversations.get_messages.return_value = [_msg("bob", "thanks for the files!")]
    assert chat_captcha.poll_conversations_once() == 0
    wired.conversations.acknowledge.assert_not_called()
    wired.conversations.acknowledge_all.assert_not_called()
    wired.conversations.send.assert_not_called()


def test_ignores_outgoing_messages(wired):
    """
    Our own replies come back in the same listing with direction "Out" (and
    id 0). Answering one would be the responder talking to itself.
    """
    wired.conversations.get_messages.return_value = [
        _msg("bob", CHALLENGE, direction="Out", mid=0)]
    assert chat_captcha.poll_conversations_once() == 0
    wired.conversations.send.assert_not_called()


def test_skips_our_own_conversation(wired):
    """A PM sent to our own username round-trips back to us as an In message."""
    wired.conversations.get_all.return_value = [
        {"username": "me", "isActive": True, "unAcknowledgedMessageCount": 1,
         "hasUnAcknowledgedMessages": True}]
    wired.conversations.get_messages.return_value = [_msg("me", CHALLENGE)]
    assert chat_captcha.poll_conversations_once() == 0
    wired.conversations.send.assert_not_called()


def test_does_not_reply_twice_to_the_same_word(wired):
    assert chat_captcha.poll_conversations_once() == 1
    assert chat_captcha.poll_conversations_once() == 0
    assert wired.conversations.send.call_count == 1


def test_replies_again_when_the_host_rotates_the_word(wired, s):
    chat_captcha.poll_conversations_once()

    # Backdate the persisted reply past the anti-relay floor, the way real
    # elapsed time would, so this exercises rotation rather than the floor.
    state = s.load_chat_captcha_state(s.chat_captcha_path)
    state["answered"]["bob"]["at"] -= chat_captcha.MIN_REPLY_INTERVAL_SECONDS + 1
    s.save_chat_captcha_state(s.chat_captcha_path, state)

    rotated = CHALLENGE.replace("waffles", "overdrive")
    wired.conversations.get_messages.return_value = [_msg("bob", rotated, mid=2)]
    assert chat_captcha.poll_conversations_once() == 1
    assert wired.conversations.send.call_args[0] == ("bob", "overdrive")


def test_one_broken_peer_does_not_stop_the_others(wired):
    wired.conversations.get_all.return_value = [
        {"username": "broken", "hasUnAcknowledgedMessages": True},
        {"username": "bob", "hasUnAcknowledgedMessages": True}]

    def messages(username, **_kw):
        if username == "broken":
            raise RuntimeError("peer exploded")
        return [_msg("bob", CHALLENGE)]

    wired.conversations.get_messages.side_effect = messages
    assert chat_captcha.poll_conversations_once() == 1
    wired.conversations.send.assert_called_once_with("bob", "waffles")


def test_clears_bans_on_success(wired, s, monkeypatch):
    called = []
    monkeypatch.setattr(chat_captcha, "clear_peer_bans", lambda u: called.append(u) or [])
    chat_captcha.poll_conversations_once()
    assert called == ["bob"]


def test_ban_clearing_can_be_turned_off(wired, s, monkeypatch):
    monkeypatch.setattr(s, "chat_clear_bans_on_verify", False)
    called = []
    monkeypatch.setattr(chat_captcha, "clear_peer_bans", lambda u: called.append(u) or [])
    chat_captcha.poll_conversations_once()
    assert called == []
    wired.conversations.send.assert_called_once()


def test_disabled_responder_does_nothing(wired, s, monkeypatch):
    monkeypatch.setattr(s, "enable_chat_captcha", False)
    assert chat_captcha.poll_conversations_once() == 0
    wired.conversations.get_all.assert_not_called()


def test_worker_stops_on_shutdown(s, monkeypatch):
    monkeypatch.setattr(s, "enable_chat_captcha", True)
    monkeypatch.setattr(s, "chat_poll_interval", 0)
    calls = []

    def one_pass():
        calls.append(1)
        s.shutdown_event.set()
        return 0

    monkeypatch.setattr(chat_captcha, "poll_conversations_once", one_pass)
    chat_captcha.chat_captcha_worker()
    assert calls == [1]


def test_worker_survives_a_failing_pass(s, monkeypatch):
    monkeypatch.setattr(s, "enable_chat_captcha", True)
    monkeypatch.setattr(s, "chat_poll_interval", 0)
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("slskd went away")
        s.shutdown_event.set()
        return 0

    monkeypatch.setattr(chat_captcha, "poll_conversations_once", flaky)
    chat_captcha.chat_captcha_worker()
    assert len(calls) == 2


def test_thread_started_even_when_disabled(s, monkeypatch):
    """F-13 (config drive 2026-09-28): started only when enabled, a False ->
    True hot reload never started the responder. It now always runs and does
    nothing while the flag is off, so the flag can be flipped either way."""
    monkeypatch.setattr(s, "enable_chat_captcha", False)
    monkeypatch.setattr(s, "chat_poll_interval", 0)
    polled = []

    def poll():
        polled.append(s.enable_chat_captcha)
        if len(polled) == 1:
            s.enable_chat_captcha = True       # the hot reload
        else:
            s.shutdown_event.set()
        return 0

    monkeypatch.setattr(chat_captcha, "poll_conversations_once", poll)
    thread = chat_captcha.start_chat_captcha_thread()
    assert thread is not None
    thread.join(timeout=5)
    assert polled == [False, True]


def test_thread_started_when_enabled(s, monkeypatch):
    monkeypatch.setattr(s, "enable_chat_captcha", True)
    monkeypatch.setattr(s, "chat_poll_interval", 0)
    monkeypatch.setattr(chat_captcha, "poll_conversations_once",
                        lambda: s.shutdown_event.set() or 0)
    thread = chat_captcha.start_chat_captcha_thread()
    assert thread is not None
    thread.join(timeout=5)
    assert not thread.is_alive()


def test_a_sent_reply_is_always_recorded(wired, monkeypatch):
    """
    Once the message is out we MUST record it, whatever else fails afterwards.
    An unrecorded send is a send we repeat on the next poll - which is the
    reply loop this feature exists to avoid.
    """
    real = chat_captcha.record_reply
    calls = {"n": 0}

    def flaky(*a, **kw):
        calls["n"] += 1
        result = real(*a, **kw)
        if calls["n"] == 1:
            raise RuntimeError("something after the send exploded")
        return result

    monkeypatch.setattr(chat_captcha, "record_reply", flaky)
    chat_captcha.poll_conversations_once()
    chat_captcha.poll_conversations_once()
    assert wired.conversations.send.call_count == 1


def test_a_peer_rotating_the_word_cannot_use_us_as_a_relay(wired, s):
    """
    A changed codeword is answered immediately, which a hostile peer could farm
    by rotating the word every poll - turning the account into a message relay
    aimed at itself. The floor bounds that without blocking a genuine rotation.
    """
    for i in range(20):
        wired.conversations.get_messages.return_value = [
            _msg("bob", CHALLENGE.replace("waffles", f"word{i}"), mid=i)]
        chat_captcha.poll_conversations_once()
    assert wired.conversations.send.call_count == 1


def test_a_genuine_rotation_is_answered_once_the_floor_has_passed():
    """The floor delays a changed word; it must not refuse it forever."""
    state = {"answered": {}}
    chat_captcha.record_reply(state, "bob", "waffles", 7, now=1000.0)
    just_after = 1000.0 + chat_captcha.MIN_REPLY_INTERVAL_SECONDS + 1
    assert chat_captcha.should_reply(state, "bob", "overdrive", 24, now=just_after) is True


def test_the_floor_does_not_apply_across_different_peers(wired, s):
    """One peer's reply must not silence another peer's genuine challenge."""
    wired.conversations.get_all.return_value = [
        {"username": "bob"}, {"username": "carol"}]
    wired.conversations.get_messages.side_effect = lambda u, **kw: [
        _msg(u, CHALLENGE.replace("waffles", f"word-{u}"))]
    assert chat_captcha.poll_conversations_once() == 2


def test_clearing_the_tally_never_mutates_the_shared_dict(s):
    """
    The responder is a SECOND writer to soularr.user_rejections - monitor.py's
    rejection path is the first, and it hands the live dict straight to
    json.dump (monitor.py:453). Deleting a key while that dump iterates raises
    RuntimeError("dictionary changed size during iteration"), which
    save_rejections does NOT catch (it handles OSError only), so it would
    escape into the monitor loop.

    So we must rebind a copy rather than mutate in place. Asserting on object
    identity is the deterministic way to test that; racing threads is not.
    """
    original = {"bob": ["2026-08-01 00:00:00"], "eve": ["2026-08-01 00:00:00"]}
    s.user_rejections = original
    snapshot = dict(original)

    chat_captcha.clear_peer_bans("bob")

    assert original == snapshot, "mutated the dict another thread may be dumping"
    assert s.user_rejections is not original, "must rebind a fresh dict"
    assert "bob" not in s.user_rejections
    assert "eve" in s.user_rejections


def test_clearing_blocks_releases_the_peer_in_the_RUNNING_daemon(s):
    """
    search.py:438, failures.py:266 and backlog.py:261 all consult the in-memory
    soularr.download_blocklist, never the file. Editing a fresh copy loaded from
    disk leaves the running daemon still skipping the peer until a restart -
    which defeats the point of clearing the ban at all.
    """
    s.download_blocklist = {
        "10|bob": {"album_id": 10, "username": "bob", "failures": 3,
                   "blocked_at": "2026-08-01 00:00:00"},
        "10|eve": {"album_id": 10, "username": "eve", "failures": 2,
                   "blocked_at": "2026-08-01 00:00:00"},
    }
    s.save_download_blocklist(s.download_blocklist_path, s.download_blocklist)

    chat_captcha.clear_peer_bans("bob")

    assert not s.is_album_user_blocked(s.download_blocklist, 10, "bob", 1), \
        "peer still blocked in memory - the running daemon will keep skipping it"
    assert s.is_album_user_blocked(s.download_blocklist, 10, "eve", 1), \
        "cleared the wrong peer"
    assert set(s.load_download_blocklist(s.download_blocklist_path, 0)) == {"10|eve"}


@pytest.mark.parametrize("human", [
    "can you verify - I couldn't read the word you typed?",
    "sorry, what was the word you wanted? in this chat I mean",
    "whats the word on that whitelist thing you mentioned",
])
def test_ordinary_human_sentences_are_never_answered(human):
    """
    P2 used to capture whatever token followed "the word", with no imperative
    and no colon required. Combined with the bare cue "verify", the message
    "can you verify - I couldn't read the word you typed?" yielded 'you' and we
    replied 'you' to a real person. Requiring the colon is what closes it.
    """
    word, reason = chat_captcha.extract_codeword(human)
    assert word is None, f"would have replied {word!r} to a human ({reason})"


def test_the_colon_form_still_extracts_the_real_family_b_message():
    """The one real non-ProveIt challenge in the corpus must still work."""
    real = ("Hi example_user! To download from me, reply to this message with "
            "the word: sparrow. Then retry your download.")
    assert chat_captcha.extract_codeword(real)[0] == "sparrow"


def test_a_refusal_is_only_logged_loudly_once(wired, caplog):
    """
    The operator's live slskd holds 3 bot messages that match a cue and yield no
    word. Logging each at WARNING every poll is ~4,300 duplicate lines a day,
    which drowns the signal this logging exists to collect.
    """
    import logging
    wired.conversations.get_messages.return_value = [
        _msg("bob", "Automated: if you would like to download from me again, "
                    "share more", mid=99)]
    with caplog.at_level(logging.WARNING, logger="soularr"):
        for _ in range(5):
            chat_captcha.poll_conversations_once()
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1, f"logged {len(warnings)} times, expected once"


def test_poll_interval_is_floored(s):
    import configparser
    from soularr import config_loader
    cfg = configparser.ConfigParser()
    cfg.read_dict({"Chat": {"chat_poll_interval": "0"}})
    config_loader.load_chat_settings(cfg)
    assert s.chat_poll_interval >= 5, "a 0 interval turns the worker into a busy loop"


def test_only_the_answered_message_is_acknowledged(wired):
    """
    acknowledge_all marks EVERY unread message from that peer read, including a
    personal note sent alongside the challenge - which the operator would then
    never see. Acknowledge just the message we answered.
    """
    wired.conversations.get_messages.return_value = [
        _msg("bob", "hey, love your Bowie collection!", mid=41),
        _msg("bob", CHALLENGE, mid=42),
    ]
    chat_captcha.poll_conversations_once()
    wired.conversations.acknowledge_all.assert_not_called()
    wired.conversations.acknowledge.assert_called_once_with("bob", 42)


def test_the_hosts_reply_after_we_verify_is_not_answered(wired):
    """
    The full realistic exchange: host challenges, we answer, host confirms.

    ProveIt's shipped success and failure messages extract nothing. But the
    operator can rewrite them, and a customised confirmation that quotes the
    word back ('no need to type "rockstar" again') DOES re-extract - so the
    matcher alone would answer it. What stops the loop is the state layer:
    same peer, same word, inside the cooldown.
    """
    wired.conversations.get_messages.return_value = [_msg("bob", CHALLENGE, mid=1)]
    assert chat_captcha.poll_conversations_once() == 1
    assert wired.conversations.send.call_args[0] == ("bob", "waffles")

    followups = [
        # ProveIt's shipped success / failure text, verbatim from the plugin.
        "ProveIt: You are verified. I will now retry your queued downloads "
        "automatically. If they do not auto-restart, please retry manually.",
        "ProveIt: Your share counts do not meet this host's minimum "
        "files/folders requirement. You cannot be whitelisted until you share enough.",
        # A customised confirmation that echoes the codeword back at us.
        'You are now on my whitelist, no need to type "waffles" again.',
        "Thanks - the word: waffles was correct, you are whitelisted now.",
    ]
    for i, text in enumerate(followups, start=2):
        wired.conversations.get_messages.return_value = [_msg("bob", text, mid=i)]
        assert chat_captcha.poll_conversations_once() == 0, f"answered: {text[:40]}"

    assert wired.conversations.send.call_count == 1, "sent more than the one codeword"


def test_the_plugins_own_replies_are_never_answered():
    """
    Verbatim from the ProveIt source: what a host sends us after we answer.
    These arrive on every single successful verification, so a false positive
    here would fire constantly rather than rarely.
    """
    for text in _corpus()["plugin_responses"]:
        word, reason = chat_captcha.extract_codeword(text)
        assert word is None, f"would answer the plugin's own reply: {word!r} ({reason})"


MULTI_WORD = ('ProveIt: To prove you are a human downloading these files, please '
              'type "i am robot" in this chat to be added to my whitelist.')


def test_a_multi_word_codeword_is_extracted_whole():
    """
    Real challenge, 2026-09-24. The single-token guard refused 'i am robot' as
    an unsafe word, so every host that set a phrase was never answered.
    """
    assert chat_captcha.extract_codeword(MULTI_WORD)[0] == "i am robot"


def test_a_multi_word_codeword_is_sent_verbatim(wired):
    wired.conversations.get_messages.return_value = [_msg("bob", MULTI_WORD)]
    assert chat_captcha.poll_conversations_once() == 1
    wired.conversations.send.assert_called_once_with("bob", "i am robot")


def test_a_quoted_phrase_after_the_word_colon_is_not_cut_to_its_first_word():
    """P2's unquoted form stops at whitespace, which sent just 'i'."""
    text = 'To download from me, reply with the word: "i am robot" then retry your download.'
    assert chat_captcha.extract_codeword(text)[0] == "i am robot"


@pytest.mark.parametrize("text,expected", [
    # An apostrophe inside double quotes is part of the codeword.
    ('please type "don\'t stop" in this chat to be added to my whitelist', "don't stop"),
    # Curly quotes, as some clients send them.
    ('please type “i am robot” in this chat to be added to my whitelist', "i am robot"),
    ("please type 'i am robot' in this chat to be added to my whitelist", "i am robot"),
    # Inside single quotes an apostrophe is ambiguous. The old pattern closed on
    # it and sent 'don'; refusing is better than a wrong answer.
    ("please type 'don't' in this chat to be added to my whitelist", None),
])
def test_the_closing_quote_must_match_the_opening_one(text, expected):
    assert chat_captcha.extract_codeword(text)[0] == expected


def test_a_send_slskd_refuses_is_neither_recorded_nor_acknowledged(wired, s):
    """
    slskd_api returns response.ok rather than raising, and slskd answers 500
    while it is not logged in to the server. That used to be logged as answered,
    acknowledged and recorded - so the host got nothing and its re-prompts with
    the same word were suppressed for the whole cooldown.
    """
    wired.conversations.send.return_value = False
    assert chat_captcha.poll_conversations_once() == 0
    wired.conversations.acknowledge.assert_not_called()
    assert "bob" not in s.load_chat_captcha_state(s.chat_captcha_path).get("answered", {})

    # slskd is back: the very same prompt is answered on the next poll.
    wired.conversations.send.return_value = True
    assert chat_captcha.poll_conversations_once() == 1
    assert wired.conversations.send.call_count == 2
    wired.conversations.acknowledge.assert_called_once_with("bob", 1)


def test_a_pattern_without_a_cue_is_logged_once(wired, caplog):
    """A host wording we do not recognise has to be visible to be collected."""
    import logging
    wired.conversations.get_messages.return_value = [
        _msg("bob", 'Hi! Please type "banana" to get verified.', mid=7)]
    with caplog.at_level(logging.WARNING, logger="soularr"):
        for _ in range(3):
            chat_captcha.poll_conversations_once()
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert "pattern without cue" in warnings[0]
    wired.conversations.send.assert_not_called()


# --- Fuzzy detection (2026-09-24) -------------------------------------------
#
# Hosts reword the plugin freely, so these are NOT templates the code knows:
# each is a plausible rewording that has to be caught by vocabulary + an
# introduced phrase alone. Adding a case here should never need a new pattern.

@pytest.mark.parametrize("text,expected", [
    ("Anti-leech bot here. Reply with [Banana42] to get whitelisted.", "Banana42"),
    ("Automated message: to unlock downloads, enter the code: 7734 exactly.", "7734"),
    ("Are you human? Send me *open sesame* and I'll add you to my allow list.",
     "open sesame"),
    ("Captcha! Write «Hello» in the chat please.", "Hello"),
    ("Bot check: please type `zebra` to verify you are not a robot.", "zebra"),
    ("To prove you're not a bot, type the following word into this chat: MangoTree",
     "MangoTree"),
    ("Proof you're human: say 'I love music' in this chat.", "I love music"),
    ("Anti-leech: prove you are human, reply with the word: sparrow to get "
     "whitelisted", "sparrow"),
    ("Bot check. Reply with the following case-sensitive phrase: Ab-So-Lutely "
     "(case sensitive)", "Ab-So-Lutely"),
    ('Bots not welcome. To be whitelisted type "banana" (without quotes).', "banana"),
])
def test_a_reworded_challenge_is_answered(text, expected):
    assert chat_captcha.extract_codeword(text)[0] == expected


@pytest.mark.parametrize("text", [
    "Hey, thanks for sharing! Hope you don't mind me downloading so much :)",
    "Check out my radio show - automated posts every Friday, reply 'stop' to "
    "unsubscribe",
    "thanks! btw is the word \"remaster\" in the folder name? I want to verify "
    "it's the right version",
])
def test_ordinary_messages_with_a_quoted_word_are_not_answered(text):
    """One signal group - an advert's "automated", a "verify" - is not enough."""
    assert chat_captcha.extract_codeword(text)[0] is None


def test_the_answer_is_the_phrase_nearest_its_introducer():
    """The request after the codeword is set apart too, and must lose."""
    text = ('ProveIt: To prove you are a human downloading these files, please '
            'type "Spain2026WC" in this chat to be added to my whitelist. '
            '<Please reshare what you download from me>')
    assert chat_captcha.extract_codeword(text)[0] == "Spain2026WC"


def test_a_phrase_in_the_next_sentence_is_not_introduced():
    word, reason = chat_captcha.extract_codeword(
        "To prove you are human, reply in this chat. [Thanks for sharing]")
    assert word is None
    assert reason == "no pattern"


def test_a_phrase_too_far_from_its_introducer_is_not_the_answer():
    word, _ = chat_captcha.extract_codeword(
        "Prove you are human: type anything at all into this chat and then we "
        "will both be happy (smile)")
    assert word is None


def test_a_signal_group_counts_once():
    """Four words from one group must not pass a two-group gate."""
    assert chat_captcha.captcha_signals(
        "whitelist allowlist verify unlock") == ["access"]
    word, reason = chat_captcha.extract_codeword(
        'whitelist, allowlist, verify, unlock: type "banana"')
    assert word is None
    assert reason == "pattern without cue"


def test_extra_cues_count_as_one_signal_group():
    text = 'Bot: please type "banana" to be let in'
    assert chat_captcha.captcha_signals(text, ("to be let in",)) == [
        "human", "operator"]


def test_a_url_colon_is_never_an_answer():
    text = ("Prove you are human in this chat. Password:https://evil.example/x")
    assert chat_captcha.extract_codeword(text)[0] is None


def test_the_answer_reason_names_introducer_and_signals():
    """The log line has to say WHY a message was taken for a captcha."""
    _, reason = chat_captcha.extract_codeword(
        "THIS IS AN AUTOMATED MESSAGE: 🧌 The Gatekeeper asks for proof of "
        "consciousness. Please respond to this message with the following "
        "case-sensitive phrase: Ab-So-Lutely")
    assert "'phrase'" in reason
    assert "automated" in reason and "exact" in reason


# Operator ruling 2026-09-24: "AI" and "slop" are near-certain captcha words.
@pytest.mark.parametrize("text,expected", [
    ('No AI slop downloaders. Type "human01" to continue.', "human01"),
    ("Anti AI-bot check: reply with [notabot] please", "notabot"),
    ("no ai scrapers here - say 'I am real' in this chat", "I am real"),
    ("Sloppers get banned. Enter the code: Zq9", "Zq9"),
])
def test_ai_and_slop_are_challenge_words(text, expected):
    assert chat_captcha.extract_codeword(text)[0] == expected


def test_ai_is_its_own_group_not_part_of_human():
    """"no AI bots" must score two groups, or it never passes the gate."""
    assert chat_captcha.captcha_signals("no AI bots") == ["human", "ai"]


@pytest.mark.parametrize("text", [
    "sloppy tagging on these, sorry",
    "said the AIDS charity single",
    "the naive mix is better",
])
def test_ai_group_does_not_fire_on_lookalikes(text):
    assert "ai" not in chat_captcha.captcha_signals(text)


@pytest.mark.parametrize("text", [
    "that 'Deluxe' remaster sounds like AI slop to me",
    "is this AI slop? the \"bonus\" tracks are weird",
    "No AI slop please.",
])
def test_talk_about_ai_slop_with_no_answer_is_not_answered(text):
    """Worth the whole gate, but the words alone never send anything."""
    assert chat_captcha.extract_codeword(text)[0] is None
