#!/usr/bin/env bash
set -uo pipefail
bash /drive/setup.sh
A=/opt/autotag
P=/var/lib/autotag/lyrics-pending-ids
W=/var/lib/autotag/lyrics-window
fail=0
check() { if eval "$2"; then echo "  PASS $1"; else echo "  FAIL $1"; fail=1; fi; }
drop() {  # drop <artist> <n>: n new tracks in the inbox
    mkdir -p "/mnt/data/uploaded_music/$1/Album"
    for i in $(seq 1 "$2"); do : > "/mnt/data/uploaded_music/$1/Album/$i.mp3"; done
    chown -R debian:debian /mnt/data/uploaded_music
}
run() { : > /ctl/calls; "$A/autotag.sh" -q > /ctl/out 2>&1; echo $? > /ctl/rc; }
rc() { cat /ctl/rc; }
calls() { grep -c -- "$1" /ctl/calls || true; }

echo "== 1. lyrics pass"
drop Alpha 12
run
check "exit 0" '[[ $(rc) == 0 ]]'
check "lyrics asked for the 12 new ids only" 'grep -q "lyrics -w -t 16 --skip-file /home/debian/beets/skips-lyrics-import.txt --log-file .* id:101..112$" /ctl/calls'
check "nothing owed" '[[ ! -e $P && ! -e $W ]]'
check "seekr scanned" '[[ $(calls "seekr-agent scan") == 1 ]]'
check "navidrome scanned" '[[ $(calls "navidrome scan") == 1 ]]'

echo "== 2. lyrics source down after import"
echo "lyrics=down" > /ctl/mode
drop Beta 10
run
check "exit 1" '[[ $(rc) == 1 ]]'
check "ids 113-122 owed" '[[ "$(tr "\n" " " < $P)" == "113 114 115 116 117 118 119 120 121 122 " ]]'
check "no seekr / navidrome scan" '[[ $(calls "docker exec") == 0 ]]'
check "says BLOCKED" 'grep -q "imports are BLOCKED" /ctl/out'
check "gate report names lrcmux" 'grep -q "lrcmux failed on 5 item(s), at most 5 in a row" /ctl/out'
check "new folder still queued for Seekr" 'grep -qx Album /var/lib/autotag/seekr-pending-dirs'
$A/autotag-ctl.sh status 2>&1 | grep lyrics
st=$($A/autotag-ctl.sh status 2>/dev/null)
check "ctl status shows owed" '[[ "$st" == *"lyrics:    OWED (10 item(s))"* ]]'

echo "== 3. next run, still down: nothing new imported"
drop Gamma 5
run
check "exit 1" '[[ $(rc) == 1 ]]'
check "beet import not called" '[[ $(calls "^import") == 0 ]]'
check "Gamma still in the inbox" '[[ $(ls /mnt/data/uploaded_music/Gamma/Album | wc -l) == 5 ]]'
check "still owed" '[[ -s $P ]]'

echo "== 3b. lyrics crashes (non-zero exit)"
echo "lyrics=crash" > /ctl/mode
run
check "exit 1, import not called" '[[ $(rc) == 1 && $(calls "^import") == 0 ]]'
check "says exited 1" 'grep -q "beet lyrics exited 1" /ctl/out'

echo "== 4. gate retries owed lyrics"
export AUTOTAG_UPLOAD_DIR=/mnt/upload/pnpipeline/uploads
touch -d '-2 hours' /var/lib/autotag/last-run
out=$($A/autotag-gate.sh); grc=$?
check "gate runs after 60 min, upload dir empty" '[[ $grc == 0 && "$out" == *"lyrics owed"* ]]'
touch /var/lib/autotag/last-run
$A/autotag-gate.sh > /dev/null; grc=$?
check "gate skips inside 60 min" '[[ $grc == 1 ]]'

echo "== 5. source back: catch-up, then import"
echo "lyrics=ok" > /ctl/mode
run
check "exit 0" '[[ $(rc) == 0 ]]'
check "catch-up then import lyrics" '[[ "$(grep -o "id:[0-9.]*" /ctl/calls | tr "\n" " ")" == "id:113..122 id:123..127 " ]]'
check "Gamma imported" '[[ ! -e /mnt/data/uploaded_music/Gamma ]]'
check "nothing owed" '[[ ! -e $P && ! -e $W ]]'
check "Beta + Gamma scanned in Seekr" '[[ ! -e /var/lib/autotag/seekr-pending-dirs ]]'
check "catch-up and import logs" '[[ $(ls $A/lyrics-*-catchup.tsv $A/lyrics-*-import.tsv | wc -l) -ge 2 ]]'

echo "== 6. run killed mid-import: window survives"
echo "import=hang" > /ctl/mode
drop Delta 3
rm -f /ctl/imported
setsid "$A/autotag.sh" -q > /ctl/out 2>&1 &
for _ in $(seq 100); do [[ -e /ctl/imported ]] && break; sleep 0.2; done
kill -KILL -- -$(ps -o pgid= $! 2>/dev/null || cat /proc/$!/stat | cut -d' ' -f5) 2>/dev/null
sleep 1
check "window left" '[[ -e $W ]]'
echo "lyrics=ok" > /ctl/mode
rm -f /run/lock/autotag.lock
run
check "exit 0" '[[ $(rc) == 0 ]]'
check "Delta ids fetched in catch-up" 'grep -q "catchup.tsv id:128..130$" /ctl/calls'
check "navidrome owed and scanned" '[[ $(calls "navidrome scan") == 1 ]]'
check "nothing owed" '[[ ! -e $P && ! -e $W ]]'

echo "== 7. dry run with lyrics owed changes nothing"
echo 999 > $P
drop Eps 2
: > /ctl/calls; $A/autotag.sh -n -q > /ctl/out 2>&1; echo "rc=$?"
check "pending untouched" '[[ "$(cat $P)" == 999 ]]'
check "no lyrics call" '[[ $(calls "^lyrics") == 0 ]]'
rm -f $P

echo
[[ $fail == 0 ]] && echo "ALL PASS" || echo "SOME FAILED"
