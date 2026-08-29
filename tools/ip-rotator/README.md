# IP Rotator

15 egress addresses for Seekr: 14 WireGuard lanes plus the host's own IP,
load-balanced by HAProxy at `100.64.10.26:3128`.

## Layout

Lane *N* is permanently `vpnN` -> `wireguard/wgN.conf` -> HAProxy server `vpnN`.
Only the `Endpoint` inside the conf ever changes; that is what makes automatic
swapping cheap.

| Service | Role |
| --- | --- |
| `haproxy` | `:3128` frontend, `leastconn` across all 15 exits |
| `vpn1..vpn14` | WireGuard + tinyproxy lanes |
| `host-exit` | tinyproxy with no tunnel — the 15th, host-IP exit |
| `vpn-probe` | the 15th VPN connection, reserved for probing, **never** in the backend |
| `rotator-init` | one-shot: guarantees every lane conf exists before lanes start |
| `rotator-manager` | monitors, ranks, and swaps endpoints |

Design and implementation notes:

- `docs/superpowers/specs/2026-08-29-ip-rotator-endpoint-manager-design.md`
- `docs/superpowers/plans/2026-08-29-ip-rotator-endpoint-manager.md`

## Secrets

`vpn-confs/` (the `wg0.conf` key template and `endpoints.txt`) and `wireguard/`
(the generated lane confs) are gitignored and exist **only on the deployment
host**. `wg0.conf` is the single hand-maintained source of key material: the
manager copies every line of it verbatim except `Endpoint`, so rotating keys is
still a one-file edit.

## Operating

```bash
# What is each lane doing right now?
curl -s http://100.64.10.26:9101/status

# What would the manager change, without changing anything?
docker compose run --rm rotator-manager --dry-run

# Independent check that does not trust the manager's bookkeeping
python IP-Tester.py
```

`distinct_exit_ips` in `/status` should equal `lane_count`. If it is lower, two
lanes share an egress address — since Discogs rate-limits per source IP, a
duplicate is a silently lost lane, and the manager will move one of them.

## How a lane gets replaced

| Cadence | Cost | Catches |
| --- | --- | --- |
| every 30s | free | HAProxy has marked the lane `DOWN` |
| every 5min | 14 requests | the lane leaks the host IP, or duplicates another lane |
| hourly | a sweep of the benched pool | an endpoint that is clearly better |

A swap is a transaction: drain the lane over the HAProxy admin socket, rewrite
`wgN.conf`, restart the container, verify the new exit IP, return to ready. If
verification fails the lane rolls back to its previous endpoint; if it was
already dead, the next-best candidate is tried instead; if nothing works the
lane is **left drained** rather than returned to service.

Failure-driven swaps ignore the hourly upgrade budget — a dead lane must always
be replaceable. Opportunistic upgrades are capped (default 2/hour) and require
the margin to hold across 3 consecutive sweeps.

## The HAProxy admin socket

The manager drains a lane over HAProxy's admin socket before cycling it. That
socket lives on the named volume `rotator-run`, mounted at `/var/lib/haproxy`.

**The socket path is load-bearing.** `haproxy:2.8-alpine` runs as uid 99. A bind
mount, or a named volume at a path absent from the image, lands root-owned and
HAProxy exits at startup with `cannot bind UNIX socket (Permission denied)`.
`/var/lib/haproxy` exists in the image owned 99:99, so a named volume mounted
there inherits that ownership. Both behaviours were measured against the real
image on 2026-08-29.

## Two invariants that must not be removed

Every endpoint reuses one WireGuard keypair and one inner address, so two
tunnels to the *same server* fight over the session:

1. **Never probe an endpoint a live lane is using.**
2. **A vacated endpoint is un-probable for `cooloff_seconds` (default 180)**, so
   its server-side session has timed out first.

Together they also keep concurrent tunnels at 15 or fewer — the subscription
limit. Removing either produces flapping that looks like flaky endpoints rather
than a bug in this code. `rotator-init` obeys them too: it seeds `wg-probe.conf`
onto an endpoint no lane holds.

## First live run (2026-08-29)

The stack was exercised end to end against the real provider on a dev box with
production stopped. It surfaced eleven defects, none of which were visible in
review; every one was found by running the thing. They are fixed and covered by
tests, but the notes matter because several would recur if the code is
restructured.

### What was wrong

| # | Defect | Effect |
| --- | --- | --- |
| 1 | Lanes did not set `WG_CONF` | **No tunnel at all** -- every lane egressed as the host; healthcheck blind |
| 2 | Swap verified ~1s after restart | **No swap could ever succeed**; all rolled back |
| 3 | Sweep ran the whole pool in one call | Reactive path starved ~10 min/hour; dead lanes unreplaced |
| 4 | Admin socket on a root-owned path | HAProxy exited at startup; whole proxy down |
| 5 | Nothing populated `state.lanes` | Manager managed 0 lanes; sweep would break the keypair invariant |
| 6 | `tick_verify` discarded its measurement | Live lanes scored 0 forever; upgrades unreachable |
| 7 | State saved only after all three ticks | Nothing ever persisted; every restart re-learned the pool |
| 8 | Rollback keyed on administrative state | A DOWN lane rolled back onto its own dead endpoint |
| 9 | `swap_attempts` never implemented | One candidate tried, not three |
| 10 | Retry logged "verified" on the give-up path | Log said verified, then failed, on the same swap |
| 11 | Probe checked once after a fixed settle | Healthy endpoints recorded as dead, shrinking the pool |

Two of these (#1, #2) meant the system could not do its job at all: with no
tunnels there was nothing to rotate, and with instant verification no
replacement could ever stick.

### What was proven to work

- **Rotation end to end**: 40 requests through HAProxy `:3128` spread across
  distinct exit IPs; a single lane's egress address is stable (10/10 identical),
  so the duplicate-detection assumption holds.

  > **Corrected 2026-08-29 (second live run): stable for MOST endpoints, not
  > all.** Measured 8 consecutive requests per lane: `de-dus1` and `cz-01`
  > returned one address 8/8 times, but `auau` and `au-stream` returned **8
  > different addresses in 8 requests** — they are rotating residential exit
  > pools, and one of the addresses was IPv6. `hng` is the third. The tell is
  > cheap and needs no tunnel: an endpoint's exit equals its own A record for 39
  > of the 42 measured, and the three exceptions are exactly these. So
  > duplicate detection and `distinct_exit_ips` are meaningful for the ~93% with
  > a fixed exit and merely harmless for the rest — a rotating pool has no fixed
  > address to collide on, and per-IP rate limits do not bind it. `census.py`
  > flags them as ROTATING.
- **Leak detection**: when the lanes genuinely had no tunnel, it correctly
  flagged all 14 -- a failure the `nc -z 1.1.1.1 443` healthcheck reports as
  healthy. This is the design's central claim and it held.
- **Automatic repair**: dead lanes replaced without intervention, e.g.
  `lane 1 at-01 -> de-dus1`, `lane 9 ca-mnt2 -> ir`, `lane 8 ca-01 -> fi`, each
  verified before being returned to service.
- **Rollback**: exercised repeatedly under real failure; the previous conf is
  restored byte-exactly and the lane returns to service.
- **HAProxy admin socket**: drain / ready / maint driven against real HAProxy
  2.8. Note that draining a server already `DOWN` leaves the status `DOWN` --
  HAProxy only displays `DRAIN` for a server that is otherwise up.

### Two things to watch

**The upstream check is strict by design.** An endpoint that passes the
Cloudflare trace but fails MusicBrainz or Discogs is rejected. That is the
intended health signal, but a transient upstream hiccup will reject an otherwise
good endpoint. If the pool looks smaller than expected, check the `detail` field
before assuming the endpoints are bad.

**Pool size is worth measuring.** An early census suggested a majority of probed
endpoints were failing, but that sample was contaminated by defects #2 and #11,
which manufactured false "dead" verdicts -- two endpoints recorded dead came
back up within 10 seconds when retested by hand. Re-measure from a clean state
before drawing conclusions about how many of the 62 endpoints are usable, and
in particular before assuming 14 healthy lanes are always available.

### Sweep arithmetic

`sweep_batch` is deliberately 1. A dead endpoint costs the whole
`probe_verify_seconds` budget, so a larger batch blocks `tick_fast` for minutes
-- the exact problem the incremental sweep exists to prevent. A full pass over
~48 benched endpoints therefore takes roughly 50-60 minutes, which suits the
hourly `sweep_interval_seconds`.

### Still unverified

The provider's concurrency accounting. The 15-connection budget and the
3-minute `cooloff_seconds` are inferences from the shared-keypair behaviour, not
measurements. Only a long soak with the full stack up can test them; watch for
provider-side disconnects and raise the cool-off if they appear.

## Tests

```powershell
.venv\Scripts\python.exe -m pytest tools/ip-rotator/tests/ -v
```

All offline, against fakes. One test needs `socket.AF_UNIX` and so skips on
Windows while running in the container.
