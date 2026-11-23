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
run() { : > /ctl/calls; "$A/autotag.sh" -q "$@" > /ctl/out 2>&1; echo $? > /ctl/rc; }
rc() { cat /ctl/rc; }
calls() { grep -c -- "$1" /ctl/calls || true; }

echo "== 1. lyrics pass"
drop Alpha 12
run -s
check "exit 0" '[[ $(rc) == 0 ]]'
check "lyrics asked for the 12 new ids only" 'grep -q "lyrics -f -w -t 16 --skip-file /home/debian/beets/skips-lyrics-import.txt --log-file .* id:101..112$" /ctl/calls'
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
check "beet import not called" '[[ $(calls "^import ") == 0 ]]'
check "Gamma still in the inbox" '[[ $(ls /mnt/data/uploaded_music/Gamma/Album | wc -l) == 5 ]]'
check "still owed" '[[ -s $P ]]'

echo "== 3b. lyrics crashes (non-zero exit)"
echo "lyrics=crash" > /ctl/mode
run
check "exit 1, import not called" '[[ $(rc) == 1 && $(calls "^import ") == 0 ]]'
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
run -s
check "exit 0" '[[ $(rc) == 0 ]]'
check "Delta ids fetched in catch-up" 'grep -q "catchup.tsv id:128..130$" /ctl/calls'
check "importcheck first, from the killed import's window" '[[ "$(head -1 /ctl/calls)" == "importcheck --repair --since-item 127 --inbox /mnt/data/uploaded_music" ]]'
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
run -s
check "exit 1" '[[ $(rc) == 1 ]]'
check "lyrics no longer owed" '[[ ! -e $P ]]'
check "navidrome not scanned, still owed" '[[ $(calls "navidrome scan") == 0 && -e /var/lib/autotag/navidrome-pending ]]'
st=$($A/autotag-ctl.sh status 2>/dev/null)
check "ctl status shows the navidrome debt" '[[ "$st" == *"navidrome: scan owed"* ]]'
echo "lyrics=ok" > /ctl/mode
run -s
check "next run: exit 0" '[[ $(rc) == 0 ]]'
check "next run scans navidrome, debt cleared" '[[ $(calls "navidrome scan") == 1 && ! -e /var/lib/autotag/navidrome-pending ]]'

echo "== 11. more id ranges than one query may hold: batched calls"
seq 1001 2 3003 > $P    # 1002 ids, no two adjacent = 1002 ranges
run
check "exit 0" '[[ $(rc) == 0 ]]'
check "3 beet lyrics calls" '[[ $(calls "^lyrics") == 3 ]]'
check "every id asked once" '[[ $(grep "^lyrics" /ctl/calls | grep -o "id:[0-9]*" | sort -u | wc -l) == 1002 ]]'
check "nothing owed" '[[ ! -e $P ]]'

L=/var/lib/autotag/lrclib-started
order() { grep -n -- "$1" /ctl/calls | head -1 | cut -d: -f1; }

echo "== 12. lrclib stopped: started for the lyrics step, stopped after"
echo false > /ctl/lrclib
drop Theta 4
run
check "exit 0" '[[ $(rc) == 0 ]]'
check "started, ready, lyrics, stopped - in that order" \
    '(( $(order "docker start lrclib") < $(order "curl ") && $(order "curl ") < $(order "^lyrics") && $(order "^lyrics") < $(order "docker stop -t 30 lrclib") ))'
check "stopped at the end, marker gone" '[[ $(cat /ctl/lrclib) == false && ! -e $L ]]'
check "nothing owed" '[[ ! -e $P ]]'

echo "== 13. lrclib already running (bulk run): left running"
echo true > /ctl/lrclib
drop Iota 2
run
check "exit 0" '[[ $(rc) == 0 ]]'
check "not started, not stopped" '[[ $(calls "docker start lrclib") == 0 && $(calls "docker stop") == 0 && $(cat /ctl/lrclib) == true ]]'

echo "== 14. lrclib never answers: blocked, and stopped again"
echo false > /ctl/lrclib
printf 'lyrics=ok\nlrclib=noready\n' > /ctl/mode
drop Kappa 2
AUTOTAG_LRCLIB_READY_SEC=3 run
check "exit 1" '[[ $(rc) == 1 ]]'
check "says it did not answer" 'grep -q "lrclib search did not answer 200 within 3s (last: HTTP 000)" /ctl/out'
check "says BLOCKED" 'grep -q "imports are BLOCKED" /ctl/out'
check "no beet lyrics call" '[[ $(calls "^lyrics") == 0 ]]'
check "stopped, marker gone" '[[ $(cat /ctl/lrclib) == false && ! -e $L ]]'

echo "== 15. lrclib will not start: blocked, ids owed"
printf 'lyrics=ok\nlrclib=nostart\n' > /ctl/mode
run
check "exit 1" '[[ $(rc) == 1 ]]'
check "says it could not start" 'grep -q "could not start lrclib" /ctl/out'
check "ids still owed" '[[ -s $P ]]'
check "marker gone after the stop at exit" '[[ ! -e $L ]]'

echo "== 16. a killed run left lrclib running: the next run stops it"
echo lyrics=ok > /ctl/mode
run    # fetches the owed ids, starts and stops lrclib
check "owed ids fetched" '[[ $(rc) == 0 && ! -e $P ]]'
echo true > /ctl/lrclib; : > $L
run    # nothing owed, nothing new
check "exit 0" '[[ $(rc) == 0 ]]'
check "stopped, no lyrics call, marker gone" '[[ $(cat /ctl/lrclib) == false && $(calls "^lyrics") == 0 && ! -e $L ]]'

echo "== 17. second run refused by the lock leaves lrclib alone"
echo true > /ctl/lrclib; : > $L
exec 8>/run/lock/autotag.lock; flock -n 8
run
check "exit 1, another run in progress" '[[ $(rc) == 1 ]] && grep -q "another run is already in progress" /ctl/out'
check "lrclib not stopped" '[[ $(calls "docker stop") == 0 && $(cat /ctl/lrclib) == true && -e $L ]]'
exec 8>&-
rm -f $L

echo "== 18. importcheck before every run; the import runs as debian, via setpriv"
echo lyrics=ok > /ctl/mode
drop Lambda 2
before_id=$(python -c 'import sqlite3; print(sqlite3.connect("/home/debian/beets/library.db").execute("select max(id) from items").fetchone()[0])')
run
check "exit 0" '[[ $(rc) == 0 ]]'
check "importcheck --repair first, no window" '[[ "$(head -1 /ctl/calls)" == "importcheck --repair --inbox /mnt/data/uploaded_music" ]]'
check "import ran as debian" '[[ $(cat /ctl/import-uid) == $(id -u debian) ]]'
check "the import finished: then the art pass for its albums" '[[ $(calls "^importcheck") == 2 && "$(grep ^importcheck /ctl/calls | tail -1)" == "importcheck --repair --since-item $before_id --inbox /mnt/data/uploaded_music" ]]'
check "the art pass runs after the import" '[[ $(grep -n "^import " /ctl/calls | cut -d: -f1) -lt $(grep -n ^importcheck /ctl/calls | tail -1 | cut -d: -f1) ]]'

echo "== 18b. art backfill: only in the pass after the import"
drop Lambda2 2
before_id=$(python -c 'import sqlite3; print(sqlite3.connect("/home/debian/beets/library.db").execute("select max(id) from items").fetchone()[0])')
AUTOTAG_ART_BACKFILL=25 run
check "exit 0" '[[ $(rc) == 0 ]]'
check "first importcheck without a backfill" '[[ "$(head -1 /ctl/calls)" == "importcheck --repair --inbox /mnt/data/uploaded_music" ]]'
check "art pass with --art-backfill 25" '[[ "$(grep ^importcheck /ctl/calls | tail -1)" == "importcheck --repair --since-item $before_id --art-backfill 25 --art-retry-days 7 --inbox /mnt/data/uploaded_music" ]]'

echo "== 18c. ART_PASS=0: one importcheck, as before"
drop Lambda3 2
AUTOTAG_ART_PASS=0 run
check "exit 0, one importcheck" '[[ $(rc) == 0 && $(calls "^importcheck") == 1 ]]'

echo "== 19. importcheck finds what it cannot repair: blocked"
printf 'lyrics=ok\nimportcheck=broken\n' > /ctl/mode
drop Mu 2
run
check "exit 1" '[[ $(rc) == 1 ]]'
check "says BLOCKED" 'grep -q "could not repair (see above) - imports are BLOCKED" /ctl/out'
check "import not called" '[[ $(calls "^import ") == 0 ]]'

echo "== 20. importcheck fails to run (no importguard): blocked"
printf 'lyrics=ok\nimportcheck=fail\n' > /ctl/mode
run
check "exit 1, import not called" '[[ $(rc) == 1 && $(calls "^import ") == 0 ]]'
check "names importguard" 'grep -q "is importguard in the beets config" /ctl/out'

echo "== 21. import crashes: importcheck right after, from this import's first id"
printf 'lyrics=ok\nimport=crash\n' > /ctl/mode
before_id=$(python -c 'import sqlite3; print(sqlite3.connect("/home/debian/beets/library.db").execute("select max(id) from items").fetchone()[0])')
run
check "exit 1" '[[ $(rc) == 1 ]]'
check "says exited 1" 'grep -q "beets exited 1" /ctl/out'
check "importcheck after the import" '[[ "$(grep ^importcheck /ctl/calls | tail -1)" == "importcheck --repair --since-item $before_id --inbox /mnt/data/uploaded_music" && $(calls "^importcheck") == 2 ]]'

echo "== 22. systemctl stop mid-import: beets drains, the run exits after it"
printf 'lyrics=ok\nimport=slow\n' > /ctl/mode
rm -f /ctl/importing
drop Nu 6
: > /ctl/calls
setsid "$A/autotag.sh" -q > /ctl/out 2>&1 &
apid=$!
for _ in $(seq 100); do [[ -e /ctl/importing ]] && break; sleep 0.1; done
sleep 0.7
# systemd's control-group kill: SIGTERM to every process of the unit at once
# (no procps here: the session id is field 6 of /proc/<pid>/stat).
sid=$(awk '{print $6}' /proc/$apid/stat)
for p in /proc/[0-9]*; do
    [[ "$(awk '{print $6}' "$p/stat" 2>/dev/null)" == "$sid" ]] && kill -TERM "${p#/proc/}" 2>/dev/null
done
wait $apid; arc=$?
check "run exits 143" '[[ $arc == 143 ]]'
check "beets drained (130), not killed" 'grep -q "beets stopped early on request" /ctl/out'
check "says it stops after the step" 'grep -q "stop requested - exiting after the step in progress" /ctl/out'
check "summary still printed" 'grep -q "  Started .*, finished " /ctl/out'
check "some of Nu left in the inbox" '(( $(ls /mnt/data/uploaded_music/Nu/Album | wc -l) > 0 ))'
check "no lyrics step after the stop" '[[ $(calls "^lyrics") == 0 ]]'
check "window left for the next run" '[[ -e $W ]]'
wid=$(cut -d" " -f1 $W)
echo lyrics=ok > /ctl/mode
rm -f /run/lock/autotag.lock
run
check "next run: exit 0" '[[ $(rc) == 0 ]]'
check "next run: importcheck from the window" '[[ "$(head -1 /ctl/calls)" == "importcheck --repair --since-item $wid --inbox /mnt/data/uploaded_music" ]]'
check "next run: the rest of Nu imported" '[[ ! -e /mnt/data/uploaded_music/Nu ]]'

echo "== 23. dry run: importcheck reports, repairs nothing"
drop Xi 1
: > /ctl/calls; $A/autotag.sh -n -q > /ctl/out 2>&1
check "importcheck without --repair" '[[ "$(head -1 /ctl/calls)" == "importcheck --inbox /mnt/data/uploaded_music" ]]'
rm -rf /mnt/data/uploaded_music/Xi

echo "== 24. a stop sent to the script alone (Ctrl-C, kill <pid>) reaches beets"
printf 'lyrics=ok\nimport=slow\n' > /ctl/mode
rm -f /ctl/importing
drop Omicron 6
: > /ctl/calls
setsid "$A/autotag.sh" -q > /ctl/out 2>&1 &
apid=$!
for _ in $(seq 100); do [[ -e /ctl/importing ]] && break; sleep 0.1; done
sleep 0.7
kill -TERM "$apid"     # autotag.sh only: timeout and beets get nothing directly
for _ in $(seq 100); do kill -0 "$apid" 2>/dev/null || break; sleep 0.1; done
wait $apid; arc=$?
check "run exits 143, promptly" '[[ $arc == 143 ]]'
check "beets drained (130)" 'grep -q "beets stopped early on request" /ctl/out'
check "some of Omicron left in the inbox" '(( $(ls /mnt/data/uploaded_music/Omicron/Album | wc -l) > 0 ))'
check "no importcheck while stopping" '[[ $(calls "^importcheck") == 1 ]]'
echo lyrics=ok > /ctl/mode
rm -f /run/lock/autotag.lock
run
check "next run imports the rest" '[[ $(rc) == 0 && ! -e /mnt/data/uploaded_music/Omicron ]]'

echo "== 25. stopped, and the import ends badly: importcheck left to the next run"
printf 'lyrics=ok\nimport=slow\nstopexit=1\n' > /ctl/mode
rm -f /ctl/importing
drop Pi 6
: > /ctl/calls
setsid "$A/autotag.sh" -q > /ctl/out 2>&1 &
apid=$!
for _ in $(seq 100); do [[ -e /ctl/importing ]] && break; sleep 0.1; done
sleep 0.7
kill -TERM "$apid"
wait $apid; arc=$?
check "run exits 143" '[[ $arc == 143 ]]'
check "says beets exited 1" 'grep -q "beets exited 1" /ctl/out'
check "no importcheck while a stop is pending" '[[ $(calls "^importcheck") == 1 ]]'
echo lyrics=ok > /ctl/mode
rm -f /run/lock/autotag.lock
run
check "next run starts with importcheck from the window" '[[ $(rc) == 0 && "$(head -1 /ctl/calls)" == "importcheck --repair --since-item "*" --inbox /mnt/data/uploaded_music" ]]'

echo "== 26. without -s: Navidrome not scanned, the scan stays owed"
echo lyrics=ok > /ctl/mode
drop Rho 2
run
check "exit 0" '[[ $(rc) == 0 ]]'
check "seekr scanned" '[[ $(calls "seekr-agent scan") == 1 ]]'
check "navidrome not scanned, still owed" '[[ $(calls "navidrome scan") == 0 && -e /var/lib/autotag/navidrome-pending ]]'
run -s
check "-s with nothing new: the owed scan runs, debt cleared" '[[ $(rc) == 0 && $(calls "navidrome scan") == 1 && ! -e /var/lib/autotag/navidrome-pending ]]'

echo
[[ $fail == 0 ]] && echo "ALL PASS" || echo "SOME FAILED"
