# mb-search-refresh

Loads and refreshes the MusicBrainz mirror's Solr search indexes — **only** the ones
its clients search: `artist`, `release-group`, `release`. The forwarder
(`forwarder/`, `MBF_LOCAL_SEARCH`) answers those searches locally and asks
musicbrainz.org only on zero results or an error.

## Why a subset

Measured from the forwarder's log, 2026-09-18..29: 71k searches, **59% release, 30%
release-group, 11% artist, zero recording**. The `recording` archive alone is 49 GB of
the 68 GB compressed set (2026-09-26) and would not fit the box's disk; the three used
are ~10 GB compressed, ~14 GB unpacked.

## How it differs from upstream's `fetch-backup-archives` / `load-backup-archives`

- **Streams** each archive into `tar` instead of downloading everything first.
- Forces **`replicationFactor=1`**: the backups come from an 8-node SolrCloud and record
  8, which RESTORE would otherwise inherit.
- Checks each collection afterwards through Luke's `numDocs`. **Not** `/select?q=*:*`,
  which MusicBrainz's search handler answers with 0 on a full index.
- Records the loaded backup timestamp only after every collection restored; the cron runs
  twice a day and does nothing until data.metabrainz.org publishes a newer one.

## Install (mirror box)

    install -m 755 refresh-search-indexes.sh /opt/mb-search-refresh/
    install -m 644 mb-search-refresh.service mb-search-refresh.timer /etc/systemd/system/
    systemctl daemon-reload && systemctl enable --now mb-search-refresh.timer
    (strip CRLF first if copied from Windows)

The box has **no cron** — it schedules with systemd timers. The `search` service must
be running: `docker compose up -d --no-deps search` in `/opt/musicbrainz-docker`
(`--no-deps`, so compose does not start the indexer or RabbitMQ).

Log: `journalctl -u mb-search-refresh` (the first load, run by hand, is in
`/var/log/mb-search-refresh.log`). State: `/var/lib/mb-search-refresh/`.
Force a reload now: `systemctl start mb-search-refresh` after deleting
`/var/lib/mb-search-refresh/loaded`, or run the script with `--force`.
