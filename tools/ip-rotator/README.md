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

## Tests

```powershell
.venv\Scripts\python.exe -m pytest tools/ip-rotator/tests/ -v
```

All offline, against fakes. One test needs `socket.AF_UNIX` and so skips on
Windows while running in the container.
