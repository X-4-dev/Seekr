#!/usr/bin/env bash
# refresh-search-indexes.sh -- load a SUBSET of musicbrainz.org's Solr search
# indexes into the mirror's `search` service, and keep it current.
#
# Runs on the mirror box as root (cron: mb-search-refresh.cron). A no-op unless
# data.metabrainz.org has published a backup newer than the one loaded.
#
# Why a subset, and why not upstream's fetch/load-backup-archives:
#   * The forwarder only ever sees release, release-group and artist searches
#     (71k searches over 11 days, 2026-09-18..29: zero recording). recording is
#     49 GB of the 68 GB compressed set and would not fit on this disk.
#   * Upstream downloads EVERY archive to disk first, then extracts, then RESTORE
#     copies the extract into the collection: archive + extract + index at once.
#     Here each archive is streamed straight into tar, so only extract + index
#     ever coexist, for one collection at a time.
#   * The backups are taken from an 8-node SolrCloud and record
#     replicationFactor=8. RESTORE defaults to the backup's value, so on this
#     single node it is forced to 1 -- and checked afterwards.
#
#   * Each restored collection is force-merged to ONE segment. The backups arrive
#     as 20-24 segments carrying their deleted docs; measured 2026-10-03, merging
#     cut Solr CPU per search by 50% (artist), 75% (release-group) and 32%
#     (release), shrank release-group 8.7 -> 4.7 GB, and took ~1 / 3.5 / 4 min.
#     MusicBrainz's solrconfig drops client optimize requests (its default chain
#     is ignore-commit-from-client), so a non-default `allow-optimize` chain is
#     added to the collection's configset first. Clients still get the default.
#
# Integrity: curl -f and pipefail catch HTTP errors and truncation; zstd's frame
# checksum catches corruption. The loaded timestamp is recorded only after every
# collection restored, so a failed run is simply retried by the next one.
#
# Usage: refresh-search-indexes.sh [--force | --merge-only]

set -euo pipefail

COMPOSE_DIR="${MB_COMPOSE_DIR:-/opt/musicbrainz-docker}"
BASE_URL="${MB_SOLR_BACKUPS_URL:-https://data.metabrainz.org/pub/musicbrainz/data/solr-backups}"
read -r -a COLLECTIONS <<< "${MB_SEARCH_COLLECTIONS:-artist release-group release}"
STATE_DIR="${MB_SEARCH_STATE_DIR:-/var/lib/mb-search-refresh}"
EXTRACT_DIR=/var/solr/data/backups   # inside the search container (solrdata volume)
SOLR=http://localhost:8983/solr
# Refuse to start a collection unless this multiple of its compressed size is
# free: the extract (~1.5x) and the restored index (~1.5x) coexist briefly.
FREE_FACTOR=4

log() { echo "$(date -u +%FT%TZ) $*"; }
die() { log "ERROR: $*"; exit 1; }
in_search() { docker compose -f "$COMPOSE_DIR/docker-compose.yml" exec -T search "$@"; }

segments() {
    { in_search curl -fsS --max-time 30 "$SOLR/$1/admin/luke?numTerms=0&wt=json" || true; } \
        | sed -n 's/.*"segmentCount" *: *\([0-9]*\).*/\1/p' | head -1
}

# Merge collection $1 to one segment (see the header for why and what it costs).
# A merge that does not finish is logged, not fatal: the restore itself is good.
force_merge() {
    local c=$1 cfg conf before
    conf=$(in_search curl -fsS --max-time 30 "$SOLR/admin/collections?action=CLUSTERSTATUS&collection=$c&wt=json" \
        | sed -n 's/.*"configName" *: *"\([^"]*\)".*/\1/p' | head -1)
    [[ -n "$conf" ]] || { log "WARN $c: no configName; not merged"; return 0; }
    cfg=/tmp/solrconfig-$conf.xml
    in_search solr zk cp -z localhost:9983 "zk:/configs/$conf/solrconfig.xml" "$cfg" > /dev/null 2>&1 \
        || { log "WARN $c: cannot read configset $conf; not merged"; return 0; }
    if ! in_search grep -q 'name="allow-optimize"' "$cfg"; then
        in_search sed -i 's#</config>#  <!-- mb-search-refresh: non-default chain so a restored, read-only index can be force-merged. -->\n  <updateRequestProcessorChain name="allow-optimize">\n    <processor class="solr.LogUpdateProcessorFactory"/>\n    <processor class="solr.DistributedUpdateProcessorFactory"/>\n    <processor class="solr.RunUpdateProcessorFactory"/>\n  </updateRequestProcessorChain>\n</config>#' "$cfg"
        in_search grep -q 'name="allow-optimize"' "$cfg" \
            || { log "WARN $c: could not add the allow-optimize chain; not merged"; return 0; }
        in_search solr zk cp -z localhost:9983 "$cfg" "zk:/configs/$conf/solrconfig.xml" > /dev/null 2>&1 \
            || { log "WARN $c: cannot write configset $conf; not merged"; return 0; }
        in_search curl -fsS --max-time 300 "$SOLR/admin/collections?action=RELOAD&name=$c&wt=json" > /dev/null \
            || { log "WARN $c: reload after adding allow-optimize failed; not merged"; return 0; }
        log "$c: added the allow-optimize update chain to configset $conf"
    fi
    before=$(segments "$c")
    log "$c: merging $before segments to 1"
    in_search curl -fsS --max-time 3600 "$SOLR/$c/update?update.chain=allow-optimize&optimize=true&maxSegments=1&waitSearcher=true&wt=json" > /dev/null \
        || { log "WARN $c: optimize request failed"; return 0; }
    [[ "$(segments "$c")" == 1 ]] && log "$c: merged to 1 segment" \
        || log "WARN $c: still $(segments "$c") segments after optimize"
}

force=0
merge_only=0
[[ "${1:-}" == "--force" ]] && force=1
[[ "${1:-}" == "--merge-only" ]] && merge_only=1

mkdir -p "$STATE_DIR"
exec 9>"$STATE_DIR/lock"
flock -n 9 || { log "another refresh is running; exiting"; exit 0; }

if [[ $merge_only -eq 1 ]]; then
    for c in "${COLLECTIONS[@]}"; do force_merge "$c"; done
    exit 0
fi

latest=$(curl -fsS --max-time 60 "$BASE_URL/LATEST")
[[ "$latest" =~ ^[0-9]{8}-[0-9]{6}$ ]] || die "unexpected LATEST: '$latest'"
loaded=$(cat "$STATE_DIR/loaded" 2>/dev/null || true)
if [[ $force -eq 0 && "$latest" == "$loaded" ]]; then
    exit 0
fi
log "refresh: loaded=${loaded:-none} latest=$latest collections=${COLLECTIONS[*]}"

in_search curl -fsS --max-time 30 "$SOLR/admin/info/system?wt=json" > /dev/null \
    || die "search service is not answering"

for c in "${COLLECTIONS[@]}"; do
    url="$BASE_URL/$latest/$c.tar.zst"
    size=$(curl -fsSI --max-time 60 "$url" | tr -d '\r' \
        | awk 'tolower($1)=="content-length:" {print $2}')
    [[ "$size" =~ ^[0-9]+$ ]] || die "$c: no size for $url"
    free=$(in_search df -B1 --output=avail /var/solr | tail -1 | tr -d ' ')
    (( free > size * FREE_FACTOR )) \
        || die "$c: only $free bytes free, need $((size * FREE_FACTOR)) for a ${size}-byte archive"

    log "$c: streaming $((size / 1048576)) MiB"
    in_search bash -c "set -euo pipefail
        rm -rf '$EXTRACT_DIR/$c'; mkdir -p '$EXTRACT_DIR'
        # Only $c/$c: the archive's COPYING and README get Solr stuck otherwise.
        curl -fsS --retry 3 '$url' | tar -x --zstd -C '$EXTRACT_DIR' '$c/$c'"

    # Async: a multi-GB restore outlives Solr's synchronous-call timeout.
    req="refresh-$c-$latest-$$"
    in_search curl -fsS --max-time 60 "$SOLR/admin/collections?action=RESTORE&collection=$c&name=$c&location=$EXTRACT_DIR&replicationFactor=1&async=$req&wt=json" > /dev/null
    for ((i = 0; ; i++)); do
        state=$(in_search curl -fsS --max-time 30 "$SOLR/admin/collections?action=REQUESTSTATUS&requestid=$req&wt=json" \
            | sed -n 's/.*"state" *: *"\([a-z]*\)".*/\1/p' | head -1)
        [[ "$state" == completed ]] && break
        if [[ "$state" == failed || "$state" == notfound ]] || (( i > 360 )); then
            in_search curl -fsS "$SOLR/admin/collections?action=REQUESTSTATUS&requestid=$req&wt=json" || true
            die "$c: restore $state after $((i * 10))s"
        fi
        sleep 10
    done
    in_search curl -fsS "$SOLR/admin/collections?action=DELETESTATUS&requestid=$req&wt=json" > /dev/null || true
    in_search rm -rf "$EXTRACT_DIR/$c"

    replicas=$(in_search curl -fsS "$SOLR/admin/collections?action=CLUSTERSTATUS&collection=$c&wt=json" \
        | grep -o '"core":"' | wc -l)
    [[ "$replicas" -eq 1 ]] || die "$c: $replicas replicas after restore, expected 1"
    # Luke, not /select: MusicBrainz's search handler answers q=*:* with 0.
    docs=$(in_search curl -fsS "$SOLR/$c/admin/luke?numTerms=0&wt=json" \
        | sed -n 's/.*"numDocs" *: *\([0-9]*\).*/\1/p' | head -1)
    log "$c: restored, $docs documents"
    (( ${docs:-0} > 0 )) || die "$c: restored collection is empty"
    force_merge "$c"
done

echo "$latest" > "$STATE_DIR/loaded"
log "refresh: done, loaded=$latest, $(in_search df -h --output=avail /var/solr | tail -1 | tr -d ' ') free"
