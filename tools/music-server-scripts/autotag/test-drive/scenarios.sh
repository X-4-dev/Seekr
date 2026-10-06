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
head -c 2048 /dev/zero > /mnt/upload/pnpipeline/uploads/big.mp3
AUTOTAG_THRESHOLD_GB=0 $A/autotag-gate.sh > /dev/null; grc=$?
check "gate skips inside 60 min, upload over the threshold" '[[ $grc == 1 ]]'
rm -f /mnt/upload/pnpipeline/uploads/big.mp3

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
check "killed import's folder queued and scanned in Seekr" '[[ $(calls "seekr-agent scan") == 1 ]]'
check "nothing owed" '[[ ! -e $P && ! -e $W ]]'

echo "== 7. dry run with lyrics owed changes nothing"
echo 999 > $P
drop Eps 2
: > /ctl/calls; $A/autotag.sh -n -q > /ctl/out 2>&1; echo "rc=$?"
check "pending untouched" '[[ "$(cat $P)" == 999 ]]'
check "no lyrics call" '[[ $(calls "^lyrics") == 0 ]]'
rm -f $P
rm -rf /mnt/data/uploaded_music/Eps

echo "== 8. query helper crashes: the owed ids stay"
printf '\xff\n131\n' > $P
run
check "exit 1" '[[ $(rc) == 1 ]]'
check "ids kept" 'grep -qx 131 $P'
check "says the ids stay owed" 'grep -q "the ids stay owed" /ctl/out'
rm -f $P

echo "== 9. small import, one source failing every track: blocked"
echo "lyrics=alldown" > /ctl/mode
drop Zeta 3
run
check "exit 1" '[[ $(rc) == 1 ]]'
check "says every one failed on lrclib" 'grep -q "every one of the 3 item(s) failed, all on lrclib" /ctl/out'
check "3 ids owed" '[[ $(grep -c . $P) == 3 ]]'
check "navidrome scan owed" '[[ -e /var/lib/autotag/navidrome-pending ]]'

echo "== 10. catch-up passes, then the scrub fails: Navidrome still owed"
printf 'lyrics=ok\nscrub=fail\n' > /ctl/mode
drop Eta 2
run
check "exit 1" '[[ $(rc) == 1 ]]'
check "lyrics no longer owed" '[[ ! -e $P ]]'
check "navidrome not scanned, still owed" '[[ $(calls "navidrome scan") == 0 && -e /var/lib/autotag/navidrome-pending ]]'
st=$($A/autotag-ctl.sh status 2>/dev/null)
check "ctl status shows the navidrome debt" '[[ "$st" == *"navidrome: scan owed"* ]]'
echo "lyrics=ok" > /ctl/mode
run
check "next run: exit 0" '[[ $(rc) == 0 ]]'
check "next run scans navidrome, debt cleared" '[[ $(calls "navidrome scan") == 1 && ! -e /var/lib/autotag/navidrome-pending ]]'

echo "== 11. more id ranges than one query may hold: batched calls"
seq 1001 2 3003 > $P    # 1002 ids, no two adjacent = 1002 ranges
run
check "exit 0" '[[ $(rc) == 0 ]]'
check "3 beet lyrics calls" '[[ $(calls "^lyrics") == 3 ]]'
check "every id asked once" '[[ $(grep "^lyrics" /ctl/calls | grep -o "id:[0-9]*" | sort -u | wc -l) == 1002 ]]'
check "nothing owed" '[[ ! -e $P ]]'

echo
[[ $fail == 0 ]] && echo "ALL PASS" || echo "SOME FAILED"
