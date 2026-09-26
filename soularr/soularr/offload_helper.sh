#!/usr/bin/env bash
# The box-side half of Soularr's overflow offload. Piped over ssh as
#     ssh user@box bash -s -- <command> <root> [args...] < offload_helper.sh
# so NOTHING is installed on the storage box. Every reply ends with a sentinel
# line -- OFFLOAD_OK, or OFFLOAD_ERR <reason> -- and a reply without one is a
# failure, never an empty answer (PN's claim replies follow the same rule).
# Spec: docs/superpowers/specs/2026-09-26-soularr-overflow-offload-design.md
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
    local base="$1" cand="$1" n=2
    while :; do
        mkdir -p -- "${cand%/*}" 2>/dev/null
        if mkdir -- "$cand" 2>/dev/null; then printf '%s\n' "$cand"; return 0; fi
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

case "$cmd" in
  df)
    kb="$(df -Pk -- "$root" | awk 'NR==2 {print $4}')"
    case "$kb" in ''|*[!0-9]*) err "df gave no answer for $root" ;; esac
    echo "$((kb * 1024))"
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
        if has_files "$unitdir"; then
            # Audio directly in the unit: the unit IS the album.
            place "$unitdir" "$root/$unit" || err "cannot place $unit"
        else
            while IFS= read -r -d '' albumdir; do
                album="${albumdir##*/}"
                place "$albumdir" "$root/$unit/$album" || err "cannot place $unit/$album"
            done < <(find "$unitdir" -mindepth 1 -maxdepth 1 -type d -print0)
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
        if [ -d "$u" ] && ! has_files "$u"; then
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
