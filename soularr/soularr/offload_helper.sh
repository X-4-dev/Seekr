#!/usr/bin/env bash
# The box-side half of Soularr's overflow offload. Piped over ssh as
#     ssh user@box bash -s -- <command> <root> [args...] < offload_helper.sh
# so NOTHING is installed on the storage box. Every reply ends with a sentinel
# line -- OFFLOAD_OK, or OFFLOAD_ERR <reason> -- and a reply without one is a
# failure, never an empty answer (PN's claim replies follow the same rule).
# Spec: docs/superpowers/specs/2026-09-26-soularr-overflow-offload-design.md,
# amended by docs/superpowers/specs/2026-09-27-overflow-box-quota-probe-design.md
set -u
MAX_SUFFIX=20

ok()  { echo "OFFLOAD_OK"; exit 0; }
err() { echo "OFFLOAD_ERR $*"; exit 0; }

cmd="${1:-}"
root="${2:-}"
[ -n "$cmd" ] || err "no command"
case "$root" in /*) ;; *) err "root must be an absolute path: '$root'" ;; esac
[ -d "$root" ] || err "no such directory: $root"
inc="$root/.pn-incoming"

# reserve BASE: create and print the first free directory among BASE,
# "BASE (2)" ... "BASE (MAX_SUFFIX)". mkdir is the exclusive reservation, so two
# stacks finalising into one shared box can never pick the same name.
reserve() {
    local base="$1" cand="$1" n=2 try
    while :; do
        for try in 1 2 3; do
            mkdir -p -- "${cand%/*}" 2>/dev/null
            if mkdir -- "$cand" 2>/dev/null; then printf '%s\n' "$cand"; return 0; fi
            # TAKEN: move on to the next suffix. NOT taken: the parent vanished
            # between the two mkdirs -- PN's empty-directory sweep removes an
            # artist folder that is still empty -- so the SAME name is retried,
            # never a spurious " (2)".
            [ -e "$cand" ] && break
        done
        [ -e "$cand" ] || return 1
        [ "$n" -gt "$MAX_SUFFIX" ] && return 1
        cand="$base ($n)"
        n=$((n + 1))
    done
}

# place SRC BASE: move SRC onto a fresh reservation of BASE. mv -T onto our OWN
# empty directory: rename(2) replaces an empty directory atomically, so the album
# appears complete or not at all -- and never on somebody else's empty directory,
# because the reservation above refuses any name that already exists.
place() {
    local src="$1" base="$2" dest
    dest="$(reserve "$base")" || return 1
    if ! mv -T -- "$src" "$dest"; then rmdir -- "$dest" 2>/dev/null; return 1; fi
    printf 'PLACED %s\n' "${dest#"$root"/}"
}

has_files() { [ -n "$(find "$1" -mindepth 1 -maxdepth 1 -type f -print -quit)" ]; }

# is_album DIR: DIR is one album, not an artist folder of albums. It directly
# holds audio (PN's own test: an album is a directory holding tracks), or it
# holds files and no subdirectories. A loose artist.jpg or .DS_Store beside
# album folders does not make it one album. Soularr's offload._is_album is the
# same rule; the extensions are beets_import._AUDIO_EXTENSIONS.
AUDIO_RE='.*\.(flac|mp3|m4a|aac|alac|ogg|oga|opus|wav|wma|ape|wv|aiff|aif|mpc|dsf)'
is_album() {
    [ -n "$(find "$1" -mindepth 1 -maxdepth 1 -type f -regextype posix-extended \
            -iregex "$AUDIO_RE" -print -quit)" ] && return 0
    has_files "$1" && [ -z "$(find "$1" -mindepth 1 -maxdepth 1 -type d -print -quit)" ]
}

# --- capacity (spec 2026-09-27 §4) -------------------------------------------
# A hosting account's real limit is a filesystem QUOTA, which df and SFTP statvfs
# do not see: on the production box they report the host's shared 655TB while
# the account may hold 500GiB. The quota is read with python3's quotactl_fd(2)
# (quota(1) is broken inside a jailshell: it cannot see the device node).
#
# The interpreter can be overridden for TESTS only; ssh forwards no environment.
PY="${OFFLOAD_PYTHON:-python3}"
# Raw facts only, no decisions: every classification rule lives in bash below,
# where the stubbed tests reach it. No single quotes in here (bash quoting).
QUOTA_PY='
import ctypes, errno, os, struct, sys
try:
    print("KERNEL " + os.uname().release)
    libc = ctypes.CDLL(None, use_errno=True)
    fd = os.open(sys.argv[1], os.O_RDONLY)
    for name, typ, qid in (("user", 0, os.getuid()), ("group", 1, os.getgid())):
        buf = ctypes.create_string_buffer(72)
        # 443 = quotactl_fd on every architecture but alpha; Q_GETQUOTA = 0x800007.
        if libc.syscall(443, fd, (0x800007 << 8) | typ, qid, buf) != 0:
            e = ctypes.get_errno()
            print("Q %s errno %s" % (name, errno.errorcode.get(e, "E%d" % e)))
            continue
        bh, bs, cur, ih, isf, ic, bt, it, valid = struct.unpack("QQQQQQQQI", buf.raw[:68])
        print("Q %s ok %d %d %d %d %d %d" % (name, bs, bh, cur, isf, ih, ic))
except Exception as exc:
    # On stdout: bash reads only stdout, and names this in its refusal.
    print("ERR %s: %s" % (type(exc).__name__, exc))
    sys.exit(3)
'

# fs_free ROOT: the filesystem's available bytes (what df alone would say).
fs_free() {
    local kb
    kb="$(df -Pk -- "$1" 2>/dev/null | awk 'NR==2 {print $4}')"
    case "$kb" in ''|*[!0-9]*) return 1 ;; esac
    echo "$((kb * 1024))"
}

# kernel_has_quotactl_fd RELEASE: true on 5.14 or later, compared NUMERICALLY
# (5.9 is older than 5.14). Below 5.14 an ENOSYS means "no such syscall", which
# says nothing about whether a quota applies.
kernel_has_quotactl_fd() {
    local maj="${1%%.*}" rest="${1#*.}" min
    min="${rest%%[!0-9]*}"
    case "$maj" in ''|*[!0-9]*) return 1 ;; esac
    case "$min" in ''|*[!0-9]*) return 1 ;; esac
    [ "$maj" -gt 5 ] || { [ "$maj" -eq 5 ] && [ "$min" -ge 14 ]; }
}

# quota_scan ROOT: sets Q_ROOM (bytes left under the tightest limit; "" when no
# limit applies), Q_LINES (INFO/WARN lines for probe) and Q_ERR. Returns 1 when
# the quota state cannot be KNOWN -- the caller must then fail closed, never
# fall back to fs_free, which is exactly the wrong answer a quota'd box gives.
quota_scan() {
    local out rc kernel="" line tag typ status a b c d e f lim room seen=""
    Q_ROOM=""; Q_LINES=(); Q_ERR=""
    out="$("$PY" -c "$QUOTA_PY" "$1" 2>/dev/null)"; rc=$?
    if [ "$rc" -ne 0 ]; then
        case "$rc" in
          126|127) Q_ERR="quota: cannot read it ($PY exited $rc: not found or not executable; python3 is required on the box)" ;;
          *) why="$(sed -n 's/^ERR //p' <<<"$out" | tail -n 1)"
             Q_ERR="quota: cannot read it ($PY exited $rc${why:+: $why})" ;;
        esac
        return 1
    fi
    while IFS= read -r line; do
        case "$line" in KERNEL\ *) kernel="${line#KERNEL }" ;; esac
    done <<<"$out"
    while IFS= read -r line; do
        [ -n "$line" ] || continue
        case "$line" in KERNEL\ *) continue ;; esac
        read -r tag typ status a b c d e f <<<"$line"
        case "$tag:$typ" in Q:user|Q:group) ;; *)
            Q_ERR="quota: unexpected answer '$line'"; return 1 ;; esac
        seen="$seen $typ"
        case "$status" in
          ok)
            for v in "$a" "$b" "$c" "$d" "$e" "$f"; do
                case "$v" in ''|*[!0-9]*)
                    Q_ERR="quota: unexpected answer '$line'"; return 1 ;; esac
            done
            # a=soft KiB, b=hard KiB, c=used bytes, d/e=inode soft/hard, f=inodes
            # The tightest limit that is set: soft, unless a (misconfigured)
            # hard limit sits below it. 0 means not set.
            lim="$a"
            if [ "$lim" -eq 0 ] || { [ "$b" -gt 0 ] && [ "$b" -lt "$lim" ]; }; then lim="$b"; fi
            if [ "$lim" -gt 0 ]; then
                room=$((lim * 1024 - c)); [ "$room" -ge 0 ] || room=0
                if [ -z "$Q_ROOM" ] || [ "$room" -lt "$Q_ROOM" ]; then Q_ROOM="$room"; fi
                Q_LINES+=("INFO quota $typ limit $((lim * 1024)) used $c")
            else
                Q_LINES+=("INFO quota $typ no limit, used $c")
            fi
            if [ "$d" -gt 0 ] || [ "$e" -gt 0 ]; then
                Q_LINES+=("WARN quota $typ has an inode limit (soft $d, hard $e, used $f); the offload does not act on it")
            fi ;;
          errno)
            case "$a" in
              ESRCH|EOPNOTSUPP|ENOTSUP) Q_LINES+=("INFO quota $typ none ($a)") ;;
              ENOSYS)
                if kernel_has_quotactl_fd "$kernel"; then
                    Q_LINES+=("INFO quota $typ none (ENOSYS: the filesystem has no quota support)")
                else
                    Q_ERR="quota: ENOSYS on kernel '$kernel' (quotactl_fd needs 5.14+), so whether a quota applies cannot be told"
                    return 1
                fi ;;
              # Reading one's OWN quota needs no privilege, so EPERM means a
              # sandbox refused the syscall: Docker's default seccomp profile
              # allows quotactl_fd only with CAP_SYS_ADMIN (moby/profiles).
              EPERM) Q_ERR="quota $typ: cannot read it (EPERM: a sandbox blocks quotactl_fd; Docker's default seccomp profile does without CAP_SYS_ADMIN)"; return 1 ;;
              *) Q_ERR="quota $typ: cannot read it (${a:-no errno})"; return 1 ;;
            esac ;;
          *) Q_ERR="quota: unexpected answer '$line'"; return 1 ;;
        esac
    done <<<"$out"
    case "$seen" in *user*) ;; *) Q_ERR="quota: no answer for user"; return 1 ;; esac
    case "$seen" in *group*) ;; *) Q_ERR="quota: no answer for group"; return 1 ;; esac
    return 0
}

# usable_free ROOT: min(fs_free, quota room); sets U_FS and U_FREE. Returns 1
# with U_ERR set when either cannot be known.
usable_free() {
    U_ERR=""
    U_FS="$(fs_free "$1")" || { U_ERR="df gave no answer for $1"; return 1; }
    quota_scan "$1" || { U_ERR="$Q_ERR"; return 1; }
    U_FREE="$U_FS"
    if [ -n "$Q_ROOM" ] && [ "$Q_ROOM" -lt "$U_FREE" ]; then U_FREE="$Q_ROOM"; fi
}

case "$cmd" in
  df)
    usable_free "$root" || err "$U_ERR"
    echo "$U_FREE"
    ok ;;

  probe)
    # Everything the offload (and PN's claims) need from the box, checked
    # before the first pass (spec 2026-09-27 §5). The first failure wins.
    [ "${BASH_VERSINFO[0]}" -ge 4 ] || err "bash $BASH_VERSION is older than 4"
    find --version 2>/dev/null | head -n 1 | grep -q GNU \
        || err "find is not GNU findutils (the offload and PN need find -printf)"
    [ "$(find "$root" -maxdepth 0 -printf x 2>/dev/null)" = x ] \
        || err "find -printf does not work"
    stat -c %d -- "$root" >/dev/null 2>&1 || err "stat -c does not work (need GNU coreutils)"
    mv --version 2>/dev/null | head -n 1 | grep -q GNU \
        || err "mv is not GNU coreutils (finalize needs mv -T)"
    command -v sha256sum >/dev/null 2>&1 || command -v md5sum >/dev/null 2>&1 \
        || err "neither sha256sum nor md5sum: rclone could not verify its copies"
    mkdir -p -- "$inc" 2>/dev/null || err "cannot create $inc"
    # NOT $$: each ssh session on a jailshell box has its own PID namespace, so
    # two stacks probing one box at once would both be PID 1. mkdir is the
    # exclusive create, so a clash just tries another name.
    scratch=""
    for _ in 1 2 3 4 5; do
        cand="$inc/.probe-$(date +%s%N)-$RANDOM"
        if mkdir -- "$cand" 2>/dev/null; then scratch="$cand"; break; fi
    done
    [ -n "$scratch" ] || err "cannot create a directory under $inc"
    du_ok=0; du -sb -- "$scratch" >/dev/null 2>&1 && du_ok=1
    dev_root="$(stat -c %d -- "$root")"; dev_inc="$(stat -c %d -- "$scratch")"
    # Removed BEFORE any verdict, so no failure below can leave it behind.
    rmdir -- "$scratch" 2>/dev/null || err "cannot remove $scratch"
    [ "$du_ok" = 1 ] || err "du -sb does not work (need GNU coreutils)"
    [ "$dev_root" = "$dev_inc" ] \
        || err "$inc is on a different filesystem from $root, so finalize's mv -T would not be atomic"
    usable_free "$root" || err "$U_ERR"
    echo "INFO bash $BASH_VERSION"
    echo "INFO $(find --version | head -n 1)"
    echo "INFO $(mv --version | head -n 1)"
    echo "INFO filesystem free $U_FS"
    for l in "${Q_LINES[@]}"; do echo "$l"; done
    echo "INFO effective free $U_FREE"
    ok ;;

  state)
    oid="${3:-}"; [ -n "$oid" ] || err "no id"
    d="$inc/$oid"
    if [ ! -d "$d" ]; then echo absent
    elif [ -e "$d/.done" ] || [ -z "$(ls -A -- "$d")" ]; then echo done
    else echo incoming
    fi
    ok ;;

  prepare)
    # Before every copy. The incoming dir is keyed on the unit NAME, so it is
    # reused by every claim of that name: a receipt a lost ack left behind, or
    # a sibling a failed copy left, must not ride along with THIS claim. The
    # unit's own dir is kept so an interrupted copy resumes; rclone sync then
    # makes it match the local unit exactly.
    oid="${3:-}"; unit="${4:-}"
    [ -n "$oid" ] && [ -n "$unit" ] || err "usage: prepare ROOT ID UNIT"
    d="$inc/$oid"
    mkdir -p -- "$d" || err "cannot create $d"
    while IFS= read -r -d '' e; do
        [ "${e##*/}" = "$unit" ] && continue
        rm -rf -- "$e" || err "cannot clear $e"
    done < <(find "$d" -mindepth 1 -maxdepth 1 -print0)
    ok ;;

  finalize)
    # NO short-circuit on an existing receipt: a stale one must never wave
    # through a claim whose albums were never placed. Idempotent anyway --
    # placed albums leave the incoming dir.
    oid="${3:-}"; [ -n "$oid" ] || err "no id"
    d="$inc/$oid"
    [ -d "$d" ] || err "nothing to finalize for $oid"
    while IFS= read -r -d '' unitdir; do
        unit="${unitdir##*/}"
        if is_album "$unitdir"; then
            # The unit IS the album.
            place "$unitdir" "$root/$unit" || err "cannot place $unit"
        else
            while IFS= read -r -d '' albumdir; do
                album="${albumdir##*/}"
                place "$albumdir" "$root/$unit/$album" || err "cannot place $unit/$album"
            done < <(find "$unitdir" -mindepth 1 -maxdepth 1 -type d -print0)
            # Loose files beside the albums belong to the artist folder: desktop
            # junk is dropped, anything else (artist.jpg) joins the box's own
            # artist folder, a clash kept as a numbered backup, never overwritten.
            while IFS= read -r -d '' f; do
                case "${f##*/}" in
                  .DS_Store|._*|Thumbs.db|desktop.ini) rm -f -- "$f"; continue ;;
                esac
                mkdir -p -- "$root/$unit" \
                    && mv -f --backup=numbered -- "$f" "$root/$unit/" \
                    || err "cannot place $unit/${f##*/}"
            done < <(find "$unitdir" -mindepth 1 -maxdepth 1 ! -type d -print0)
            rmdir -- "$unitdir" 2>/dev/null || err "$unit still holds entries after its albums moved"
        fi
    done < <(find "$d" -mindepth 1 -maxdepth 1 -type d -print0)
    : > "$d/.done" || err "cannot write the receipt for $oid"
    ok ;;

  ack)
    oid="${3:-}"; [ -n "$oid" ] || err "no id"
    d="$inc/$oid"
    [ -d "$d" ] || ok
    [ -e "$d/.done" ] || err "$oid has no receipt; refusing to remove it"
    # rmdir, never rm -rf: after a finalize only the receipt remains, and if
    # anything else is still there it is audio that did not get placed.
    rm -f -- "$d/.done" && rmdir -- "$d" 2>/dev/null || err "$oid still holds entries"
    ok ;;

  sweep)
    prefix="${3:-}"; age="${4:-}"
    [ -n "$prefix" ] || err "no prefix"
    case "$age" in ''|*[!0-9]*) err "age must be whole minutes" ;; esac
    shift 4
    [ -d "$inc" ] || { echo 0; ok; }
    n=0
    while IFS= read -r -d '' d; do
        name="${d##*/}"
        case "$name" in "$prefix"*) ;; *) continue ;; esac
        keep=0
        for k in "$@"; do [ "$k" = "$name" ] && keep=1; done
        [ "$keep" = 1 ] && continue
        # Young if ANYTHING under it changed inside the window: a copy may be running.
        [ -n "$(find "$d" -mmin "-$age" -print -quit)" ] && continue
        rm -rf -- "$d" && n=$((n + 1))
    done < <(find "$inc" -mindepth 1 -maxdepth 1 -type d -print0)
    echo "$n"
    ok ;;

  held)
    albums=0; bytes=0
    while IFS= read -r -d '' u; do
        if [ -d "$u" ] && ! is_album "$u"; then
            c="$(find "$u" -mindepth 1 -maxdepth 1 -type d -printf . | wc -c)"
            albums=$((albums + c))
        else
            albums=$((albums + 1))
        fi
        b="$(du -sb -- "$u" | awk '{print $1}')"
        bytes=$((bytes + ${b:-0}))
    done < <(find "$root" -mindepth 1 -maxdepth 1 ! -name '.pn-*' -print0)
    echo "ALBUMS $albums"
    echo "BYTES $bytes"
    ok ;;

  *) err "unknown command: $cmd" ;;
esac
