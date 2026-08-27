"""
Prove the chat-captcha self-skip guard against the LIVE Soulseek server.

Sends a real, challenge-shaped private message to our own account. The server
echoes it back to us as an ordinary incoming message, so this exercises both the
self-username skip and the direction filter at once. If the responder answers,
a second Out message carrying the codeword appears - that is the failure.

Run: same docker invocation as probe_chat_captcha.py, with this file mounted
instead. This one DOES send one private message - to our own account only,
never to a stranger - and deletes the conversation afterwards.
"""
import logging
import os
import sys
import time

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

import soularr
from soularr import chat_captcha

soularr.slskd_host_url = os.environ["SLSKD_URL"]
soularr.slskd_api_key = os.environ["SLSKD_KEY"]
soularr.slskd_url_base = "/"
soularr.slskd_timeout = 30
soularr.initialize_api_clients()

soularr.enable_chat_captcha = True
soularr.chat_clear_bans_on_verify = False
soularr.chat_captcha_path = "/tmp/chat_captcha.json"

CHALLENGE = ('ProveIt: To prove you are a human downloading these files, please '
             'type "selftest" in this chat to be added to my whitelist.')

me = chat_captcha.own_username()
print("own_username() =", me)

# Sanity: the matcher MUST consider this message answerable, or the test proves
# nothing about the self-skip guard.
word, reason = chat_captcha.extract_codeword(CHALLENGE)
assert word == "selftest", f"fixture broken: {word!r} ({reason})"
print(f"matcher on the probe message: {word!r} ({reason}) -- answerable, good")

print(f"sending challenge-shaped message to self ({me}) ...")
soularr.slskd.conversations.send(me, CHALLENGE)
time.sleep(5)  # let the server echo it back

sent = chat_captcha.poll_conversations_once()
print(f"poll_conversations_once() sent {sent}")

msgs = soularr.slskd.conversations.get_messages(me) or []
print(f"messages in our own conversation: {len(msgs)}")
outgoing = []
for m in msgs:
    print(f"  dir={m.get('direction'):<4} id={m.get('id'):<9} {m.get('message')[:60]!r}")
    if (m.get("direction") or "").lower() == "out":
        outgoing.append(m.get("message"))

replies = [o for o in outgoing if o == "selftest"]
print("-" * 70)
if replies:
    print("FAIL: the responder answered its own conversation")
else:
    print("PASS: no 'selftest' reply was sent - self-skip guard holds")

print("cleaning up the probe conversation ...")
soularr.slskd.conversations.delete(me)
sys.exit(1 if replies else 0)
