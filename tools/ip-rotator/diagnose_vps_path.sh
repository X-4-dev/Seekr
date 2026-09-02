#!/bin/sh
# Characterise a host's path to the upstreams the rotator actually depends on.
#
# WHY THIS EXISTS
# ---------------
# On 2026-09-02 the la2 VPS (203.0.113.17) answered MusicBrainz 1 request in
# 5 -- curl exit 28 (timeout), 35 (SSL connect) and 56 (recv failure) -- while
# its WireGuard tunnel stayed up with a fresh handshake and 36 KB received, and
# https://www.cloudflare.com/cdn-cgi/trace succeeded every single time. Lowering
# the tunnel MTU to 1280 changed nothing, so it is not fragmentation.
#
# A single failing curl proves nothing to a provider. This runs many rounds
# against several targets at once, so the answer is a RATE per target with the
# error classes named -- which is the difference between "musicbrainz is
# sometimes slow" and "this host loses long-haul TLS sessions to Europe while
# its CDN path is perfect".
#
# RUN IT ON THE VPS ITSELF, with no VPN in the path, so the result describes the
# server's own connectivity and nothing else. Running it through the tunnel
# measures the tunnel too and muddies exactly the question you are asking.
#
# USAGE
#   ./diagnose_vps_path.sh                 # 200 rounds, 5s apart (~17 min)
#   ./diagnose_vps_path.sh -n 60 -i 2      # quicker sample
#   ./diagnose_vps_path.sh -o /tmp/la2.csv # choose the CSV path
#   ./diagnose_vps_path.sh -x http://127.0.0.1:8888   # through a proxy, to
#                                                     # compare against direct
#
# Ctrl-C at any point prints the summary for the rounds completed so far.
#
# Portable POSIX sh: no bash, no arrays, no GNU-only flags. curl is the only
# dependency.

set -u

ROUNDS=200
INTERVAL=5
OUT="vps-path-$(date -u +%Y%m%dT%H%M%SZ).csv"
PROXY=""
TIMEOUT=30

usage() {
    sed -n '2,36p' "$0" | sed 's/^# \{0,1\}//'
    exit "${1:-0}"
}

while [ $# -gt 0 ]; do
    case "$1" in
        -n) ROUNDS="$2"; shift 2 ;;
        -i) INTERVAL="$2"; shift 2 ;;
        -o) OUT="$2"; shift 2 ;;
        -x) PROXY="$2"; shift 2 ;;
        -t) TIMEOUT="$2"; shift 2 ;;
        -h|--help) usage 0 ;;
        *) echo "unknown argument: $1" >&2; usage 1 ;;
    esac
done

# name|url
#
# musicbrainz  the one that matters -- a single origin in Europe, and the
#              request the rotator's own health check makes.
# discogs      the other real upstream; different provider, similar distance.
# cloudflare   the CONTROL. A CDN edge, so a failure here means the link itself
#              is bad, and a success here while musicbrainz fails is the whole
#              finding.
# bigdownload  1 MB through Cloudflare: separates "cannot sustain a transfer"
#              (MTU, PMTU black hole, lossy path) from "cannot establish a
#              long-haul TLS session".
TARGETS='musicbrainz|https://musicbrainz.org/ws/2/artist/b10bbbfc-cf9e-42e0-be17-e2c3e1d2600d?fmt=json
discogs|https://api.discogs.com/releases/1
cloudflare|https://www.cloudflare.com/cdn-cgi/trace
bigdownload|https://speed.cloudflare.com/__down?bytes=1000000'

# curl exit codes worth naming. Anything else is reported as its bare number.
classify() {
    case "$1" in
        0)  echo "ok" ;;
        5)  echo "proxy-unresolved" ;;
        6)  echo "dns-failed" ;;
        7)  echo "connect-refused" ;;
        28) echo "timeout" ;;
        35) echo "tls-connect-error" ;;
        52) echo "empty-reply" ;;
        56) echo "recv-failure" ;;
        *)  echo "curl-$1" ;;
    esac
}

summarise() {
    echo ""
    echo "==================== SUMMARY ===================="
    echo "rounds completed: $round of $ROUNDS"
    echo "csv:              $OUT"
    echo ""
    printf '%-14s %7s %7s %9s %9s  %s\n' TARGET OK FAIL "OK%" "MED_ms" "FAILURES"
    echo "$TARGETS" | while IFS='|' read -r name _url; do
        [ -n "$name" ] || continue
        ok=$(awk -F, -v n="$name" '$2==n && $4=="ok"' "$OUT" | wc -l | tr -d ' ')
        all=$(awk -F, -v n="$name" '$2==n' "$OUT" | wc -l | tr -d ' ')
        fail=$((all - ok))
        if [ "$all" -gt 0 ]; then
            pct=$(awk -v a="$ok" -v b="$all" 'BEGIN{printf "%.1f", 100*a/b}')
        else
            pct="n/a"
        fi
        # Median of the SUCCESSFUL rounds only: a timeout's 30s would otherwise
        # masquerade as latency rather than as the failure it is.
        med=$(awk -F, -v n="$name" '$2==n && $4=="ok" {print $6}' "$OUT" \
              | sort -n | awk '{v[NR]=$1} END{if(NR)printf "%.0f", v[int((NR+1)/2)]*1000; else printf "n/a"}')
        classes=$(awk -F, -v n="$name" '$2==n && $4!="ok" {print $4}' "$OUT" \
                  | sort | uniq -c | sort -rn \
                  | awk '{printf "%s=%s ", $2, $1}')
        printf '%-14s %7s %7s %8s%% %9s  %s\n' "$name" "$ok" "$fail" "$pct" "$med" "${classes:-none}"
    done
    echo ""
    echo "How to read it:"
    echo "  cloudflare near 100% while musicbrainz is well below it means the"
    echo "  link is healthy and the long-haul path to Europe is not. That is the"
    echo "  finding to send the provider -- with the CSV, which has every"
    echo "  timestamp, error class and timing."
    echo ""
    echo "  bigdownload failing while the small requests pass points instead at"
    echo "  a lossy path or a PMTU black hole, which is a different complaint."
    echo "================================================="
}

on_exit() {
    summarise
    exit 0
}
trap on_exit INT TERM

echo "target,name,http_code,class,curl_exit,time_total,time_connect,time_appconnect,size" > "$OUT"
echo "writing $OUT"
echo "source IP: $(curl -s --max-time 15 ${PROXY:+-x "$PROXY"} https://www.cloudflare.com/cdn-cgi/trace 2>/dev/null | sed -n 's/^ip=//p')"
echo "running $ROUNDS rounds, ${INTERVAL}s apart, ${TIMEOUT}s timeout${PROXY:+, via proxy $PROXY}"
echo ""

round=0
while [ "$round" -lt "$ROUNDS" ]; do
    round=$((round + 1))
    echo "$TARGETS" | while IFS='|' read -r name url; do
        [ -n "$name" ] || continue
        # -o /dev/null so a body is fetched and discarded: the transfer has to
        # actually complete, which is the thing that was failing.
        out=$(curl -s -o /dev/null \
                   -w '%{http_code},%{time_total},%{time_connect},%{time_appconnect},%{size_download}' \
                   --max-time "$TIMEOUT" \
                   ${PROXY:+-x "$PROXY"} \
                   "$url" 2>/dev/null)
        rc=$?
        [ -n "$out" ] || out="000,0,0,0,0"
        class=$(classify "$rc")
        # A 2xx/3xx that curl calls success is still a failure if the upstream
        # refused us -- 429 and 503 are what a rate limit and an outage look
        # like, and they are not path problems.
        code=$(echo "$out" | cut -d, -f1)
        if [ "$rc" -eq 0 ] && [ "$code" -ge 400 ]; then
            class="http-$code"
        fi
        echo "$(date -u +%Y-%m-%dT%H:%M:%SZ),$name,$code,$class,$rc,$(echo "$out" | cut -d, -f2-)" >> "$OUT"
        printf '  %-12s %-18s %s\n' "$name" "$class" "$code"
    done
    [ "$round" -lt "$ROUNDS" ] && sleep "$INTERVAL"
done

summarise
