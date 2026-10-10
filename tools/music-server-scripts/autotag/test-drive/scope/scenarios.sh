#!/usr/bin/env bash
# Runs inside the booted systemd container (scope-run.sh): the real autotag.sh
# and its memory-cap scope. Builds the same fake server as setup.sh.
set -uo pipefail
bash /drive/setup.sh
A=/opt/autotag
fail=0
check() { if eval "$2"; then echo "  PASS $1"; else echo "  FAIL $1"; fail=1; fi; }
drop() { mkdir -p "/mnt/data/uploaded_music/$1/Album"
    for i in $(seq 1 "$2"); do : > "/mnt/data/uploaded_music/$1/Album/$i.mp3"; done
    chown -R debian:debian /mnt/data/uploaded_music; }
# Record the cgroup of every beet call (setpriv path) and of whatlastgenre (runuser path).
B=/home/debian/beets
mv $B/venv/bin/beet $B/venv/bin/beet.real
printf '#!/bin/sh\necho "beet $(id -un) $(cat /proc/self/cgroup)" >> /ctl/cg\nexec %s "$@"\n' $B/venv/bin/beet.real > $B/venv/bin/beet
cat > $B/whatlastgenre/whatlastgenre <<'PY'
import getpass
open("/ctl/cg", "a").write("wlg %s %s" % (getpass.getuser(), open("/proc/self/cgroup").read()))
PY
chmod 755 $B/venv/bin/beet $B/whatlastgenre/whatlastgenre
touch /ctl/cg; chmod 666 /ctl/cg

echo "== A. default cap: re-exec into autotag-run-PID.scope"
drop Alpha 5
: > /ctl/calls; $A/autotag.sh -q > /ctl/out 2>&1; echo "rc=$?"
cat /ctl/cg; grep -a "Memory:" /ctl/out
check "beet ran in an autotag-run scope" 'grep -q "^beet debian 0::/system.slice/autotag-run-[0-9]*.scope$" /ctl/cg'
check "whatlastgenre (runuser) stayed in the scope" 'grep -q "^wlg debian 0::/system.slice/autotag-run-[0-9]*.scope$" /ctl/cg'
check "every recorded call in ONE scope" '[[ $(cut -d" " -f3 /ctl/cg | sort -u | wc -l) == 1 ]]'
check "summary reports an 8.00GiB cap" 'grep -aq "Memory: peak .*, cap 8.00GiB, stalled on memory [0-9]*s (autotag-run-[0-9]*.scope)" /ctl/out'
check "no fallback warning" '! grep -aq "without the" /ctl/out'
check "scope gone after the run" '[[ -z "$(systemctl list-units --all "autotag-run-*" --no-legend)" ]]'

echo "== B. AUTOTAG_MEMORY_HIGH from /etc/default/autotag"
echo 'AUTOTAG_MEMORY_HIGH=3500M' > /etc/default/autotag
: > /ctl/cg; drop Beta 3
$A/autotag.sh -q > /ctl/out 2>&1; echo "rc=$?"; grep -a "Memory:" /ctl/out
check "cap 3.42GiB" 'grep -aq "cap 3.42GiB" /ctl/out'

echo "== C. bad size: probe refuses, run goes on uncapped"
echo 'AUTOTAG_MEMORY_HIGH=lots' > /etc/default/autotag
: > /ctl/cg; drop Gamma 3
$A/autotag.sh -q > /ctl/out 2>&1; rc=$?; echo "rc=$rc"; grep -a "WARN" /ctl/out | head -3
check "exit 0" '[[ $rc == 0 ]]'
check "warns it runs without the cap" 'grep -aq "refused the MemoryHigh=lots scope" /ctl/out'
check "beet NOT in a run scope" '! grep -q autotag-run /ctl/cg'

echo "== D. empty = no cap, no re-exec"
echo 'AUTOTAG_MEMORY_HIGH=' > /etc/default/autotag
: > /ctl/cg; drop Delta 3
$A/autotag.sh -q > /ctl/out 2>&1; echo "rc=$?"
check "no scope, no warning" '! grep -q autotag-run /ctl/cg && ! grep -aq "without the" /ctl/out'

rm -f /etc/default/autotag

echo "== E. a manual run keeps its PID inside the scope (exec)"
drop Zeta 3
$A/autotag.sh > /ctl/out 2>&1 & pid=$!
for i in $(seq 50); do systemctl is-active -q "autotag-run-$pid.scope" && break; sleep 0.1; done
check "scope is named after the started PID" 'systemctl is-active -q "autotag-run-$pid.scope"'
check "the PID is the script inside the scope" 'grep -q "autotag-run-$pid.scope" /proc/$pid/cgroup'
wait $pid

echo "== F. the cap holds page cache: beets reads 512 MiB under a 64M cap"
dd if=/dev/urandom of=/big bs=1M count=512 status=none; chmod 644 /big
echo 'AUTOTAG_MEMORY_HIGH=64M' > /etc/default/autotag
cp $B/venv/bin/beet /tmp/beet.wrap
printf '#!/bin/sh\ncat /big > /dev/null\nexec /tmp/beet.wrap "$@"\n' > $B/venv/bin/beet; chmod 755 $B/venv/bin/beet
sync; echo 3 > /proc/sys/vm/drop_caches
c0=$(awk '/^Cached:/{print $2}' /proc/meminfo)
drop Eta 3
$A/autotag.sh -q > /ctl/out 2>&1; echo "rc=$?"; grep -a "Memory:" /ctl/out
c1=$(awk '/^Cached:/{print $2}' /proc/meminfo)
echo "system Cached grew by $(( (c1 - c0) / 1024 )) MiB"
peak=$(grep -a "Memory:" /ctl/out | sed 's/.*peak \([0-9]*\).*MiB.*/\1/')
check "scope peak stayed near 64 MiB (got ${peak} MiB)" '[[ "$peak" =~ ^[0-9]+$ ]] && (( peak < 100 ))'
check "system cache grew well under 512 MiB" '(( (c1 - c0) / 1024 < 200 ))'

echo "== G. same read, no cap: control"
echo 'AUTOTAG_MEMORY_HIGH=' > /etc/default/autotag
sync; echo 3 > /proc/sys/vm/drop_caches
c0=$(awk '/^Cached:/{print $2}' /proc/meminfo)
drop Theta 3
$A/autotag.sh -q > /ctl/out 2>&1; echo "rc=$?"
c1=$(awk '/^Cached:/{print $2}' /proc/meminfo)
echo "system Cached grew by $(( (c1 - c0) / 1024 )) MiB"
check "uncapped run leaves the whole file cached" '(( (c1 - c0) / 1024 > 450 ))'

(( fail )) && echo "SOME FAILED" || echo "ALL PASS"
