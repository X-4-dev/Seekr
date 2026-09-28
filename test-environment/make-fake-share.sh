#!/usr/bin/env bash
# Build (or check) the fake share both test slskds offer to Soulseek, in the named
# volume slskd-fake-share (mounted read-only at /shares in slskd and slskd2).
#
#   ./make-fake-share.sh           # build it if it is missing or incomplete
#   ./make-fake-share.sh --force   # rebuild it from scratch (slskd must be stopped)
#
# You rarely need this by hand: it is the one-shot `fake-share` service in
# docker-compose.yml, which both slskd depend on, so every `docker compose up` of
# an slskd builds or checks it first. start-test-env.sh starts slskd with
# --no-deps, so it runs this instead.
#
# Why: many hosts run an "anti-leecher" Nicotine+ plugin (ProveIt and work-alikes)
# that refuses uploads to users who share too few files/folders. A test account
# sharing nothing is refused by those hosts, which production's accounts are not:
# production shares a tree made by fake-soulseek-share.sh on the operator's desktop,
# and fake-share-build.sh builds the same one. The captcha half of the workaround
# is Soularr's [Chat] enable_chat_captcha, already on in both test configs.
#
# A named volume, not a folder here: 100 levels of "tmp_NNN/" is an 800-character
# path, far past Windows' 260-character limit, so the tree would be undeletable by
# most Windows tools on a bind mount. Empty files cost next to nothing in Docker's disk.
# Kept between runs: the counts, not the account, are what the plugin checks.
set -euo pipefail
cd "$(dirname "$0")"

if [ "${1:-}" = "--force" ] && docker volume inspect slskd-fake-share >/dev/null 2>&1; then
  docker compose rm -sf fake-share >/dev/null 2>&1 || true
  docker volume rm slskd-fake-share >/dev/null \
    || { echo "ERROR: could not remove slskd-fake-share (stop slskd and slskd2 first)" >&2; exit 1; }
fi
docker compose run --rm --no-deps fake-share 2>&1 | grep -v -e "^ *Container" -e "^ *Volume" -e "^ *Network" | sed 's/^/    /'
