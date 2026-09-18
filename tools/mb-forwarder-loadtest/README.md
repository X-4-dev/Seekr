# MB forwarder load collection

Two scripts used on 2026-09-18 to measure the forwarder under a heavy beets run.
See `docs/handoff-2026-09-18-beets-side-throughput.md` for what they found.

## collect.sh (runs ON the mirror box)

```bash
scp -F tools/mb-server/config tools/mb-forwarder-loadtest/collect.sh musicbrainz:/root/mbf_collect.sh
ssh -F tools/mb-server/config musicbrainz 'chmod +x /root/mbf_collect.sh; nohup /root/mbf_collect.sh 2700 >/root/mbf-collect.out 2>&1 &'
```

It samples every 30 s for the given number of seconds (default 2700) into
`/root/mbf-loadtest/samples.txt`:

- thread and file-descriptor counts
- CPU and memory for the forwarder and both mirror containers
- client and proxy connection counts
- the forwarder's `/metrics` and `/health`

At the end it saves the forwarder log for the window as
`/root/mbf-loadtest/forwarder.log`, and writes `/root/mbf-loadtest/done`.

Writing to a file matters: recreating the container discards `docker logs`. Delete the
script and `/root/mbf-loadtest` when you are finished.

## analyze.py (runs locally)

```bash
scp -F tools/mb-server/config musicbrainz:/root/mbf-loadtest/{samples.txt,forwarder.log} ./run/
py -3.14 tools/mb-forwarder-loadtest/analyze.py ./run
```

It reports:

- outcomes and latency percentiles per client and request shape
- the failure rate
- an upstream breakdown: attempts, retries, errors, shed zones, wait/fetch/total time
- a per-minute timeline
- the longest gaps between one client's requests (the hang detector)
- resource minimums and maximums

A gap is only a forwarder problem if the samples for that window show a client
connection open or a request in flight.
