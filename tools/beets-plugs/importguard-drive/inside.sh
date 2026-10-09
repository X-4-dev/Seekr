#!/usr/bin/env bash
# Runs inside a throwaway debian:12 container (the music server's release):
# real beets 2.14.1 in a venv, importguard from the repo, a stand-in metadata
# source and a slow import stage (guardfakes.py). Each scenario imports a fresh
# 6-album inbox, stops it the way the server would, and reports what is left.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq >/dev/null
apt-get install -y -qq python3-venv procps >/dev/null
useradd -m debian
V=/home/debian/beets/venv
python3 -m venv $V
$V/bin/pip install -q beets==2.14.1 2>&1 | tail -2
install -d -o debian /home/debian/beets/plugins
cp /plugs/importguard.py /home/debian/beets/plugins/
cp /drive/guardsrc.py /drive/guardstage.py /home/debian/beets/plugins/
chown -R debian: /home/debian
BEET=$V/bin/beet
PY=$V/bin/python
RESULTS=()

config() {  # config <plugins...>
    install -d -o debian /home/debian/.config/beets
    cat > /home/debian/.config/beets/config.yaml <<EOF
directory: /mnt/data/music
library: /home/debian/beets/library.db
pluginpath: [/home/debian/beets/plugins]
plugins: guardsrc guardstage $*
guardsrc:
  data_source_mismatch_penalty: 0.0
match:
  strong_rec_thresh: 0.3
import:
  move: yes
  write: yes
  quiet: yes
  quiet_fallback: skip
  resume: yes
paths:
  default: \$albumartist/\$album/\$track \$title
importguard:
  inbox: [/mnt/data/uploaded_music]
EOF
    chown -R debian: /home/debian/.config
}

fresh() {
    rm -rf /mnt/data /home/debian/beets/library.db /home/debian/.config/beets/state.pickle /tmp/guard.jsonl
    install -d -o debian /mnt/data/uploaded_music /mnt/data/music
    runuser -u debian -- $PY /drive/corpus.py /mnt/data/uploaded_music
    touch /tmp/guard.jsonl; chmod 666 /tmp/guard.jsonl
}

wait_for_stage() {  # until N albums reached the slow stage
    for _ in $(seq 1 600); do
        [[ $(wc -l < /tmp/guard.jsonl) -ge $1 ]] && return 0
        sleep 0.1
    done
    echo "never reached the stage"; return 1
}

state() { runuser -u debian -- $PY /drive/state.py; }

# scenario <name> <stop: systemd|ceiling> <command...>
scenario() {
    local name=$1 how=$2; shift 2
    echo; echo "=== $name"
    fresh
    local start=$SECONDS
    setsid "$@" > /tmp/$name.out 2> /tmp/$name.err &
    local pid=$!
    if [[ $how == systemd ]]; then
        wait_for_stage 1
        # systemd's control-group kill: SIGTERM to every process at once.
        local sid; sid=$(ps -o sid= -p $pid | tr -d ' ')
        echo "stop: SIGTERM to $(pgrep -s "$sid" | wc -l) process(es): $(pgrep -s "$sid" -a | awk '{print $2}' | xargs -n1 basename | tr '\n' ' ')"
        pkill -TERM -s "$sid"
    fi
    local rc=0
    wait $pid || rc=$?
    echo "exit $rc after $(( SECONDS - start ))s"
    grep -E "stop requested|stopped early|second stop|Killed|killed|Session terminated" /tmp/$name.err | cut -c1-160 || true
    local st; st=$(state)
    echo "$st"
    RESULTS+=("$name: exit $rc; $(tail -1 <<< "$st")")
}

# S1: today's chain, today's plugins. What does a `systemctl stop` leave?
config
scenario S1-runuser-no-guard systemd \
    runuser -u debian -- env HOME=/home/debian timeout -k 30 3600 $BEET import -q /mnt/data/uploaded_music
echo "--- importcheck needs importguard; loaded just to look:"
config importguard
runuser -u debian -- $BEET importcheck || true
runuser -u debian -- $BEET importcheck --repair || true
state

# S2: today's chain with importguard.
config importguard
scenario S2-runuser-guard systemd \
    runuser -u debian -- env HOME=/home/debian timeout -k 30 3600 $BEET import -q /mnt/data/uploaded_music

# S3: the new chain: timeout -> setpriv (exec, no forwarding parent) -> beet.
scenario S3-setpriv-guard systemd \
    timeout -k 900 3600 setpriv --reuid=debian --regid=debian --init-groups \
    env HOME=/home/debian $BEET import -q /mnt/data/uploaded_music
echo "--- rerun to finish, then importcheck:"
runuser -u debian -- $BEET import -q /mnt/data/uploaded_music; echo "rerun exit $?"
runuser -u debian -- $BEET importcheck; state

# S4: the 36h ceiling, shrunk: only timeout signals.
scenario S4-ceiling-guard ceiling \
    timeout -k 900 3 setpriv --reuid=debian --regid=debian --init-groups \
    env HOME=/home/debian $BEET import -q /mnt/data/uploaded_music

# S5: a deliberate second SIGTERM after the 5s debounce aborts the drain (beets'
# own abort); importcheck --repair must then clean up whatever it left.
echo; echo "=== S5-second-signal-aborts"
fresh
GUARD_DELAY=4 setsid timeout -k 900 3600 setpriv --reuid=debian --regid=debian --init-groups \
    env HOME=/home/debian GUARD_DELAY=4 GUARD_LOOKUP_DELAY=0.05 \
    $BEET import -q /mnt/data/uploaded_music \
    > /tmp/S5.out 2> /tmp/S5.err &
pid=$!
wait_for_stage 1
sleep 1   # let the fast lookups add the other albums: they queue for the 4s stage
beet_pid=$(pgrep -f "beet import" | tail -1)
kill -TERM "$beet_pid"; sleep 5.5; kill -TERM "$beet_pid" 2>/dev/null || echo "(drain already over)"
rc=0; wait $pid || rc=$?
echo "exit $rc"
grep -E "stop requested|second stop|stopped early" /tmp/S5.err | cut -c1-160 || true
state
echo "--- importcheck --repair:"
runuser -u debian -- $BEET importcheck --repair; echo "importcheck exit $?"
st=$(state); echo "$st"
RESULTS+=("S5-second-signal-aborts: exit $rc; after importcheck --repair: $(tail -1 <<< "$st")")
echo "--- rerun:"
runuser -u debian -- $BEET import -q /mnt/data/uploaded_music > /dev/null; echo "rerun exit $?"
runuser -u debian -- $BEET importcheck; state

echo; echo "=== SUMMARY"
printf '%s\n' "${RESULTS[@]}"
