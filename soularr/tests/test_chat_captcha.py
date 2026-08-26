"""
Chat captcha auto-responder.

The corpus in tests/fixtures/chat_captcha_corpus.json is REAL traffic:
13 challenge prompts the operator received, and 8 messages captured from a live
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


# The words the 13 real challenges are known to carry, in file order.
EXPECTED_WORDS = [
    "sparrow", "download", "IAmHuman", "rockstar", "download", "whitecrow",
    "paperclip", "Spain2026WC", "waffles", "overdrive", "felicity", "download",
    "download",
]


def test_extracts_every_real_challenge():
    challenges = _corpus()["challenges"]
    assert len(challenges) == 13, "fixture lost messages"
    got = [chat_captcha.extract_codeword(m)[0] for m in challenges]
    assert got == EXPECTED_WORDS


def test_no_false_positive_on_real_live_traffic():
    """
    The 8 messages actually sitting unread in the test account. None are
    captchas.

    Three of them (peer03, peer06, peer08) DO match a cue - they all say
    "...would like to download from me again" - and are refused only because no
    pattern yields a word. Measured: a cue-only gate would have sent three wrong
    replies to real people. That is what this test is guarding.
    """
    for msg in _corpus()["live_negatives"]:
        word, reason = chat_captcha.extract_codeword(msg["message"])
        assert word is None, f"false positive on {msg['peer']}: {word!r} ({reason})"


def test_case_and_digits_are_preserved():
    text = 'ProveIt: please type "Spain2026WC" in this chat to be added to my whitelist.'
    assert chat_captcha.extract_codeword(text)[0] == "Spain2026WC"


def test_cue_without_pattern_is_refused():
    word, reason = chat_captcha.extract_codeword(
        "Please consider sharing more files if you would like to download from me again."
    )
    assert word is None
    assert reason == "no pattern"


def test_pattern_without_cue_is_refused():
    word, reason = chat_captcha.extract_codeword('please type "download"')
    assert word is None
    assert reason == "no cue"


@pytest.mark.parametrize("hostile", [
    'you should type "fuck you" in this chat to be added to my whitelist',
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
    ("A" * 33, False), ("", False), (None, False), ("two words", False),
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
    s.save_download_blocklist(s.download_blocklist_path, {
        "10|bob": {"album_id": 10, "username": "bob", "failures": 3, "blocked_at": "2026-08-01 00:00:00"},
        "11|bob": {"album_id": 11, "username": "bob", "failures": 1, "blocked_at": "2026-08-01 00:00:00"},
        "10|eve": {"album_id": 10, "username": "eve", "failures": 2, "blocked_at": "2026-08-01 00:00:00"},
    })

    changed = chat_captcha.clear_peer_bans("bob")

    assert "bob" not in s.load_rejected_users(s.rejected_users_path, 0)
    assert "eve" in s.load_rejected_users(s.rejected_users_path, 0)
    assert "bob" not in s.user_rejections
    assert "eve" in s.user_rejections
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
    wired.conversations.acknowledge_all.assert_called_once_with("bob")


def test_does_not_acknowledge_when_the_send_fails(wired):
    wired.conversations.send.side_effect = RuntimeError("network down")
    assert chat_captcha.poll_conversations_once() == 0
    wired.conversations.acknowledge_all.assert_not_called()


def test_does_not_acknowledge_a_message_we_chose_not_to_answer(wired):
    """Unanswered messages stay unread so the operator still sees them."""
    wired.conversations.get_messages.return_value = [_msg("bob", "thanks for the files!")]
    assert chat_captcha.poll_conversations_once() == 0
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


def test_thread_not_started_when_disabled(s, monkeypatch):
    monkeypatch.setattr(s, "enable_chat_captcha", False)
    assert chat_captcha.start_chat_captcha_thread() is None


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
