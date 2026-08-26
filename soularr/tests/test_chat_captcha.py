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
