"""
Drive the real chat-captcha responder against the LIVE slskd.

Read-only: it enumerates the real conversations and prints the matcher's verdict
for each, then runs one real poll. It sends nothing. Exit 0 = no reply was sent.

slskd is not published to the host, so this runs INSIDE the docker network,
using the built soularr image so the code under test is the shipped code.

    cd test-environment
    docker compose up -d slskd
    docker compose build soularr
    K=$(awk '/my_api_key:/{getline; sub(/.*key: */,""); print; exit}' slskd/slskd.yml)
    MSYS_NO_PATHCONV=1 docker run --rm --network profile-net -e PYTHONPATH=/app -w /app -e SLSKD_URL=http://slskd:5030 -e SLSKD_KEY="$K" -v "$(cygpath -w "$PWD")/e2e-harness/probe_chat_captcha.py:/probe.py:ro" --entrypoint python seekr-soularr:latest /probe.py

(One line on purpose: a Bash-tool heredoc eats the backslashes off a wrapped
command, which silently mangles it.)
"""
import logging
import os
import sys

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

import soularr
from soularr import chat_captcha

soularr.slskd_host_url = os.environ["SLSKD_URL"]
soularr.slskd_api_key = os.environ["SLSKD_KEY"]
soularr.slskd_url_base = "/"
soularr.slskd_timeout = 30
soularr.initialize_api_clients()

soularr.enable_chat_captcha = True
soularr.chat_clear_bans_on_verify = False   # no ban stores wired in this probe
soularr.chat_captcha_path = "/tmp/chat_captcha.json"
soularr.rejected_users_path = "/tmp/rejected_users.txt"
soularr.rejections_path = "/tmp/rejections.json"
soularr.download_blocklist_path = "/tmp/download_blocklist.json"

print("=" * 70)
print("own_username() =", chat_captcha.own_username())

convos = soularr.slskd.conversations.get_all(unAcknowledgedOnly=True) or []
print(f"unacknowledged conversations: {len(convos)}")
for c in convos:
    peer = c.get("username")
    msgs = soularr.slskd.conversations.get_messages(peer, unAcknowledgedOnly=True) or []
    for m in msgs:
        word, reason = chat_captcha.extract_codeword(
            m.get("message"), extra_cues=soularr.chat_extra_cues)
        verdict = f"WOULD REPLY {word!r}" if word else f"refused ({reason})"
        print(f"  {peer:<20} dir={m.get('direction'):<4} {verdict}")

print("-" * 70)
sent = chat_captcha.poll_conversations_once()
print(f"poll_conversations_once() sent {sent} repl{'y' if sent == 1 else 'ies'}")
print("=" * 70)
sys.exit(0 if sent == 0 else 1)
